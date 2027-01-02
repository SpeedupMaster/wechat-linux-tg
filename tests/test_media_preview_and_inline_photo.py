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
from tg_bridge.config import load_config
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
    edited_msgs: list[dict[str, Any]] = []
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

        async def edit_message(self, chat_id: int, msg_id: int, text: str = "", **kw: Any) -> Any:
            fobj = kw.get("file")
            raw = fobj.getvalue() if (fobj is not None and hasattr(fobj, "getvalue")) else None
            edited_msgs.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, "raw": raw, **kw})
            return SimpleNamespace(id=msg_id)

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

        # 5. Manual `[📥 让微信下载并回传]` callback on image -> updates in-place as inline Photo (`force_document=False`) with empty caption
        core._remember_unlanded_media(-100555666, 88, msg_type="image", filename="c47ba66.png", base_text="Alice")
        store.map_message(-100555666, "bot", 88, "wxid_alice", "wxid_alice:1", "501")
        cb_res = await core.handle_media_fetch_callback(
            f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
            sender_id=42,
            chat_id=-100555666,
            msg_id=88,
        )
        assert cb_res["status"] == "delivered"
        assert edited_msgs[-1]["msg_id"] == 88
        assert edited_msgs[-1]["force_document"] is False
        assert edited_msgs[-1]["text"] == ""
        assert edited_msgs[-1]["buttons"] is None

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


def _make_exif_quadrant_jpeg(
    raw_w: int = 400,
    raw_h: int = 300,
    *,
    orientation: int = 6,
    icc_profile: bytes | None = b"DISPLAY_P3_ICC_TEST",
) -> bytes:
    """Build a raw landscape JPEG with 4 distinct color quadrants and an EXIF Orientation tag.

    Raw quadrants before rotation:
      top-left     = RED    (240,  20,  20)
      top-right    = GREEN  ( 20, 220,  20)
      bottom-right = BLUE   ( 20,  40, 240)
      bottom-left  = YELLOW (240, 220,  20)
    After Orientation=6 (Rotate 90 CW -> portrait raw_h x raw_w):
      top-left     = YELLOW
      top-right    = RED
      bottom-right = GREEN
      bottom-left  = BLUE
    """
    im = Image.new("RGB", (raw_w, raw_h))
    half_w, half_h = raw_w // 2, raw_h // 2
    im.paste((240, 20, 20), (0, 0, half_w, half_h))
    im.paste((20, 220, 20), (half_w, 0, raw_w, half_h))
    im.paste((20, 40, 240), (half_w, half_h, raw_w, raw_h))
    im.paste((240, 220, 20), (0, half_h, half_w, raw_h))

    exif = Image.Exif()
    if orientation > 0:
        exif[0x0112] = orientation
    exif[0x010F] = "Apple"
    buf = io.BytesIO()
    save_kw: dict[str, Any] = {"format": "JPEG", "quality": 94, "subsampling": 0, "exif": exif.tobytes()}
    if icc_profile is not None:
        save_kw["icc_profile"] = icc_profile
    im.save(buf, **save_kw)
    return buf.getvalue()


def _assert_rotated_90cw_pixels_upright(img_bytes: bytes, *, expected_w: int = 300, expected_h: int = 400) -> None:
    with Image.open(io.BytesIO(img_bytes)) as img:
        assert img.size == (expected_w, expected_h), f"Expected upright {(expected_w, expected_h)}, got {img.size}"
        orient = img.getexif().get(0x0112)
        assert orient in (None, 1), f"Expected EXIF Orientation cleared or 1, got {orient}"
        rgb = img.convert("RGB")
        tl = rgb.getpixel((15, 15))
        tr = rgb.getpixel((expected_w - 15, 15))
        br = rgb.getpixel((expected_w - 15, expected_h - 15))
        bl = rgb.getpixel((15, expected_h - 15))
        # Top-left YELLOW, top-right RED, bottom-right GREEN, bottom-left BLUE
        assert tl[0] > 180 and tl[1] > 180 and tl[2] < 80, f"Top-left should be YELLOW, got {tl}"
        assert tr[0] > 180 and tr[1] < 80 and tr[2] < 80, f"Top-right should be RED, got {tr}"
        assert br[1] > 160 and br[0] < 80 and br[2] < 80, f"Bottom-right should be GREEN, got {br}"
        assert bl[2] > 180 and bl[0] < 80 and bl[1] < 90, f"Bottom-left should be BLUE, got {bl}"


async def test_self_sent_filehelper_auto_fetches_original_by_default(
    tmp_path: Path,
) -> None:
    """Default config must auto-fetch cross-device self-sent (`is_sender=True`, e.g. `filehelper` `📱 我 (手机端)`)
    original images without requiring manual button click.
    """
    from tg_bridge.config import load_config

    base_env = {"TG_API_ID": "12345", "TG_API_HASH": "hash", "TG_BOT_TOKEN": "123:tok"}
    repo_example_toml = Path(__file__).resolve().parents[1] / "config.example.toml"
    cfg_from_missing = load_config(env=base_env, toml_path=tmp_path / "none.toml", dotenv_path=tmp_path / ".env.none")
    cfg_from_example = load_config(env=base_env, toml_path=repo_example_toml, dotenv_path=tmp_path / ".env.none")
    assert cfg_from_missing.auto_fetch_self_images is True
    assert cfg_from_example.auto_fetch_self_images is True

    attach_preview = _make_exif_quadrant_jpeg(150, 200, orientation=1)
    hd_upright = _make_exif_quadrant_jpeg(300, 400, orientation=1)
    fetch_calls: list[str] = []
    landed_hd: set[str] = set()

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["v1", "media"] and parts[3] == "fetch":
            uid = parts[2]
            fetch_calls.append(uid)
            landed_hd.add(uid)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "status": "ready",
                    "msg_uid": uid,
                    "triggered": True,
                    "filename": "5e109f3d2bb27c51a15f33f142261c54.jpg",
                    "mime": "image/jpeg",
                    "size": len(hd_upright),
                    "declared_size": len(hd_upright),
                    "quality": "original",
                    "is_original": True,
                },
            )
        if len(parts) == 3 and parts[:2] == ["v1", "media"]:
            uid = parts[2]
            body = hd_upright if uid in landed_hd else attach_preview
            return httpx.Response(200, content=body, headers={"Content-Type": "image/jpeg"})
        return httpx.Response(200, json={"ok": True, "contacts": []})

    sent_files: list[dict[str, Any]] = []

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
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
        data_dir=tmp_path / "bridge_self",
        album_window_sec=0.0,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("filehelper", -100777888, "文件传输助手")
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), None)
    try:
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "filehelper",
                    "msg_uid": "filehelper:1",
                    "svr_id": "9001",
                    "is_sender": True,
                    "is_group": False,
                    "sender_name": "",
                    "msg_type": "image",
                    "media": {
                        "available": True,
                        "has_thumb": True,
                        "is_original": False,
                        "quality": "attach",
                        "size": len(attach_preview),
                        "declared_size": 5_662_310,
                        "filename": "5e109f3d2bb27c51a15f33f142261c54.jpg",
                    },
                },
            }
        )
        assert fetch_calls == ["filehelper:1"]
        assert len(sent_files) == 1
        assert "已回传当前可用版本" not in str(sent_files[0].get("caption") or "")
        assert sent_files[0]["force_document"] is False
        assert sent_files[0]["raw"] == hd_upright
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_exif_orientation_transposed_across_inline_streamed_album_and_clipboard(
    tmp_path: Path,
) -> None:
    """EXIF Orientation (2..8) must be baked into upright pixels while preserving Make/ICC across single,
    manual callback, streamed (`>8 MiB`), album, and TG->WeChat clipboard pipelines; Orientation=1 stays untouched.
    """
    from tg_bridge.media import normalize_image_bytes_and_filename, probe_image_dimensions
    from wechat_box.ui.queue import _is_static_image_to_png

    # 1. Orientation=1 JPEG is byte-for-byte untouched; Orientation=6 JPEG is transposed to 300x400 keeping Make & ICC
    upright_raw = _make_exif_quadrant_jpeg(300, 400, orientation=1)
    norm_same, _, _ = normalize_image_bytes_and_filename(upright_raw, "image/jpeg", "plain.jpg")
    assert norm_same == upright_raw

    exif_rot_jpg = _make_exif_quadrant_jpeg(400, 300, orientation=6, icc_profile=b"DISPLAY_P3_ICC_TEST")
    assert probe_image_dimensions(exif_rot_jpg) == (300, 400)
    norm_rot, norm_mime, norm_name = normalize_image_bytes_and_filename(exif_rot_jpg, "image/jpeg", "5e109f3d.jpg")
    assert norm_mime == "image/jpeg"
    assert norm_name == "5e109f3d.jpg"
    _assert_rotated_90cw_pixels_upright(norm_rot, expected_w=300, expected_h=400)
    with Image.open(io.BytesIO(norm_rot)) as chk_im:
        assert chk_im.getexif().get(0x010F) == "Apple"
        assert chk_im.info.get("icc_profile") == b"DISPLAY_P3_ICC_TEST"

    # 2. Outbound TG -> WeChat clipboard PNG conversion also honors EXIF Orientation=6
    src_jpg_path = tmp_path / "tg_orig_doc.jpg"
    src_jpg_path.write_bytes(exif_rot_jpg)
    clip_png = _is_static_image_to_png(src_jpg_path)
    assert clip_png is not None
    _assert_rotated_90cw_pixels_upright(clip_png, expected_w=300, expected_h=400)

    # 3. Inbound streamed (>8 MiB threshold) single delivery, manual `[📥 让微信下载并回传]` callback, and album
    def _wx_handler(req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["v1", "media"] and parts[3] == "fetch":
            uid = parts[2]
            reported_sz = (9 * 1024 * 1024) if uid.endswith(":2") else len(exif_rot_jpg)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "status": "ready",
                    "msg_uid": uid,
                    "triggered": True,
                    "filename": "5e109f3d2bb27c51a15f33f142261c54.jpg",
                    "mime": "image/jpeg",
                    "size": reported_sz,
                    "declared_size": reported_sz,
                    "quality": "original",
                    "is_original": True,
                },
            )
        if len(parts) == 3 and parts[:2] == ["v1", "media"]:
            return httpx.Response(200, content=exif_rot_jpg, headers={"Content-Type": "image/jpeg"})
        return httpx.Response(200, json={"ok": True, "contacts": []})

    sent_files: list[dict[str, Any]] = []
    edited_msgs: list[dict[str, Any]] = []

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def upload_file(self, file_data: Any, *, file_name: str = "") -> Any:
            raw = Path(file_data).read_bytes() if isinstance(file_data, Path) else bytes(file_data)
            bio = io.BytesIO(raw)
            bio.name = file_name or "uploaded.jpg"
            return bio

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            if isinstance(file, list):
                raws = [f.getvalue() for f in file]
                sent_files.append({"chat_id": chat_id, "raws": raws, **kw})
                return [SimpleNamespace(id=len(sent_files) * 10 + i) for i in range(len(file))]
            raw = file.getvalue() if hasattr(file, "getvalue") else (Path(file).read_bytes() if isinstance(file, Path) else b"")
            sent_files.append({"chat_id": chat_id, "raw": raw, "name": getattr(file, "name", ""), **kw})
            return SimpleNamespace(id=len(sent_files))

        async def edit_message(self, chat_id: int, msg_id: int, text: str = "", **kw: Any) -> Any:
            fobj = kw.get("file")
            raw = fobj.getvalue() if (fobj is not None and hasattr(fobj, "getvalue")) else None
            edited_msgs.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, "raw": raw, **kw})
            return SimpleNamespace(id=msg_id)

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path / "bridge_exif",
        album_window_sec=0.0,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("wxid_alice", -100777999, "Alice")
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), None)
    try:
        # A. Streamed (>8 MiB declared_size) single inbound original image
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_alice",
                    "msg_uid": "wxid_alice:1",
                    "svr_id": "8001",
                    "is_sender": False,
                    "is_group": False,
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "media": {
                        "available": True,
                        "is_original": True,
                        "size": 9 * 1024 * 1024,
                        "declared_size": 9 * 1024 * 1024,
                        "filename": "streamed_orig.jpg",
                    },
                },
            }
        )
        assert sent_files[-1]["force_document"] is False
        _assert_rotated_90cw_pixels_upright(sent_files[-1]["raw"], expected_w=300, expected_h=400)

        # B. Manual `[📥 让微信下载并回传]` streamed (>8 MiB) callback updates in-place with upright 300×400 pixels and clears caption
        core._remember_unlanded_media(
            -100777999,
            99,
            msg_type="image",
            filename="5e109f3d2bb27c51a15f33f142261c54.jpg",
            base_text="<b>📱 我 (手机端)</b>",
        )
        store.map_message(-100777999, "bot", 99, "wxid_alice", "wxid_alice:2", "8002")
        cb_res = await core.handle_media_fetch_callback(
            f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
            sender_id=42,
            chat_id=-100777999,
            msg_id=99,
        )
        assert cb_res["status"] == "delivered"
        assert cb_res["is_original"] is True
        assert edited_msgs[-1]["msg_id"] == 99
        assert edited_msgs[-1]["text"] == ""
        assert edited_msgs[-1]["buttons"] is None
        assert edited_msgs[-1]["force_document"] is False
        _assert_rotated_90cw_pixels_upright(edited_msgs[-1]["raw"], expected_w=300, expected_h=400)

        # C. Multi-image album with EXIF Orientation=6 JPEGs
        core.config.album_window_sec = 5.0
        for idx in (3, 4):
            await core.handle_event(
                {
                    "id": idx,
                    "type": "message.created",
                    "data": {
                        "thread_id": "wxid_alice",
                        "msg_uid": f"wxid_alice:{idx}",
                        "svr_id": f"800{idx}",
                        "is_sender": False,
                        "is_group": False,
                        "sender_name": "Alice",
                        "msg_type": "image",
                        "media": {"available": True, "is_original": True, "filename": f"alb_{idx}.jpg"},
                    },
                }
            )
        await core.flush_album("wxid_alice")
        assert len(sent_files[-1]["raws"]) == 2
        for raw_item in sent_files[-1]["raws"]:
            _assert_rotated_90cw_pixels_upright(raw_item, expected_w=300, expected_h=400)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_ui_queue_waits_for_slow_qml_preview_original_button_under_production_settle() -> None:
    """When QML Image Viewer opens immediately on fresh image arrival but renders '查看原图 (5.4M)' after ~0.85s,
    UIQueue (`switch_settle_sec=0.22`) must wait up to the extended preview budget and click it.
    """
    peer = "文件传输助手"
    opened_at: dict[str, float] = {"t": 0.0}
    state = {"preview_open": False}
    clicks: list[tuple[int, int, int]] = []

    class _SlowPreviewAtspi:
        def _root(self) -> AtspiNode:
            if state["preview_open"]:
                extra: list[AtspiNode] = []
                if (time.monotonic() - opened_at["t"]) >= 0.80:
                    extra.append(
                        AtspiNode(
                            role="push button",
                            name="查看原图 (5.4M)",
                            text="查看原图 (5.4M)",
                            bounds=(570, 1240, 140, 34),
                            states=frozenset({"enabled", "sensitive", "showing", "visible"}),
                        )
                    )
                pwin = _build_english_preview_window(extra_children=extra).children[1]
                return _build_main_chat_root(peer, preview_win=pwin)
            return _build_main_chat_root(peer)

        def get_wechat_root(self) -> AtspiNode:
            return self._root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return self._root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _SlowPreviewX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks_n: int = 1) -> None:
            _ = clicks_n
            clicks.append((x, y, button))
            if button == 1 and not state["preview_open"] and x >= 350 and 180 <= y <= 360:
                state["preview_open"] = True
                opened_at["t"] = time.monotonic()

        async def key_press(self, key: str) -> None:
            if key == "Escape":
                state["preview_open"] = False

        async def hotkey(self, *_keys: str) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    class _WatcherStub:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "filehelper",
                "search_term": peer,
                "expected_titles": [peer, "File Transfer"],
                "unique_display_title": peer,
                "is_group": False,
            }

        def inspect_target_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "local_id": 1,
                "svr_id": "9001",
                "msg_uid": "filehelper:1",
                "msg_type": "image",
                "is_outbound": True,
                "side_offset": 0,
                "total_offset": 0,
                "filename": "",
                "text": "",
            }

        async def wait_for_media_landing(self, *_a: Any, **_kw: Any) -> None:
            return None

    q = UIQueue(
        atspi=_SlowPreviewAtspi(),  # type: ignore[arg-type]
        x11=_SlowPreviewX11(),  # type: ignore[arg-type]
        watcher=_WatcherStub(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.22,
    )
    res = await q.trigger_media_download("filehelper", msg_uid="filehelper:1")
    assert res["button_clicked"] is True
    assert res["trigger_method"] == "preview_original_button"
    assert res["matched_control"] == "查看原图 (5.4M)"
    assert (640, 1257, 1) in clicks


async def test_auto_landed_original_on_preview_open_exits_fast_without_context_menu_and_skips_stale_album_wait(
    tmp_path: Path,
) -> None:
    """Reproduces production `filehelper:8` delay:
    1. Under production `switch_settle_sec=0.45`, opening Preview on an image auto-lands `_h.dat` original
       without rendering any 'View full image' button; UIQueue must detect the landed original via forced
       refresh, exit Preview in <1.2s (not 4.7s), and skip the 1.2s right-click context menu.
    2. When a single image event sat in `SSEDispatcher` behind an earlier slow message for longer than
       `album_window_sec` with an empty thread queue, `BridgeCore` must deliver it immediately without
       sleeping another full `album_window_sec`.
    """
    acct_root = tmp_path / "xwechat_files" / "wxid_me_2222"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    attach_dir = acct_root / "msg" / "attach" / "9e83d4fb" / "2026-12" / "Img"
    attach_dir.mkdir(parents=True)

    tid = "filehelper"
    peer = "File Transfer"
    tname = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    img_md5 = "a1b2c3d4e5f60718293a4b5c6d7e8f90"

    img_buf = io.BytesIO()
    Image.new("RGB", (800, 600), (120, 180, 210)).save(img_buf, format="JPEG", quality=80)
    raw_jpg = img_buf.getvalue()
    attach_payload = raw_jpg + (b"\x00" * max(0, 25_731 - len(raw_jpg)))
    orig_payload = raw_jpg + (b"\x00" * max(0, 55_211 - len(raw_jpg)))

    attach_file = attach_dir / f"{img_md5}.dat"
    orig_file = attach_dir / f"{img_md5}_h.dat"
    attach_file.write_bytes(attach_payload)

    img_xml = f'<msg><img md5="{img_md5}" hdlength="29066" length="25731" /></msg>'
    msg_db = db_storage / "message" / "message_0.db"
    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (8, 890008, 3, 1798684990, 1, ?)', (img_xml,))
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_root / "msg",
        bootstrap_from_zero=True,
        media_wait_timeout=0.0,
        wait_backoff_s=(0.10, 0.20),
    )
    watcher._contacts_cache[tid] = {
        "wxid": tid,
        "alias": "",
        "nickname": peer,
        "remark": "",
        "is_group": False,
    }
    await watcher.poll_once(force=True)
    # Prime directory mtime cache with only `attach` landed before UI preview click
    pre_info = watcher.resolve_media("filehelper:8", tier="full")
    assert pre_info is not None and pre_info["is_original"] is False

    preview_state = {"open": False}
    clicks: list[tuple[int, int, int]] = []

    class _AutoOrigAtspi:
        def _root(self) -> AtspiNode:
            pwin = _build_english_preview_window().children[1] if preview_state["open"] else None
            return _build_main_chat_root(peer, preview_win=pwin)

        def get_wechat_root(self) -> AtspiNode:
            return self._root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return self._root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _AutoOrigX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks_n: int = 1) -> None:
            _ = clicks_n
            clicks.append((x, y, button))
            if button == 1 and not preview_state["open"] and x >= 350 and 180 <= y <= 360:
                preview_state["open"] = True
                # Opening WeChat 4.1.13 Image Viewer auto-downloads `_h.dat` original without any button
                orig_file.write_bytes(orig_payload)

        async def key_press(self, key: str) -> None:
            if key == "Escape":
                preview_state["open"] = False

        async def hotkey(self, *_keys: str) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    q = UIQueue(
        atspi=_AutoOrigAtspi(),  # type: ignore[arg-type]
        x11=_AutoOrigX11(),  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.45,
    )
    try:
        t0 = time.monotonic()
        trig = await q.trigger_media_download("filehelper", msg_uid="filehelper:8")
        trig_elapsed = time.monotonic() - t0
        assert trig_elapsed < 1.3, f"Expected fast preview exit once _h.dat landed, took {trig_elapsed:.2f}s"
        assert trig["immediate_file_changed"] is True
        assert trig["immediate_after_size"] == len(orig_payload)
        assert not any(btn == 3 for _, _, btn in clicks), f"Should skip right-click context menu once original landed: {clicks}"
    finally:
        await watcher.stop()
        pool.close()

    # Part 2: Single image queued in SSEDispatcher behind a slow preceding message (> album_window_sec)
    def _wx_mock(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/filehelper:8":
            return httpx.Response(200, content=raw_jpg, headers={"Content-Type": "image/jpeg"})
        return httpx.Response(200, json={"ok": True, "contacts": []})

    delivered_at: dict[str, float] = {}

    class _TimingBot:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            _ = (chat_id, kw)
            if "slow-first" in text:
                await asyncio.sleep(0.75)
                delivered_at["first_done"] = time.monotonic()
            return SimpleNamespace(id=1, message=text, date=1798685000)

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            _ = (chat_id, file, kw)
            delivered_at["image_sent"] = time.monotonic()
            return SimpleNamespace(id=2, message="", date=1798685001)

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path / "bridge_data",
        album_window_sec=0.65,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("filehelper", -100777888, "File Transfer")
    wx_client = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_mock))
    core = BridgeCore(cfg, store, wx_client, _TimingBot(), None)
    try:
        await core._dispatcher.submit(
            {
                "id": 10,
                "type": "message.created",
                "data": {
                    "thread_id": "filehelper",
                    "msg_uid": "filehelper:7",
                    "svr_id": "707",
                    "is_sender": True,
                    "is_group": False,
                    "msg_type": "text",
                    "text": "slow-first",
                },
            }
        )
        await core._dispatcher.submit(
            {
                "id": 11,
                "type": "message.created",
                "data": {
                    "thread_id": "filehelper",
                    "msg_uid": "filehelper:8",
                    "svr_id": "708",
                    "is_sender": True,
                    "is_group": False,
                    "msg_type": "image",
                    "media": {"available": True, "is_original": True, "filename": "img8.jpg"},
                },
            }
        )
        await core._dispatcher.drain()
        assert "image_sent" in delivered_at, "Queued single image was not delivered"
        lag_after_first = delivered_at["image_sent"] - delivered_at["first_done"]
        assert lag_after_first < 0.30, (
            f"Single image already queued >album_window_sec waited another {lag_after_first:.2f}s"
        )
    finally:
        await core.stop()
        await wx_client.close()
        store.close()


def test_transcode_wxgf_preserves_native_resolution_for_static_photos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Static WXGF chat/Moments photos must NOT be downscaled to sticker max_edge=384 (`175x384`)."""
    from tg_bridge import media as media_mod
    from tg_bridge import stickers as stickers_mod

    # Minimal WXGF header with 1080x2370 canvas dimensions
    fake_wxgf = b"wxgf\x0f\x00\x05" + (1080).to_bytes(2, "big") + (2370).to_bytes(2, "big") + b"\x00" * 12
    captured_cmds: list[list[str]] = []

    png_buf = io.BytesIO()
    Image.new("RGB", (1080, 2370), (20, 40, 60)).save(png_buf, format="PNG")
    out_png = png_buf.getvalue()

    def _fake_wxgf_streams(data: bytes) -> tuple[list[bytes], list[bytes]]:
        assert data == fake_wxgf
        return [b"\x00\x00\x00\x01\x40\x01"], []

    def _fake_subproc_run(cmd: list[str], **_kw: Any) -> Any:
        captured_cmds.append(list(cmd))
        Path(cmd[-1]).write_bytes(out_png)
        return SimpleNamespace(returncode=0, stderr=b"")

    monkeypatch.setattr(stickers_mod, "find_ffmpeg", lambda _b="ffmpeg": "/usr/bin/ffmpeg")
    monkeypatch.setattr(stickers_mod, "_wxgf_streams", _fake_wxgf_streams)
    monkeypatch.setattr(stickers_mod.subprocess, "run", _fake_subproc_run)

    res = media_mod.transcode_wxgf_to_png_or_gif(fake_wxgf)
    assert res is not None
    raw_out, mime_out = res
    assert mime_out == "image/png"
    assert raw_out == out_png
    assert len(captured_cmds) == 1
    fc_idx = captured_cmds[0].index("-filter_complex")
    filtergraph = captured_cmds[0][fc_idx + 1]
    assert "scale=" not in filtergraph, f"Static WXGF photo must keep native resolution, got filter: {filtergraph}"
    assert "format=rgb24" in filtergraph, f"Opaque static WXGF should use rgb24, got filter: {filtergraph}"


@pytest.mark.asyncio
async def test_wxgf_attach_image_without_hd_size_marked_original(tmp_path: Path) -> None:
    """WXGF (HEVC) attach `.dat` with `hd_size=0` must be marked `is_original=True` despite smaller size than XML JPEG `length`."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from wechat_box.dat_decrypt import V4_MAGIC_V2, sniff_dat_mime
    from wechat_box.watcher.media_locator import evaluate_landed_media_quality

    acct_root = tmp_path / "xwechat_files" / "wxid_wxgf_test"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    attach_dir = acct_root / "msg" / "attach" / "aa" / "2027-01" / "Img"
    attach_dir.mkdir(parents=True)

    # 1. Verify header-only `sniff_dat_mime` on V3 XOR, V4 V2 AES, and plaintext WXGF/JPEG
    wxgf_plain = b"wxgf\x0f\x00\x05" + (1080).to_bytes(2, "big") + (2370).to_bytes(2, "big") + b"\xab" * 136_239
    v3_xor_key = 0x5A
    v3_path = attach_dir / "11111111111111111111111111111111.dat"
    v3_path.write_bytes(bytes(b ^ v3_xor_key for b in wxgf_plain))
    assert sniff_dat_mime(v3_path) == "image/wxgf"

    aes_key = b"0123456789abcdef"
    enc = Cipher(algorithms.AES(aes_key), modes.ECB()).encryptor()
    aes_body = enc.update(wxgf_plain[:1024]) + enc.finalize()
    v4_v2_header = V4_MAGIC_V2 + (1024).to_bytes(4, "little") + (0).to_bytes(4, "little") + b"\x00"
    v4_path = attach_dir / "22222222222222222222222222222222.dat"
    v4_path.write_bytes(v4_v2_header + aes_body + wxgf_plain[1024:])
    assert sniff_dat_mime(v4_path, aes_key=aes_key) == "image/wxgf"

    # 2. Direct quality check: WXGF attach with hd_size=0 vs declared_size=1,257,579 -> original!
    q, is_orig, decl_sz, loc_sz = evaluate_landed_media_quality(
        v3_path,
        None,
        msg_type="image",
        media_meta={"hd_size": 0, "declared_size": 1_257_579},
        detected_mime="image/wxgf",
    )
    assert q == "original"
    assert is_orig is True
    assert decl_sz == 1_257_579
    assert loc_sz == len(wxgf_plain)

    # 3. WXGF attach when hd_size > 0 still stays `is_original=False` so auto-fetch can look for `_h.dat`
    q_hd, is_orig_hd, _, _ = evaluate_landed_media_quality(
        v3_path,
        None,
        msg_type="image",
        media_meta={"hd_size": 1_257_579, "declared_size": 1_257_579},
        detected_mime="image/wxgf",
    )
    assert q_hd == "attach"
    assert is_orig_hd is False

    # 4. End-to-end DBWatcher emits `is_original=True` for WXGF V4 V2 `.dat` when XML has `length` only (no `hdlength`)
    tid = "wxid_friend"
    tname = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    img_md5 = "22222222222222222222222222222222"
    img_xml = f'<msg><img md5="{img_md5}" length="1257579" cdnthumbwidth="175" cdnthumbheight="384" /></msg>'
    conn = sqlite3.connect(db_storage / "message" / "message_0.db")
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (242, 990242, 3, 0, ?)', (img_xml,))
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_root / "msg",
        bootstrap_from_zero=True,
        media_wait_timeout=0.0,
        dat_aes_key=aes_key,
    )
    try:
        await watcher.poll_once(force=True)
        events = watcher.get_events_after(0)
        img_ev = next(e for e in events if e["type"] == "message.created")
        assert img_ev["data"]["media"]["is_original"] is True
        assert img_ev["data"]["media"]["quality"] == "original"
        resolved = watcher.resolve_media(f"{tid}:242", tier="full")
        assert resolved is not None
        assert resolved["is_original"] is True
    finally:
        await watcher.stop()
        pool.close()


@pytest.mark.asyncio
async def test_media_fetch_callback_in_place_update_and_clear_caption(tmp_path: Path) -> None:
    """Clicking `[📥 让微信下载并回传]` must update media messages in-place (clearing all text on original image
    in both DM and group chats), avoid duplicate messages on partial fallback, and send+delete on text-only placeholders.
    """
    small_buf = io.BytesIO()
    Image.new("RGB", (175, 384), (80, 90, 100)).save(small_buf, format="PNG")
    small_png = small_buf.getvalue()

    med_buf = io.BytesIO()
    Image.new("RGB", (540, 1185), (120, 130, 140)).save(med_buf, format="PNG")
    med_png = med_buf.getvalue()

    orig_buf = io.BytesIO()
    Image.new("RGB", (1080, 2370), (200, 160, 120)).save(orig_buf, format="PNG")
    orig_png = orig_buf.getvalue()

    pdf_bytes = b"%PDF-1.4\n%test-pdf-payload\n"

    fetch_scenarios: dict[str, tuple[dict[str, Any], bytes, str]] = {
        "wxid_alice:1": (
            {"ok": True, "msg_uid": "wxid_alice:1", "filename": "dm_orig.png", "size": len(orig_png), "declared_size": len(orig_png), "is_original": True},
            orig_png,
            "image/png",
        ),
        "1001@chatroom:2": (
            {"ok": True, "msg_uid": "1001@chatroom:2", "filename": "grp_orig.png", "size": len(orig_png), "declared_size": len(orig_png), "is_original": True},
            orig_png,
            "image/png",
        ),
        "wxid_alice:3": (
            {"ok": True, "msg_uid": "wxid_alice:3", "filename": "same_partial.png", "size": len(small_png), "declared_size": 1_257_579, "is_original": False, "untriggered_reason": "original_button_not_found"},
            small_png,
            "image/png",
        ),
        "wxid_alice:4": (
            {"ok": True, "msg_uid": "wxid_alice:4", "filename": "better_partial.png", "size": len(med_png), "declared_size": 1_257_579, "is_original": False, "untriggered_reason": "original_button_not_found"},
            med_png,
            "image/png",
        ),
        "wxid_alice:5": (
            {"ok": True, "msg_uid": "wxid_alice:5", "filename": "report.pdf", "size": len(pdf_bytes), "declared_size": len(pdf_bytes), "is_original": True},
            pdf_bytes,
            "application/pdf",
        ),
        "wxid_alice:6": (
            {"ok": True, "msg_uid": "wxid_alice:6", "filename": "no_thumb_orig.png", "size": len(orig_png), "declared_size": len(orig_png), "is_original": True},
            orig_png,
            "image/png",
        ),
    }

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        if len(parts) == 4 and parts[:2] == ["v1", "media"] and parts[3] == "fetch":
            uid = parts[2]
            return httpx.Response(200, json=fetch_scenarios[uid][0])
        if len(parts) == 3 and parts[:2] == ["v1", "media"]:
            uid = parts[2]
            _, payload, mime = fetch_scenarios[uid]
            return httpx.Response(200, content=payload, headers={"Content-Type": mime})
        return httpx.Response(200, json={"ok": True, "contacts": []})

    sent_files: list[dict[str, Any]] = []
    edited_msgs: list[dict[str, Any]] = []
    deleted_msgs: list[tuple[int, list[int]]] = []

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            raw = file.getvalue() if hasattr(file, "getvalue") else b""
            sent_files.append({"chat_id": chat_id, "raw": raw, "name": getattr(file, "name", ""), **kw})
            return SimpleNamespace(id=500 + len(sent_files))

        async def edit_message(self, chat_id: int, msg_id: int, text: str = "", **kw: Any) -> Any:
            fobj = kw.get("file")
            raw = fobj.getvalue() if (fobj is not None and hasattr(fobj, "getvalue")) else None
            edited_msgs.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, "raw": raw, **kw})
            return SimpleNamespace(id=msg_id)

        async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> Any:
            deleted_msgs.append((chat_id, list(msg_ids)))
            return True

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path / "tg_inplace",
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("wxid_alice", -100111, "Alice")
    store.link("1001@chatroom", -100222, "Group")
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), None)
    try:
        # 1. DM media placeholder + original image -> in-place edit with file, EMPTY text, NO buttons, ZERO send_file!
        core._remember_unlanded_media(-100111, 10, msg_type="image", filename="dm_orig.png", base_text="", has_media=True, delivered_size=len(small_png))
        store.map_message(-100111, "bot", 10, "wxid_alice", "wxid_alice:1", "901")
        r1 = await core.handle_media_fetch_callback(f"{MEDIA_FETCH_CALLBACK_PREFIX}run", sender_id=42, chat_id=-100111, msg_id=10)
        assert r1["status"] == "delivered" and r1["is_original"] is True
        assert len(sent_files) == 0, "Must update in-place instead of sending a second message"
        assert edited_msgs[-1]["msg_id"] == 10
        assert edited_msgs[-1]["raw"] == orig_png
        assert edited_msgs[-1]["text"] == ""
        assert edited_msgs[-1]["buttons"] is None

        # 2. Group media placeholder (with sender header & quote in base_text) + original image -> ALSO clears all text!
        core._remember_unlanded_media(
            -100222,
            20,
            msg_type="image",
            filename="grp_orig.png",
            base_text="<b>张三</b>\n<blockquote>引用</blockquote>",
            has_media=True,
            delivered_size=len(small_png),
        )
        store.map_message(-100222, "bot", 20, "1001@chatroom", "1001@chatroom:2", "902")
        r2 = await core.handle_media_fetch_callback(f"{MEDIA_FETCH_CALLBACK_PREFIX}run", sender_id=42, chat_id=-100222, msg_id=20)
        assert r2["status"] == "delivered" and r2["is_original"] is True
        assert len(sent_files) == 0
        assert edited_msgs[-1]["msg_id"] == 20
        assert edited_msgs[-1]["raw"] == orig_png
        assert edited_msgs[-1]["text"] == ""
        assert edited_msgs[-1]["buttons"] is None

        # 3. Partial fallback with UNCHANGED size -> NO send_file, NO file re-upload, only caption edit + keep retry button
        edited_msgs.clear()
        core._remember_unlanded_media(-100111, 30, msg_type="image", filename="same_partial.png", base_text="", has_media=True, delivered_size=len(small_png))
        store.map_message(-100111, "bot", 30, "wxid_alice", "wxid_alice:3", "903")
        r3 = await core.handle_media_fetch_callback(f"{MEDIA_FETCH_CALLBACK_PREFIX}run", sender_id=42, chat_id=-100111, msg_id=30)
        assert r3["status"] == "delivered" and r3["is_original"] is False
        assert len(sent_files) == 0
        assert edited_msgs[-1]["raw"] is None
        assert "查看原图" in edited_msgs[-1]["text"]
        assert edited_msgs[-1]["buttons"] is not None

        # 4. Partial fallback with IMPROVED larger size -> NO send_file, in-place media edit with better image + keep button
        edited_msgs.clear()
        core._remember_unlanded_media(-100111, 40, msg_type="image", filename="better_partial.png", base_text="", has_media=True, delivered_size=len(small_png))
        store.map_message(-100111, "bot", 40, "wxid_alice", "wxid_alice:4", "904")
        r4 = await core.handle_media_fetch_callback(f"{MEDIA_FETCH_CALLBACK_PREFIX}run", sender_id=42, chat_id=-100111, msg_id=40)
        assert r4["status"] == "delivered" and r4["is_original"] is False
        assert len(sent_files) == 0
        assert edited_msgs[-1]["raw"] == med_png
        assert "540×1185" in edited_msgs[-1]["text"]
        assert edited_msgs[-1]["buttons"] is not None

        # 5. Text-only placeholder (file, has_media=False) -> send_file + delete old text placeholder
        core._remember_unlanded_media(-100111, 50, msg_type="file", filename="report.pdf", base_text="[文件] report.pdf", has_media=False, delivered_size=0)
        store.map_message(-100111, "bot", 50, "wxid_alice", "wxid_alice:5", "905")
        r5 = await core.handle_media_fetch_callback(f"{MEDIA_FETCH_CALLBACK_PREFIX}run", sender_id=42, chat_id=-100111, msg_id=50)
        assert r5["status"] == "delivered" and r5["is_original"] is True
        assert len(sent_files) == 1
        assert sent_files[-1]["raw"] == pdf_bytes
        assert sent_files[-1]["force_document"] is True
        assert (-100111, [50]) in deleted_msgs

        # 6. Text-only image placeholder (no thumb, has_media=False) + original -> send_file with NO caption + delete placeholder
        core._remember_unlanded_media(-100111, 60, msg_type="image", filename="no_thumb_orig.png", base_text="[图片]", has_media=False, delivered_size=0)
        store.map_message(-100111, "bot", 60, "wxid_alice", "wxid_alice:6", "906")
        r6 = await core.handle_media_fetch_callback(f"{MEDIA_FETCH_CALLBACK_PREFIX}run", sender_id=42, chat_id=-100111, msg_id=60)
        assert r6["status"] == "delivered" and r6["is_original"] is True
        assert len(sent_files) == 2
        assert sent_files[-1]["raw"] == orig_png
        assert not sent_files[-1].get("caption")
        assert (-100111, [60]) in deleted_msgs
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_video_fetch_left_clicks_first_waits_past_2s_and_preserves_error_caption(
    tmp_path: Path,
) -> None:
    """Video (`msg_type='video'`) fetch must left-click bubble FIRST (never opening QMenu right-click first,
    which swallows Button1), wait past 2.0s for async in-bubble `.mp4` CDN download (including `rawmd5.mp4`),
    dismiss any auto-opened Video Player after landing, and keep warning text visible if `fetch_media` errors.
    """
    peer = "永明圈圈"
    tid = "99887766@chatroom"
    tname = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    vid_md5 = "aaaa1111bbbb2222cccc3333dddd4444"
    raw_md5 = "eeee5555ffff66667777888899990000"

    acct_root = tmp_path / "xwechat_files" / "wxid_vid_test"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    video_dir = acct_root / "msg" / "video" / "2027-01"
    video_dir.mkdir(parents=True)

    thumb_buf = io.BytesIO()
    Image.new("RGB", (180, 320), (140, 120, 90)).save(thumb_buf, format="JPEG", quality=75)
    (video_dir / f"{vid_md5}_thumb.jpg").write_bytes(thumb_buf.getvalue())
    mp4_file = video_dir / f"{raw_md5}.mp4"
    mp4_bytes = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"V" * 4096)

    vid_xml = (
        f'<msg><videomsg md5="{vid_md5}" rawmd5="{raw_md5}" '
        f'length="{len(mp4_bytes)}" playlength="11" cdnthumbwidth="180" cdnthumbheight="320" /></msg>'
    )
    msg_db = db_storage / "message" / "message_0.db"
    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (2, 880002, 43, 1798879600, 0, ?)', (vid_xml,))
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
        "is_group": True,
    }

    ui_state: dict[str, Any] = {
        "menu_open": False,
        "qmenu_grab_active": False,
        "player_open": False,
        "escape_count": 0,
    }
    clicks: list[tuple[int, int, int]] = []
    bg_tasks: list[asyncio.Task[None]] = []

    class _VideoAtspi:
        def _root(self) -> AtspiNode:
            pwin = _build_english_preview_window().children[1] if ui_state["player_open"] else None
            menu = (
                AtspiNode(
                    role="popup menu",
                    name="Menu",
                    bounds=(440, 422, 160, 180),
                    states=frozenset({"showing", "visible"}),
                    children=[
                        AtspiNode(
                            role="menu item",
                            name="Forward",
                            bounds=(444, 430, 150, 28),
                            states=frozenset({"enabled", "showing", "visible"}),
                        )
                    ],
                )
                if ui_state["menu_open"]
                else None
            )
            return _build_main_chat_root(peer, preview_win=pwin, context_menu=menu)

        def get_wechat_root(self) -> AtspiNode:
            return self._root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return self._root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _QMenuGrabVideoX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks_n: int = 1) -> None:
            _ = clicks_n
            clicks.append((x, y, button))
            if button == 3:
                ui_state["menu_open"] = True
                # Real Qt6 QMenu pointer grab swallows the immediately following Button1 after Escape
                ui_state["qmenu_grab_active"] = True
                return
            if button == 1 and x >= 350 and 180 <= y <= 380:
                if ui_state["qmenu_grab_active"]:
                    return
                # In-bubble circular progress takes 2.3s (> old 2.0s bailout) before writing `<rawmd5>.mp4`
                # and popping open the standalone Video Player window!
                async def _delayed_mp4_land() -> None:
                    await asyncio.sleep(2.3)
                    mp4_file.write_bytes(mp4_bytes)
                    ui_state["player_open"] = True

                bg_tasks.append(asyncio.create_task(_delayed_mp4_land()))

        async def key_press(self, key: str) -> None:
            if key == "Escape":
                ui_state["escape_count"] += 1
                if ui_state["menu_open"]:
                    ui_state["menu_open"] = False
                elif ui_state["player_open"]:
                    ui_state["player_open"] = False

        async def hotkey(self, *_keys: str) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    atspi = _VideoAtspi()
    q = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=_QMenuGrabVideoX11(),  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.05,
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
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer secret-tok"}) as http:
            resp = await asyncio.wait_for(
                http.post(
                    f"{base_url}/v1/media/{tid}:2/fetch",
                    json={"thread_id": tid, "timeout": 15.0},
                ),
                timeout=10.0,
            )
            body = await resp.json()

        assert resp.status == 200, f"Expected 200 video fetch, got {resp.status}: {body}"
        assert body["ok"] is True
        assert body["size"] == len(mp4_bytes)
        assert clicks and clicks[0][2] == 1, f"Video fetch MUST left-click first, got clicks={clicks}"
        assert not any(btn == 3 for _, _, btn in clicks), f"Video fetch must not right-click QMenu: {clicks}"
        assert ui_state["player_open"] is False, "Auto-opened Video Player should be dismissed after .mp4 lands"
    finally:
        for t in bg_tasks:
            t.cancel()
        await server.stop()
        await watcher.stop()
        pool.close()

    # Also verify: if `fetch_media` fails with WeChatdError (e.g. HTTP 422), `handle_media_fetch_callback`
    # preserves `base_text` AND appends the `⚠️ ...` failure line instead of wiping the caption to bare `朱成坤`!
    edited_err_msgs: list[dict[str, Any]] = []

    def _err_wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/fetch"):
            return httpx.Response(
                422,
                json={"ok": False, "error": "media_download_ui_failed", "message": "未能在微信界面触发原文件下载"},
            )
        return httpx.Response(200, json={"ok": True, "contacts": []})

    class _ErrBotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def edit_message(self, chat_id: int, msg_id: int, text: str = "", **kw: Any) -> Any:
            edited_err_msgs.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kw})
            return SimpleNamespace(id=msg_id)

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path / "tg_err",
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link(tid, -100333444, peer)
    wx_err = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_err_wx_handler))
    core = BridgeCore(cfg, store, wx_err, _ErrBotStub(), None)
    try:
        core._remember_unlanded_media(
            -100333444,
            71,
            msg_type="video",
            filename=f"{vid_md5}.mp4",
            base_text="<b>朱成坤</b>",
            has_media=True,
            delivered_size=len(thumb_buf.getvalue()),
        )
        store.map_message(-100333444, "bot", 71, tid, f"{tid}:2", "880002")
        err_res = await core.handle_media_fetch_callback(
            f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
            sender_id=42,
            chat_id=-100333444,
            msg_id=71,
        )
        assert err_res["status"] == "error"
        assert "<b>朱成坤</b>" in edited_err_msgs[-1]["text"]
        assert "⚠️" in edited_err_msgs[-1]["text"]
        assert "未能在微信界面触发原文件下载" in edited_err_msgs[-1]["text"]
        assert edited_err_msgs[-1]["buttons"] is not None
    finally:
        await core.stop()
        await wx_err.close()
        store.close()


@pytest.mark.asyncio
async def test_file_fetch_temp_skip_partial_chunk_guard_and_history_scroll(
    tmp_path: Path,
) -> None:
    """All remaining media types:
    1. `msg_type='file'` (`49/6`) left-clicks FIRST (avoiding QMenu pointer-grab), skips `.temp`/`.part` files,
       waits past 2.0s and across mid-download TCP stalls until full `<totallen>` lands.
    2. `DBWatcher._handle_media_message` ignores `.temp` files and waits asynchronously when a `>=64 KiB` file/video
       is caught mid-flush (`<95%` of declared `<totallen>`) instead of emitting a truncated file.
    3. `UIQueue.hydrate_chat_history_media` (`49/19`) scrolls up past `total_offset > 15` and restores bottom.
    """
    peer = "永明圈圈"
    tid = "99887766@chatroom"
    tname = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"

    acct_root = tmp_path / "xwechat_files" / "wxid_all_media"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    file_dir = acct_root / "msg" / "file" / "2027-01"
    file_dir.mkdir(parents=True)

    full_zip_size = 262_144
    full_zip_bytes = b"PK\x03\x04" + (b"Z" * (full_zip_size - 4))
    temp_zip_file = file_dir / "large_archive.zip.temp"
    final_zip_file = file_dir / "large_archive.zip"

    file_xml = (
        "<msg><appmsg><title>large_archive.zip</title><type>6</type>"
        f"<appattach><totallen>{full_zip_size}</totallen><fileext>zip</fileext></appattach>"
        "</appmsg></msg>"
    )
    msg_db = db_storage / "message" / "message_0.db"
    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (5, 880005, {(6 << 32) | 49}, 1798880000, 0, ?)', (file_xml,))
    conn.commit()
    conn.close()

    # Pre-seed a `.temp` in-progress file before initial poll: DBWatcher MUST ignore `.temp`!
    temp_zip_file.write_bytes(b"PK\x03\x04" + (b"T" * 90_000))

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_root / "msg",
        bootstrap_from_zero=True,
        media_wait_timeout=0.0,
        wait_backoff_s=(0.12, 0.18),
    )
    watcher._contacts_cache[tid] = {
        "wxid": tid,
        "alias": "",
        "nickname": peer,
        "remark": "",
        "is_group": True,
    }

    ui_state: dict[str, Any] = {"menu_open": False, "qmenu_grab_active": False}
    clicks: list[tuple[int, int, int]] = []
    bg_tasks: list[asyncio.Task[None]] = []

    class _FileAtspi:
        def _root(self) -> AtspiNode:
            menu = (
                AtspiNode(
                    role="popup menu",
                    name="Menu",
                    bounds=(440, 260, 160, 180),
                    states=frozenset({"showing", "visible"}),
                    children=[
                        # English WeChat 4.x file context menu: has "Save As..." / "Forward", NO silent "Download"!
                        AtspiNode(
                            role="menu item",
                            name="Forward",
                            bounds=(444, 268, 150, 28),
                            states=frozenset({"enabled", "showing", "visible"}),
                        ),
                        AtspiNode(
                            role="menu item",
                            name="Save As...",
                            bounds=(444, 298, 150, 28),
                            states=frozenset({"enabled", "showing", "visible"}),
                        ),
                    ],
                )
                if ui_state["menu_open"]
                else None
            )
            return _build_main_chat_root(peer, context_menu=menu)

        def get_wechat_root(self) -> AtspiNode:
            return self._root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return self._root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _QMenuGrabFileX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks_n: int = 1) -> None:
            _ = clicks_n
            clicks.append((x, y, button))
            if button == 3:
                ui_state["menu_open"] = True
                ui_state["qmenu_grab_active"] = True
                return
            if button == 1 and x >= 350 and 180 <= y <= 380:
                if ui_state["qmenu_grab_active"]:
                    return

                async def _chunked_file_download() -> None:
                    # Exceed old 2.0s server bailout before first final-name chunk appears
                    await asyncio.sleep(2.2)
                    final_zip_file.write_bytes(full_zip_bytes[:65_536])
                    # Simulate 0.45s TCP stall mid-write (> two 0.15s stability polls!)
                    await asyncio.sleep(0.45)
                    final_zip_file.write_bytes(full_zip_bytes)
                    temp_zip_file.unlink(missing_ok=True)

                bg_tasks.append(asyncio.create_task(_chunked_file_download()))

        async def key_press(self, key: str) -> None:
            if key == "Escape" and ui_state["menu_open"]:
                ui_state["menu_open"] = False

        async def hotkey(self, *_keys: str) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    atspi = _FileAtspi()
    q = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=_QMenuGrabFileX11(),  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.04,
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
    init_evs = watcher.get_events_after(0)
    assert init_evs[0]["data"]["media"]["available"] is False, "`.temp` file must NEVER be indexed as available!"

    await server.start()
    try:
        base_url = f"http://127.0.0.1:{server.bound_port}"
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer secret-tok"}) as http:
            resp = await asyncio.wait_for(
                http.post(
                    f"{base_url}/v1/media/{tid}:5/fetch",
                    json={"thread_id": tid, "timeout": 15.0},
                ),
                timeout=10.0,
            )
            body = await resp.json()

        assert resp.status == 200, f"Expected 200 file fetch, got {resp.status}: {body}"
        assert body["size"] == full_zip_size, f"Must wait for full {full_zip_size} B (not truncated 64 KiB chunk): {body}"
        assert clicks and clicks[0][2] == 1, f"File fetch MUST left-click first before any QMenu: {clicks}"
    finally:
        for t in bg_tasks:
            t.cancel()
        await server.stop()
        await watcher.stop()
        pool.close()

    # Part 2: DBWatcher._handle_media_message waits for partial in-flight write on auto-downloaded >=64 KiB file
    acct2 = tmp_path / "xwechat_files" / "wxid_partial_auto"
    db2 = acct2 / "db_storage"
    fdir2 = acct2 / "msg" / "file" / "2027-01"
    db2.mkdir(parents=True)
    fdir2.mkdir(parents=True)
    auto_pdf = fdir2 / "auto_report.pdf"
    full_pdf = b"%PDF-1.7\n" + (b"P" * (180_000 - 9))
    # Only first 16 KiB flushed when WCDB row is polled!
    auto_pdf.write_bytes(full_pdf[:16_384])

    pool2 = SQLCipherPool(db2, keys={})
    w2 = DBWatcher(
        pool=pool2,
        event_db_path=tmp_path / "events2.db",
        media_root=acct2 / "msg",
        media_wait_timeout=1.5,
    )
    emitted2: list[dict[str, Any]] = []
    w2.emit_event = lambda _ev, payload: (emitted2.append(dict(payload)) or 1)  # type: ignore[method-assign]
    try:
        done_sync = w2._handle_media_message(
            {
                "msg_uid": f"{tid}:9",
                "thread_id": tid,
                "local_id": 9,
                "svr_id": "880009",
                "msg_type": "file",
                "media": {"filename": "auto_report.pdf", "size": len(full_pdf), "declared_size": len(full_pdf)},
            },
            {"filename": "auto_report.pdf"},
        )
        assert done_sync is False, "Must NOT emit synchronously on a 16 KiB partial flush of a 180 KiB PDF!"
        assert emitted2 == []

        async def _finish_pdf() -> None:
            await asyncio.sleep(0.12)
            auto_pdf.write_bytes(full_pdf)

        t_pdf = asyncio.create_task(_finish_pdf())
        await asyncio.gather(*list(w2._pending_media_tasks), t_pdf)
        assert len(emitted2) == 1
        assert emitted2[0]["media"]["size"] == len(full_pdf)
    finally:
        await w2.stop()
        pool2.close()

    # Part 3: DBWatcher._handle_media_message also guards partial in-flight `.mp4` video flush & skips `.part`/`.tmp`
    vdir2 = acct2 / "msg" / "video" / "2027-01"
    vdir2.mkdir(parents=True)
    part_mp4 = vdir2 / "11223344556677889900aabbccddeeff.mp4.part"
    final_mp4 = vdir2 / "11223344556677889900aabbccddeeff.mp4"
    full_mp4_payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"M" * (160_000 - 24))
    part_mp4.write_bytes(full_mp4_payload[:40_000])

    pool3 = SQLCipherPool(db2, keys={})
    w3 = DBWatcher(
        pool=pool3,
        event_db_path=tmp_path / "events3.db",
        media_root=acct2 / "msg",
        media_wait_timeout=1.5,
    )
    emitted3: list[dict[str, Any]] = []
    w3.emit_event = lambda _ev, payload: (emitted3.append(dict(payload)) or 1)  # type: ignore[method-assign]
    try:
        # Initially only `.mp4.part` exists -> MUST NOT emit synchronously; then partial 20 KiB `.mp4` lands, then full 160 KiB!
        done_vid_sync = w3._handle_media_message(
            {
                "msg_uid": f"{tid}:10",
                "thread_id": tid,
                "local_id": 10,
                "svr_id": "880010",
                "msg_type": "video",
                "media": {
                    "md5": "11223344556677889900aabbccddeeff",
                    "filename": "11223344556677889900aabbccddeeff.mp4",
                    "size": len(full_mp4_payload),
                    "declared_size": len(full_mp4_payload),
                },
            },
            {"md5": "11223344556677889900aabbccddeeff"},
        )
        assert done_vid_sync is False
        assert emitted3 == []

        async def _finish_mp4() -> None:
            await asyncio.sleep(0.08)
            final_mp4.write_bytes(full_mp4_payload[:20_000])
            await asyncio.sleep(0.15)
            final_mp4.write_bytes(full_mp4_payload)
            part_mp4.unlink(missing_ok=True)

        t_mp4 = asyncio.create_task(_finish_mp4())
        await asyncio.gather(*list(w3._pending_media_tasks), t_mp4)
        assert len(emitted3) == 1
        assert emitted3[0]["media"]["size"] == len(full_mp4_payload)
    finally:
        await w3.stop()
        pool3.close()


@pytest.mark.asyncio
async def test_auto_fetch_video_and_file_within_size_threshold_and_skip_rules(
    tmp_path: Path,
) -> None:
    """Scheme A: Incoming unlanded `video` (<= auto_fetch_video_max_mb, default 50 MiB) and `file`
    (<= auto_fetch_file_max_mb, default 20 MiB) automatically trigger `fetch_media` and deliver full media
    directly without retry buttons, while skipping oversize, disabled (0), self-sent, Bot API cap exceeded,
    unknown-size (0 B), and non-mentioned Archive forum topics.
    """
    # 1. Config defaults + TOML [media] + env overrides
    default_cfg = load_config(
        env={"TG_BOT_TOKEN": "123:tok", "WECHATD_TOKEN": "tok"},
        dotenv_path=None,
        toml_path=None,
    )
    assert default_cfg.auto_fetch_video_max_mb == 50.0
    assert default_cfg.auto_fetch_file_max_mb == 20.0

    toml_file = tmp_path / "cfg_auto_fetch.toml"
    toml_file.write_text(
        "[media]\nauto_fetch_video_max_mb = 35\nauto_fetch_file_max_mb = 12.5\n",
        encoding="utf-8",
    )
    toml_cfg = load_config(
        env={"TG_BOT_TOKEN": "123:tok", "WECHATD_TOKEN": "tok"},
        dotenv_path=None,
        toml_path=toml_file,
    )
    assert toml_cfg.auto_fetch_video_max_mb == 35.0
    assert toml_cfg.auto_fetch_file_max_mb == 12.5

    env_cfg = load_config(
        env={
            "TG_BOT_TOKEN": "123:tok",
            "WECHATD_TOKEN": "tok",
            "MEDIA_AUTO_FETCH_VIDEO_MAX_MB": "0",
            "AUTO_FETCH_FILE_MAX_MB": "8",
        },
        dotenv_path=None,
        toml_path=toml_file,
    )
    assert env_cfg.auto_fetch_video_max_mb == 0.0
    assert env_cfg.auto_fetch_file_max_mb == 8.0

    # 2. End-to-end inbound delivery & skip matrix
    thumb_buf = io.BytesIO()
    Image.new("RGB", (180, 320), (80, 90, 100)).save(thumb_buf, format="JPEG", quality=75)
    thumb_jpg = thumb_buf.getvalue()
    img_buf = io.BytesIO()
    Image.new("RGB", (320, 240), (40, 120, 200)).save(img_buf, format="JPEG", quality=85)
    img_jpg = img_buf.getvalue()
    mp4_payload = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + (b"V" * 4096)
    pdf_payload = b"%PDF-1.7\n" + (b"F" * 4096)

    fetch_calls: list[str] = []
    landed_uids: set[str] = {"wxid_alice:alb_img"}
    fail_uids: set[str] = {"wxid_alice:alb_vid_fail"}

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/fetch"):
            uid = path.split("/v1/media/", 1)[1].rsplit("/fetch", 1)[0]
            fetch_calls.append(uid)
            if uid in fail_uids:
                return httpx.Response(
                    422,
                    json={"ok": False, "error": "media_download_ui_failed", "message": "未能在微信界面触发原文件下载"},
                )
            landed_uids.add(uid)
            is_vid = "vid" in uid
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "msg_uid": uid,
                    "triggered": True,
                    "is_original": True,
                    "quality": "original",
                    "size": len(mp4_payload if is_vid else pdf_payload),
                    "declared_size": 4_883_745 if is_vid else 5_242_880,
                    "filename": "clip_888.mp4" if is_vid else "spec_doc.pdf",
                },
            )
        if path.startswith("/v1/media/"):
            uid = path.split("/v1/media/", 1)[1]
            tier = req.url.params.get("tier", "full")
            if tier == "thumb":
                return httpx.Response(200, content=thumb_jpg, headers={"content-type": "image/jpeg"})
            if uid not in landed_uids:
                return httpx.Response(404, json={"ok": False, "error": "media_not_found", "message": "not landed"})
            if "alb_img" in uid:
                return httpx.Response(200, content=img_jpg, headers={"content-type": "image/jpeg"})
            if "vid" in uid:
                return httpx.Response(200, content=mp4_payload, headers={"content-type": "video/mp4"})
            return httpx.Response(200, content=pdf_payload, headers={"content-type": "application/pdf"})
        return httpx.Response(200, json={"ok": True, "contacts": []})

    sent_files: list[dict[str, Any]] = []
    sent_texts: list[dict[str, Any]] = []

    class _BotStub:
        max_upload_bytes: int = 0
        _next_id: int = 500

        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            self._next_id += 1
            if isinstance(file, list):
                names = [getattr(item, "name", "") for item in file]
                payloads = [item.getvalue() if hasattr(item, "getvalue") else b"" for item in file]
                sent_files.append({"id": self._next_id, "chat_id": chat_id, "is_album": True, "names": names, "payloads": payloads, **kw})
                return [SimpleNamespace(id=self._next_id + i) for i in range(len(file))]
            raw = Path(file).read_bytes() if isinstance(file, (str, Path)) else (file.read() if hasattr(file, "read") else bytes(file))
            fname = getattr(file, "name", "")
            sent_files.append({"id": self._next_id, "chat_id": chat_id, "is_album": False, "name": fname, "raw": raw, **kw})
            return SimpleNamespace(id=self._next_id)

        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            self._next_id += 1
            sent_texts.append({"id": self._next_id, "chat_id": chat_id, "text": text, **kw})
            return SimpleNamespace(id=self._next_id)

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="auto",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path / "scheme_a",
        album_window_sec=60.0,
        auto_fetch_video_max_mb=50.0,
        auto_fetch_file_max_mb=20.0,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.set_mode("groups")
    store.set("self_wxid", "wxid_me")
    store.link("wxid_alice", -100101, "宝子")
    store.link("99887766@chatroom", -100102, "👥 永明圈圈")
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    bot = _BotStub()
    core = BridgeCore(cfg, store, wechat, bot, None)

    try:
        # Case A: Muted standalone group (`is_muted=True`, like `永明圈圈`) incoming 4.66 MiB video -> auto-fetched!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "99887766@chatroom:vid_888",
                    "thread_id": "99887766@chatroom",
                    "svr_id": "900888",
                    "is_sender": False,
                    "is_group": True,
                    "is_muted": True,
                    "sender_name": "朱成坤",
                    "msg_type": "video",
                    "media": {
                        "available": False,
                        "has_thumb": True,
                        "filename": "raw888.mp4",
                        "size": 4_883_745,
                        "declared_size": 4_883_745,
                    },
                },
            }
        )
        await core.flush_album("99887766@chatroom")
        assert fetch_calls == ["99887766@chatroom:vid_888"]
        assert len(sent_files) == 1
        assert sent_files[-1]["raw"] == mp4_payload
        assert sent_files[-1]["name"] == "clip_888.mp4"
        assert sent_files[-1].get("supports_streaming") is True
        assert sent_files[-1].get("buttons") is None
        assert "缩略图" not in (sent_files[-1].get("caption") or "")

        # Case B: Incoming 5 MiB file (`available=False, has_thumb=False`) -> auto-fetched directly as document!
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:file_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "900889",
                    "is_sender": False,
                    "sender_name": "宝子",
                    "msg_type": "file",
                    "media": {
                        "available": False,
                        "has_thumb": False,
                        "filename": "spec_doc.pdf",
                        "size": 5_242_880,
                        "declared_size": 5_242_880,
                    },
                },
            }
        )
        assert fetch_calls == ["99887766@chatroom:vid_888", "wxid_alice:file_1"]
        assert len(sent_files) == 2
        assert sent_files[-1]["raw"] == pdf_payload
        assert sent_files[-1]["force_document"] is True
        assert sent_files[-1].get("buttons") is None
        assert sent_texts == []

        # Case C: Oversize video (60 MiB > 50 MiB), oversize file (25 MiB > 20 MiB), self-sent video, and 0-byte unknown size -> ALL skipped!
        fetch_calls.clear()
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:vid_big",
                    "thread_id": "wxid_alice",
                    "svr_id": "900890",
                    "is_sender": False,
                    "sender_name": "宝子",
                    "msg_type": "video",
                    "media": {"available": False, "has_thumb": True, "filename": "big.mp4", "size": 60 * 1024 * 1024},
                },
            }
        )
        await core.flush_album("wxid_alice")
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:file_big",
                    "thread_id": "wxid_alice",
                    "svr_id": "900891",
                    "is_sender": False,
                    "sender_name": "宝子",
                    "msg_type": "file",
                    "media": {"available": False, "has_thumb": False, "filename": "big.zip", "size": 25 * 1024 * 1024},
                },
            }
        )
        await core.handle_event(
            {
                "id": 5,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:vid_self",
                    "thread_id": "wxid_alice",
                    "svr_id": "900892",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "video",
                    "media": {"available": False, "has_thumb": True, "filename": "self.mp4", "size": 1_048_576},
                },
            }
        )
        await core.flush_album("wxid_alice")
        await core.handle_event(
            {
                "id": 6,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:file_unknown_sz",
                    "thread_id": "wxid_alice",
                    "svr_id": "900893",
                    "is_sender": False,
                    "sender_name": "宝子",
                    "msg_type": "file",
                    "media": {"available": False, "has_thumb": False, "filename": "mystery.bin", "size": 0},
                },
            }
        )
        assert fetch_calls == []
        assert sent_files[-1]["name"] == "thumb.jpg"
        assert sent_files[-1].get("buttons") is not None
        assert len(sent_texts) == 2
        assert all(t.get("buttons") is not None for t in sent_texts)

        # Case D: Bot API `max_upload_bytes` (10 MiB) caps effective threshold even when `auto_fetch_video_max_mb` is 50 MiB
        bot.max_upload_bytes = 10 * 1024 * 1024
        await core.handle_event(
            {
                "id": 7,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:vid_over_bot_cap",
                    "thread_id": "wxid_alice",
                    "svr_id": "900894",
                    "is_sender": False,
                    "sender_name": "宝子",
                    "msg_type": "video",
                    "media": {"available": False, "has_thumb": True, "filename": "15m.mp4", "size": 15 * 1024 * 1024},
                },
            }
        )
        await core.flush_album("wxid_alice")
        assert fetch_calls == []
        bot.max_upload_bytes = 0

        # Case E: Dual-forum Archive topic (`main_forum_chat` + `forum_chat`) skips unmentioned video, but auto-fetches @-mentioned video!
        store.set_mode("topics")
        store.main_forum_chat = -100555
        store.forum_chat = -100666
        store.link_topic("archive_grp@chatroom", -100666, 77, "👥 闲聊归档群")
        await core.handle_event(
            {
                "id": 8,
                "type": "message.created",
                "data": {
                    "msg_uid": "archive_grp@chatroom:vid_arc_skip",
                    "thread_id": "archive_grp@chatroom",
                    "svr_id": "900895",
                    "is_sender": False,
                    "is_group": True,
                    "sender_name": "路人甲",
                    "msg_type": "video",
                    "media": {"available": False, "has_thumb": True, "filename": "arc1.mp4", "size": 2_097_152},
                },
            }
        )
        await core.flush_album("archive_grp@chatroom")
        assert fetch_calls == []

        await core.handle_event(
            {
                "id": 9,
                "type": "message.created",
                "data": {
                    "msg_uid": "archive_grp@chatroom:vid_arc_mention",
                    "thread_id": "archive_grp@chatroom",
                    "svr_id": "900896",
                    "is_sender": False,
                    "is_group": True,
                    "sender_name": "路人甲",
                    "mentions": ["wxid_me"],
                    "msg_type": "video",
                    "media": {"available": False, "has_thumb": True, "filename": "arc2.mp4", "size": 2_097_152},
                },
            }
        )
        await core.flush_album("archive_grp@chatroom")
        assert fetch_calls == ["archive_grp@chatroom:vid_arc_mention"]
        assert sent_files[-1]["raw"] == mp4_payload

        # Case F: Multi-item album auto-fetches eligible <=50 MiB video into album, and failed album fetch tries ONCE (no double UI click!)
        store.set_mode("groups")
        fetch_calls.clear()
        for eid, uid, mtype, media_meta in (
            (10, "wxid_alice:alb_img", "image", {"available": True, "is_original": True, "filename": "a1.jpg", "size": len(img_jpg)}),
            (11, "wxid_alice:alb_vid_ok", "video", {"available": False, "has_thumb": True, "filename": "a2.mp4", "size": 3_145_728}),
            (12, "wxid_alice:alb_vid_fail", "video", {"available": False, "has_thumb": True, "filename": "a3.mp4", "size": 3_145_728}),
        ):
            await core.handle_event(
                {
                    "id": eid,
                    "type": "message.created",
                    "data": {
                        "msg_uid": uid,
                        "thread_id": "wxid_alice",
                        "svr_id": f"9009{eid}",
                        "is_sender": False,
                        "sender_name": "宝子",
                        "msg_type": mtype,
                        "media": media_meta,
                    },
                }
            )
        await core.flush_album("wxid_alice")
        assert fetch_calls == ["wxid_alice:alb_vid_ok", "wxid_alice:alb_vid_fail"], (
            f"Failed album video fetch must NOT be retried a second time in _deliver_unlanded_album_items: {fetch_calls}"
        )
        album_batches = [f for f in sent_files if f.get("is_album")]
        assert len(album_batches) == 1
        assert album_batches[0]["payloads"] == [img_jpg, mp4_payload]
        assert sent_files[-1]["name"] == "thumb.jpg"
        assert sent_files[-1].get("buttons") is not None
    finally:
        await core.stop()
        await wechat.close()
        store.close()





