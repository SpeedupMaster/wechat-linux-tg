"""Regression & feature tests for right-aligned user-owned cards (forwards, red packets, transfers, calls) and call card merging."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from telethon import errors as tg_errors
from telethon.tl import types

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


def _make_config(tmp_path: Path, *, web_app_url: str = "") -> BridgeConfig:
    return BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        render_image_cards=True,
        web_app_url=web_app_url,
        tg_forward_window_sec=0.03,
        tg_forward_max_wait_sec=0.2,
    )


class _FakeBot:
    def __init__(self) -> None:
        self._next_id = 100
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []
        self.uploaded_files: list[dict[str, Any]] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999999, username="wxbridge_test_bot")

    async def get_input_entity(self, target: Any) -> Any:
        return types.InputPeerChannel(channel_id=abs(int(target)), access_hash=0)

    async def upload_file(self, data: bytes, *, file_name: str = "") -> Any:
        self.uploaded_files.append({"data": data, "file_name": file_name})
        return SimpleNamespace(file_name=file_name, size=len(data))

    async def __call__(self, req: Any) -> Any:
        # Handle UploadMediaRequest for inline card photo upload
        if type(req).__name__ == "UploadMediaRequest":
            return SimpleNamespace(
                photo=types.Photo(
                    id=777001,
                    access_hash=12345,
                    file_reference=b"ref",
                    date=datetime.now(UTC),
                    sizes=[],
                    dc_id=1,
                )
            )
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

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        rec = {"chat_id": chat_id, "msg_id": msg_id, "text": text, **kwargs}
        self.edited_messages.append(rec)
        return SimpleNamespace(id=msg_id, message=text)

    async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        self.deleted_messages.append((int(chat_id), [int(m) for m in msg_ids]))


class _FakeUser:
    """User client supporting send_message, send_file, edit_message, delete_messages, and inline_query."""

    def __init__(self, *, bot: _FakeBot | None = None, inline_enabled: bool = True) -> None:
        self._next_id = 5000
        self._bot = bot
        self.inline_enabled = inline_enabled
        self.connected = True
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.deleted_messages: list[tuple[int, list[int]]] = []
        self.inline_clicks: list[dict[str, Any]] = []
        self.inline_handler: Any = None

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

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        rec = {"chat_id": chat_id, "msg_id": msg_id, "text": text, **kwargs}
        self.edited_messages.append(rec)
        return SimpleNamespace(id=msg_id, message=text)

    async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        self.deleted_messages.append((int(chat_id), [int(m) for m in msg_ids]))

    async def inline_query(self, bot_peer: Any, query: str, *, entity: Any = None) -> list[Any]:
        if not self.inline_enabled:
            raise tg_errors.BotInlineDisabledError(request=None)
        answered: list[Any] = []

        class _Builder:
            async def photo(self, photo: Any, *, id: str, text: str = "", parse_mode: str = "html", buttons: Any = None) -> dict[str, Any]:
                return {"kind": "photo", "photo": photo, "id": id, "text": text, "buttons": buttons}

            async def article(self, *, title: str, id: str, text: str = "", parse_mode: str = "html", link_preview: bool = False, buttons: Any = None) -> dict[str, Any]:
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
                return SimpleNamespace(
                    id=user_self._next_id,
                    message=self.item.get("text") or "",
                    photo=SimpleNamespace(id=9000 + user_self._next_id) if self.item.get("kind") == "photo" else None,
                    date=int(datetime.now(UTC).timestamp()),
                )

        return [_FakeInlineResult(item) for item in answered]


# ---------------------------------------------------------------------------
# 1. Phone-sent red packet & transfer cards appear on RIGHT (via user) without echo loop
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phone_sent_red_packet_and_transfer_cards_route_to_right_without_echo(tmp_path: Path) -> None:
    wx_sent_texts: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/text":
            wx_sent_texts.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "svr_id": "sv_echo", "msg_uid": "wxid_alice:999"})
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "pay_right.db")
    store.owner = 42
    tg_chat = -1009001
    store.link("wxid_alice", tg_chat, "Alice")

    bot = _FakeBot()
    user = _FakeUser(bot=bot)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=True)
    user.inline_handler = core.on_bot_inline_query

    try:
        # Outgoing phone-sent transfer -> sent via `user` (RIGHT side!), NOT `bot`
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:101",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_tr_out_1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "transfer",
                    "text": "晚饭 AA",
                    "payment": {"feedesc": "¥66.00", "memo": "晚饭 AA", "claimable": False},
                },
            }
        )
        assert len(user.sent_files) == 1
        assert user.sent_files[0]["filename"] == "transfer_card.png"
        assert "手机端" not in (user.sent_files[0].get("caption") or "")
        assert len(bot.sent_files) == 0

        # Self-echo check: Telethon emitting that user-sent transfer message back MUST NOT loop to WeChat!
        echo_msg = SimpleNamespace(
            id=user.sent_files[0]["id"],
            action=None,
            sender_id=42,
            raw_text="",
            message="",
            fwd_from=None,
            reply_to=None,
            grouped_id=None,
            geo=None,
            voice=None,
            sticker=None,
            photo=SimpleNamespace(id=8001),
            video=None,
            document=None,
            media=types.MessageMediaPhoto(photo=SimpleNamespace(id=8001)),
        )
        echo_res = await core.handle_telethon_outgoing_event(
            SimpleNamespace(chat_id=tg_chat, sender_id=42, is_private=False, message=echo_msg)
        )
        assert echo_res is None
        assert wx_sent_texts == []

        # Outgoing phone-sent red packet -> sent via `user` (RIGHT side!), NOT `bot`
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:102",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_rp_out_1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "red_packet",
                    "text": "恭喜发财，大吉大利",
                    "payment": {"title": "恭喜发财，大吉大利", "claimable": False},
                },
            }
        )
        assert len(user.sent_files) == 2
        assert user.sent_files[1]["filename"] == "red_packet_card.png"
        assert len(bot.sent_files) == 0

        # Incoming red packet from Alice -> still sent via `bot` (LEFT side) with claim button!
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:103",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_rp_in_1",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "red_packet",
                    "text": "新年快乐",
                    "payment": {"title": "新年快乐", "claimable": True},
                },
            }
        )
        assert len(bot.sent_files) == 1
        assert bot.sent_files[0].get("buttons") is not None
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 2. Merged forwarded chat history card on RIGHT (both TG multi-forward & phone-sent)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_merged_chat_history_cards_route_to_right_for_tg_forward_and_phone(tmp_path: Path) -> None:
    sent_wx_texts: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/text":
            body = json.loads(req.content.decode("utf-8"))
            sent_wx_texts.append(body)
            idx = len(sent_wx_texts)
            return httpx.Response(
                200,
                json={"ok": True, "local_id": 200 + idx, "svr_id": f"sv_fwd_{idx}", "msg_uid": f"{body['thread_id']}:{200 + idx}"},
            )
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "hist_right.db")
    store.owner = 42
    tg_chat = -1009002
    store.link("wxid_bob", tg_chat, "Bob")

    bot = _FakeBot()
    user = _FakeUser(bot=bot, inline_enabled=True)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(
        _make_config(tmp_path, web_app_url="https://reader.example.com"),
        store,
        wechat,
        bot,
        user,
        user_authorized=True,
    )
    user.inline_handler = core.on_bot_inline_query

    def _mk_fwd(msg_id: int, txt: str, ts: int, name: str) -> Any:
        fwd_hdr = SimpleNamespace(
            date=datetime.fromtimestamp(ts, tz=UTC),
            from_id=None,
            from_name=name,
            saved_from_peer=None,
            saved_from_msg_id=None,
            channel_post=None,
        )
        msg_ns = SimpleNamespace(
            id=msg_id,
            action=None,
            sender_id=42,
            raw_text=txt,
            message=txt,
            fwd_from=fwd_hdr,
            reply_to=None,
            grouped_id=None,
            geo=None,
            voice=None,
            sticker=None,
            photo=None,
            video=None,
            document=None,
            media=None,
        )
        return SimpleNamespace(chat_id=tg_chat, sender_id=42, is_private=False, message=msg_ns)

    try:
        # Part A: TG multi-forward -> sends merged text to WeChat, deletes raw forwards, posts right-aligned card via user inline!
        await core.handle_telethon_outgoing_event(_mk_fwd(701, "第一条讨论要点", 1735020100, "Alice"))
        await core.handle_telethon_outgoing_event(_mk_fwd(702, "第二条确认结论", 1735020160, "Charlie"))
        await core.flush_tg_forwards(tg_chat, 0)

        assert len(sent_wx_texts) == 1
        # Right-aligned card posted via user inline mode with [📜 查看聊天记录] button!
        assert len(user.inline_clicks) == 1
        assert user.inline_clicks[0]["kind"] == "photo"
        assert user.inline_clicks[0]["buttons"] is not None
        # Original raw forwarded messages were deleted cleanly
        deleted_ids = [mid for _cid, mids in user.deleted_messages for mid in mids]
        assert 701 in deleted_ids and 702 in deleted_ids

        # Part B: Phone-sent outgoing chat_history (inline disabled fallback -> direct user.send_file on RIGHT!)
        user.inline_enabled = False
        await core.handle_event(
            {
                "id": 10,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_bob:301",
                    "thread_id": "wxid_bob",
                    "svr_id": "sv_ch_out_1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "chat_history",
                    "chat_history": {
                        "title": "群聊的聊天记录",
                        "items": [{"sender": "Alice", "time": "10:00", "content": "方案通过"}],
                    },
                },
            }
        )
        assert len(user.sent_files) == 1
        assert user.sent_files[0]["filename"] == "chat_history_card.png"
        assert "https://reader.example.com/history/" in (user.sent_files[0].get("caption") or "")
        assert len(bot.sent_files) == 0
    finally:
        await core.stop()
        await wechat.close()
        store.close()


# ---------------------------------------------------------------------------
# 3. Incoming phone-answered/rejected call cards & right-aligned phone-dialed call cards
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_phone_call_cards_notify_and_update_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "calls_right.db")
    store.owner = 42
    tg_chat = -1009003
    store.link("wxid_alice", tg_chat, "Alice")

    bot = _FakeBot()
    user = _FakeUser(bot=bot, inline_enabled=True)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(
        _make_config(tmp_path),
        store,
        wechat,
        bot,
        user,
        user_authorized=True,
    )

    try:
        # Part A: Standalone phone-dialed outgoing call record -> posted RIGHT via user with blockquote UI, no buttons!
        await core.handle_event(
            {
                "id": 22,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:402",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_call_phone_1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "call",
                    "text": "[视频通话] 通话时长 03:45",
                    "call": {"media": "video", "status": "completed", "duration_text": "03:45", "text": "通话时长 03:45"},
                },
            }
        )
        assert len(user.sent_messages) == 1
        assert "📹 <b>微信视频通话</b>" in user.sent_messages[0]["text"]
        assert "<blockquote>" in user.sent_messages[0]["text"]
        assert "时长：<b>3:45</b>" in user.sent_messages[0]["text"]
        assert user.sent_messages[0].get("buttons") is None
        assert len(bot.sent_messages) == 0

        # Part B: Inbound voice call -> notifies to answer on phone (no reject button) -> answered on phone ->
        # call.ended updates to neutral state -> trailing type-50 upgrades card in place with duration & connect time!
        await core.calls.on_call_offered(
            {"call_id": "wxcall_in_phone", "thread_id": "wxid_alice", "peer_name": "Alice", "media": "voice"}
        )
        assert len(bot.sent_messages) == 1
        inbound_bot_id = bot.sent_messages[-1]["id"]
        assert bot.sent_messages[-1].get("buttons") is None
        assert bot.sent_messages[-1]["text"] == (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>Alice</b>\n"
            "状态：🟡 正在响铃</blockquote>\n"
            "📱 请在手机上接听。"
        )

        await core.calls.on_call_ended({"call_id": "wxcall_in_phone", "reason": "ringing_ended"})
        assert bot.edited_messages[-1]["msg_id"] == inbound_bot_id
        assert bot.edited_messages[-1]["buttons"] is None
        assert bot.edited_messages[-1]["text"] == (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>Alice</b>\n"
            "状态：⚪ 响铃已结束</blockquote>"
        )

        # create_time = 2026-12-31 16:20:05 CST (1798705205) minus 42s => connected at 16:19 CST
        await core.handle_event(
            {
                "id": 23,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:403",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_call_in_elsewhere",
                    "create_time": 1798705205,
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "call",
                    "text": "[语音通话] 通话时长 00:42",
                    "call": {"media": "voice", "status": "completed", "duration_text": "00:42", "text": "通话时长 00:42"},
                },
            }
        )
        assert len(bot.sent_messages) == 1  # Merged into inbound bot card, no duplicate!
        expected_elsewhere = (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>Alice</b>\n"
            "状态：⚪ 已在其他设备接听\n"
            "时长：<b>0:42</b>（<code>16:19</code> 接通）</blockquote>"
        )
        assert bot.edited_messages[-1]["msg_id"] == inbound_bot_id
        assert bot.edited_messages[-1]["text"] == expected_elsewhere
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_inbound_call_card_updates_on_phone_reject_cancel_and_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "calls_bq.db")
    store.owner = 42
    tg_chat = -1009004
    store.link("wxid_lipeng", tg_chat, "李鹏")

    bot = _FakeBot()
    user = _FakeUser(bot=bot, inline_enabled=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=True)

    try:
        # 1. Inbound video call rejected on phone -> call.ended -> type-50 ("已拒绝", status="rejected") merges in place!
        await core.calls.on_call_offered(
            {"call_id": "wxcall_lp_rej", "thread_id": "wxid_lipeng", "peer_name": "李鹏", "media": "video"}
        )
        assert len(bot.sent_messages) == 1
        rej_card_id = bot.sent_messages[-1]["id"]
        assert "📹 <b>微信视频来电</b>" in bot.sent_messages[-1]["text"]
        assert "📱 请在手机上接听。" in bot.sent_messages[-1]["text"]
        assert bot.sent_messages[-1].get("buttons") is None

        await core.calls.on_call_ended({"call_id": "wxcall_lp_rej", "reason": "ringing_ended"})
        await core.handle_event(
            {
                "id": 31,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_lipeng:501",
                    "thread_id": "wxid_lipeng",
                    "svr_id": "sv_lp_501",
                    "is_sender": False,
                    "sender_name": "李鹏",
                    "msg_type": "call",
                    "text": "[视频通话] 已拒绝",
                    "call": {"media": "video", "status": "rejected", "text": "已拒绝"},
                },
            }
        )
        assert len(bot.sent_messages) == 1  # Updated in place, no duplicate!
        assert bot.edited_messages[-1]["msg_id"] == rej_card_id
        assert bot.edited_messages[-1]["text"] == (
            "📹 <b>微信视频来电</b>\n"
            "<blockquote>来电人：<b>李鹏</b>\n"
            "状态：⚪ 已拒绝</blockquote>"
        )

        # 2. Race: caller cancels and type-50 ("对方已取消") arrives BEFORE call.ended ->
        # updates immediately and late call.ended does NOT overwrite it back to 响铃已结束!
        await core.calls.on_call_offered(
            {"call_id": "wxcall_lp_cancel", "thread_id": "wxid_lipeng", "peer_name": "李鹏", "media": "voice"}
        )
        assert len(bot.sent_messages) == 2
        cancel_card_id = bot.sent_messages[-1]["id"]
        await core.handle_event(
            {
                "id": 32,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_lipeng:502",
                    "thread_id": "wxid_lipeng",
                    "svr_id": "sv_lp_502",
                    "is_sender": False,
                    "sender_name": "李鹏",
                    "msg_type": "call",
                    "text": "[语音通话] 对方已取消",
                    "call": {"media": "voice", "status": "cancelled", "text": "对方已取消"},
                },
            }
        )
        edits_after_merge = len(bot.edited_messages)
        assert bot.edited_messages[-1]["msg_id"] == cancel_card_id
        assert bot.edited_messages[-1]["text"] == (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>李鹏</b>\n"
            "状态：⚪ 对方已取消</blockquote>"
        )
        # Late call.ended must be ignored
        await core.calls.on_call_ended({"call_id": "wxcall_lp_cancel", "reason": "ringing_ended"})
        assert len(bot.edited_messages) == edits_after_merge
        assert len(bot.sent_messages) == 2
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_mini_program_card_right_aligned_without_meta_or_buttons(tmp_path: Path) -> None:
    store = Store(tmp_path / "mp_right.db")
    store.owner = 42
    store.link("wxid_alice", -1009911, "Alice")

    cfg = _make_config(tmp_path, web_app_url="https://reader.example.com")
    bot = _FakeBot()
    user = _FakeUser(bot=bot, inline_enabled=True)
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    core = BridgeCore(cfg, store, wechat, bot, user)
    try:
        await core.handle_event(
            {
                "id": 91,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:901",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_mp_self",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "link",
                    "link": {
                        "title": "Oeat | 西餐",
                        "description": "4.6 ¥128/人 芳村 西餐",
                        "url": "https://mp.weixin.qq.com/mp/waerrpage?appid=wx734c1ad7b3562129#wechat_redirect",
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
        assert not bot.sent_files
        assert not user.inline_clicks
        assert len(user.sent_files) == 1
        sent_mp = user.sent_files[0]
        assert sent_mp["filename"] == "mini_program_card.png"
        assert sent_mp["data"].startswith(b"\x89PNG\r\n\x1a\n")
        assert sent_mp.get("buttons") is None
        assert not (sent_mp.get("caption") or "")
    finally:
        await core.stop()
        await wechat.close()
        store.close()
