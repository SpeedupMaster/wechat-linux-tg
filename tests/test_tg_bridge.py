"""Comprehensive unit & component tests for `tg_bridge`."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from PIL import Image
from telethon.errors import SessionPasswordNeededError
from telethon.tl import functions, types

from tg_bridge.cards import (
    CARD_WIDTH,
    CONTACT_CARD_WIDTH,
    extract_text_link,
    identify_link_source,
    render_chat_history_card,
    render_contact_card,
    render_link_card,
    render_mini_program_card,
    render_red_packet_card,
    render_transfer_card,
)
from tg_bridge.cards import clear_caches as clear_card_caches
from tg_bridge.client import (
    AuthRequiredError,
    NotFoundError,
    TargetMismatchError,
    WeChatdClient,
    WeChatdError,
)
from tg_bridge.core import (
    TOPIC_COLOR_DIRECT,
    TOPIC_COLOR_OFFICIAL,
    BridgeConfig,
    BridgeCore,
    load_config,
)
from tg_bridge.formatting import (
    build_wechat_quote_prefix,
    chat_history_filename,
    convert_unicode_to_wechat_emojis,
    convert_wechat_emojis,
    enrich_link_metadata,
    format_chat_history_summary,
    format_link_card,
    format_quote_blockquote,
    render_chat_history_html,
)
from tg_bridge.login import NUMPAD_PREFIX, TelegramLoginFlow, WeChatLoginFlow
from tg_bridge.media import (
    SILK_MAGIC,
    SILK_SAMPLE_RATE,
    MediaConversionError,
    animated_to_webm_sticker,
    extract_wxgf_partitions,
    silk_to_opus,
    strip_silk_header,
    tg_sticker_to_png_or_gif,
    tg_voice_to_audio_file,
    wxgf_to_sticker,
)
from tg_bridge.reader import ReaderServer
from tg_bridge.social import (
    SocialLinkFetcher,
    clean_tracking_url,
    parse_xhs_note_html,
)
from tg_bridge.store import WECHATD_CURSOR_KEY, Store
from tg_bridge.tgtransfer import download_file_fast, upload_file_fast


# ---------------------------------------------------------------------------
# Helpers & Fake Telethon Clients
# ---------------------------------------------------------------------------
def _make_png_bytes(color: tuple[int, int, int] = (20, 180, 90)) -> bytes:
    img = Image.new("RGB", (16, 16), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_webp_bytes() -> bytes:
    img = Image.new("RGBA", (16, 16), color=(50, 100, 200, 255))
    buf = io.BytesIO()
    img.save(buf, format="WEBP")
    return buf.getvalue()


class FakeBot:
    def __init__(self) -> None:
        self._msg_seq = 100
        self._topic_seq = 500
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []
        self.created_topics: list[dict[str, Any]] = []
        self.edited_titles: list[tuple[int, int, str]] = []
        self.updated_photos: list[tuple[int, bytes]] = []
        self.fail_next_send: Exception | None = None

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999999, username="wxbridge_test_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        if self.fail_next_send is not None:
            exc = self.fail_next_send
            self.fail_next_send = None
            raise exc
        self._msg_seq += 1
        rec = {"id": self._msg_seq, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._msg_seq)

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any) -> Any:
        if self.fail_next_send is not None:
            exc = self.fail_next_send
            self.fail_next_send = None
            raise exc
        if isinstance(file, list):
            msgs = []
            ids = []
            for _ in file:
                self._msg_seq += 1
                ids.append(self._msg_seq)
                msgs.append(SimpleNamespace(id=self._msg_seq))
            self.sent_files.append({"ids": ids, "chat_id": chat_id, "file": file, "is_album": True, **kwargs})
            return msgs
        self._msg_seq += 1
        self.sent_files.append({"id": self._msg_seq, "chat_id": chat_id, "file": file, "is_album": False, **kwargs})
        return SimpleNamespace(id=self._msg_seq)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        self.edited_messages.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kwargs})
        return SimpleNamespace(id=msg_id)

    async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        self.deleted_messages.append((int(chat_id), [int(m) for m in msg_ids]))

    async def create_forum_topic(self, forum_chat: int, *, title: str, icon_color: int) -> int:
        self._topic_seq += 1
        self.created_topics.append({"forum_chat": forum_chat, "topic_id": self._topic_seq, "title": title, "icon_color": icon_color})
        return self._topic_seq

    async def edit_forum_topic_title(self, chat_id: int, topic_id: int, title: str) -> None:
        self.edited_titles.append((chat_id, topic_id, title))

    async def edit_chat_title(self, chat_id: int, title: str) -> None:
        self.edited_titles.append((chat_id, 0, title))

    async def set_chat_photo(self, chat_id: int, jpeg_bytes: bytes) -> None:
        self.updated_photos.append((chat_id, jpeg_bytes))

    async def upload_file(self, data: bytes | Path, *, file_name: str = "") -> Any:
        return {"uploaded": file_name, "size": len(data) if isinstance(data, bytes) else data.stat().st_size}

    async def download_media(self, media: Any, *, file: Any = None) -> Any:
        return b"downloaded-media"


class FakeUser:
    def __init__(self) -> None:
        self._group_seq = -1002000000000
        self.created_groups: list[dict[str, Any]] = []
        self.connected = True
        self.sent_code_phones: list[str] = []
        self.signed_in_args: list[dict[str, Any]] = []
        self.require_2fa = False
        self.valid_password = "secret-2fa-password"

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        self.connected = True

    async def create_bridge_group(self, title: str, *, bot: Any = None) -> int:
        self._group_seq -= 1
        self.created_groups.append({"chat_id": self._group_seq, "title": title, "bot": bot})
        return self._group_seq

    async def send_code_request(self, phone: str) -> Any:
        self.sent_code_phones.append(phone)
        return SimpleNamespace(phone_code_hash="hash_xyz_123")

    async def sign_in(self, **kwargs: Any) -> Any:
        self.signed_in_args.append(kwargs)
        if "code" in kwargs and self.require_2fa:
            raise SessionPasswordNeededError(request=None)
        if "password" in kwargs and kwargs["password"] != self.valid_password:
            raise ValueError("Invalid password")
        return SimpleNamespace(id=777)


def _make_config(tmp_path: Path, *, mode: str = "groups", album_window_sec: float = 0.0) -> BridgeConfig:
    return BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash_abc",
        tg_bot_token="12345:TEST_TOKEN",
        bridge_mode=mode,
        wechatd_url="http://wechatd",
        wechatd_token="test-token",
        data_dir=tmp_path,
        album_window_sec=album_window_sec,
        group_create_min_interval_sec=0.0,
    )


# ---------------------------------------------------------------------------
# 1. Lossless Legacy bridge.db Migration & Store Tests
# ---------------------------------------------------------------------------
def test_lossless_legacy_bridge_db_migration(tmp_path: Path) -> None:
    """Create a DB using exact legacy wechat-telegram-bridge schema and verify 100% lossless open."""
    db_path = tmp_path / "bridge.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE threads (wx_thread TEXT PRIMARY KEY, tg_chat INTEGER NOT NULL UNIQUE, title TEXT, created_at INTEGER NOT NULL);
        CREATE TABLE topics (wx_thread TEXT PRIMARY KEY, tg_chat INTEGER NOT NULL, tg_topic INTEGER NOT NULL, title TEXT, created_at INTEGER NOT NULL, UNIQUE (tg_chat, tg_topic));
        CREATE TABLE msgmap (tg_chat INTEGER NOT NULL, side TEXT NOT NULL, tg_msg INTEGER NOT NULL, wx_thread TEXT NOT NULL, wx_msg TEXT, wx_server TEXT, PRIMARY KEY (tg_chat, side, tg_msg));
        CREATE TABLE sent (wx_thread TEXT NOT NULL, wx_server TEXT NOT NULL, PRIMARY KEY (wx_thread, wx_server));
        CREATE TABLE articles (id TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, created_at INTEGER NOT NULL);
        CREATE TABLE article_cache (url TEXT PRIMARY KEY, final_url TEXT NOT NULL, title TEXT NOT NULL, account TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '', published INTEGER NOT NULL DEFAULT 0, cover TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', content TEXT NOT NULL DEFAULT '', fetched_at INTEGER NOT NULL, accessed_at INTEGER NOT NULL);
        CREATE TABLE chat_histories (id TEXT PRIMARY KEY, wx_msg TEXT NOT NULL UNIQUE, wx_thread TEXT NOT NULL, wx_server TEXT NOT NULL DEFAULT '', source_json TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL);
        CREATE TABLE tg_outbox (id INTEGER PRIMARY KEY AUTOINCREMENT, session_key TEXT NOT NULL, kind TEXT NOT NULL, dedupe_key TEXT NOT NULL DEFAULT '', payload_json TEXT NOT NULL, created_at REAL NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_retry_at REAL NOT NULL, last_error TEXT NOT NULL DEFAULT '');
        """
    )
    conn.executemany(
        "INSERT INTO kv(key, value) VALUES (?, ?)",
        [
            ("owner", "424242"),
            ("greeted", "1"),
            ("self_wxid", "wxid_me"),
            ("forum_chat", "-1001111111"),
            ("oa_forum_chat", "-1002222222"),
            ("cursor", "999999"),
        ],
    )
    conn.execute("INSERT INTO threads VALUES ('wxid_alice', -1003333333, 'Alice', 1700000000)")
    conn.execute("INSERT INTO topics VALUES ('gh_technews', -1002222222, 88, 'Tech News', 1700000001)")
    conn.execute("INSERT INTO msgmap VALUES (-1003333333, 'bot', 10, 'wxid_alice', 'old_uid_1', 'srv_1001')")
    conn.execute("INSERT INTO sent VALUES ('wxid_alice', 'srv_sent_1')")
    conn.execute(
        "INSERT INTO article_cache VALUES ('https://mp.weixin.qq.com/s/abc', 'https://mp.weixin.qq.com/s/abc', "
        "'Legacy Article', 'Tech News', 'Author', 1700000000, '', 'Legacy Desc', 'Body', 1700000000, 1700000000)"
    )
    conn.execute(
        "INSERT INTO tg_outbox(session_key, kind, dedupe_key, payload_json, created_at, attempts, next_retry_at, last_error) "
        "VALUES ('wxid_alice', 'message.created', 'legacy_key', '{\"type\":\"message.created\"}', 1700000000.0, 1, 1700000010.0, 'timeout')"
    )
    conn.commit()
    conn.close()

    store = Store(db_path)
    try:
        # Zero data loss
        assert store.owner == 424242
        assert store.get("self_wxid") == "wxid_me"
        assert store.forum_chat == -1001111111
        assert store.oa_forum_chat == -1002222222
        assert store.chat_for_thread("wxid_alice") == -1003333333
        assert store.topic_for_thread("gh_technews") == (-1002222222, 88)
        assert store.tg_for_wx("wxid_alice", None, "srv_1001") == (-1003333333, 10)
        assert store.is_sent("wxid_alice", "srv_sent_1") is True
        cached = store.get_cached_article("https://mp.weixin.qq.com/s/abc")
        assert cached is not None and cached["title"] == "Legacy Article"
        assert store.outbox_count() == 1

        # Migration safeguard: wechatd_cursor starts at 0 and NEVER collides with legacy `cursor`
        assert store.get("cursor") == "999999"
        assert store.get_wechatd_cursor() == 0
        store.set_wechatd_cursor(123)
        assert store.get_wechatd_cursor() == 123
        assert store.get(WECHATD_CURSOR_KEY) == "123"
        assert store.get("cursor") == "999999"
    finally:
        store.close()


def test_store_pruning_and_outbox_lifecycle(tmp_path: Path) -> None:
    store = Store(tmp_path / "prune.db", max_sent=3, prune_interval=0)
    try:
        for i in range(6):
            store.add_sent("wxid_a", f"srv_{i}")
        removed = store.prune()
        assert removed["sent"] == 3
        assert store.is_sent("wxid_a", "srv_0") is False
        assert store.is_sent("wxid_a", "srv_5") is True

        now = time.time()
        rid1, _ = store.enqueue_outbox("wxid_a", "message.created", {"n": 1}, dedupe_key="d1", created_at=now, next_retry_at=now - 1)
        rid_dup, _ = store.enqueue_outbox("wxid_a", "message.created", {"n": 1}, dedupe_key="d1", created_at=now, next_retry_at=now - 1)
        assert rid1 == rid_dup
        store.enqueue_outbox("wxid_a", "message.created", {"n": 2}, dedupe_key="d2", created_at=now, next_retry_at=now - 1)
        heads = store.outbox_due_heads(now=now)
        # Strict per-session FIFO: only head row returned for wxid_a
        assert len(heads) == 1 and heads[0]["id"] == rid1
        store.outbox_reschedule(rid1, next_retry_at=now + 60, last_error="flood")
        assert store.outbox_due_heads(now=now) == []
        store.outbox_complete(rid1)
        heads2 = store.outbox_due_heads(now=now)
        assert len(heads2) == 1 and heads2[0]["payload"]["n"] == 2
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 2. WeChatdClient Wire Contract Tests
# ---------------------------------------------------------------------------
async def test_wechatd_client_endpoints_sse_range_staging_and_errors(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text("secret-bearer-token\n", encoding="utf-8")
    staging_dir = tmp_path / "staging"
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.headers.get("Authorization") != "Bearer secret-bearer-token":
            return httpx.Response(401, json={"ok": False, "error": "unauthorized", "message": "bad token"})

        path = request.url.path
        if path == "/v1/status":
            return httpx.Response(
                200,
                json={"ok": True, "login_state": "online", "wxid": "wxid_me", "nickname": "Tester", "db_ready": True, "ui_queue_depth": 0},
            )
        if path == "/v1/events":
            sse_body = (
                ": keepalive\n\n"
                "id: 11\nevent: message.created\n"
                'data: {"id":11,"type":"message.created","timestamp":1700000000,"data":{"msg_uid":"u1","thread_id":"wxid_alice","text":"hi"}}\n\n'
                "id: 12\nevent: auth.changed\n"
                'data: {"id":12,"type":"auth.changed","timestamp":1700000001,"data":{"login_state":"online"}}\n\n'
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=sse_body.encode("utf-8"))
        if path == "/v1/media/u1":
            rng = request.headers.get("Range")
            if rng == "bytes=0-3":
                return httpx.Response(206, headers={"Content-Type": "image/jpeg"}, content=b"ABCD")
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=b"ABCDEFGH")
        if path == "/v1/avatars/missing":
            return httpx.Response(404, json={"ok": False, "error": "not_found"})
        if path == "/v1/send/text":
            body = json.loads(request.content.decode("utf-8"))
            if body["thread_id"] == "wxid_wrong":
                return httpx.Response(409, json={"ok": False, "error": "target_mismatch", "message": "header mismatch"})
            return httpx.Response(200, json={"ok": True, "thread_id": body["thread_id"], "local_id": 55, "svr_id": "9001", "msg_uid": "u55"})
        if path == "/v1/send/media":
            ctype = request.headers.get("content-type", "")
            if "application/json" in ctype:
                body = json.loads(request.content.decode("utf-8"))
                assert Path(body["file_path"]).is_file()
                assert Path(body["file_path"]).read_bytes() == b"img-bytes"
                return httpx.Response(200, json={"ok": True, "thread_id": body["thread_id"], "local_id": 56, "svr_id": "9002", "msg_uid": "u56"})
            return httpx.Response(200, json={"ok": True, "thread_id": "wxid_alice", "local_id": 57, "svr_id": "9003", "msg_uid": "u57"})
        return httpx.Response(404, json={"ok": False, "error": "not_found"})

    client = WeChatdClient(
        base_url="http://wechatd",
        token_file=token_file,
        staging_dir=staging_dir,
        transport=httpx.MockTransport(handler),
    )
    async with client:
        st = await client.status()
        assert st["login_state"] == "online" and st["wxid"] == "wxid_me"

        events = [ev async for ev in client.iter_events(after=10)]
        assert len(events) == 2
        assert events[0]["id"] == 11 and events[0]["type"] == "message.created"
        assert events[1]["id"] == 12 and events[1]["type"] == "auth.changed"

        chunk, mime = await client.download_media("u1", tier="full", byte_range=(0, 3))
        assert chunk == b"ABCD" and mime == "image/jpeg"

        assert await client.avatar("missing") is None

        sent = await client.send_text("wxid_alice", "hello", quote_prefix="「A：x」\n", mentions=[{"wxid": "wxid_b", "display_name": "Bob"}])
        assert sent["svr_id"] == "9001"

        with pytest.raises(TargetMismatchError):
            await client.send_text("wxid_wrong", "boom")

        staged = await client.send_media("wxid_alice", "image", b"img-bytes", filename="pic.png", caption="cap")
        assert staged["svr_id"] == "9002"

        # Multipart fallback when staging_dir is None
        client.staging_dir = None
        mp = await client.send_media("wxid_alice", "file", b"doc-bytes", filename="a.txt")
        assert mp["svr_id"] == "9003"

    # Bad token raises AuthRequiredError
    bad_client = WeChatdClient(base_url="http://wechatd", token="wrong", transport=httpx.MockTransport(handler))
    async with bad_client:
        with pytest.raises(AuthRequiredError):
            await bad_client.status()
        with pytest.raises(NotFoundError):
            # Trigger 404 on unknown endpoint with valid token
            bad_client._explicit_token = "secret-bearer-token"
            await bad_client._request_json("GET", "/v1/does-not-exist")


# ---------------------------------------------------------------------------
# 3. BridgeCore Routing, oaforum, Dedup Race, Revoke, Album & Outbox Tests
# ---------------------------------------------------------------------------
async def test_core_groups_auto_create_and_oaforum_diversion(tmp_path: Path) -> None:
    png = _make_png_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/avatars/wxid_bob":
            return httpx.Response(200, content=png)
        return httpx.Response(404)

    store = Store(tmp_path / "bridge.db")
    store.oa_forum_chat = -1009999000  # Enabled while mode == "groups"!
    bot = FakeBot()
    user = FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, bot, user)

    try:
        # Normal DM in groups mode -> creates new Telegram group + syncs avatar
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "m1",
                    "thread_id": "wxid_bob",
                    "is_group": False,
                    "is_official_account": False,
                    "svr_id": "101",
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "text",
                    "text": "Hello [微笑]",
                },
            }
        )
        assert len(user.created_groups) == 1
        assert user.created_groups[0]["title"] == "Bob"
        assert len(bot.updated_photos) == 1
        assert "🙂" in bot.sent_messages[-1]["text"]

        # Official account gh_* in groups mode -> MUST divert to oa_forum_chat topic (NO new group!)
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "m2",
                    "thread_id": "gh_dailynews",
                    "is_group": False,
                    "is_official_account": True,
                    "svr_id": "102",
                    "is_sender": False,
                    "sender_name": "Daily News",
                    "msg_type": "text",
                    "text": "Today headlines",
                },
            }
        )
        assert len(user.created_groups) == 1  # Still 1: NO group flood!
        assert len(bot.created_topics) == 1
        assert bot.created_topics[0]["forum_chat"] == -1009999000
        assert bot.created_topics[0]["icon_color"] == TOPIC_COLOR_OFFICIAL
        assert bot.sent_messages[-1]["chat_id"] == -1009999000
        assert bot.sent_messages[-1]["reply_to"] == bot.created_topics[0]["topic_id"]
    finally:
        await wechat.close()
        store.close()


async def test_core_topics_mode_creation(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.forum_chat = -1008888000
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, FakeUser())
    try:
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "t1",
                    "thread_id": "wxid_carol",
                    "is_group": False,
                    "is_official_account": False,
                    "svr_id": "201",
                    "is_sender": False,
                    "sender_name": "Carol",
                    "msg_type": "text",
                    "text": "Hi from topics mode",
                },
            }
        )
        assert len(bot.created_topics) == 1
        assert bot.created_topics[0]["forum_chat"] == -1008888000
        assert bot.created_topics[0]["icon_color"] == TOPIC_COLOR_DIRECT
        assert store.topic_for_thread("wxid_carol") == (-1008888000, bot.created_topics[0]["topic_id"])
    finally:
        await wechat.close()
        store.close()


async def test_core_self_sent_dedup_concurrent_sse_race_and_mobile_forward(tmp_path: Path) -> None:
    """Verify:
    1) Post-send dedup suppresses echo.
    2) Concurrent SSE arriving BEFORE HTTP /v1/send/text returns waits on inflight guard and suppresses echo!
    3) Genuine mobile-sent is_sender=1 (not in `sent`) IS forwarded to Telegram!
    """
    store = Store(tmp_path / "bridge.db")
    store.link("wxid_alice", -1005555000, "Alice")
    bot = FakeBot()
    send_started = asyncio.Event()
    allow_send_return = asyncio.Event()

    async def slow_send_text(thread_id: str, text: str, **kwargs: Any) -> dict[str, Any]:
        send_started.set()
        await allow_send_return.wait()
        return {"ok": True, "thread_id": thread_id, "local_id": 88, "svr_id": "srv_race_1", "msg_uid": "uid_race_1"}

    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True})))
    wechat.send_text = slow_send_text  # type: ignore[method-assign]
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())

    try:
        # Start outgoing TG -> WeChat send (blocks inside HTTP call)
        outgoing_task = asyncio.create_task(
            core.handle_tg_outgoing(tg_chat=-1005555000, tg_msg_id=501, text="Hello from TG")
        )
        await send_started.wait()

        # SSE delivers the echo BEFORE slow_send_text returns!
        sse_task = asyncio.create_task(
            core.handle_event(
                {
                    "id": 10,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "uid_race_1",
                        "thread_id": "wxid_alice",
                        "is_group": False,
                        "svr_id": "srv_race_1",
                        "is_sender": True,
                        "sender_name": "Me",
                        "msg_type": "text",
                        "text": "Hello from TG",
                    },
                }
            )
        )
        await asyncio.sleep(0.05)
        assert not sse_task.done()  # Waiting on inflight send guard!

        allow_send_return.set()
        await asyncio.gather(outgoing_task, sse_task)
        assert len(bot.sent_messages) == 0  # Echo cleanly suppressed!
        assert store.is_sent("wxid_alice", "srv_race_1") is True

        # Post-send duplicate echo is also suppressed
        await core.handle_event(
            {
                "id": 11,
                "type": "message.created",
                "data": {
                    "msg_uid": "uid_race_1",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "srv_race_1",
                    "is_sender": True,
                    "sender_name": "Me",
                    "msg_type": "text",
                    "text": "Hello from TG",
                },
            }
        )
        assert len(bot.sent_messages) == 0

        # Genuine mobile-sent message (is_sender=True, NOT in `sent`) MUST forward to TG!
        await core.handle_event(
            {
                "id": 12,
                "type": "message.created",
                "data": {
                    "msg_uid": "uid_mobile_1",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "srv_mobile_99",
                    "is_sender": True,
                    "sender_name": "Me",
                    "msg_type": "text",
                    "text": "Sent from my iPhone",
                },
            }
        )
        assert len(bot.sent_messages) == 1
        assert "Sent from my iPhone" in bot.sent_messages[0]["text"]
        assert "手机端" in bot.sent_messages[0]["text"]
    finally:
        await wechat.close()
        store.close()


async def test_core_outgoing_mentions_and_quote_prefix(tmp_path: Path) -> None:
    captured_payload: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/groups/123@chatroom/members":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "room_id": "123@chatroom",
                    "title": "Dev Group",
                    "members": [
                        {"wxid": "wxid_alice", "nickname": "Alice", "display_name": "Alice Dev"},
                        {"wxid": "wxid_bob", "nickname": "Bob", "display_name": "Bob"},
                    ],
                },
            )
        if req.url.path == "/v1/send/text":
            captured_payload.update(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "thread_id": "123@chatroom", "local_id": 1, "svr_id": "777", "msg_uid": "u777"})
        return httpx.Response(404)

    store = Store(tmp_path / "bridge.db")
    store.link("123@chatroom", -1007777000, "👥 Dev Group")
    store.map_message(-1007777000, "bot", 101, "123@chatroom", "u100", "s100")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())
    core._msg_snippets[(-1007777000, 101)] = ("Alice Dev", "Please check PR")

    try:
        await core.handle_tg_outgoing(
            tg_chat=-1007777000,
            tg_msg_id=102,
            text="Hi @Alice Dev and @Bob check this!",
            reply_to_msg_id=101,
        )
        assert captured_payload["quote_prefix"] == "「Alice Dev：Please check PR」\n- - - - - - - - - - - - - - -\n"
        assert captured_payload["mentions"] == [
            {"wxid": "wxid_alice", "display_name": "Alice Dev"},
            {"wxid": "wxid_bob", "display_name": "Bob"},
        ]
    finally:
        await wechat.close()
        store.close()


async def test_core_revoke_album_and_outbox_retry(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/media/"):
            return httpx.Response(200, headers={"Content-Type": "image/jpeg"}, content=b"\xff\xd8\xff\xd9")
        return httpx.Response(404)

    store = Store(tmp_path / "bridge.db")
    store.link("wxid_alice", -1006666000, "Alice")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path, album_window_sec=0.05), store, wechat, bot, FakeUser())

    try:
        # 1. Transient failure -> enqueues in tg_outbox -> retry succeeds
        bot.fail_next_send = ConnectionError("temporary tg outage")
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "outbox_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "srv_outbox_1",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": "Retry me!",
                },
            }
        )
        assert store.outbox_count() == 1
        assert len(bot.sent_messages) == 0

        delivered = await core.process_outbox_once(now=time.time() + 60.0)
        assert delivered == 1
        assert store.outbox_count() == 0
        assert len(bot.sent_messages) == 1
        orig_tg_id = bot.sent_messages[0]["id"]

        # 2. message.revoked replies to original mapped TG message
        await core.handle_event(
            {
                "id": 2,
                "type": "message.revoked",
                "data": {
                    "thread_id": "wxid_alice",
                    "svr_id": "srv_outbox_1",
                    "local_id": 1,
                    "replace_text": "Alice 撤回了一条消息",
                },
            }
        )
        assert len(bot.sent_messages) == 2
        assert bot.sent_messages[-1]["reply_to"] == orig_tg_id
        assert "撤回" in bot.sent_messages[-1]["text"]

        # 3. Album grouping: 2 rapid images -> single send_file([...]) call
        for idx in (1, 2):
            await core.handle_event(
                {
                    "id": 10 + idx,
                    "type": "message.created",
                    "data": {
                        "msg_uid": f"img_{idx}",
                        "thread_id": "wxid_alice",
                        "svr_id": f"srv_img_{idx}",
                        "is_sender": False,
                        "sender_name": "Alice",
                        "msg_type": "image",
                        "media": {"available": True, "filename": f"p{idx}.jpg"},
                    },
                }
            )
        await asyncio.sleep(0.12)
        assert len(bot.sent_files) == 1
        assert bot.sent_files[0]["is_album"] is True
        assert len(bot.sent_files[0]["file"]) == 2
        assert store.tg_for_wx("wxid_alice", "img_1", None) is not None
        assert store.tg_for_wx("wxid_alice", "img_2", None) is not None
    finally:
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 4. Formatting Tests (49/19 offline HTML, emojis, link cards, quotes)
# ---------------------------------------------------------------------------
async def test_formatting_emojis_quotes_links_and_offline_49_19(tmp_path: Path) -> None:
    assert convert_wechat_emojis("你好[微笑][捂脸]") == "你好🙂🤦"
    assert convert_unicode_to_wechat_emojis("你好🙂") == "你好[微笑]"

    qp = build_wechat_quote_prefix("Bob", "hello\nworld")
    assert qp == "「Bob：hello world」\n- - - - - - - - - - - - - - -\n"
    bq = format_quote_blockquote({"sender_name": "Bob", "text": "<hi>[微笑]"})
    assert "<blockquote><b>Bob</b>: &lt;hi&gt;🙂</blockquote>" in bq

    # Rich link cards + article_cache enrichment
    card_html, btn_label, btn_url = format_link_card(
        {
            "url": "https://mp.weixin.qq.com/s/test123",
            "title": "深度解析 Linux 微信",
            "description": "无需注入的桥接方案",
            "source_name": "技术周刊",
        }
    )
    assert "微信公众号" in (btn_label or "")
    assert btn_url == "https://mp.weixin.qq.com/s/test123"
    assert "技术周刊" in card_html

    bili_html, bili_btn, _ = format_link_card({"url": "https://www.bilibili.com/video/BV1xx", "title": "Demo"})
    assert "哔哩哔哩" in (bili_btn or "") and "Demo" in bili_html

    store = Store(tmp_path / "links.db")
    try:
        mock_http = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    text='<html><head><meta property="og:title" content="Fetched OG Title"><meta property="og:description" content="OG Desc"></head></html>',
                )
            )
        )
        async with mock_http:
            enriched = await enrich_link_metadata("https://example.com/post", store, mock_http)
            assert enriched is not None and enriched["title"] == "Fetched OG Title"
            assert store.get_cached_article("https://example.com/post")["description"] == "OG Desc"
    finally:
        store.close()

    # 49/19 combined chat history: compact summary + standalone offline .html
    ch = {
        "title": "产品讨论记录",
        "desc": "Alice: hi",
        "items": [
            {"sender": "Alice", "time": "10:00", "type": "text", "content": "Hello <script>alert(1)</script> [微笑]"},
            {"sender": "Bob", "time": "10:01", "type": "image", "content": ""},
        ],
    }
    summary = format_chat_history_summary(ch)
    assert "产品讨论记录" in summary and "(2 条)" in summary
    assert "&lt;script&gt;" in summary

    raw_html = render_chat_history_html(ch).decode("utf-8")
    assert "<!doctype html>" in raw_html.lower()
    assert "prefers-color-scheme: dark" in raw_html
    assert "<script>alert(1)</script>" not in raw_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in raw_html
    assert "🙂" in raw_html
    assert chat_history_filename(ch).endswith(".html")


# ---------------------------------------------------------------------------
# 5. Media Pipeline Tests (SILK->Opus, WebM, M4A, WebP->PNG)
# ---------------------------------------------------------------------------
async def test_media_silk_webm_voice_and_sticker() -> None:
    # SILK header stripping
    assert strip_silk_header(b"\x02#!SILK_V3abc") == b"#!SILK_V3abc"
    assert strip_silk_header(b"#!SILK_V3xyz") == b"#!SILK_V3xyz"
    with pytest.raises(MediaConversionError):
        strip_silk_header(b"NOT_SILK_DATA")

    # Mocked pilk + mocked ffmpeg subprocess for silk_to_opus
    fake_pcm = b"\x00\x01" * SILK_SAMPLE_RATE  # 1.0 second of 24kHz 16-bit mono PCM

    class FakePilk:
        @staticmethod
        def decode(in_path: str, out_path: str, rate: int) -> int:
            assert Path(in_path).read_bytes().startswith(SILK_MAGIC)
            assert rate == SILK_SAMPLE_RATE
            Path(out_path).write_bytes(fake_pcm)
            return 1000

    with patch("tg_bridge.media._run_subprocess", new=AsyncMock(return_value=b"OggS_fake_opus")) as mock_sub:
        ogg, dur = await silk_to_opus(b"\x02#!SILK_V3payload", pilk_module=FakePilk)
        assert ogg == b"OggS_fake_opus"
        assert dur == pytest.approx(1.0, abs=0.01)
        assert "libopus" in mock_sub.call_args[0][0]

    # animated_to_webm_sticker: mocked ffmpeg writing a valid small WebM
    gif_frames = [Image.new("RGBA", (32, 32), (20, 120, 220, 255)), Image.new("RGBA", (32, 32), (220, 80, 40, 255))]
    gif_buf = io.BytesIO()
    gif_frames[0].save(gif_buf, format="GIF", save_all=True, append_images=gif_frames[1:], duration=80, loop=0)
    valid_gif_bytes = gif_buf.getvalue()

    async def fake_webm_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        Path(cmd[-1]).write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_webm_sub):
        webm, mime = await animated_to_webm_sticker(valid_gif_bytes)
        assert mime == "video/webm" and webm.startswith(b"\x1a\x45\xdf\xa3")

    # animated_to_webm_sticker fallback to GIF when ffmpeg fails (only for valid decodable GIF; corrupt raises)
    with patch("tg_bridge.media._run_subprocess", side_effect=MediaConversionError("no ffmpeg")):
        fb, mime = await animated_to_webm_sticker(valid_gif_bytes)
        assert mime == "image/gif" and fb == valid_gif_bytes
        with pytest.raises(MediaConversionError):
            await animated_to_webm_sticker(b"GIF89a_fake")

    # tg_voice_to_audio_file (.m4a)
    async def fake_m4a_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        Path(cmd[-1]).write_bytes(b"ftypM4A_fake")
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_m4a_sub):
        m4a_bytes, fname = await tg_voice_to_audio_file(b"OggS_voice", fmt="m4a")
        assert fname == "voice.m4a" and m4a_bytes == b"ftypM4A_fake"

    # tg_sticker_to_png_or_gif (real Pillow WebP -> 2-frame static GIF sticker + GIF passthrough)
    static_out, static_name, static_kind = await tg_sticker_to_png_or_gif(_make_webp_bytes(), "image/webp")
    assert static_name == "sticker.gif" and static_kind == "sticker" and static_out.startswith(b"GIF89a")

    gif_out, gif_name, gif_kind = await tg_sticker_to_png_or_gif(b"GIF89a...", "image/gif")
    assert gif_name == "sticker.gif" and gif_kind == "sticker" and gif_out == b"GIF89a..."


# ---------------------------------------------------------------------------
# 6. Parallel Multi-Connection Transfer Tests (tgtransfer.py)
# ---------------------------------------------------------------------------
async def test_tgtransfer_small_fallback_and_parallel_big_transfer() -> None:
    small_bot = FakeBot()
    small_res = await upload_file_fast(small_bot, b"tiny", file_name="tiny.txt")
    assert small_res == {"uploaded": "tiny.txt", "size": 4}

    # Parallel MTProto sender mock
    uploaded_parts: dict[int, bytes] = {}
    payload = b"0123456789abcdef" * 2048  # 32 KiB

    class FakeSender:
        async def send(self, req: Any) -> Any:
            if isinstance(req, functions.upload.SaveBigFilePartRequest):
                uploaded_parts[req.file_part] = req.bytes
                return True
            if isinstance(req, functions.upload.GetFileRequest):
                return SimpleNamespace(bytes=payload[req.offset : req.offset + req.limit])
            raise AssertionError(f"Unexpected request {req}")

    class ParallelClient:
        session = SimpleNamespace(dc_id=5)
        borrowed = 0
        returned = 0

        async def _borrow_exported_sender(self, dc_id: int) -> FakeSender:
            assert dc_id == 5
            self.borrowed += 1
            return FakeSender()

        async def _return_exported_sender(self, sender: FakeSender) -> None:
            self.returned += 1

    pclient = ParallelClient()
    big = await upload_file_fast(
        pclient,
        payload,
        file_name="big.bin",
        workers=4,
        part_size=8192,
        large_threshold=1024,
    )
    assert isinstance(big, types.InputFileBig)
    assert big.parts == 4 and big.name == "big.bin"
    assert b"".join(uploaded_parts[i] for i in range(4)) == payload
    assert pclient.borrowed == 4 and pclient.returned == 4

    loc = types.InputDocumentFileLocation(id=1, access_hash=2, file_reference=b"", thumb_size="")
    downloaded = await download_file_fast(
        pclient,
        loc,
        file_size=len(payload),
        workers=4,
        part_size=8192,
        large_threshold=1024,
    )
    assert downloaded == payload


# ---------------------------------------------------------------------------
# 7. Inline Numpad Zero-Plaintext Login & WeChat `/login` QR Tests
# ---------------------------------------------------------------------------
async def test_login_numpad_state_machine_and_wechat_qr(tmp_path: Path) -> None:
    bot = FakeBot()
    user = FakeUser()
    user.require_2fa = True
    flow = TelegramLoginFlow(user, bot)

    text, buttons = await flow.start(owner_id=42)
    assert flow.session.stage == "phone" and buttons is not None

    # Enter "+8613800138009", backspace '9', enter '0' -> "+8613800138000"
    for ch in "+8613800138009":
        await flow.handle_callback(f"{NUMPAD_PREFIX}d:{ch}", sender_id=42)
    await flow.handle_callback(f"{NUMPAD_PREFIX}bs", sender_id=42)
    await flow.handle_callback(f"{NUMPAD_PREFIX}d:0", sender_id=42)
    assert flow.session.phone == "+8613800138000"

    # Submit phone -> sends code request & switches to code numpad
    await flow.handle_callback(f"{NUMPAD_PREFIX}ok", sender_id=42)
    assert flow.session.stage == "code"
    assert user.sent_code_phones == ["+8613800138000"]

    # Enter OTP "54321" via buttons (never plaintext!)
    for d in "54321":
        await flow.handle_callback(f"{NUMPAD_PREFIX}d:{d}", sender_id=42)
    await flow.handle_callback(f"{NUMPAD_PREFIX}ok", sender_id=42)
    assert flow.session.stage == "password"

    # Send 2FA password -> deletes user's plaintext password message immediately!
    deleted = False

    async def delete_msg() -> None:
        nonlocal deleted
        deleted = True

    done_text, done_btns = await flow.handle_password_message(
        "secret-2fa-password", sender_id=42, delete_message=delete_msg,
    )
    assert deleted is True
    assert flow.session.stage == "done"
    assert "成功" in done_text and done_btns is None

    # WeChat /login QR push & auth.changed auto-edit
    qr_b64 = base64.b64encode(_make_png_bytes()).decode("ascii")
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={"ok": True, "action": "screenshot_qr", "login_state": "qr_ready", "image_png_b64": qr_b64, "message": "scan me"},
            )
        ),
    )
    store = Store(tmp_path / "login.db")
    store.owner = 42
    wx_flow = WeChatLoginFlow(wechat, bot, store)
    try:
        res = await wx_flow.trigger_login(42)
        assert res["login_state"] == "qr_ready"
        assert len(bot.sent_files) == 1
        assert wx_flow.active_qr_message is not None
        qr_msg_id = bot.sent_files[0]["id"]

        await wx_flow.on_auth_changed({"login_state": "online", "wxid": "wxid_me", "nickname": "Alice"})
        assert wx_flow.active_qr_message is None
        deleted_flat = [mid for _cid, mids in bot.deleted_messages for mid in mids]
        assert qr_msg_id in deleted_flat
        assert "登录成功" in bot.sent_messages[-1]["text"]
        assert store.get("self_wxid") == "wxid_me"
    finally:
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 8. Bot Commands Tests (/start, /help, /login, /screen, /vnc, /status, /search, /mode, /forum, /oaforum, /link, /unlink, /sync)
# ---------------------------------------------------------------------------
async def test_all_bot_commands_and_sync(tmp_path: Path) -> None:
    png = _make_png_bytes()
    qr_b64 = base64.b64encode(png).decode("ascii")

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "login_state": "online",
                    "wxid": "wxid_me",
                    "nickname": "Owner",
                    "db_ready": True,
                    "ui_queue_depth": 1,
                    "vnc_listen": "127.0.0.1:6080",
                    "proxy_mode": "direct",
                    "uptime_sec": 120.5,
                },
            )
        if p == "/v1/auth/screen":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=png)
        if p == "/v1/auth/login":
            return httpx.Response(200, json={"ok": True, "action": "qr", "login_state": "qr_ready", "image_png_b64": qr_b64, "message": "scan"})
        if p == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "contacts": [
                        {"wxid": "wxid_alice", "alias": "alice01", "nickname": "Alice", "remark": "Alice New Remark", "is_group": False, "is_official_account": False},
                        {"wxid": "room1@chatroom", "alias": "", "nickname": "Dev Team", "remark": "", "is_group": True, "is_official_account": False},
                    ],
                },
            )
        if p == "/v1/avatars/wxid_alice":
            return httpx.Response(200, content=png)
        return httpx.Response(404)

    store = Store(tmp_path / "cmds.db")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser())
    cmds = core.commands

    try:
        # /start claims owner
        r_start = await cmds.handle_command(text="/start", chat_id=42, sender_id=42, is_private=True)
        assert store.owner == 42 and "已就绪" in (r_start or "")

        # /help
        r_help = await cmds.handle_command(text="/help", chat_id=42, sender_id=42)
        assert "/screen" in (r_help or "") and "/oaforum" in (r_help or "")

        # /screen
        r_screen = await cmds.handle_command(text="/screen", chat_id=42, sender_id=42)
        assert r_screen == "screen_sent" and len(bot.sent_files) == 1

        # /login
        r_login = await cmds.handle_command(text="/login", chat_id=42, sender_id=42)
        assert r_login == "qr_ready" and len(bot.sent_files) == 2

        # /vnc
        r_vnc = await cmds.handle_command(text="/vnc", chat_id=42, sender_id=42)
        assert "ssh -L 6080:127.0.0.1:6080" in (r_vnc or "")
        assert "http://127.0.0.1:6080/vnc.html" in (r_vnc or "")

        # /status
        r_status = await cmds.handle_command(text="/status", chat_id=42, sender_id=42)
        assert "online" in (r_status or "") and "Owner" in (r_status or "")

        # /search
        r_search = await cmds.handle_command(text="/search alice", chat_id=42, sender_id=42)
        assert "/link wxid_alice" in (r_search or "")

        # /mode
        await cmds.handle_command(text="/mode topics", chat_id=42, sender_id=42)
        assert core.mode == "topics"
        await cmds.handle_command(text="/mode groups", chat_id=42, sender_id=42)
        assert core.mode == "groups"

        # /forum & /oaforum & /oaforum off
        await cmds.handle_command(text="/forum", chat_id=-100101, sender_id=42, is_private=False, is_forum=True)
        assert store.forum_chat == -100101
        await cmds.handle_command(text="/oaforum", chat_id=-100202, sender_id=42, is_private=False, is_forum=True)
        assert store.oa_forum_chat == -100202
        await cmds.handle_command(text="/oaforum off", chat_id=42, sender_id=42)
        assert store.oa_forum_chat is None

        # /link & /sync & /unlink
        await cmds.handle_command(text="/link wxid_alice", chat_id=-100303, sender_id=42, is_private=False)
        assert store.chat_for_thread("wxid_alice") == -100303
        store.update_title("wxid_alice", "Old Name")

        r_sync = await cmds.handle_command(text="/sync", chat_id=42, sender_id=42)
        assert "更新标题数：<code>1</code>" in (r_sync or "")
        assert "更新头像数：<code>1</code>" in (r_sync or "")
        assert store.thread_title("wxid_alice") == "Alice New Remark"
        assert (-100303, 0, "Alice New Remark") in bot.edited_titles

        await cmds.handle_command(text="/unlink", chat_id=-100303, sender_id=42, is_private=False)
        assert store.chat_for_thread("wxid_alice") is None
    finally:
        await wechat.close()
        store.close()


def test_load_config_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        load_config(env={}, dotenv_path=None, toml_path=None)

    cfg = load_config(
        env={
            "TG_API_ID": "999",
            "TG_API_HASH": "abc",
            "TG_BOT_TOKEN": "1:tok",
            "BRIDGE_DATA_DIR": str(tmp_path),
            "BRIDGE_MODE": "topics",
        },
        dotenv_path=None,
        toml_path=None,
    )
    assert cfg.tg_api_id == 999
    assert cfg.bridge_mode == "topics"
    assert cfg.resolved_db_path == tmp_path / "bridge.db"


async def test_core_rich_incoming_types_and_target_mismatch(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/voice_1":
            return httpx.Response(200, headers={"Content-Type": "application/octet-stream"}, content=b"\x02#!SILK_V3abc")
        if req.url.path == "/v1/send/text":
            return httpx.Response(409, json={"ok": False, "error": "target_mismatch", "message": "wrong window"})
        return httpx.Response(404)

    class FakePilk:
        @staticmethod
        def decode(in_path: str, out_path: str, rate: int) -> int:
            Path(out_path).write_bytes(b"\x00\x01" * SILK_SAMPLE_RATE)
            return 1000

    store = Store(tmp_path / "rich.db")
    store.link("wxid_alice", -1004444000, "Alice")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser(), pilk_module=FakePilk)

    try:
        # 1. Incoming voice -> SILK->Opus native voice_note=True
        with patch("tg_bridge.media._run_subprocess", new=AsyncMock(return_value=b"OggS_opus")):
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "voice_1",
                        "thread_id": "wxid_alice",
                        "svr_id": "sv_1",
                        "is_sender": False,
                        "sender_name": "Alice",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 1},
                    },
                }
            )
        assert len(bot.sent_files) == 1
        assert bot.sent_files[0]["voice_note"] is True

        # 2. Incoming 49/19 chat_history -> compact summary caption + standalone offline .html attachment
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "ch_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_2",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "chat_history",
                    "chat_history": {
                        "title": "群聊记录",
                        "desc": "Alice: hi",
                        "items": [{"sender": "Alice", "time": "09:00", "type": "text", "content": "Morning!"}],
                    },
                },
            }
        )
        assert len(bot.sent_files) == 2
        assert bot.sent_files[1]["force_document"] is True
        assert bot.sent_files[1]["file"].name.endswith(".html")
        assert "群聊记录" in bot.sent_files[1]["caption"]
        assert b"Morning!" in bot.sent_files[1]["file"].getvalue()

        # 3. Incoming link card with inline URL button
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "lnk_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_3",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "link",
                    "link": {"url": "https://mp.weixin.qq.com/s/xyz", "title": "Tech Post", "source_name": "Weekly"},
                },
            }
        )
        assert len(bot.sent_messages) == 1
        assert "Tech Post" in bot.sent_messages[0]["text"]
        assert bot.sent_messages[0].get("buttons") is not None

        # 4. Outgoing TargetMismatchError sends clear user-facing abort notice
        res = await core.handle_tg_outgoing(tg_chat=-1004444000, tg_msg_id=888, text="Oops")
        assert res is None
        assert "防发错群" in bot.sent_messages[-1]["text"]
        assert bot.sent_messages[-1]["reply_to"] == 888
    finally:
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 9. Audit Round 1 Regression Tests (CJK staging cleanup, via_bot dedup, user_ready, TOML)
# ---------------------------------------------------------------------------
async def test_client_cjk_filename_staging_and_zero_leak_cleanup(tmp_path: Path) -> None:
    staging_dir = tmp_path / "staging"
    observed_paths: list[Path] = []
    observed_names: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        p = Path(body["file_path"])
        observed_paths.append(p)
        observed_names.append(body["filename"])
        assert p.is_file()
        assert p.name == "季度报表.pdf"
        assert p.parent.parent == staging_dir
        assert p.read_bytes() == b"%PDF-1.7-cjk"
        if body["thread_id"] == "wxid_fail":
            return httpx.Response(500, json={"ok": False, "error": "internal_error", "message": "boom"})
        return httpx.Response(200, json={"ok": True, "thread_id": body["thread_id"], "local_id": 1, "svr_id": "s1", "msg_uid": "u1"})

    client = WeChatdClient(
        base_url="http://wechatd",
        token="tok",
        staging_dir=staging_dir,
        transport=httpx.MockTransport(handler),
    )
    async with client:
        res = await client.send_media("wxid_alice", "file", b"%PDF-1.7-cjk", filename="../dir/季度报表.pdf")
        assert res["svr_id"] == "s1"
        assert observed_names[-1] == "季度报表.pdf"
        # Subdirectory and staged file MUST be cleaned up immediately after return
        assert not observed_paths[-1].exists()
        assert list(staging_dir.iterdir()) == []

        # Also verify zero-leak cleanup on error response
        with pytest.raises(WeChatdError):
            await client.send_media("wxid_fail", "file", b"%PDF-1.7-cjk", filename="季度报表.pdf")
        assert list(staging_dir.iterdir()) == []


async def test_core_via_bot_outgoing_dedup_reply_sender_and_user_ready(tmp_path: Path) -> None:
    sent_texts: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/text":
            body = json.loads(req.content.decode("utf-8"))
            sent_texts.append(body)
            return httpx.Response(
                200,
                json={"ok": True, "thread_id": body["thread_id"], "local_id": len(sent_texts), "svr_id": f"s{len(sent_texts)}", "msg_uid": f"u{len(sent_texts)}"},
            )
        return httpx.Response(404)

    store = Store(tmp_path / "bot_out.db")
    store.owner = 42
    store.forum_chat = -1009000
    store.link_topic("wxid_alice", -1009000, 77, "Alice")

    bot = FakeBot()
    user = FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=False)

    try:
        # Unauthorized connected user client MUST report user_ready == False
        assert user.is_connected() is True
        assert core.user_ready is False

        # Non-owner via_bot message is ignored
        non_owner_ev = SimpleNamespace(
            chat_id=-1009000,
            sender_id=999,
            message=SimpleNamespace(
                id=301,
                sender_id=999,
                raw_text="intruder",
                reply_to=SimpleNamespace(forum_topic=True, reply_to_top_id=77, reply_to_msg_id=77),
            ),
        )
        assert await core.handle_telethon_outgoing_event(non_owner_ev, via_bot=True) is None
        assert len(sent_texts) == 0

        # Owner via_bot message with reply populates reply_sender and forwards once
        replied_msg = SimpleNamespace(
            raw_text="Original hello",
            sender=SimpleNamespace(first_name="Alice", last_name="Chen"),
        )

        async def _get_reply() -> Any:
            return replied_msg

        owner_ev = SimpleNamespace(
            chat_id=-1009000,
            sender_id=42,
            get_reply_message=_get_reply,
            message=SimpleNamespace(
                id=302,
                sender_id=42,
                raw_text="Reply from topic",
                reply_to=SimpleNamespace(forum_topic=True, reply_to_top_id=77, reply_to_msg_id=299),
            ),
        )
        res1 = await core.handle_telethon_outgoing_event(owner_ev, via_bot=True)
        assert res1 is not None and res1["svr_id"] == "s1"
        assert len(sent_texts) == 1
        assert "Alice Chen" in sent_texts[0]["quote_prefix"]
        assert store.wx_entry_for_tg(-1009000, 302, side="bot") == ("wxid_alice", "u1", "s1")

        # Duplicate delivery of the exact same (tg_chat, tg_msg_id) from `user` listener is deduplicated!
        res2 = await core.handle_telethon_outgoing_event(owner_ev, via_bot=False)
        assert res2 is None
        assert len(sent_texts) == 1

        # Once tg_login reaches "done", user_ready becomes True
        core.tg_login.session.stage = "done"
        assert core.user_ready is True
    finally:
        await wechat.close()
        store.close()


def test_load_config_from_config_example_toml(tmp_path: Path) -> None:
    cfg = load_config(
        env={
            "TG_API_ID": "123",
            "TG_API_HASH": "hash",
            "TG_BOT_TOKEN": "1:tok",
        },
        dotenv_path=None,
        toml_path=Path("config.example.toml"),
    )
    assert cfg.wechatd_sock == "/run/wxbridge/wechatd.sock"
    assert cfg.wechatd_token_file == "/run/wxbridge/token"
    assert cfg.wechatd_staging_dir == "/run/wxbridge/staging"
    assert cfg.album_window_sec == pytest.approx(1.2)
    assert cfg.outbox_max_retries == 5
    assert cfg.outbox_base_backoff_sec == pytest.approx(2.0)
    assert cfg.outbox_max_backoff_sec == pytest.approx(60.0)
    assert cfg.outbox_poll_interval_sec == pytest.approx(1.0)
    assert cfg.log_level == "INFO"


def _make_pcm_wav_bytes(duration_sec: float, sample_rate: int = 16000) -> bytes:
    import wave

    buf = io.BytesIO()
    n_frames = int(round(duration_sec * sample_rate))
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x20\x00" * n_frames)
    return buf.getvalue()


def test_pad_and_slice_wav_bytes_short_padding_and_60s_splitting() -> None:
    import wave

    from tg_bridge.media import pad_and_slice_wav_bytes

    # 1. Very short voice (< 1.1s, e.g. 0.4s) -> padded with trailing silence to 1.2s
    short_segs = pad_and_slice_wav_bytes(_make_pcm_wav_bytes(0.4, 16000))
    assert len(short_segs) == 1
    seg_wav, seg_dur = short_segs[0]
    assert seg_dur == pytest.approx(1.2, abs=0.01)
    with wave.open(io.BytesIO(seg_wav), "rb") as wf:
        assert wf.getnframes() == 19200
        raw_pcm = wf.readframes(19200)
        assert raw_pcm[: 6400 * 2] == b"\x20\x00" * 6400
        assert raw_pcm[6400 * 2 :] == b"\x00\x00" * (19200 - 6400)

    # 2. Long voice (95.0s) -> split into [58.0s, 37.0s]
    long_segs = pad_and_slice_wav_bytes(_make_pcm_wav_bytes(95.0, 16000))
    assert len(long_segs) == 2
    assert long_segs[0][1] == pytest.approx(58.0, abs=0.01)
    assert long_segs[1][1] == pytest.approx(37.0, abs=0.01)

    # 3. Boundary tail (< 1.1s tail, e.g. 58.3s) -> [58.0s, 1.2s (padded tail)]
    tail_segs = pad_and_slice_wav_bytes(_make_pcm_wav_bytes(58.3, 16000))
    assert len(tail_segs) == 2
    assert tail_segs[0][1] == pytest.approx(58.0, abs=0.01)
    assert tail_segs[1][1] == pytest.approx(1.2, abs=0.01)


async def test_core_native_voice_multisegment_dedup_overlong_and_501_m4a_fallback(tmp_path: Path) -> None:
    voice_calls: list[dict[str, Any]] = []
    media_calls: list[dict[str, Any]] = []
    mode_501 = {"enabled": False}
    seq = {"n": 700}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/voice":
            if mode_501["enabled"]:
                return httpx.Response(501, json={"ok": False, "error": "voice_unavailable", "message": "no mic btn"})
            body = json.loads(req.content.decode("utf-8"))
            voice_calls.append(body)
            seq["n"] += 1
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "thread_id": body["thread_id"],
                    "local_id": seq["n"],
                    "svr_id": f"vsrv_{seq['n']}",
                    "msg_uid": f"{body['thread_id']}:{seq['n']}",
                },
            )
        if req.url.path == "/v1/send/media":
            body = json.loads(req.content.decode("utf-8"))
            media_calls.append(body)
            seq["n"] += 1
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "thread_id": body["thread_id"],
                    "local_id": seq["n"],
                    "svr_id": f"msrv_{seq['n']}",
                    "msg_uid": f"{body['thread_id']}:{seq['n']}",
                },
            )
        return httpx.Response(404)

    staging_dir = tmp_path / "staging"
    store = Store(tmp_path / "voice_bridge.db")
    store.link("wxid_alice", -100777, "Alice")
    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        staging_dir=staging_dir,
        transport=httpx.MockTransport(handler),
    )
    cfg = _make_config(tmp_path)
    cfg.native_voice_out = True
    cfg.native_voice_max_sec = 120.0
    core = BridgeCore(cfg, store, wechat, bot)

    wav_70s = _make_pcm_wav_bytes(70.0, 16000)

    async def fake_m4a(ogg: bytes, fmt: str = "m4a", **_kw: Any) -> tuple[bytes, str]:
        return b"ftypM4A_fallback", f"voice.{fmt}"

    try:
        # 1. 70s voice (<= 120s) -> splits into 2 WAV segments via /v1/send/voice & records BOTH svr_ids in `sent`!
        with patch("tg_bridge.media._run_subprocess", new=AsyncMock(return_value=wav_70s)):
            res = await core.handle_tg_outgoing(
                tg_chat=-100777,
                tg_msg_id=901,
                media_kind="voice",
                media_bytes=b"OggS_70s",
                voice_duration=70.0,
            )
        assert res is not None
        assert len(voice_calls) == 2
        assert len(media_calls) == 0
        assert store.is_sent("wxid_alice", "vsrv_701") is True
        assert store.is_sent("wxid_alice", "vsrv_702") is True
        assert list(staging_dir.iterdir()) == []

        # 2. Overlong 180s voice (> 120s cap) -> automatically falls back to .m4a file send!
        voice_calls.clear()
        with patch("tg_bridge.core.tg_voice_to_audio_file", side_effect=fake_m4a):
            res_long = await core.handle_tg_outgoing(
                tg_chat=-100777,
                tg_msg_id=902,
                media_kind="voice",
                media_bytes=b"OggS_180s",
                voice_duration=180.0,
            )
        assert res_long is not None
        assert len(voice_calls) == 0
        assert len(media_calls) == 1
        assert media_calls[0]["filename"] == "voice.m4a"
        assert store.is_sent("wxid_alice", "msrv_703") is True

        # 3. 501 voice_unavailable from wechatd -> gracefully falls back to .m4a file send!
        media_calls.clear()
        mode_501["enabled"] = True
        wav_3s = _make_pcm_wav_bytes(3.0, 16000)
        with (
            patch("tg_bridge.media._run_subprocess", new=AsyncMock(return_value=wav_3s)),
            patch("tg_bridge.core.tg_voice_to_audio_file", side_effect=fake_m4a),
        ):
            res_fb = await core.handle_tg_outgoing(
                tg_chat=-100777,
                tg_msg_id=903,
                media_kind="voice",
                media_bytes=b"OggS_3s",
                voice_duration=3.0,
            )
        assert res_fb is not None
        assert len(media_calls) == 1
        assert store.is_sent("wxid_alice", "msrv_704") is True
    finally:
        await wechat.close()
        store.close()


async def test_manual_payment_claim_buttons_group_suppression_and_mobile_prompt_fallback(tmp_path: Path) -> None:
    claim_calls: list[dict[str, Any]] = []
    next_claim_resp: dict[str, Any] = {
        "ok": True,
        "status": "claimed",
        "confirmed": True,
        "summary": "[转账已收款] ￥88.00",
    }

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/pay/claim":
            body = json.loads(req.content.decode("utf-8"))
            claim_calls.append(body)
            return httpx.Response(200, json=next_claim_resp)
        return httpx.Response(404)

    store = Store(tmp_path / "pay_bridge.db")
    store.owner = 42
    store.link("wxid_alice", -100501, "Alice")
    store.link("room1@chatroom", -100502, "👥 群聊")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot)

    try:
        # 1. 1v1 pending transfer -> HAS inline claim button!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:10",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "50010",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "transfer",
                    "text": "[转账] ￥88.00 - 午餐",
                    "payment": {
                        "kind": "transfer",
                        "paysubtype": 1,
                        "feedesc": "￥88.00",
                        "memo": "午餐",
                        "claimable": True,
                    },
                },
            }
        )
        tr_msg = bot.sent_messages[-1]
        assert tr_msg.get("buttons") is not None
        tr_btn = tr_msg["buttons"][0][0]
        cb_data_tr = (getattr(tr_btn, "data", None) or tr_btn.type.data).decode("utf-8")
        assert cb_data_tr.startswith("wxpay:")

        # 2. 1v1 already-accepted transfer receipt (paysubtype=3, claimable=False) -> NO button!
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:11",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "50011",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "transfer",
                    "text": "[转账已收款] ￥88.00",
                    "payment": {"kind": "transfer", "paysubtype": 3, "feedesc": "￥88.00", "claimable": False},
                },
            }
        )
        assert bot.sent_messages[-1].get("buttons") is None

        # 3. Group red packet -> NO button + clear mobile-only note!
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "room1@chatroom:12",
                    "thread_id": "room1@chatroom",
                    "is_group": True,
                    "svr_id": "50012",
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "red_packet",
                    "text": "[红包] 群发红包",
                    "payment": {"kind": "red_packet", "title": "群发红包", "claimable": False},
                },
            }
        )
        grp_rp_msg = bot.sent_messages[-1]
        assert grp_rp_msg.get("buttons") is None
        assert "手机" in grp_rp_msg["text"]

        # 4. Non-owner clicking button is rejected with zero wechatd calls
        denied = await core.handle_pay_callback(
            cb_data_tr,
            sender_id=999,
            chat_id=-100501,
            msg_id=tr_msg["id"],
        )
        assert "无权" in denied["toast"]
        assert len(claim_calls) == 0

        # 5. Owner clicking transfer button -> claims in wechatd & edits TG card removing button!
        ok_res = await core.handle_pay_callback(
            cb_data_tr,
            sender_id=42,
            chat_id=-100501,
            msg_id=tr_msg["id"],
        )
        assert ok_res["status"] == "claimed"
        assert len(claim_calls) == 1 and claim_calls[0]["kind"] == "transfer"
        assert len(bot.edited_messages) == 1
        assert "✅" in bot.edited_messages[-1]["text"]
        assert bot.edited_messages[-1].get("buttons") is None

        # 6. 1v1 red packet where Linux WeChat returns unsupported_on_desktop -> prompts "请在手机上查看" with ZERO screenshot sent!
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:15",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "50015",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "red_packet",
                    "text": "[红包] 恭喜发财",
                    "payment": {"kind": "red_packet", "title": "恭喜发财", "claimable": True},
                },
            }
        )
        rp_msg = bot.sent_messages[-1]
        rp_btn = rp_msg["buttons"][0][0]
        cb_data_rp = (getattr(rp_btn, "data", None) or rp_btn.type.data).decode("utf-8")
        next_claim_resp = {
            "ok": True,
            "status": "unsupported_on_desktop",
            "confirmed": False,
            "message": "请在手机上查看",
        }
        fb_res = await core.handle_pay_callback(
            cb_data_rp,
            sender_id=42,
            chat_id=-100501,
            msg_id=rp_msg["id"],
        )
        assert fb_res["status"] == "unsupported_on_desktop"
        assert len(bot.sent_files) == 0
        assert "请在手机上查看" in fb_res["toast"]
        assert fb_res.get("alert") is True
        assert "请在手机上查看" in bot.edited_messages[-1]["text"]
        assert bot.edited_messages[-1].get("buttons") is None
    finally:
        await wechat.close()
        store.close()


async def test_recall_command_and_tg_delete_auto_revoke_parity(tmp_path: Path) -> None:
    revoke_calls: list[dict[str, Any]] = []
    next_revoke_status = 200
    next_revoke_body: dict[str, Any] = {"ok": True, "revoked": True, "local_id": 20, "svr_id": "60020"}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/revoke":
            body = json.loads(req.content.decode("utf-8"))
            revoke_calls.append(body)
            return httpx.Response(next_revoke_status, json=next_revoke_body)
        return httpx.Response(404)

    store = Store(tmp_path / "recall_bridge.db")
    store.owner = 42
    tg_chat = -1007000000001
    store.link("wxid_alice", tg_chat, "Alice")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    cfg = _make_config(tmp_path)
    cfg.recall_notice_ttl_sec = 0.01
    core = BridgeCore(cfg, store, wechat, bot)
    assert cfg.auto_revoke_on_delete is True

    try:
        # 1. /recall without replying -> prompts user to reply to target message
        await core.handle_recall_command(tg_chat=tg_chat, cmd_msg_id=901, reply_to_msg_id=None)
        assert "请回复你要撤回的那条消息" in bot.sent_messages[-1]["text"]
        assert len(revoke_calls) == 0

        # 2. /recall replying to an unmapped message -> reports missing mapping
        await core.handle_recall_command(tg_chat=tg_chat, cmd_msg_id=902, reply_to_msg_id=888)
        assert "找不到这条消息对应的微信记录" in bot.sent_messages[-1]["text"]

        # 3. Incoming message from Alice (is_sender=False) -> deleting in TG MUST NOT recall on WeChat!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:19",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "60019",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": "Alice incoming message",
                },
            }
        )
        alice_tg_id = bot.sent_messages[-1]["id"]
        await core.handle_tg_delete([alice_tg_id], chat_id=tg_chat)
        assert len(revoke_calls) == 0

        # 4. Mobile-WeChat-sent self message (is_sender=True) synced to TG -> /recall recalls it on WeChat,
        #    deletes recalled TG msg + /recall cmd msg, posts auto-expiring "↩️ 已从微信撤回", AND suppresses SSE echo!
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:20",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "60020",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": "手机端微信发错的消息",
                },
            }
        )
        self_mobile_tg_id = bot.sent_messages[-1]["id"]

        await core.handle_recall_command(tg_chat=tg_chat, cmd_msg_id=903, reply_to_msg_id=self_mobile_tg_id)
        assert len(revoke_calls) == 1
        assert revoke_calls[0]["thread_id"] == "wxid_alice"
        assert revoke_calls[0]["svr_id"] == "60020"

        notice_msg = bot.sent_messages[-1]
        assert "↩️ 已从微信撤回" in notice_msg["text"]
        await asyncio.sleep(0.05)  # allow auto-delete notice TTL (0.01s) to fire
        flat_deleted = [mid for _cid, mids in bot.deleted_messages for mid in mids]
        assert self_mobile_tg_id in flat_deleted
        assert 903 in flat_deleted
        assert notice_msg["id"] in flat_deleted

        # SSE echo of `message.revoked` for 60020 must be suppressed (no second "已在微信中撤回" message)
        sent_before_echo = len(bot.sent_messages)
        await core.handle_event(
            {
                "id": 3,
                "type": "message.revoked",
                "data": {"thread_id": "wxid_alice", "svr_id": "60020", "replace_text": "你撤回了一条消息"},
            }
        )
        assert len(bot.sent_messages) == sent_before_echo

        # 5. Bulk delete in Telegram (Clear History / multi-select >= 2 IDs) -> NEVER recalls on WeChat!
        store.add_sent("wxid_alice", "60021")
        store.map_message(tg_chat, "user", 910, "wxid_alice", "wxid_alice:21", "60021")
        store.add_sent("wxid_alice", "60022")
        store.map_message(tg_chat, "user", 911, "wxid_alice", "wxid_alice:22", "60022")
        await core.handle_tg_delete([910, 911], chat_id=tg_chat)
        assert len(revoke_calls) == 1

        # 6. Deleting a single self-sent message in Telegram -> auto-recalls on WeChat!
        next_revoke_body = {"ok": True, "revoked": True, "local_id": 21, "svr_id": "60021"}
        await core.handle_tg_delete([910], chat_id=tg_chat)
        assert len(revoke_calls) == 2
        assert revoke_calls[-1]["svr_id"] == "60021"
        assert "↩️ 已从微信撤回" in bot.sent_messages[-1]["text"]
        await asyncio.sleep(0.05)

        # 7. Deleting an expired self-sent message in Telegram -> warns "(仅从 Telegram 删除)"
        next_revoke_status = 400
        next_revoke_body = {"ok": False, "error": "recall_window_expired", "message": "expired"}
        await core.handle_tg_delete([911], chat_id=tg_chat)
        assert len(revoke_calls) == 3
        assert "仅从 Telegram 删除" in bot.sent_messages[-1]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 10. Category A High-Frequency UX Parity Tests
# ---------------------------------------------------------------------------
def test_full_emojis_slash_pua_clusters_and_zero_dep_pinyin() -> None:
    from tg_bridge.emojis import split_emoji_clusters
    from tg_bridge.pinyin import char_pinyin_initial, pinyin_initials, search_contacts_ranked
    from tg_bridge.sticker_packs import parse_addsticker_args

    # Traditional, English, legacy slash codes, and SoftBank PUA
    assert convert_wechat_emojis("[發呆][Facepalm][Respect]") == "😳🤦😎"
    assert convert_wechat_emojis("你好/::)送你/:rose！") == "你好🙂送你🌹！"
    # Slash codes inside URLs or paths MUST NOT be corrupted
    assert convert_wechat_emojis("https://example.com/:ok/test/:rose") == "https://example.com/:ok/test/:rose"
    assert convert_wechat_emojis("PUA \ue00e \ue032") == "PUA 👍 🌹"

    # Reverse Unicode -> WeChat bracket codes (including skin-tone & gendered ZWJ, skipping URLs)
    assert convert_unicode_to_wechat_emojis("👍🏻 🤦‍♂️ https://example.com/🙂") == "[强] [捂脸] https://example.com/🙂"

    # Pure emoji cluster parser & /addsticker argument parsing
    assert split_emoji_clusters("😂👍🏻🇨🇳") == ["😂", "👍🏻", "🇨🇳"]
    assert split_emoji_clusters("not_emoji 😂") is None
    assert parse_addsticker_args("") == (None, None)
    assert parse_addsticker_args("😂") == (None, "😂")
    assert parse_addsticker_args("日常搞笑") == ("日常搞笑", None)
    assert parse_addsticker_args("日常搞笑 😂🔥") == ("日常搞笑", "😂🔥")

    # Zero-dependency GB2312 + polyphonic surname Pinyin initials
    assert char_pinyin_initial("安") == "A"
    assert char_pinyin_initial("曾") == "Z"
    assert char_pinyin_initial("单") == "S"
    assert char_pinyin_initial("解") == "X"
    assert char_pinyin_initial("梓") == "Z"
    assert pinyin_initials("张三") == "zs"
    assert pinyin_initials("曾小贤") == "zxx"

    contacts = [
        {"wxid": "wxid_1", "nickname": "李四", "remark": ""},
        {"wxid": "wxid_2", "nickname": "张三丰", "remark": "张三"},
        {"wxid": "wxid_3", "nickname": "曾小贤", "remark": ""},
    ]
    ranked = search_contacts_ranked(contacts, "zs")
    assert [c["wxid"] for c in ranked] == ["wxid_2"]
    ranked_poly = search_contacts_ranked(contacts, "zxx")
    assert [c["wxid"] for c in ranked_poly] == ["wxid_3"]


async def test_pairing_guard_lockout_and_telegram_qr_login(tmp_path: Path) -> None:
    store = Store(tmp_path / "pair.db")
    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": True})))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, FakeUser(), user_authorized=False)

    try:
        code = core.start_pairing(bot_username="wxbridge_test_bot")
        assert len(code) == 8 and core.pairing.active is True

        # Unpaired /start does NOT claim owner when pairing guard is armed!
        r_unpaired = await core.commands.handle_command(text="/start", chat_id=99, sender_id=99, is_private=True)
        assert store.owner is None
        assert "尚未完成安全配对" in (r_unpaired or "")

        # Wrong pairing code increments failure counter; 10 failures lock out!
        core.pairing.max_failures = 3
        await core.commands.handle_command(text="/login deadbeef", chat_id=99, sender_id=99, is_private=True)
        await core.commands.handle_command(text="/login bad00000", chat_id=99, sender_id=99, is_private=True)
        r_lock = await core.commands.handle_command(text="/login wrong111", chat_id=99, sender_id=99, is_private=True)
        assert core.pairing.locked is True
        assert "已锁定" in (r_lock or "")
        # Even the right code is rejected once locked
        await core.commands.handle_command(text=f"/login {code}", chat_id=42, sender_id=42, is_private=True)
        assert store.owner is None

        # Re-arm fresh pairing code and verify valid /login <code> claims owner
        code2 = core.start_pairing(bot_username="wxbridge_test_bot")
        r_ok = await core.commands.handle_command(text=f"/login {code2}", chat_id=42, sender_id=42, is_private=True)
        assert store.owner == 42
        assert core.pairing.active is False
        assert "配对验证通过" in (r_ok or "")

        # Telegram QR login flow: initial timeout -> recreate() -> success + deletes QR message + sets user_ready!
        class FakeQrLogin:
            def __init__(self) -> None:
                self.url = "tg://login?token=first_qr_token"
                self.calls = 0

            async def wait(self, timeout: float = 30.0) -> Any:
                self.calls += 1
                if self.calls == 1:
                    raise TimeoutError("qr expired once")
                return SimpleNamespace(id=42)

            async def recreate(self) -> None:
                self.url = "tg://login?token=refreshed_qr_token"

        qr_obj = FakeQrLogin()
        core.user.qr_login = AsyncMock(return_value=qr_obj)  # type: ignore[attr-defined]
        assert core.user_ready is False

        await core.commands.handle_command(text="/login tg qr", chat_id=42, sender_id=42, is_private=True)
        await asyncio.sleep(0.08)
        assert qr_obj.calls == 2
        assert core.tg_login.session.stage == "done"
        assert core.user_ready is True
        # Both initial and refreshed QR image messages should have been cleaned up
        deleted_flat = [mid for _cid, mids in bot.deleted_messages for mid in mids]
        assert len(deleted_flat) >= 2
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_basic_group_creation_supergroup_migration_topic_self_heal_and_bot_menus(tmp_path: Path) -> None:
    from telethon.errors import RPCError

    store = Store(tmp_path / "mig.db")

    # Callable Telethon-style FakeBot & FakeUser without custom test shortcut to test real MTProto requests!
    bot_requests: list[Any] = []

    class TelethonBot(FakeBot):
        async def __call__(self, req: Any) -> Any:
            bot_requests.append(req)
            return True

    class TelethonUser:
        def __init__(self) -> None:
            self.requests: list[Any] = []

        def is_connected(self) -> bool:
            return True

        async def get_input_entity(self, peer: Any) -> Any:
            return SimpleNamespace(peer=peer)

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            if isinstance(req, functions.messages.CreateChatRequest):
                # Emulate Telethon 1.40 messages.InvitedUsers(updates=Updates(chats=[Chat(id=501)]))
                chat = SimpleNamespace(id=501, title=req.title)
                return SimpleNamespace(updates=SimpleNamespace(chats=[chat]), missing_invitees=[])
            return True

    t_bot = TelethonBot()
    t_user = TelethonUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, t_bot, t_user)

    try:
        # 1. Scoped Bot Command Menu auto-registration
        assert await core.register_bot_commands() is True
        scopes = [type(r.scope) for r in bot_requests if isinstance(r, functions.bots.SetBotCommandsRequest)]
        assert types.BotCommandScopeUsers in scopes
        assert types.BotCommandScopeChats in scopes

        # 2. Basic Group creation via CreateChatRequest -> negative Basic Group ID (-501) + EditChatAdminRequest
        chat_id, topic_id = await core.resolve_target("wxid_dave", is_group=False, fallback_name="Dave")
        assert chat_id == -501 and topic_id == 0
        assert any(isinstance(r, functions.messages.CreateChatRequest) for r in t_user.requests)
        assert any(isinstance(r, functions.messages.EditChatAdminRequest) for r in t_user.requests)

        store.map_message(-501, "bot", 11, "wxid_dave", "m11", "s11")
        core._msg_snippets[(-501, 11)] = ("Dave", "Before upgrade")

        # 3. Seamless Supergroup upgrade migration via MessageActionChatMigrateTo
        mig_ev = SimpleNamespace(
            chat_id=-501,
            sender_id=42,
            message=SimpleNamespace(
                id=12,
                action=types.MessageActionChatMigrateTo(channel_id=987654),
            ),
        )
        await core.handle_telethon_outgoing_event(mig_ev)
        assert store.chat_for_thread("wxid_dave") == -100987654
        assert store.tg_for_wx("wxid_dave", "m11", "s11") == (-100987654, 11)
        assert core._msg_snippets[(-100987654, 11)] == ("Dave", "Before upgrade")

        # 4. Deleted Forum Topic self-healing on TOPIC_DELETED
        store.set_mode("topics")
        store.forum_chat = -100777000
        store.link_topic("wxid_eve", -100777000, 55, "Eve")

        t_bot.fail_next_send = RPCError(request=None, message="TOPIC_DELETED", code=400)
        await core.handle_event(
            {
                "id": 20,
                "type": "message.created",
                "data": {
                    "msg_uid": "eve_1",
                    "thread_id": "wxid_eve",
                    "svr_id": "sv_eve_1",
                    "is_sender": False,
                    "sender_name": "Eve",
                    "msg_type": "text",
                    "text": "Topic recreated automatically!",
                },
            }
        )
        assert len(t_bot.created_topics) == 1
        new_topic_id = t_bot.created_topics[0]["topic_id"]
        assert new_topic_id != 55
        assert store.topic_for_thread("wxid_eve") == (-100777000, new_topic_id)
        assert t_bot.sent_messages[-1]["reply_to"] == new_topic_id
        assert "Topic recreated automatically!" in t_bot.sent_messages[-1]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_chat_ux_notes_silent_mentions_venue_oacover_and_send_as_file(tmp_path: Path) -> None:
    png_bytes = _make_png_bytes((200, 60, 60))
    sent_to_wechat: list[dict[str, Any]] = []

    def wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/text":
            body = json.loads(req.content.decode("utf-8"))
            sent_to_wechat.append({"endpoint": "text", **body})
            return httpx.Response(200, json={"ok": True, "thread_id": body["thread_id"], "svr_id": "s_txt", "msg_uid": "u_txt"})
        if req.url.path == "/v1/send/media":
            body = json.loads(req.content.decode("utf-8"))
            sent_to_wechat.append({"endpoint": "media", **body})
            return httpx.Response(200, json={"ok": True, "thread_id": body["thread_id"], "svr_id": "s_med", "msg_uid": "u_med"})
        return httpx.Response(404)

    def cover_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/cover.png":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=png_bytes)
        return httpx.Response(404)

    store = Store(tmp_path / "ux.db")
    store.set("self_wxid", "wxid_me")
    store.link("room9@chatroom", -1006001, "👥 Team")
    store.link("gh_tech", -1006002, "Tech OA")

    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        staging_dir=tmp_path / "staging",
        transport=httpx.MockTransport(wx_handler),
    )
    cover_http = httpx.AsyncClient(transport=httpx.MockTransport(cover_handler))
    cfg = _make_config(tmp_path)
    cfg.emoji_to_wechat = False
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), link_http_client=cover_http)

    try:
        # 1. `//` internal note MUST stay strictly in Telegram and never hit wechatd
        res_note = await core.handle_tg_outgoing(tg_chat=-1006001, tg_msg_id=1, text="  // 仅内部讨论，别发到微信")
        assert res_note is None
        assert len(sent_to_wechat) == 0

        # 2. `skip_threads` (`weixin`) is silently ignored
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {"msg_uid": "sys1", "thread_id": "weixin", "svr_id": "1", "msg_type": "text", "text": "Welcome"},
            }
        )
        assert len(bot.sent_messages) == 0

        # 3. Mobile self-sent message sets `silent=True`; group `@me` message renders `🔔@我` and is NOT silent!
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "mob1",
                    "thread_id": "room9@chatroom",
                    "is_group": True,
                    "svr_id": "2",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": "我在手机上回了一句",
                },
            }
        )
        assert bot.sent_messages[-1].get("silent") is True

        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "at1",
                    "thread_id": "room9@chatroom",
                    "is_group": True,
                    "svr_id": "3",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": "@Owner 请看下发布单",
                    "mentions": ["wxid_me"],
                },
            }
        )
        assert "🔔@我 · Alice" in bot.sent_messages[-1]["text"]
        assert not bot.sent_messages[-1].get("silent")

        # 4. Location with POI renders native InputMediaVenue; bare coords fall back to InputMediaGeoPoint
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "loc_venue",
                    "thread_id": "room9@chatroom",
                    "is_group": True,
                    "svr_id": "4",
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "location",
                    "location": {"lat": 31.2304, "lng": 121.4737, "poi_name": "外滩", "label": "上海市黄浦区中山东一路"},
                },
            }
        )
        sent_venue = bot.sent_files[-1]["file"]
        assert isinstance(sent_venue, types.InputMediaVenue)
        assert sent_venue.title == "Bob: 外滩"
        assert sent_venue.address == "上海市黄浦区中山东一路"

        await core.handle_event(
            {
                "id": 5,
                "type": "message.created",
                "data": {
                    "msg_uid": "loc_bare",
                    "thread_id": "room9@chatroom",
                    "is_group": True,
                    "svr_id": "5",
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "location",
                    "location": {"lat": 31.2304, "lng": 121.4737},
                },
            }
        )
        assert isinstance(bot.sent_files[-1]["file"], types.InputMediaGeoPoint)

        # 5. Official Account push with raw cover photo -> photo + caption + inline URL button
        await core.handle_event(
            {
                "id": 6,
                "type": "message.created",
                "data": {
                    "msg_uid": "oa_1",
                    "thread_id": "gh_tech",
                    "svr_id": "6",
                    "is_sender": False,
                    "sender_name": "Tech OA",
                    "msg_type": "link",
                    "link": {
                        "url": "https://mp.weixin.qq.com/s/oa1",
                        "title": "深度长文发布",
                        "description": "封面图直出测试",
                        "source_name": "Tech OA",
                        "thumb_url": "http://cdn.test/cover.png",
                    },
                },
            }
        )
        oa_file_msg = bot.sent_files[-1]
        assert oa_file_msg["file"].name == "cover.png"
        assert "深度长文发布" in oa_file_msg["caption"]
        assert oa_file_msg.get("buttons") is not None

        # 6. Telegram "Send as File" static PNG document -> promoted to WeChat original `image`!
        await core.handle_tg_outgoing(
            tg_chat=-1006001,
            tg_msg_id=50,
            text="原图直达 🙂",
            media_kind="document",
            media_bytes=png_bytes,
            media_filename="lossless.png",
            media_mime="image/png",
        )
        assert sent_to_wechat[-1]["kind"] == "image"
        # emoji_to_wechat is False by default, so 🙂 stays Unicode 🙂
        assert sent_to_wechat[-1]["caption"] == "原图直达 🙂"
    finally:
        await cover_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()


async def test_interactive_commands_find_open_chats_wx_members_rename_avatar_and_link_picker(tmp_path: Path) -> None:
    png = _make_png_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "contacts": [
                        {"wxid": "wxid_zs", "alias": "zhangsan88", "nickname": "张三丰", "remark": "张三", "is_group": False, "is_official_account": False},
                        {"wxid": "wxid_zxx", "alias": "zengxx", "nickname": "曾小贤", "remark": "", "is_group": False, "is_official_account": False},
                        {"wxid": "dev@chatroom", "alias": "", "nickname": "研发项目群", "remark": "", "is_group": True, "is_official_account": False},
                    ],
                },
            )
        if p == "/v1/groups/dev@chatroom/members":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "room_id": "dev@chatroom",
                    "members": [
                        {"wxid": "wxid_zs", "nickname": "张三丰", "display_name": "后端张三"},
                        {"wxid": "wxid_zxx", "nickname": "曾小贤", "display_name": "产品小贤"},
                    ],
                },
            )
        if p.startswith("/v1/avatars/"):
            return httpx.Response(200, content=png)
        return httpx.Response(404)

    store = Store(tmp_path / "nav.db")
    store.owner = 42
    bot = FakeBot()
    user = FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, bot, user)
    cmds = core.commands

    try:
        # 1. /find with pinyin initials (`zs` -> `张三`) returns inline open button
        r_find = await cmds.handle_command(text="/find zs", chat_id=42, sender_id=42, is_private=True)
        assert "张三" in (r_find or "")
        find_btns = bot.sent_messages[-1].get("buttons")
        assert find_btns is not None
        open_cb = (getattr(find_btns[0][0], "data", None) or find_btns[0][0].type.data).decode("utf-8")
        assert open_cb.startswith("wxui:")

        # Clicking the inline open button creates the bridge group for wxid_zs!
        cb_res = await cmds.handle_ui_callback(open_cb, sender_id=42, chat_id=42, msg_id=bot.sent_messages[-1]["id"])
        assert cb_res["status"] == "opened"
        zs_chat = store.chat_for_thread("wxid_zs")
        assert zs_chat is not None

        # 2. /open by polyphonic pinyin initials (`zxx` -> `曾小贤`) directly opens/creates group
        r_open = await cmds.handle_command(text="/open zxx", chat_id=42, sender_id=42, is_private=True)
        assert "曾小贤" in (r_open or "")
        assert store.chat_for_thread("wxid_zxx") is not None

        # 3. /chats lists bound sessions with t.me/c/... jump links
        r_chats = await cmds.handle_command(text="/chats", chat_id=42, sender_id=42, is_private=True)
        assert "张三" in (r_chats or "") and "曾小贤" in (r_chats or "")
        assert "https://t.me/c/" in (r_chats or "")

        # 4. Interactive `/link` picker in an unbound group -> tap candidate button to bind `dev@chatroom`!
        target_grp = -100303030
        await cmds.handle_command(text="/link yf", chat_id=target_grp, sender_id=42, is_private=False)
        picker_msg = bot.sent_messages[-1]
        picker_btns = picker_msg.get("buttons")
        assert picker_btns is not None
        link_cb = (getattr(picker_btns[0][0], "data", None) or picker_btns[0][0].type.data).decode("utf-8")
        link_res = await cmds.handle_ui_callback(link_cb, sender_id=42, chat_id=target_grp, msg_id=picker_msg["id"])
        assert link_res["status"] == "linked"
        assert store.chat_for_thread("dev@chatroom") == target_grp

        # 5. /wx, /members (with pinyin filter), /rename, and /avatar inside the bound group
        r_wx = await cmds.handle_command(text="/wx", chat_id=target_grp, sender_id=42, is_private=False)
        assert "微信群聊" in (r_wx or "") and "dev@chatroom" in (r_wx or "")

        r_mem = await cmds.handle_command(text="/members hdzs", chat_id=target_grp, sender_id=42, is_private=False)
        assert "<code>@后端张三</code>" in (r_mem or "")
        assert "产品小贤" not in (r_mem or "")

        r_ren = await cmds.handle_command(text="/rename", chat_id=target_grp, sender_id=42, is_private=False)
        assert "👥 研发项目群" in (r_ren or "")

        photos_before = len(bot.updated_photos)
        r_ava = await cmds.handle_command(text="/avatar", chat_id=target_grp, sender_id=42, is_private=False)
        assert "已同步最新微信头像" in (r_ava or "")
        assert len(bot.updated_photos) == photos_before + 1
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_sticker_pack_manual_addsticker_volume_rollover_and_auto_collect(tmp_path: Path) -> None:
    from tg_bridge.sticker_packs import StickerPackManager

    sticker_img_1 = _make_png_bytes((10, 120, 240))
    sticker_img_2 = _make_png_bytes((240, 100, 20))
    sticker_img_3 = _make_png_bytes((60, 220, 80))

    api_calls: list[str] = []
    created_sets: dict[str, int] = {}
    flood_auto = {"enabled": False}

    def bot_api_handler(req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1]
        api_calls.append(method)
        if flood_auto["enabled"] and method in ("createNewStickerSet", "addStickerToSet"):
            return httpx.Response(
                429,
                json={"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 30", "parameters": {"retry_after": 30}},
            )
        if method == "createNewStickerSet":
            # Verify normalized static WebP payload (512px max dimension) was uploaded
            assert b"RIFF" in req.content and b"WEBP" in req.content
            created_sets[f"set_{len(created_sets) + 1}"] = 1
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "addStickerToSet":
            return httpx.Response(200, json={"ok": True, "result": True})
        if method == "getStickerSet":
            body = json.loads(req.content.decode("utf-8"))
            sname = body["name"]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "name": sname,
                        "stickers": [{"file_id": f"fid_{len(api_calls)}", "file_unique_id": f"uid_{len(api_calls)}"}],
                    },
                },
            )
        return httpx.Response(404)

    def wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/stk_1":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=sticker_img_1)
        if req.url.path == "/v1/media/stk_2":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=sticker_img_2)
        if req.url.path == "/v1/media/stk_3":
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=sticker_img_3)
        return httpx.Response(404)

    store = Store(tmp_path / "stickers.db")
    store.owner = 42
    store.link("wxid_alice", -100701, "Alice")
    store.link("room1@chatroom", -100702, "👥 群")

    bot = FakeBot()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wx_handler))
    sp_http = httpx.AsyncClient(transport=httpx.MockTransport(bot_api_handler))
    # Cap at 2 items per pack to test automatic volume #2 rollover cleanly!
    sp_mgr = StickerPackManager(store, bot_token="123:TOK", http_client=sp_http, max_items_per_pack=2)
    cfg = _make_config(tmp_path)
    cfg.sticker_pack_auto = "direct"
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), sticker_pack_manager=sp_mgr)

    try:
        # 1. Incoming direct-chat sticker with `sticker_pack_auto = "direct"` -> auto-creates wx_auto_1 pack!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "stk_1",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "901",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "sticker",
                },
            }
        )
        first_tg_sticker_id = bot.sent_files[-1]["id"]
        await core.wait_background_tasks()
        packs = store.list_sticker_packs()
        assert len(packs) == 1
        assert packs[0]["kind"] == "auto" and packs[0]["count"] == 1
        assert packs[0]["short_name"].startswith("wx_auto_1_by_wxbridge_test_bot")

        # 2. Group sticker under `sticker_pack_auto = "direct"` is NOT auto-collected
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "stk_2",
                    "thread_id": "room1@chatroom",
                    "is_group": True,
                    "svr_id": "902",
                    "is_sender": False,
                    "sender_name": "Bob",
                    "msg_type": "sticker",
                },
            }
        )
        second_tg_sticker_id = bot.sent_files[-1]["id"]
        await core.wait_background_tasks()
        assert store.list_sticker_packs()[0]["count"] == 1

        # 3. Manual `/addsticker 精选 😂` on stk_1 -> creates manual pack + returns inline URL button!
        await core.commands.handle_command(
            text="/addsticker 精选 😂",
            chat_id=-100701,
            sender_id=42,
            is_private=False,
            cmd_msg_id=500,
            reply_to_msg_id=first_tg_sticker_id,
        )
        reply_1 = bot.sent_messages[-1]
        assert "已收藏到贴纸包 <b>精选</b>" in reply_1["text"]
        assert reply_1.get("buttons") is not None

        # Repeat `/addsticker 精选 😂` on same sticker -> deduplicated without extra Bot API write!
        calls_before_dup = len(api_calls)
        await core.commands.handle_command(
            text="/addsticker 精选 😂",
            chat_id=-100701,
            sender_id=42,
            is_private=False,
            cmd_msg_id=501,
            reply_to_msg_id=first_tg_sticker_id,
        )
        assert "已在贴纸包" in bot.sent_messages[-1]["text"]
        assert len(api_calls) == calls_before_dup

        # Add 2nd sticker (fills pack to max_items_per_pack=2) and 3rd sticker -> rolls over to `精选 #2`!
        await core.commands.handle_command(
            text="/addsticker 精选 🔥",
            chat_id=-100702,
            sender_id=42,
            is_private=False,
            cmd_msg_id=502,
            reply_to_msg_id=second_tg_sticker_id,
        )
        await core.commands.handle_command(
            text="/addsticker 精选 🤩",
            chat_id=42,
            sender_id=42,
            is_private=True,
            cmd_msg_id=503,
            reply_to_msg_id=999,
            reply_media_bytes=sticker_img_3,
            reply_media_mime="image/png",
        )
        assert "精选 #2" in bot.sent_messages[-1]["text"]

        # 4. Auto-collect gracefully skips HTTP 429 FloodWait without failing incoming sticker delivery!
        flood_auto["enabled"] = True
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "stk_3",
                    "thread_id": "wxid_alice",
                    "is_group": False,
                    "svr_id": "903",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "sticker",
                },
            }
        )
        assert len(bot.sent_files) == 3
        await core.wait_background_tasks()
    finally:
        await sp_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 14. Category A Visual Enhancements: Pillow Cards, Social Prefetch & Reader
# ---------------------------------------------------------------------------
def test_pillow_wechat_cards_and_fontless_cjk_fallback() -> None:
    thumb = _make_png_bytes((240, 80, 100))

    # 1. Link cards across vector brand badges (XHS, Douyin, Bilibili, Zhihu, WeChat Mini Program, Music)
    for url, app_type, expected_brand in (
        ("https://www.xiaohongshu.com/explore/66112233445566778899aabb", None, "xhs"),
        ("https://www.douyin.com/video/7350001112223334445", None, "douyin"),
        ("https://www.bilibili.com/video/BV1xx411c7mD", None, "bili"),
        ("https://zhuanlan.zhihu.com/p/123456", None, "zhihu"),
        ("https://servicewechat.com/wxapp", 33, "wxmp"),
        ("https://music.163.com/song?id=1", 3, "music"),
    ):
        src = identify_link_source({"url": url}, app_type)
        assert src.brand == expected_brand
        png = render_link_card(
            title="深度架构长文与视频测试 😊",
            description="支持圆角缩略图、矢量品牌角标与多行自动省略截断。" * 3,
            url=url,
            app_type=app_type,
            thumbnail_bytes=thumb,
        )
        assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(png)) as im:
            assert im.width == CARD_WIDTH
            assert im.height > 180

    # 2. Compact contact cards across all 5 kinds (personal / OA / WeCom / Kefu / Channels)
    personal_png = render_contact_card(
        nickname="张三",
        wxid="wxid_zhangsan",
        alias="zhangsan_99",
        region="上海 浦东",
        signature="Stay foolish",
        avatar_bytes=thumb,
    )
    oa_png = render_contact_card(
        nickname="极客公园",
        wxid="gh_geekpark",
        alias="geekpark",
        is_official=True,
        cert_info="北京极客公园科技有限公司",
        signature="科技商业观察",
    )
    wecom_png = render_contact_card(
        nickname="张顾问",
        wxid="7881301234@openim",
        card_kind="wecom",
        organization="腾讯云计算",
        region="广东 深圳",
        signature="企业架构服务",
    )
    channels_png = render_contact_card(
        nickname="影视飓风",
        wxid="v2_finder@finder",
        card_kind="channels",
        cert_info="知名科技数码创作者",
    )
    kefu_png = render_contact_card(
        nickname="微信支付客服",
        wxid="kefu_123@kf",
        card_kind="kefu",
        signature="7x24小时在线服务",
    )
    for png in (personal_png, oa_png, wecom_png, channels_png, kefu_png):
        assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")
        with Image.open(io.BytesIO(png)) as im:
            assert im.width == CONTACT_CARD_WIDTH
            assert 1.8 <= im.width / im.height <= 2.6

    # 3. 49/19 combined chat history card
    hist_png = render_chat_history_card(
        title="研发群的聊天记录",
        preview_lines=[
            "Alice: 今天发布 Linux 桥接视觉卡片",
            "Bob: 转账收款原地变暗也测过了！",
            "Carol: 小红书无水印原图预取正常",
            "Dave: B站和抖音短链免全页下载解析",
            "Eve: 第五行触发省略号",
        ],
        item_count=5,
    )
    assert hist_png is not None
    with Image.open(io.BytesIO(hist_png)) as im:
        assert im.width == CARD_WIDTH

    # 4. WeChat Pay transfer & red packet cards: bright orange (#EB9338) -> dimmed settled ochre (#AF6E2A)
    pending_tr = render_transfer_card(amount_text="¥88.00", status="pending", memo="午饭AA")
    settled_tr = render_transfer_card(amount_text="¥88.00", status="accepted", memo="午饭AA")
    rejected_tr = render_transfer_card(amount_text="¥88.00", status="rejected")
    unopened_rp = render_red_packet_card(title="恭喜发财，大吉大利", status="unopened")
    opened_rp = render_red_packet_card(title="恭喜发财，大吉大利", status="opened")
    assert all(x is not None for x in (pending_tr, settled_tr, rejected_tr, unopened_rp, opened_rp))

    with Image.open(io.BytesIO(pending_tr)) as im_p, Image.open(io.BytesIO(settled_tr)) as im_s:
        assert im_p.getpixel((6, 6)) == (235, 147, 56)
        assert im_s.getpixel((6, 6)) == (175, 110, 42)
    with Image.open(io.BytesIO(unopened_rp)) as im_u, Image.open(io.BytesIO(opened_rp)) as im_o:
        assert im_u.getpixel((6, 6)) == (235, 147, 56)
        assert im_o.getpixel((6, 6)) == (175, 110, 42)

    # 4b. Dedicated WeChat Mini Program cards (text-only, circular icon + large cover, small square thumb)
    large_cover_buf = io.BytesIO()
    Image.new("RGB", (520, 416), (60, 110, 180)).save(large_cover_buf, format="PNG")
    large_cover = large_cover_buf.getvalue()

    mp_plain = render_mini_program_card(
        title="Oeat | 西餐",
        description="4.6 ¥128/人 芳村 西餐",
        app_name="大众点评美食电影运动旅游门票",
    )
    mp_with_cover = render_mini_program_card(
        title="瑞幸咖啡点单",
        description="门店自取免排队",
        app_name="瑞幸咖啡",
        icon_bytes=thumb,
        cover_bytes=large_cover,
    )
    mp_with_thumb = render_mini_program_card(
        title="精选好物",
        description="官方正品现货速发",
        app_name="京东购物",
        cover_bytes=thumb,
    )
    assert all(x is not None and x.startswith(b"\x89PNG\r\n\x1a\n") for x in (mp_plain, mp_with_cover, mp_with_thumb))
    with Image.open(io.BytesIO(mp_plain)) as im_plain, Image.open(io.BytesIO(mp_with_cover)) as im_cov:
        assert im_plain.width == CARD_WIDTH
        assert im_cov.width == CARD_WIDTH
        assert im_cov.height > im_plain.height + 200

    # 5. Fontless CJK fallback returns None cleanly (never renders tofu boxes), while ASCII still works
    clear_card_caches()
    try:
        with patch("tg_bridge.cards._font_paths", return_value=(None, None, None, False)):
            assert render_link_card(title="中文无字体自动回退", description="测试", url="https://example.com") is None
            assert render_mini_program_card(title="中文小程序", app_name="大众点评") is None
            assert render_transfer_card(amount_text="¥10.00", memo="中文备注") is None
            ascii_card = render_link_card(
                title="Pure ASCII Card",
                description="Works even on minimal fontless containers",
                url="https://github.com/python/cpython",
            )
            assert ascii_card is not None
            ascii_mp = render_mini_program_card(
                title="Mini App Order",
                description="ASCII fallback",
                app_name="Demo App",
            )
            assert ascii_mp is not None
    finally:
        clear_card_caches()


def test_extract_text_link_social_shares_without_false_positives() -> None:
    # 1. Douyin command share with leading user note + obfuscation noise tokens
    dy = extract_text_link(
        "笑死我了 7.41 m@D.uf 03/24 eGi:/ 复制打开抖音，看看【阿呆的作品】猫咪后空翻太绝了 "
        "https://v.douyin.com/iY8aBcDe/ 复制此链接，打开Dou音搜索，直接观看视频！"
    )
    assert dy is not None
    assert dy["url"] == "https://v.douyin.com/iY8aBcDe/"
    assert dy["note"] == "笑死我了"
    assert dy["title"] == "猫咪后空翻太绝了"
    assert dy["description"] == "阿呆的作品"
    assert dy["source_name"] == "抖音"

    # 2. Xiaohongshu share snippet with trailing emoji token & CTA
    xhs = extract_text_link(
        "川西自驾五天四晚攻略 🔗🌟Ab91CdEf🌟 https://xhslink.com/a/9Xyz1234Ab ，"
        "复制本条信息，打开【小红书】App查看精彩内容！"
    )
    assert xhs is not None
    assert xhs["url"] == "https://xhslink.com/a/9Xyz1234Ab"
    assert xhs["title"] == "川西自驾五天四晚攻略"
    assert xhs["source_name"] == "小红书"

    # 3. Bilibili bracket share snippet
    bili = extract_text_link("【Linux 内核网络栈全景剖析-哔哩哔哩】 https://b23.tv/AbCdEf1")
    assert bili is not None
    assert bili["url"] == "https://b23.tv/AbCdEf1"
    assert bili["title"] == "Linux 内核网络栈全景剖析"
    assert bili["source_name"] == "哔哩哔哩"

    # 4. Kuaishou share snippet
    ks = extract_text_link(
        "复制此消息，打开【快手】看看【老味面馆的作品】手工拉面 https://v.kuaishou.com/abcDEF"
    )
    assert ks is not None
    assert ks["url"] == "https://v.kuaishou.com/abcDEF"
    assert ks["title"] == "手工拉面"
    assert ks["source_name"] == "快手"

    # 5. Ordinary chat messages with URLs must NEVER be misclassified as app-share noise
    assert extract_text_link("看看这个视频 https://www.bilibili.com/video/BV1xx411c7mD 讲得不错") is None
    assert extract_text_link("https://github.com/SpeedupMaster/wechat-linux-tg") is None
    assert extract_text_link("纯文本普通聊天消息") is None


async def test_social_link_cleaner_shortlink_resolver_xhs_prefetch_and_ssrf_guard(tmp_path: Path) -> None:
    # 1. Tracking parameter cleaner preserves functional tokens (`xsec_token`, Bilibili `p=2`)
    cleaned_xhs = clean_tracking_url(
        "https://www.xiaohongshu.com/explore/66112233445566778899aabb"
        "?xsec_token=SEC_OK&xhsshare=WeixinSession&utm_source=wechat&apptime=1700000000"
    )
    assert cleaned_xhs == "https://www.xiaohongshu.com/explore/66112233445566778899aabb?xsec_token=SEC_OK"

    cleaned_bili = clean_tracking_url(
        "https://www.bilibili.com/video/BV1xx411c7mD/?p=2&spm_id_from=333.999&vd_source=abcdef"
    )
    assert cleaned_bili == "https://www.bilibili.com/video/BV1xx411c7mD?p=2"

    # 2. Direct parser check on XHS `__INITIAL_STATE__` containing JS `undefined`
    sample_xhs_html = """<!doctype html><html><head><title>小红书</title></head><body>
    <script>window.__INITIAL_STATE__={"note":{"noteDetailMap":{"66112233445566778899aabb":{"note":{
      "noteId":"66112233445566778899aabb",
      "title":"富士山日出机位分享",
      "desc":"早上五点出发 #富士山[话题]# [笑哭R]",
      "time":1710000000000,
      "extra":undefined,
      "user":{"nickname":"旅行家小王"},
      "imageList":[
        {"traceId":"1040g00831abcde001"},
        {"fileId":"1040g00831abcde002"}
      ],
      "video":{"media":{"stream":{"h264":[{"masterUrl":"http://sns-video-bd.xhscdn.com/stream/1.mp4","backupUrls":["https://sns-video-hw.xhscdn.com/stream/1.mp4"]}]}}}
    }}}}};</script></body></html>"""
    parsed_note = parse_xhs_note_html(
        sample_xhs_html,
        "https://www.xiaohongshu.com/explore/66112233445566778899aabb?xsec_token=SEC_OK&xhsshare=WeixinSession",
    )
    assert parsed_note is not None
    assert parsed_note["title"] == "富士山日出机位分享"
    assert parsed_note["author"] == "旅行家小王"
    assert "#富士山" in parsed_note["description"] and "[话题]" not in parsed_note["description"]
    assert "[笑哭R]" not in parsed_note["description"]
    assert parsed_note["cover"] == "https://sns-na-i2.xhscdn.com/1040g00831abcde001?imageView2/2/w/1080/format/jpg"
    structured = json.loads(parsed_note["content"])
    assert len(structured["images"]) == 2
    assert structured["videos"][0] == "https://sns-video-hw.xhscdn.com/stream/1.mp4"

    # 3. SocialLinkFetcher redirect resolution + SSRF host allowlist guard
    fetched_urls: list[str] = []

    def social_transport(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        fetched_urls.append(u)
        if u == "https://b23.tv/AbCdEf1":
            return httpx.Response(
                302,
                headers={"Location": "https://www.bilibili.com/video/BV1xx411c7mD?p=3&spm_id_from=333"},
            )
        if u == "https://v.douyin.com/iY8aBcDe/":
            return httpx.Response(
                302,
                headers={"Location": "https://www.iesdouyin.com/share/video/7350001112223334445/?utm_source=copy"},
            )
        if u == "https://xhslink.com/a/9Xyz1234Ab":
            return httpx.Response(
                302,
                headers={"Location": "https://www.xiaohongshu.com/explore/66112233445566778899aabb?xsec_token=SEC"},
            )
        if u.startswith("https://www.xiaohongshu.com/explore/66112233445566778899aabb"):
            return httpx.Response(200, text=sample_xhs_html)
        if u == "https://b23.tv/EvilSsrf":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/admin"})
        return httpx.Response(404)

    store = Store(tmp_path / "social.db")
    mock_http = httpx.AsyncClient(transport=httpx.MockTransport(social_transport), follow_redirects=False)
    fetcher = SocialLinkFetcher(store, http_client=mock_http)
    try:
        bili_data = await fetcher.enrich_link("https://b23.tv/AbCdEf1")
        assert bili_data is not None
        assert bili_data["url"] == "https://www.bilibili.com/video/BV1xx411c7mD?p=3"
        # Short-link resolution stops right after Location header without fetching bilibili.com HTML!
        assert not any("www.bilibili.com/video/" in u for u in fetched_urls)

        dy_data = await fetcher.enrich_link("https://v.douyin.com/iY8aBcDe/")
        assert dy_data is not None
        assert dy_data["url"] == "https://www.douyin.com/video/7350001112223334445"
        assert "open.douyin.com/player/video?vid=7350001112223334445" in dy_data["content"]

        xhs_data = await fetcher.enrich_link("https://xhslink.com/a/9Xyz1234Ab")
        assert xhs_data is not None
        assert xhs_data["title"] == "富士山日出机位分享"
        assert store.get_cached_article("https://xhslink.com/a/9Xyz1234Ab") is not None

        # Disallowed redirect host (127.0.0.1) is blocked before issuing request!
        assert await fetcher.enrich_link("https://b23.tv/EvilSsrf") is None
        assert not any("127.0.0.1" in u for u in fetched_urls)
    finally:
        await fetcher.close()
        await mock_http.aclose()
        store.close()


async def test_reader_server_live_routes_and_mini_app_dispatch(tmp_path: Path) -> None:
    store = Store(tmp_path / "reader.db")
    social = SocialLinkFetcher(store)
    reader = ReaderServer(
        store,
        social,
        listen="127.0.0.1:0",
        public_url="https://reader.example.com",
    )

    # Seed XHS, Douyin, Bilibili, WeChat MP articles & 49/19 chat history
    xhs_url = "https://www.xiaohongshu.com/explore/66112233445566778899aabb"
    store.save_cached_article(
        xhs_url,
        {
            "url": xhs_url,
            "title": "小红书多图直读测试",
            "account": "小红书",
            "author": "阿狸",
            "cover": "https://sns-na-i2.xhscdn.com/img1.jpg",
            "description": "第一段正文",
            "content": json.dumps(
                {
                    "kind": "xhs",
                    "images": [
                        "https://sns-na-i2.xhscdn.com/img1.jpg",
                        "https://sns-na-i2.xhscdn.com/img2.jpg",
                    ],
                    "videos": [],
                    "body": "第一段正文\n第二段正文",
                    "author": "阿狸",
                },
                ensure_ascii=False,
            ),
        },
    )
    xhs_read_url = reader.build_article_url(xhs_url)
    assert xhs_read_url is not None and xhs_read_url.startswith("https://reader.example.com/read/")
    xhs_aid = xhs_read_url.rsplit("/", 1)[-1]

    dy_url = "https://www.douyin.com/video/7350001112223334445"
    dy_aid = reader.build_article_url(dy_url).rsplit("/", 1)[-1]  # type: ignore[union-attr]

    bili_url = "https://www.bilibili.com/video/BV1xx411c7mD?p=2"
    bili_aid = reader.build_article_url(bili_url).rsplit("/", 1)[-1]  # type: ignore[union-attr]

    mp_url = "https://mp.weixin.qq.com/s/official_post"
    mp_aid = reader.build_article_url(mp_url).rsplit("/", 1)[-1]  # type: ignore[union-attr]

    hid = store.history_id(
        "ch_reader_1",
        "123@chatroom",
        "svr_ch_1",
        source_json=json.dumps(
            {
                "title": "项目复盘聊天记录",
                "items": [{"sender": "Alice", "time": "10:00", "content": "全员通过 [微笑]"}],
            },
            ensure_ascii=False,
        ),
    )

    # Verify Telegram Mini App `t.me/<bot>/<app>?startapp=...` link generation when `web_app_name` is set
    mini_reader = ReaderServer(
        store,
        social,
        listen="127.0.0.1:0",
        public_url="https://reader.example.com",
        web_app_name="wxreader",
    )
    assert mini_reader.build_article_url(xhs_url, bot_username="@my_wx_bot") == (
        f"https://t.me/my_wx_bot/wxreader?startapp=r_{xhs_aid}"
    )
    assert mini_reader.build_history_url(hid, bot_username="my_wx_bot") == (
        f"https://t.me/my_wx_bot/wxreader?startapp=h_{hid}"
    )

    await reader.start()
    assert reader.bound_port is not None and reader.bound_port > 0
    base = f"http://127.0.0.1:{reader.bound_port}"
    try:
        async with httpx.AsyncClient(follow_redirects=False) as cli:
            hz = await cli.get(f"{base}/healthz")
            assert hz.status_code == 200 and hz.json() == {"ok": True}

            # Mini App root startapp redirect
            redir_r = await cli.get(f"{base}/?tgWebAppStartParam=r_{xhs_aid}")
            assert redir_r.status_code == 302 and redir_r.headers["Location"] == f"/read/{xhs_aid}"
            redir_h = await cli.get(f"{base}/?tgWebAppStartParam=h_{hid}")
            assert redir_h.status_code == 302 and redir_h.headers["Location"] == f"/history/{hid}"

            # XHS gallery reader
            r_xhs = await cli.get(f"{base}/read/{xhs_aid}")
            assert r_xhs.status_code == 200
            assert r_xhs.headers.get("Referrer-Policy") == "no-referrer"
            assert "小红书多图直读测试" in r_xhs.text
            assert "共 2 张原图" in r_xhs.text
            assert "https://sns-na-i2.xhscdn.com/img2.jpg" in r_xhs.text

            # Douyin & Bilibili official embed players
            r_dy = await cli.get(f"{base}/read/{dy_aid}")
            assert r_dy.status_code == 200
            assert "https://open.douyin.com/player/video?vid=7350001112223334445" in r_dy.text

            r_bili = await cli.get(f"{base}/read/{bili_aid}")
            assert r_bili.status_code == 200
            assert "https://player.bilibili.com/player.html?bvid=BV1xx411c7mD&amp;p=2" in r_bili.text

            # General article safe handoff
            r_mp = await cli.get(f"{base}/read/{mp_aid}")
            assert r_mp.status_code == 200
            assert "https://mp.weixin.qq.com/s/official_post" in r_mp.text

            # 49/19 combined chat history web viewer
            r_hist = await cli.get(f"{base}/history/{hid}")
            assert r_hist.status_code == 200
            assert "项目复盘聊天记录" in r_hist.text
            assert "全员通过" in r_hist.text
    finally:
        await reader.stop()
        await social.close()
        store.close()


async def test_core_visual_cards_text_share_upgrade_and_inplace_payment_dimming(tmp_path: Path) -> None:
    cover_png = _make_png_bytes((220, 40, 70))
    avatar_png = _make_png_bytes((40, 130, 220))

    xhs_page_html = """<!doctype html><html><body><script>
    window.__INITIAL_STATE__={"note":{"noteDetailMap":{"66112233445566778899aabb":{"note":{
      "noteId":"66112233445566778899aabb",
      "title":"周末咖啡探店笔记",
      "desc":"手冲瑰夏风味绝佳",
      "user":{"nickname":"咖啡控"},
      "imageList":[{"traceId":"1040g00831coffee01"}]
    }}}}};
    </script></body></html>"""

    def ext_http_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://xhslink.com/a/Coffee123":
            return httpx.Response(
                302,
                headers={"Location": "https://www.xiaohongshu.com/explore/66112233445566778899aabb?xsec_token=T"},
            )
        if u.startswith("https://www.xiaohongshu.com/explore/66112233445566778899aabb"):
            return httpx.Response(200, text=xhs_page_html)
        if "sns-na-i2.xhscdn.com/1040g00831coffee01" in u:
            return httpx.Response(200, content=cover_png, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/avatar/wxid_bob":
            return httpx.Response(200, content=avatar_png, headers={"Content-Type": "image/png"})
        if req.url.path == "/v1/pay/claim":
            return httpx.Response(200, json={"ok": True, "status": "claimed", "summary": "已收款 ¥88.00"})
        return httpx.Response(404)

    store = Store(tmp_path / "visual_e2e.db")
    store.owner = 42
    store.link("wxid_alice", -1008801, "Alice")

    cfg = _make_config(tmp_path)
    cfg.render_image_cards = True
    cfg.xhs_media_inline = False
    cfg.web_app_url = "https://reader.example.com"

    bot = FakeBot()
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), link_http_client=ext_http)

    try:
        # 1. Plain-text Xiaohongshu app share -> pre-fetched, rendered as 800px PNG card + dual Reader/Original buttons!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_xhs_txt",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_xhs_1",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": "探店推荐 🔗 https://xhslink.com/a/Coffee123 ，复制本条信息，打开【小红书】App查看精彩内容！",
                },
            }
        )
        assert len(bot.sent_files) == 1
        xhs_sent = bot.sent_files[-1]
        assert xhs_sent["file"].name == "link_card.png"
        assert len(xhs_sent["buttons"][0]) == 2
        b0, b1 = xhs_sent["buttons"][0]
        b0_url = getattr(b0, "url", None) or getattr(getattr(b0, "type", None), "url", "")
        b1_url = getattr(b1, "url", None) or getattr(getattr(b1, "type", None), "url", "")
        assert "https://reader.example.com/read/" in b0_url
        assert b1_url.startswith("https://www.xiaohongshu.com/explore/66112233445566778899aabb")

        # 2. Contact card -> fetches `/v1/avatar/wxid_bob` & renders `contact_card.png`
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_card_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_card_1",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "card",
                    "card": {"nickname": "Bob", "wxid": "wxid_bob", "alias": "bob_wx", "region": "北京"},
                },
            }
        )
        assert bot.sent_files[-1]["file"].name == "contact_card.png"
        assert bot.sent_files[-1]["caption"] == "微信号：<code>bob_wx</code>"

        # 3. 49/19 combined chat history -> renders `chat_history_card.png` + `[📜 查看聊天记录]` reader button!
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_hist_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_hist_1",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "chat_history",
                    "chat_history": {
                        "title": "架构讨论记录",
                        "items": [{"sender": "Alice", "time": "12:00", "content": "卡片渲染已上线"}],
                    },
                },
            }
        )
        hist_sent = bot.sent_files[-1]
        assert hist_sent["file"].name == "chat_history_card.png"
        hb0 = hist_sent["buttons"][0][0]
        hb0_url = getattr(hb0, "url", None) or getattr(getattr(hb0, "type", None), "url", "")
        assert "https://reader.example.com/history/" in hb0_url

        # 4. 1v1 WeChat Pay Transfer -> bright orange `transfer_card.png` -> click `[💸 确认收款]` -> dims in-place!
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_tr_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_tr_1",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "transfer",
                    "text": "聚餐转账",
                    "payment": {"feedesc": "¥88.00", "memo": "聚餐转账"},
                },
            }
        )
        tr_sent = bot.sent_files[-1]
        assert tr_sent["file"].name == "transfer_card.png"
        with Image.open(io.BytesIO(tr_sent["file"].getvalue())) as im_before:
            assert im_before.getpixel((6, 6)) == (235, 147, 56)

        tb0 = tr_sent["buttons"][0][0]
        cb_data = getattr(tb0, "data", None) or getattr(getattr(tb0, "type", None), "data", b"")
        cb_res = await core.handle_pay_callback(
            cb_data,
            sender_id=42,
            chat_id=-1008801,
            msg_id=tr_sent["id"],
        )
        assert cb_res["status"] == "claimed"
        assert len(bot.edited_messages) == 1
        edited = bot.edited_messages[-1]
        assert edited["buttons"] is None
        assert "已操作成功" in edited["text"]
        assert "file" in edited
        with Image.open(io.BytesIO(edited["file"].getvalue())) as im_after:
            assert im_after.getpixel((6, 6)) == (175, 110, 42)
    finally:
        await ext_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()


async def test_wxgf_partition_extractor_and_transcode() -> None:
    # 1. Multi-partition WXGF container (Annex-B HEVC alpha stream + ISO-BMFF ftyp color stream)
    hevc_alpha = b"\x00\x00\x00\x01\x40\x01\x0c\x01\xff\xff" + b"\x11" * 32
    mp4_color = b"\x00\x00\x00\x18ftyphevc\x00\x00\x00\x00hevc" + b"\x22" * 64
    wxgf_blob = b"wxgf\x10\x00\x00\x00\x00\x00\x00\x02\x00\x00\x00\x00" + hevc_alpha + mp4_color

    parts = extract_wxgf_partitions(wxgf_blob)
    assert len(parts) == 2
    assert parts[0] == hevc_alpha
    assert parts[1] == mp4_color

    with pytest.raises(MediaConversionError):
        extract_wxgf_partitions(b"not_wxgf_header")

    # 2. wxgf_to_sticker: 2-stream alphamerge -> VP9 WebM (`video/webm`)
    fake_webm = b"\x1a\x45\xdf\xa3FAKE_VP9_WEBM_STICKER"

    async def fake_ffmpeg_webm(cmd: list[str], *, stdin_bytes: bytes | None = None, timeout: float = 30.0) -> bytes:
        _ = (stdin_bytes, timeout)
        out_file = Path(cmd[-1])
        out_file.write_bytes(fake_webm)
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_ffmpeg_webm):
        out_bytes, out_mime = await wxgf_to_sticker(wxgf_blob)
    assert out_mime == "video/webm"
    assert out_bytes == fake_webm

    # 3. wxgf_to_sticker: when WebM transcode fails, falls back to 1st-frame 512px RGBA WebP (`image/webp`)
    frame_png = _make_png_bytes((30, 160, 240))

    async def fake_ffmpeg_png_fallback(
        cmd: list[str], *, stdin_bytes: bytes | None = None, timeout: float = 30.0
    ) -> bytes:
        _ = (stdin_bytes, timeout)
        out_file = Path(cmd[-1])
        if out_file.suffix == ".webm":
            raise MediaConversionError("vp9 unavailable")
        out_file.write_bytes(frame_png)
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_ffmpeg_png_fallback):
        fb_bytes, fb_mime = await wxgf_to_sticker(wxgf_blob)
    assert fb_mime == "image/webp"
    with Image.open(io.BytesIO(fb_bytes)) as im_webp:
        assert im_webp.format == "WEBP"
        assert max(im_webp.size) == 512


async def test_core_category_b_rich_messages_wxgf_cdn_and_nested_history(tmp_path: Path) -> None:
    # Nested 49/19 HTML & partial-text quote unit checks
    q_html = format_quote_blockquote(
        {
            "sender_name": "鲍勃",
            "type": "file",
            "text": "架构规范.pdf",
            "partial_text": "零注入双容器隔离",
        }
    )
    assert "鲍勃" in q_html and "「零注入双容器隔离」" in q_html and "架构规范.pdf" in q_html

    nested_html = render_chat_history_html(
        {
            "title": "主群聊天记录",
            "items": [
                {
                    "sender": "爱丽丝",
                    "time": "10:00",
                    "type": "chat_history",
                    "content": "子群记录",
                    "nested_title": "研发子群记录",
                    "nested_items": [
                        {"sender": "查理", "time": "09:45", "type": "text", "content": "全链路压测通过"}
                    ],
                }
            ],
        }
    ).decode("utf-8")
    assert '<details class="nested">' in nested_html
    assert "研发子群记录" in nested_html
    assert "全链路压测通过" in nested_html

    # End-to-end BridgeCore delivery of all Category B message types, WXGF + CDN stickers, and HTTP avatar fallback
    cover_png = _make_png_bytes((240, 120, 40))
    avatar_png = _make_png_bytes((60, 180, 120))
    cdn_webp = _make_webp_bytes()
    hevc_part = b"\x00\x00\x00\x18ftyphevc\x00\x00\x00\x00hevc" + b"\x33" * 48
    wxgf_raw = b"wxgf\x10\x00\x00\x00\x00\x00\x00\x01" + hevc_part

    def ext_http_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u == "https://finder.qpic.cn/ch_cover.png":
            return httpx.Response(200, content=cover_png, headers={"Content-Type": "image/png"})
        if u == "https://wx.qlogo.cn/wecom_avatar.png":
            return httpx.Response(200, content=avatar_png, headers={"Content-Type": "image/png"})
        if u == "https://emoji.qpic.cn/cdn_fallback.webp":
            return httpx.Response(200, content=cdn_webp, headers={"Content-Type": "image/webp"})
        return httpx.Response(404)

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/media/m_st_wxgf":
            return httpx.Response(200, content=wxgf_raw, headers={"Content-Type": "image/wxgf"})
        if req.url.path == "/v1/media/m_st_cdn":
            return httpx.Response(404, json={"error": "not_on_disk"})
        return httpx.Response(404)

    store = Store(tmp_path / "catb_bridge.db")
    store.owner = 42
    store.link("wxid_alice", -1009901, "Alice")

    cfg = _make_config(tmp_path)
    cfg.render_image_cards = False
    cfg.oa_cover_photo = True
    cfg.web_app_url = "https://reader.example.com"

    bot = FakeBot()
    ext_http = httpx.AsyncClient(transport=httpx.MockTransport(ext_http_handler), follow_redirects=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, FakeUser(), link_http_client=ext_http)

    fake_webm = b"\x1a\x45\xdf\xa3WXGF_TRANSCODED_WEBM"

    async def fake_wxgf_transcode(data: bytes, *, ffmpeg_bin: str = "ffmpeg", max_bytes: int = 262144) -> tuple[bytes, str]:
        _ = (ffmpeg_bin, max_bytes)
        assert data.startswith(b"wxgf")
        return fake_webm, "video/webm"

    try:
        # 0. `message.ignored` must not create a group or send anything
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_ign_1",
                    "thread_id": "wxid_unlinked",
                    "svr_id": "0",
                    "msg_type": "message.ignored",
                },
            }
        )
        assert not bot.sent_messages and not bot.sent_files

        # 1. VoIP video call (`call`) -> standalone 1-on-1 call record uses blockquote card
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_call_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_call_1",
                    "create_time": 1798705695,  # 2026-12-31 16:28:15 CST; minus 8m15s => 16:20 CST
                    "msg_type": "call",
                    "call": {"media": "video", "text": "通话时长 08:15"},
                },
            }
        )
        assert bot.sent_messages[-1]["text"] == (
            "📹 <b>微信视频来电</b>\n"
            "<blockquote>来电人：<b>Alice</b>\n"
            "状态：⚪ 通话已结束\n"
            "时长：<b>8:15</b>（<code>16:20</code> 接通）</blockquote>"
        )

        # 2. Channels post (`channels` with cover photo) & Channels Live (`channels_live`)
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_ch_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_ch_1",
                    "msg_type": "channels",
                    "channels": {
                        "author": "极客公园",
                        "title": "年度硬件拆解",
                        "duration_sec": 65.0,
                        "thumb_url": "https://finder.qpic.cn/ch_cover.png",
                    },
                },
            }
        )
        ch_cap = bot.sent_files[-1]["caption"] or ""
        assert "🎬 <b>视频号 · 极客公园</b>" in ch_cap
        assert "(1:05)" not in ch_cap

        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_chlive_1",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_chlive_1",
                    "msg_type": "channels_live",
                    "channels": {"host": "央视新闻", "title": "晚间直播", "live_status": "live"},
                },
            }
        )
        assert "🔴 <b>视频号直播 · 央视新闻</b>（直播中）" in bot.sent_messages[-1]["text"]

        # 3. Group solitaire, announcement, favorite note, template notification (with button), split bill, location sharing
        for idx, (mtype, extra, expected_sub) in enumerate(
            [
                ("group_note", {"note": {"title": "露营报名", "entries": ["1. Alice", "2. Bob"]}}, "群接龙 · 露营报名"),
                ("group_announcement", {"note": {"text": "今晚十点停机维护"}}, "群公告"),
                ("note", {"note": {"title": "读书摘录", "excerpt": "深入理解计算机系统", "media_count": 2}}, "含 2 个媒体附件"),
                (
                    "template_notification",
                    {
                        "note": {
                            "title": "支付成功凭证",
                            "source_name": "微信支付",
                            "url": "https://pay.weixin.qq.com/receipt/1",
                            "fields": [{"key": "付款金额", "value": "￥66.00"}],
                        }
                    },
                    "微信支付 · 支付成功凭证",
                ),
                ("split_bill", {"text": "群收款：晚餐 AA"}, "[群收款]"),
                ("location_sharing", {"text": "发起了位置共享"}, "[实时位置共享]"),
            ],
            start=10,
        ):
            await core.handle_event(
                {
                    "id": idx,
                    "type": "message.created",
                    "data": {
                        "msg_uid": f"m_rich_{idx}",
                        "thread_id": "wxid_alice",
                        "svr_id": f"sv_rich_{idx}",
                        "msg_type": mtype,
                        **extra,
                    },
                }
            )
            assert expected_sub in bot.sent_messages[-1]["text"]
            if mtype == "template_notification":
                btn = bot.sent_messages[-1]["buttons"][0][0]
                btn_url = getattr(btn, "url", None) or getattr(getattr(btn, "type", None), "url", "")
                assert btn_url == "https://pay.weixin.qq.com/receipt/1"

        # 4. Multi-article OA push (`articles`) + Mini Program metadata (`mini_program`)
        await core.handle_event(
            {
                "id": 20,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_oa_multi",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_oa_multi",
                    "msg_type": "link",
                    "link": {
                        "title": "头条文章",
                        "url": "https://mp.weixin.qq.com/s/item1",
                        "source_name": "科技周刊",
                        "articles": [
                            {"title": "头条文章", "url": "https://mp.weixin.qq.com/s/item1"},
                            {"title": "二条深度分析", "url": "https://mp.weixin.qq.com/s/item2"},
                        ],
                    },
                },
            }
        )
        oa_txt = bot.sent_messages[-1]["text"]
        assert "本期同推（共 2 篇）" in oa_txt
        assert "二条深度分析" in oa_txt
        assert "https://reader.example.com/read/" in oa_txt

        await core.handle_event(
            {
                "id": 21,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_weapp",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_weapp",
                    "msg_type": "link",
                    "link": {
                        "title": "Oeat | 西餐",
                        "description": "4.6 ¥128/人 芳村 西餐",
                        "url": "https://mp.weixin.qq.com/mp/waerrpage?appid=wx734c1ad7b3562129&type=upgrade#wechat_redirect",
                        "source_name": "大众点评美食电影运动旅游门票",
                        "app_type": 33,
                        "mini_program": {
                            "app_id": "wx734c1ad7b3562129",
                            "app_username": "gh_bc5b635c05c4@app",
                            "page_path": "/pages/poi/poi.html?",
                        },
                    },
                },
            }
        )
        mp_msg = bot.sent_messages[-1]
        mp_txt = mp_msg["text"]
        assert "Oeat | 西餐" in mp_txt
        assert "大众点评美食电影运动旅游门票" in mp_txt
        assert "<blockquote expandable>" not in mp_txt
        assert "AppID" not in mp_txt
        assert "原始ID" not in mp_txt
        assert "wx734c1ad7b3562129" not in mp_txt
        assert "gh_bc5b635c05c4@app" not in mp_txt
        assert "/pages/poi/poi.html?" not in mp_txt
        assert "<a href=" not in mp_txt
        assert mp_msg.get("buttons") is None

        # 4b. Mini Program in image card mode: renders dedicated `mini_program_card.png` with NO metadata footer and NO buttons
        cfg.render_image_cards = True
        await core.handle_event(
            {
                "id": 211,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_weapp_card",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_weapp_card",
                    "msg_type": "link",
                    "link": {
                        "title": "Oeat | 西餐",
                        "description": "4.6 ¥128/人 芳村 西餐",
                        "url": "https://mp.weixin.qq.com/mp/waerrpage?appid=wx734c1ad7b3562129&type=upgrade#wechat_redirect",
                        "source_name": "大众点评美食电影运动旅游门票",
                        "app_type": 33,
                        "mini_program": {
                            "app_id": "wx734c1ad7b3562129",
                            "app_username": "gh_bc5b635c05c4@app",
                            "page_path": "/pages/poi/poi.html?",
                        },
                    },
                },
            }
        )
        mp_card_file = bot.sent_files[-1]
        assert getattr(mp_card_file["file"], "name", "") == "mini_program_card.png"
        assert mp_card_file["file"].getvalue().startswith(b"\x89PNG\r\n\x1a\n")
        assert mp_card_file.get("buttons") is None
        mp_cap = mp_card_file.get("caption") or ""
        assert "AppID" not in mp_cap
        assert "原始ID" not in mp_cap
        assert "wx734c1ad7b3562129" not in mp_cap
        assert "gh_bc5b635c05c4@app" not in mp_cap
        assert "/pages/poi/poi.html?" not in mp_cap
        cfg.render_image_cards = False

        # 5. WeCom contact card (text mode shows 企业/地区/签名; image card mode falls back to HTTP `avatar_url`)
        wecom_card_payload = {
            "wxid": "wm_zhang@openim",
            "nickname": "张顾问",
            "card_kind": "wecom",
            "organization": "腾讯云计算",
            "region": "广东 深圳",
            "signature": "企业架构服务",
            "avatar_url": "https://wx.qlogo.cn/wecom_avatar.png",
        }
        await core.handle_event(
            {
                "id": 22,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_wecom_txt",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_wecom_txt",
                    "msg_type": "card",
                    "card": wecom_card_payload,
                },
            }
        )
        card_txt = bot.sent_messages[-1]["text"]
        assert "[企业微信名片] 张顾问" in card_txt
        assert "企业: 腾讯云计算" in card_txt

        cfg.render_image_cards = True
        await core.handle_event(
            {
                "id": 23,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_wecom_img",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_wecom_img",
                    "msg_type": "card",
                    "card": wecom_card_payload,
                },
            }
        )
        assert bot.sent_files[-1]["file"].name == "contact_card.png"
        assert not bot.sent_files[-1]["caption"]

        # 6. WXGF sticker transcode (`sticker.webm`) & CDN download fallback (`sticker.webp`)
        with patch("tg_bridge.core.wxgf_to_sticker", side_effect=fake_wxgf_transcode):
            await core.handle_event(
                {
                    "id": 24,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "m_st_wxgf",
                        "thread_id": "wxid_alice",
                        "svr_id": "sv_st_wxgf",
                        "msg_type": "sticker",
                        "media": {"mime": "image/wxgf"},
                    },
                }
            )
        assert bot.sent_files[-1]["file"].name == "sticker.webm"
        assert bot.sent_files[-1]["file"].getvalue() == fake_webm

        await core.handle_event(
            {
                "id": 25,
                "type": "message.created",
                "data": {
                    "msg_uid": "m_st_cdn",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_st_cdn",
                    "msg_type": "sticker",
                    "media": {"cdn_url": "https://emoji.qpic.cn/cdn_fallback.webp"},
                },
            }
        )
        assert bot.sent_files[-1]["file"].name == "sticker.webp"
        assert bot.sent_files[-1]["file"].getvalue() == cdn_webp
    finally:
        await ext_http.aclose()
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# Auto-Relogin (`auto_relogin`) Tests
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_auto_relogin_happy_path_and_persistent_cooldown(tmp_path: Path) -> None:
    login_calls: list[dict[str, Any]] = []
    status_polls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal status_polls
        if req.url.path == "/v1/auth/login":
            raw = req.content.decode("utf-8") if req.content else "{}"
            body = json.loads(raw) if raw else {}
            login_calls.append(body)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "action": "clicked_relogin",
                    "login_state": "confirm_wait",
                    "image_png_b64": "",
                    "message": "Clicked 进入微信",
                },
            )
        if req.url.path == "/v1/status":
            status_polls += 1
            st = "online" if status_polls >= 2 else "confirm_wait"
            return httpx.Response(
                200,
                json={"ok": True, "login_state": st, "wxid": "wxid_me", "nickname": "主人微信"},
            )
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "bridge.db")
    store.owner = 424242
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    bot = FakeBot()
    cfg = _make_config(tmp_path)
    cfg.auto_relogin = True
    cfg.auto_relogin_delay_min_sec = 0.03
    cfg.auto_relogin_delay_max_sec = 0.05
    cfg.auto_relogin_timeout_sec = 2.0
    cfg.auto_relogin_cooldown_sec = 3600.0
    core = BridgeCore(config=cfg, store=store, wechat=wechat, bot=bot, user=FakeUser())
    core.wx_login.poll_interval_sec = 0.02

    try:
        # Mark WeChat initially online
        await core.handle_event(
            {"id": 1, "type": "auth.changed", "data": {"login_state": "online", "wxid": "wxid_me", "nickname": "主人微信"}}
        )
        bot.sent_messages.clear()

        # Drop to qr_ready (signed out) -> schedules one-shot delayed auto-relogin
        await core.handle_event(
            {"id": 2, "type": "auth.changed", "data": {"login_state": "qr_ready", "wxid": "wxid_me", "logout_reason": "signed_out"}}
        )
        assert any("自动尝试重新登录一次" in m["text"] for m in bot.sent_messages)
        assert bot.sent_messages[-1].get("buttons") is not None

        # Wait for the background auto-relogin task to complete
        assert core.wx_login._auto_task is not None
        await asyncio.wait_for(core.wx_login._auto_task, timeout=2.0)

        assert len(login_calls) == 1
        assert login_calls[0].get("allow_qr") is False
        assert any("自动重新登录并恢复在线" in m["text"] for m in bot.sent_messages)
        assert store.get("auto_relogin_last_ts") is not None

        # Simulate WeChat emitting online event, then dropping offline AGAIN within the 1h cooldown
        await core.handle_event(
            {"id": 3, "type": "auth.changed", "data": {"login_state": "online", "wxid": "wxid_me", "nickname": "主人微信"}}
        )
        bot.sent_messages.clear()
        await core.handle_event(
            {"id": 4, "type": "auth.changed", "data": {"login_state": "qr_ready", "wxid": "wxid_me"}}
        )
        assert len(login_calls) == 1  # Cooldown blocked the 2nd auto-relogin!
        assert any("冷却" in m["text"] and "不会自动登录" in m["text"] for m in bot.sent_messages)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_auto_relogin_skips_kicked_and_supports_cancel_and_qr_required(tmp_path: Path) -> None:
    from tg_bridge.login import WX_AUTH_CALLBACK_PREFIX

    login_calls: list[dict[str, Any]] = []
    login_action_to_return = "qr_required"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/auth/login":
            raw = req.content.decode("utf-8") if req.content else "{}"
            login_calls.append(json.loads(raw) if raw else {})
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "action": login_action_to_return,
                    "login_state": "qr_ready",
                    "image_png_b64": "",
                    "message": "当前需要扫码登录，无法自动完成",
                },
            )
        return httpx.Response(200, json={"ok": True, "login_state": "qr_ready"})

    store = Store(tmp_path / "bridge.db")
    store.owner = 424242
    store.set("self_wxid", "wxid_me")
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    bot = FakeBot()
    cfg = _make_config(tmp_path)
    cfg.auto_relogin = True
    cfg.auto_relogin_delay_min_sec = 10.0
    cfg.auto_relogin_delay_max_sec = 10.0
    cfg.auto_relogin_cooldown_sec = 3600.0
    core = BridgeCore(config=cfg, store=store, wechat=wechat, bot=bot, user=FakeUser())

    try:
        # Subcase A: Kicked by another device -> NEVER schedules auto-relogin!
        await core.handle_event(
            {"id": 1, "type": "auth.changed", "data": {"login_state": "qr_ready", "logout_reason": "kicked"}}
        )
        assert core.wx_login._auto_task is None
        assert len(login_calls) == 0
        assert any("另一台" in m["text"] and "不会自动重新登录" in m["text"] for m in bot.sent_messages)

        # Reset via online transition, then test Subcase B: owner cancels pending auto-relogin via inline button
        await core.handle_event(
            {"id": 2, "type": "auth.changed", "data": {"login_state": "online", "wxid": "wxid_me"}}
        )
        bot.sent_messages.clear()
        await core.handle_event(
            {"id": 3, "type": "auth.changed", "data": {"login_state": "qr_ready", "logout_reason": "signed_out"}}
        )
        wait_msg = bot.sent_messages[-1]
        assert core.wx_login._auto_task is not None and not core.wx_login._auto_task.done()

        cb_res = await core.wx_login.handle_callback(
            f"{WX_AUTH_CALLBACK_PREFIX}cancel_auto",
            sender_id=424242,
            chat_id=424242,
            msg_id=wait_msg["id"],
        )
        assert cb_res["status"] == "cancelled"
        await asyncio.sleep(0.02)
        assert len(login_calls) == 0
        assert any("已取消本次微信自动重新登录" in e["text"] for e in bot.edited_messages)

        # Reset via online transition, then test Subcase C: silent attempt sees qr_required -> stops cleanly, zero QR image sent
        await core.handle_event(
            {"id": 4, "type": "auth.changed", "data": {"login_state": "online", "wxid": "wxid_me"}}
        )
        bot.sent_messages.clear()
        bot.sent_files.clear()
        core.wx_login.delay_min_sec = 0.02
        core.wx_login.delay_max_sec = 0.03
        await core.handle_event(
            {"id": 5, "type": "auth.changed", "data": {"login_state": "qr_ready", "logout_reason": "signed_out"}}
        )
        assert core.wx_login._auto_task is not None
        await asyncio.wait_for(core.wx_login._auto_task, timeout=2.0)
        assert len(login_calls) == 1
        assert bot.sent_files == []  # Never pushes unsolicited QR image during silent relogin
        assert any("需要扫码登录" in m["text"] and "不再自动重试" in m["text"] for m in bot.sent_messages)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# Outgoing Telegram Album Batching & Partial Retry Tests
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tg_outgoing_album_debounce_mapping_echo_suppression_and_partial_retry(tmp_path: Path) -> None:
    from tg_bridge.core import ALBUM_RETRY_CALLBACK_PREFIX

    batch_calls: list[dict[str, Any]] = []
    next_mode = "full"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/media_batch":
            body = json.loads(req.content.decode("utf-8"))
            batch_calls.append(body)
            files = body.get("files") or []
            if next_mode == "partial_1":
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "thread_id": body["thread_id"],
                        "partial": True,
                        "total": len(files),
                        "confirmed_count": 1,
                        "items": [{"local_id": 21, "svr_id": "sv_21", "msg_uid": f"{body['thread_id']}:21"}],
                        "caption_result": None,
                    },
                )
            base_id = 11 if len(batch_calls) == 1 else 22
            items = [
                {
                    "local_id": base_id + idx,
                    "svr_id": f"sv_{base_id + idx}",
                    "msg_uid": f"{body['thread_id']}:{base_id + idx}",
                }
                for idx in range(len(files))
            ]
            cap_res = (
                {"local_id": base_id + len(files), "svr_id": f"sv_{base_id + len(files)}", "msg_uid": f"{body['thread_id']}:{base_id + len(files)}"}
                if (body.get("caption") or body.get("quote_prefix") or body.get("mentions"))
                else None
            )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "thread_id": body["thread_id"],
                    "partial": False,
                    "total": len(files),
                    "confirmed_count": len(items),
                    "items": items,
                    "caption_result": cap_res,
                },
            )
        return httpx.Response(200, json={"ok": True})

    staging_dir = tmp_path / "staging"
    staging_dir.mkdir(parents=True, exist_ok=True)
    store = Store(tmp_path / "bridge.db")
    store.owner = 424242
    store.link("wxid_alice", -1003001, "Alice")
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        staging_dir=staging_dir,
        transport=httpx.MockTransport(handler),
    )
    bot = FakeBot()
    cfg = _make_config(tmp_path)
    cfg.tg_album_window_sec = 0.05
    cfg.tg_album_max_wait_sec = 0.3
    core = BridgeCore(config=cfg, store=store, wechat=wechat, bot=bot, user=FakeUser())
    core._msg_snippets[(-1003001, 10)] = ("爱丽丝", "周末拍得怎么样？")

    try:
        # 1. Rapid 3-item TG album arriving out-of-order (203, 201, 202) -> debounced, sorted by tg_msg_id ASC, sent as ONE batch!
        await asyncio.gather(
            core.handle_tg_outgoing(
                tg_chat=-1003001,
                tg_msg_id=203,
                grouped_id="alb_001",
                media_kind="video",
                media_bytes=b"mp4-3",
                media_filename="p3.mp4",
            ),
            core.handle_tg_outgoing(
                tg_chat=-1003001,
                tg_msg_id=201,
                grouped_id="alb_001",
                text="周末照片",
                reply_to_msg_id=10,
                media_kind="photo",
                media_bytes=_make_png_bytes((255, 0, 0)),
                media_filename="p1.jpg",
            ),
            core.handle_tg_outgoing(
                tg_chat=-1003001,
                tg_msg_id=202,
                grouped_id="alb_001",
                media_kind="photo",
                media_bytes=_make_png_bytes((0, 255, 0)),
                media_filename="p2.jpg",
            ),
        )
        await asyncio.sleep(0.12)

        assert len(batch_calls) == 1
        sent_batch = batch_calls[0]
        assert [f["filename"] for f in sent_batch["files"]] == ["p1.jpg", "p2.jpg", "p3.mp4"]
        assert sent_batch["caption"] == "周末照片"
        assert "爱丽丝" in sent_batch["quote_prefix"] and "周末拍得怎么样" in sent_batch["quote_prefix"]

        # Every TG message ID maps individually to its WeChat item, and all 4 svr_ids (3 media + 1 caption) suppress SSE echoes
        assert store.wx_entry_for_tg(-1003001, 201, side="user") == ("wxid_alice", "wxid_alice:11", "sv_11")
        assert store.wx_entry_for_tg(-1003001, 202, side="user") == ("wxid_alice", "wxid_alice:12", "sv_12")
        assert store.wx_entry_for_tg(-1003001, 203, side="user") == ("wxid_alice", "wxid_alice:13", "sv_13")
        for sv in ("sv_11", "sv_12", "sv_13", "sv_14"):
            assert store.is_sent("wxid_alice", sv) is True

        # Incoming self-sent SSE echo for photo #2 (`sv_12`) is suppressed cleanly
        before_cnt = len(bot.sent_messages) + len(bot.sent_files)
        await core.handle_event(
            {
                "id": 99,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:12",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_12",
                    "is_sender": True,
                    "msg_type": "image",
                },
            }
        )
        assert len(bot.sent_messages) + len(bot.sent_files) == before_cnt

        # 2. Partial confirmation (1 of 3 confirmed) -> posts inline retry button; clicking retry sends ONLY remaining 2 items!
        next_mode = "partial_1"
        bot.sent_messages.clear()
        for mid, fname in ((301, "a1.jpg"), (302, "a2.jpg"), (303, "a3.jpg")):
            await core.handle_tg_outgoing(
                tg_chat=-1003001,
                tg_msg_id=mid,
                grouped_id="alb_002",
                media_kind="photo",
                media_bytes=_make_png_bytes((10, 20, 30)),
                media_filename=fname,
            )
        await asyncio.sleep(0.12)

        assert len(batch_calls) == 2
        assert store.wx_entry_for_tg(-1003001, 301, side="user") == ("wxid_alice", "wxid_alice:21", "sv_21")
        assert store.wx_entry_for_tg(-1003001, 302, side="user") is None
        warn_msg = bot.sent_messages[-1]
        assert "成功 1 项" in warn_msg["text"]
        retry_btn = warn_msg["buttons"][0][0]
        retry_data = (getattr(retry_btn, "data", None) or retry_btn.type.data).decode("utf-8")
        assert retry_data.startswith(ALBUM_RETRY_CALLBACK_PREFIX)

        next_mode = "full"
        retry_res = await core.handle_album_retry_callback(
            retry_data,
            sender_id=424242,
            chat_id=-1003001,
            msg_id=warn_msg["id"],
        )
        assert retry_res["status"] == "retried_ok"
        assert len(batch_calls) == 3
        assert [f["filename"] for f in batch_calls[2]["files"]] == ["a2.jpg", "a3.jpg"]
        assert store.wx_entry_for_tg(-1003001, 302, side="user") == ("wxid_alice", "wxid_alice:22", "sv_22")
        assert store.wx_entry_for_tg(-1003001, 303, side="user") == ("wxid_alice", "wxid_alice:23", "sv_23")
        assert any("已补发成功" in e["text"] for e in bot.edited_messages)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# Cloudflare Workers AI Whisper Voice-to-Text (`📝 转文字`) Tests
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_voice_stt_button_edit_in_place_overflow_and_errors(tmp_path: Path) -> None:
    from tg_bridge.core import VOICE_STT_CALLBACK_PREFIX

    cf_calls: list[dict[str, Any]] = []
    cf_mock_response: tuple[int, dict[str, Any]] = (
        200,
        {"success": True, "errors": [], "result": {"text": "收到 <ok> & 马上到"}},
    )

    def wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/media/"):
            return httpx.Response(200, content=b"\x02#!SILK_V3fake-silk-bytes", headers={"Content-Type": "audio/silk"})
        return httpx.Response(200, json={"ok": True})

    def cf_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        cf_calls.append({"url": str(req.url), "body": body})
        code, payload = cf_mock_response
        return httpx.Response(code, json=payload)

    store = Store(tmp_path / "bridge.db")
    store.owner = 424242
    store.link("123@chatroom", -1004001, "测试群")
    store.link("wxid_bob", -1004002, "Bob")
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wx_handler))
    cf_http = httpx.AsyncClient(transport=httpx.MockTransport(cf_handler))
    bot = FakeBot()
    cfg = _make_config(tmp_path)
    cfg.cf_account_id = "acc_test"
    cfg.cf_api_token = "tok_test"
    core = BridgeCore(config=cfg, store=store, wechat=wechat, bot=bot, user=FakeUser(), link_http_client=cf_http)

    async def _fake_silk_to_opus(raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        _ = raw
        return b"OggS-fake-opus", 5.0

    try:
        with (
            patch("tg_bridge.core.silk_to_opus", side_effect=_fake_silk_to_opus),
            patch("tg_bridge.whisper.silk_to_opus", side_effect=_fake_silk_to_opus),
        ):
            # 1. Group voice -> attaches `[📝 转文字]` button
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "123@chatroom:101",
                        "thread_id": "123@chatroom",
                        "svr_id": "sv_v101",
                        "is_group": True,
                        "sender_name": "张三 <A>",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 5.0},
                    },
                }
            )
            sent_v1 = bot.sent_files[-1]
            btn1 = sent_v1["buttons"][0][0]
            cb1 = (getattr(btn1, "data", None) or btn1.type.data).decode("utf-8")
            assert cb1 == f"{VOICE_STT_CALLBACK_PREFIX}run"

            # Non-owner click rejected
            forb = await core.handle_voice_stt_callback(
                cb1,
                sender_id=999999,
                chat_id=-1004001,
                msg_id=sent_v1["id"],
            )
            assert forb["status"] == "forbidden"
            assert cf_calls == []

            # Owner click -> calls Cloudflare Workers AI Whisper, edits caption preserving HTML bold sender!
            ok_res = await core.handle_voice_stt_callback(
                cb1,
                sender_id=424242,
                chat_id=-1004001,
                msg_id=sent_v1["id"],
            )
            assert ok_res["status"] == "done"
            assert len(cf_calls) == 1
            assert cf_calls[0]["url"].endswith("/accounts/acc_test/ai/run/@cf/openai/whisper-large-v3-turbo")
            final_edit = bot.edited_messages[-1]
            assert "<b>张三 &lt;A&gt;</b>" in final_edit["text"]
            assert "<blockquote>📝 收到 &lt;ok&gt; &amp; 马上到</blockquote>" in final_edit["text"]
            assert final_edit.get("buttons") is None

            # 2. Long transcript exceeding 1024 UTF-16 code units -> clears button & sends silent reply
            await core.handle_event(
                {
                    "id": 3,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_bob:103",
                        "thread_id": "wxid_bob",
                        "svr_id": "sv_v103",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 58.0},
                    },
                }
            )
            sent_v3 = bot.sent_files[-1]
            long_emoji_text = "😀" * 530  # 1060 UTF-16 code units (> 1024)
            cf_mock_response = (200, {"success": True, "errors": [], "result": {"text": long_emoji_text}})
            before_msgs = len(bot.sent_messages)
            ov_res = await core.handle_voice_stt_callback(
                f"{VOICE_STT_CALLBACK_PREFIX}run",
                sender_id=424242,
                chat_id=-1004002,
                msg_id=sent_v3["id"],
            )
            assert ov_res["status"] == "done"
            assert bot.edited_messages[-1].get("buttons") is None
            assert len(bot.sent_messages) == before_msgs + 1
            rep_msg = bot.sent_messages[-1]
            assert rep_msg.get("reply_to") == sent_v3["id"]
            assert rep_msg.get("silent") is True
            assert long_emoji_text in rep_msg["text"]

            # 3. Failed empty speech & upstream error -> restores `[📝 转文字]` button for retry
            await core.handle_event(
                {
                    "id": 4,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_bob:104",
                        "thread_id": "wxid_bob",
                        "svr_id": "sv_v104",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 2.0},
                    },
                }
            )
            sent_v4 = bot.sent_files[-1]
            cf_mock_response = (200, {"success": True, "errors": [], "result": {"text": ""}})
            fail_res = await core.handle_voice_stt_callback(
                f"{VOICE_STT_CALLBACK_PREFIX}run",
                sender_id=424242,
                chat_id=-1004002,
                msg_id=sent_v4["id"],
            )
            assert fail_res["status"] == "failed"
            assert "未识别到有效语音内容" in fail_res["toast"]
            assert bot.edited_messages[-1]["buttons"] is not None

            cf_mock_response = (
                401,
                {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]},
            )
            auth_res = await core.handle_voice_stt_callback(
                f"{VOICE_STT_CALLBACK_PREFIX}run",
                sender_id=424242,
                chat_id=-1004002,
                msg_id=sent_v4["id"],
            )
            assert auth_res["status"] == "error"
            assert auth_res["alert"] is True
            assert "鉴权失败" in auth_res["toast"]
            assert bot.edited_messages[-1]["buttons"] is not None
    finally:
        await core.stop()
        await cf_http.aclose()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_voice_stt_auto_modes_overflow_and_fallback(tmp_path: Path) -> None:
    from tg_bridge.core import VOICE_STT_CALLBACK_PREFIX

    # 1. Config parsing & normalization (TOML template default + boolean/string aliases)
    cfg_default = load_config(
        env={"TG_API_ID": "123", "TG_API_HASH": "hash", "TG_BOT_TOKEN": "1:tok"},
        dotenv_path=None,
        toml_path=Path("config.example.toml"),
    )
    assert cfg_default.voice_stt_auto == "non_muted"

    for raw_val, expected in (
        ("off", "off"),
        ("direct", "direct"),
        ("non_muted", "non_muted"),
        ("all", "all"),
        ("true", "all"),
        ("1", "all"),
        ("false", "off"),
        ("0", "off"),
        ("invalid_mode", "off"),
    ):
        c_norm = load_config(
            env={"TG_API_ID": "123", "TG_API_HASH": "hash", "TG_BOT_TOKEN": "1:tok", "VOICE_STT_AUTO": raw_val},
            dotenv_path=None,
            toml_path=tmp_path / "missing.toml",
        )
        assert c_norm.voice_stt_auto == expected

    cf_calls: list[dict[str, Any]] = []
    stt_gate = asyncio.Event()
    stt_gate.set()
    stt_entered = asyncio.Event()
    cf_mock_response: tuple[int, dict[str, Any]] = (
        200,
        {"success": True, "errors": [], "result": {"text": "自动转写内容 <OK>"}},
    )

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/media/"):
            return httpx.Response(200, content=b"\x02#!SILK_V3fake-silk-bytes", headers={"Content-Type": "audio/silk"})
        return httpx.Response(200, json={"ok": True})

    class _AsyncCfTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            cf_calls.append({"url": str(req.url), "body": body})
            stt_entered.set()
            await stt_gate.wait()
            code, payload = cf_mock_response
            return httpx.Response(code, json=payload)

    store = Store(tmp_path / "bridge.db")
    store.owner = 424242
    store.link("wxid_bob", -1004101, "Bob")
    store.link("unmuted@chatroom", -1004103, "工作群")
    store.link("muted@chatroom", -1004104, "免打扰水群")
    store.link("gh_news", -1004105, "新闻公众号")

    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(_wx_handler))
    cf_http = httpx.AsyncClient(transport=_AsyncCfTransport())
    bot = FakeBot()
    user = FakeUser()
    cfg = _make_config(tmp_path)
    cfg.voice_stt_auto = "non_muted"
    cfg.cf_account_id = "acc_auto"
    cfg.cf_api_token = "tok_auto"
    core = BridgeCore(config=cfg, store=store, wechat=wechat, bot=bot, user=user, link_http_client=cf_http)
    core._mark_user_authorized()

    async def _fake_silk_to_opus(raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        _ = raw
        return b"OggS-fake-opus", 4.0

    try:
        with (
            patch("tg_bridge.core.silk_to_opus", side_effect=_fake_silk_to_opus),
            patch("tg_bridge.whisper.silk_to_opus", side_effect=_fake_silk_to_opus),
        ):
            # 2. Direct chat incoming voice (`non_muted`) -> delivered immediately with `⏳ 转写中…`,
            #    then edits caption in-place and updates reply snippet!
            stt_gate.clear()
            stt_entered.clear()
            await core.handle_event(
                {
                    "id": 10,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_bob:201",
                        "thread_id": "wxid_bob",
                        "svr_id": "sv_a201",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 4.0},
                    },
                }
            )
            sent_direct = bot.sent_files[-1]
            init_btn = sent_direct["buttons"][0][0]
            init_cb = (getattr(init_btn, "data", None) or init_btn.type.data).decode("utf-8")
            assert init_cb == f"{VOICE_STT_CALLBACK_PREFIX}busy"

            await asyncio.wait_for(stt_entered.wait(), timeout=2.0)

            # Tapping while auto-STT is running returns friendly busy toast without duplicate request
            busy_tap = await core.handle_voice_stt_callback(
                f"{VOICE_STT_CALLBACK_PREFIX}run",
                sender_id=424242,
                chat_id=-1004101,
                msg_id=sent_direct["id"],
            )
            assert busy_tap["status"] == "busy"
            assert len(cf_calls) == 1

            stt_gate.set()
            await core.wait_background_tasks(timeout=3.0)
            assert bot.edited_messages[-1]["msg_id"] == sent_direct["id"]
            assert bot.edited_messages[-1]["text"] == "<blockquote>📝 自动转写内容 &lt;OK&gt;</blockquote>"
            assert bot.edited_messages[-1].get("buttons") is None
            assert core._msg_snippets.get((-1004101, sent_direct["id"])) == ("", "自动转写内容 <OK>")

            # 3. Unmuted group voice (`non_muted`) -> auto-transcribes & preserves bold sender header
            cf_mock_response = (200, {"success": True, "errors": [], "result": {"text": "群语音纪要"}})
            await core.handle_event(
                {
                    "id": 13,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "unmuted@chatroom:202",
                        "thread_id": "unmuted@chatroom",
                        "svr_id": "sv_a202",
                        "is_group": True,
                        "is_muted": False,
                        "sender_name": "王五 <B>",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 3.0},
                    },
                }
            )
            await core.wait_background_tasks(timeout=3.0)
            assert len(cf_calls) == 2
            assert "<b>王五 &lt;B&gt;</b>" in bot.edited_messages[-1]["text"]
            assert "<blockquote>📝 群语音纪要</blockquote>" in bot.edited_messages[-1]["text"]

            # 4. Muted group, self-sent (`is_sender=True`), and OA (`gh_*`) are skipped under `non_muted`
            for eid, payload in (
                (
                    14,
                    {
                        "msg_uid": "muted@chatroom:203",
                        "thread_id": "muted@chatroom",
                        "svr_id": "sv_a203",
                        "is_group": True,
                        "is_muted": True,
                        "sender_name": "路人",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 3.0},
                    },
                ),
                (
                    15,
                    {
                        "msg_uid": "wxid_bob:204",
                        "thread_id": "wxid_bob",
                        "svr_id": "sv_a204",
                        "is_sender": True,
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 2.0},
                    },
                ),
                (
                    16,
                    {
                        "msg_uid": "gh_news:205",
                        "thread_id": "gh_news",
                        "svr_id": "sv_a205",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 5.0},
                    },
                ),
            ):
                await core.handle_event({"id": eid, "type": "message.created", "data": payload})
            await core.wait_background_tasks(timeout=2.0)
            assert len(cf_calls) == 2
            # Muted group keeps manual `[📝 转文字]` button for on-demand click
            muted_sent = bot.sent_files[-2]
            muted_cb = (getattr(muted_sent["buttons"][0][0], "data", None) or muted_sent["buttons"][0][0].type.data).decode("utf-8")
            assert muted_cb == f"{VOICE_STT_CALLBACK_PREFIX}run"

            # 5. `direct` skips unmuted groups; `all` transcribes muted groups
            cfg.voice_stt_auto = "direct"
            await core.handle_event(
                {
                    "id": 17,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "unmuted@chatroom:206",
                        "thread_id": "unmuted@chatroom",
                        "svr_id": "sv_a206",
                        "is_group": True,
                        "is_muted": False,
                        "sender_name": "王五",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 3.0},
                    },
                }
            )
            await core.wait_background_tasks(timeout=2.0)
            assert len(cf_calls) == 2

            cfg.voice_stt_auto = "all"
            cf_mock_response = (200, {"success": True, "errors": [], "result": {"text": "水群也自动转了"}})
            await core.handle_event(
                {
                    "id": 18,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "muted@chatroom:207",
                        "thread_id": "muted@chatroom",
                        "svr_id": "sv_a207",
                        "is_group": True,
                        "is_muted": True,
                        "sender_name": "路人",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 3.0},
                    },
                }
            )
            await core.wait_background_tasks(timeout=3.0)
            assert len(cf_calls) == 3
            assert "水群也自动转了" in bot.edited_messages[-1]["text"]

            # 6. Error fallback restores manual `[📝 转文字]` button, and >1024 overflow sends silent reply
            cf_mock_response = (
                401,
                {"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]},
            )
            await core.handle_event(
                {
                    "id": 19,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_bob:208",
                        "thread_id": "wxid_bob",
                        "svr_id": "sv_a208",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 2.0},
                    },
                }
            )
            await core.wait_background_tasks(timeout=3.0)
            fb_edit = bot.edited_messages[-1]
            assert fb_edit["msg_id"] == bot.sent_files[-1]["id"]
            fb_cb = (getattr(fb_edit["buttons"][0][0], "data", None) or fb_edit["buttons"][0][0].type.data).decode("utf-8")
            assert fb_cb == f"{VOICE_STT_CALLBACK_PREFIX}run"

            long_text = "😀" * 530
            cf_mock_response = (200, {"success": True, "errors": [], "result": {"text": long_text}})
            before_replies = len(bot.sent_messages)
            await core.handle_event(
                {
                    "id": 20,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_bob:209",
                        "thread_id": "wxid_bob",
                        "svr_id": "sv_a209",
                        "msg_type": "voice",
                        "media": {"available": True, "duration_sec": 55.0},
                    },
                }
            )
            await core.wait_background_tasks(timeout=3.0)
            assert bot.edited_messages[-1].get("buttons") is None
            assert len(bot.sent_messages) == before_replies + 1
            assert bot.sent_messages[-1]["reply_to"] == bot.sent_files[-1]["id"]
            assert bot.sent_messages[-1]["silent"] is True
            assert long_text in bot.sent_messages[-1]["text"]
    finally:
        stt_gate.set()
        await core.stop()
        await cf_http.aclose()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# Native Telegram Forward Recognition, Source Restoration & Multi-Merge Tests
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_tg_native_forward_restore_pillow_cards_and_multi_merge_batch(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    sent_texts: list[dict[str, Any]] = []
    sent_medias: list[dict[str, Any]] = []
    sent_batches: list[list[str]] = []

    wcdb_items: dict[str, dict[str, Any]] = {
        "src_grp@chatroom:21": {
            "msg_uid": "src_grp@chatroom:21",
            "thread_id": "src_grp@chatroom",
            "svr_id": "sv_link_21",
            "is_group": True,
            "sender_name": "产品阿珍",
            "create_time": 1735020060,
            "msg_type": "link",
            "link": {
                "title": "2026 年度路线图",
                "description": "核心里程碑汇总",
                "url": "https://mp.weixin.qq.com/s/roadmap2026",
            },
        },
        "src_grp@chatroom:22": {
            "msg_uid": "src_grp@chatroom:22",
            "thread_id": "src_grp@chatroom",
            "svr_id": "sv_txt_22",
            "is_group": True,
            "sender_name": "产品阿珍",
            "create_time": 1735020120,
            "msg_type": "text",
            "text": "大家看下上面这篇文档",
        },
        "src_grp@chatroom:23": {
            "msg_uid": "src_grp@chatroom:23",
            "thread_id": "src_grp@chatroom",
            "svr_id": "sv_img_23",
            "is_group": True,
            "sender_name": "研发阿强",
            "create_time": 1735020180,
            "msg_type": "image",
            "media": {"available": True, "filename": "arch_hd.png", "mime": "image/png"},
        },
    }
    orig_hd_png = _make_png_bytes((12, 210, 95))

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/messages/item":
            uid = req.url.params.get("msg_uid", "")
            item = wcdb_items.get(uid)
            if item is None:
                return httpx.Response(404, json={"ok": False, "error": "not_found", "message": "missing"})
            return httpx.Response(200, json={"ok": True, "item": item})
        if req.url.path == "/v1/media/src_grp@chatroom:23":
            return httpx.Response(200, content=orig_hd_png, headers={"Content-Type": "image/png"})
        if req.url.path == "/v1/send/text":
            body = json.loads(req.content.decode("utf-8"))
            sent_texts.append(body)
            idx = len(sent_texts)
            return httpx.Response(
                200,
                json={"ok": True, "local_id": 500 + idx, "svr_id": f"out_txt_{idx}", "msg_uid": f"{body['thread_id']}:{500 + idx}"},
            )
        if req.url.path == "/v1/send/media":
            body = json.loads(req.content.decode("utf-8")) if not req.headers.get("content-type", "").startswith("multipart/") else {"thread_id": "wxid_dest"}
            sent_medias.append(body)
            idx = len(sent_medias)
            return httpx.Response(
                200,
                json={"ok": True, "local_id": 600 + idx, "svr_id": f"out_med_{idx}", "msg_uid": f"wxid_dest:{600 + idx}"},
            )
        if req.url.path == "/v1/send/media_batch":
            body = json.loads(req.content.decode("utf-8"))
            files = body.get("files") or []
            names = [Path(f["file_path"] if isinstance(f, dict) else f).name for f in files]
            sent_batches.append(names)
            items = [
                {"local_id": 700 + i, "svr_id": f"out_bat_{i}", "msg_uid": f"{body['thread_id']}:{700 + i}"}
                for i in range(1, len(files) + 1)
            ]
            return httpx.Response(
                200,
                json={"ok": True, "total": len(files), "confirmed_count": len(files), "partial": False, "items": items},
            )
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "fwd.db")
    store.owner = 42
    src_chat = -1008101
    dest_chat = -1008102
    store.link("src_grp@chatroom", src_chat, "👥 产品研发群")
    store.link("wxid_dest", dest_chat, "老王")

    staging = tmp_path / "staging"
    staging.mkdir()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", staging_dir=staging, transport=httpx.MockTransport(handler))
    bot = FakeBot()
    user = FakeUser()
    cfg = _make_config(tmp_path)
    cfg.render_image_cards = True
    cfg.tg_forward_window_sec = 0.05
    cfg.tg_forward_max_wait_sec = 0.3
    core = BridgeCore(config=cfg, store=store, wechat=wechat, bot=bot, user=user)

    def _mk_fwd_event(
        *,
        msg_id: int,
        raw_text: str,
        fwd_date_ts: int,
        from_user_id: int | None = None,
        from_name: str | None = None,
        media: Any = None,
        photo: Any = None,
        saved_from_chat_id: int | None = None,
        saved_from_msg_id: int | None = None,
    ) -> Any:
        from_id = types.PeerUser(from_user_id) if from_user_id is not None else None
        saved_peer = None
        if saved_from_chat_id is not None:
            s = str(saved_from_chat_id)
            if s.startswith("-100"):
                saved_peer = types.PeerChannel(int(s[4:]))
        fwd_hdr = SimpleNamespace(
            date=datetime.fromtimestamp(fwd_date_ts, tz=UTC),
            from_id=from_id,
            from_name=from_name,
            saved_from_peer=saved_peer,
            saved_from_msg_id=saved_from_msg_id,
            channel_post=None,
        )
        msg_ns = SimpleNamespace(
            id=msg_id,
            action=None,
            sender_id=42,
            raw_text=raw_text,
            message=raw_text,
            fwd_from=fwd_hdr,
            reply_to=None,
            grouped_id=None,
            geo=None,
            voice=None,
            sticker=None,
            photo=photo,
            video=None,
            document=None,
            media=media,
        )
        return SimpleNamespace(chat_id=dest_chat, sender_id=42, is_private=False, message=msg_ns)

    try:
        # Index three bridged messages in `src_grp@chatroom` (simulating Pillow link card photo, group text, and image)
        store.map_message(src_chat, "bot", 301, "src_grp@chatroom", "src_grp@chatroom:21", "sv_link_21")
        store.index_tg_forward(
            src_chat,
            "bot",
            301,
            tg_date=1735020060,
            sender_kind="bot",
            media_uid="photo:990301",
            text_hash="",
            wx_thread="src_grp@chatroom",
            wx_msg="src_grp@chatroom:21",
            wx_server="sv_link_21",
        )
        store.map_message(src_chat, "bot", 302, "src_grp@chatroom", "src_grp@chatroom:22", "sv_txt_22")
        store.index_tg_forward(
            src_chat,
            "bot",
            302,
            tg_date=1735020120,
            sender_kind="bot",
            media_uid="",
            text_hash=store.normalize_fwd_text_hash("产品阿珍\n大家看下上面这篇文档"),
            wx_thread="src_grp@chatroom",
            wx_msg="src_grp@chatroom:22",
            wx_server="sv_txt_22",
        )
        store.map_message(src_chat, "bot", 303, "src_grp@chatroom", "src_grp@chatroom:23", "sv_img_23")
        store.index_tg_forward(
            src_chat,
            "bot",
            303,
            tg_date=1735020180,
            sender_kind="bot",
            media_uid="photo:990303",
            text_hash="",
            wx_thread="src_grp@chatroom",
            wx_msg="src_grp@chatroom:23",
            wx_server="sv_img_23",
        )

        # 1. Single forward of a bridged Pillow 800px Link Card photo -> MUST restore real clickable URL via send_text,
        #    and NEVER upload the `link_card.png` screenshot via send_media!
        card_media = types.MessageMediaPhoto(photo=SimpleNamespace(id=990301))
        await core.handle_telethon_outgoing_event(
            _mk_fwd_event(
                msg_id=401,
                raw_text="产品阿珍",
                fwd_date_ts=1735020060,
                from_user_id=999999,  # FakeBot.get_me().id
                media=card_media,
                photo=SimpleNamespace(id=990301),
            )
        )
        await core.flush_tg_forwards(dest_chat, 0)
        assert len(sent_medias) == 0
        assert len(sent_texts) == 1
        assert "2026 年度路线图" in sent_texts[-1]["text"]
        assert "https://mp.weixin.qq.com/s/roadmap2026" in sent_texts[-1]["text"]
        assert store.is_sent("wxid_dest", "out_txt_1") is True

        # 2. Single external forward starting with `//` (code comment) -> NOT swallowed as internal note!
        sent_texts.clear()
        await core.handle_telethon_outgoing_event(
            _mk_fwd_event(
                msg_id=402,
                raw_text="// external forwarded code snippet",
                fwd_date_ts=1735020200,
                from_name="Rust Daily",
            )
        )
        await core.flush_tg_forwards(dest_chat, 0)
        assert len(sent_texts) == 1
        assert sent_texts[-1]["text"] == "// external forwarded code snippet"

        # 3. Multi-select forward (3 bridged items: link card + group text + image) ->
        #    debounced into ONE structured `📋 群聊的聊天记录` merged text + ONE original WeChat image send!
        sent_texts.clear()
        sent_medias.clear()
        sent_batches.clear()
        img_media = types.MessageMediaPhoto(photo=SimpleNamespace(id=990303))
        await core.handle_telethon_outgoing_event(
            _mk_fwd_event(
                msg_id=410,
                raw_text="产品阿珍",
                fwd_date_ts=1735020060,
                from_user_id=999999,
                media=card_media,
                photo=SimpleNamespace(id=990301),
            )
        )
        await core.handle_telethon_outgoing_event(
            _mk_fwd_event(
                msg_id=411,
                raw_text="产品阿珍\n大家看下上面这篇文档",
                fwd_date_ts=1735020120,
                from_user_id=999999,
            )
        )
        await core.handle_telethon_outgoing_event(
            _mk_fwd_event(
                msg_id=412,
                raw_text="研发阿强",
                fwd_date_ts=1735020180,
                from_user_id=999999,
                media=img_media,
                photo=SimpleNamespace(id=990303),
            )
        )
        await asyncio.sleep(0.14)

        assert len(sent_texts) == 1
        merged_body = sent_texts[0]["text"]
        assert "聊天记录" in merged_body
        assert "产品阿珍" in merged_body
        assert "https://mp.weixin.qq.com/s/roadmap2026" in merged_body
        assert "大家看下上面这篇文档" in merged_body
        assert "研发阿强" in merged_body
        assert len(sent_batches) == 1
        assert sent_batches[0] == ["arch_hd.png"]

        # 4. Multi-select external Telegram forwards (2 external channel/friend messages) ->
        #    merged into ONE structured `📋 转发的聊天记录` message instead of 2 separate spam messages!
        sent_texts.clear()
        await core.handle_telethon_outgoing_event(
            _mk_fwd_event(
                msg_id=420,
                raw_text="第一条外部资讯",
                fwd_date_ts=1735020300,
                from_name="Tech News",
            )
        )
        await core.handle_telethon_outgoing_event(
            _mk_fwd_event(
                msg_id=421,
                raw_text="/release v2.0 已上线",
                fwd_date_ts=1735020360,
                from_name="Alice TG",
            )
        )
        await asyncio.sleep(0.14)

        assert len(sent_texts) == 1
        ext_merged = sent_texts[0]["text"]
        assert "转发的聊天记录" in ext_merged
        assert "Tech News" in ext_merged and "第一条外部资讯" in ext_merged
        assert "Alice TG" in ext_merged and "/release v2.0 已上线" in ext_merged
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_history_webapp_controller_avatars_remarks_dates_and_submedia_proxy(tmp_path: Path) -> None:
    import hashlib
    import hmac
    import json
    import time
    from urllib.parse import urlencode

    bot_token = "123456:ABCDEF_history_secret_token"
    owner_id = 777001
    bob_avatar = _make_png_bytes((36, 130, 220))
    zhen_avatar = _make_png_bytes((220, 110, 40))
    stranger_avatar = _make_png_bytes((80, 180, 95))
    sub_img_png = _make_png_bytes((240, 90, 90))
    sub_vid_mp4 = b"\x00\x00\x00\x18ftypmp42_history_video_stream_payload_0123456789"
    sub_pdf_raw = b"%PDF-1.7-nested-attachment-bytes"

    def _make_tg_init_data(uid: int, token: str) -> str:
        now_s = str(int(time.time()))
        user_s = json.dumps({"id": uid, "first_name": "Owner"}, separators=(",", ":"))
        pairs = [("auth_date", now_s), ("query_id", "AAHdF6IQAAAAAN0XohDhrOrc"), ("user", user_s)]
        check = "\n".join(f"{k}={v}" for k, v in sorted(pairs))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        sig = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        return urlencode([*pairs, ("hash", sig)])

    def _wechatd_handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/v1/status":
            return httpx.Response(
                200,
                json={"ok": True, "wechat_state": "online", "self_wxid": "wxid_me", "self_nickname": "我自己"},
            )
        if p == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "contacts": [
                        {
                            "wxid": "wxid_bob",
                            "alias": "bob_wx",
                            "nickname": "Bob",
                            "remark": "老鲍",
                            "is_group": False,
                            "is_official_account": False,
                            "avatar_url": "",
                        },
                        {
                            "wxid": "wxid_zhen@openim",
                            "alias": "",
                            "nickname": "阿珍",
                            "remark": "产品阿珍",
                            "is_group": False,
                            "is_official_account": False,
                            "is_wecom": True,
                            "organization": "企微科技",
                            "avatar_url": "",
                        },
                        {
                            "wxid": "room88@chatroom",
                            "alias": "",
                            "nickname": "核心研发群",
                            "remark": "",
                            "is_group": True,
                            "is_official_account": False,
                        },
                    ],
                },
            )
        if p in ("/v1/groups/room88@chatroom/members", "/v1/groups/room88%40chatroom/members"):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "room_id": "room88@chatroom",
                    "title": "核心研发群",
                    "members": [
                        {"wxid": "wxid_bob", "nickname": "Bob", "display_name": "群主Bob"},
                    ],
                },
            )
        if p == "/v1/avatars/wxid_bob":
            return httpx.Response(200, content=bob_avatar, headers={"Content-Type": "image/png"})
        if p in ("/v1/avatars/wxid_zhen@openim", "/v1/avatars/wxid_zhen%40openim"):
            return httpx.Response(200, content=zhen_avatar, headers={"Content-Type": "image/png"})
        if p in (
            "/v1/history/room88@chatroom:55/items/0/media",
            "/v1/history/room88%40chatroom%3A55/items/0/media",
        ):
            return httpx.Response(200, content=sub_img_png, headers={"Content-Type": "image/png"})
        if p in (
            "/v1/history/room88@chatroom:55/items/1/media",
            "/v1/history/room88%40chatroom%3A55/items/1/media",
        ):
            rng = req.headers.get("Range", "")
            if rng == "bytes=0-15":
                return httpx.Response(
                    206,
                    content=sub_vid_mp4[:16],
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Range": f"bytes 0-15/{len(sub_vid_mp4)}",
                        "Content-Length": "16",
                    },
                )
            return httpx.Response(200, content=sub_vid_mp4, headers={"Content-Type": "video/mp4"})
        if p in (
            "/v1/history/room88@chatroom:55/items/2_0/media",
            "/v1/history/room88%40chatroom%3A55/items/2_0/media",
        ):
            return httpx.Response(200, content=sub_pdf_raw, headers={"Content-Type": "application/pdf"})
        return httpx.Response(404, json={"ok": False, "error": "not_found"})

    store = Store(str(tmp_path / "bridge_hist_web.db"))
    store.owner = owner_id
    wechat = WeChatdClient(transport=httpx.MockTransport(_wechatd_handler), token="tok")
    bot = FakeBot()
    user = FakeUser()
    cfg = _make_config(tmp_path)
    cfg.tg_bot_token = bot_token
    cfg.owner_chat_id = owner_id
    cfg.web_app_url = "https://reader.example.com"
    cfg.web_app_listen = "127.0.0.1:0"

    def _link_handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://wx.qlogo.cn/mmhead/stranger_ext_132":
            return httpx.Response(200, content=stranger_avatar, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    link_http = httpx.AsyncClient(transport=httpx.MockTransport(_link_handler))
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=wechat,
        bot=bot,
        user=user,
        link_http_client=link_http,
    )
    reader = core.reader

    ch_payload = {
        "title": "跨天项目聊天记录",
        "desc": "",
        "items": [
            {
                "data_id": "img_1",
                "sender": "Bob",
                "time": "2026-12-27 23:45",
                "timestamp": 1798386300,
                "type": "image",
                "content": "[图片]",
            },
            {
                "data_id": "vid_2",
                "sender": "阿珍@企微科技",
                "time": "2026-12-28 09:15",
                "timestamp": 1798420500,
                "type": "video",
                "content": "[视频]",
                "duration_sec": 37,
            },
            {
                "data_id": "rec_3",
                "sender": "路人甲",
                "avatar_url": "https://wx.qlogo.cn/mmhead/stranger_ext_132",
                "time": "2026-12-28 09:20",
                "timestamp": 1798420800,
                "type": "chat_history",
                "content": "[聊天记录] 附件子记录",
                "nested_title": "附件子记录",
                "nested_items": [
                    {
                        "data_id": "pdf_3_0",
                        "sender": "Bob",
                        "sender_id": "wxid_bob",
                        "time": "2026-12-28 09:00",
                        "timestamp": 1798419600,
                        "type": "file",
                        "title": "技术方案.pdf",
                        "ext": "pdf",
                        "size": 32,
                        "content": "技术方案.pdf",
                    }
                ],
            },
        ],
    }
    hid = store.history_id(
        "room88@chatroom:55",
        "room88@chatroom",
        "99555",
        source_json=json.dumps(ch_payload, ensure_ascii=False),
    )

    await reader.start()
    assert reader.bound_port is not None
    base = f"http://127.0.0.1:{reader.bound_port}"
    try:
        signed_url = reader.build_history_url(hid)
        assert signed_url is not None and f"/history/{hid}?sig=" in signed_url
        sig = signed_url.split("?sig=", 1)[1]

        async with httpx.AsyncClient(follow_redirects=False) as cli:
            # 1. Shell page returns CSP-hardened Mini App HTML
            r_shell = await cli.get(f"{base}/history/{hid}?sig={sig}")
            assert r_shell.status_code == 200
            assert "Content-Security-Policy" in r_shell.headers
            assert "topTitle" in r_shell.text and "avatar-box" in r_shell.text

            # 2. Unauthenticated & non-owner initData rejected with 403
            r_noauth = await cli.post(f"{base}/history/{hid}/data", json={})
            assert r_noauth.status_code == 403
            r_intruder = await cli.post(
                f"{base}/history/{hid}/data",
                json={"initData": _make_tg_init_data(999999, bot_token)},
            )
            assert r_intruder.status_code == 403

            # 3. Valid owner initData (and signed URL sig) returns enriched history payload
            r_data = await cli.post(
                f"{base}/history/{hid}/data",
                json={"initData": _make_tg_init_data(owner_id, bot_token)},
            )
            assert r_data.status_code == 200
            data = r_data.json()
            assert data["title"] == "跨天项目聊天记录"
            assert data["dateText"] == "2026年12月27日 至 2026年12月28日"
            assert data["multiDay"] is True
            assert len(data["items"]) == 3

            it0, it1, it2 = data["items"]
            assert it0["sender"] == "Bob (老鲍)"
            assert it0["senderId"] == "wxid_bob"
            assert it0["timeText"] == "12月27日 23:45"
            assert it0["kind"] == "image"
            assert it0["mediaUrl"] and it0["thumbUrl"]

            assert it1["sender"] == "阿珍@企微科技 (产品阿珍)"
            assert it1["senderId"] == "wxid_zhen@openim"
            assert it1["timeText"] == "12月28日 09:15"
            assert it1["kind"] == "video"
            assert it1["durationSeconds"] == 37

            assert it2["sender"] == "路人甲"
            assert it2["avatarUrl"]  # Opaque proxy URL backed by XML <sourceheadurl>
            assert it2["nestedTitle"] == "附件子记录"
            assert it2["nestedDateText"] == "2026年12月28日"
            nested0 = it2["nestedItems"][0]
            assert nested0["sender"] == "Bob (老鲍)"
            assert nested0["timeText"] == "09:00"
            assert nested0["kind"] == "file"
            assert nested0["fileExt"] == "pdf"
            assert "dl=1" in nested0["fileUrl"]

            # 4. Avatar proxy enforces ticket & serves contact, WeCom, and XML <sourceheadurl> avatars
            r_av_forbid = await cli.get(f"{base}/history/{hid}/avatar/wxid_bob?ticket=bad")
            assert r_av_forbid.status_code == 403
            r_av_bob = await cli.get(f"{base}{it0['avatarUrl']}")
            assert r_av_bob.status_code == 200 and r_av_bob.content == bob_avatar
            r_av_zhen = await cli.get(f"{base}{it1['avatarUrl']}")
            assert r_av_zhen.status_code == 200 and r_av_zhen.content == zhen_avatar
            r_av_ext = await cli.get(f"{base}{it2['avatarUrl']}")
            assert r_av_ext.status_code == 200 and r_av_ext.content == stranger_avatar

            # 5. Sub-media proxy streams image, HTTP 206 Range video, and downloadable nested PDF
            r_img = await cli.get(f"{base}{it0['mediaUrl']}")
            assert r_img.status_code == 200 and r_img.content == sub_img_png

            r_vid = await cli.get(f"{base}{it1['mediaUrl']}", headers={"Range": "bytes=0-15"})
            assert r_vid.status_code == 206
            assert r_vid.headers["Content-Range"] == f"bytes 0-15/{len(sub_vid_mp4)}"
            assert r_vid.content == sub_vid_mp4[:16]

            r_pdf = await cli.get(f"{base}{nested0['fileUrl']}")
            assert r_pdf.status_code == 200
            assert "attachment" in r_pdf.headers.get("Content-Disposition", "")
            assert r_pdf.content == sub_pdf_raw

        # 6. Offline fallback HTML also uses the upgraded WeChat-authentic avatar + date + nested-card UI
        offline_html = render_chat_history_html(ch_payload).decode("utf-8")
        assert "avatar-badge" in offline_html
        assert "2026年12月27日 至 2026年12月28日" in offline_html
        assert "nested-card" in offline_html
    finally:
        await core.stop()
        await link_http.aclose()
        await wechat.close()
        store.close()


async def test_outgoing_location_datum_reverse_geocoding_venue_reply_and_forward(tmp_path: Path) -> None:
    import json
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from tg_bridge.geocoding import (
        ReverseGeocoder,
        build_tencent_map_marker_url,
        gcj02_to_wgs84,
        in_gcj02_region,
        wgs84_to_gcj02,
    )

    # 1. Datum boundary & round-trip precision
    sh_wgs = (31.223100, 121.445200)
    sh_gcj = wgs84_to_gcj02(*sh_wgs)
    assert in_gcj02_region(*sh_wgs) is True
    assert abs(sh_gcj[0] - sh_wgs[0]) > 0.001 or abs(sh_gcj[1] - sh_wgs[1]) > 0.001
    rt_wgs = gcj02_to_wgs84(*sh_gcj)
    assert abs(rt_wgs[0] - sh_wgs[0]) < 1e-5 and abs(rt_wgs[1] - sh_wgs[1]) < 1e-5

    # Taiwan & Tokyo must NOT be shifted
    taipei = (25.033964, 121.564468)
    tokyo = (35.681236, 139.767125)
    assert in_gcj02_region(*taipei) is False and wgs84_to_gcj02(*taipei) == taipei
    assert in_gcj02_region(*tokyo) is False and wgs84_to_gcj02(*tokyo) == tokyo

    # WGS-84 input must be shifted to GCJ-02 inside Tencent Map marker URL
    marker_from_wgs = build_tencent_map_marker_url(*sh_wgs, coord_system="wgs84")
    assert f"coord:{sh_gcj[0]:.6f},{sh_gcj[1]:.6f}" in marker_from_wgs
    assert "apis.map.qq.com/uri/v1/marker" in marker_from_wgs

    # 2. ReverseGeocoder: GCJ-02 -> WGS-84 de-shift for Nominatim + LRU cache + sub-provincial city recovery
    nominatim_calls: list[tuple[float, float]] = []

    def _geo_transport_handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "nominatim.openstreetmap.org":
            q_lat = float(req.url.params["lat"])
            q_lon = float(req.url.params["lon"])
            nominatim_calls.append((q_lat, q_lon))
            return httpx.Response(
                200,
                json={
                    "name": "静安嘉里中心",
                    "display_name": "静安嘉里中心, 1515, 南京西路, 静安寺街道, 静安区, 上海市, 200040, 中国",
                    "address": {
                        "amenity": "静安嘉里中心",
                        "house_number": "1515",
                        "road": "南京西路",
                        "suburb": "静安寺街道",
                        "city": "静安区",
                        "state": "上海市",
                        "country_code": "cn",
                    },
                },
            )
        return httpx.Response(503)

    sent_texts: list[dict[str, Any]] = []

    def _wxd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/text":
            body = json.loads(req.content.decode("utf-8"))
            sent_texts.append(body)
            idx = len(sent_texts)
            return httpx.Response(200, json={"ok": True, "msg_uid": f"wxid_bob:{idx}", "svr_id": f"sv_{idx}"})
        if req.url.path == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "contacts": [
                        {
                            "wxid": "wxid_bob",
                            "alias": "",
                            "nickname": "Bob",
                            "remark": "老鲍",
                            "is_group": False,
                            "is_official_account": False,
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "loc_out.db")
    store.owner = 42
    tg_chat = -10090901
    store.link("wxid_bob", tg_chat, "老鲍")
    wechat = WeChatdClient(transport=httpx.MockTransport(_wxd_handler), token="tok")
    bot = FakeBot()
    user = FakeUser()
    cfg = _make_config(tmp_path)
    cfg.location_coord_system = "gcj02"
    cfg.location_reverse_geocode = True
    cfg.location_map_link = True
    cfg.tg_forward_window_sec = 0.05

    geocoder = ReverseGeocoder(transport=httpx.MockTransport(_geo_transport_handler))
    core = BridgeCore(config=cfg, store=store, wechat=wechat, bot=bot, user=user, geocoder=geocoder)
    try:
        # Case A: Plain Geo pin (no venue) -> Nominatim queried with de-shifted WGS-84, cached on 2nd send!
        await core.handle_tg_outgoing(
            tg_chat=tg_chat,
            tg_msg_id=801,
            media_kind="location",
            location=(sh_gcj[0], sh_gcj[1], ""),
        )
        await core.handle_tg_outgoing(
            tg_chat=tg_chat,
            tg_msg_id=802,
            media_kind="location",
            location=(sh_gcj[0], sh_gcj[1], ""),
        )
        assert len(nominatim_calls) == 1
        assert abs(nominatim_calls[0][0] - sh_wgs[0]) < 1e-4
        assert abs(nominatim_calls[0][1] - sh_wgs[1]) < 1e-4
        assert len(sent_texts) == 2
        first_loc = sent_texts[0]["text"]
        assert "📍 静安嘉里中心" in first_loc
        assert "上海市静安区静安寺街道南京西路1515号" in first_loc
        assert f"https://apis.map.qq.com/uri/v1/marker?marker=coord:{sh_gcj[0]:.6f},{sh_gcj[1]:.6f}&referer=wx" in first_loc

        # Case B: Telegram Venue with both title + address AND reply quote -> preserves venue.address + quote_prefix without calling geocoder!
        sent_texts.clear()
        venue_msg = SimpleNamespace(
            id=803,
            action=None,
            via_bot_id=None,
            sender_id=42,
            raw_text="",
            message="",
            fwd_from=None,
            reply_to=SimpleNamespace(reply_to_msg_id=700, reply_to_top_id=None, forum_topic=False),
            grouped_id=None,
            geo=SimpleNamespace(lat=sh_gcj[0], long=sh_gcj[1]),
            venue=SimpleNamespace(title="上海虹桥站", address="上海市闵行区申贵路1500号"),
            voice=None,
            sticker=None,
            photo=None,
            video=None,
            document=None,
            media=None,
        )

        async def _get_reply() -> Any:
            return SimpleNamespace(raw_text="今晚几点在哪里碰头？", sender=SimpleNamespace(first_name="老鲍", last_name=""))

        venue_ev = SimpleNamespace(
            chat_id=tg_chat,
            sender_id=42,
            is_private=False,
            message=venue_msg,
            get_reply_message=_get_reply,
        )
        await core.handle_telethon_outgoing_event(venue_ev)
        assert len(nominatim_calls) == 1  # Zero new geocoder calls when Venue already has title
        assert len(sent_texts) == 1
        assert "📍 上海虹桥站" in sent_texts[0]["text"]
        assert "上海市闵行区申贵路1500号" in sent_texts[0]["text"]
        assert "apis.map.qq.com/uri/v1/marker" in sent_texts[0]["text"]
        assert "今晚几点在哪里碰头？" in sent_texts[0]["quote_prefix"]

        # Case C: Forwarded external Telegram Geo pin -> reverse-geocoded + Tencent Map link inside ForwardAggregator!
        sent_texts.clear()
        fwd_geo_msg = SimpleNamespace(
            id=804,
            action=None,
            via_bot_id=None,
            sender_id=42,
            raw_text="",
            message="",
            fwd_from=SimpleNamespace(
                date=datetime.fromtimestamp(1798425000, tz=UTC),
                from_id=None,
                from_name="户外领队",
                saved_from_peer=None,
                saved_from_msg_id=None,
                channel_post=None,
            ),
            reply_to=None,
            grouped_id=None,
            geo=SimpleNamespace(lat=sh_gcj[0], long=sh_gcj[1]),
            venue=None,
            voice=None,
            sticker=None,
            photo=None,
            video=None,
            document=None,
            media=None,
        )
        await core.handle_telethon_outgoing_event(
            SimpleNamespace(chat_id=tg_chat, sender_id=42, is_private=False, message=fwd_geo_msg)
        )
        await core.flush_tg_forwards(tg_chat, 0)
        assert len(sent_texts) == 1
        assert "静安嘉里中心" in sent_texts[0]["text"]
        assert "apis.map.qq.com/uri/v1/marker" in sent_texts[0]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_cleared_chat_reused_msg_uid_with_new_svr_id_is_not_dropped_by_seen_or_echo(tmp_path: Path) -> None:
    """When a WeChat chat (e.g. `filehelper`) is cleared and `local_id` restarts at 1..7, new messages with reused
    `msg_uid` (`filehelper:5`, `filehelper:7`) but BRAND-NEW `svr_id` must NOT be dropped by `seen_wx_msg` or
    stale `uid:` echo markers from before clearing."""
    store = Store(str(tmp_path / "bridge_cleared.db"))
    bot = FakeBot()
    user = FakeUser()
    wechat = WeChatdClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
        token="tok",
    )
    cfg = _make_config(tmp_path)
    core = BridgeCore(cfg, store, wechat, bot, user=user)
    try:
        tg_chat = -1007778889
        store.link("filehelper", tg_chat, "文件传输助手")

        # Historical rows in bridge.db BEFORE the user cleared File Transfer in WeChat:
        # 1) Old inbound/self-mirrored filehelper:5 (svr_id=111115)
        store.map_message(tg_chat, "user", 501, "filehelper", "filehelper:5", "111115")
        # 2) Old TG-originated outbound filehelper:7 (svr_id=111117, also had uid:filehelper:7 in sent)
        store.map_message(tg_chat, "user", 502, "filehelper", "filehelper:7", "111117")
        store.add_sent("filehelper", "111117", "filehelper:7")

        # Same old svr_id must STILL be recognized as seen / echo!
        assert store.seen_wx_msg("filehelper:5", "111115", wx_thread="filehelper") is True
        assert store.is_sent("filehelper", "111117", "filehelper:7") is True

        # After clearing File Transfer, WeChat restarts local_id at 1..7 with NEW svr_ids!
        assert store.seen_wx_msg("filehelper:5", "222225", wx_thread="filehelper") is False
        assert store.is_sent("filehelper", "222227", "filehelper:7") is False

        # End-to-end handle_event MUST deliver both new messages to Telegram!
        await core.handle_event(
            {
                "id": 467,
                "type": "message.created",
                "data": {
                    "thread_id": "filehelper",
                    "local_id": 5,
                    "msg_uid": "filehelper:5",
                    "svr_id": "222225",
                    "msg_type": "text",
                    "is_sender": True,
                    "text": "清空后新消息5",
                },
            }
        )
        await core.handle_event(
            {
                "id": 470,
                "type": "message.created",
                "data": {
                    "thread_id": "filehelper",
                    "local_id": 7,
                    "msg_uid": "filehelper:7",
                    "svr_id": "222227",
                    "msg_type": "text",
                    "is_sender": True,
                    "text": "测试",
                },
            }
        )

        delivered = [str(m.get("text") or "") for m in bot.sent_messages]
        assert any("清空后新消息5" in t for t in delivered), f"Expected 清空后新消息5 in {delivered}"
        assert any("测试" in t for t in delivered), f"Expected 测试 in {delivered}"

        # Exact svr_id lookup in tg_msgs_for_wx must resolve the NEW message, not the stale cleared-chat row!
        new_hit = store.tg_for_wx("filehelper", "filehelper:5", "222225", side="bot", tg_chat=tg_chat)
        assert new_hit is not None and new_hit[1] != 501
    finally:
        await core.stop()
        await wechat.close()
        store.close()










