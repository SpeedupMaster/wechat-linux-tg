"""Regression tests for X11 screenshot ctypes bug, WeChat QR cropping/recovery, and TG/WeChat login UX."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image, ImageDraw

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.login import (
    NUMPAD_PREFIX,
    WX_AUTH_CALLBACK_PREFIX,
    WeChatLoginFlow,
)
from tg_bridge.store import Store
from wechat_box.ui.locators_chat import detect_login_state, find_relogin_or_qr_target
from wechat_box.ui.models import AtspiNode
from wechat_box.ui.queue import UIQueue
from wechat_box.x11_input import JitterConfig, _capture_x11_root_png_ctypes, _XImage


def _make_realistic_desktop_with_login_card(
    *,
    desktop_size: tuple[int, int] = (1280, 1322),
    card_box: tuple[int, int, int, int] = (607, 0, 280, 370),
    garbled_box: tuple[int, int, int, int] | None = None,
) -> bytes:
    """Create a black X11 desktop PNG with a crisp white Weixin login card & checkerboard QR code."""
    img = Image.new("RGB", desktop_size, (0, 0, 0))
    draw = ImageDraw.Draw(img)

    if garbled_box is not None:
        gx, gy, gw, gh = garbled_box
        # Fill with high-saturation multicolored static noise simulating uninitialized/corrupted memory
        for y in range(gy, gy + gh):
            for x in range(gx, gx + gw):
                r = (x * 73 + y * 137) % 256
                g = (x * 191 + y * 43 + 90) % 256
                b = (x * 29 + y * 211 + 170) % 256
                img.putpixel((x, y), (r, g, b))

    cx, cy, cw, ch = card_box
    draw.rectangle([cx, cy, cx + cw - 1, cy + ch - 1], fill=(255, 255, 255))
    # Draw crisp high-contrast black QR modules inside the white login card
    qr_x = cx + (cw - 160) // 2
    qr_y = cy + 68
    cell = 8
    for row in range(20):
        for col in range(20):
            is_finder = (row < 5 and col < 5) or (row < 5 and col >= 15) or (row >= 15 and col < 5)
            if is_finder or ((row * 7 + col * 11) % 3 == 0):
                px = qr_x + col * cell
                py = qr_y + row * cell
                draw.rectangle([px, py, px + cell - 1, py + cell - 1], fill=(18, 18, 18))
    # Small WeChat green accent text bar ("Scan to log in")
    draw.rectangle([cx + 80, cy + 255, cx + cw - 80, cy + 272], fill=(7, 193, 96))

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_config(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        wechatd_url="http://wechatd",
        wechatd_token="tok",
    )


class _FakeBot:
    def __init__(self) -> None:
        self._next_id = 100
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._next_id += 1
        rec = {"id": self._next_id, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._next_id)

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any) -> Any:
        self._next_id += 1
        raw = file.getvalue() if hasattr(file, "getvalue") else file
        rec = {"id": self._next_id, "chat_id": chat_id, "data": raw, **kwargs}
        self.sent_files.append(rec)
        return SimpleNamespace(id=self._next_id)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        rec = {"chat_id": chat_id, "msg_id": msg_id, "text": text, **kwargs}
        self.edited_messages.append(rec)
        return SimpleNamespace(id=msg_id)

    async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        self.deleted_messages.append((chat_id, list(msg_ids)))


class _FakeUser:
    def __init__(self) -> None:
        self.connected = True
        self.require_2fa = False
        self.sent_code_phones: list[str] = []

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        self.connected = True

    async def send_code_request(self, phone: str) -> Any:
        self.sent_code_phones.append(phone)
        return SimpleNamespace(phone_code_hash="hash_1")

    async def sign_in(self, **_kw: Any) -> Any:
        return SimpleNamespace(id=42, first_name="Owner", username="owner_tg")

    async def get_me(self) -> Any:
        return SimpleNamespace(id=42, first_name="Owner", username="owner_tg")


class _FakeAtspi:
    def __init__(self, root: AtspiNode | None = None) -> None:
        self.root = root
        self.clicked: list[str] = []
        self.on_click: Any = None

    def get_wechat_root(self) -> AtspiNode | None:
        return self.root

    def click_node(self, node: AtspiNode) -> bool:
        self.clicked.append(node.display_text)
        if callable(self.on_click):
            self.on_click(node)
        return True


class _FakeX11:
    def __init__(self, png_bytes: bytes) -> None:
        self.png_bytes = png_bytes
        self.clicks: list[tuple[int, int]] = []
        self.capture_count = 0

    async def capture_screen_png(self) -> bytes:
        self.capture_count += 1
        return self.png_bytes

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        self.clicks.append((x, y))

    async def set_clipboard_text(self, text: str) -> None: ...
    async def set_clipboard_png(self, png_bytes: bytes) -> None: ...
    async def set_clipboard_files(self, paths: Any) -> None: ...
    async def hotkey(self, *keys: str) -> None: ...
    async def key_press(self, key: str) -> None: ...
    async def type_text(self, text: str) -> None: ...


# ---------------------------------------------------------------------------
# 1. X11 ctypes `_XImage.data` NUL-byte truncation bug
# ---------------------------------------------------------------------------
def test_ximage_ctypes_capture_preserves_pixels_after_leading_black_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`_XImage.data` must be `c_void_p` (not `c_char_p`) so black pixels (0x00) never truncate capture."""
    field_map = dict(_XImage._fields_)
    assert field_map["data"] is ctypes.c_void_p

    width, height = 64, 48
    bpl = width * 4
    # Build BGRX pixel buffer: top-left (0, 0) is pure black (0x00, 0x00, 0x00, 0x00);
    # bottom-right quadrant is bright white (0xFF, 0xFF, 0xFF, 0x00).
    raw_buf = bytearray(bpl * height)
    for y in range(24, 44):
        for x in range(32, 60):
            off = y * bpl + x * 4
            raw_buf[off : off + 4] = b"\xff\xff\xff\x00"
    c_buf = (ctypes.c_ubyte * len(raw_buf)).from_buffer(raw_buf)

    ximg_obj = _XImage()
    ximg_obj.width = width
    ximg_obj.height = height
    ximg_obj.xoffset = 0
    ximg_obj.format = 2
    ximg_obj.data = ctypes.addressof(c_buf)
    ximg_obj.byte_order = 0
    ximg_obj.depth = 24
    ximg_obj.bytes_per_line = bpl
    ximg_obj.bits_per_pixel = 32
    ximg_obj.red_mask = 0xFF0000
    ximg_obj.green_mask = 0x00FF00
    ximg_obj.blue_mask = 0x0000FF

    class _FakeLibX11:
        def XOpenDisplay(self, _disp: bytes) -> int:
            return 1234

        def XDefaultRootWindow(self, _dpy: int) -> int:
            return 1

        def XGetWindowAttributes(self, _dpy: int, _root: int, attrs_ptr: Any) -> int:
            attrs_ptr._obj.width = width
            attrs_ptr._obj.height = height
            return 1

        def XSync(self, _dpy: int, _discard: int) -> int:
            return 1

        def XGetImage(self, *_args: Any) -> Any:
            return ctypes.pointer(ximg_obj)

        def XDestroyImage(self, _ptr: Any) -> int:
            return 1

        def XCloseDisplay(self, _dpy: int) -> int:
            return 1

    monkeypatch.setattr("wechat_box.x11_input._get_libx11", lambda: _FakeLibX11())
    png_bytes = _capture_x11_root_png_ctypes(":1")
    with Image.open(io.BytesIO(png_bytes)) as out:
        assert out.size == (width, height)
        assert out.getpixel((0, 0)) == (0, 0, 0)
        assert out.getpixel((45, 34)) == (255, 255, 255)


# ---------------------------------------------------------------------------
# 2. AT-SPI QR locator must ignore thin text labels & detect expired QR refresh
# ---------------------------------------------------------------------------
def test_find_relogin_or_qr_target_ignores_thin_qr_label_and_detects_refresh() -> None:
    tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(607, 0, 280, 370),
                children=[
                    AtspiNode(role="label", name="QR code expired", bounds=(650, 240, 190, 24)),
                    AtspiNode(role="push button", name="Refresh", bounds=(697, 130, 100, 36), actions=["click"]),
                    AtspiNode(role="label", name="Transfer files only", bounds=(670, 320, 150, 22)),
                ],
            )
        ],
    )
    assert detect_login_state(tree, wechat_running=True) == "qr_ready"
    target = find_relogin_or_qr_target(tree)
    # Must NOT treat the thin 190x24 text label as qr_region!
    assert target["kind"] != "qr_region" or (target["bounds"][3] >= 80)
    assert target.get("window_bounds") == (607, 0, 280, 370)
    assert target.get("qr_expired") is True
    assert target.get("refresh_button") is not None


# ---------------------------------------------------------------------------
# 3. trigger_login_action rejects black / garbled crops & recovers real QR card
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_trigger_login_action_recovers_from_black_and_garbled_crops() -> None:
    desktop_png = _make_realistic_desktop_with_login_card(
        desktop_size=(1280, 1322),
        card_box=(607, 0, 280, 370),
        garbled_box=(100, 100, 220, 220),
    )

    # Case A: AT-SPI reports stale/relative bounds pointing into the solid black area (40, 450, 200, 200)
    black_bounds_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(role="label", name="Scan to log in", bounds=(40, 670, 200, 24)),
            AtspiNode(role="image", name="QR", bounds=(40, 450, 200, 200)),
        ],
    )
    queue_black = UIQueue(
        atspi=_FakeAtspi(black_bounds_tree),
        x11=_FakeX11(desktop_png),
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    res_black = await queue_black.trigger_login_action(allow_qr=True)
    assert res_black["login_state"] == "qr_ready"
    img_black = Image.open(io.BytesIO(base64.b64decode(res_black["image_png_b64"]))).convert("RGB")
    # Must NOT be black; must have captured the white Weixin login card (~280x370 + small padding)!
    assert img_black.width <= 420 and img_black.height <= 460
    raw_b = img_black.tobytes()
    total_b = len(raw_b) // 3
    white_ratio = sum(1 for i in range(0, len(raw_b), 3) if raw_b[i] > 230 and raw_b[i + 1] > 230 and raw_b[i + 2] > 230) / total_b
    dark_ratio = sum(1 for i in range(0, len(raw_b), 3) if raw_b[i] < 60 and raw_b[i + 1] < 60 and raw_b[i + 2] < 60) / total_b
    assert white_ratio > 0.35
    assert dark_ratio > 0.05

    # Case B: AT-SPI points directly at the garbled colorful static box (100, 100, 220, 220)
    garbled_bounds_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(role="label", name="Scan to log in", bounds=(100, 340, 200, 24)),
            AtspiNode(role="image", name="QR", bounds=(100, 100, 220, 220)),
        ],
    )
    queue_garbled = UIQueue(
        atspi=_FakeAtspi(garbled_bounds_tree),
        x11=_FakeX11(desktop_png),
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    res_garbled = await queue_garbled.trigger_login_action(allow_qr=True)
    img_garbled = Image.open(io.BytesIO(base64.b64decode(res_garbled["image_png_b64"]))).convert("RGB")
    raw_g = img_garbled.tobytes()
    g_white_ratio = sum(1 for i in range(0, len(raw_g), 3) if raw_g[i] > 230 and raw_g[i + 1] > 230 and raw_g[i + 2] > 230) / (len(raw_g) // 3)
    assert g_white_ratio > 0.35

    # Case C: Expired QR triggers auto-click on Refresh before capturing
    fresh_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(607, 0, 280, 370),
                children=[AtspiNode(role="label", name="Scan to log in", bounds=(680, 255, 130, 24))],
            )
        ],
    )
    expired_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(607, 0, 280, 370),
                children=[
                    AtspiNode(role="label", name="QR code expired", bounds=(650, 240, 190, 24)),
                    AtspiNode(role="push button", name="Refresh", bounds=(697, 130, 100, 36), actions=["click"]),
                ],
            )
        ],
    )
    atspi_exp = _FakeAtspi(expired_tree)
    atspi_exp.on_click = lambda _n: setattr(atspi_exp, "root", fresh_tree)
    queue_exp = UIQueue(
        atspi=atspi_exp,
        x11=_FakeX11(desktop_png),
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    res_exp = await queue_exp.trigger_login_action(allow_qr=True)
    assert "Refresh" in atspi_exp.clicked
    assert res_exp["login_state"] == "qr_ready"


# ---------------------------------------------------------------------------
# 4. TG login flow: QR <-> numpad transition, pairing buttons, 2FA cancel
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tg_login_qr_switch_to_phone_and_pairing_onboarding(tmp_path: Path) -> None:
    store = Store(tmp_path / "ux.db")
    bot = _FakeBot()
    user = _FakeUser()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True, "login_state": "qr_ready"})),
    )
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=False)

    try:
        code = core.start_pairing(bot_username="wx_test_bot")
        await core.commands.handle_command(text=f"/login {code}", chat_id=42, sender_id=42, is_private=True)
        # Pairing success message should include inline onboarding buttons!
        pair_msg = bot.sent_messages[-1]
        assert pair_msg.get("buttons") is not None

        # Clicking tglogin:qr directly from idle pairing message starts QR login!
        class _HangingQr:
            url = "tg://login?token=abc"

            async def wait(self, timeout: float = 30.0) -> Any:
                await asyncio.sleep(10)

        user.qr_login = AsyncMock(return_value=_HangingQr())  # type: ignore[attr-defined]
        await core.tg_login.handle_callback(f"{NUMPAD_PREFIX}qr", sender_id=42)
        assert core.tg_login.session.stage == "qr"
        assert core.tg_login.session.qr_msg_id is not None

        # Switching from QR to phone numpad deletes QR photo AND signals caller / delivers numpad cleanly!
        txt, btns = await core.tg_login.handle_callback(f"{NUMPAD_PREFIX}phone", sender_id=42)
        assert core.tg_login.session.stage == "phone"
        assert btns is not None
        assert core.tg_login.last_callback_deleted_source is True

        # 2FA password prompt includes a Cancel button, and /cancel aborts it cleanly
        core.tg_login.session.stage = "password"
        pw_text, pw_btns = core.tg_login.render_prompt()
        assert "两步验证" in pw_text
        assert pw_btns is not None
        r_cancel = await core.commands.handle_command(text="/cancel", chat_id=42, sender_id=42, is_private=True)
        assert "已取消" in (r_cancel or "")
        assert core.tg_login.session.stage == "idle"

        # Completing 2FA in BridgeCore returns guided next-step WeChat login button
        core.tg_login.session.stage = "password"
        core.tg_login.session.owner_id = 42
        done_txt, done_btns = await core.tg_login.handle_password_message("pw123", sender_id=42)
        assert "登录成功" in done_txt and "Owner" in done_txt
        assert done_btns is not None

        # Sending `/login tg` when already authorized shows already-logged-in guard + buttons
        r_already = await core.commands.handle_command(text="/login tg", chat_id=42, sender_id=42, is_private=True)
        assert "已登录" in (r_already or "")
        assert bot.sent_messages[-1].get("buttons") is not None
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 5. WeChat login flow: interactive buttons, confirm_wait update, no spurious warning
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_wechat_login_flow_buttons_screen_callback_and_no_initial_spam(tmp_path: Path) -> None:
    desktop_png = _make_realistic_desktop_with_login_card()
    qr_b64 = base64.b64encode(desktop_png).decode("ascii")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/auth/login":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "action": "qr_captured",
                    "login_state": "qr_ready",
                    "image_png_b64": qr_b64,
                    "message": "Scan the QR code with WeChat on your phone to log in.",
                },
            )
        if req.url.path == "/v1/auth/screen":
            return httpx.Response(200, content=desktop_png, headers={"Content-Type": "image/png"})
        return httpx.Response(200, json={"ok": True})

    bot = _FakeBot()
    store = Store(tmp_path / "wx.db")
    store.owner = 42
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    flow = WeChatLoginFlow(wechat, bot, store)

    try:
        # 1. Triggering /login sends QR with clean Chinese caption and interactive buttons (Refresh + Screen)
        await flow.trigger_login(42)
        assert len(bot.sent_files) == 1
        sent_qr = bot.sent_files[0]
        assert "qr_captured" not in sent_qr["caption"]
        assert sent_qr.get("buttons") is not None
        first_msg_id = sent_qr["id"]

        # 2. Spurious auth.changed(qr_ready) before first login while QR is already displayed must NOT spam warning
        bot.sent_messages.clear()
        await flow.on_auth_changed({"login_state": "qr_ready"})
        assert bot.sent_messages == []

        # 3. auth.changed(confirm_wait) updates the active QR message in-place!
        await flow.on_auth_changed({"login_state": "confirm_wait"})
        assert len(bot.edited_messages) == 1
        assert "确认" in bot.edited_messages[0]["text"]

        # 4. Clicking wxauth:screen sends full desktop screenshot!
        cb_res = await flow.handle_callback(
            f"{WX_AUTH_CALLBACK_PREFIX}screen",
            sender_id=42,
            chat_id=42,
            msg_id=first_msg_id,
        )
        assert cb_res["status"] == "screen_sent"
        assert len(bot.sent_files) == 2

        # 5. Triggering /login again cleans up old stale QR message
        await flow.trigger_login(42)
        deleted_flat = [mid for _cid, mids in bot.deleted_messages for mid in mids]
        assert first_msg_id in deleted_flat
    finally:
        await flow.stop()
        await wechat.close()
        store.close()


def _extract_button_data(buttons: Any) -> list[str]:
    out: list[str] = []
    for row in buttons or []:
        for b in row:
            raw = getattr(b, "data", None)
            if raw is None and hasattr(b, "type"):
                raw = getattr(b.type, "data", None)
            if raw is None and hasattr(b, "button"):
                raw = getattr(b.button, "data", None)
            out.append(raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw or ""))
    return out


# ---------------------------------------------------------------------------
# 6. Disconnect alerts must deduplicate across offline -> qr_ready restart sequence
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_disconnect_alerts_deduped_across_offline_to_qr_ready_restart(tmp_path: Path) -> None:
    bot = _FakeBot()
    store = Store(tmp_path / "dedup.db")
    store.owner = 42
    store.set("self_wxid", "wxid_existing")
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True, "login_state": "qr_ready"})),
    )
    flow = WeChatLoginFlow(wechat, bot, store)

    try:
        # Restart emits offline -> qr_ready back-to-back: must send ONE message and update it in-place
        await flow.on_auth_changed({"login_state": "offline"})
        assert len(bot.sent_messages) == 1
        first_id = bot.sent_messages[0]["id"]
        assert "offline" in bot.sent_messages[0]["text"]

        await flow.on_auth_changed({"login_state": "qr_ready"})
        assert len(bot.sent_messages) == 1
        assert len(bot.edited_messages) == 1
        assert bot.edited_messages[0]["msg_id"] == first_id
        assert "qr_ready" in bot.edited_messages[0]["text"]
        assert f"{WX_AUTH_CALLBACK_PREFIX}switch_qr" in _extract_button_data(bot.edited_messages[0].get("buttons"))

        # Repeated offline/qr_ready flicker during same outage must not send new messages
        await flow.on_auth_changed({"login_state": "offline"})
        assert len(bot.sent_messages) == 1

        # After reconnecting online, a subsequent real disconnect MUST send a fresh alert
        await flow.on_auth_changed({"login_state": "online", "wxid": "wxid_existing", "nickname": "Me"})
        sent_after_online = len(bot.sent_messages)
        await flow.on_auth_changed({"login_state": "qr_ready"})
        assert len(bot.sent_messages) == sent_after_online + 1
    finally:
        await flow.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 7. Cached-account Log In screen: X11 click fallback, relogin_prompt tagging, and force_qr Switch Account
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_trigger_login_relogin_fallback_and_force_qr_switch_account() -> None:
    desktop_png = _make_realistic_desktop_with_login_card(card_box=(0, 0, 280, 370))

    relogin_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 280, 370),
                children=[
                    AtspiNode(role="label", name="淡淡定定有钱剩", bounds=(60, 140, 160, 28)),
                    AtspiNode(role="push button", name="Log In", bounds=(40, 260, 200, 40), actions=["click"]),
                    # WeChat 4.x may expose Switch Account as a clickable label rather than push button
                    AtspiNode(role="label", name="Switch Account", bounds=(12, 320, 110, 24)),
                    AtspiNode(role="label", name="Transfer files only", bounds=(140, 320, 130, 24)),
                ],
            )
        ],
    )
    confirm_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 280, 370),
                children=[
                    AtspiNode(role="label", name="Confirm login on your mobile Weixin", bounds=(20, 180, 240, 40)),
                    AtspiNode(role="push button", name="Cancel", bounds=(90, 290, 100, 34), actions=["click"]),
                ],
            )
        ],
    )
    qr_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 280, 370),
                children=[
                    AtspiNode(role="label", name="Scan to log in", bounds=(70, 260, 140, 24)),
                    AtspiNode(role="image", name="QR", bounds=(60, 70, 160, 160)),
                ],
            )
        ],
    )

    # Case A: AT-SPI do_action returns True silently without moving off Log In -> X11 coord click triggers confirm_wait
    atspi_a = _FakeAtspi(relogin_tree)

    class _X11WithHook(_FakeX11):
        def __init__(self, png_bytes: bytes, on_click_xy: Any = None) -> None:
            super().__init__(png_bytes)
            self._on_click_xy = on_click_xy

        async def click(self, x: int, y: int) -> None:
            await super().click(x, y)
            if callable(self._on_click_xy):
                self._on_click_xy(x, y)

    x11_a = _X11WithHook(
        desktop_png,
        on_click_xy=lambda x, y: setattr(atspi_a, "root", confirm_tree) if (40 <= x <= 240 and 260 <= y <= 300) else None,
    )
    queue_a = UIQueue(
        atspi=atspi_a,
        x11=x11_a,
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
    )
    res_a = await queue_a.trigger_login_action(allow_qr=True)
    assert res_a["action"] == "clicked_relogin"
    assert res_a["login_state"] == "confirm_wait"
    assert len(x11_a.clicks) == 1
    assert 40 <= x11_a.clicks[0][0] <= 240 and 260 <= x11_a.clicks[0][1] <= 300

    # Case B: Screen stays on Log In card -> tagged explicitly as relogin_prompt (never falsely treated as QR)
    atspi_b = _FakeAtspi(relogin_tree)
    x11_b = _X11WithHook(desktop_png)
    queue_b = UIQueue(
        atspi=atspi_b,
        x11=x11_b,
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
    )
    res_b = await queue_b.trigger_login_action(allow_qr=True)
    assert res_b["login_state"] == "qr_ready"
    assert res_b["login_ui_kind"] == "relogin_prompt"
    assert res_b["can_switch_account"] is True

    # Case C: force_qr=True clicks Switch Account (even when exposed as a label) and captures real QR screen
    atspi_c = _FakeAtspi(relogin_tree)
    x11_c = _X11WithHook(
        desktop_png,
        on_click_xy=lambda x, y: setattr(atspi_c, "root", qr_tree) if (12 <= x <= 122 and 320 <= y <= 344) else None,
    )
    queue_c = UIQueue(
        atspi=atspi_c,
        x11=x11_c,
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
    )
    res_c = await queue_c.trigger_login_action(allow_qr=True, force_qr=True)
    assert res_c["action"] == "switched_to_qr"
    assert res_c["login_state"] == "qr_ready"
    assert res_c["login_ui_kind"] == "qr_code"
    assert any(12 <= cx <= 122 and 320 <= cy <= 344 for cx, cy in x11_c.clicks)

    # Case D: force_qr=True from confirm_wait backs out via Cancel, then clicks Switch Account -> QR code!
    atspi_d = _FakeAtspi(confirm_tree)
    atspi_d.on_click = lambda n: setattr(atspi_d, "root", relogin_tree) if n.display_text == "Cancel" else None
    x11_d = _X11WithHook(
        desktop_png,
        on_click_xy=lambda x, y: setattr(atspi_d, "root", qr_tree) if (12 <= x <= 122 and 320 <= y <= 344) else None,
    )
    queue_d = UIQueue(
        atspi=atspi_d,
        x11=x11_d,
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
    )
    res_d = await queue_d.trigger_login_action(allow_qr=True, force_qr=True)
    assert "Cancel" in atspi_d.clicked
    assert res_d["action"] == "switched_to_qr"
    assert res_d["login_state"] == "qr_ready"
    assert res_d["login_ui_kind"] == "qr_code"


# ---------------------------------------------------------------------------
# 8. TG login UX: relogin_prompt caption must not claim QR code, and wxauth:switch_qr passes force_qr=True
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tg_login_relogin_prompt_caption_and_switch_qr_callback(tmp_path: Path) -> None:
    desktop_png = _make_realistic_desktop_with_login_card(card_box=(0, 0, 280, 370))
    img_b64 = base64.b64encode(desktop_png).decode("ascii")
    login_requests: list[dict[str, Any] | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/auth/login":
            raw = req.content.decode("utf-8").strip()
            body = None if not raw else httpx.Response(200, content=req.content).json()
            login_requests.append(body)
            if isinstance(body, dict) and body.get("force_qr"):
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "action": "switched_to_qr",
                        "login_state": "qr_ready",
                        "login_ui_kind": "qr_code",
                        "can_switch_account": False,
                        "image_png_b64": img_b64,
                        "message": "Scan the QR code with WeChat on your phone to log in.",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "action": "clicked_relogin",
                    "login_state": "qr_ready",
                    "login_ui_kind": "relogin_prompt",
                    "can_switch_account": True,
                    "image_png_b64": img_b64,
                    "message": "Clicked 'Log In'; current state is qr_ready.",
                },
            )
        return httpx.Response(200, json={"ok": True})

    bot = _FakeBot()
    store = Store(tmp_path / "switch_qr.db")
    store.owner = 42
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    flow = WeChatLoginFlow(wechat, bot, store)

    try:
        # 1. Manual login while still on Log In card: caption must NOT say "请使用手机微信扫描上方二维码",
        #    and buttons must include wxauth:switch_qr!
        await flow.trigger_login(42)
        assert len(bot.sent_files) == 1
        first_file = bot.sent_files[0]
        assert "扫描上方二维码" not in first_file["caption"]
        assert f"{WX_AUTH_CALLBACK_PREFIX}switch_qr" in _extract_button_data(first_file.get("buttons"))

        # 2. Clicking wxauth:switch_qr calls /v1/auth/login with force_qr=True and renders QR caption!
        cb_res = await flow.handle_callback(
            f"{WX_AUTH_CALLBACK_PREFIX}switch_qr",
            sender_id=42,
            chat_id=42,
            msg_id=first_file["id"],
        )
        assert cb_res["status"] == "switch_qr_triggered"
        assert login_requests[-1] == {"allow_qr": True, "force_qr": True}
        assert len(bot.sent_files) == 2
        assert "扫描上方二维码" in bot.sent_files[1]["caption"]
    finally:
        await flow.stop()
        await wechat.close()
        store.close()
