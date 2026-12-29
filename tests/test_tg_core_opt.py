"""Regression tests for tg_bridge core stability, memory hygiene, performance & modular refactor."""
from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
from PIL import Image
from telethon.errors import RPCError, TimedOutError
from telethon.tl import functions, types

from tg_bridge.client import WeChatdClient, WeChatdError
from tg_bridge.config import BridgeConfig, load_config
from tg_bridge.core import (
    MEDIA_FETCH_CALLBACK_PREFIX,
    BridgeCore,
    _is_transient_error,
    _utf16_len_of_html,
)
from tg_bridge.inbound.watermark import CursorWatermark
from tg_bridge.store import Store
from tg_bridge.tgtransfer import download_file_fast
from tg_bridge.utils.cache import BoundedLRUCache
from tg_bridge.utils.tg_helpers import (
    chunk_html_utf16,
    is_safe_public_url,
    utf16_len_of_html,
)


def _make_png_bytes(color: tuple[int, int, int] = (20, 120, 220), size: tuple[int, int] = (32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_config(tmp_path: Path, **overrides: Any) -> BridgeConfig:
    base = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash123",
        tg_bot_token="123:BOT",
        data_dir=tmp_path / "data",
        db_path=tmp_path / "bridge.db",
        album_window_sec=0.0,
        tg_album_window_sec=0.05,
        group_create_min_interval_sec=0.0,
        render_image_cards=False,
    )
    for k, v in overrides.items():
        setattr(base, k, v)
    return base


class FakeBot:
    def __init__(self, *, me_id: int = 999, username: str = "opt_test_bot") -> None:
        self._next_id = 100
        self.me = SimpleNamespace(id=me_id, username=username)
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.uploaded_files: list[dict[str, Any]] = []
        self.photos_set: list[tuple[int, bytes]] = []
        self.edited_titles: list[tuple[int, int, str]] = []
        self.send_message_hook: Any = None

    async def get_me(self) -> Any:
        return self.me

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        if callable(self.send_message_hook):
            maybe = self.send_message_hook(chat_id, text, kwargs)
            if asyncio.iscoroutine(maybe):
                await maybe
        self._next_id += 1
        rec = {"id": self._next_id, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._next_id, message=text, date=int(time.time()))

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any) -> Any:
        is_album = isinstance(file, list)
        if is_album:
            msgs = []
            ids = []
            for _ in file:
                self._next_id += 1
                ids.append(self._next_id)
                msgs.append(SimpleNamespace(id=self._next_id, message=kwargs.get("caption") or "", date=int(time.time())))
            self.sent_files.append({"id": ids[0], "ids": ids, "chat_id": chat_id, "file": file, **kwargs})
            return msgs
        self._next_id += 1
        self.sent_files.append({"id": self._next_id, "chat_id": chat_id, "file": file, **kwargs})
        return SimpleNamespace(id=self._next_id, message=kwargs.get("caption") or "", date=int(time.time()))

    async def upload_file(self, file_data: Any, *, file_name: str = "") -> Any:
        self.uploaded_files.append({"file_data": file_data, "file_name": file_name})
        return SimpleNamespace(uploaded=True, file_data=file_data, file_name=file_name)

    async def set_chat_photo(self, chat_id: int, jpeg_bytes: bytes) -> None:
        self.photos_set.append((chat_id, jpeg_bytes))

    async def edit_chat_title(self, chat_id: int, title: str) -> None:
        self.edited_titles.append((chat_id, 0, title))


class FakeUser:
    def __init__(self) -> None:
        self._next_chat = -1005000

    def is_connected(self) -> bool:
        return True

    async def create_bridge_group(self, title: str, bot: Any = None) -> int:
        self._next_chat -= 1
        return self._next_chat


# ---------------------------------------------------------------------------
# 1. UTF-16 HTML chunking (>4096), media caption splitting (>1024) & poison-pill guard
# ---------------------------------------------------------------------------
async def test_utf16_html_chunking_and_media_caption_splitting(tmp_path: Path) -> None:
    # 1a. Verify HTML tag balancing & UTF-16 unit limit across surrogate-pair emojis
    long_html = "<b>Alice</b>\n<blockquote>" + ("🎉测试段" * 1600) + "</blockquote>"
    assert utf16_len_of_html(long_html) > 4096
    chunks = chunk_html_utf16(long_html, max_units=3800)
    assert len(chunks) >= 2
    for ch in chunks:
        assert utf16_len_of_html(ch) <= 3800
        # Balanced <blockquote> tags in every chunk that opens one
        assert ch.count("<blockquote>") == ch.count("</blockquote>")

    # 1b. End-to-end long text (>4096 UTF-16) and oversized media caption (>1024 UTF-16)
    img_bytes = _make_png_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/img_long_cap":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=img_bytes)
        return httpx.Response(404)

    store = Store(tmp_path / "chunk.db")
    store.owner = 42
    store.link("wxid_alice", -100101, "Alice")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    try:
        # >4096 UTF-16 text message splits cleanly without ever sending >3800 UTF-16 units in one message
        huge_text = "🚀超长微信消息内容" * 700  # ~6,300 UTF-16 units
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "txt_huge",
                    "thread_id": "wxid_alice",
                    "svr_id": "1001",
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": huge_text,
                },
            }
        )
        assert len(bot.sent_messages) >= 2
        for m in bot.sent_messages:
            assert _utf16_len_of_html(m["text"]) <= 3800
        assert bot.sent_messages[1].get("silent") is True
        assert bot.sent_messages[1].get("reply_to") == bot.sent_messages[0]["id"]

        # Media with >1024 UTF-16 caption sends short header on photo + silent reply with full body
        bot.sent_messages.clear()
        long_caption_text = "这是一段超过1024字的图片附言说明🔥" * 90  # >1600 UTF-16 units
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "img_long_cap",
                    "thread_id": "wxid_alice",
                    "is_group": True,
                    "svr_id": "1002",
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "text": long_caption_text,
                    "media": {"available": True, "filename": "pic.png"},
                },
            }
        )
        assert len(bot.sent_files) == 1
        sent_cap = bot.sent_files[0].get("caption") or ""
        assert _utf16_len_of_html(sent_cap) <= 1024
        assert "Alice" in sent_cap
        # Full caption body delivered as silent follow-up reply
        assert len(bot.sent_messages) >= 1
        assert bot.sent_messages[0].get("silent") is True
        assert bot.sent_messages[0].get("reply_to") == bot.sent_files[0]["id"]
        assert "图片附言说明" in bot.sent_messages[0]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_sse_poison_pill_guard_recovers_and_advances_cursor(tmp_path: Path) -> None:
    store = Store(tmp_path / "poison.db")
    store.owner = 42
    store.link("wxid_alice", -100102, "Alice")
    bot = FakeBot()

    def bad_hook(chat_id: int, text: str, kwargs: dict[str, Any]) -> None:
        if "BOOM_PAYLOAD" in text and "消息投递降级" not in text:
            raise ValueError("malformed_html_entity")

    bot.send_message_hook = bad_hook
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    try:
        # Submit poison-pill event #10 followed by healthy event #11
        await core._dispatcher.submit(
            {
                "id": 10,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_poison",
                    "thread_id": "wxid_alice",
                    "svr_id": "2010",
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": "BOOM_PAYLOAD",
                },
            }
        )
        await core._dispatcher.submit(
            {
                "id": 11,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_ok",
                    "thread_id": "wxid_alice",
                    "svr_id": "2011",
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": "healthy_after_poison",
                },
            }
        )
        await core._dispatcher.drain()

        # Degraded notice sent for #10, healthy #11 delivered, cursor advanced to 11 (never wedged!)
        texts = [m["text"] for m in bot.sent_messages]
        assert any("消息投递降级" in t for t in texts)
        assert any("healthy_after_poison" in t for t in texts)
        assert store.get_wechatd_cursor() == 11
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 2. Transient Error Classification & Outbox Retry Preservation
# ---------------------------------------------------------------------------
async def test_transient_error_classification_outbox_preservation_and_status_drops(tmp_path: Path) -> None:
    # Classification checks
    assert _is_transient_error(httpx.ReadTimeout("timed out")) is True
    assert _is_transient_error(httpx.ConnectTimeout("connect timeout")) is True
    assert _is_transient_error(httpx.ConnectError("refused")) is True
    assert _is_transient_error(httpx.RemoteProtocolError("reset")) is True
    assert _is_transient_error(httpx.PoolTimeout("pool full")) is True
    assert _is_transient_error(WeChatdError("bad gateway", status_code=502)) is True
    assert _is_transient_error(WeChatdError("unavailable", status_code=503)) is True
    assert _is_transient_error(WeChatdError("gateway timeout", status_code=504)) is True
    assert _is_transient_error(WeChatdError("bad request", status_code=400)) is False
    assert _is_transient_error(TimedOutError(request=None, message="TIMEOUT")) is True
    assert _is_transient_error(RPCError(request=None, message="INTERNAL", code=500)) is True
    assert _is_transient_error(ValueError("permanent bug")) is False

    store = Store(tmp_path / "outbox.db")
    store.owner = 42
    store.link("wxid_alice", -100103, "Alice")
    bot = FakeBot()

    failures: list[Exception] = [
        httpx.ReadTimeout("upstream slow"),
        TimedOutError(request=None, message="TIMEOUT"),
    ]

    def flaky_hook(chat_id: int, text: str, kwargs: dict[str, Any]) -> None:
        if failures:
            raise failures.pop(0)

    bot.send_message_hook = flaky_hook
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"ok": True, "login_state": "online", "wxid": "wx_me", "nickname": "Me"})
        ),
    )
    cfg = _make_config(tmp_path, outbox_base_backoff_sec=1.0)
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    try:
        ev = {
            "id": 1,
            "type": "message.created",
            "data": {
                "msg_uid": "ob_1",
                "thread_id": "wxid_alice",
                "svr_id": "3001",
                "sender_name": "Alice",
                "msg_type": "text",
                "text": "must not be dropped",
            },
        }
        # First failure (httpx.ReadTimeout) enqueues into tg_outbox instead of dropping
        await core.handle_event(ev)
        assert store.outbox_count() == 1

        # Second failure (Telethon TimedOutError) inside process_outbox_once reschedules instead of deleting!
        delivered_1 = await core.process_outbox_once(now=time.time() + 10.0)
        assert delivered_1 == 0
        assert store.outbox_count() == 1

        # Third attempt succeeds once transient errors clear
        delivered_2 = await core.process_outbox_once(now=time.time() + 100.0)
        assert delivered_2 == 1
        assert store.outbox_count() == 0
        assert any("must not be dropped" in m["text"] for m in bot.sent_messages)

        # Verify `/status` surfaces outbox drop stats when drops > 0
        store._add_outbox_drop_stats(expired=2, overflow=3)
        status_reply = await core.commands.handle_command(text="/status", chat_id=42, sender_id=42, is_private=True)
        assert "Outbox 历史丢弃" in (status_reply or "")
        assert "过期 <code>2</code>" in (status_reply or "")
        assert "溢出 <code>3</code>" in (status_reply or "")
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 3. Unlanded Album Item Fallback & Contiguous Cursor Watermark Durability
# ---------------------------------------------------------------------------
async def test_album_unlanded_item_fallback_and_durable_watermark(tmp_path: Path) -> None:
    img1 = _make_png_bytes((200, 30, 30))
    thumb2 = _make_png_bytes((30, 200, 30))
    img3 = _make_png_bytes((30, 30, 200))

    def handler(req: httpx.Request) -> httpx.Response:
        tier = req.url.params.get("tier", "full")
        if req.url.path == "/v1/media/alb_1" and tier == "full":
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=img1)
        if req.url.path == "/v1/media/alb_2" and tier == "full":
            return httpx.Response(404, json={"ok": False, "error": "not_found", "message": "unlanded >50MB video"})
        if req.url.path == "/v1/media/alb_2" and tier == "thumb":
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=thumb2)
        if req.url.path == "/v1/media/alb_3" and tier == "full":
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=img3)
        return httpx.Response(404)

    store = Store(tmp_path / "album.db")
    store.owner = 42
    store.link("wxid_alice", -100201, "Alice")
    store.link("wxid_bob", -100202, "Bob")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    cfg = _make_config(tmp_path, album_window_sec=5.0)
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    try:
        # Submit 3 album items (#20, #21, #22) on Alice + 1 text (#23) on Bob
        for idx, (eid, uid, mtype, extra) in enumerate(
            [
                (20, "alb_1", "image", {"available": True, "filename": "1.jpg"}),
                (21, "alb_2", "video", {"available": True, "has_thumb": True, "size": 60 * 1024 * 1024, "filename": "big.mp4"}),
                (22, "alb_3", "image", {"available": True, "filename": "3.jpg"}),
            ]
        ):
            await core._dispatcher.submit(
                {
                    "id": eid,
                    "type": "message.created",
                    "data": {
                        "msg_uid": uid,
                        "thread_id": "wxid_alice",
                        "svr_id": f"400{idx}",
                        "sender_name": "Alice",
                        "msg_type": mtype,
                        "media": extra,
                    },
                }
            )
        await core._dispatcher.submit(
            {
                "id": 23,
                "type": "message.created",
                "data": {
                    "msg_uid": "bob_txt",
                    "thread_id": "wxid_bob",
                    "svr_id": "4099",
                    "sender_name": "Bob",
                    "msg_type": "text",
                    "text": "hello from bob",
                },
            }
        )
        await core._dispatcher.drain()

        # Bob's message #23 is already delivered, BUT cursor MUST NOT advance past buffered album #20!
        assert any("hello from bob" in m["text"] for m in bot.sent_messages)
        assert store.get_wechatd_cursor() == 0

        # Flush Alice's album -> landed items (#1 & #3) sent as album AND unlanded #2 sent with thumb + fetch button!
        await core.flush_album("wxid_alice")

        # Persisted cursor now advances contiguously past 20, 21, 22, AND already-completed 23!
        assert store.get_wechatd_cursor() == 23

        album_sends = [f for f in bot.sent_files if isinstance(f["file"], list)]
        assert len(album_sends) == 1
        assert len(album_sends[0]["file"]) == 2

        thumb_sends = [f for f in bot.sent_files if not isinstance(f["file"], list)]
        assert len(thumb_sends) == 1
        assert "缩略图" in (thumb_sends[0].get("caption") or "")
        btns = thumb_sends[0].get("buttons") or []

        def _btn_cb_bytes(btn: Any) -> bytes:
            raw = (
                getattr(btn, "data", None)
                or getattr(getattr(btn, "button", None), "data", None)
                or getattr(getattr(btn, "type", None), "data", b"")
            )
            return raw.encode() if isinstance(raw, str) else bytes(raw or b"")

        assert any(
            _btn_cb_bytes(b).startswith(MEDIA_FETCH_CALLBACK_PREFIX.encode())
            and "让微信下载并回传" in str(getattr(b, "text", ""))
            for row in btns
            for b in row
        )
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 4. Concurrent Per-Thread Dispatch, Priority `call.offered` Bypass & Watermark
# ---------------------------------------------------------------------------
async def test_concurrent_per_thread_dispatch_and_priority_call_bypass(tmp_path: Path) -> None:
    store = Store(tmp_path / "conc.db")
    store.owner = 42
    for name, cid in (("wxid_t1", -100301), ("wxid_t2", -100302), ("wxid_t3", -100303), ("wxid_t4", -100304), ("wxid_fast", -100305)):
        store.link(name, cid, name)

    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    gate = asyncio.Event()
    started_slow = asyncio.Event()
    slow_count = 0
    call_offered_hit = asyncio.Event()
    t1_order: list[str] = []

    orig_handle = core.handle_event

    async def instrumented_handle(ev: dict[str, Any], *, from_outbox: bool = False) -> None:
        nonlocal slow_count
        ev_type = ev.get("type")
        data = ev.get("data") or {}
        if ev_type == "call.offered":
            call_offered_hit.set()
            return
        tid = str(data.get("thread_id") or "")
        if tid in ("wxid_t1", "wxid_t2", "wxid_t3", "wxid_t4") and data.get("text") == "SLOW":
            slow_count += 1
            if slow_count >= 4:
                started_slow.set()
            await gate.wait()
        if tid == "wxid_t1":
            t1_order.append(str(data.get("text") or ""))
        await orig_handle(ev, from_outbox=from_outbox)

    core.handle_event = instrumented_handle  # type: ignore[method-assign]

    try:
        # Occupy all 4 global semaphore slots with slow threads t1..t4
        for eid, tid in ((101, "wxid_t1"), (102, "wxid_t2"), (103, "wxid_t3"), (104, "wxid_t4")):
            await core._dispatcher.submit(
                {
                    "id": eid,
                    "type": "message.created",
                    "data": {"msg_uid": f"u_{eid}", "thread_id": tid, "svr_id": str(eid), "msg_type": "text", "text": "SLOW"},
                }
            )
        # Queue a second message on t1 to verify strict per-thread FIFO
        await core._dispatcher.submit(
            {
                "id": 105,
                "type": "message.created",
                "data": {"msg_uid": "u_105", "thread_id": "wxid_t1", "svr_id": "105", "msg_type": "text", "text": "SECOND_ON_T1"},
            }
        )
        await asyncio.wait_for(started_slow.wait(), timeout=2.0)

        # Even with all 4 semaphore slots busy, priority `call.offered` (#106) executes IMMEDIATELY!
        await core._dispatcher.submit(
            {
                "id": 106,
                "type": "call.offered",
                "data": {"call_id": "c_prio", "thread_id": "wxid_fast", "media": "voice"},
            }
        )
        await asyncio.wait_for(call_offered_hit.wait(), timeout=1.0)
        # Cursor MUST stay at 0 while #101..#105 are still in flight!
        assert store.get_wechatd_cursor() == 0

        # Unblock slow workers -> everything drains and cursor jumps contiguously to 106
        gate.set()
        await core._dispatcher.drain()
        assert t1_order == ["SLOW", "SECOND_ON_T1"]
        assert store.get_wechatd_cursor() == 106
    finally:
        gate.set()
        await core.stop()
        await wechat.close()
        store.close()


def test_cursor_watermark_unit() -> None:
    wm = CursorWatermark(initial_cursor=5)
    wm.register(6)
    wm.register(7)
    wm.register(8)
    assert wm.complete(8) is None
    assert wm.committed == 5
    assert wm.complete(7) is None
    assert wm.committed == 5
    assert wm.complete(6) == 8
    assert wm.committed == 8
    assert wm.pending_count == 0


# ---------------------------------------------------------------------------
# 5. Parallel MTProto `download_file_fast` Extraction & Direct-to-Disk Streaming
# ---------------------------------------------------------------------------
async def test_download_file_fast_extracts_message_document_and_streams_to_disk(tmp_path: Path) -> None:
    payload = bytes(i % 251 for i in range(40 * 1024))  # 40 KiB synthetic payload
    seen_dc_ids: list[int] = []
    seen_offsets: list[int] = []

    class FakeSender:
        async def send(self, req: Any) -> Any:
            assert isinstance(req, functions.upload.GetFileRequest)
            assert isinstance(req.location, types.InputDocumentFileLocation)
            assert req.location.id == 777888
            seen_offsets.append(req.offset)
            chunk = payload[req.offset : req.offset + req.limit]
            return SimpleNamespace(bytes=chunk)

    class FakeParallelClient:
        session = SimpleNamespace(dc_id=2)

        async def _borrow_exported_sender(self, dc_id: int) -> Any:
            seen_dc_ids.append(dc_id)
            return FakeSender()

        async def _return_exported_sender(self, sender: Any) -> None:
            return None

        async def download_media(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Should have used parallel GetFileRequest, not fallback download_media!")

    fake_doc = SimpleNamespace(
        id=777888,
        access_hash=123456789,
        file_reference=b"\x01\x02\x03",
        size=len(payload),
        dc_id=4,
    )
    fake_message = SimpleNamespace(document=fake_doc)

    out_file = tmp_path / "streamed.bin"
    result = await download_file_fast(
        FakeParallelClient(),
        fake_message,
        file_size=0,  # Automatically extracted from fake_message.document.size!
        out_path=out_file,
        workers=4,
        part_size=8192,
        large_threshold=1024,
    )
    assert result == out_file
    assert out_file.read_bytes() == payload
    assert set(seen_dc_ids) == {4}
    assert sorted(seen_offsets) == [0, 8192, 16384, 24576, 32768]


async def test_large_incoming_media_streams_to_disk_and_uses_transfer_config(tmp_path: Path) -> None:
    payload = b"X" * (16 * 1024)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/big_vid":
            return httpx.Response(200, headers={"Content-Type": "video/mp4"}, content=payload)
        return httpx.Response(404)

    store = Store(tmp_path / "stream_in.db")
    store.owner = 42
    store.link("wxid_alice", -100401, "Alice")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    cfg = _make_config(tmp_path, transfer_chunk_size_kb=256, transfer_parallel_connections=7)
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    upload_calls: list[dict[str, Any]] = []

    async def fake_upload_fast(client: Any, file_data: Any, **kw: Any) -> Any:
        upload_calls.append({"is_path": isinstance(file_data, Path), "exists": isinstance(file_data, Path) and file_data.is_file(), **kw})
        return SimpleNamespace(uploaded_fast=True)

    try:
        with patch("tg_bridge.inbound.handlers.upload_file_fast", side_effect=fake_upload_fast):
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "big_vid",
                        "thread_id": "wxid_alice",
                        "svr_id": "5001",
                        "sender_name": "Alice",
                        "msg_type": "video",
                        "media": {
                            "available": True,
                            "filename": "movie.mp4",
                            "size": 12 * 1024 * 1024,  # > 8 MiB -> triggers streaming to disk!
                        },
                    },
                }
            )
        assert len(upload_calls) == 1
        assert upload_calls[0]["is_path"] is True
        assert upload_calls[0]["exists"] is True
        assert upload_calls[0]["workers"] == 7
        assert upload_calls[0]["part_size"] == 256 * 1024
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 6. BoundedLRUCache, Store PRAGMAs/KV Pruning, Token Cache, Echo Race, SSRF, Config & Avatar Hash
# ---------------------------------------------------------------------------
def test_bounded_lru_cache_count_bytes_and_ttl() -> None:
    now = [100.0]
    cache: BoundedLRUCache[str, bytes] = BoundedLRUCache(
        max_items=3,
        max_bytes=10,
        ttl_sec=5.0,
        clock=lambda: now[0],
    )
    cache["a"] = b"1234"  # 4 bytes
    cache["b"] = b"1234"  # 8 bytes
    # Touch "a" so "b" becomes LRU
    assert cache["a"] == b"1234"
    cache["c"] = b"1234"  # 12 bytes > 10 -> evicts "b"
    assert "b" not in cache
    assert set(cache.keys()) == {"a", "c"}
    assert cache.total_bytes == 8

    # Advance past TTL -> entries expire cleanly
    now[0] = 106.0
    assert cache.get("a") is None
    assert len(cache) == 0
    assert cache.total_bytes == 0

    # Count cap eviction
    cache2: BoundedLRUCache[str, int] = BoundedLRUCache(max_items=2)
    cache2["x"] = 1
    cache2["y"] = 2
    cache2["z"] = 3
    assert "x" not in cache2 and set(cache2.keys()) == {"y", "z"}


def test_store_pragmas_and_ephemeral_kv_pruning(tmp_path: Path) -> None:
    store = Store(tmp_path / "pragmas.db", prune_interval=0)
    try:
        cache_size = store.db.execute("PRAGMA cache_size").fetchone()[0]
        temp_store = store.db.execute("PRAGMA temp_store").fetchone()[0]
        assert int(cache_size) == -16384
        assert int(temp_store) == 2  # MEMORY

        old_ts = time.time() - 10 * 86400
        fresh_ts = time.time()
        store.set("pay:old", json.dumps({"created_at": old_ts}))
        store.set("pay:fresh", json.dumps({"created_at": fresh_ts}))
        store.set("freq:old_f", json.dumps({"created_at": old_ts}))
        store.set("freq_id:fr_old", "old_f")
        store.set("freq:fresh_f", json.dumps({"created_at": fresh_ts}))
        store.set("freq_id:fr_fresh", "fresh_f")

        pruned = store.prune_ephemeral_kv(max_age_seconds=7 * 86400, max_entries=100)
        assert pruned == 3  # pay:old, freq:old_f, freq_id:fr_old
        assert store.get("pay:old") is None
        assert store.get("pay:fresh") is not None
        assert store.get("freq:old_f") is None
        assert store.get("freq_id:fr_old") is None
        assert store.get("freq:fresh_f") is not None
        assert store.get("freq_id:fr_fresh") == "fresh_f"
    finally:
        store.close()


async def test_client_token_cache_echo_race_ssrf_config_and_avatar_hash(tmp_path: Path) -> None:
    # 1. Token file caching by (mtime_ns, size)
    tok_file = tmp_path / "tok"
    tok_file.write_text("token_v1\n", encoding="utf-8")
    client = WeChatdClient(base_url="http://wechatd", token_file=tok_file, transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    try:
        with patch("tg_bridge.client._read_token_file", wraps=lambda p: Path(p).read_text(encoding="utf-8").strip()) as spy:
            assert client.token == "token_v1"
            assert client.token == "token_v1"
            assert spy.call_count == 1
            tok_file.write_text("token_v2_longer\n", encoding="utf-8")
            assert client.token == "token_v2_longer"
            assert spy.call_count == 2
    finally:
        await client.close()

    # 2. SSRF URL guard
    assert is_safe_public_url("https://mmbiz.qpic.cn/sticker.gif") is True
    assert is_safe_public_url("http://127.0.0.1:8080/secret") is False
    assert is_safe_public_url("http://169.254.169.254/latest/meta-data/") is False
    assert is_safe_public_url("http://10.0.0.5/internal") is False
    assert is_safe_public_url("http://localhost/admin") is False
    assert is_safe_public_url("file:///etc/passwd") is False

    # 3. Config parity: oa_forum_enabled & [transfer] settings
    toml_file = tmp_path / "cfg.toml"
    toml_file.write_text(
        "[bridge]\noa_forum_enabled = false\n[transfer]\nchunk_size_kb = 256\nparallel_connections = 8\n",
        encoding="utf-8",
    )
    loaded = load_config(
        env={"TG_API_ID": "123", "TG_API_HASH": "abc", "TG_BOT_TOKEN": "1:tok"},
        dotenv_path=None,
        toml_path=toml_file,
    )
    assert loaded.oa_forum_enabled is False
    assert loaded.transfer_chunk_size_kb == 256
    assert loaded.transfer_parallel_connections == 8
    assert loaded.transfer_part_size_bytes == 256 * 1024

    # 4. In-flight echo race wait >5s + immediate return when done & `/sync` avatar SHA-256 skip
    png = _make_png_bytes((50, 150, 200))

    def wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/contacts":
            return httpx.Response(
                200,
                json={"ok": True, "contacts": [{"wxid": "wxid_a", "nickname": "Alice", "is_group": False}]},
            )
        if req.url.path == "/v1/avatars/wxid_a":
            return httpx.Response(200, content=png)
        return httpx.Response(404)

    store = Store(tmp_path / "misc.db")
    store.owner = 42
    store.link("wxid_a", -100501, "Alice")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wx_handler))
    core = BridgeCore(_make_config(tmp_path, inflight_send_wait_sec=15.0), store, wechat, bot, FakeUser())

    try:
        # In-flight echo wait returns immediately when cleared
        ev = core._begin_inflight_send("wxid_a")

        async def _clear_soon() -> None:
            await asyncio.sleep(0.05)
            core._end_inflight_send("wxid_a", ev)

        t0 = time.monotonic()
        await asyncio.gather(core._wait_inflight_sends("wxid_a"), _clear_soon())
        assert (time.monotonic() - t0) < 1.0

        # First /sync uploads avatar; second /sync with identical bytes skips re-upload!
        stats1 = await core.sync_bindings()
        assert stats1["avatars_updated"] == 1
        assert len(bot.photos_set) == 1
        stats2 = await core.sync_bindings()
        assert stats2["avatars_updated"] == 0
        assert len(bot.photos_set) == 1
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_album_flush_inflight_preserves_fifo_order_before_trailing_text(tmp_path: Path) -> None:
    """A trailing text message arriving while `flush_album` is downloading media must NOT overtake the album."""
    png = _make_png_bytes((100, 180, 90))
    download_started = asyncio.Event()

    async def slow_wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/media/"):
            download_started.set()
            await asyncio.sleep(0.15)
            return httpx.Response(200, content=png, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    store = Store(tmp_path / "fifo_album.db")
    store.owner = 42
    store.link("wxid_fifo", -100701, "FifoFriend")

    delivery_order: list[str] = []

    class OrderedBot(FakeBot):
        async def send_file(self, chat_id: int, file_arg: Any, **kw: Any) -> Any:
            delivery_order.append("album")
            return await super().send_file(chat_id, file_arg, **kw)

        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            delivery_order.append(f"text:{text}")
            return await super().send_message(chat_id, text, **kw)

    bot = OrderedBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(slow_wx_handler))
    core = BridgeCore(_make_config(tmp_path, album_window_sec=0.03), store, wechat, bot, FakeUser())

    try:
        for idx in (1, 2):
            await core._dispatcher.submit(
                {
                    "id": idx,
                    "type": "message.created",
                    "data": {
                        "thread_id": "wxid_fifo",
                        "msg_uid": f"m_{idx}",
                        "svr_id": f"s_{idx}",
                        "msg_type": "image",
                        "media": {"available": True, "filename": f"p{idx}.png"},
                    },
                }
            )

        # Wait until background delayed flush has popped _album_buffers and started downloading media
        await asyncio.wait_for(download_started.wait(), timeout=2.0)
        assert "wxid_fifo" not in core._album_buffers

        # Now submit trailing text message on the same thread while album download is still in flight
        await core._dispatcher.submit(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_fifo",
                    "msg_uid": "m_3",
                    "svr_id": "s_3",
                    "msg_type": "text",
                    "text": "上面两张图请查收",
                },
            }
        )
        await core._dispatcher.drain()
        await core.wait_background_tasks(timeout=2.0)

        assert delivery_order[0] == "album"
        assert len(delivery_order) == 2 and "上面两张图请查收" in delivery_order[1]
        assert store.get_wechatd_cursor() == 3
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_dispatcher_unhandled_retryable_error_enqueues_outbox_before_advancing_cursor(tmp_path: Path) -> None:
    """Retryable errors escaping `handle_event` into `SSEDispatcher` must enqueue into `tg_outbox`, never drop."""
    store = Store(tmp_path / "disp_retry.db")
    store.owner = 42
    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
    )
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    try:
        ev = {
            "id": 11,
            "type": "message.created",
            "data": {
                "thread_id": "wxid_retry",
                "msg_uid": "m_retry_11",
                "svr_id": "s_retry_11",
                "msg_type": "text",
                "text": "不能丢失的消息",
            },
        }

        async def _escaping_transient(_event: dict[str, Any], *, from_outbox: bool = False) -> None:
            _ = from_outbox
            raise TimedOutError(request=None, message="RPC timed out after TopicDeleted retry")

        with patch.object(core, "handle_event", side_effect=_escaping_transient):
            await core._dispatcher.submit(ev)
            await core._dispatcher.drain()

        assert store.outbox_has_session("wxid_retry") is True
        assert store.get_wechatd_cursor() == 11
    finally:
        await core.stop()
        await wechat.close()
        store.close()


def test_chunk_html_utf16_omits_whitespace_only_tag_chunks() -> None:
    """Trailing whitespace inside open HTML tags must not produce an empty tag-only chunk."""
    chunks = chunk_html_utf16("<b>" + ("甲" * 10) + "   </b>", max_units=10)
    assert chunks == ["<b>" + ("甲" * 10) + "</b>"]

