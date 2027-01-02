"""P1 Outbound reliability tests: UIQueue queue-wait decoupling, clipboard scrubbing, & caption status/retry."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import ALBUM_RETRY_CALLBACK_PREFIX, BridgeCore
from tg_bridge.outbound.albums import _TgOutAlbumEntry
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode
from wechat_box.ui.queue import UIQueue, UIQueueError
from wechat_box.x11_input import JitterConfig, LinuxX11Backend


def _make_active_chat_tree(title: str) -> AtspiNode:
    return AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(
                        role="panel",
                        name="会话列表",
                        bounds=(60, 0, 250, 800),
                        children=[
                            AtspiNode(role="list item", name=title, bounds=(70, 80, 220, 56)),
                        ],
                    ),
                    AtspiNode(
                        role="panel",
                        name="聊天面板",
                        bounds=(310, 0, 970, 800),
                        children=[
                            AtspiNode(role="label", name=title, bounds=(340, 16, 300, 32)),
                            AtspiNode(
                                role="text",
                                name="输入",
                                states=frozenset({"editable", "visible", "showing"}),
                                bounds=(330, 660, 900, 100),
                            ),
                            AtspiNode(role="push button", name="发送(S)", bounds=(1140, 760, 90, 30)),
                        ],
                    ),
                ],
            )
        ],
    )


class _RecordingX11:
    def __init__(self) -> None:
        self.ops: list[tuple[str, Any]] = []
        self.active_clipboard: str | bytes | list[str] | None = None

    async def set_clipboard_text(self, text: str) -> None:
        self.active_clipboard = text
        self.ops.append(("set_text", text))

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        self.active_clipboard = png_bytes
        self.ops.append(("set_png", len(png_bytes)))

    async def set_clipboard_files(self, paths: Any) -> None:
        items = [str(p) for p in paths]
        self.active_clipboard = items
        self.ops.append(("set_files", items))

    async def clear_clipboard(self) -> None:
        self.active_clipboard = None
        self.ops.append(("clear_clipboard", None))

    async def hotkey(self, *keys: str) -> None:
        self.ops.append(("hotkey", keys))

    async def key_press(self, key: str) -> None:
        self.ops.append(("key_press", key))

    async def type_text(self, text: str) -> None:
        self.ops.append(("type_text", text))

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        self.ops.append(("click", (x, y, button, clicks)))

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        self.ops.append(("mouse_down", (x, y, button)))

    async def mouse_up(self, *, button: int = 1) -> None:
        self.ops.append(("mouse_up", button))

    async def key_down(self, key: str) -> None:
        self.ops.append(("key_down", key))

    async def key_up(self, key: str) -> None:
        self.ops.append(("key_up", key))

    async def capture_screen_png(self) -> bytes:
        return b""


@pytest.mark.asyncio
async def test_uiqueue_decouples_queue_wait_timeout_from_execution_timeout() -> None:
    tree = _make_active_chat_tree("张三")
    atspi = SimpleNamespace(get_wechat_root=lambda: tree, click_node=lambda _n: True)
    x11 = _RecordingX11()

    async def _wait_out(tid: str, before_id: int, timeout: float = 5.0) -> dict[str, Any]:
        return {"local_id": before_id + 1, "svr_id": "9001", "msg_uid": f"{tid}:{before_id + 1}"}

    watcher = SimpleNamespace(
        resolve_contact_target=lambda tid: {
            "thread_id": tid,
            "expected_titles": ["张三"],
            "search_term": "张三",
            "is_group": False,
        },
        get_max_local_id=lambda _tid: 10,
        wait_for_outbound_message=_wait_out,
    )

    ui = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        send_timeout_s=0.20,
        queue_wait_timeout_s=1.20,
    )

    # 1. Hold global UI lock for 0.35s (> send_timeout_s=0.20s, < queue_wait_timeout_s=1.20s)
    await ui._lock.acquire()

    async def _release_later() -> None:
        await asyncio.sleep(0.35)
        ui._lock.release()

    rel_task = asyncio.create_task(_release_later())
    res = await ui.send_text("wxid_zs", "排队等长语音结束后发送")
    await rel_task
    assert res["ok"] is True

    # 2. If lock is held longer than queue_wait_timeout_s, fail cleanly without orphaning lock
    ui_short_wait = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        send_timeout_s=0.50,
        queue_wait_timeout_s=0.08,
    )
    await ui_short_wait._lock.acquire()
    with pytest.raises(UIQueueError) as exc_info:
        await ui_short_wait.send_text("wxid_zs", "超时")
    assert exc_info.value.code == "ui_timeout"
    assert "queued" in exc_info.value.message
    ui_short_wait._lock.release()
    assert not ui_short_wait._lock.locked()

    # 3. Verify WeChatdClient write timeouts accommodate >=150s queue wait
    recorded_timeouts: dict[str, float] = {}

    class _InspectClient(WeChatdClient):
        async def _request_json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
            recorded_timeouts[f"{method} {path}"] = float(kwargs.get("timeout") or 0.0)
            return {"ok": True, "items": []}

    wxd = _InspectClient(
        base_url="http://wechatd",
        token="tok",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
    )
    try:
        await wxd.send_text("wxid_zs", "hi")
        await wxd.send_media("wxid_zs", "image", b"123", filename="a.jpg")
        await wxd.send_media_batch("wxid_zs", [{"data": b"123", "filename": "a.jpg", "kind": "image"}])
        await wxd.send_voice("wxid_zs", b"RIFF", filename="v.wav")
        await wxd.replace_text("wxid_zs", "new", msg_uid="m1")
        await wxd.revoke_message("wxid_zs", msg_uid="m1")
        await wxd.pat_message("wxid_zs", msg_uid="m1")
        await wxd.forward_native("wxid_a", "wxid_b", [{"msg_uid": "m1"}])
        for endpoint, t_val in recorded_timeouts.items():
            assert t_val >= 195.0, f"Expected {endpoint} timeout >= 195s, got {t_val}"
    finally:
        await wxd.close()


@pytest.mark.asyncio
async def test_x11_clipboard_scrubbed_after_db_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. LinuxX11Backend.clear_clipboard clears both primary and clipboard selections
    xclip_calls: list[tuple[str, str, bytes]] = []
    lx11 = LinuxX11Backend(display=":99", jitter=JitterConfig(enabled=False), use_xtest=False)

    async def _fake_set_xclip(target: str, payload: bytes, *, selection: str = "clipboard", **_kw: Any) -> None:
        xclip_calls.append((selection, target, payload))

    monkeypatch.setattr(lx11, "_set_xclip", _fake_set_xclip)
    await lx11.clear_clipboard()
    assert ("primary", "UTF8_STRING", b"") in xclip_calls
    assert ("clipboard", "UTF8_STRING", b"") in xclip_calls

    # 2. UIQueue scrubs clipboard ONLY AFTER DB confirmation completes
    tree = _make_active_chat_tree("张三")
    atspi = SimpleNamespace(get_wechat_root=lambda: tree, click_node=lambda _n: True)
    x11 = _RecordingX11()
    clipboard_during_db_wait: list[Any] = []

    async def _wait_out(tid: str, before_id: int, timeout: float = 5.0) -> dict[str, Any]:
        clipboard_during_db_wait.append(x11.active_clipboard)
        return {"local_id": before_id + 1, "svr_id": "9002", "msg_uid": f"{tid}:{before_id + 1}"}

    watcher = SimpleNamespace(
        resolve_contact_target=lambda tid: {
            "thread_id": tid,
            "expected_titles": ["张三"],
            "search_term": "张三",
            "is_group": False,
        },
        get_max_local_id=lambda _tid: 20,
        wait_for_outbound_message=_wait_out,
    )
    ui = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )

    await ui.send_text("wxid_zs", "敏感口令123")
    assert clipboard_during_db_wait == ["敏感口令123"]
    assert x11.active_clipboard is None
    assert x11.ops[-1] == ("clear_clipboard", None)


@pytest.mark.asyncio
async def test_send_media_reverifies_focus_before_caption_and_reports_unconfirmed_caption(
    tmp_path: Path,
) -> None:
    img_path = tmp_path / "photo.jpg"
    img_path.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 32)

    current_tree = _make_active_chat_tree("张三")
    atspi = SimpleNamespace(get_wechat_root=lambda: current_tree, click_node=lambda _n: True)
    x11 = _RecordingX11()

    # Simulate another window/chat ("李四") stealing focus right as the media upload confirms!
    async def _wait_out_focus_stolen(tid: str, before_id: int, timeout: float = 5.0) -> dict[str, Any] | None:
        nonlocal current_tree
        if before_id == 30:
            current_tree = _make_active_chat_tree("李四")
            return {"local_id": 31, "svr_id": "9031", "msg_uid": f"{tid}:31"}
        return None

    watcher = SimpleNamespace(
        resolve_contact_target=lambda tid: {
            "thread_id": tid,
            "expected_titles": ["张三"],
            "search_term": "张三",
            "is_group": False,
        },
        get_max_local_id=lambda _tid: 30,
        wait_for_outbound_message=_wait_out_focus_stolen,
    )
    ui = UIQueue(
        atspi=atspi,  # type: ignore[arg-type]
        x11=x11,  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        title_verify_retries=1,
        title_verify_interval_ms=0.0,
    )

    res = await ui.send_media("wxid_zs", "image", img_path, caption="绝密配文不能发给李四")
    assert res["ok"] is True
    assert res["local_id"] == 31
    assert res["caption_status"] == "unconfirmed"
    assert res["caption_result"] is None
    # Caption must NEVER have been pasted into "李四"'s chat composer!
    pasted_texts = [payload for op, payload in x11.ops if op == "set_text"]
    assert "绝密配文不能发给李四" not in pasted_texts

    # Verify tg_bridge sender surfaces an explicit warning when caption_status == "unconfirmed"
    store = Store(tmp_path / "cap_warn.db")
    store.owner = 100
    store.link("wxid_zs", -100501, "张三")
    bot_notices: list[str] = []

    class _FakeBot:
        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            bot_notices.append(text)
            return SimpleNamespace(id=99)

    class _FakeWechat:
        async def send_media(self, *a: Any, **kw: Any) -> dict[str, Any]:
            return {
                "ok": True,
                "thread_id": "wxid_zs",
                "local_id": 31,
                "svr_id": "9031",
                "msg_uid": "wxid_zs:31",
                "caption_status": "unconfirmed",
                "caption_result": None,
            }

    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="123:ABC", data_dir=tmp_path)
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=_FakeBot())  # type: ignore[arg-type]
    try:
        await core.handle_tg_outgoing(
            tg_chat=-100501,
            tg_msg_id=55,
            text="配文文字",
            media_kind="photo",
            media_bytes=img_path.read_bytes(),
            media_mime="image/jpeg",
            media_filename="photo.jpg",
        )
        assert store.wx_entry_for_tg(-100501, 55, side="user") is not None
        assert any("说明文字未能确认" in m or "配文" in m for m in bot_notices)
    finally:
        store.close()


@pytest.mark.asyncio
async def test_album_unconfirmed_caption_only_retry_and_out_of_order_warning(tmp_path: Path) -> None:
    store = Store(tmp_path / "album_cap.db")
    store.owner = 42
    store.link("wxid_zs", -100601, "张三")

    bot_messages: list[dict[str, Any]] = []
    edited_messages: list[dict[str, Any]] = []
    batch_calls = 0
    text_calls: list[str] = []
    next_batch_response: dict[str, Any] = {}

    class _FakeBot:
        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            rec = {"chat_id": chat_id, "text": text, **kw}
            bot_messages.append(rec)
            return SimpleNamespace(id=200 + len(bot_messages))

        async def edit_message(self, chat_id: int, msg_id: int, text: str, **kw: Any) -> Any:
            edited_messages.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kw})
            return SimpleNamespace(id=msg_id)

    class _FakeWechat:
        async def send_media_batch(self, *a: Any, **kw: Any) -> dict[str, Any]:
            nonlocal batch_calls
            batch_calls += 1
            return dict(next_batch_response)

        async def send_text(self, thread_id: str, text: str, **kw: Any) -> dict[str, Any]:
            text_calls.append(text)
            return {"ok": True, "thread_id": thread_id, "svr_id": "cap_svr_1", "msg_uid": f"{thread_id}:88"}

    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="123:ABC", data_dir=tmp_path)
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=_FakeBot())  # type: ignore[arg-type]

    try:
        # 1. All 2 media confirmed, but caption unconfirmed -> emits caption-only retry button
        next_batch_response = {
            "ok": True,
            "thread_id": "wxid_zs",
            "total": 2,
            "confirmed_count": 2,
            "partial": False,
            "items": [
                {"local_id": 1, "svr_id": "s1", "msg_uid": "wxid_zs:1", "msg_type": "image"},
                {"local_id": 2, "svr_id": "s2", "msg_uid": "wxid_zs:2", "msg_type": "image"},
            ],
            "caption_status": "unconfirmed",
            "caption_result": None,
        }
        entries = [
            _TgOutAlbumEntry(
                tg_msg_id=10,
                side="user",
                text="周末出游配文",
                media_kind="photo",
                media_bytes=b"img1",
                media_mime="image/jpeg",
                media_filename="1.jpg",
            ),
            _TgOutAlbumEntry(
                tg_msg_id=11,
                side="user",
                text="",
                media_kind="photo",
                media_bytes=b"img2",
                media_mime="image/jpeg",
                media_filename="2.jpg",
            ),
        ]
        await core._execute_album_batch_send(
            tg_chat=-100601,
            tg_topic=0,
            thread_id="wxid_zs",
            entries=entries,
            batch_items=[
                {"data": b"img1", "filename": "1.jpg", "kind": "image"},
                {"data": b"img2", "filename": "2.jpg", "kind": "image"},
            ],
            caption="周末出游配文",
        )
        assert batch_calls == 1
        assert len(bot_messages) == 1
        assert "配文" in bot_messages[0]["text"]
        btn_obj = bot_messages[0]["buttons"][0][0]
        btn_data = getattr(btn_obj, "data", None) or getattr(getattr(btn_obj, "type", None), "data", b"")
        cb_str = btn_data.decode() if isinstance(btn_data, bytes) else str(btn_data)
        assert cb_str.startswith(ALBUM_RETRY_CALLBACK_PREFIX)

        # Clicking the retry button sends ONLY the caption via send_text (zero duplicate send_media_batch!)
        cb_res = await core.handle_album_retry_callback(
            cb_str,
            sender_id=42,
            chat_id=-100601,
            msg_id=201,
        )
        assert cb_res["status"] == "retried_ok"
        assert batch_calls == 1
        assert text_calls == ["周末出游配文"]
        assert any("配文" in e["text"] for e in edited_messages)

        # 2. Out-of-order partial confirmation ([photo, video, photo] -> DB persisted [image, image])
        bot_messages.clear()
        next_batch_response = {
            "ok": True,
            "thread_id": "wxid_zs",
            "total": 3,
            "confirmed_count": 2,
            "partial": True,
            "items": [
                {"local_id": 3, "svr_id": "s3", "msg_uid": "wxid_zs:3", "msg_type": "image"},
                {"local_id": 4, "svr_id": "s4", "msg_uid": "wxid_zs:4", "msg_type": "image"},
            ],
            "caption_status": "not_requested",
            "caption_result": None,
        }
        mixed_entries = [
            _TgOutAlbumEntry(
                tg_msg_id=20,
                side="user",
                text="",
                media_kind="photo",
                media_bytes=b"img1",
                media_mime="image/jpeg",
                media_filename="1.jpg",
            ),
            _TgOutAlbumEntry(
                tg_msg_id=21,
                side="user",
                text="",
                media_kind="video",
                media_bytes=b"vid2",
                media_mime="video/mp4",
                media_filename="2.mp4",
            ),
            _TgOutAlbumEntry(
                tg_msg_id=22,
                side="user",
                text="",
                media_kind="photo",
                media_bytes=b"img3",
                media_mime="image/jpeg",
                media_filename="3.jpg",
            ),
        ]
        await core._execute_album_batch_send(
            tg_chat=-100601,
            tg_topic=0,
            thread_id="wxid_zs",
            entries=mixed_entries,
            batch_items=[
                {"data": b"img1", "filename": "1.jpg", "kind": "image"},
                {"data": b"vid2", "filename": "2.mp4", "kind": "video"},
                {"data": b"img3", "filename": "3.jpg", "kind": "image"},
            ],
        )
        assert len(bot_messages) == 1
        assert "顺序" in bot_messages[0]["text"] and "核对" in bot_messages[0]["text"]
    finally:
        store.close()
