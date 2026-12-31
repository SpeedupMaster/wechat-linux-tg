"""Unit and HTTP/SSE integration tests for wechat_box runtime modules.

Covers:
- process.py: zero-injection env sanitization & NIC-level tun2socks config/routing
- atspi_tree.py: login states, chat title normalization, @ popup matching, Pillow fallback
- x11_input.py: multi-target file clipboard formatting & jitter helpers
- ui_queue.py: serial lock ordering, anti-wrong-chat 409 abort (zero paste/Return),
  group true-@ selection, image vs video/file clipboard routing, DB confirmation
- server.py: Bearer auth, REST endpoints, SSE replay + live push, .dat & plain Range 206,
  and /v1/send/text + /v1/send/media (JSON & multipart/form-data)
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from PIL import Image, ImageDraw

from wechat_box.atspi_tree import (
    AtspiNode,
    detect_login_state,
    find_chat_input_box,
    find_mention_popup_candidates,
    find_relogin_or_qr_target,
    find_search_candidates,
    find_search_input,
    find_send_button,
    match_template_pillow,
    normalize_chat_title,
    read_active_chat_title,
    titles_match,
)
from wechat_box.process import (
    ProcessSupervisor,
    SupervisorConfig,
    Tun2SocksManager,
    build_tun_route_commands,
    build_websockify_cmd,
    build_xvnc_cmd,
    generate_tun2socks_config,
    parse_proxy_url,
    sanitize_wechat_env,
    verify_clean_wechat_env,
)
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue, UIQueueError
from wechat_box.x11_input import (
    JitterConfig,
    build_file_clipboard_payloads,
    format_gnome_copied_files,
    format_uri_list,
    micro_jitter,
    normalize_key_name,
)


def _make_png_bytes(width: int = 80, height: int = 60, color: tuple[int, int, int] = (30, 140, 90)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_animated_gif(path: Path) -> Path:
    f1 = Image.new("RGB", (32, 32), (255, 0, 0))
    f2 = Image.new("RGB", (32, 32), (0, 255, 0))
    f1.save(path, save_all=True, append_images=[f2], duration=100, loop=0)
    return path


def _make_main_chat_tree(
    active_title: str,
    *,
    search_candidates: list[str] | None = None,
    mention_candidates: list[str] | None = None,
) -> AtspiNode:
    children: list[AtspiNode] = [
        # Left navigation rail
        AtspiNode(role="push button", name="聊天", bounds=(10, 80, 40, 40)),
        AtspiNode(role="push button", name="通讯录", bounds=(10, 140, 40, 40)),
        # Middle pane: search bar & session list
        AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
        AtspiNode(role="list item", name="无关会话", bounds=(80, 80, 240, 56)),
        # Right pane top bar: window controls + active chat header
        AtspiNode(role="label", name=active_title, text=active_title, bounds=(380, 22, 260, 30)),
        AtspiNode(role="push button", name="最小化", bounds=(1180, 10, 28, 28)),
        AtspiNode(role="push button", name="关闭", bounds=(1240, 10, 28, 28)),
        # Right pane composer + send button
        AtspiNode(
            role="text",
            name="输入消息",
            bounds=(380, 620, 820, 110),
            states=frozenset({"visible", "editable"}),
        ),
        AtspiNode(role="push button", name="发送(S)", bounds=(1150, 740, 80, 34)),
    ]

    if search_candidates is not None:
        search_items: list[AtspiNode] = [
            AtspiNode(role="label", name="联系人", bounds=(80, 60, 220, 22)),
        ]
        for idx, cand in enumerate(search_candidates):
            search_items.append(
                AtspiNode(
                    role="list item",
                    name=cand,
                    text=cand,
                    bounds=(80, 90 + idx * 44, 220, 40),
                    actions=["click"],
                )
            )
        children.append(AtspiNode(role="list", name="搜索结果", bounds=(80, 56, 220, 240), children=search_items))

    if mention_candidates is not None:
        mention_items = [
            AtspiNode(
                role="menu item",
                name=member,
                text=member,
                bounds=(420, 520 + idx * 32, 180, 28),
                actions=["click"],
            )
            for idx, member in enumerate(mention_candidates)
        ]
        children.append(
            AtspiNode(
                role="popup menu",
                name="选择提醒的人",
                bounds=(410, 510, 200, 140),
                children=mention_items,
            )
        )

    return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=children)


class FakeAtspiBackend:
    """Controllable fake AT-SPI2 backend for unit and integration testing."""

    def __init__(self, root: AtspiNode | None = None) -> None:
        self.root = root
        self.clicked_nodes: list[str] = []
        self.allow_native_click = True
        self.on_click_hook: Any = None

    def get_wechat_root(self) -> AtspiNode | None:
        return self.root

    def click_node(self, node: AtspiNode) -> bool:
        if not self.allow_native_click:
            return False
        self.clicked_nodes.append(node.display_text)
        if self.on_click_hook is not None:
            self.on_click_hook(node)
        return True


class FakeX11Backend:
    """Records every X11 keyboard, mouse, and clipboard call for strict assertions."""

    def __init__(self, *, screen_png: bytes | None = None) -> None:
        self.events: list[tuple[str, Any]] = []
        self.screen_png = screen_png or _make_png_bytes(160, 120)
        self.last_text: str | None = None
        self.last_png: bytes | None = None
        self.last_files: list[Path] | None = None
        self.on_event: Any = None

    async def _record(self, op: str, payload: Any) -> None:
        self.events.append((op, payload))
        if self.on_event is not None:
            res = self.on_event(op, payload)
            if asyncio.iscoroutine(res):
                await res

    async def set_clipboard_text(self, text: str) -> None:
        self.last_text = text
        await self._record("clipboard_text", text)

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        self.last_png = png_bytes
        await self._record("clipboard_png", png_bytes)

    async def set_clipboard_files(self, paths: list[Path | str] | tuple[Path | str, ...]) -> None:
        self.last_files = [Path(p) for p in paths]
        await self._record("clipboard_files", [str(p) for p in self.last_files])

    async def hotkey(self, *keys: str) -> None:
        await self._record("hotkey", tuple(keys))

    async def key_press(self, key: str) -> None:
        await self._record("key_press", key)

    async def type_text(self, text: str) -> None:
        await self._record("type_text", text)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        await self._record("click", (x, y, button, clicks))

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        await self._record("mouse_down", (x, y, button))

    async def mouse_up(self, *, button: int = 1) -> None:
        await self._record("mouse_up", button)

    async def key_down(self, key: str) -> None:
        await self._record("key_down", key)

    async def key_up(self, key: str) -> None:
        await self._record("key_up", key)

    async def capture_screen_png(self) -> bytes:
        await self._record("capture_screen", None)
        return self.screen_png


class FakeDBWatcher:
    """In-memory DBWatcher double matching wxd-data's exact interface."""

    def __init__(self) -> None:
        self.is_ready = True
        self.self_wxid = "wxid_self_001"
        self.self_nickname = "桥接测试号"
        self.targets: dict[str, dict[str, Any]] = {}
        self.max_local_ids: dict[str, int] = {}
        self.contacts: list[dict[str, Any]] = []
        self.groups: dict[str, dict[str, Any]] = {}
        self.avatars: dict[str, tuple[bytes, str]] = {}
        self.media: dict[tuple[str, str], dict[str, Any]] = {}
        self.outbound_delay = 0.0
        self.timeout_outbound = False
        self._events: list[dict[str, Any]] = []
        self._next_event_id = 1
        self._event_cond = asyncio.Condition()

    def resolve_contact_target(self, thread_id: str) -> dict[str, Any] | None:
        return self.targets.get(thread_id)

    def get_max_local_id(self, thread_id: str) -> int:
        return self.max_local_ids.get(thread_id, 0)

    async def wait_for_outbound_message(
        self,
        thread_id: str,
        after_local_id: int,
        timeout: float = 8.0,
    ) -> dict[str, Any] | None:
        if self.outbound_delay > 0:
            await asyncio.sleep(self.outbound_delay)
        if self.timeout_outbound:
            return None
        new_local = after_local_id + 1
        self.max_local_ids[thread_id] = new_local
        svr_id = f"90000{new_local}"
        return {"local_id": new_local, "svr_id": svr_id, "msg_uid": f"{thread_id}:{new_local}"}

    def emit_event(self, event_type: str, data: dict[str, Any]) -> int:
        eid = self._next_event_id
        self._next_event_id += 1
        self._events.append(
            {
                "id": eid,
                "type": event_type,
                "timestamp": int(time.time()),
                "data": data,
            }
        )
        return eid

    async def emit_event_async(self, event_type: str, data: dict[str, Any]) -> int:
        eid = self.emit_event(event_type, data)
        async with self._event_cond:
            self._event_cond.notify_all()
        return eid

    def get_events_after(self, after_id: int, limit: int = 200) -> list[dict[str, Any]]:
        return [e for e in self._events if e["id"] > after_id][:limit]

    async def wait_for_events(self, after_id: int, timeout: float = 15.0) -> list[dict[str, Any]]:
        existing = self.get_events_after(after_id)
        if existing:
            return existing
        try:
            async with self._event_cond:
                await asyncio.wait_for(
                    self._event_cond.wait_for(lambda: bool(self.get_events_after(after_id))),
                    timeout=timeout,
                )
            return self.get_events_after(after_id)
        except TimeoutError:
            return []

    def get_contacts(self) -> list[dict[str, Any]]:
        return list(self.contacts)

    def get_group_members(self, room_id: str) -> dict[str, Any] | None:
        return self.groups.get(room_id)

    def get_avatar(self, wx_id: str) -> tuple[bytes, str] | None:
        return self.avatars.get(wx_id)

    def resolve_media(self, msg_uid: str, tier: str = "full") -> dict[str, Any] | None:
        return self.media.get((msg_uid, tier))


# ============================================================================
# 1. process.py tests
# ============================================================================


def test_process_env_sanitization_strips_injection_and_proxy_vars() -> None:
    dirty_env = {
        "PATH": "/usr/bin:/bin",
        "LD_PRELOAD": "/tmp/evil.so",
        "LD_AUDIT": "/tmp/audit.so",
        "PROXYCHAINS_CONF_FILE": "/etc/proxychains4.conf",
        "http_proxy": "http://127.0.0.1:8080",
        "HTTPS_PROXY": "http://127.0.0.1:8080",
        "all_proxy": "socks5://127.0.0.1:1080",
        "WECHAT_PROXY": "socks5://10.0.0.2:1080",
        "LANG": "C.UTF-8",
    }
    clean = sanitize_wechat_env(
        dirty_env,
        display=":1",
        wechat_home="/var/lib/wechat",
        dbus_address="unix:path=/tmp/dbus-test",
    )

    for forbidden in (
        "LD_PRELOAD",
        "LD_AUDIT",
        "PROXYCHAINS_CONF_FILE",
        "http_proxy",
        "HTTPS_PROXY",
        "all_proxy",
        "WECHAT_PROXY",
    ):
        assert forbidden not in clean

    assert clean["DISPLAY"] == ":1"
    assert clean["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] == "1"
    assert clean["QT_ACCESSIBILITY"] == "1"
    assert clean["NO_AT_BRIDGE"] == "0"
    assert clean["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/tmp/dbus-test"
    assert clean["LANG"] == "C.UTF-8"

    with pytest.raises(RuntimeError, match="LD_PRELOAD"):
        verify_clean_wechat_env({"PATH": "/usr/bin", "LD_PRELOAD": "/lib/hack.so"})


def test_tun2socks_config_and_route_commands(tmp_path: Path) -> None:
    proxy = parse_proxy_url("socks5://alice:s3cr%27et@203.0.113.10:1080")
    assert proxy.host == "203.0.113.10"
    assert proxy.port == 1080
    assert proxy.username == "alice"
    assert proxy.password == "s3cr'et"

    yaml_text = generate_tun2socks_config(proxy, tun_name="tun0", tun_ipv4="198.18.0.1")
    assert "name: tun0" in yaml_text
    assert "port: 1080" in yaml_text
    assert "address: '203.0.113.10'" in yaml_text
    assert "username: 'alice'" in yaml_text
    assert "password: 's3cr''et'" in yaml_text

    mgr = Tun2SocksManager("socks5://203.0.113.10:1080", config_path=tmp_path / "tun.yaml")
    written = mgr.write_config("203.0.113.10")
    assert written.is_file()
    assert "203.0.113.10" in written.read_text(encoding="utf-8")

    cmds = build_tun_route_commands("203.0.113.10", "172.18.0.1", "eth0")
    assert ["ip", "route", "replace", "203.0.113.10/32", "via", "172.18.0.1", "dev", "eth0"] in cmds
    assert ["ip", "route", "replace", "0.0.0.0/1", "dev", "tun0"] in cmds
    assert ["ip", "route", "replace", "128.0.0.0/1", "dev", "tun0"] in cmds
    # Loopback CIDR must not be overridden onto default gateway
    assert not any("127.0.0.0/8" in c for c in cmds)

    with pytest.raises(ValueError, match="Unsupported WECHAT_PROXY scheme"):
        parse_proxy_url("http://127.0.0.1:8080")


def test_supervisor_commands_and_proxy_mode() -> None:
    cfg = SupervisorConfig(wechat_proxy="socks5://1.2.3.4:1080")
    sup = ProcessSupervisor(cfg)
    assert sup.proxy_mode == "tun2socks"
    assert sup.vnc_listen == "127.0.0.1:6080"

    xvnc_cmd = build_xvnc_cmd(cfg)
    assert "-localhost" in xvnc_cmd
    assert "1280x800" in xvnc_cmd
    assert "24" in xvnc_cmd

    ws_cmd = build_websockify_cmd(cfg)
    assert "127.0.0.1:6080" in ws_cmd
    assert "127.0.0.1:5901" in ws_cmd


# ============================================================================
# 2. atspi_tree.py & x11_input.py tests
# ============================================================================


def test_atspi_login_state_detection_all_states() -> None:
    assert detect_login_state(None, wechat_running=True) == "offline"
    assert detect_login_state(_make_main_chat_tree("张三"), wechat_running=False) == "offline"
    assert detect_login_state(_make_main_chat_tree("张三"), wechat_running=True) == "online"

    qr_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(role="label", name="微信扫码登录", bounds=(520, 200, 200, 30)),
            AtspiNode(role="image", name="二维码", bounds=(540, 260, 200, 200)),
            AtspiNode(role="push button", name="切换账号", bounds=(590, 500, 100, 32)),
        ],
    )
    assert detect_login_state(qr_tree, wechat_running=True) == "qr_ready"
    qr_target = find_relogin_or_qr_target(qr_tree)
    assert qr_target["kind"] == "qr_region"
    assert qr_target["bounds"] == (540, 260, 200, 200)
    assert qr_target["switch_account_center"] == (640, 516)

    relogin_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(role="push button", name="进入微信", bounds=(560, 420, 160, 40)),
            AtspiNode(role="push button", name="切换账号", bounds=(590, 480, 100, 30)),
        ],
    )
    assert detect_login_state(relogin_tree, wechat_running=True) == "qr_ready"
    relogin_target = find_relogin_or_qr_target(relogin_tree)
    assert relogin_target["kind"] == "relogin_button"
    assert relogin_target["center"] == (640, 440)

    confirm_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[AtspiNode(role="label", name="扫描成功，请在手机上确认登录", bounds=(500, 350, 280, 30))],
    )
    assert detect_login_state(confirm_tree, wechat_running=True) == "confirm_wait"

    sec_tree = AtspiNode(
        role="application",
        name="wechat",
        children=[AtspiNode(role="label", name="请完成安全验证", bounds=(500, 350, 240, 30))],
    )
    assert detect_login_state(sec_tree, wechat_running=True) == "security_verify"


def test_atspi_chat_title_normalization_and_controls() -> None:
    assert normalize_chat_title("项目群 (28)") == "项目群"
    assert normalize_chat_title("测试群（12）") == "测试群"
    assert titles_match("项目群 (28)", ["项目群"])
    assert titles_match("测试群 (12)", ["测试群 (12)"])
    assert not titles_match("老板", ["项目群"])

    tree = _make_main_chat_tree(
        "项目群 (28)",
        search_candidates=["项目群", "项目二群"],
        mention_candidates=["Alice", "Bob"],
    )
    assert read_active_chat_title(tree) == "项目群 (28)"
    assert find_search_input(tree) is not None
    assert [c.display_text for c in find_search_candidates(tree)] == ["项目群", "项目二群"]
    assert find_chat_input_box(tree) is not None
    assert find_send_button(tree) is not None

    mention = find_mention_popup_candidates(tree, "alice")
    assert mention is not None
    assert mention.display_text == "Alice"


def test_pillow_template_matcher_finds_button_and_rejects_missing() -> None:
    screen = Image.new("RGB", (240, 160), (245, 245, 245))
    draw = ImageDraw.Draw(screen)
    # Draw a distinctive modal confirm button at (100, 70) -> (160, 96)
    draw.rectangle((100, 70, 159, 95), fill=(7, 193, 96), outline=(5, 120, 60))
    draw.line((110, 82, 148, 82), fill=(255, 255, 255), width=3)

    template = screen.crop((100, 70, 160, 96))
    s_buf, t_buf = io.BytesIO(), io.BytesIO()
    screen.save(s_buf, format="PNG")
    template.save(t_buf, format="PNG")

    match = match_template_pillow(s_buf.getvalue(), t_buf.getvalue(), threshold=0.95)
    assert match is not None
    assert abs(match[0] - 130) <= 1
    assert abs(match[1] - 83) <= 1

    # Unrelated dark square template must not match
    other = Image.new("RGB", (60, 26), (10, 10, 10))
    o_buf = io.BytesIO()
    other.save(o_buf, format="PNG")
    assert match_template_pillow(s_buf.getvalue(), o_buf.getvalue(), threshold=0.92) is None


async def test_x11_clipboard_uri_and_jitter_helpers(tmp_path: Path) -> None:
    sample = tmp_path / "测试 视频.mp4"
    sample.write_bytes(b"mp4")

    uri_list = format_uri_list([sample]).decode("utf-8")
    assert uri_list.startswith("file:///")
    assert "%E6%B5%8B%E8%AF%95%20%E8%A7%86%E9%A2%91.mp4" in uri_list
    assert uri_list.endswith("\r\n")

    gnome = format_gnome_copied_files([sample]).decode("utf-8")
    assert gnome.startswith("copy\nfile:///")

    payloads = build_file_clipboard_payloads([sample])
    assert set(payloads.keys()) == {"text/uri-list", "x-special/gnome-copied-files"}
    assert normalize_key_name("enter") == "Return"
    assert normalize_key_name("esc") == "Escape"
    assert await micro_jitter(1, 2, enabled=False) == 0.0


# ============================================================================
# 3. ui_queue.py tests
# ============================================================================


async def test_ui_queue_serial_lock_prevents_concurrent_focus_contention() -> None:
    atspi = FakeAtspiBackend(_make_main_chat_tree("项目群 (28)"))
    x11 = FakeX11Backend()
    watcher = FakeDBWatcher()
    watcher.targets["room1@chatroom"] = {
        "thread_id": "room1@chatroom",
        "search_term": "项目群",
        "expected_titles": ["项目群"],
        "is_group": True,
    }
    watcher.outbound_delay = 0.03

    in_flight = 0
    max_concurrent = 0
    order: list[str] = []

    orig_wait = watcher.wait_for_outbound_message

    async def tracked_wait(thread_id: str, after_local_id: int, timeout: float = 8.0) -> dict[str, Any] | None:
        nonlocal in_flight, max_concurrent
        in_flight += 1
        max_concurrent = max(max_concurrent, in_flight)
        order.append(f"start:{after_local_id}")
        try:
            return await orig_wait(thread_id, after_local_id, timeout=timeout)
        finally:
            order.append(f"end:{after_local_id}")
            in_flight -= 1

    watcher.wait_for_outbound_message = tracked_wait  # type: ignore[method-assign]

    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )

    results = await asyncio.gather(
        queue.send_text("room1@chatroom", "msg-1"),
        queue.send_text("room1@chatroom", "msg-2"),
        queue.send_text("room1@chatroom", "msg-3"),
    )

    assert max_concurrent == 1
    assert [r["local_id"] for r in results] == [1, 2, 3]
    assert order == ["start:0", "end:0", "start:1", "end:1", "start:2", "end:2"]
    assert queue.queue_depth == 0


async def test_ui_queue_target_mismatch_aborts_with_zero_body_paste_and_zero_return(tmp_path: Path) -> None:
    """CRITICAL ANTI-WRONG-CHAT TEST: mismatched top-bar title aborts cleanly with 409."""
    # Even after searching and clicking candidate, top bar remains on the wrong chat ("老板")!
    atspi = FakeAtspiBackend(_make_main_chat_tree("老板", search_candidates=["项目群"]))
    x11 = FakeX11Backend()
    watcher = FakeDBWatcher()
    watcher.targets["room1@chatroom"] = {
        "thread_id": "room1@chatroom",
        "search_term": "项目群",
        "expected_titles": ["项目群"],
        "is_group": True,
    }

    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )

    secret_body = "TOP_SECRET_MUST_NEVER_BE_PASTED"
    with pytest.raises(UIQueueError) as exc_info:
        await queue.send_text("room1@chatroom", secret_body)

    assert exc_info.value.code == "target_mismatch"
    assert exc_info.value.status_code == 409

    # Must have pressed Escape on abort
    assert ("key_press", "Escape") in x11.events
    # Secret message body MUST NEVER have been written to clipboard or sent via Return
    assert all(payload != secret_body for op, payload in x11.events if op == "clipboard_text")
    assert all(payload != "Return" for op, payload in x11.events if op == "key_press")

    # Verify media send also enforces anti-wrong-chat with zero image/file clipboard & zero Return
    x11.events.clear()
    img_path = tmp_path / "secret.png"
    img_path.write_bytes(_make_png_bytes())

    with pytest.raises(UIQueueError) as media_exc:
        await queue.send_media("room1@chatroom", "image", img_path)

    assert media_exc.value.code == "target_mismatch"
    assert media_exc.value.status_code == 409
    assert ("key_press", "Escape") in x11.events
    assert not any(op in {"clipboard_png", "clipboard_files"} for op, _ in x11.events)
    assert all(payload != "Return" for op, payload in x11.events if op == "key_press")


async def test_ui_queue_group_true_mention_quote_and_db_confirmation() -> None:
    atspi = FakeAtspiBackend(_make_main_chat_tree("项目群 (28)"))
    x11 = FakeX11Backend()
    watcher = FakeDBWatcher()
    watcher.targets["room1@chatroom"] = {
        "thread_id": "room1@chatroom",
        "search_term": "项目群",
        "expected_titles": ["项目群"],
        "is_group": True,
    }

    # Simulate '@' popup appearing as soon as UIQueue types "@Alice"
    def on_x11_event(op: str, payload: Any) -> None:
        if op == "type_text" and payload == "@Alice":
            atspi.root = _make_main_chat_tree("项目群 (28)", mention_candidates=["Alice", "Bob"])

    x11.on_event = on_x11_event

    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )

    res = await queue.send_text(
        "room1@chatroom",
        "请看一下文档",
        quote_prefix="「Bob: 下午评审」\n------\n",
        mentions=[{"wxid": "wxid_alice", "display_name": "Alice"}],
    )

    assert res == {
        "ok": True,
        "thread_id": "room1@chatroom",
        "local_id": 1,
        "svr_id": "900001",
        "msg_uid": "room1@chatroom:1",
    }
    assert ("type_text", "@Alice") in x11.events
    assert "Alice" in atspi.clicked_nodes
    assert ("clipboard_text", "「Bob: 下午评审」\n------\n请看一下文档") in x11.events
    assert ("hotkey", ("ctrl", "v")) in x11.events
    assert ("key_press", "Return") in x11.events


async def test_ui_queue_media_clipboard_routing_image_vs_animated_vs_video(tmp_path: Path) -> None:
    atspi = FakeAtspiBackend(_make_main_chat_tree("张三"))
    x11 = FakeX11Backend()
    watcher = FakeDBWatcher()
    watcher.targets["wxid_zs"] = {
        "thread_id": "wxid_zs",
        "search_term": "wxid_zs",
        "expected_titles": ["张三"],
        "is_group": False,
    }

    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )

    # 1. Static JPEG image -> pasted directly via set_clipboard_files (no Pillow PNG bitmap re-encoding!) + caption
    jpg_path = tmp_path / "photo.jpg"
    Image.new("RGB", (40, 40), (10, 20, 200)).save(jpg_path, format="JPEG")
    res_img = await queue.send_media("wxid_zs", "image", jpg_path, caption="看图")
    assert res_img["ok"] is True
    assert x11.last_png is None
    assert x11.last_files == [jpg_path.resolve()]
    assert ("clipboard_text", "看图") in x11.events

    # 2. Animated GIF sticker -> routed via set_clipboard_files (never flattened to static PNG)
    x11.events.clear()
    gif_path = _make_animated_gif(tmp_path / "anim.gif")
    res_gif = await queue.send_media("wxid_zs", "sticker", gif_path)
    assert res_gif["ok"] is True
    assert any(op == "clipboard_files" for op, _ in x11.events)
    assert not any(op == "clipboard_png" for op, _ in x11.events)

    # 3. Video file -> routed via set_clipboard_files
    x11.events.clear()
    mp4_path = tmp_path / "clip.mp4"
    mp4_path.write_bytes(b"\x00\x00\x00\x18ftypmp42")
    res_vid = await queue.send_media("wxid_zs", "video", mp4_path)
    assert res_vid["ok"] is True
    assert x11.last_files == [mp4_path.resolve()]
    assert ("hotkey", ("ctrl", "v")) in x11.events
    assert ("key_press", "Return") in x11.events


async def test_ui_queue_db_confirm_timeout() -> None:
    atspi = FakeAtspiBackend(_make_main_chat_tree("张三"))
    x11 = FakeX11Backend()
    watcher = FakeDBWatcher()
    watcher.targets["wxid_zs"] = {
        "thread_id": "wxid_zs",
        "search_term": "wxid_zs",
        "expected_titles": ["张三"],
        "is_group": False,
    }
    watcher.timeout_outbound = True

    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=0.05,
    )
    with pytest.raises(UIQueueError) as exc_info:
        await queue.send_text("wxid_zs", "hello")
    assert exc_info.value.code == "db_confirm_timeout"
    assert exc_info.value.status_code == 504


# ============================================================================
# 4. server.py HTTP + SSE integration tests
# ============================================================================


@pytest.fixture
async def wechatd_env(tmp_path: Path):
    atspi = FakeAtspiBackend(_make_main_chat_tree("项目群 (28)"))
    screen_png = _make_png_bytes(120, 90, (20, 120, 220))
    x11 = FakeX11Backend(screen_png=screen_png)
    watcher = FakeDBWatcher()
    watcher.targets["room1@chatroom"] = {
        "thread_id": "room1@chatroom",
        "search_term": "项目群",
        "expected_titles": ["项目群"],
        "is_group": True,
    }
    watcher.contacts = [
        {"wxid": "room1@chatroom", "nickname": "项目群", "remark": "", "is_group": True},
        {"wxid": "wxid_zs", "nickname": "张三", "remark": "老张", "is_group": False},
    ]
    watcher.groups["room1@chatroom"] = {
        "room_id": "room1@chatroom",
        "title": "项目群",
        "members": [{"wxid": "wxid_alice", "nickname": "Alice", "display_name": "Alice", "avatar_url": ""}],
    }
    watcher.avatars["wxid_zs"] = (b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")

    # Plain media file (200 bytes)
    plain_file = tmp_path / "doc.bin"
    plain_payload = bytes(range(200))
    plain_file.write_bytes(plain_payload)
    watcher.media[("room1@chatroom:10", "full")] = {
        "path": str(plain_file),
        "is_dat": False,
        "mime": "application/octet-stream",
    }

    # Encrypted V3 XOR .dat image (JPEG header + 200 bytes payload)
    raw_jpg = b"\xff\xd8\xff\xe0" + bytes((i * 7) % 256 for i in range(196))
    xor_key = 0x5A
    dat_file = tmp_path / "photo.dat"
    dat_file.write_bytes(bytes(b ^ xor_key for b in raw_jpg))
    watcher.media[("room1@chatroom:11", "full")] = {
        "path": str(dat_file),
        "is_dat": True,
        "mime": "image/jpeg",
    }

    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )

    token = "test-secret-token-32bytes"
    staging_dir = tmp_path / "staging"
    server = WeChatdServer(
        token=token,
        watcher=watcher,
        ui_queue=queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=staging_dir,
        keepalive_interval=0.5,
    )
    await server.start()
    assert server.bound_port is not None
    base_url = f"http://127.0.0.1:{server.bound_port}"

    try:
        yield {
            "base_url": base_url,
            "token": token,
            "headers": {"Authorization": f"Bearer {token}"},
            "atspi": atspi,
            "x11": x11,
            "ui_queue": queue,
            "watcher": watcher,
            "staging_dir": staging_dir,
            "plain_payload": plain_payload,
            "raw_jpg": raw_jpg,
            "screen_png": screen_png,
            "tmp_path": tmp_path,
        }
    finally:
        await server.stop()


async def test_server_auth_status_login_screen_contacts_groups_avatars(wechatd_env: dict[str, Any]) -> None:
    base = wechatd_env["base_url"]
    headers = wechatd_env["headers"]

    async with aiohttp.ClientSession() as session:
        # Missing & wrong bearer token -> 401
        async with session.get(f"{base}/v1/status") as r1:
            assert r1.status == 401
            assert (await r1.json())["error"] == "unauthorized"

        async with session.get(f"{base}/v1/status", headers={"Authorization": "Bearer wrong"}) as r2:
            assert r2.status == 401

        # GET /v1/status
        async with session.get(f"{base}/v1/status", headers=headers) as r:
            assert r.status == 200
            data = await r.json()
            assert data["ok"] is True
            assert data["login_state"] == "online"
            assert data["wxid"] == "wxid_self_001"
            assert data["db_ready"] is True
            assert data["vnc_listen"] == "127.0.0.1:6080"
            assert data["proxy_mode"] == "direct"
            assert isinstance(data["uptime_sec"], float)

        # POST /v1/auth/login
        async with session.post(f"{base}/v1/auth/login", headers=headers) as r:
            assert r.status == 200
            body = await r.json()
            assert body["ok"] is True
            assert body["action"] == "already_online"
            assert base64.b64decode(body["image_png_b64"]) == wechatd_env["screen_png"]

        # GET /v1/auth/screen
        async with session.get(f"{base}/v1/auth/screen", headers=headers) as r:
            assert r.status == 200
            assert r.content_type == "image/png"
            assert await r.read() == wechatd_env["screen_png"]

        # GET /v1/contacts
        async with session.get(f"{base}/v1/contacts", headers=headers) as r:
            assert r.status == 200
            assert len((await r.json())["contacts"]) == 2

        # GET /v1/groups/{room_id}/members
        async with session.get(f"{base}/v1/groups/room1@chatroom/members", headers=headers) as r:
            assert r.status == 200
            g = await r.json()
            assert g["room_id"] == "room1@chatroom"
            assert g["members"][0]["wxid"] == "wxid_alice"

        async with session.get(f"{base}/v1/groups/missing@chatroom/members", headers=headers) as r:
            assert r.status == 404

        # GET /v1/avatars/{wx_id}
        async with session.get(f"{base}/v1/avatars/wxid_zs", headers=headers) as r:
            assert r.status == 200
            assert r.content_type == "image/jpeg"
            assert (await r.read()).startswith(b"\xff\xd8\xff")

        async with session.get(f"{base}/v1/avatars/wxid_missing", headers=headers) as r:
            assert r.status == 404


async def test_server_sse_events_replay_and_live_push(wechatd_env: dict[str, Any]) -> None:
    base = wechatd_env["base_url"]
    headers = wechatd_env["headers"]
    watcher: FakeDBWatcher = wechatd_env["watcher"]

    watcher.emit_event("message.created", {"msg_uid": "room1@chatroom:1", "text": "backlog"})

    received: list[dict[str, Any]] = []

    async def push_live() -> None:
        await asyncio.sleep(0.05)
        await watcher.emit_event_async("message.created", {"msg_uid": "room1@chatroom:2", "text": "live"})

    pusher = asyncio.create_task(push_live())
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/v1/events?after=0", headers=headers) as resp:
                assert resp.status == 200
                assert resp.content_type == "text/event-stream"
                cur: dict[str, str] = {}
                async for raw_line in resp.content:
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                    if not line:
                        if "data" in cur:
                            received.append(json.loads(cur["data"]))
                            cur = {}
                            if len(received) >= 2:
                                break
                        continue
                    if line.startswith(":"):
                        continue
                    k, _, v = line.partition(":")
                    cur[k.strip()] = v.strip()
    finally:
        await pusher

    assert len(received) == 2
    assert received[0]["id"] == 1
    assert received[0]["type"] == "message.created"
    assert received[0]["data"]["text"] == "backlog"
    assert received[1]["id"] == 2
    assert received[1]["data"]["text"] == "live"


async def test_server_media_full_and_range_206_for_plain_and_dat(wechatd_env: dict[str, Any]) -> None:
    base = wechatd_env["base_url"]
    headers = wechatd_env["headers"]
    plain_payload: bytes = wechatd_env["plain_payload"]
    raw_jpg: bytes = wechatd_env["raw_jpg"]

    async with aiohttp.ClientSession() as session:
        # Plain full
        async with session.get(f"{base}/v1/media/room1@chatroom:10?tier=full", headers=headers) as r:
            assert r.status == 200
            assert r.headers["Accept-Ranges"] == "bytes"
            assert await r.read() == plain_payload

        # Plain Range: bytes=10-49 -> 206 Partial Content
        async with session.get(
            f"{base}/v1/media/room1@chatroom:10?tier=full",
            headers={**headers, "Range": "bytes=10-49"},
        ) as r:
            assert r.status == 206
            assert r.headers["Content-Range"] == "bytes 10-49/200"
            assert r.headers["Content-Length"] == "40"
            assert await r.read() == plain_payload[10:50]

        # Encrypted .dat V3 full decryption
        async with session.get(f"{base}/v1/media/room1@chatroom:11?tier=full", headers=headers) as r:
            assert r.status == 200
            assert r.content_type == "image/jpeg"
            assert await r.read() == raw_jpg

        # Encrypted .dat V3 Range: bytes=10-49 -> 206 Partial Content
        async with session.get(
            f"{base}/v1/media/room1@chatroom:11?tier=full",
            headers={**headers, "Range": "bytes=10-49"},
        ) as r:
            assert r.status == 206
            assert r.content_type == "image/jpeg"
            assert r.headers["Content-Range"] == "bytes 10-49/200"
            assert r.headers["Content-Length"] == "40"
            assert await r.read() == raw_jpg[10:50]

        # Out-of-bounds range -> 416
        async with session.get(
            f"{base}/v1/media/room1@chatroom:11?tier=full",
            headers={**headers, "Range": "bytes=500-600"},
        ) as r:
            assert r.status == 416


async def test_server_send_text_and_send_media_json_and_multipart(wechatd_env: dict[str, Any]) -> None:
    base = wechatd_env["base_url"]
    headers = wechatd_env["headers"]
    tmp_path: Path = wechatd_env["tmp_path"]
    staging_dir: Path = wechatd_env["staging_dir"]
    atspi: FakeAtspiBackend = wechatd_env["atspi"]
    x11: FakeX11Backend = wechatd_env["x11"]

    async with aiohttp.ClientSession() as session:
        # 1. POST /v1/send/text -> 200
        async with session.post(
            f"{base}/v1/send/text",
            headers=headers,
            json={"thread_id": "room1@chatroom", "text": "hello world", "quote_prefix": "", "mentions": []},
        ) as r:
            assert r.status == 200
            body = await r.json()
            assert body["ok"] is True
            assert body["thread_id"] == "room1@chatroom"
            assert body["local_id"] == 1
            assert body["svr_id"] == "900001"

        # 2. POST /v1/send/media JSON mode (shared staging volume) -> 200
        staged_png = tmp_path / "shared_image.png"
        staged_png.write_bytes(_make_png_bytes(48, 48))
        async with session.post(
            f"{base}/v1/send/media",
            headers=headers,
            json={
                "thread_id": "room1@chatroom",
                "kind": "image",
                "file_path": str(staged_png),
                "filename": "shared_image.png",
                "caption": "json caption",
            },
        ) as r:
            assert r.status == 200
            body = await r.json()
            assert body["ok"] is True
            assert body["local_id"] == 2
            assert x11.last_png is None
            assert x11.last_files == [staged_png.resolve()]

        # 3. POST /v1/send/media multipart/form-data mode -> exact Chinese/Unicode basename & zero staging leak
        form = aiohttp.FormData()
        form.add_field("thread_id", "room1@chatroom")
        form.add_field("kind", "file")
        form.add_field("caption", "uploaded xlsx")
        form.add_field(
            "file",
            b"PK\x03\x04fake-xlsx-content",
            filename="2026财务报表.xlsx",
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        async with session.post(f"{base}/v1/send/media", headers=headers, data=form) as r:
            assert r.status == 200
            body = await r.json()
            assert body["ok"] is True
            assert x11.last_files is not None
            assert x11.last_files[0].name == "2026财务报表.xlsx"
            assert not x11.last_files[0].name.startswith("wxup_")
        assert list(staging_dir.iterdir()) == []

        # 4. Target mismatch over HTTP -> 409 Conflict
        atspi.root = _make_main_chat_tree("无关联系人")
        async with session.post(
            f"{base}/v1/send/text",
            headers=headers,
            json={"thread_id": "room1@chatroom", "text": "should abort"},
        ) as r:
            assert r.status == 409
            err = await r.json()
            assert err["ok"] is False
            assert err["error"] == "target_mismatch"


def test_load_daemon_config_reads_config_example_toml_and_env_overrides() -> None:
    from wechat_box.__main__ import load_daemon_config

    example_path = Path(__file__).resolve().parent.parent / "config.example.toml"
    cfg = load_daemon_config(env={}, config_path=example_path)
    assert cfg.display == ":1"
    assert cfg.vnc_geometry == "1280x800"
    assert cfg.wechat_bin == "/opt/wechat/wechat"
    assert cfg.wechat_home == Path("/var/lib/wechat")
    assert cfg.sock_path == Path("/run/wxbridge/wechatd.sock")
    assert cfg.token_file == Path("/run/wxbridge/token")
    assert cfg.staging_dir == Path("/run/wxbridge/staging")
    assert cfg.db_keys_path == Path("/var/lib/wechat/db_keys.json")
    assert cfg.jitter_min_ms == 25.0
    assert cfg.jitter_max_ms == 55.0
    assert cfg.switch_settle_sec == pytest.approx(0.22)
    assert cfg.mention_settle_sec == pytest.approx(0.25)
    assert cfg.db_confirm_timeout == 12.0
    assert cfg.media_wait_timeout == 15.0
    assert cfg.wal_poll_interval == 0.5
    assert cfg.event_ring_capacity == 10000

    # Environment overrides take precedence over TOML values
    overridden = load_daemon_config(
        env={
            "WXBRIDGE_CONFIG": str(example_path),
            "VNC_GEOMETRY": "1440x900",
            "UI_JITTER_MIN_MS": "15",
            "UI_DB_CONFIRM_TIMEOUT": "20",
            "MEDIA_WAIT_TIMEOUT": "5",
            "LOG_LEVEL": "debug",
        }
    )
    assert overridden.vnc_geometry == "1440x900"
    assert overridden.jitter_min_ms == 15.0
    assert overridden.db_confirm_timeout == 20.0
    assert overridden.media_wait_timeout == 5.0
    assert overridden.log_level == "DEBUG"


def test_daemon_wires_real_sqlcipher_pool_and_db_watcher(tmp_path: Path) -> None:
    from wechat_box.__main__ import DaemonConfig, WeChatBoxDaemon, discover_db_storage_dir

    wechat_home = tmp_path / "wechat_home"
    db_storage = wechat_home / "xwechat_files" / "wxid_demo_123" / "db_storage"
    db_storage.mkdir(parents=True)
    assert discover_db_storage_dir(wechat_home) == db_storage

    cfg = DaemonConfig(
        wechat_home=wechat_home,
        sock_path=None,
        tcp_host="127.0.0.1",
        tcp_port=0,
        token="daemon-test-token",
        staging_dir=tmp_path / "staging",
    )
    daemon = WeChatBoxDaemon(cfg)
    try:
        assert daemon._pool.db_storage_dir == db_storage
        assert daemon._watcher.media_root == db_storage.parent
        assert daemon.server is not None
    finally:
        daemon._watcher._event_conn.close()
        daemon._pool.close()


# ============================================================================
# 5. Native Voice Message Recording (PulseAudio virtual mic + UIQueue.send_voice)
# ============================================================================


def _make_test_wav(path: Path, duration_sec: float = 1.5, sample_rate: int = 16000) -> Path:
    import wave

    n_frames = int(round(duration_sec * sample_rate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x10\x00" * n_frames)
    return path


def test_pulseaudio_virtual_mic_commands_and_env() -> None:
    from wechat_box.process import build_pulseaudio_setup_commands

    cmds = build_pulseaudio_setup_commands(sink_name="wx_spk", source_name="wx_mic")
    assert any("module-null-sink" in c and "sink_name=wx_spk" in c for c in cmds)
    assert any(
        "module-remap-source" in c and "master=wx_spk.monitor" in c and "source_name=wx_mic" in c
        for c in cmds
    )
    assert ["pactl", "set-default-source", "wx_mic"] in cmds

    clean = sanitize_wechat_env(
        {"PATH": "/usr/bin", "LD_PRELOAD": "/tmp/evil.so"},
        display=":1",
        wechat_home="/var/lib/wechat",
        pulse_source="wx_mic",
    )
    assert clean["PULSE_SOURCE"] == "wx_mic"
    assert "LD_PRELOAD" not in clean


def test_atspi_find_voice_button_excludes_voip_call_and_dictation() -> None:
    from wechat_box.atspi_tree import find_voice_button

    # Tree containing top-bar VoIP "语音聊天" + dictation "语音输入" -> MUST NOT match either!
    no_ptt_tree = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="push button", name="语音聊天", bounds=(1120, 22, 32, 32)),
            AtspiNode(role="push button", name="视频聊天", bounds=(1160, 22, 32, 32)),
            AtspiNode(role="push button", name="语音输入", bounds=(460, 590, 28, 28)),
        ],
    )
    assert find_voice_button(no_ptt_tree) is None

    # Tree with WeChat 4.1.13+ "按住说话" / "发送语音" button in composer pane -> matches!
    ptt_tree = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="push button", name="语音聊天", bounds=(1120, 22, 32, 32)),
            AtspiNode(role="push button", name="语音输入", bounds=(460, 590, 28, 28)),
            AtspiNode(role="push button", name="发送语音", bounds=(1090, 740, 48, 34)),
        ],
    )
    btn = find_voice_button(ptt_tree)
    assert btn is not None
    assert btn.center == (1114, 757)


async def test_ui_queue_send_voice_hold_play_release_and_exception_cleanup(tmp_path: Path) -> None:
    wav_path = _make_test_wav(tmp_path / "voice.wav", duration_sec=1.5)

    def _make_voice_tree(title: str) -> AtspiNode:
        tree = _make_main_chat_tree(title)
        tree.children.append(AtspiNode(role="push button", name="按住说话", bounds=(1090, 740, 48, 34)))
        return tree

    atspi = FakeAtspiBackend(_make_voice_tree("项目群 (28)"))
    x11 = FakeX11Backend()

    # Add mouse_down / mouse_up recording onto FakeX11Backend instance if not already defined
    async def _mouse_down(x: int, y: int, *, button: int = 1) -> None:
        await x11._record("mouse_down", (x, y, button))

    async def _mouse_up(*, button: int = 1) -> None:
        await x11._record("mouse_up", button)

    x11.mouse_down = _mouse_down  # type: ignore[attr-defined]
    x11.mouse_up = _mouse_up  # type: ignore[attr-defined]

    watcher = FakeDBWatcher()
    watcher.targets["room1@chatroom"] = {
        "thread_id": "room1@chatroom",
        "search_term": "项目群",
        "expected_titles": ["项目群"],
        "is_group": True,
    }

    class FakeAudioPlayer:
        def __init__(self) -> None:
            self.fail = False

        async def play_wav(self, path: Path) -> None:
            await x11._record("play_wav", path.name)
            if self.fail:
                raise RuntimeError("paplay device error")

    player = FakeAudioPlayer()
    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        audio_player=player,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        voice_pre_roll_sec=0.0,
        voice_post_roll_sec=0.0,
    )

    # 1. Happy path: strict ordering mouse_down -> play_wav -> mouse_up -> DB confirm
    res = await queue.send_voice("room1@chatroom", wav_path)
    assert res["ok"] is True
    assert res["local_id"] == 1
    ops = [op for op, _ in x11.events]
    assert ops.index("mouse_down") < ops.index("play_wav") < ops.index("mouse_up")

    # 2. Exception safety: if play_wav raises, mouse_up MUST still run in finally!
    x11.events.clear()
    player.fail = True
    with pytest.raises(RuntimeError, match="paplay device error"):
        await queue.send_voice("room1@chatroom", wav_path)
    assert [op for op, _ in x11.events] == ["mouse_down", "play_wav", "mouse_up"]

    # 3. Anti-wrong-chat: mismatched title aborts with 409, zero mouse_down and zero play_wav!
    x11.events.clear()
    player.fail = False
    atspi.root = _make_voice_tree("错误群聊")
    with pytest.raises(UIQueueError) as exc_info:
        await queue.send_voice("room1@chatroom", wav_path)
    assert exc_info.value.code == "target_mismatch"
    assert exc_info.value.status_code == 409
    assert ("key_press", "Escape") in x11.events
    assert not any(op in {"mouse_down", "play_wav"} for op, _ in x11.events)


async def test_server_send_voice_json_multipart_and_unavailable_501(wechatd_env: dict[str, Any]) -> None:
    base = wechatd_env["base_url"]
    headers = wechatd_env["headers"]
    tmp_path: Path = wechatd_env["tmp_path"]
    staging_dir: Path = wechatd_env["staging_dir"]
    atspi: FakeAtspiBackend = wechatd_env["atspi"]
    x11: FakeX11Backend = wechatd_env["x11"]
    ui_queue: UIQueue = wechatd_env["ui_queue"]

    played: list[str] = []

    class _Player:
        async def play_wav(self, path: Path) -> None:
            played.append(path.name)

    ui_queue._audio_player = _Player()  # type: ignore[attr-defined]
    ui_queue._voice_pre_roll_sec = 0.0  # type: ignore[attr-defined]
    ui_queue._voice_post_roll_sec = 0.0  # type: ignore[attr-defined]

    wav_file = _make_test_wav(tmp_path / "clip.wav", duration_sec=1.3)

    async with aiohttp.ClientSession() as session:
        # 1. Without voice button in AT-SPI2 tree -> 501 voice_unavailable
        async with session.post(
            f"{base}/v1/send/voice",
            headers=headers,
            json={"thread_id": "room1@chatroom", "file_path": str(wav_file)},
        ) as r:
            assert r.status == 501
            err = await r.json()
            assert err["error"] == "voice_unavailable"

        # 2. Add WeChat 4.1.13+ voice button -> JSON & multipart both succeed (200)
        assert atspi.root is not None
        atspi.root.children.append(AtspiNode(role="push button", name="发送语音", bounds=(1090, 740, 48, 34)))

        async with session.post(
            f"{base}/v1/send/voice",
            headers=headers,
            json={"thread_id": "room1@chatroom", "file_path": str(wav_file)},
        ) as r:
            assert r.status == 200
            body = await r.json()
            assert body["ok"] is True
            assert played == ["clip.wav"]
            assert any(op == "mouse_down" for op, _ in x11.events)
            assert any(op == "mouse_up" for op, _ in x11.events)

        form = aiohttp.FormData()
        form.add_field("thread_id", "room1@chatroom")
        form.add_field("file", wav_file.read_bytes(), filename="seg1.wav", content_type="audio/wav")
        async with session.post(f"{base}/v1/send/voice", headers=headers, data=form) as r:
            assert r.status == 200
            body = await r.json()
            assert body["ok"] is True
            assert played[-1] == "seg1.wav"
        assert list(staging_dir.iterdir()) == []


# ============================================================================
# 6. Manual 1v1 Red Packet & Transfer Claiming (AT-SPI2 + Pillow Orange Fallback + Modal Screenshot)
# ============================================================================


def test_atspi_and_pillow_orange_payment_bubble_and_modal_inspection() -> None:
    from wechat_box.atspi_tree import (
        find_orange_payment_bubble_pillow,
        find_payment_bubble,
        inspect_payment_modal,
    )

    tree = _make_main_chat_tree("老张")
    tree.children.extend(
        [
            AtspiNode(role="panel", name="￥66.00 待你收款", bounds=(410, 260, 230, 82)),
            AtspiNode(role="panel", name="￥88.00 待你收款", bounds=(410, 420, 230, 82)),
        ]
    )
    # Must pick bottom-most matching bubble in message viewport
    bubble = find_payment_bubble(tree, kind="transfer", hint_texts=["88.00"])
    assert bubble is not None and bubble.center == (525, 461)

    # Pure-Pillow canvas fallback: draw two WeChat orange cards (#FA9D3B) on a chat screenshot
    canvas = Image.new("RGB", (1280, 800), (237, 237, 237))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((420, 220, 640, 295), fill=(250, 157, 59))
    draw.rectangle((420, 450, 640, 525), fill=(250, 157, 59))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    pt = find_orange_payment_bubble_pillow(buf.getvalue())
    assert pt is not None
    assert 480 <= pt[0] <= 580 and 465 <= pt[1] <= 510

    # Modal inspection: unsupported desktop notice vs actionable confirm button
    restricted_modal = AtspiNode(
        role="application",
        name="wechat",
        children=[AtspiNode(role="dialog", name="提示", children=[AtspiNode(role="label", name="当前红包请在手机上查看")])],
    )
    res_un = inspect_payment_modal(restricted_modal, kind="red_packet")
    assert res_un["state"] == "unsupported_on_desktop"

    action_modal = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="dialog",
                name="转账详情",
                children=[AtspiNode(role="push button", name="确认收款", bounds=(580, 510, 120, 38))],
            )
        ],
    )
    res_act = inspect_payment_modal(action_modal, kind="transfer")
    assert res_act["state"] == "actionable"
    assert res_act["button"].center == (640, 529)


async def test_ui_queue_and_server_claim_payment_flows(wechatd_env: dict[str, Any]) -> None:
    base = wechatd_env["base_url"]
    headers = wechatd_env["headers"]
    atspi: FakeAtspiBackend = wechatd_env["atspi"]
    x11: FakeX11Backend = wechatd_env["x11"]
    watcher: FakeDBWatcher = wechatd_env["watcher"]

    watcher.targets["wxid_zs"] = {
        "thread_id": "wxid_zs",
        "search_term": "老张",
        "expected_titles": ["老张", "张三"],
        "is_group": False,
    }

    async def _fake_wait_claim(
        thread_id: str,
        after_local_id: int,
        *,
        kind: str,
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        return {"confirmed": True, "local_id": after_local_id + 1, "svr_id": "99501", "summary": "[转账已收款] ￥88.00"}

    watcher.wait_for_payment_claim = _fake_wait_claim  # type: ignore[attr-defined]

    # 1. Group thread_id rejected with 400 group_payment_unsupported
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{base}/v1/pay/claim",
            headers=headers,
            json={"thread_id": "room1@chatroom", "kind": "red_packet", "hint_texts": ["恭喜发财"]},
        ) as r:
            assert r.status == 400
            err = await r.json()
            assert err["error"] == "group_payment_unsupported"

        # 2. 1v1 transfer claim: click bubble -> modal opens -> click "确认收款" -> Escape -> claimed!
        base_tree = _make_main_chat_tree("老张")
        base_tree.children.append(AtspiNode(role="panel", name="￥88.00 待你收款", bounds=(410, 420, 230, 82)))
        atspi.root = base_tree

        def _on_x11(op: str, payload: Any) -> None:
            # Clicking bubble at (525, 461) opens transfer confirmation dialog
            if op == "click" and payload[:2] == (525, 461):
                modal_tree = _make_main_chat_tree("老张")
                modal_tree.children.append(
                    AtspiNode(
                        role="dialog",
                        name="转账",
                        children=[AtspiNode(role="push button", name="确认收款", bounds=(580, 510, 120, 38))],
                    )
                )
                atspi.root = modal_tree

        atspi.allow_native_click = False
        x11.on_event = _on_x11

        async with session.post(
            f"{base}/v1/pay/claim",
            headers=headers,
            json={"thread_id": "wxid_zs", "kind": "transfer", "svr_id": "50050", "hint_texts": ["￥88.00"]},
        ) as r:
            assert r.status == 200
            res = await r.json()
            assert res["ok"] is True
            assert res["status"] == "claimed"
            assert res["confirmed"] is True
            assert "88.00" in res["summary"]
            assert ("key_press", "Escape") in x11.events

        # 3. 1v1 red packet where Linux WeChat pops up "请在手机上查看" -> returns unsupported_on_desktop without screenshot payload!
        rp_tree = _make_main_chat_tree("老张")
        rp_tree.children.append(AtspiNode(role="panel", name="大吉大利 微信红包", bounds=(410, 440, 230, 82)))
        atspi.root = rp_tree

        def _on_x11_restricted(op: str, payload: Any) -> None:
            if op == "click" and payload[:2] == (525, 481):
                m_tree = _make_main_chat_tree("老张")
                m_tree.children.append(
                    AtspiNode(
                        role="dialog",
                        name="微信红包",
                        children=[AtspiNode(role="label", name="当前版本暂不支持，请在手机上查看")],
                    )
                )
                atspi.root = m_tree

        x11.on_event = _on_x11_restricted
        async with session.post(
            f"{base}/v1/pay/claim",
            headers=headers,
            json={"thread_id": "wxid_zs", "kind": "red_packet", "svr_id": "50052", "hint_texts": ["大吉大利"]},
        ) as r:
            assert r.status == 200
            res = await r.json()
            assert res["status"] == "unsupported_on_desktop"
            assert res["confirmed"] is False
            assert "请在手机上查看" in res["message"]
            assert "image_png_b64" not in res


async def test_atspi_pillow_outgoing_bubble_and_server_revoke_flows(wechatd_env: dict[str, Any]) -> None:
    from wechat_box.atspi_tree import (
        find_context_menu_revoke_item,
        find_outgoing_bubble_pillow,
        find_outgoing_message_bubble,
    )

    # 1. AT-SPI2 & Pillow outgoing right-side bubble detection + context menu item safety
    tree = _make_main_chat_tree("老张")
    tree.children.extend(
        [
            AtspiNode(role="panel", name="对方左气泡", bounds=(390, 250, 180, 44)),
            AtspiNode(role="panel", name="第一条自发", bounds=(920, 340, 210, 44)),
            AtspiNode(role="panel", name="第二条自发", bounds=(920, 430, 210, 44)),
        ]
    )
    b_latest = find_outgoing_message_bubble(tree, hint_text="第二条自发", outbound_offset=0)
    assert b_latest is not None and b_latest.center == (1025, 452)
    b_prev = find_outgoing_message_bubble(tree, hint_text="", outbound_offset=1)
    assert b_prev is not None and b_prev.center == (1025, 362)

    # Pure-Pillow #95EC69 green right-side bubbles (with left white incoming bubble ignored)
    canvas = Image.new("RGB", (1280, 800), (237, 237, 237))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((400, 220, 580, 268), fill=(255, 255, 255))  # incoming left white bubble
    draw.rectangle((910, 320, 1120, 368), fill=(149, 236, 105))  # older outgoing green (#95EC69)
    draw.rectangle((910, 440, 1120, 488), fill=(149, 236, 105))  # latest outgoing green (#95EC69)
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    png_raw = buf.getvalue()
    pt0 = find_outgoing_bubble_pillow(png_raw, outbound_offset=0)
    pt1 = find_outgoing_bubble_pillow(png_raw, outbound_offset=1)
    assert pt0 is not None and 940 <= pt0[0] <= 1100 and 445 <= pt0[1] <= 485
    assert pt1 is not None and 940 <= pt1[0] <= 1100 and 325 <= pt1[1] <= 365

    # Menu item finder MUST NOT match "删除" when "撤回" is missing
    menu_no_revoke = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="popup menu",
                name="",
                children=[
                    AtspiNode(role="menu item", name="复制", bounds=(950, 450, 90, 28)),
                    AtspiNode(role="menu item", name="删除", bounds=(950, 480, 90, 28)),
                ],
            )
        ],
    )
    assert find_context_menu_revoke_item(menu_no_revoke) is None

    # 2. HTTP POST /v1/revoke end-to-end with prechecks, right-click (button=3), menu click, and safe abort
    base = wechatd_env["base_url"]
    headers = wechatd_env["headers"]
    atspi: FakeAtspiBackend = wechatd_env["atspi"]
    x11: FakeX11Backend = wechatd_env["x11"]
    watcher: FakeDBWatcher = wechatd_env["watcher"]

    watcher.targets["wxid_zs"] = {
        "thread_id": "wxid_zs",
        "search_term": "老张",
        "expected_titles": ["老张"],
        "is_group": False,
    }

    inspect_map: dict[str, dict[str, Any]] = {
        "expired_svr": {"eligible": False, "reason": "expired", "local_id": 10, "svr_id": "expired_svr"},
        "other_svr": {"eligible": False, "reason": "not_sender", "local_id": 11, "svr_id": "other_svr"},
        "ok_svr": {
            "eligible": True,
            "local_id": 12,
            "svr_id": "ok_svr",
            "msg_type": "text",
            "text": "撤回这条",
            "outbound_offset": 0,
            "total_offset": 0,
        },
        "menu_exp_svr": {
            "eligible": True,
            "local_id": 13,
            "svr_id": "menu_exp_svr",
            "msg_type": "text",
            "text": "菜单已无撤回",
            "outbound_offset": 0,
            "total_offset": 0,
        },
    }
    watcher.inspect_revocable_message = lambda tid, *, msg_uid="", svr_id="", now_ts=None: inspect_map.get(svr_id)  # type: ignore[attr-defined]

    async def _fake_wait_revoke(
        tid: str,
        target_local_id: int,
        after_local_id: int,
        *,
        svr_id: str = "",
        timeout: float = 5.0,
    ) -> dict[str, Any] | None:
        return {"confirmed": True, "local_id": target_local_id, "svr_id": svr_id}

    watcher.wait_for_revoke_confirm = _fake_wait_revoke  # type: ignore[attr-defined]

    async with aiohttp.ClientSession() as session:
        # Expired -> 400 recall_window_expired with zero UI clicks
        x11.events.clear()
        async with session.post(
            f"{base}/v1/revoke",
            headers=headers,
            json={"thread_id": "wxid_zs", "svr_id": "expired_svr"},
        ) as r:
            assert r.status == 400
            err = await r.json()
            assert err["error"] == "recall_window_expired"
            assert not any(ev[0] == "click" for ev in x11.events)

        # Not sender -> 400 not_eligible
        async with session.post(
            f"{base}/v1/revoke",
            headers=headers,
            json={"thread_id": "wxid_zs", "svr_id": "other_svr"},
        ) as r:
            assert r.status == 400
            err = await r.json()
            assert err["error"] == "not_eligible"

        # Valid -> right-clicks (button=3) bubble -> opens popup menu -> clicks "撤回" -> 200 revoked!
        chat_tree = _make_main_chat_tree("老张")
        chat_tree.children.append(AtspiNode(role="panel", name="撤回这条", bounds=(920, 430, 210, 44)))
        atspi.root = chat_tree
        atspi.allow_native_click = False

        def _on_right_click_ok(op: str, payload: Any) -> None:
            if op == "click" and payload == (1025, 452, 3, 1):
                m_tree = _make_main_chat_tree("老张")
                m_tree.children.append(
                    AtspiNode(
                        role="popup menu",
                        name="",
                        children=[
                            AtspiNode(role="menu item", name="复制", bounds=(960, 440, 90, 28)),
                            AtspiNode(role="menu item", name="撤回", bounds=(960, 470, 90, 28)),
                            AtspiNode(role="menu item", name="删除", bounds=(960, 500, 90, 28)),
                        ],
                    )
                )
                atspi.root = m_tree

        x11.on_event = _on_right_click_ok
        async with session.post(
            f"{base}/v1/revoke",
            headers=headers,
            json={"thread_id": "wxid_zs", "msg_uid": "wxid_zs:12", "svr_id": "ok_svr"},
        ) as r:
            assert r.status == 200
            body = await r.json()
            assert body["ok"] is True and body["revoked"] is True
            assert ("click", (1025, 452, 3, 1)) in x11.events
            assert ("click", (1005, 484, 1, 1)) in x11.events

        # Menu missing "撤回" (only "删除") -> presses Escape, NEVER clicks "删除", returns 400 recall_window_expired
        chat_tree2 = _make_main_chat_tree("老张")
        chat_tree2.children.append(AtspiNode(role="panel", name="菜单已无撤回", bounds=(920, 430, 210, 44)))
        atspi.root = chat_tree2
        x11.events.clear()

        def _on_right_click_no_revoke(op: str, payload: Any) -> None:
            if op == "click" and payload == (1025, 452, 3, 1):
                m_tree = _make_main_chat_tree("老张")
                m_tree.children.append(
                    AtspiNode(
                        role="popup menu",
                        name="",
                        children=[AtspiNode(role="menu item", name="删除", bounds=(960, 500, 90, 28))],
                    )
                )
                atspi.root = m_tree

        x11.on_event = _on_right_click_no_revoke
        async with session.post(
            f"{base}/v1/revoke",
            headers=headers,
            json={"thread_id": "wxid_zs", "svr_id": "menu_exp_svr"},
        ) as r:
            assert r.status == 400
            err = await r.json()
            assert err["error"] == "recall_window_expired"
            assert ("click", (1005, 514, 1, 1)) not in x11.events
            assert ("key_press", "Escape") in x11.events


@pytest.mark.asyncio
async def test_detect_logout_reason_and_silent_relogin(tmp_path: Path) -> None:
    from wechat_box.atspi_tree import detect_logout_reason

    watcher = FakeDBWatcher()
    x11 = FakeX11Backend()
    atspi = FakeAtspiBackend()
    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )

    # 1. Kicked takeover dialog floating over background main chat window -> NOT online, silent relogin skips!
    kicked_tree = _make_main_chat_tree("老张")
    kicked_tree.children.append(
        AtspiNode(
            role="dialog",
            name="提示",
            bounds=(440, 260, 400, 200),
            children=[
                AtspiNode(role="label", name="你的账号在另一台电脑登录，如非本人操作请及时修改密码。", bounds=(460, 300, 360, 48)),
                AtspiNode(role="push button", name="确定", bounds=(590, 400, 100, 36), actions=["click"]),
            ],
        )
    )
    assert detect_logout_reason(kicked_tree) == "kicked"
    assert detect_login_state(kicked_tree, True) == "qr_ready"

    atspi.root = kicked_tree
    kicked_res = await queue.trigger_login_action(allow_qr=False)
    assert kicked_res["action"] == "kicked"
    assert kicked_res["logout_reason"] == "kicked"
    assert atspi.clicked_nodes == []
    assert x11.events == []

    # 2. Signed-out modal ("已退出微信" + [确定]) -> dismisses [确定] -> clicks [进入微信] -> online!
    signed_out_modal = _make_main_chat_tree("老张")
    signed_out_modal.children.append(
        AtspiNode(
            role="dialog",
            name="提示",
            bounds=(440, 260, 400, 200),
            children=[
                AtspiNode(role="label", name="已在手机上退出微信", bounds=(460, 300, 360, 40)),
                AtspiNode(role="push button", name="确定", bounds=(590, 400, 100, 36), actions=["click"]),
            ],
        )
    )
    assert detect_logout_reason(signed_out_modal) == "signed_out"
    assert detect_login_state(signed_out_modal, True) == "qr_ready"

    relogin_card = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="label", name="微信登录", bounds=(540, 160, 200, 32)),
            AtspiNode(role="push button", name="进入微信", bounds=(520, 460, 240, 44), actions=["click"]),
            AtspiNode(role="push button", name="切换账号", bounds=(580, 520, 120, 28), actions=["click"]),
        ],
    )

    def _on_atspi_click(node: AtspiNode) -> None:
        if node.display_text == "确定":
            atspi.root = relogin_card
        elif node.display_text == "进入微信":
            atspi.root = _make_main_chat_tree("文件传输助手")

    atspi.root = signed_out_modal
    atspi.on_click_hook = _on_atspi_click
    relogin_res = await queue.trigger_login_action(allow_qr=False)
    assert relogin_res["action"] == "clicked_relogin"
    assert relogin_res["login_state"] == "online"
    assert relogin_res["image_png_b64"] == ""
    assert atspi.clicked_nodes == ["确定", "进入微信"]

    # 3. QR-only screen via HTTP endpoint: allow_qr=False returns qr_required with empty image; default captures QR!
    qr_only_tree = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="label", name="扫码登录", bounds=(560, 150, 160, 30)),
            AtspiNode(role="image", name="二维码", bounds=(510, 220, 260, 260)),
        ],
    )
    atspi.root = qr_only_tree
    atspi.on_click_hook = None
    x11.events.clear()

    server = WeChatdServer(
        token="tok-auto",
        watcher=watcher,
        ui_queue=queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        base = f"http://127.0.0.1:{server.bound_port}"
        headers = {"Authorization": "Bearer tok-auto"}
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{base}/v1/auth/login", headers=headers, json={"allow_qr": False}) as r:
                assert r.status == 200
                silent_body = await r.json()
                assert silent_body["action"] == "qr_required"
                assert silent_body["image_png_b64"] == ""
                assert not any(ev[0] == "capture_screen" for ev in x11.events)

            async with session.post(f"{base}/v1/auth/login", headers=headers) as r:
                assert r.status == 200
                manual_body = await r.json()
                assert manual_body["action"] == "qr_captured"
                assert len(manual_body["image_png_b64"]) > 20

            # 4. force_qr=True via HTTP endpoint clicks Switch Account on relogin_card and captures QR
            atspi.root = relogin_card
            atspi.clicked_nodes.clear()
            atspi.on_click_hook = lambda n: setattr(atspi, "root", qr_only_tree) if n.display_text == "切换账号" else None
            async with session.post(
                f"{base}/v1/auth/login",
                headers=headers,
                json={"allow_qr": True, "force_qr": True},
            ) as r:
                assert r.status == 200
                switch_body = await r.json()
                assert switch_body["action"] == "switched_to_qr"
                assert switch_body["login_ui_kind"] == "qr_code"
                assert "切换账号" in atspi.clicked_nodes
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_send_media_batch_chunking_caption_and_anti_wrong_chat(tmp_path: Path) -> None:
    watcher = FakeDBWatcher()
    watcher.targets["wxid_zs"] = {"expected_titles": ["老张"], "search_term": "老张", "is_group": False}
    watcher.targets["123@chatroom"] = {"expected_titles": ["项目群"], "search_term": "项目群", "is_group": True}

    x11 = FakeX11Backend()
    atspi = FakeAtspiBackend(_make_main_chat_tree("李四"))
    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        mention_settle_sec=0.0,
    )
    server = WeChatdServer(
        token="tok-batch",
        watcher=watcher,
        ui_queue=queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        base = f"http://127.0.0.1:{server.bound_port}"
        headers = {"Authorization": "Bearer tok-batch"}
        files_10: list[Path] = []
        for i in range(10):
            fp = tmp_path / f"img_{i + 1:02d}.jpg"
            fp.write_bytes(_make_png_bytes(12, 12))
            files_10.append(fp)

        async with aiohttp.ClientSession() as session:
            # 1. Anti-wrong-chat check: header stays "李四" when targeting "老张" -> 409 target_mismatch, zero clipboard paste!
            async with session.post(
                f"{base}/v1/send/media_batch",
                headers=headers,
                json={
                    "thread_id": "wxid_zs",
                    "files": [{"file_path": str(files_10[0]), "kind": "image"}, {"file_path": str(files_10[1]), "kind": "image"}],
                },
            ) as r:
                assert r.status == 409
                err = await r.json()
                assert err["error"] == "target_mismatch"
                assert not any(ev[0] == "clipboard_files" for ev in x11.events)

            # 2. 10-item batch in "项目群 (12)" -> chunks into 9 + 1 file clipboard pastes + @鲍勃 + quote + caption
            atspi.root = _make_main_chat_tree("项目群 (12)", mention_candidates=["鲍勃", "爱丽丝"])
            x11.events.clear()
            async with session.post(
                f"{base}/v1/send/media_batch",
                headers=headers,
                json={
                    "thread_id": "123@chatroom",
                    "files": [{"file_path": str(p), "filename": p.name, "kind": "image"} for p in files_10],
                    "caption": "@鲍勃 看这组图",
                    "quote_prefix": "「老张: 发一下现场照片」\n- - - - - - - - - - - - - - -\n",
                    "mentions": [{"wxid": "wxid_bob", "display_name": "鲍勃"}],
                },
            ) as r:
                assert r.status == 200
                body = await r.json()
                assert body["ok"] is True
                assert body["partial"] is False
                assert len(body["items"]) == 10
                assert body["caption_result"]["svr_id"] != ""

                file_pastes = [ev[1] for ev in x11.events if ev[0] == "clipboard_files"]
                assert len(file_pastes) == 2
                assert len(file_pastes[0]) == 9
                assert len(file_pastes[1]) == 1
                assert "鲍勃" in atspi.clicked_nodes
                assert x11.last_text is not None and "看这组图" in x11.last_text and "发一下现场照片" in x11.last_text

            # 3. Multipart fallback (when staging_dir is not shared)
            form = aiohttp.FormData()
            form.add_field(
                "meta",
                json.dumps(
                    {
                        "thread_id": "123@chatroom",
                        "files": [{"filename": "a.jpg", "kind": "image"}, {"filename": "b.mp4", "kind": "video"}],
                    }
                ),
                content_type="application/json",
            )
            form.add_field("file_0", files_10[0].read_bytes(), filename="a.jpg", content_type="image/jpeg")
            form.add_field("file_1", b"fake-mp4-bytes", filename="b.mp4", content_type="video/mp4")
            async with session.post(f"{base}/v1/send/media_batch", headers=headers, data=form) as r:
                assert r.status == 200
                mp_body = await r.json()
                assert mp_body["ok"] is True
                assert len(mp_body["items"]) == 2
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_voice_transcribe_atspi_pillow_and_http_endpoint(tmp_path: Path) -> None:
    watcher = FakeDBWatcher()
    watcher.targets["wxid_zs"] = {"expected_titles": ["老张"], "search_term": "老张", "is_group": False}

    voice_meta_map: dict[str, dict[str, Any]] = {
        "cached_svr": {
            "is_voice": True,
            "local_id": 10,
            "svr_id": "cached_svr",
            "is_outbound": False,
            "side_offset": 0,
            "total_offset": 0,
            "duration_sec": 4,
            "transcript": {"status": "done", "text": "无需点界面的缓存转写"},
        },
        "text_svr": {
            "is_voice": False,
            "local_id": 11,
            "svr_id": "text_svr",
            "msg_type": "text",
        },
        "live_left_svr": {
            "is_voice": True,
            "local_id": 12,
            "svr_id": "live_left_svr",
            "is_outbound": False,
            "side_offset": 1,
            "total_offset": 2,
            "duration_sec": 8,
            "transcript": None,
        },
    }

    def _fake_inspect_voice(thread_id: str, *, msg_uid: str = "", svr_id: str = "") -> dict[str, Any] | None:
        _ = (thread_id, msg_uid)
        return voice_meta_map.get(svr_id)

    async def _fake_wait_transcript(thread_id: str, local_id: int, *, timeout: float = 25.0) -> dict[str, str] | None:
        _ = (thread_id, timeout)
        if local_id == 12:
            return {"status": "done", "text": "左侧语音转文字成功"}
        return None

    watcher.inspect_voice_message = _fake_inspect_voice  # type: ignore[attr-defined]
    watcher.wait_for_voice_transcript = _fake_wait_transcript  # type: ignore[attr-defined]

    # Build a 1280x800 chat canvas (#F5F5F5) with two left white bubbles (#FFFFFF) and one right green bubble (#95EC69)
    canvas = Image.new("RGB", (1280, 800), (245, 245, 245))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((400, 260, 560, 304), fill=(255, 255, 255))  # side_offset=1 target left bubble (center ~ 480, 282)
    draw.rectangle((400, 420, 540, 464), fill=(255, 255, 255))  # side_offset=0 newer left bubble
    draw.rectangle((920, 340, 1120, 384), fill=(149, 236, 105))  # right outgoing bubble
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")

    x11 = FakeX11Backend(screen_png=buf.getvalue())
    atspi = FakeAtspiBackend(_make_main_chat_tree("李四"))
    queue = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token="tok-stt",
        watcher=watcher,
        ui_queue=queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        base = f"http://127.0.0.1:{server.bound_port}"
        headers = {"Authorization": "Bearer tok-stt"}
        async with aiohttp.ClientSession() as session:
            # 1. Pre-saved WCDB transcript -> 200 cached=True with zero X11 clicks
            async with session.post(
                f"{base}/v1/voice/transcribe",
                headers=headers,
                json={"thread_id": "wxid_zs", "svr_id": "cached_svr"},
            ) as r:
                assert r.status == 200
                c_body = await r.json()
                assert c_body["status"] == "done"
                assert c_body["cached"] is True
                assert c_body["text"] == "无需点界面的缓存转写"
                assert x11.events == []

            # 2. Non-voice row -> 400 voice_message_required
            async with session.post(
                f"{base}/v1/voice/transcribe",
                headers=headers,
                json={"thread_id": "wxid_zs", "svr_id": "text_svr"},
            ) as r:
                assert r.status == 400
                err = await r.json()
                assert err["error"] == "voice_message_required"

            # 3. Title mismatch ("李四" != "老张") -> 409 target_mismatch, zero right-clicks
            async with session.post(
                f"{base}/v1/voice/transcribe",
                headers=headers,
                json={"thread_id": "wxid_zs", "svr_id": "live_left_svr"},
            ) as r:
                assert r.status == 409
                err = await r.json()
                assert err["error"] == "target_mismatch"
                assert not any(ev[0] == "click" and ev[1][2] == 3 for ev in x11.events)

            # 4. Active chat "老张": Pillow fallback locates 2nd-from-bottom left white bubble (~480, 282),
            #    right-clicks -> opens popup menu -> clicks "转文字" -> awaits WCDB Field 5 transcript!
            atspi.root = _make_main_chat_tree("老张")
            atspi.allow_native_click = False
            x11.events.clear()

            def _on_right_click_voice(op: str, payload: Any) -> None:
                if op == "click" and payload[2] == 3:
                    assert 440 <= payload[0] <= 520 and 260 <= payload[1] <= 304
                    m_tree = _make_main_chat_tree("老张")
                    m_tree.children.append(
                        AtspiNode(
                            role="popup menu",
                            name="",
                            children=[
                                AtspiNode(role="menu item", name="播放", bounds=(500, 280, 90, 28)),
                                AtspiNode(role="menu item", name="转文字", bounds=(500, 310, 90, 28)),
                                AtspiNode(role="menu item", name="删除", bounds=(500, 340, 90, 28)),
                            ],
                        )
                    )
                    atspi.root = m_tree

            x11.on_event = _on_right_click_voice
            async with session.post(
                f"{base}/v1/voice/transcribe",
                headers=headers,
                json={"thread_id": "wxid_zs", "svr_id": "live_left_svr"},
            ) as r:
                assert r.status == 200
                ok_body = await r.json()
                assert ok_body["ok"] is True
                assert ok_body["status"] == "done"
                assert ok_body["text"] == "左侧语音转文字成功"
                assert ("click", (545, 324, 1, 1)) in x11.events
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_server_get_message_item_endpoint(tmp_path: Path) -> None:
    watcher = FakeDBWatcher()
    items_db: dict[tuple[str, str, str], dict[str, Any]] = {
        ("wxid_zs", "wxid_zs:10", ""): {
            "msg_uid": "wxid_zs:10",
            "thread_id": "wxid_zs",
            "svr_id": "88010",
            "msg_type": "link",
            "sender_name": "老张",
            "create_time": 1735010010,
            "link": {"title": "架构文章", "description": "摘要", "url": "https://example.com/post"},
        }
    }
    watcher.get_message_item = lambda tid, *, msg_uid="", svr_id="": items_db.get((tid, msg_uid, svr_id))  # type: ignore[attr-defined]

    atspi = FakeAtspiBackend(_make_main_chat_tree("老张"))
    x11 = FakeX11Backend()
    queue = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False))
    server = WeChatdServer(
        token="tok-msg-item",
        watcher=watcher,
        ui_queue=queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        base = f"http://127.0.0.1:{server.bound_port}"
        headers = {"Authorization": "Bearer tok-msg-item"}
        async with aiohttp.ClientSession() as session:
            async with session.get(f"{base}/v1/messages/item", headers=headers) as r:
                assert r.status == 400

            async with session.get(
                f"{base}/v1/messages/item",
                headers=headers,
                params={"thread_id": "wxid_zs", "msg_uid": "wxid_zs:999"},
            ) as r:
                assert r.status == 404

            async with session.get(
                f"{base}/v1/messages/item",
                headers=headers,
                params={"thread_id": "wxid_zs", "msg_uid": "wxid_zs:10"},
            ) as r:
                assert r.status == 200
                body = await r.json()
                assert body["ok"] is True
                assert body["item"]["msg_type"] == "link"
                assert body["item"]["link"]["url"] == "https://example.com/post"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_server_history_item_media_streaming_and_range(tmp_path: Path) -> None:
    watcher = FakeDBWatcher()
    xor_key = 0x33
    png_plain = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR-history-image"
    dat_file = tmp_path / "img001.dat"
    dat_file.write_bytes(bytes(b ^ xor_key for b in png_plain))

    mp4_plain = b"\x00\x00\x00\x18ftypmp420123456789ABCDEF"
    mp4_file = tmp_path / "vid002.mp4"
    mp4_file.write_bytes(mp4_plain)

    media_map: dict[tuple[str, str, str], dict[str, Any]] = {
        ("555@chatroom:20", "0", "full"): {
            "msg_uid": "555@chatroom:20",
            "item_id": "0",
            "msg_type": "image",
            "path": dat_file,
            "filename": "img001.png",
            "mime": "",
            "size": dat_file.stat().st_size,
            "is_dat": True,
            "xor_key": xor_key,
            "aes_key": None,
        },
        ("555@chatroom:20", "1", "full"): {
            "msg_uid": "555@chatroom:20",
            "item_id": "1",
            "msg_type": "video",
            "path": mp4_file,
            "filename": "vid002.mp4",
            "mime": "video/mp4",
            "size": len(mp4_plain),
            "is_dat": False,
            "xor_key": None,
            "aes_key": None,
        },
    }
    watcher.resolve_history_item_media = lambda uid, iid, tier="full": media_map.get((uid, iid, tier))  # type: ignore[attr-defined]

    atspi = FakeAtspiBackend(_make_main_chat_tree("老张"))
    x11 = FakeX11Backend()
    queue = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False))
    server = WeChatdServer(
        token="tok-hist-media",
        watcher=watcher,
        ui_queue=queue,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        base = f"http://127.0.0.1:{server.bound_port}"
        headers = {"Authorization": "Bearer tok-hist-media"}
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"{base}/v1/history/555%40chatroom%3A20/items/0/media",
                headers=headers,
                params={"tier": "full"},
            ) as r:
                assert r.status == 200
                assert r.headers["Content-Type"].startswith("image/png")
                assert await r.read() == png_plain

            async with session.get(
                f"{base}/v1/history/555%40chatroom%3A20/items/1/media",
                headers={**headers, "Range": "bytes=4-11"},
                params={"tier": "full"},
            ) as r:
                assert r.status == 206
                assert r.headers["Content-Range"] == f"bytes 4-11/{len(mp4_plain)}"
                assert await r.read() == mp4_plain[4:12]

            async with session.get(
                f"{base}/v1/history/555%40chatroom%3A20/items/99/media",
                headers=headers,
            ) as r:
                assert r.status == 404
    finally:
        await server.stop()


def test_read_active_chat_title_wechat_4_1_13_29_english_maximized_layout() -> None:
    """Issue #2-4: 1280x800 English maximized WeChat 4.1.13.29 header title at x=317 & Restore button."""
    tree = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="tool bar", name="Navigation", bounds=(1, 1, 60, 798)),
            AtspiNode(
                role="list",
                name="Chats",
                bounds=(61, 81, 240, 718),
                children=[
                    AtspiNode(role="label", name="09:42", text="09:42", bounds=(255, 90, 40, 16)),
                ],
            ),
            AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
            AtspiNode(role="label", name="测试群 (12)", text="测试群 (12)", bounds=(317, 47, 56, 18)),
            AtspiNode(role="push button", name="Pin", bounds=(1103, 1, 44, 32)),
            AtspiNode(role="push button", name="Minimize", bounds=(1147, 1, 44, 32)),
            AtspiNode(role="push button", name="Restore", bounds=(1191, 1, 44, 32)),
            AtspiNode(role="push button", name="Close", bounds=(1235, 1, 44, 32)),
            AtspiNode(role="push button", name="Voice Call", bounds=(1199, 42, 28, 28)),
            AtspiNode(role="push button", name="Chat Info", bounds=(1235, 42, 28, 28)),
        ],
    )
    assert read_active_chat_title(tree) == "测试群 (12)"

    # Geometric fallback (no named Messages/Chats lists) still reads label at x=317
    tree_no_lists = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="label", name="Alice", text="Alice", bounds=(317, 47, 56, 18)),
            AtspiNode(role="push button", name="Restore", bounds=(1191, 1, 44, 32)),
            AtspiNode(role="push button", name="Voice Call", bounds=(1199, 42, 28, 28)),
        ],
    )
    assert read_active_chat_title(tree_no_lists) == "Alice"

    # When no chat is open, window/header control buttons must never be misread as chat title
    empty_chat_tree = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="push button", name="Unpin", bounds=(1103, 1, 44, 32)),
            AtspiNode(role="push button", name="Restore", bounds=(1191, 1, 44, 32)),
            AtspiNode(role="push button", name="还原", bounds=(1191, 1, 44, 32)),
            AtspiNode(role="push button", name="Unmaximize", bounds=(1191, 1, 44, 32)),
            AtspiNode(role="push button", name="Voice Call", bounds=(1199, 42, 28, 28)),
            AtspiNode(role="push button", name="Video Call", bounds=(1160, 42, 28, 28)),
            AtspiNode(role="push button", name="Search Chat History", bounds=(1120, 42, 28, 28)),
        ],
    )
    assert read_active_chat_title(empty_chat_tree) is None


async def test_db_watcher_on_demand_v4_v2_dat_aes_key_and_daemon_wiring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #2-3 runtime wiring: DBWatcher recovers V4 V2 AES key on demand & Daemon loads cached key."""
    import struct

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from wechat_box.__main__ import DaemonConfig, WeChatBoxDaemon
    from wechat_box.dat_decrypt import V4_MAGIC_V2, decrypt_dat_file
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.key_extractor import KeyExtractor
    from wechat_box.sqlcipher_pool import SQLCipherPool

    monkeypatch.delenv("WECHAT_DAT_AES_KEY", raising=False)

    wechat_home = tmp_path / "wechat_home"
    account_root = wechat_home / "xwechat_files" / "wxid_demo_v2"
    db_storage = account_root / "db_storage"
    img_dir = account_root / "msg" / "attach" / "aaaabbbbccccddddeeeeffff00001111" / "2026-12" / "Img"
    db_storage.mkdir(parents=True)
    img_dir.mkdir(parents=True)

    aes_key = b"1122334455667788"
    jpg_plain = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x42" * 20 + b"\xff\xd9"
    enc = Cipher(algorithms.AES(aes_key), modes.ECB()).encryptor()
    aes_ct = enc.update(jpg_plain[:16]) + enc.finalize()
    v2_bytes = V4_MAGIC_V2 + struct.pack("<II", 16, 0) + b"\x00" + aes_ct + jpg_plain[16:]
    dat_path = img_dir / "v2_sample_t.dat"
    dat_path.write_bytes(v2_bytes)

    # 1. DBWatcher invokes ensure_dat_aes_key_fn on first V4 V2 .dat access
    probe_calls = 0

    def _ensure_key() -> bytes:
        nonlocal probe_calls
        probe_calls += 1
        return aes_key

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=account_root,
        ensure_dat_aes_key_fn=_ensure_key,
    )
    try:
        watcher._record_media_index(
            {
                "msg_uid": "wxid_alice:42",
                "thread_id": "wxid_alice",
                "local_id": 42,
                "msg_type": "image",
                "media": {"filename": "v2.jpg", "mime": "image/jpeg"},
            },
            None,
            dat_path,
        )
        info = watcher.resolve_media("wxid_alice:42", tier="thumb")
        assert info is not None
        assert info["aes_key"] == aes_key
        assert probe_calls == 1
        plain_out, mime = decrypt_dat_file(info["path"], aes_key=info["aes_key"])
        assert plain_out == jpg_plain
        assert mime == "image/jpeg"

        # Cached on watcher; second lookup does not re-probe
        info2 = watcher.resolve_media("wxid_alice:42", tier="thumb")
        assert info2 is not None and info2["aes_key"] == aes_key
        assert probe_calls == 1
    finally:
        await watcher.stop()
        pool.close()

    # 2. WeChatBoxDaemon loads cached dat_aes_key.json into DBWatcher at startup
    keys_cache = wechat_home / ".wxbridge" / "db_keys.json"
    KeyExtractor(db_storage, keys_cache).save_cached_dat_aes_key(aes_key)
    cfg = DaemonConfig(
        wechat_home=wechat_home,
        sock_path=None,
        tcp_host="127.0.0.1",
        tcp_port=0,
        token="v2-daemon-tok",
        staging_dir=tmp_path / "staging",
    )
    daemon = WeChatBoxDaemon(cfg)
    try:
        assert daemon._watcher.dat_aes_key == aes_key
        assert daemon._watcher.ensure_dat_aes_key_fn is not None
    finally:
        daemon._watcher._event_conn.close()
        daemon._pool.close()










