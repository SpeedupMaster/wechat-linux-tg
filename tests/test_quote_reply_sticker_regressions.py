"""Regression tests for quote-replying (`49/57` `<refermsg>`) to user-sent vs contact-sent stickers.

Covers:
1. `_summarize_referred_message`: colon-delimited WeChat emoticon payloads
   (`wxid_...:timestamp:0:md5::0`), colon-delimited voice payloads, empty `<content/>`,
   VoIP calls (`type=50`), and HTML-escaped nested `<appmsg>` XML never leak raw protocol strings.
2. End-to-end `DBWatcher` -> `BridgeCore`: outbound Telegram stickers initially land in WCDB with
   `server_id = 0` while WeChat uploads asynchronously; once `server_id` is assigned in WCDB,
   `DBWatcher` emits `message.updated` (`change="svr_id_assigned"`), `BridgeCore` backfills
   `Store.msgmap`, and subsequent WeChat quote replies (`49/57`) link natively via Telegram `reply_to`
   without falling back to a blockquote.
3. Fallback WCDB `server_id -> local_id` (`quote["msg_uid"]`) enrichment + signed/unsigned 64-bit
   `svr_id` equivalence: even if `Store.msgmap` only recorded `wx_msg` (`wx_server IS NULL`, e.g.
   pre-upgrade rows or rows older than the tail mutation window) and `svrid >= 2**63` is stored as
   signed negative `INTEGER` in SQLite while `<refermsg><svrid>` carries unsigned decimal, quote
   replies still resolve to the user's original Telegram sticker message.
4. Unmapped fallback blockquote: when a quoted sticker has no Telegram message mapping in `bot`'s ID
   space, the fallback `<blockquote>` renders `[动画表情]` cleanly instead of raw colon-delimited data.
"""
from __future__ import annotations

import hashlib
import io
import sqlite3
from pathlib import Path

import httpx
import pytest
from PIL import Image

from tests.test_tg_bridge import FakeBot, FakeUser, _make_config
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store
from wechat_box.db_watcher import DBWatcher
from wechat_box.parser import parse_wcdb_message
from wechat_box.sns import u64_to_signed64
from wechat_box.sqlcipher_pool import SQLCipherPool


def _msg_table_name(wxid: str) -> str:
    return f"Msg_{hashlib.md5(wxid.encode('utf-8')).hexdigest()}"


def _make_static_webp_bytes() -> bytes:
    img = Image.new("RGBA", (64, 64), (255, 210, 40, 255))
    buf = io.BytesIO()
    img.save(buf, format="WEBP")
    return buf.getvalue()


@pytest.mark.parametrize(
    ("ref_type_num", "ref_content", "want_type", "want_text"),
    [
        # Exact colon-delimited outbound sticker payload reported by user
        (
            47,
            "wxid_3hfq3noest6p22:1798864136308:0:b4888b97395982024b9eb4d9f90f7c3d::0",
            "sticker",
            "[动画表情]",
        ),
        # Colon-delimited sticker header followed by inline <msg><emoji .../></msg>
        (
            47,
            'wxid_3hfq3noest6p22:1798864136308:0:b4888b97395982024b9eb4d9f90f7c3d:<msg><emoji md5="b4888b97395982024b9eb4d9f90f7c3d"/></msg>',
            "sticker",
            "[动画表情]",
        ),
        # Empty sticker <content/>
        (47, "", "sticker", "[动画表情]"),
        # Colon-delimited voice payload without XML
        (34, "wxid_3hfq3noest6p22:3420:1", "voice", "[语音]"),
        # Empty media / card / location / VoIP call payloads
        (3, "", "image", "[图片]"),
        (43, "", "video", "[视频]"),
        (50, "voip_content_voice", "call", "[通话]"),
        (48, "", "location", "[位置]"),
        (42, "", "card", "[名片]"),
        # Double-escaped nested 49/8 shared sticker XML inside <refermsg><content>
        (
            49,
            "&amp;lt;msg&amp;gt;&amp;lt;appmsg&amp;gt;&amp;lt;type&amp;gt;8&amp;lt;/type&amp;gt;&amp;lt;/appmsg&amp;gt;&amp;lt;/msg&amp;gt;",
            "sticker",
            "[动画表情]",
        ),
    ],
)
def test_refermsg_summarizes_colon_delimited_sticker_and_non_xml_media_payloads(
    ref_type_num: int,
    ref_content: str,
    want_type: str,
    want_text: str,
) -> None:
    parsed = parse_wcdb_message(
        {
            "local_id": 55,
            "server_id": "990055",
            "local_type": (57 << 32) | 49,
            "create_time": 1798864140,
            "is_sender": 0,
            "message_content": (
                "<msg><appmsg><type>57</type><title>这个是啥子意思</title>"
                f"<refermsg><type>{ref_type_num}</type><svrid>88001</svrid>"
                f"<displayname>Bowie</displayname><content>{ref_content}</content></refermsg>"
                "</appmsg></msg>"
            ),
        },
        "wxid_alice",
    )
    quote = parsed["data"]["quote"]
    assert quote == {
        "svr_id": "88001",
        "sender_name": "Bowie",
        "type": want_type,
        "text": want_text,
    }


def _setup_wcdb_for_quote_test(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    db_storage = tmp_path / "xwechat_files" / "wxid_3hfq3noest6p22" / "db_storage"
    media_root = tmp_path / "xwechat_files" / "wxid_3hfq3noest6p22" / "msg"
    (db_storage / "message").mkdir(parents=True)
    (db_storage / "contact").mkdir(parents=True)
    media_root.mkdir(parents=True)

    c_conn = sqlite3.connect(db_storage / "contact" / "contact.db")
    c_conn.execute(
        """
        CREATE TABLE contact (
            username TEXT PRIMARY KEY,
            alias TEXT,
            remark TEXT,
            nick_name TEXT,
            small_head_url TEXT,
            big_head_url TEXT
        )
        """
    )
    c_conn.execute(
        "INSERT INTO contact VALUES (?, ?, ?, ?, ?, ?)",
        ("wxid_alice", "alice_wx", "Alice", "Alice", "", ""),
    )
    c_conn.commit()
    c_conn.close()

    msg_db = db_storage / "message" / "message_0.db"
    t_alice = _msg_table_name("wxid_alice")
    m_conn = sqlite3.connect(msg_db)
    m_conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    m_conn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
    m_conn.execute(
        f"""
        CREATE TABLE "{t_alice}" (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content BLOB,
            packed_info_data BLOB,
            source TEXT
        )
        """
    )
    m_conn.commit()
    m_conn.close()
    return db_storage, media_root, msg_db, t_alice


@pytest.mark.asyncio
async def test_quote_reply_to_tg_sent_sticker_with_delayed_svr_id_links_native_tg_reply_end_to_end(
    tmp_path: Path,
) -> None:
    db_storage, media_root, msg_db, t_alice = _setup_wcdb_for_quote_test(tmp_path)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.0,
        bootstrap_from_zero=False,
        self_wxid="wxid_3hfq3noest6p22",
        self_nickname="Bowie",
    )

    tg_chat = -1009911223344
    tg_sticker_msg_id = 701
    assigned_svr_id = 7491827364518273645

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/media":
            # Simulate WeChat inserting local_id=10 with server_id=0 while uploading sticker to CDN
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
                (
                    10,
                    0,
                    47,
                    1798863800,
                    1,
                    "wxid_3hfq3noest6p22:1798863800000:0:b4888b97395982024b9eb4d9f90f7c3d::0",
                ),
            )
            conn.commit()
            conn.close()
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "thread_id": "wxid_alice",
                    "local_id": 10,
                    "svr_id": "0",
                    "msg_uid": "wxid_alice:10",
                },
            )
        return httpx.Response(404)

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", tg_chat, "Alice")

    cfg = _make_config(tmp_path)
    bot = FakeBot()
    user = FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, user)

    try:
        await watcher.poll_once()
        cursor = 0

        # 1. Bowie sends a sticker from Telegram -> WeChat confirms local_id=10 with svr_id="0"
        out_res = await core.handle_tg_outgoing(
            tg_chat=tg_chat,
            tg_msg_id=tg_sticker_msg_id,
            media_kind="sticker",
            media_bytes=_make_static_webp_bytes(),
            media_mime="image/webp",
            side="user",
        )
        assert out_res is not None
        assert out_res["svr_id"] == "0"

        # 2. DBWatcher polls while server_id is still 0 -> echo is suppressed
        await watcher.poll_once(force=True)
        events_batch = watcher.get_events_after(cursor)
        for ev in events_batch:
            cursor = max(cursor, int(ev["id"]))
            await core.handle_event(ev)
        assert bot.sent_messages == []

        # 3. WeChat finishes CDN upload and writes server_id onto local_id=10 in WCDB
        conn = sqlite3.connect(msg_db)
        conn.execute(
            f'UPDATE "{t_alice}" SET server_id = ? WHERE local_id = 10',
            (assigned_svr_id,),
        )
        conn.commit()
        conn.close()

        await watcher.poll_once(force=True)
        events_batch = watcher.get_events_after(cursor)
        for ev in events_batch:
            cursor = max(cursor, int(ev["id"]))
            await core.handle_event(ev)

        # Store must now map assigned_svr_id -> tg_sticker_msg_id
        assert store.tg_for_wx("wxid_alice", None, str(assigned_svr_id), side="bot", tg_chat=tg_chat) == (
            tg_chat,
            tg_sticker_msg_id,
        )

        # 4. Contact on WeChat quote-replies (49/57) to Bowie's sticker
        conn = sqlite3.connect(msg_db)
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
            (
                11,
                7491827364518273999,
                (57 << 32) | 49,
                1798864140,
                0,
                (
                    "<msg><appmsg><type>57</type><title>这个是啥子意思</title>"
                    f"<refermsg><type>47</type><svrid>{assigned_svr_id}</svrid>"
                    "<displayname>Bowie</displayname>"
                    "<content>wxid_3hfq3noest6p22:1798864136308:0:b4888b97395982024b9eb4d9f90f7c3d::0</content>"
                    "</refermsg></appmsg></msg>"
                ),
            ),
        )
        conn.commit()
        conn.close()

        await watcher.poll_once(force=True)
        events_batch = watcher.get_events_after(cursor)
        for ev in events_batch:
            cursor = max(cursor, int(ev["id"]))
            await core.handle_event(ev)

        assert len(bot.sent_messages) == 1
        delivered = bot.sent_messages[0]
        assert delivered["chat_id"] == tg_chat
        assert delivered.get("reply_to") == tg_sticker_msg_id
        assert delivered["text"] == "这个是啥子意思"
        assert "blockquote" not in delivered["text"]
        assert "wxid_3hfq3noest6p22" not in delivered["text"]
    finally:
        await watcher.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_quote_reply_resolves_wcdb_msg_uid_without_prior_backfill_and_handles_u64_svr_id(
    tmp_path: Path,
) -> None:
    """Even if `Store.msgmap` only has `wx_msg='wxid_alice:10'` (`wx_server IS NULL`, e.g. historical
    message sent before upgrade or outside tail window) AND WeChat's 64-bit `svrid` has bit 63 set
    (stored as negative signed int64 in SQLite `server_id`, serialized as unsigned uint64 in `<svrid>`),
    `DBWatcher` enriches `quote['msg_uid']` from WCDB and `BridgeCore` links `reply_to` natively.
    """
    db_storage, media_root, msg_db, t_alice = _setup_wcdb_for_quote_test(tmp_path)

    u64_svr_id = (1 << 63) + 987654321  # 9223372037842430129 (unsigned)
    s64_svr_id = u64_to_signed64(u64_svr_id)  # -9223372035867121487 (SQLite signed INTEGER)

    # Pre-existing sticker row in WCDB (before watcher startup high watermark)
    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
        (
            10,
            s64_svr_id,
            47,
            1798863800,
            1,
            "wxid_3hfq3noest6p22:1798863800000:0:b4888b97395982024b9eb4d9f90f7c3d::0",
        ),
    )
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.0,
        bootstrap_from_zero=False,
        self_wxid="wxid_3hfq3noest6p22",
        self_nickname="Bowie",
    )

    # Simulate Basic Group where `bot` mirrored Bowie's sticker at bot_msg_id=88 with wx_server=None
    basic_group_chat = -55667788
    bot_mirrored_sticker_id = 88

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", basic_group_chat, "Alice")
    store.map_message(basic_group_chat, "user", 501, "wxid_alice", "wxid_alice:10", None)
    store.map_message(basic_group_chat, "bot", bot_mirrored_sticker_id, "wxid_alice", "wxid_alice:10", None)

    cfg = _make_config(tmp_path)
    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    try:
        await watcher.poll_once()

        # Contact quote-replies referencing unsigned decimal `<svrid>9223372037842430129</svrid>`
        conn = sqlite3.connect(msg_db)
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
            (
                11,
                7491827364518274001,
                (57 << 32) | 49,
                1798864145,
                0,
                (
                    "<msg><appmsg><type>57</type><title>这个是啥子意思</title>"
                    f"<refermsg><type>47</type><svrid>{u64_svr_id}</svrid>"
                    "<displayname>Bowie</displayname>"
                    "<content>wxid_3hfq3noest6p22:1798864136308:0:b4888b97395982024b9eb4d9f90f7c3d::0</content>"
                    "</refermsg></appmsg></msg>"
                ),
            ),
        )
        conn.commit()
        conn.close()

        await watcher.poll_once(force=True)
        events_batch = watcher.get_events_after(0)
        assert len(events_batch) == 1
        assert events_batch[0]["data"]["quote"]["msg_uid"] == "wxid_alice:10"

        await core.handle_event(events_batch[0])

        assert len(bot.sent_messages) == 1
        delivered = bot.sent_messages[0]
        assert delivered["chat_id"] == basic_group_chat
        assert delivered.get("reply_to") == bot_mirrored_sticker_id
        assert delivered["text"] == "这个是啥子意思"
    finally:
        await watcher.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_unmapped_quote_reply_to_colon_delimited_sticker_renders_clean_blockquote(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", -55667799, "Alice")

    cfg = _make_config(tmp_path)
    bot = FakeBot()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _req: httpx.Response(404)),
    )
    core = BridgeCore(cfg, store, wechat, bot, FakeUser())

    try:
        parsed = parse_wcdb_message(
            {
                "local_id": 99,
                "server_id": "990099",
                "local_type": (57 << 32) | 49,
                "create_time": 1798864150,
                "is_sender": 0,
                "message_content": (
                    "<msg><appmsg><type>57</type><title>这个是啥子意思</title>"
                    "<refermsg><type>47</type><svrid>123456789</svrid>"
                    "<displayname>Bowie</displayname>"
                    "<content>wxid_3hfq3noest6p22:1798864136308:0:b4888b97395982024b9eb4d9f90f7c3d::0</content>"
                    "</refermsg></appmsg></msg>"
                ),
            },
            "wxid_alice",
        )
        await core.handle_event({"id": 1, "type": "message.created", "data": parsed["data"]})

        assert len(bot.sent_messages) == 1
        delivered = bot.sent_messages[0]
        assert delivered.get("reply_to") is None
        assert delivered["text"] == "<blockquote><b>Bowie</b>: [动画表情]</blockquote>\n这个是啥子意思"
    finally:
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_basic_group_telethon_sticker_mirror_and_media_wait_echo_guard(
    tmp_path: Path,
) -> None:
    """In a Telegram Basic Group (`-1000000000000 < tg_chat < 0`), `bot` and `user` have distinct
    message IDs (`bot_mid=88` vs `user_mid=501`). Verify:
    1. `mirror_basic_group_message` + `handle_telethon_outgoing_event` + delayed `svr_id_assigned`
       maps `bot_mid=88` to the server-assigned `svr_id`.
    2. Even when `svr_id_assigned` arrives BEFORE `_wait_for_media_and_emit` finishes emitting
       `message.created`, `claim_echo` still suppresses the self-echo (no duplicate sticker sent).
    3. Subsequent WeChat quote reply (`49/57`) replies natively to `bot_mid=88`.
    """
    from types import SimpleNamespace
    from unittest.mock import patch

    from telethon.tl import types

    db_storage, media_root, msg_db, t_alice = _setup_wcdb_for_quote_test(tmp_path)
    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        poll_interval=0.05,
        media_wait_timeout=0.15,
        bootstrap_from_zero=False,
        self_wxid="wxid_3hfq3noest6p22",
        self_nickname="Bowie",
    )

    basic_chat = -44556677
    user_sticker_mid = 501
    bot_sticker_mid = 88
    assigned_svr_id = 8899001122334455
    webp_bytes = _make_static_webp_bytes()

    def wechatd_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/media":
            conn = sqlite3.connect(msg_db)
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
                (
                    10,
                    0,
                    47,
                    1798863900,
                    1,
                    "wxid_3hfq3noest6p22:1798863900000:0:b4888b97395982024b9eb4d9f90f7c3d::0",
                ),
            )
            conn.commit()
            conn.close()
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "thread_id": "wxid_alice",
                    "local_id": 10,
                    "svr_id": "0",
                    "msg_uid": "wxid_alice:10",
                },
            )
        return httpx.Response(404)

    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", basic_chat, "Alice")

    cfg = _make_config(tmp_path)
    bot = FakeBot()
    user = FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(wechatd_handler))
    core = BridgeCore(cfg, store, wechat, bot, user, user_authorized=True)

    doc = SimpleNamespace(id=9988776655, thumbs=[])
    media_obj = types.MessageMediaDocument.__new__(types.MessageMediaDocument)
    object.__setattr__(media_obj, "document", doc)

    bot_mirror_msg = SimpleNamespace(
        id=bot_sticker_mid,
        date=1798863900,
        sender_id=42,
        raw_text="",
        message="",
        media=media_obj,
        document=doc,
        sticker=doc,
        file=SimpleNamespace(mime_type="image/webp"),
        action=None,
        fwd_from=None,
        grouped_id=None,
        reply_to=None,
    )
    user_out_msg = SimpleNamespace(
        id=user_sticker_mid,
        date=1798863900,
        sender_id=42,
        raw_text="",
        message="",
        media=media_obj,
        document=doc,
        sticker=doc,
        photo=None,
        video=None,
        gif=None,
        voice=None,
        geo=None,
        venue=None,
        file=SimpleNamespace(mime_type="image/webp"),
        action=None,
        fwd_from=None,
        grouped_id=None,
        reply_to=None,
    )
    user_event = SimpleNamespace(chat_id=basic_chat, sender_id=42, message=user_out_msg)

    async def fake_dl_fast(*_args: object, **_kwargs: object) -> bytes:
        return webp_bytes

    try:
        await watcher.poll_once()
        cursor = 0

        # Bot sees user's sticker in Basic Group first (queued in _pending_basic_group_mirrors)
        assert core.mirror_basic_group_message(
            bot_mirror_msg,
            tg_chat=basic_chat,
            side="bot",
            expected_sender_kind="user",
        ) is False

        with patch("tg_bridge.outbound.sender.download_file_fast", side_effect=fake_dl_fast):
            await core.handle_telethon_outgoing_event(user_event, via_bot=False)

        # Watcher polls while server_id=0 and schedules async media_wait (0.15s)
        await watcher.poll_once(force=True)

        # Before media_wait completes, WeChat updates server_id -> tail mutation emits svr_id_assigned!
        conn = sqlite3.connect(msg_db)
        conn.execute(f'UPDATE "{t_alice}" SET server_id = ? WHERE local_id = 10', (assigned_svr_id,))
        conn.commit()
        conn.close()
        await watcher.poll_once(force=True)

        # Drain svr_id_assigned first (before _wait_for_media_and_emit finishes!)
        for ev in watcher.get_events_after(cursor):
            cursor = max(cursor, int(ev["id"]))
            await core.handle_event(ev)

        assert store.tg_for_wx("wxid_alice", None, str(assigned_svr_id), side="bot", tg_chat=basic_chat) == (
            basic_chat,
            bot_sticker_mid,
        )

        import asyncio

        await asyncio.sleep(0.25)
        for ev in watcher.get_events_after(cursor):
            cursor = max(cursor, int(ev["id"]))
            await core.handle_event(ev)

        # Zero self-echo sent to Telegram!
        assert bot.sent_messages == []
        assert bot.sent_files == []

        # Contact quote-replies to Bowie's sticker -> must reply natively to bot_sticker_mid (88)!
        conn = sqlite3.connect(msg_db)
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
            (
                11,
                8899001122339999,
                (57 << 32) | 49,
                1798863920,
                0,
                (
                    "<msg><appmsg><type>57</type><title>这个是啥子意思</title>"
                    f"<refermsg><type>47</type><svrid>{assigned_svr_id}</svrid>"
                    "<displayname>Bowie</displayname>"
                    "<content>wxid_3hfq3noest6p22:1798864136308:0:b4888b97395982024b9eb4d9f90f7c3d::0</content>"
                    "</refermsg></appmsg></msg>"
                ),
            ),
        )
        conn.commit()
        conn.close()

        await watcher.poll_once(force=True)
        for ev in watcher.get_events_after(cursor):
            cursor = max(cursor, int(ev["id"]))
            await core.handle_event(ev)

        assert len(bot.sent_messages) == 1
        assert bot.sent_messages[0]["reply_to"] == bot_sticker_mid
        assert bot.sent_messages[0]["text"] == "这个是啥子意思"
    finally:
        await watcher.stop()
        await wechat.close()
        store.close()

