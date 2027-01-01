"""Tests for on-demand standalone group binding in `topics` mode (`/togroup`, `/totopic`, enhanced `/link`, edge fixes)."""
from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx
from PIL import Image
from telethon.tl import functions

from tg_bridge.client import WeChatdClient
from tg_bridge.config import BridgeConfig
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


def _btn_cb_data(btn: Any) -> bytes:
    if hasattr(btn, "data"):
        return btn.data
    return btn.type.data


def _make_png_bytes(color: tuple[int, int, int] = (40, 140, 220)) -> bytes:
    img = Image.new("RGB", (16, 16), color=color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_config(tmp_path: Path, *, mode: str = "topics") -> BridgeConfig:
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


class _FakeBot:
    def __init__(self) -> None:
        self._msg_seq = 100
        self._topic_seq = 500
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.created_topics: list[dict[str, Any]] = []
        self.closed_topics: list[tuple[int, int]] = []
        self.edited_titles: list[tuple[int, int, str]] = []
        self.updated_photos: list[tuple[int, bytes]] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999999, username="wxbridge_test_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._msg_seq += 1
        rec = {"id": self._msg_seq, "chat_id": int(chat_id), "text": text, **kwargs}
        self.sent_messages.append(rec)
        return SimpleNamespace(id=self._msg_seq)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        self.edited_messages.append({"chat_id": int(chat_id), "msg_id": int(msg_id), "text": text, **kwargs})
        return SimpleNamespace(id=msg_id)

    async def create_forum_topic(self, forum_chat: int, *, title: str, icon_color: int) -> int:
        self._topic_seq += 1
        self.created_topics.append(
            {"forum_chat": int(forum_chat), "topic_id": self._topic_seq, "title": title, "icon_color": icon_color}
        )
        return self._topic_seq

    async def close_forum_topic(self, chat_id: int, topic_id: int) -> None:
        self.closed_topics.append((int(chat_id), int(topic_id)))

    async def edit_forum_topic_title(self, chat_id: int, topic_id: int, title: str) -> None:
        self.edited_titles.append((int(chat_id), int(topic_id), title))

    async def edit_chat_title(self, chat_id: int, title: str) -> None:
        self.edited_titles.append((int(chat_id), 0, title))

    async def set_chat_photo(self, chat_id: int, jpeg_bytes: bytes) -> None:
        self.updated_photos.append((int(chat_id), jpeg_bytes))


class _FakeUser:
    def __init__(self, *, connected: bool = True) -> None:
        self._connected = connected
        self._chat_seq = -20000
        self.created_groups: list[tuple[int, str]] = []
        self.read_acks: list[tuple[int, int, bool]] = []
        self.invite_links: dict[int, str] = {}

    def is_connected(self) -> bool:
        return self._connected

    async def create_bridge_group(self, title: str, *, bot: Any) -> int:
        _ = bot
        self._chat_seq -= 1
        self.created_groups.append((self._chat_seq, title))
        self.invite_links[self._chat_seq] = f"https://t.me/+inv{abs(self._chat_seq)}"
        return self._chat_seq

    async def send_read_acknowledge(self, chat_id: int, *, max_id: int = 0, clear_mentions: bool = False) -> None:
        self.read_acks.append((int(chat_id), int(max_id), bool(clear_mentions)))

    async def get_input_entity(self, peer: Any) -> Any:
        return SimpleNamespace(peer=peer)

    async def __call__(self, req: Any) -> Any:
        if isinstance(req, functions.messages.GetFullChatRequest):
            cid = -abs(int(req.chat_id))
            link = self.invite_links.get(cid, "")
            inv = SimpleNamespace(link=link, revoked=False) if link else None
            return SimpleNamespace(full_chat=SimpleNamespace(exported_invite=inv))
        if isinstance(req, functions.messages.ExportChatInviteRequest):
            cid = -abs(int(getattr(req.peer, "chat_id", 0)))
            link = self.invite_links.get(cid) or f"https://t.me/+inv{abs(cid)}"
            return SimpleNamespace(link=link)
        return True


def _make_wechat(contacts: list[dict[str, Any]], *, sent_texts: list[dict[str, Any]] | None = None) -> WeChatdClient:
    png = _make_png_bytes()

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/contacts":
            return httpx.Response(200, json={"ok": True, "contacts": contacts})
        if req.url.path.startswith("/v1/avatars/"):
            return httpx.Response(200, content=png)
        if req.url.path == "/v1/status":
            return httpx.Response(
                200,
                json={
                    "login_state": "online",
                    "wxid": "wxid_self",
                    "nickname": "Me",
                    "db_ready": True,
                    "ui_queue_depth": 0,
                    "virtual_mic_ready": True,
                    "proxy_mode": "direct",
                    "uptime_sec": 12,
                },
            )
        if req.url.path == "/v1/send/text":
            import json as _json

            body = _json.loads(req.content.decode("utf-8"))
            if sent_texts is not None:
                sent_texts.append(body)
            return httpx.Response(200, json={"ok": True, "msg_uid": "u1", "svr_id": "s1"})
        return httpx.Response(404)

    return WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(handler))


def _default_contacts() -> list[dict[str, Any]]:
    return [
        {"wxid": "wxid_alice", "nickname": "Alice", "remark": "Alice Remark", "is_group": False, "is_official_account": False},
        {"wxid": "wxid_bob", "nickname": "Bob", "remark": "", "is_group": False, "is_official_account": False},
        {"wxid": "wxid_zhangsan", "nickname": "张三", "remark": "", "is_group": False, "is_official_account": False},
        {"wxid": "wxid_zhangsi", "nickname": "张四", "remark": "", "is_group": False, "is_official_account": False},
        {"wxid": "room1@chatroom", "nickname": "项目群", "remark": "", "is_group": True, "is_official_account": False},
        {"wxid": "gh_news", "nickname": "每日科技", "remark": "", "is_group": False, "is_official_account": True},
        {"wxid": "gh_other", "nickname": "其他公众号", "remark": "", "is_group": False, "is_official_account": True},
    ]


async def test_togroup_inside_existing_topic_creates_group_closes_old_topic_and_routes_both_ways(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000
    store.link_topic("wxid_alice", -100888000, 501, "Alice Remark")

    bot = _FakeBot()
    user = _FakeUser()
    sent_texts: list[dict[str, Any]] = []
    wechat = _make_wechat(_default_contacts(), sent_texts=sent_texts)
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=True)

    try:
        reply = await core.commands.handle_command(
            text="/togroup",
            chat_id=-100888000,
            sender_id=42,
            topic_id=501,
            is_private=False,
            is_forum=True,
        )
        assert reply is not None
        assert len(user.created_groups) == 1
        new_chat, created_title = user.created_groups[0]
        assert created_title == "Alice Remark"

        # Binding switched to standalone group in `topics` table (tg_topic == 0)
        assert store.topic_for_thread("wxid_alice") == (new_chat, 0)
        assert core.resolve_thread_for_tg(new_chat, 0) == "wxid_alice"
        assert core.resolve_thread_for_tg(-100888000, 501) is None

        # Avatar synced to the new standalone group
        assert any(cid == new_chat for cid, _ in bot.updated_photos)

        # Old topic received a single migration notice (with jump button) and was closed
        old_topic_msgs = [m for m in bot.sent_messages if m["chat_id"] == -100888000 and m.get("reply_to") == 501]
        assert len(old_topic_msgs) == 1
        assert old_topic_msgs[0].get("buttons")
        assert (-100888000, 501) in bot.closed_topics

        # New standalone group also received a confirmation message so it surfaces in the chat list
        new_group_msgs = [m for m in bot.sent_messages if m["chat_id"] == new_chat]
        assert len(new_group_msgs) == 1

        # Incoming WeChat message now routes to standalone group, NOT the old topic
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_alice",
                    "msg_uid": "m1",
                    "svr_id": "1001",
                    "is_sender": False,
                    "is_group": False,
                    "sender_name": "Alice",
                    "msg_type": "text",
                    "text": "Hello standalone!",
                },
            }
        )
        assert bot.sent_messages[-1]["chat_id"] == new_chat
        assert bot.sent_messages[-1].get("reply_to") is None
        assert "Hello standalone!" in bot.sent_messages[-1]["text"]

        # Outgoing TG message from standalone group sends to WeChat
        await core.handle_tg_outgoing(tg_chat=new_chat, tg_msg_id=201, text="Reply from group", tg_topic=0)
        assert any(item["thread_id"] == "wxid_alice" and item["text"] == "Reply from group" for item in sent_texts)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_togroup_from_private_chat_direct_picker_and_idempotent(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000

    bot = _FakeBot()
    user = _FakeUser()
    wechat = _make_wechat(_default_contacts())
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=True)

    try:
        # 1. Direct match by keyword for contact with no prior topic
        reply = await core.commands.handle_command(
            text="/togroup bob",
            chat_id=42,
            sender_id=42,
            is_private=True,
        )
        assert reply is not None
        assert len(user.created_groups) == 1
        bob_chat = user.created_groups[0][0]
        assert store.topic_for_thread("wxid_bob") == (bob_chat, 0)
        priv_msgs = [m for m in bot.sent_messages if m["chat_id"] == 42]
        assert priv_msgs[-1].get("buttons")

        # 2. Repeat /togroup bob is idempotent (no duplicate group created)
        await core.commands.handle_command(
            text="/togroup bob",
            chat_id=42,
            sender_id=42,
            is_private=True,
        )
        assert len(user.created_groups) == 1
        assert store.topic_for_thread("wxid_bob") == (bob_chat, 0)

        # 3. Ambiguous keyword shows inline picker; clicking promotes selected contact
        await core.commands.handle_command(
            text="/togroup 张",
            chat_id=42,
            sender_id=42,
            is_private=True,
        )
        picker_msg = bot.sent_messages[-1]
        assert picker_msg["chat_id"] == 42
        buttons = picker_msg.get("buttons") or []
        assert len(buttons) >= 3  # 2 candidates + cancel
        first_cb = _btn_cb_data(buttons[0][0])
        res = await core.commands.handle_ui_callback(
            first_cb,
            sender_id=42,
            chat_id=42,
            msg_id=picker_msg["id"],
        )
        assert res["status"] == "togroup"
        assert len(user.created_groups) == 2
        picked_wxid = res["wxid"]
        assert store.topic_for_thread(picked_wxid) == (user.created_groups[1][0], 0)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_togroup_requires_user_ready_and_rejects_groups_mode(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000
    store.link_topic("wxid_alice", -100888000, 501, "Alice Remark")

    bot = _FakeBot()
    user = _FakeUser(connected=False)
    wechat = _make_wechat(_default_contacts())
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=False)

    try:
        r_no_user = await core.commands.handle_command(
            text="/togroup",
            chat_id=-100888000,
            sender_id=42,
            topic_id=501,
            is_private=False,
            is_forum=True,
        )
        assert r_no_user is not None
        assert "/login tg" in r_no_user and "/link" in r_no_user
        assert store.topic_for_thread("wxid_alice") == (-100888000, 501)
        assert (-100888000, 501) not in bot.closed_topics

        # In groups mode, both /togroup and /totopic reject cleanly
        store.set_mode("groups")
        r_grp = await core.commands.handle_command(text="/togroup alice", chat_id=42, sender_id=42, is_private=True)
        r_top = await core.commands.handle_command(text="/totopic alice", chat_id=42, sender_id=42, is_private=True)
        assert "groups" in (r_grp or "")
        assert "groups" in (r_top or "")
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_manual_link_in_standalone_group_syncs_avatar_and_closes_old_topic(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000
    store.link_topic("wxid_alice", -100888000, 501, "Alice Remark")

    bot = _FakeBot()
    user = _FakeUser()
    wechat = _make_wechat(_default_contacts())
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=True)

    try:
        await core.commands.handle_command(
            text="/link wxid_alice",
            chat_id=-999001,
            sender_id=42,
            topic_id=0,
            is_private=False,
        )
        assert store.topic_for_thread("wxid_alice") == (-999001, 0)
        # Avatar synced to manually linked standalone group
        assert any(cid == -999001 for cid, _ in bot.updated_photos)
        # Old forum topic notified and closed
        old_topic_msgs = [m for m in bot.sent_messages if m["chat_id"] == -100888000 and m.get("reply_to") == 501]
        assert len(old_topic_msgs) == 1
        assert (-100888000, 501) in bot.closed_topics
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_standalone_group_overrides_oa_forum_in_topics_mode(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000
    store.oa_forum_chat = -100999000
    store.link_topic_group("gh_news", -30001, "每日科技")

    bot = _FakeBot()
    user = _FakeUser()
    wechat = _make_wechat(_default_contacts())
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=True)

    try:
        # Explicitly bound standalone OA must route to (-30001, 0), NOT oa_forum_chat
        assert core.resolve_existing_target("gh_news", is_official_account=True) == (-30001, 0)
        target = await core.resolve_target("gh_news", is_official_account=True, fallback_name="每日科技")
        assert target == (-30001, 0)
        assert store.topic_for_thread("gh_news") == (-30001, 0)
        assert len(bot.created_topics) == 0

        # Unbound OA still routes to oa_forum_chat as usual
        other_target = await core.resolve_target("gh_other", is_official_account=True, fallback_name="其他公众号")
        assert other_target[0] == -100999000
        assert other_target[1] > 0
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_totopic_moves_standalone_group_back_to_forum_and_oa_forum(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000
    store.oa_forum_chat = -100999000
    store.link_topic_group("wxid_alice", -20001, "Alice Remark")
    store.link_topic_group("gh_news", -30001, "每日科技")

    bot = _FakeBot()
    user = _FakeUser()
    wechat = _make_wechat(_default_contacts())
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=True)

    try:
        # 1. /totopic inside standalone group moves wxid_alice back to forum_chat
        reply = await core.commands.handle_command(
            text="/totopic",
            chat_id=-20001,
            sender_id=42,
            topic_id=0,
            is_private=False,
        )
        assert reply is not None
        new_loc = store.topic_for_thread("wxid_alice")
        assert new_loc is not None
        assert new_loc[0] == -100888000 and new_loc[1] > 0
        assert core.resolve_thread_for_tg(-20001, 0) is None
        assert core.resolve_thread_for_tg(-100888000, new_loc[1]) == "wxid_alice"
        # Old group received migration notice with jump button
        old_grp_msgs = [m for m in bot.sent_messages if m["chat_id"] == -20001]
        assert len(old_grp_msgs) == 1 and old_grp_msgs[0].get("buttons")
        # New topic received arrival notice
        new_top_msgs = [m for m in bot.sent_messages if m["chat_id"] == -100888000 and m.get("reply_to") == new_loc[1]]
        assert len(new_top_msgs) == 1

        # 2. /totopic with no arg in private chat lists remaining standalone group (gh_news) as picker
        await core.commands.handle_command(text="/totopic", chat_id=42, sender_id=42, is_private=True)
        picker_msg = bot.sent_messages[-1]
        buttons = picker_msg.get("buttons") or []
        assert len(buttons) == 2  # gh_news + cancel
        res = await core.commands.handle_ui_callback(
            _btn_cb_data(buttons[0][0]),
            sender_id=42,
            chat_id=42,
            msg_id=picker_msg["id"],
        )
        assert res["status"] == "totopic"
        assert res["wxid"] == "gh_news"
        # OA moved back to oa_forum_chat (not main forum_chat!)
        oa_loc = store.topic_for_thread("gh_news")
        assert oa_loc is not None
        assert oa_loc[0] == -100999000 and oa_loc[1] > 0
        # Old standalone group -30001 got a notice too
        assert any(m["chat_id"] == -30001 for m in bot.sent_messages)
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_session_read_prefers_topics_standalone_group_over_stale_threads_row(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000
    # Stale groups-mode binding left in `threads` table
    store.link("wxid_alice", -11111, "Alice Old")
    # Active topics-mode standalone group binding in `topics` table
    store.link_topic_group("wxid_alice", -22222, "Alice Standalone")

    bot = _FakeBot()
    user = _FakeUser()
    wechat = _make_wechat(_default_contacts())
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=True)

    try:
        await core.handle_event(
            {"id": 10, "type": "session.read", "data": {"thread_id": "wxid_alice", "timestamp": 1735000200}}
        )
        assert user.read_acks == [(-22222, 0, True)]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_unlink_and_status_distinguish_standalone_groups_in_topics_mode(tmp_path: Path) -> None:
    store = Store(tmp_path / "bridge.db")
    store.owner = 42
    store.forum_chat = -100888000
    store.link_topic("wxid_bob", -100888000, 502, "Bob")
    store.link_topic_group("wxid_alice", -20001, "Alice Remark")

    bot = _FakeBot()
    user = _FakeUser()
    wechat = _make_wechat(_default_contacts())
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user, user_authorized=True)

    try:
        r_status = await core.commands.handle_command(text="/status", chat_id=42, sender_id=42, is_private=True)
        assert r_status is not None
        assert "已绑定话题：<code>1</code>" in r_status
        assert "独立群（topics）：<code>1</code>" in r_status

        r_unlink = await core.commands.handle_command(
            text="/unlink",
            chat_id=-20001,
            sender_id=42,
            topic_id=0,
            is_private=False,
        )
        assert r_unlink is not None
        assert "独立群" in r_unlink
        assert "话题" not in r_unlink
        assert store.topic_for_thread("wxid_alice") is None
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_close_forum_topic_uses_telethon_messages_and_legacy_channels_requests(tmp_path: Path) -> None:
    class _RawBot:
        def __init__(self) -> None:
            self.requests: list[Any] = []

        async def __call__(self, req: Any) -> Any:
            self.requests.append(req)
            return True

    store = Store(tmp_path / "raw_close.db")
    bot = _RawBot()
    wechat = _make_wechat([])
    core = BridgeCore(_make_config(tmp_path, mode="topics"), store, wechat, bot, user=None)

    try:
        ok = await core._close_forum_topic(-100888000, 501)
        assert ok is True
        assert len(bot.requests) == 1
        req = bot.requests[0]
        assert isinstance(req, functions.messages.EditForumTopicRequest)
        assert req.peer == -100888000
        assert req.topic_id == 501
        assert req.closed is True

        class _LegacyEditForumTopicRequest:
            def __init__(self, *, channel: Any, topic_id: int, closed: bool | None = None) -> None:
                self.channel = channel
                self.topic_id = topic_id
                self.closed = closed

        legacy_functions = SimpleNamespace(
            messages=SimpleNamespace(),
            channels=SimpleNamespace(EditForumTopicRequest=_LegacyEditForumTopicRequest),
        )
        with patch("tg_bridge.routing.functions", legacy_functions):
            ok_legacy = await core._close_forum_topic(-100888000, 502)
        assert ok_legacy is True
        assert isinstance(bot.requests[1], _LegacyEditForumTopicRequest)
        assert bot.requests[1].channel == -100888000
        assert bot.requests[1].topic_id == 502
        assert bot.requests[1].closed is True
    finally:
        await core.stop()
        await wechat.close()
        store.close()
