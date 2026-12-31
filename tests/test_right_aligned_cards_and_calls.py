"""Regression & feature tests for right-aligned user-owned cards (forwards, red packets, transfers, calls) and call card merging."""

from __future__ import annotations

import asyncio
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
        call_relay_enabled=True,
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


class _FakeCallDriver:
    def __init__(self) -> None:
        self.connected_event = asyncio.Event()

    def bind_callbacks(self, **_kw: Any) -> None:
        pass

    async def connect_p2p(self, user_id: int, **_kw: Any) -> str:
        self.connected_event.set()
        return "connected"

    async def send_audio(self, user_id: int, pcm_bytes: bytes) -> None:
        pass

    async def send_video(self, user_id: int, width: int, height: int, i420_bytes: bytes) -> None:
        pass

    async def leave(self, user_id: int) -> None:
        pass

    async def close(self) -> None:
        pass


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
# 3. Outgoing call cards on RIGHT + live call card updates + type-50 record merging
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_outgoing_call_card_moves_right_and_merges_call_record_updates(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/calls/current":
            return httpx.Response(200, json={"ok": True, "active_call": None, "virtual_cam_ready": False})
        if req.url.path == "/v1/calls/dial":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "call": {
                        "call_id": "wxcall_out_1",
                        "thread_id": "wxid_alice",
                        "peer_name": "Alice",
                        "media": "voice",
                        "state": "dialing_out",
                        "revision": 1,
                    },
                },
            )
        if req.url.path == "/v1/calls/hangup":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "calls_right.db")
    store.owner = 42
    tg_chat = -1009003
    store.link("wxid_alice", tg_chat, "Alice")

    bot = _FakeBot()
    user = _FakeUser(bot=bot, inline_enabled=True)
    driver = _FakeCallDriver()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(
        _make_config(tmp_path),
        store,
        wechat,
        bot,
        user,
        relay=SimpleNamespace(is_connected=lambda: True),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )
    user.inline_handler = core.on_bot_inline_query

    try:
        # Part A: Outbound call initiated from TG -> bot posts live control card -> ends -> reposts RIGHT via user & deletes bot card!
        res = await core.calls.start_outbound_call(
            thread_id="wxid_alice",
            peer_name="Alice",
            media="voice",
            notify_chat_id=tg_chat,
        )
        assert res["ok"] is True
        await asyncio.wait_for(driver.connected_event.wait(), timeout=2.0)
        await asyncio.sleep(0.05)

        assert len(bot.sent_messages) == 1
        temp_bot_msg_id = bot.sent_messages[0]["id"]

        # End the call -> finalized outgoing call card moves to RIGHT (`user.sent_messages`) & deletes temp bot card
        await core.calls.on_call_ended({"call_id": "wxcall_out_1", "reason": "remote_ended", "duration_sec": 0})
        assert len(user.sent_messages) == 1
        right_call_msg_id = user.sent_messages[0]["id"]
        assert "微信语音通话" in user.sent_messages[0]["text"]
        bot_deleted = [mid for _cid, mids in bot.deleted_messages for mid in mids]
        assert temp_bot_msg_id in bot_deleted

        # Subsequent WeChat type-50 call record arrives -> MERGES into the right-side user card via user.edit_message (NO duplicate)!
        await core.handle_event(
            {
                "id": 21,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:401",
                    "thread_id": "wxid_alice",
                    "svr_id": "sv_call_merge_1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "call",
                    "text": "[语音通话] 对方已拒绝",
                    "call": {"media": "voice", "status": "rejected", "text": "对方已拒绝"},
                },
            }
        )
        assert len(user.sent_messages) == 1  # No duplicate user message!
        assert len(bot.sent_messages) == 1   # No duplicate bot message!
        assert len(user.edited_messages) == 1
        assert user.edited_messages[0]["msg_id"] == right_call_msg_id
        assert "对方已拒绝" in user.edited_messages[0]["text"]

        # Part B: Standalone phone-dialed outgoing call record (no recent live call) -> posted RIGHT via user!
        user.inline_enabled = False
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
                    "call": {"media": "video", "status": "connected", "duration_text": "03:45", "text": "通话时长 03:45"},
                },
            }
        )
        assert len(user.sent_messages) == 2
        assert "微信视频通话" in user.sent_messages[1]["text"]
        assert "<blockquote>" in user.sent_messages[1]["text"]
        assert "时长：<b>3:45</b>" in user.sent_messages[1]["text"]
        assert len(bot.sent_messages) == 1  # Still no bot message for outgoing call!

        # Part C: Inbound call answered on phone -> live bot card ends -> subsequent type-50 duration upgrades bot card in place!
        # create_time = 2026-12-31 16:20:05 CST (1798705205) minus 42s => connected at 16:19 CST
        await core.calls.on_call_offered(
            {"call_id": "wxcall_in_phone", "thread_id": "wxid_alice", "peer_name": "Alice", "media": "voice"}
        )
        assert len(bot.sent_messages) == 2
        inbound_bot_id = bot.sent_messages[-1]["id"]
        await core.calls.on_call_ended({"call_id": "wxcall_in_phone", "reason": "remote_ended", "duration_sec": 0})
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
                    "call": {"media": "voice", "status": "connected", "duration_text": "00:42", "text": "通话时长 00:42"},
                },
            }
        )
        assert len(bot.sent_messages) == 2  # Merged into inbound bot card, no duplicate!
        expected_elsewhere = (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>Alice</b>\n"
            "状态：⚪ 已在其他设备接听\n"
            "时长：<b>0:42</b>（<code>16:19</code> 接通）</blockquote>"
        )
        assert any(e["msg_id"] == inbound_bot_id and e["text"] == expected_elsewhere for e in bot.edited_messages)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_blockquote_call_card_hangup_actor_and_connect_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TZ", "Asia/Shanghai")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/calls/answer":
            return httpx.Response(200, json={"ok": True, "call": {"revision": 2, "state": "connected"}})
        if req.url.path == "/v1/calls/hangup":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(200, json={"ok": True})

    store = Store(tmp_path / "calls_bq.db")
    store.owner = 42
    tg_chat = -1009004
    store.link("wxid_lipeng", tg_chat, "李鹏")

    bot = _FakeBot()
    user = _FakeUser(bot=bot, inline_enabled=False)
    driver = _FakeCallDriver()
    wechat = WeChatdClient(base_url="http://wechatd", token="t", transport=httpx.MockTransport(handler))
    core = BridgeCore(
        _make_config(tmp_path),
        store,
        wechat,
        bot,
        user,
        relay=SimpleNamespace(is_connected=lambda: True),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )

    try:
        # 1. Inbound voice call answered on TG at 10:44:08 CST, remote hangs up after 46s, then type-50 merges
        await core.calls.on_call_offered(
            {"call_id": "wxcall_lp_1", "thread_id": "wxid_lipeng", "peer_name": "李鹏", "media": "voice"}
        )
        await asyncio.wait_for(driver.connected_event.wait(), timeout=2.0)
        for _ in range(20):
            if core.calls.active_session is not None and core.calls.active_session.wx_state == "connected":
                break
            await asyncio.sleep(0.02)
        sess = core.calls.active_session
        assert sess is not None
        conn_ts = 1798685048.0  # 2026-12-31 10:44:08 Asia/Shanghai
        sess.connected_wall_ts = conn_ts

        await core.calls.on_call_ended({"call_id": "wxcall_lp_1", "reason": "remote_ended", "duration_sec": 45})
        want_remote_hangup_45 = (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>李鹏</b>\n"
            "状态：⚪ 通话已结束（对方已挂断）\n"
            "时长：<b>0:45</b>（<code>10:44</code> 接通）</blockquote>"
        )
        assert bot.edited_messages[-1]["text"] == want_remote_hangup_45

        # Trailing WCDB type-50 record refines duration to 0:46 while preserving（对方已挂断）and（10:44 接通）
        await core.handle_event(
            {
                "id": 31,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_lipeng:501",
                    "thread_id": "wxid_lipeng",
                    "svr_id": "sv_lp_501",
                    "create_time": int(conn_ts) + 46,
                    "is_sender": False,
                    "sender_name": "李鹏",
                    "msg_type": "call",
                    "text": "[语音通话] 通话时长 00:46",
                    "call": {"media": "voice", "status": "completed", "duration_text": "00:46", "text": "通话时长 00:46"},
                },
            }
        )
        want_remote_hangup_46 = (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>李鹏</b>\n"
            "状态：⚪ 通话已结束（对方已挂断）\n"
            "时长：<b>0:46</b>（<code>10:44</code> 接通）</blockquote>"
        )
        assert bot.edited_messages[-1]["text"] == want_remote_hangup_46

        # 2. Inbound call where TG owner hangs up (/hangup) ->（已挂断）preserved across type-50 merge
        driver.connected_event.clear()
        await core.calls.on_call_offered(
            {"call_id": "wxcall_lp_2", "thread_id": "wxid_lipeng", "peer_name": "李鹏", "media": "voice"}
        )
        await asyncio.wait_for(driver.connected_event.wait(), timeout=2.0)
        for _ in range(20):
            if core.calls.active_session is not None and core.calls.active_session.wx_state == "connected":
                break
            await asyncio.sleep(0.02)
        sess2 = core.calls.active_session
        assert sess2 is not None
        sess2.connected_wall_ts = 1798688700.0  # 2026-12-31 11:45:00 Asia/Shanghai

        ok, _msg = await core.calls.hangup_active_call()
        assert ok is True
        await core.handle_event(
            {
                "id": 32,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_lipeng:502",
                    "thread_id": "wxid_lipeng",
                    "svr_id": "sv_lp_502",
                    "create_time": 1798688700 + 75,
                    "is_sender": False,
                    "sender_name": "李鹏",
                    "msg_type": "call",
                    "text": "[语音通话] 通话时长 01:15",
                    "call": {"media": "voice", "status": "completed", "duration_text": "01:15", "text": "通话时长 01:15"},
                },
            }
        )
        want_local_hangup = (
            "📞 <b>微信语音来电</b>\n"
            "<blockquote>来电人：<b>李鹏</b>\n"
            "状态：⚪ 通话已结束（已挂断）\n"
            "时长：<b>1:15</b>（<code>11:45</code> 接通）</blockquote>"
        )
        assert bot.edited_messages[-1]["text"] == want_local_hangup
    finally:
        await core.stop()
        await wechat.close()
        store.close()
