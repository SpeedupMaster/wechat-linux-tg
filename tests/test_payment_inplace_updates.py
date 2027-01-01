"""TDD tests for passive in-place red packet & transfer card updates across wechat_box and tg_bridge."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from telethon.tl import functions, types

from tg_bridge.cards import render_red_packet_card, render_transfer_card
from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store
from wechat_box.parser import parse_wcdb_message
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.watcher.core import DBWatcher


def _make_config(tmp_path: Path, *, render_image_cards: bool = True) -> BridgeConfig:
    return BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        render_image_cards=render_image_cards,
    )


class _FakeBot:
    def __init__(self) -> None:
        self._next_id = 100
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.uploaded_files: list[dict[str, Any]] = []
        self.inline_edits: list[Any] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999999, username="wxbridge_test_bot")

    async def get_input_entity(self, target: Any) -> Any:
        return types.InputPeerChannel(channel_id=abs(int(target)), access_hash=0)

    async def upload_file(self, data: bytes, *, file_name: str = "") -> Any:
        self.uploaded_files.append({"data": data, "file_name": file_name})
        return SimpleNamespace(file_name=file_name, size=len(data))

    async def __call__(self, req: Any) -> Any:
        if isinstance(req, functions.messages.UploadMediaRequest):
            return SimpleNamespace(
                photo=types.Photo(
                    id=777001 + len(self.uploaded_files),
                    access_hash=12345,
                    file_reference=b"ref",
                    date=datetime.now(UTC),
                    sizes=[],
                    dc_id=1,
                )
            )
        if isinstance(req, functions.messages.EditInlineBotMessageRequest):
            self.inline_edits.append(req)
            return True
        return True

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._next_id += 1
        rec = {"id": self._next_id, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._next_id, message=text, date=int(datetime.now(UTC).timestamp()))

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any) -> Any:
        self._next_id += 1
        raw = file.getvalue() if hasattr(file, "getvalue") else file
        fname = getattr(file, "name", "")
        rec = {"id": self._next_id, "chat_id": chat_id, "data": raw, "filename": fname, **kwargs}
        self.sent_files.append(rec)
        return SimpleNamespace(
            id=self._next_id,
            message=kwargs.get("caption") or "",
            photo=SimpleNamespace(id=5000 + self._next_id),
            date=int(datetime.now(UTC).timestamp()),
        )

    async def edit_message(self, chat_id: int, msg_id: int, text: str | None, **kwargs: Any) -> Any:
        file_arg = kwargs.get("file")
        raw = file_arg.getvalue() if hasattr(file_arg, "getvalue") else file_arg
        rec = {"chat_id": chat_id, "msg_id": msg_id, "text": text, "file_bytes": raw, **kwargs}
        self.edited_messages.append(rec)
        return SimpleNamespace(id=msg_id, message=text or "")


class _FakeUser:
    def __init__(self, *, bot: _FakeBot | None = None, emit_inline_send_hook: Any = None) -> None:
        self._next_id = 5000
        self._bot = bot
        self.connected = True
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.inline_clicks: list[dict[str, Any]] = []
        self.inline_handler: Any = None
        self.emit_inline_send_hook = emit_inline_send_hook

    def is_connected(self) -> bool:
        return self.connected

    async def get_me(self) -> Any:
        return SimpleNamespace(id=42, first_name="Owner", username="owner_tg")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._next_id += 1
        rec = {"id": self._next_id, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._next_id, message=text, date=int(datetime.now(UTC).timestamp()))

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any) -> Any:
        self._next_id += 1
        raw = file.getvalue() if hasattr(file, "getvalue") else file
        fname = getattr(file, "name", "")
        rec = {"id": self._next_id, "chat_id": chat_id, "data": raw, "filename": fname, **kwargs}
        self.sent_files.append(rec)
        return SimpleNamespace(
            id=self._next_id,
            message=kwargs.get("caption") or "",
            photo=SimpleNamespace(id=8000 + self._next_id),
            date=int(datetime.now(UTC).timestamp()),
        )

    async def edit_message(self, chat_id: int, msg_id: int, text: str | None, **kwargs: Any) -> Any:
        file_arg = kwargs.get("file")
        raw = file_arg.getvalue() if hasattr(file_arg, "getvalue") else file_arg
        rec = {"chat_id": chat_id, "msg_id": msg_id, "text": text, "file_bytes": raw, **kwargs}
        self.edited_messages.append(rec)
        return SimpleNamespace(id=msg_id, message=text or "")

    async def inline_query(self, bot_peer: Any, query: str, *, entity: Any = None) -> list[Any]:
        answered: list[Any] = []

        class _Builder:
            async def photo(
                self, photo: Any, *, id: str, text: str = "", parse_mode: str = "html", buttons: Any = None
            ) -> dict[str, Any]:
                return {"kind": "photo", "photo": photo, "id": id, "text": text, "buttons": buttons}

            async def article(
                self,
                *,
                title: str,
                id: str,
                text: str = "",
                parse_mode: str = "html",
                link_preview: bool = False,
                buttons: Any = None,
            ) -> dict[str, Any]:
                return {"kind": "article", "title": title, "id": id, "text": text, "buttons": buttons}

        class _FakeInlineEvent:
            sender_id = 42
            text = query
            builder = _Builder()

            async def answer(self, results: list[Any], **_kw: Any) -> None:
                answered.extend(results)

        if callable(self.inline_handler):
            await self.inline_handler(_FakeInlineEvent())

        user_self = self

        class _FakeInlineResult:
            def __init__(self, item: dict[str, Any]) -> None:
                self.item = item

            async def click(self, chat_id: int, *, reply_to: int | None = None, silent: bool = False) -> Any:
                user_self._next_id += 1
                rec = {
                    "id": user_self._next_id,
                    "chat_id": chat_id,
                    "reply_to": reply_to,
                    "silent": silent,
                    **self.item,
                }
                user_self.inline_clicks.append(rec)
                if callable(user_self.emit_inline_send_hook):
                    upd = types.UpdateBotInlineSend(
                        user_id=42,
                        query=self.item["id"],
                        id=self.item["id"],
                        msg_id=types.InputBotInlineMessageID64(
                            dc_id=5,
                            owner_id=42,
                            id=900001,
                            access_hash=888888,
                        ),
                    )
                    await user_self.emit_inline_send_hook(upd)
                return SimpleNamespace(
                    id=user_self._next_id,
                    message=self.item.get("text") or "",
                    photo=SimpleNamespace(id=9000 + user_self._next_id),
                    date=int(datetime.now(UTC).timestamp()),
                )

        return [_FakeInlineResult(item) for item in answered]


# ---------------------------------------------------------------------------
# 1. Parser tests: send_id extraction, paysubtype mapping, 10000 payment_notice
# ---------------------------------------------------------------------------
def test_parser_extracts_red_packet_send_id_and_transfer_subtypes() -> None:
    rp_xml = (
        "<msg><appmsg><type>2001</type><title>微信红包</title>"
        "<wcpayinfo><sendertitle>元旦快乐</sendertitle><sceneid>1002</sceneid>"
        "<nativeurl>wxpay://c2cbizmessagehandler/hongbao/receivehongbao?"
        "msgtype=1&amp;channelid=1&amp;sendid=100003990120270101abc&amp;ver=6</nativeurl>"
        "</wcpayinfo></appmsg></msg>"
    )
    parsed_rp = parse_wcdb_message(
        {
            "local_id": 10,
            "server_id": "7001",
            "local_type": (2001 << 32) | 49,
            "create_time": 1798814280,
            "is_sender": 1,
            "message_content": rp_xml,
        },
        "wxid_baozi",
        self_wxid="wxid_me",
    )
    assert parsed_rp["data"]["msg_type"] == "red_packet"
    assert parsed_rp["data"]["payment"]["send_id"] == "100003990120270101abc"
    assert parsed_rp["data"]["payment"]["status"] == "unopened"

    for sub, expected_status, expected_claimable in (
        (1, "pending", True),
        (7, "pending_delayed", True),
        (2, "expired", False),
        (3, "accepted", False),
        (4, "rejected", False),
        (5, "accepted_delayed", False),
    ):
        tr_xml = (
            f"<msg><appmsg><type>2000</type><title>微信转账</title>"
            f"<wcpayinfo><paysubtype>{sub}</paysubtype><feedesc>￥88.00</feedesc>"
            f"<transferid>tx_{sub}</transferid><pay_memo>午饭</pay_memo></wcpayinfo></appmsg></msg>"
        )
        parsed_tr = parse_wcdb_message(
            {
                "local_id": 10 + sub,
                "server_id": str(7100 + sub),
                "local_type": (2000 << 32) | 49,
                "create_time": 1798814290,
                "is_sender": 0,
                "message_content": tr_xml,
            },
            "wxid_baozi",
            self_wxid="wxid_me",
        )
        assert parsed_tr["data"]["payment"]["status"] == expected_status
        assert parsed_tr["data"]["payment"]["claimable"] is expected_claimable


def test_parser_extracts_payment_notice_from_10000_red_packet_claim() -> None:
    raw_sys = (
        '<img src="SystemMessages_HongbaoIcon.png"/>'
        ' 宝子领取了你的<_wc_custom_link_ color="#FA9D3B" '
        'href="weixin://weixinhongbao/opendetail?sendid=100003990120270101abc">红包</_wc_custom_link_>'
    )
    parsed = parse_wcdb_message(
        {
            "local_id": 11,
            "server_id": "7002",
            "local_type": 10000,
            "create_time": 1798814290,
            "is_sender": 0,
            "message_content": raw_sys,
        },
        "wxid_baozi",
        self_wxid="wxid_me",
    )
    assert parsed["event_type"] == "message.created"
    assert parsed["data"]["msg_type"] == "system"
    assert "宝子领取了你的红包" in parsed["data"]["text"]
    notice = parsed["data"].get("payment_notice")
    assert isinstance(notice, dict)
    assert notice["kind"] == "red_packet"
    assert notice["status"] == "opened"
    assert notice["send_id"] == "100003990120270101abc"
    assert notice["is_own_packet"] is True

    # Group partial claim (not all opened, not claimed by self) must NOT mark group packet settled!
    parsed_grp_partial = parse_wcdb_message(
        {
            "local_id": 12,
            "server_id": "7003",
            "local_type": 10000,
            "create_time": 1798814300,
            "is_sender": 0,
            "message_content": "张三领取了你的红包",
        },
        "123456@chatroom",
        self_wxid="wxid_me",
    )
    assert parsed_grp_partial["data"].get("payment_notice") is None

    # Group all_opened notice MUST set status="all_opened"
    parsed_grp_all = parse_wcdb_message(
        {
            "local_id": 13,
            "server_id": "7004",
            "local_type": 10000,
            "create_time": 1798814310,
            "is_sender": 0,
            "message_content": (
                '张三领取了你的<_wc_custom_link_ href="weixin://weixinhongbao/opendetail?sendid=grp_send_1">'
                "红包</_wc_custom_link_>，你的红包已被领完"
            ),
        },
        "123456@chatroom",
        self_wxid="wxid_me",
    )
    grp_notice = parsed_grp_all["data"].get("payment_notice")
    assert grp_notice is not None
    assert grp_notice["kind"] == "red_packet"
    assert grp_notice["status"] == "all_opened"
    assert grp_notice["send_id"] == "grp_send_1"

    # Stored `<sysmsg type="paymsg">` transfer expiry notice extracts clean text and payment_notice
    paymsg_xml = (
        '<?xml version="1.0"?>\n'
        '<sysmsg type="paymsg"><paymsg><PayMsgType>25</PayMsgType>'
        "<transferid>tx_exp_99</transferid>"
        "<content><![CDATA[对方24小时未收款，转账已退还至你的零钱]]></content>"
        "</paymsg></sysmsg>"
    )
    parsed_paymsg = parse_wcdb_message(
        {
            "local_id": 14,
            "server_id": "7005",
            "local_type": 10000,
            "create_time": 1798814320,
            "is_sender": 0,
            "message_content": paymsg_xml,
        },
        "wxid_baozi",
        self_wxid="wxid_me",
    )
    assert parsed_paymsg["event_type"] == "message.created"
    assert "对方24小时未收款" in parsed_paymsg["data"]["text"]
    pm_notice = parsed_paymsg["data"].get("payment_notice")
    assert pm_notice is not None
    assert pm_notice["kind"] == "transfer"
    assert pm_notice["status"] == "expired"
    assert pm_notice["transfer_id"] == "tx_exp_99"


# ---------------------------------------------------------------------------
# 2. DBWatcher general.db polling tests
# ---------------------------------------------------------------------------
def _init_general_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE transferTable (
            transfer_id TEXT PRIMARY KEY,
            transcation_id TEXT,
            message_server_id INTEGER,
            second_message_server_id INTEGER,
            session_name TEXT,
            pay_sub_type INTEGER,
            pay_receiver TEXT,
            pay_payer TEXT,
            begin_transfer_time INTEGER,
            last_modified_time INTEGER,
            invalid_time INTEGER,
            last_update_time INTEGER,
            delay_confirm_flag INTEGER,
            bubble_clicked_flag INTEGER
        );
        CREATE TABLE redEnvelopeTable (
            message_server_id INTEGER PRIMARY KEY,
            session_name TEXT,
            sender_user_name TEXT,
            native_url TEXT,
            send_id TEXT,
            scene_id INTEGER,
            hb_status INTEGER,
            hb_type INTEGER,
            receive_status INTEGER
        );
        """
    )
    conn.commit()
    conn.close()


@pytest.mark.asyncio
async def test_db_watcher_polls_general_db_payment_status_changes(tmp_path: Path) -> None:
    db_storage = tmp_path / "db_storage"
    general_db = db_storage / "general" / "general.db"
    _init_general_db(general_db)

    # Seed historical settled rows before watcher starts -> must NOT emit on startup
    conn = sqlite3.connect(str(general_db))
    conn.execute(
        "INSERT INTO transferTable VALUES "
        "('tx_old', 't0', 1001, 1002, 'wxid_baozi', 3, 'wxid_baozi', 'wxid_me', 1, 2, 3, 4, 0, 0)"
    )
    conn.execute(
        "INSERT INTO transferTable VALUES "
        "('tx_live', 't1', 2001, 0, 'wxid_baozi', 1, 'wxid_baozi', 'wxid_me', 10, 10, 100, 10, 0, 0)"
    )
    conn.execute(
        "INSERT INTO redEnvelopeTable VALUES "
        "(3001, 'wxid_baozi', 'wxid_me', 'wxpay://...?sendid=s_live', 's_live', 1002, 1, 0, 0)"
    )
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        start_from_high_watermark=True,
        self_wxid="wxid_me",
    )
    try:
        await watcher.poll_once(force=True)
        assert watcher.get_events_after(0) == []

        # Mutate both transferTable (1 -> 2 expired) and redEnvelopeTable (hb_status 1 -> 4 claimed)
        conn = sqlite3.connect(str(general_db))
        conn.execute("UPDATE transferTable SET pay_sub_type=2 WHERE transfer_id='tx_live'")
        conn.execute("UPDATE redEnvelopeTable SET hb_status=4 WHERE message_server_id=3001")
        conn.commit()
        conn.close()

        await watcher.poll_once(force=True)
        events = [e for e in watcher.get_events_after(0) if e["type"] == "message.updated"]
        assert len(events) == 2

        by_kind = {e["data"]["kind"]: e["data"] for e in events}
        assert by_kind["transfer"]["change"] == "payment_status_changed"
        assert by_kind["transfer"]["transfer_id"] == "tx_live"
        assert by_kind["transfer"]["svr_id"] == "2001"
        assert by_kind["transfer"]["status"] == "expired"
        assert by_kind["transfer"]["thread_id"] == "wxid_baozi"

        assert by_kind["red_packet"]["change"] == "payment_status_changed"
        assert by_kind["red_packet"]["send_id"] == "s_live"
        assert by_kind["red_packet"]["svr_id"] == "3001"
        assert by_kind["red_packet"]["status"] == "opened"
        assert by_kind["red_packet"]["thread_id"] == "wxid_baozi"

        # Polling again with no changes must NOT re-emit
        last_id = events[-1]["id"]
        await watcher.poll_once(force=True)
        assert watcher.get_events_after(last_id) == []
    finally:
        await watcher.stop()
        pool.close()


# ---------------------------------------------------------------------------
# 3. tg_bridge passive in-place updates (user right-aligned, bot left-aligned, inline)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_outgoing_red_packet_updates_in_place_on_system_claim_notice(tmp_path: Path) -> None:
    """Reproduces the exact screenshot scenario: outgoing right-aligned red packet turns dim when claimed."""
    store = Store(tmp_path / "rp_user.db")
    store.owner = 42
    tg_chat = -1001234567890
    store.link("wxid_baozi", tg_chat, "宝子")

    bot = _FakeBot()
    user = _FakeUser(bot=bot)
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
    )
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=True)

    try:
        # 1. User sends outgoing 1v1 red packet -> sent right-aligned via `user`
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_baozi:101",
                    "thread_id": "wxid_baozi",
                    "svr_id": "9001",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "red_packet",
                    "text": "[红包] 元旦快乐",
                    "payment": {
                        "kind": "red_packet",
                        "title": "元旦快乐",
                        "send_id": "send_newyear_1",
                        "status": "unopened",
                        "claimable": False,
                    },
                },
            }
        )
        assert len(user.sent_files) == 1
        orig_msg_id = user.sent_files[0]["id"]
        orig_png = user.sent_files[0]["data"]

        # 2. System message arrives: "宝子领取了你的红包"
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_baozi:102",
                    "thread_id": "wxid_baozi",
                    "svr_id": "9002",
                    "is_sender": False,
                    "sender_name": "",
                    "msg_type": "system",
                    "text": "宝子领取了你的红包",
                    "payment_notice": {
                        "kind": "red_packet",
                        "status": "opened",
                        "send_id": "send_newyear_1",
                        "is_own_packet": True,
                        "claimed_by_self": False,
                    },
                },
            }
        )
        # Original card updated in place -> redundant `ℹ️ 宝子领取了你的红包` notice is suppressed!
        assert len(bot.sent_messages) == 0

        # Original right-aligned card is edited in place via `user.edit_message` with settled PNG!
        assert len(user.edited_messages) == 1
        assert len(bot.edited_messages) == 0
        edit_call = user.edited_messages[0]
        assert edit_call["chat_id"] == tg_chat
        assert edit_call["msg_id"] == orig_msg_id
        expected_settled_png = render_red_packet_card(title="元旦快乐", status="opened", is_group=False)
        assert edit_call["file_bytes"] == expected_settled_png
        assert edit_call["file_bytes"] != orig_png

        # 3. Duplicate `message.updated` from general.db for the same red packet must be idempotent (no 2nd edit)
        await core.handle_event(
            {
                "id": 3,
                "type": "message.updated",
                "data": {
                    "change": "payment_status_changed",
                    "kind": "red_packet",
                    "thread_id": "wxid_baozi",
                    "svr_id": "9001",
                    "send_id": "send_newyear_1",
                    "status": "opened",
                    "is_sender": True,
                },
            }
        )
        assert len(user.edited_messages) == 1

        # 4. Race order: card already settled via `message.updated` BEFORE `10000` notice arrives -> still suppressed!
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_baozi:103",
                    "thread_id": "wxid_baozi",
                    "svr_id": "9003",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "red_packet",
                    "text": "[红包] 恭喜发财",
                    "payment": {
                        "kind": "red_packet",
                        "title": "恭喜发财",
                        "send_id": "send_race_2",
                        "status": "unopened",
                        "claimable": False,
                    },
                },
            }
        )
        await core.handle_event(
            {
                "id": 5,
                "type": "message.updated",
                "data": {
                    "change": "payment_status_changed",
                    "kind": "red_packet",
                    "thread_id": "wxid_baozi",
                    "svr_id": "9003",
                    "send_id": "send_race_2",
                    "status": "opened",
                    "is_sender": True,
                },
            }
        )
        assert len(user.edited_messages) == 2
        await core.handle_event(
            {
                "id": 6,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_baozi:104",
                    "thread_id": "wxid_baozi",
                    "svr_id": "9004",
                    "is_sender": False,
                    "sender_name": "",
                    "msg_type": "system",
                    "text": "宝子领取了你的红包",
                    "payment_notice": {
                        "kind": "red_packet",
                        "status": "opened",
                        "send_id": "send_race_2",
                        "is_own_packet": True,
                        "claimed_by_self": False,
                    },
                },
            }
        )
        assert len(bot.sent_messages) == 0

        # 5. Untracked red packet (e.g. sent before bridge started) -> MUST fall back to sending the `ℹ️` notice!
        await core.handle_event(
            {
                "id": 7,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_baozi:105",
                    "thread_id": "wxid_baozi",
                    "svr_id": "9005",
                    "is_sender": False,
                    "sender_name": "",
                    "msg_type": "system",
                    "text": "宝子领取了你的红包",
                    "payment_notice": {
                        "kind": "red_packet",
                        "status": "opened",
                        "send_id": "send_unknown_history",
                        "is_own_packet": True,
                        "claimed_by_self": False,
                    },
                },
            }
        )
        assert len(bot.sent_messages) == 1
        assert "宝子领取了你的红包" in bot.sent_messages[0]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_incoming_bot_transfer_and_red_packet_update_in_place_and_remove_buttons(tmp_path: Path) -> None:
    store = Store(tmp_path / "pay_bot.db")
    store.owner = 42
    tg_chat = -1001234567891
    store.link("wxid_alice", tg_chat, "Alice")

    bot = _FakeBot()
    user = _FakeUser(bot=bot)
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
    )
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=True)

    try:
        # Incoming pending transfer from Alice -> bot sends card with `[💸 确认收款]` button
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:201",
                    "thread_id": "wxid_alice",
                    "svr_id": "9101",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "transfer",
                    "text": "[转账] ￥50.00 - 晚饭",
                    "payment": {
                        "kind": "transfer",
                        "paysubtype": 1,
                        "status": "pending",
                        "feedesc": "￥50.00",
                        "memo": "晚饭",
                        "transfer_id": "tx_dinner_50",
                        "claimable": True,
                    },
                },
            }
        )
        assert len(bot.sent_files) == 1
        orig_tr_msg_id = bot.sent_files[0]["id"]
        assert bot.sent_files[0].get("buttons") is not None

        # User accepts transfer on phone -> WeChat emits receipt `49/2000` (`paysubtype=3`, same `transfer_id`)
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:202",
                    "thread_id": "wxid_alice",
                    "svr_id": "9102",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "transfer",
                    "text": "[转账已收款] ￥50.00",
                    "payment": {
                        "kind": "transfer",
                        "paysubtype": 3,
                        "status": "accepted",
                        "feedesc": "￥50.00",
                        "memo": "晚饭",
                        "transfer_id": "tx_dinner_50",
                        "claimable": False,
                    },
                },
            }
        )
        assert len(bot.edited_messages) == 1
        tr_edit = bot.edited_messages[0]
        assert tr_edit["chat_id"] == tg_chat
        assert tr_edit["msg_id"] == orig_tr_msg_id
        assert tr_edit["buttons"] is None
        assert tr_edit["file_bytes"] == render_transfer_card(
            amount_text="￥50.00", status="accepted", outgoing=False, memo="晚饭"
        )

        # Incoming red packet from Alice -> user opens on phone -> `10000` notice without send_id (fallback match)
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:203",
                    "thread_id": "wxid_alice",
                    "svr_id": "9103",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "red_packet",
                    "text": "[红包] 恭喜发财",
                    "payment": {
                        "kind": "red_packet",
                        "title": "恭喜发财",
                        "send_id": "send_alice_2",
                        "status": "unopened",
                        "claimable": True,
                    },
                },
            }
        )
        orig_rp_msg_id = bot.sent_files[-1]["id"]
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:204",
                    "thread_id": "wxid_alice",
                    "svr_id": "9104",
                    "is_sender": False,
                    "sender_name": "",
                    "msg_type": "system",
                    "text": "你领取了Alice的红包",
                    "payment_notice": {
                        "kind": "red_packet",
                        "status": "opened",
                        "send_id": "",
                        "is_own_packet": False,
                        "claimed_by_self": True,
                    },
                },
            }
        )
        assert len(bot.edited_messages) == 2
        assert len(bot.sent_messages) == 0
        rp_edit = bot.edited_messages[1]
        assert rp_edit["msg_id"] == orig_rp_msg_id
        assert rp_edit["buttons"] is None
        assert rp_edit["file_bytes"] == render_red_packet_card(title="恭喜发财", status="opened", is_group=False)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_via_bot_inline_red_packet_edits_via_edit_inline_bot_message(tmp_path: Path) -> None:
    store = Store(tmp_path / "rp_inline.db")
    store.owner = 42
    tg_chat = -1001234567892
    store.link("123456@chatroom", tg_chat, "测试群")

    bot = _FakeBot()
    user = _FakeUser(bot=bot)
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
    )
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=True)
    user.inline_handler = core.on_bot_inline_query
    user.emit_inline_send_hook = core.on_bot_inline_send

    try:
        # Outgoing claimable red packet -> sent via inline mode (`via @bot`)
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "123456@chatroom:301",
                    "thread_id": "123456@chatroom",
                    "is_group": True,
                    "svr_id": "9201",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "red_packet",
                    "text": "[红包] 群里发福利",
                    "payment": {
                        "kind": "red_packet",
                        "title": "群里发福利",
                        "send_id": "send_grp_inline_1",
                        "status": "unopened",
                        "claimable": True,
                    },
                },
            }
        )
        assert len(user.inline_clicks) == 1

        # All opened event arrives -> edits via `EditInlineBotMessageRequest` with newly uploaded photo
        await core.handle_event(
            {
                "id": 2,
                "type": "message.updated",
                "data": {
                    "change": "payment_status_changed",
                    "kind": "red_packet",
                    "thread_id": "123456@chatroom",
                    "svr_id": "9201",
                    "send_id": "send_grp_inline_1",
                    "status": "all_opened",
                    "is_sender": True,
                },
            }
        )
        assert len(bot.inline_edits) == 1
        req = bot.inline_edits[0]
        assert isinstance(req.id, types.InputBotInlineMessageID64)
        assert req.id.id == 900001
        assert isinstance(req.media, types.InputMediaPhoto)
        assert req.reply_markup is None
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_plain_text_fallback_payment_card_updates_in_place_without_echo_edit(tmp_path: Path) -> None:
    store = Store(tmp_path / "pay_text.db")
    store.owner = 42
    tg_chat = -1001234567893
    store.link("wxid_bob", tg_chat, "Bob")

    bot = _FakeBot()
    user = _FakeUser(bot=bot)
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="t",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True})),
    )
    core = BridgeCore(
        _make_config(tmp_path, render_image_cards=False), store, wechat, bot, user, user_authorized=True
    )

    try:
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_bob:401",
                    "thread_id": "wxid_bob",
                    "svr_id": "9301",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "transfer",
                    "text": "[转账] ￥20.00",
                    "payment": {
                        "kind": "transfer",
                        "paysubtype": 1,
                        "status": "pending",
                        "feedesc": "￥20.00",
                        "transfer_id": "tx_plain_20",
                        "claimable": False,
                    },
                },
            }
        )
        assert len(user.sent_messages) == 1
        orig_mid = user.sent_messages[0]["id"]

        await core.handle_event(
            {
                "id": 2,
                "type": "message.updated",
                "data": {
                    "change": "payment_status_changed",
                    "kind": "transfer",
                    "thread_id": "wxid_bob",
                    "svr_id": "9301",
                    "transfer_id": "tx_plain_20",
                    "status": "expired",
                    "is_sender": True,
                },
            }
        )
        assert len(user.edited_messages) == 1
        assert user.edited_messages[0]["msg_id"] == orig_mid
        assert "已过期" in (user.edited_messages[0]["text"] or "")

        # Telegram echoing our own user edit must be ignored by `handle_telethon_edit_event`
        edit_ev = SimpleNamespace(
            chat_id=tg_chat,
            sender_id=42,
            message=SimpleNamespace(
                id=orig_mid,
                sender_id=42,
                raw_text=user.edited_messages[0]["text"],
                fwd_from=None,
                reply_to=None,
                photo=None,
                video=None,
                document=None,
                voice=None,
                sticker=None,
                geo=None,
            ),
        )
        edit_res = await core.handle_telethon_edit_event(edit_ev, via_bot=False)
        assert edit_res == {"status": "ignored"}
    finally:
        await core.stop()
        await wechat.close()
        store.close()
