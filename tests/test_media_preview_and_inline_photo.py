"""Regression tests for English preview toolbar hijacking, 0->attach fast settle, and inline Telegram photo delivery."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import httpx
import pytest
from PIL import Image
from telethon.errors import PhotoInvalidDimensionsError

from tg_bridge.client import WeChatdClient
from tg_bridge.core import MEDIA_FETCH_CALLBACK_PREFIX, BridgeConfig, BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.db_watcher import DBWatcher
from wechat_box.server import WeChatdServer
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui.locators_chat import (
    find_media_preview_original_button,
    inspect_media_preview_controls,
)
from wechat_box.ui_queue import UIQueue
from wechat_box.x11_input import JitterConfig

_ENGLISH_TOOLBAR_LABELS: tuple[str, ...] = (
    "Pin",
    "Previous",
    "Next",
    "Preview",
    "Shrink",
    "Zoom",
    "Original image size",
    "Rotate",
    "Edit",
    "Translate",
    "Extract Text",
    "Save",
)


def _build_english_preview_window(
    *,
    win_bounds: tuple[int, int, int, int] = (0, 0, 1280, 1322),
    extra_children: list[AtspiNode] | None = None,
) -> AtspiNode:
    wx, wy, ww, wh = win_bounds
    toolbar_nodes: list[AtspiNode] = []
    for idx, lbl in enumerate(_ENGLISH_TOOLBAR_LABELS):
        bx = (wx + 279) if lbl == "Original image size" else (wx + 12 + idx * 36)
        toolbar_nodes.append(
            AtspiNode(
                role="push button",
                name=lbl,
                text=lbl,
                bounds=(bx, wy + 7, 28, 28),
                states=frozenset({"enabled", "sensitive", "showing", "visible"}),
            )
        )
    preview_win = AtspiNode(
        role="frame",
        name="Preview",
        bounds=(wx, wy, ww, wh),
        states=frozenset({"enabled", "active", "showing", "visible"}),
        children=[*toolbar_nodes, *(extra_children or [])],
    )
    main_win = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"enabled", "showing", "visible"}),
        children=[
            AtspiNode(
                role="list",
                name="Chats",
                bounds=(61, 81, 240, 1200),
                states=frozenset({"showing", "visible"}),
            ),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                states=frozenset({"showing", "visible"}),
            ),
        ],
    )
    return AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 1322),
        children=[main_win, preview_win],
    )


def _build_main_chat_root(
    peer_title: str,
    *,
    preview_win: AtspiNode | None = None,
    context_menu: AtspiNode | None = None,
) -> AtspiNode:
    main_active = preview_win is None
    main_states = (
        frozenset({"enabled", "active", "showing", "visible"})
        if main_active
        else frozenset({"enabled", "showing", "visible"})
    )
    main_win = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 1322),
        states=main_states,
        children=[
            AtspiNode(
                role="entry",
                name="Search",
                bounds=(61, 38, 220, 32),
                states=frozenset({"enabled", "editable", "showing", "visible"}),
            ),
            AtspiNode(
                role="list",
                name="Chats",
                bounds=(61, 81, 240, 1100),
                states=frozenset({"showing", "visible"}),
                children=[
                    AtspiNode(
                        role="list item",
                        name=peer_title,
                        text=peer_title,
                        bounds=(61, 146, 240, 64),
                        states=frozenset({"showing", "visible", "selected"}),
                    )
                ],
            ),
            AtspiNode(
                role="label",
                name=peer_title,
                text=peer_title,
                bounds=(320, 38, 180, 26),
                states=frozenset({"showing", "visible"}),
            ),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                states=frozenset({"showing", "visible"}),
                children=[
                    AtspiNode(
                        role="list item",
                        name="",
                        bounds=(301, 179, 978, 180),
                        states=frozenset({"showing", "visible"}),
                        children=[
                            AtspiNode(
                                role="panel",
                                name="[Photo]",
                                bounds=(369, 196, 196, 140),
                                states=frozenset({"showing", "visible"}),
                            )
                        ],
                    )
                ],
            ),
            AtspiNode(
                role="text",
                name="Input",
                bounds=(320, 1190, 920, 100),
                states=frozenset({"enabled", "editable", "showing", "visible"}),
            ),
        ],
    )
    top_children: list[AtspiNode] = [main_win]
    if preview_win is not None:
        top_children.append(preview_win)
    if context_menu is not None:
        top_children.append(context_menu)
    return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=top_children)


def test_english_preview_toolbar_original_image_size_never_hijacks_bottom_button() -> None:
    """'Original image size' (1:1 zoom button) must never match or outrank the real original-image download control."""
    # 1. No bottom original button, even when preview window is offset at y=60 (so center_y=81 >= 36): must return None!
    root_no_orig = _build_english_preview_window(win_bounds=(100, 60, 1080, 720))
    assert find_media_preview_original_button(root_no_orig) is None

    # 2. Tied-score bottom buttons with size suffixes ("Original image (158K)", "Full image (158K)", "查看原图 (158K)")
    for label in ("Original image (158K)", "Full image (158K)", "View full image (157.6 KB)", "查看原图 (158K)"):
        bottom_btn = AtspiNode(
            role="push button",
            name=label,
            text=label,
            bounds=(570, 1240, 140, 34),
            states=frozenset({"enabled", "sensitive", "showing", "visible"}),
        )
        root = _build_english_preview_window(extra_children=[bottom_btn])
        found = find_media_preview_original_button(root)
        assert found is bottom_btn, f"Failed to pick bottom button for {label!r}"
        controls = inspect_media_preview_controls(root)
        assert label in controls

    # 3. Qt6 QML unnamed push button wrapping a `static` text child + standalone `static` "Original (158K)"
    qml_static_child = AtspiNode(
        role="static",
        name="Full image (158K)",
        text="Full image (158K)",
        bounds=(582, 1247, 116, 20),
        states=frozenset({"showing", "visible"}),
    )
    qml_btn = AtspiNode(
        role="push button",
        name="",
        text="",
        bounds=(570, 1240, 140, 34),
        states=frozenset({"enabled", "sensitive", "showing", "visible"}),
        children=[qml_static_child],
    )
    root_qml = _build_english_preview_window(extra_children=[qml_btn])
    assert find_media_preview_original_button(root_qml) is qml_btn

    standalone_static = AtspiNode(
        role="static",
        name="Original (158K)",
        text="Original (158K)",
        bounds=(580, 1245, 120, 24),
        states=frozenset({"showing", "visible"}),
    )
    root_static = _build_english_preview_window(extra_children=[standalone_static])
    assert find_media_preview_original_button(root_static) is standalone_static


async def test_ui_queue_polls_past_toolbar_and_falls_back_to_context_menu(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """UIQueue waits past frame-1 toolbar for delayed bottom button, and falls back to right-click menu if absent."""
    peer = "邱姝文"
    state: dict[str, Any] = {"mode": "DelayedPreviewButton", "preview_polls": 0, "preview_open": False, "menu_open": False}
    clicks: list[tuple[int, int, int]] = []

    class _FakeAtspi:
        def _current_root(self) -> AtspiNode:
            if state["preview_open"]:
                state["preview_polls"] += 1
                extra: list[AtspiNode] = []
                if state["mode"] == "DelayedPreviewButton" and state["preview_polls"] >= 2:
                    extra.append(
                        AtspiNode(
                            role="push button",
                            name="Full image (158K)",
                            bounds=(570, 1240, 140, 34),
                            states=frozenset({"enabled", "sensitive", "showing", "visible"}),
                        )
                    )
                pwin = _build_english_preview_window(extra_children=extra).children[1]
                return _build_main_chat_root(peer, preview_win=pwin)
            if state["menu_open"]:
                menu = AtspiNode(
                    role="popup menu",
                    name="Menu",
                    bounds=(470, 260, 160, 180),
                    states=frozenset({"showing", "visible"}),
                    children=[
                        AtspiNode(
                            role="menu item",
                            name="View full image",
                            bounds=(474, 296, 152, 28),
                            states=frozenset({"enabled", "showing", "visible"}),
                        )
                    ],
                )
                return _build_main_chat_root(peer, context_menu=menu)
            return _build_main_chat_root(peer)

        def get_wechat_root(self) -> AtspiNode:
            return self._current_root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return self._current_root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _FakeX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks_n: int = 1) -> None:
            _ = clicks_n
            clicks.append((x, y, button))
            if button == 1 and not state["preview_open"] and not state["menu_open"] and x >= 350 and 180 <= y <= 360:
                state["preview_open"] = True
                state["preview_polls"] = 0
            elif state["preview_open"] and y >= 1200:
                pass
            elif button == 3 and not state["preview_open"]:
                state["menu_open"] = True
            elif button == 1 and state["menu_open"]:
                state["menu_open"] = False

        async def key_press(self, key: str) -> None:
            if key == "Escape":
                state["preview_open"] = False
                state["menu_open"] = False

        async def hotkey(self, *_keys: str) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    class _WatcherStub:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "wxid_qsw",
                "search_term": peer,
                "expected_titles": [peer],
                "unique_display_title": peer,
                "is_group": False,
            }

        def inspect_target_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "local_id": 2,
                "svr_id": "88002",
                "msg_uid": "wxid_qsw:2",
                "msg_type": "image",
                "is_outbound": False,
                "side_offset": 0,
                "total_offset": 0,
                "filename": "",
                "text": "",
            }

        async def wait_for_media_landing(self, *_a: Any, **_kw: Any) -> None:
            return None

    q = UIQueue(
        atspi=_FakeAtspi(),  # type: ignore[arg-type]
        x11=_FakeX11(),  # type: ignore[arg-type]
        watcher=_WatcherStub(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.02,
    )

    # A. Delayed bottom button appears on poll #2: must NOT break on frame 1 'Original image size' and MUST click (640, 1257)
    with caplog.at_level(logging.WARNING):
        res1 = await q.trigger_media_download("wxid_qsw", msg_uid="wxid_qsw:2")
    assert res1["button_clicked"] is True
    assert res1["trigger_method"] == "preview_original_button"
    assert (640, 1257, 1) in clicks
    assert not any("Blocked UI click" in rec.message for rec in caplog.records)

    # B. Preview has NO original button -> closes preview and falls back to right-click context menu "View full image"
    clicks.clear()
    state["mode"] = "ContextMenuFallback"
    state["preview_open"] = False
    state["menu_open"] = False
    res2 = await q.trigger_media_download("wxid_qsw", msg_uid="wxid_qsw:2")
    assert res2["button_clicked"] is True
    assert res2["trigger_method"] == "context_menu_button"
    assert (550, 310, 1) in clicks


async def test_zero_to_attach_landing_without_original_button_returns_fast_with_reason(
    tmp_path: Path,
) -> None:
    """When opening preview lands standard attach (0 -> 29,773 B) without clicking original button, /fetch must not hang 45s."""
    acct_root = tmp_path / "xwechat_files" / "wxid_me_1111"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    attach_dir = acct_root / "msg" / "attach" / "c56bdd4a" / "2026-12" / "Img"
    attach_dir.mkdir(parents=True)

    tid = "wxid_qsw"
    peer = "邱姝文"
    tname = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    img_md5 = "c47ba66cd50ca1f92e77e07bf2a642a0"

    # Prepare 29,773 B standard image payload (simulating standard attach landed only when preview opens)
    img_buf = io.BytesIO()
    Image.new("RGB", (1072, 858), (250, 250, 250)).save(img_buf, format="JPEG", quality=75)
    raw_jpg = img_buf.getvalue()
    assert len(raw_jpg) < 29_773
    attach_payload = raw_jpg + (b"\x00" * (29_773 - len(raw_jpg)))
    dat_file = attach_dir / f"{img_md5}.dat"

    img_xml = f'<msg><img md5="{img_md5}" hdlength="161347" length="29742" /></msg>'
    msg_db = db_storage / "message" / "message_0.db"
    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (2, 790002, 3, 1798684470, 0, ?)', (img_xml,))
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_root / "msg",
        bootstrap_from_zero=True,
        media_wait_timeout=0.0,
        wait_backoff_s=(0.15, 0.25),
    )
    watcher._contacts_cache[tid] = {
        "wxid": tid,
        "alias": "",
        "nickname": peer,
        "remark": "",
        "is_group": False,
    }

    preview_state = {"open": False}

    class _PreviewNoOrigAtspi:
        def _root(self) -> AtspiNode:
            pwin = _build_english_preview_window().children[1] if preview_state["open"] else None
            return _build_main_chat_root(peer, preview_win=pwin)

        def get_wechat_root(self) -> AtspiNode:
            return self._root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return self._root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _LandingOnPreviewX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks_n: int = 1) -> None:
            _ = clicks_n
            if button == 1 and not preview_state["open"] and x >= 350 and 180 <= y <= 360:
                preview_state["open"] = True
                # Opening preview causes WeChat to land the 29,773 B standard attach file (0 -> 29,773 B)
                dat_file.write_bytes(attach_payload)

        async def key_press(self, key: str) -> None:
            if key == "Escape":
                preview_state["open"] = False

        async def hotkey(self, *_keys: str) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    atspi = _PreviewNoOrigAtspi()
    q = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=_LandingOnPreviewX11(),  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token="secret-tok",
        watcher=watcher,
        ui_queue=q,
        atspi=atspi,  # type: ignore[arg-type]
        sock_path=None,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await watcher.poll_once(force=True)
    await server.start()
    try:
        base_url = f"http://127.0.0.1:{server.bound_port}"
        t0 = time.monotonic()
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer secret-tok"}) as http:
            resp = await asyncio.wait_for(
                http.post(
                    f"{base_url}/v1/media/{tid}:2/fetch",
                    json={"thread_id": tid, "timeout": 45.0},
                ),
                timeout=5.0,
            )
            elapsed = time.monotonic() - t0
            body = await resp.json()

        assert resp.status == 200
        assert elapsed < 5.0
        assert body["is_original"] is False
        assert body["quality"] == "attach"
        assert body["size"] == 29_773
        assert body["declared_size"] == 161_347
        assert body["untriggered_reason"] == "original_button_not_found"
    finally:
        await server.stop()
        await watcher.stop()
        pool.close()


async def test_incoming_wechat_images_display_inline_photo_with_long_screenshot_fallback(
    tmp_path: Path,
) -> None:
    """Incoming WeChat images (single, manual fetch, album, static WebP) render inline (`force_document=False`),
    falling back to `force_document=True` only for >20:1 ultra-long screenshots or Telegram PHOTO_* rejection.
    """
    png_buf = io.BytesIO()
    Image.new("RGB", (1072, 858), (240, 245, 250)).save(png_buf, format="PNG")
    normal_png = png_buf.getvalue()

    webp_buf = io.BytesIO()
    Image.new("RGB", (640, 480), (40, 160, 110)).save(webp_buf, format="WEBP")
    static_webp = webp_buf.getvalue()

    tall_buf = io.BytesIO()
    Image.new("RGB", (400, 9600), (255, 255, 255)).save(tall_buf, format="PNG")
    tall_png = tall_buf.getvalue()

    vid_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomVIDEO"

    payload_by_uid: dict[str, tuple[bytes, str]] = {
        "wxid_alice:1": (normal_png, "image/png"),
        "wxid_alice:2": (static_webp, "image/webp"),
        "wxid_alice:3": (tall_png, "image/png"),
        "wxid_alice:4": (normal_png, "image/png"),
        "wxid_alice:10": (normal_png, "image/png"),
        "wxid_alice:11": (vid_bytes, "video/mp4"),
    }

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["v1", "media"] and parts[3] == "fetch":
            uid = parts[2]
            raw, mime = payload_by_uid[uid]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "status": "ready",
                    "msg_uid": uid,
                    "triggered": True,
                    "filename": f"{uid.replace(':', '_')}.png",
                    "mime": mime,
                    "size": len(raw),
                    "declared_size": len(raw),
                    "quality": "original",
                    "is_original": True,
                },
            )
        if len(parts) == 3 and parts[:2] == ["v1", "media"]:
            uid = parts[2]
            raw, mime = payload_by_uid[uid]
            return httpx.Response(200, content=raw, headers={"Content-Type": mime})
        return httpx.Response(200, json={"ok": True, "contacts": []})

    sent_files: list[dict[str, Any]] = []
    reject_photo_once = {"active": False}

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            if reject_photo_once["active"] and not kw.get("force_document", False):
                reject_photo_once["active"] = False
                raise PhotoInvalidDimensionsError(request=None)
            if isinstance(file, list):
                names = [getattr(f, "name", "") for f in file]
                sent_files.append({"chat_id": chat_id, "count": len(file), "names": names, **kw})
                return [SimpleNamespace(id=len(sent_files) * 10 + i) for i in range(len(file))]
            raw = file.getvalue() if hasattr(file, "getvalue") else b""
            sent_files.append({"chat_id": chat_id, "raw": raw, "name": getattr(file, "name", ""), **kw})
            return SimpleNamespace(id=len(sent_files))

        async def edit_message(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(id=1)

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
        album_window_sec=0.0,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("wxid_alice", -100555666, "Alice")
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), None)
    try:
        # 1. Normal 1072x858 PNG original -> inline Photo (`force_document=False`)
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_alice",
                    "msg_uid": "wxid_alice:1",
                    "svr_id": "501",
                    "is_sender": False,
                    "is_group": False,
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "media": {"available": True, "filename": "c47ba66.png", "size": len(normal_png), "is_original": True},
                },
            }
        )
        assert sent_files[-1]["force_document"] is False
        assert sent_files[-1]["name"].endswith(".png")

        # 2. Static WebP chat image -> converted to `.png` + `force_document=False` so Telethon sends as Photo (not Sticker!)
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_alice",
                    "msg_uid": "wxid_alice:2",
                    "svr_id": "502",
                    "is_sender": False,
                    "is_group": False,
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "media": {"available": True, "filename": "shot.webp", "size": len(static_webp), "is_original": True},
                },
            }
        )
        assert sent_files[-1]["force_document"] is False
        assert sent_files[-1]["name"].endswith(".png")
        assert sent_files[-1]["raw"][:8] == b"\x89PNG\r\n\x1a\n"

        # 3. Ultra-long 400x9600 (24:1 > 20:1) screenshot -> automatic `force_document=True` so Telegram keeps full clarity
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_alice",
                    "msg_uid": "wxid_alice:3",
                    "svr_id": "503",
                    "is_sender": False,
                    "is_group": False,
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "media": {"available": True, "filename": "long.png", "size": len(tall_png), "is_original": True},
                },
            }
        )
        assert sent_files[-1]["force_document"] is True

        # 4. Telegram PhotoInvalidDimensionsError at runtime -> automatic retry with `force_document=True`
        reject_photo_once["active"] = True
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_alice",
                    "msg_uid": "wxid_alice:4",
                    "svr_id": "504",
                    "is_sender": False,
                    "is_group": False,
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "media": {"available": True, "filename": "retry.png", "size": len(normal_png), "is_original": True},
                },
            }
        )
        assert sent_files[-1]["force_document"] is True

        # 5. Manual `[📥 让微信下载并回传]` callback on image -> also inline Photo (`force_document=False`)
        core._remember_unlanded_media(-100555666, 88, msg_type="image", filename="c47ba66.png", base_text="Alice")
        store.map_message(-100555666, "bot", 88, "wxid_alice", "wxid_alice:1", "501")
        cb_res = await core.handle_media_fetch_callback(
            f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
            sender_id=42,
            chat_id=-100555666,
            msg_id=88,
        )
        assert cb_res["status"] == "delivered"
        assert sent_files[-1]["force_document"] is False

        # 6. Mixed image + video WeChat album -> single inline visual media album (`force_document=False`, count=2)
        core.config.album_window_sec = 5.0
        sent_files.clear()
        for idx, (uid, mtype) in enumerate((("wxid_alice:10", "image"), ("wxid_alice:11", "video")), start=10):
            await core.handle_event(
                {
                    "id": idx,
                    "type": "message.created",
                    "data": {
                        "thread_id": "wxid_alice",
                        "msg_uid": uid,
                        "svr_id": f"5{idx}",
                        "is_sender": False,
                        "is_group": False,
                        "sender_name": "Alice",
                        "msg_type": mtype,
                        "media": {"available": True, "filename": f"m_{idx}", "is_original": True},
                    },
                }
            )
        await core.flush_album("wxid_alice")
        assert len(sent_files) == 1
        assert sent_files[0]["count"] == 2
        assert sent_files[0]["force_document"] is False
    finally:
        await core.stop()
        await wechat.close()
        store.close()
