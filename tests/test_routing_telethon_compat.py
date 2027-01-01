"""Regression tests for Telethon 1.46 Forum Topic RPCs, group invite validation, and offline migration recovery."""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from telethon.errors import PeerIdInvalidError
from telethon.tl import functions, types

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


def _make_config(tmp_path: Path, *, mode: str = "groups") -> BridgeConfig:
    return BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        bridge_mode=mode,
        data_dir=tmp_path / "data",
        db_path=tmp_path / "bridge.db",
        group_create_min_interval_sec=0.0,
        album_window_sec=0.0,
    )


def _make_wechat_client() -> WeChatdClient:
    return WeChatdClient(
        base_url="http://wechatd",
        token="test-token",
        transport=httpx.MockTransport(lambda _: httpx.Response(404)),
    )


class _RawTelethonBot:
    """Minimal Telethon-like bot WITHOUT test helper shortcuts (`create_forum_topic` / `edit_forum_topic_title`)."""

    def __init__(self, *, bot_id: int = 999001, username: str = "wx_bridge_bot") -> None:
        self.bot_id = bot_id
        self.username = username
        self.requests: list[Any] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.fail_chats: dict[int, Exception] = {}
        self.entities: dict[int, Any] = {}
        self._next_msg_id = 100

    async def get_me(self) -> Any:
        return SimpleNamespace(id=self.bot_id, username=self.username, bot=True)

    async def get_entity(self, peer: Any) -> Any:
        if isinstance(peer, int) and peer in self.entities:
            return self.entities[peer]
        raise ValueError(f"Unknown entity: {peer}")

    async def get_input_entity(self, peer: Any) -> Any:
        return SimpleNamespace(peer=peer)

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        exc = self.fail_chats.get(int(chat_id))
        if exc is not None:
            raise exc
        self._next_msg_id += 1
        rec = {"id": self._next_msg_id, "chat_id": int(chat_id), "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._next_msg_id, chat_id=int(chat_id))

    async def __call__(self, req: Any) -> Any:
        self.requests.append(req)
        req_name = type(req).__name__
        if req_name == "CreateForumTopicRequest":
            return SimpleNamespace(updates=[SimpleNamespace(message=SimpleNamespace(id=777))])
        if req_name == "EditForumTopicRequest":
            return True
        return True


class _RawTelethonUser:
    """Minimal Telethon-like user client for MTProto group creation & entity inspection."""

    def __init__(
        self,
        *,
        basic_missing: list[Any] | None = None,
        channel_missing: list[Any] | None = None,
        entities: dict[int, Any] | None = None,
    ) -> None:
        self.requests: list[Any] = []
        self.basic_missing = list(basic_missing or [])
        self.channel_missing = list(channel_missing or [])
        self.entities = dict(entities or {})

    def is_connected(self) -> bool:
        return True

    async def get_input_entity(self, peer: Any) -> Any:
        return SimpleNamespace(peer=peer)

    async def get_entity(self, peer: Any) -> Any:
        if isinstance(peer, int) and peer in self.entities:
            return self.entities[peer]
        raise ValueError(f"Unknown entity: {peer}")

    async def __call__(self, req: Any) -> Any:
        self.requests.append(req)
        if isinstance(req, functions.messages.CreateChatRequest):
            chat = SimpleNamespace(id=501, title=req.title)
            return SimpleNamespace(updates=SimpleNamespace(chats=[chat]), missing_invitees=self.basic_missing)
        if isinstance(req, functions.channels.CreateChannelRequest):
            channel = SimpleNamespace(id=888001, title=req.title, access_hash=112233)
            return SimpleNamespace(chats=[channel])
        if isinstance(req, functions.channels.InviteToChannelRequest):
            return SimpleNamespace(updates=SimpleNamespace(chats=[]), missing_invitees=self.channel_missing)
        return True


async def test_create_and_edit_forum_topic_uses_telethon_messages_requests(tmp_path: Path) -> None:
    store = Store(tmp_path / "topics_tl.db")
    bot = _RawTelethonBot()
    wechat = _make_wechat_client()
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, bot, user=None)

    try:
        store.oa_forum_chat = -1003946935463

        # 1. Creating a new OA forum topic must use Telethon 1.46+ functions.messages.CreateForumTopicRequest
        tg_chat, tg_topic = await core.resolve_target(
            "gh_demo_oa",
            is_group=False,
            is_official_account=True,
            fallback_name="旧公众号名",
        )
        assert (tg_chat, tg_topic) == (-1003946935463, 777)
        create_reqs = [r for r in bot.requests if isinstance(r, functions.messages.CreateForumTopicRequest)]
        assert len(create_reqs) == 1
        assert create_reqs[0].peer == -1003946935463
        assert create_reqs[0].title == "旧公众号名"

        # 2. contact.updated renaming the OA must use functions.messages.EditForumTopicRequest
        await core.handle_event(
            {
                "id": 532,
                "type": "contact.updated",
                "data": {
                    "wxid": "gh_demo_oa",
                    "nickname": "新公众号名",
                    "is_official_account": True,
                },
            }
        )
        edit_reqs = [r for r in bot.requests if isinstance(r, functions.messages.EditForumTopicRequest)]
        assert len(edit_reqs) == 1
        assert edit_reqs[0].peer == -1003946935463
        assert edit_reqs[0].topic_id == 777
        assert edit_reqs[0].title == "新公众号名"
        assert store.topic_title("gh_demo_oa") == "新公众号名"
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_forum_topic_falls_back_to_channels_namespace_on_legacy_telethon(tmp_path: Path) -> None:
    store = Store(tmp_path / "topics_legacy.db")
    bot = _RawTelethonBot()
    wechat = _make_wechat_client()
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user=None)

    class _LegacyCreateForumTopicRequest:
        def __init__(self, *, channel: Any, title: str, icon_color: int) -> None:
            self.channel = channel
            self.title = title
            self.icon_color = icon_color

    _LegacyCreateForumTopicRequest.__name__ = "CreateForumTopicRequest"

    class _LegacyEditForumTopicRequest:
        def __init__(self, *, channel: Any, topic_id: int, title: str) -> None:
            self.channel = channel
            self.topic_id = topic_id
            self.title = title

    _LegacyEditForumTopicRequest.__name__ = "EditForumTopicRequest"

    legacy_functions = SimpleNamespace(
        messages=SimpleNamespace(),
        channels=SimpleNamespace(
            CreateForumTopicRequest=_LegacyCreateForumTopicRequest,
            EditForumTopicRequest=_LegacyEditForumTopicRequest,
        ),
    )

    try:
        with patch("tg_bridge.routing.functions", legacy_functions):
            topic_id = await core._create_forum_topic(-10012345, "Legacy", icon_color=0x6FB9F0)
            assert topic_id == 777
            await core._edit_chat_title(-10012345, "Legacy Renamed", topic_id=777)

        assert isinstance(bot.requests[0], _LegacyCreateForumTopicRequest)
        assert bot.requests[0].channel == -10012345
        assert bot.requests[0].title == "Legacy"
        assert isinstance(bot.requests[1], _LegacyEditForumTopicRequest)
        assert bot.requests[1].channel == -10012345
        assert bot.requests[1].topic_id == 777
        assert bot.requests[1].title == "Legacy Renamed"
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_create_bridge_group_rejects_missing_invitees_and_falls_back_to_supergroup(tmp_path: Path) -> None:
    store = Store(tmp_path / "missing_inv.db")
    bot = _RawTelethonBot()
    user = _RawTelethonUser(
        basic_missing=[SimpleNamespace(user_id=bot.bot_id)],
        channel_missing=[],
    )
    wechat = _make_wechat_client()
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, bot, user=user)

    try:
        tg_chat, tg_topic = await core.resolve_target("notifymessage", fallback_name="服务通知")
        # Must NOT persist basic group -501 where the bot was in missing_invitees
        assert tg_chat == -100888001
        assert tg_topic == 0
        assert store.chat_for_thread("notifymessage") == -100888001
        assert any(isinstance(r, functions.channels.CreateChannelRequest) for r in user.requests)
        assert any(isinstance(r, functions.channels.InviteToChannelRequest) for r in user.requests)
        # Should attempt to clean up the unusable empty basic group
        assert any(isinstance(r, functions.messages.DeleteChatRequest) and r.chat_id == 501 for r in user.requests)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_create_bridge_group_raises_when_bot_cannot_be_invited_to_any_group(tmp_path: Path) -> None:
    store = Store(tmp_path / "missing_inv_both.db")
    bot = _RawTelethonBot()
    user = _RawTelethonUser(
        basic_missing=[SimpleNamespace(user_id=bot.bot_id)],
        channel_missing=[SimpleNamespace(user_id=bot.bot_id)],
    )
    wechat = _make_wechat_client()
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, bot, user=user)

    try:
        with pytest.raises(RuntimeError, match="invite"):
            await core.resolve_target("notifymessage", fallback_name="服务通知")
        # Broken group ID must NOT be persisted in SQLite
        assert store.chat_for_thread("notifymessage") is None
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_offline_basic_group_migration_recovers_on_peer_id_invalid(tmp_path: Path) -> None:
    store = Store(tmp_path / "offline_mig.db")
    store.link("notifymessage", -4910604597, "服务通知")
    store.map_message(-4910604597, "bot", 10, "notifymessage", "notifymessage:0", "svr0")

    migrated_chat = types.Chat(
        id=4910604597,
        title="服务通知",
        photo=types.ChatPhotoEmpty(),
        participants_count=0,
        date=datetime(2026, 11, 1, tzinfo=UTC),
        version=1,
        deactivated=True,
        migrated_to=types.InputChannel(channel_id=3999888777, access_hash=123456),
    )
    bot = _RawTelethonBot()
    bot.fail_chats[-4910604597] = PeerIdInvalidError(request=None)
    user = _RawTelethonUser(entities={-4910604597: migrated_chat})
    wechat = _make_wechat_client()
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, bot, user=user)

    try:
        await core.handle_event(
            {
                "id": 531,
                "type": "message.created",
                "data": {
                    "msg_uid": "notifymessage:1",
                    "thread_id": "notifymessage",
                    "svr_id": "svr1",
                    "is_sender": False,
                    "sender_name": "服务通知",
                    "msg_type": "template_notification",
                    "note": {"title": "消费提醒", "fields": [{"key": "金额", "value": "10元"}]},
                },
            }
        )
        assert store.chat_for_thread("notifymessage") == -1003999888777
        assert store.tg_for_wx("notifymessage", "notifymessage:0", "svr0") == (-1003999888777, 10)
        assert len(bot.sent_messages) == 1
        assert bot.sent_messages[0]["chat_id"] == -1003999888777
        assert "消费提醒" in bot.sent_messages[0]["text"]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_peer_id_invalid_on_deleted_basic_group_propagates_without_recreating(tmp_path: Path) -> None:
    store = Store(tmp_path / "deleted_grp.db")
    store.link("notifymessage", -4910604597, "服务通知")

    deleted_chat = types.Chat(
        id=4910604597,
        title="服务通知",
        photo=types.ChatPhotoEmpty(),
        participants_count=0,
        date=datetime(2026, 11, 1, tzinfo=UTC),
        version=1,
        left=True,
        migrated_to=None,
    )
    bot = _RawTelethonBot()
    bot.fail_chats[-4910604597] = PeerIdInvalidError(request=None)
    user = _RawTelethonUser(entities={-4910604597: deleted_chat})
    wechat = _make_wechat_client()
    core = BridgeCore(_make_config(tmp_path, mode="groups"), store, wechat, bot, user=user)

    try:
        with pytest.raises(PeerIdInvalidError):
            await core.handle_event(
                {
                    "id": 531,
                    "type": "message.created",
                    "data": {
                        "msg_uid": "notifymessage:1",
                        "thread_id": "notifymessage",
                        "svr_id": "svr1",
                        "is_sender": False,
                        "sender_name": "服务通知",
                        "msg_type": "template_notification",
                        "note": {"title": "消费提醒"},
                    },
                }
            )
        # Must keep existing binding untouched and not spawn replacement groups automatically
        assert store.chat_for_thread("notifymessage") == -4910604597
        assert not any(isinstance(r, functions.messages.CreateChatRequest) for r in user.requests)
    finally:
        await core.stop()
        await wechat.close()
        store.close()
