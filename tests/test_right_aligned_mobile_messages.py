"""Tests for right-aligned user-client delivery of mobile/self-sent WeChat messages."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from PIL import Image
from telethon import errors as tg_errors
from telethon.tl import types

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


def _make_config(
    tmp_path: Path,
    *,
    album_window_sec: float = 0.0,
    render_image_cards: bool = True,
    voice_stt_button: bool = True,
) -> BridgeConfig:
    return BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        data_dir=tmp_path,
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        album_window_sec=album_window_sec,
        render_image_cards=render_image_cards,
        voice_stt_button=voice_stt_button,
    )


def _make_png_bytes(color: tuple[int, int, int] = (80, 160, 240), size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_webp_bytes(color: tuple[int, int, int] = (200, 120, 40), size: tuple[int, int] = (128, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="WEBP")
    return buf.getvalue()


class _FakeBot:
    def __init__(self) -> None:
        self._next_id = 100
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.uploaded_files: list[dict[str, Any]] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999999, username="wxbridge_test_bot")

    async def get_input_entity(self, target: Any) -> Any:
        return types.InputPeerChannel(channel_id=abs(int(target)), access_hash=0)

    async def upload_file(self, data: bytes, *, file_name: str = "") -> Any:
        self.uploaded_files.append({"data": data, "file_name": file_name})
        return SimpleNamespace(file_name=file_name, size=len(data))

    async def __call__(self, req: Any) -> Any:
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
        if isinstance(file, list):
            msgs = []
            for idx, item in enumerate(file):
                self._next_id += 1
                raw = item.getvalue() if hasattr(item, "getvalue") else item
                fname = getattr(item, "name", "")
                cap = kwargs.get("caption") if idx == 0 else ""
                rec = {"id": self._next_id, "chat_id": chat_id, "data": raw, "filename": fname, **kwargs}
                self.sent_files.append(rec)
                msgs.append(
                    SimpleNamespace(
                        id=self._next_id,
                        message=cap or "",
                        photo=SimpleNamespace(id=5000 + self._next_id),
                        date=int(datetime.now(UTC).timestamp()),
                    )
                )
            return msgs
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


class _FakeUser:
    def __init__(
        self,
        *,
        inline_enabled: bool = True,
        fail_send_message: Exception | None = None,
        fail_send_file: Exception | None = None,
    ) -> None:
        self._next_id = 5000
        self.connected = True
        self.inline_enabled = inline_enabled
        self.fail_send_message = fail_send_message
        self.fail_send_file = fail_send_file
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.inline_clicks: list[dict[str, Any]] = []
        self.inline_handler: Any = None
        self.on_before_send_file: Any = None

    def is_connected(self) -> bool:
        return self.connected

    async def get_me(self) -> Any:
        return SimpleNamespace(id=42, first_name="Owner", username="owner_tg")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        if self.fail_send_message is not None:
            raise self.fail_send_message
        self._next_id += 1
        rec = {"id": self._next_id, "chat_id": chat_id, "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._next_id, message=text, date=int(datetime.now(UTC).timestamp()))

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any) -> Any:
        if callable(self.on_before_send_file):
            await self.on_before_send_file(chat_id, file, kwargs)
        if self.fail_send_file is not None:
            raise self.fail_send_file
        if isinstance(file, list):
            msgs = []
            for idx, item in enumerate(file):
                self._next_id += 1
                raw = item.getvalue() if hasattr(item, "getvalue") else item
                fname = getattr(item, "name", "")
                cap = kwargs.get("caption") if idx == 0 else ""
                rec = {"id": self._next_id, "chat_id": chat_id, "data": raw, "filename": fname, **kwargs}
                self.sent_files.append(rec)
                msgs.append(
                    SimpleNamespace(
                        id=self._next_id,
                        message=cap or "",
                        photo=SimpleNamespace(id=8000 + self._next_id),
                        date=int(datetime.now(UTC).timestamp()),
                    )
                )
            return msgs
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

    async def inline_query(self, bot_peer: Any, query: str, *, entity: Any = None) -> list[Any]:
        if not self.inline_enabled:
            raise tg_errors.BotInlineDisabledError(request=None)
        answered: list[Any] = []

        class _Builder:
            async def photo(
                self, photo: Any, *, id: str, text: str = "", parse_mode: str = "html", buttons: Any = None
            ) -> dict[str, Any]:
                return {"kind": "photo", "photo": photo, "id": id, "text": text, "buttons": buttons}

            async def article(
                self, *, title: str, id: str, text: str = "", parse_mode: str = "html", link_preview: bool = False, buttons: Any = None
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
                return SimpleNamespace(
                    id=user_self._next_id,
                    message=self.item.get("text") or "",
                    photo=SimpleNamespace(id=9000 + user_self._next_id) if self.item.get("kind") == "photo" else None,
                    date=int(datetime.now(UTC).timestamp()),
                )

        return [_FakeInlineResult(item) for item in answered]


@pytest.mark.asyncio
async def test_mobile_text_direct_group_chunked_and_basic_group_quote(tmp_path: Path) -> None:
    """Mobile-sent text (DM, group, long chunked text) goes right-aligned via user without `我 (手机端)` header."""
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", -100111111, "Alice")
    store.link("room_dev@chatroom", -100222222, "Dev Group")
    store.link("wxid_bob", -555555, "Bob Basic Group")
    # Basic group: bot side has msg_id=101, user side has msg_id=701
    store.map_message(-555555, "bot", 101, "wxid_bob", "u_bob_1", "svr_bob_1")
    store.map_message(-555555, "user", 701, "wxid_bob", "u_bob_1", "svr_bob_1")

    bot = _FakeBot()
    user = _FakeUser()
    wechat = WeChatdClient(
        base_url="http://wechatd",
        token="tok",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"ok": True})),
    )
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=True)

    try:
        # 1. Direct chat mobile text
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:1",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_1",
                    "is_group": False,
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": "手机端发的消息",
                },
            }
        )
        assert len(bot.sent_messages) == 0
        assert len(user.sent_messages) == 1
        assert user.sent_messages[0]["text"] == "手机端发的消息"
        assert user.sent_messages[0]["silent"] is True
        assert store.wx_for_tg(-100111111, user.sent_messages[0]["id"], side="user") == (
            "wxid_alice:1",
            "svr_1",
        )

        # 2. Group chat mobile text -> also right-aligned without `<b>我</b>` header
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "room_dev@chatroom:2",
                    "thread_id": "room_dev@chatroom",
                    "svr_id": "svr_2",
                    "is_group": True,
                    "is_sender": True,
                    "sender_name": "我自己",
                    "msg_type": "text",
                    "text": "群里手机端发言",
                },
            }
        )
        assert len(bot.sent_messages) == 0
        assert len(user.sent_messages) == 2
        assert user.sent_messages[1]["text"] == "群里手机端发言"

        # 3. Long mobile text (> 3800 chars) -> all chunks sent via user & all guarded against echo loop
        long_text = "A" * 4500
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:3",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_3",
                    "is_group": False,
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": long_text,
                },
            }
        )
        assert len(bot.sent_messages) == 0
        assert len(user.sent_messages) == 4  # 2 chunks added
        chunk1_id = user.sent_messages[2]["id"]
        chunk2_id = user.sent_messages[3]["id"]
        assert user.sent_messages[3]["reply_to"] == chunk1_id
        # Both chunk IDs must be suppressed as self-sent user messages
        assert core._consume_self_sent_user_msg(-100111111, SimpleNamespace(id=chunk1_id, message="")) is True
        assert core._consume_self_sent_user_msg(-100111111, SimpleNamespace(id=chunk2_id, message="")) is True

        # 4. Basic group quote must resolve user-side reply_to (701, NOT bot-side 101)
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_bob:4",
                    "thread_id": "wxid_bob",
                    "svr_id": "svr_4",
                    "is_group": False,
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": "回复一下",
                    "quote": {"svr_id": "svr_bob_1", "sender_name": "Bob", "text": "原消息"},
                },
            }
        )
        assert len(bot.sent_messages) == 0
        assert user.sent_messages[4]["reply_to"] == 701
        assert user.sent_messages[4]["text"] == "回复一下"
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_mobile_sticker_right_aligned_without_header_or_reply_pill(tmp_path: Path) -> None:
    """Mobile-sent sticker goes directly to user right side with NO `我 (手机端)` text bubble and NO reply_to pill."""
    webp_bytes = _make_webp_bytes()
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", -100111111, "Alice")
    store.link("room_dev@chatroom", -100222222, "Dev Group")

    def handler(req: httpx.Request) -> httpx.Response:
        if "/media" in req.url.path:
            return httpx.Response(200, content=webp_bytes, headers={"content-type": "image/webp"})
        return httpx.Response(200, json={"ok": True})

    bot = _FakeBot()
    user = _FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path), store, wechat, bot, user, user_authorized=True)

    try:
        # 1. Mobile self-sent sticker -> single borderless sticker via user, ZERO bot messages, NO reply_to!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:10",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_10",
                    "is_group": False,
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "sticker",
                },
            }
        )
        assert len(bot.sent_messages) == 0
        assert len(bot.sent_files) == 0
        assert len(user.sent_messages) == 0
        assert len(user.sent_files) == 1
        stk = user.sent_files[0]
        assert stk.get("caption") is None
        assert stk.get("reply_to") is None
        assert stk.get("silent") is True
        assert any(isinstance(a, types.DocumentAttributeSticker) for a in (stk.get("attributes") or []))
        assert core._recent_stickers.get((-100111111, stk["id"])) == (webp_bytes, "image/webp")
        assert core._consume_self_sent_user_msg(-100111111, SimpleNamespace(id=stk["id"], message="")) is True

        # 2. Other group member's sticker still goes via bot with silent `<b>张三</b>` header + reply_to
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "room_dev@chatroom:11",
                    "thread_id": "room_dev@chatroom",
                    "svr_id": "svr_11",
                    "is_group": True,
                    "is_sender": False,
                    "sender_name": "张三",
                    "msg_type": "sticker",
                },
            }
        )
        assert len(bot.sent_messages) == 1
        assert bot.sent_messages[0]["text"] == "<b>张三</b>"
        assert len(bot.sent_files) == 1
        assert bot.sent_files[0]["reply_to"] == bot.sent_messages[0]["id"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_mobile_media_voice_album_location_card_and_echo_guard(tmp_path: Path) -> None:
    """Mobile image/video/file/voice/album/location/card go right-aligned via user; interactive retry stays on bot."""
    png_bytes = _make_png_bytes()
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", -100111111, "Alice")

    def handler(req: httpx.Request) -> httpx.Response:
        if "unlanded" in req.url.path:
            return httpx.Response(404, json={"detail": "not landed"})
        if "voice_1" in req.url.path:
            return httpx.Response(200, content=b"\x02#!SILK_V3_VOICE", headers={"content-type": "audio/silk"})
        if "/media" in req.url.path:
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(200, json={"ok": True})

    bot = _FakeBot()
    user = _FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(handler))
    core = BridgeCore(_make_config(tmp_path, album_window_sec=0.05), store, wechat, bot, user, user_authorized=True)

    async def _fake_silk_to_opus(_raw: bytes, **_kw: Any) -> tuple[bytes, float]:
        return b"OggS-fake-opus", 4.2

    # Simulate concurrent Telegram UpdateNewMessage arriving BEFORE user.send_file returns (for album!)
    concurrent_echo_suppressed: list[bool] = []

    async def _simulate_concurrent_album_updates(chat_id: int, file_arg: Any, kwargs: dict[str, Any]) -> None:
        if isinstance(file_arg, list):
            for idx, _item in enumerate(file_arg):
                fake_msg = SimpleNamespace(
                    id=99000 + idx,
                    media=SimpleNamespace(photo=True),
                    message=(kwargs.get("caption") or "") if idx == 0 else "",
                )
                concurrent_echo_suppressed.append(core._consume_self_sent_user_msg(chat_id, fake_msg))

    user.on_before_send_file = _simulate_concurrent_album_updates

    try:
        with patch("tg_bridge.core.silk_to_opus", side_effect=_fake_silk_to_opus):
            # 1. Single landed mobile image -> right-aligned via user, no `我 (手机端)` caption
            await core.handle_event(
                {
                    "id": 1,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:img_1",
                        "thread_id": "wxid_alice",
                        "svr_id": "svr_img_1",
                        "is_sender": True,
                        "sender_name": "我",
                        "msg_type": "image",
                        "media": {"available": True, "is_original": True, "filename": "photo.png"},
                    },
                }
            )
            await core.flush_album("wxid_alice")
            assert len(bot.sent_files) == 0
            assert len(user.sent_files) == 1
            assert user.sent_files[0].get("caption") is None

            # 2. Mobile 2-photo album -> right-aligned via user & ALL concurrent album updates suppressed
            for idx in (2, 3):
                await core.handle_event(
                    {
                        "id": idx,
                        "type": "message.created",
                        "data": {
                            "msg_uid": f"wxid_alice:img_{idx}",
                            "thread_id": "wxid_alice",
                            "svr_id": f"svr_img_{idx}",
                            "is_sender": True,
                            "sender_name": "我",
                            "msg_type": "image",
                            "media": {"available": True, "is_original": True, "filename": f"p{idx}.png"},
                        },
                    }
                )
            await core.flush_album("wxid_alice")
            assert len(bot.sent_files) == 0
            assert len(user.sent_files) == 3  # 1 + 2 album photos
            assert concurrent_echo_suppressed == [True, True]

            # 3. Mobile voice note (even with voice_stt_button=True) -> right-aligned via user with presaved transcript
            await core.handle_event(
                {
                    "id": 4,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:voice_1",
                        "thread_id": "wxid_alice",
                        "svr_id": "svr_voice_1",
                        "is_sender": True,
                        "sender_name": "我",
                        "msg_type": "voice",
                        "transcript": {"status": "done", "text": "晚上一起吃饭"},
                    },
                }
            )
            assert len(bot.sent_files) == 0
            assert len(user.sent_files) == 4
            v_rec = user.sent_files[3]
            assert v_rec.get("voice_note") is True
            assert v_rec.get("caption") == "<blockquote>📝 晚上一起吃饭</blockquote>"
            assert "buttons" not in v_rec

            # 4. Mobile unlanded file needing `[📥 让微信下载并回传]` button -> stays on bot
            await core.handle_event(
                {
                    "id": 5,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:unlanded_file",
                        "thread_id": "wxid_alice",
                        "svr_id": "svr_file_5",
                        "is_sender": True,
                        "sender_name": "我",
                        "msg_type": "file",
                        "media": {"available": False, "filename": "report.pdf", "declared_size": 2048},
                    },
                }
            )
            assert len(bot.sent_messages) == 1
            assert "report.pdf" in bot.sent_messages[0]["text"]
            assert bot.sent_messages[0].get("buttons") is not None

            # 5. Mobile location -> right-aligned via user without `"我: "` prefix
            await core.handle_event(
                {
                    "id": 6,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:loc_1",
                        "thread_id": "wxid_alice",
                        "svr_id": "svr_loc_1",
                        "is_sender": True,
                        "sender_name": "我",
                        "msg_type": "location",
                        "location": {"lat": 31.2304, "lng": 121.4737, "poi_name": "人民广场", "label": "上海市黄浦区"},
                    },
                }
            )
            assert len(user.sent_files) == 5
            venue = user.sent_files[4]["data"]
            assert isinstance(venue, types.InputMediaVenue)
            assert venue.title == "人民广场"
            assert not venue.title.startswith("我:")

            # 6. Mobile contact card -> right-aligned via user without `我 (手机端)`
            await core.handle_event(
                {
                    "id": 7,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "wxid_alice:card_1",
                        "thread_id": "wxid_alice",
                        "svr_id": "svr_card_1",
                        "is_sender": True,
                        "sender_name": "我",
                        "msg_type": "card",
                        "card": {"nickname": "Bob", "wxid": "wxid_bob"},
                    },
                }
            )
            assert len(bot.sent_files) == 0
            assert len(user.sent_files) == 6
            assert "手机端" not in (user.sent_files[5].get("caption") or "")
    finally:
        await core.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_mobile_fallback_to_bot_when_user_unavailable_or_error(tmp_path: Path) -> None:
    """When user client is unauthorized or send fails with non-transient error, mobile messages fall back to bot."""
    webp_bytes = _make_webp_bytes()
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", -100111111, "Alice")

    def handler(req: httpx.Request) -> httpx.Response:
        if "/media" in req.url.path:
            return httpx.Response(200, content=webp_bytes, headers={"content-type": "image/webp"})
        return httpx.Response(200, json={"ok": True})

    bot = _FakeBot()
    user_unauth = _FakeUser()
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(handler))
    core_unauth = BridgeCore(_make_config(tmp_path), store, wechat, bot, user_unauth, user_authorized=False)

    try:
        # 1. User not ready -> text & sticker fall back to bot left side with `<b>我 (手机端)</b>`
        await core_unauth.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:1",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": "未登录降级文本",
                },
            }
        )
        assert len(user_unauth.sent_messages) == 0
        assert len(bot.sent_messages) == 1
        assert "<b>我 (手机端)</b>" in bot.sent_messages[0]["text"]
        assert "未登录降级文本" in bot.sent_messages[0]["text"]

        await core_unauth.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:2",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_2",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "sticker",
                },
            }
        )
        assert len(user_unauth.sent_files) == 0
        assert len(bot.sent_files) == 1
        assert bot.sent_messages[1]["text"] == "<b>我 (手机端)</b>"
        assert bot.sent_files[0]["reply_to"] == bot.sent_messages[1]["id"]
    finally:
        await core_unauth.stop()

    # 2. User ready but raises non-transient error -> falls back cleanly to bot
    bot2 = _FakeBot()
    user_err = _FakeUser(fail_send_message=RuntimeError("user send forbidden"))
    core_err = BridgeCore(_make_config(tmp_path), store, wechat, bot2, user_err, user_authorized=True)
    try:
        await core_err.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:3",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_3",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": "出错降级文本",
                },
            }
        )
        assert len(bot2.sent_messages) == 1
        assert "<b>我 (手机端)</b>" in bot2.sent_messages[0]["text"]
        assert "出错降级文本" in bot2.sent_messages[0]["text"]
    finally:
        await core_err.stop()

    # 3. Transient error (FloodWaitError) must NOT silently fall back to bot (enqueued into tg_outbox for retry)
    bot3 = _FakeBot()
    user_flood = _FakeUser(fail_send_message=tg_errors.FloodWaitError(request=None, capture=12))
    core_flood = BridgeCore(_make_config(tmp_path), store, wechat, bot3, user_flood, user_authorized=True)
    try:
        await core_flood.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:4",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_4",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "text",
                    "text": "限流不应降级",
                },
            }
        )
        assert len(bot3.sent_messages) == 0
        assert store.outbox_has_session("wxid_alice") is True
    finally:
        await core_flood.stop()
        await wechat.close()
        store.close()


@pytest.mark.asyncio
async def test_mobile_mixed_sender_album_splits_and_link_and_misc_text_right_aligned(tmp_path: Path) -> None:
    """Mixed friend + mobile photos split into separate bot/user deliveries; mobile links & misc text go right-aligned."""
    png_bytes = _make_png_bytes()
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.link("wxid_alice", -100111111, "Alice")

    def handler(req: httpx.Request) -> httpx.Response:
        if "/media" in req.url.path:
            return httpx.Response(200, content=png_bytes, headers={"content-type": "image/png"})
        return httpx.Response(200, json={"ok": True})

    bot = _FakeBot()
    user = _FakeUser(inline_enabled=False)
    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(handler))
    core = BridgeCore(
        _make_config(tmp_path, album_window_sec=0.2, render_image_cards=False),
        store,
        wechat,
        bot,
        user,
        user_authorized=True,
    )

    try:
        # 1. Friend photo followed immediately by mobile self photo -> album splits by is_sender!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:f1",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_f1",
                    "is_sender": False,
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "media": {"available": True, "is_original": True, "filename": "f1.png"},
                },
            }
        )
        await core.handle_event(
            {
                "id": 2,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:m1",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_m1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "image",
                    "media": {"available": True, "is_original": True, "filename": "m1.png"},
                },
            }
        )
        await core.flush_album("wxid_alice")
        assert len(bot.sent_files) == 1
        assert len(user.sent_files) == 1

        # 2. Mobile shared link (inline disabled -> right-aligned clickable HTML link, no `我 (手机端)`)
        await core.handle_event(
            {
                "id": 3,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:lnk1",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_lnk1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "link",
                    "link": {"title": "测试文章", "url": "https://example.com/post/1", "description": "简介"},
                },
            }
        )
        assert len(bot.sent_messages) == 0
        assert len(user.sent_messages) == 1
        assert "https://example.com/post/1" in user.sent_messages[0]["text"]
        assert "手机端" not in user.sent_messages[0]["text"]

        # 3. Mobile group_note & note -> right-aligned without `我 (手机端)`
        await core.handle_event(
            {
                "id": 4,
                "type": "message.created",
                "data": {
                    "msg_uid": "wxid_alice:note1",
                    "thread_id": "wxid_alice",
                    "svr_id": "svr_note1",
                    "is_sender": True,
                    "sender_name": "我",
                    "msg_type": "note",
                    "note": {"title": "购物清单", "excerpt": "牛奶、面包"},
                },
            }
        )
        assert len(bot.sent_messages) == 0
        assert len(user.sent_messages) == 2
        assert "购物清单" in user.sent_messages[1]["text"]
        assert "手机端" not in user.sent_messages[1]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()
