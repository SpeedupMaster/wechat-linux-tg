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
    silk_to_opus,
    strip_silk_header,
    tg_sticker_to_png_or_gif,
    tg_voice_to_audio_file,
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
    async def fake_webm_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        Path(cmd[-1]).write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 100)
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_webm_sub):
        webm, mime = await animated_to_webm_sticker(b"GIF89a_fake")
        assert mime == "video/webm" and webm.startswith(b"\x1a\x45\xdf\xa3")

    # animated_to_webm_sticker fallback to GIF when ffmpeg fails
    with patch("tg_bridge.media._run_subprocess", side_effect=MediaConversionError("no ffmpeg")):
        fb, mime = await animated_to_webm_sticker(b"GIF89a_fake")
        assert mime == "image/gif" and fb == b"GIF89a_fake"

    # tg_voice_to_audio_file (.m4a)
    async def fake_m4a_sub(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
        Path(cmd[-1]).write_bytes(b"ftypM4A_fake")
        return b""

    with patch("tg_bridge.media._run_subprocess", side_effect=fake_m4a_sub):
        m4a_bytes, fname = await tg_voice_to_audio_file(b"OggS_voice", fmt="m4a")
        assert fname == "voice.m4a" and m4a_bytes == b"ftypM4A_fake"

    # tg_sticker_to_png_or_gif (real Pillow WebP -> PNG + GIF passthrough)
    png_out, png_name, png_kind = await tg_sticker_to_png_or_gif(_make_webp_bytes(), "image/webp")
    assert png_name == "sticker.png" and png_kind == "image" and png_out.startswith(b"\x89PNG")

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

        await wx_flow.on_auth_changed({"login_state": "online", "wxid": "wxid_me", "nickname": "Alice"})
        assert wx_flow.active_qr_message is None
        assert len(bot.edited_messages) == 1
        assert "登录成功" in bot.edited_messages[0]["text"]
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
