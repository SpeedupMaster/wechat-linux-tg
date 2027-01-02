"""TDD test suite for 4.1: Main + Archive dual-forum routing, /mainforum, /tomain, /toarchive, & /linkmany."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tg_bridge.config import BridgeConfig, load_config
from tg_bridge.core import BridgeCore
from tg_bridge.store import Store


class _FakeForumBot:
    def __init__(self) -> None:
        self._next_topic_id = 100
        self.created_topics: list[tuple[int, str, int]] = []
        self.closed_topics: list[tuple[int, int]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.edited_messages: list[dict[str, Any]] = []
        self.edited_titles: list[tuple[int, int, str]] = []

    async def create_forum_topic(self, forum_chat: int, *, title: str, icon_color: int) -> int:
        self._next_topic_id += 1
        tid = self._next_topic_id
        self.created_topics.append((int(forum_chat), title, int(icon_color)))
        return tid

    async def close_forum_topic(self, chat_id: int, topic_id: int) -> None:
        self.closed_topics.append((int(chat_id), int(topic_id)))

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        mid = len(self.sent_messages) + 1
        self.sent_messages.append({"id": mid, "chat_id": int(chat_id), "text": text, **kwargs})
        return SimpleNamespace(id=mid)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        self.edited_messages.append({"chat_id": int(chat_id), "msg_id": int(msg_id), "text": text, **kwargs})
        return SimpleNamespace(id=int(msg_id))

    async def get_me(self) -> Any:
        return SimpleNamespace(id=999000, username="wx_bridge_test_bot")


def _base_env() -> dict[str, str]:
    return {
        "TG_API_ID": "12345",
        "TG_API_HASH": "hash_xyz",
        "TG_BOT_TOKEN": "123456:BOT_TOK_XYZ",
    }


def test_config_forum_slots_toml_only_no_env_and_validation(tmp_path: Path) -> None:
    toml_p = tmp_path / "config.toml"
    toml_p.write_text(
        "[bridge]\n"
        'mode = "topics"\n'
        "forum_chat = -100111222333\n"
        "main_forum_chat = -100444555666\n"
        "oa_forum_chat = -100777888999\n",
        encoding="utf-8",
    )
    cfg = load_config(toml_path=toml_p, dotenv_path=None, env=_base_env())
    assert cfg.forum_chat == -100111222333
    assert cfg.main_forum_chat == -100444555666
    assert cfg.oa_forum_chat == -100777888999

    # Environment variables MUST NOT configure forum slots (M2: keep env vars minimal)
    empty_toml = tmp_path / "empty.toml"
    empty_toml.write_text('[bridge]\nmode = "topics"\n', encoding="utf-8")
    env_with_forums = {
        **_base_env(),
        "TG_FORUM_CHAT": "-100111",
        "TG_MAIN_FORUM_CHAT": "-100222",
        "TG_OA_FORUM_CHAT": "-100333",
        "MAIN_FORUM_CHAT": "-100222",
        "FORUM_CHAT": "-100111",
    }
    cfg_no_env = load_config(toml_path=empty_toml, dotenv_path=None, env=env_with_forums)
    assert cfg_no_env.forum_chat is None
    assert cfg_no_env.main_forum_chat is None
    assert cfg_no_env.oa_forum_chat is None

    # Positive chat ID rejected
    bad_pos = tmp_path / "bad_pos.toml"
    bad_pos.write_text("[bridge]\nmain_forum_chat = 123456\n", encoding="utf-8")
    with pytest.raises(ValueError, match="main_forum_chat"):
        load_config(toml_path=bad_pos, dotenv_path=None, env=_base_env())

    # Identical main_forum_chat and forum_chat rejected
    bad_same = tmp_path / "bad_same.toml"
    bad_same.write_text(
        "[bridge]\nforum_chat = -100111222\nmain_forum_chat = -100111222\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="main_forum_chat"):
        load_config(toml_path=bad_same, dotenv_path=None, env=_base_env())


def test_core_startup_seeding_respects_runtime_off_and_runtime_override(tmp_path: Path) -> None:
    db_path = tmp_path / "seed.db"
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="h",
        tg_bot_token="1:A",
        bridge_mode="topics",
        data_dir=tmp_path,
        forum_chat=-100100,
        main_forum_chat=-100200,
        oa_forum_chat=-100300,
    )
    store1 = Store(db_path)
    try:
        _core1 = BridgeCore(cfg, store1, wechat=SimpleNamespace(), bot=_FakeForumBot())  # type: ignore[arg-type]
        assert store1.forum_chat == -100100
        assert store1.main_forum_chat == -100200
        assert store1.oa_forum_chat == -100300

        # Simulate runtime `/mainforum off` and `/forum` switch to another supergroup
        store1.disable_forum_slot("main_forum_chat")
        store1.forum_chat = -100999
        assert store1.main_forum_chat is None
    finally:
        store1.close()

    # Restarting with the exact same BridgeConfig must NOT overwrite runtime `off` or `-100999`
    store2 = Store(db_path)
    try:
        _core2 = BridgeCore(cfg, store2, wechat=SimpleNamespace(), bot=_FakeForumBot())  # type: ignore[arg-type]
        assert store2.main_forum_chat is None
        assert store2.forum_chat == -100999
        assert store2.oa_forum_chat == -100300
    finally:
        store2.close()


@pytest.mark.asyncio
async def test_dual_forum_routing_priority_curated_oa_and_deleted_topic_recreation(tmp_path: Path) -> None:
    store = Store(tmp_path / "routing.db")
    bot = _FakeForumBot()
    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="h",
        tg_bot_token="1:A",
        bridge_mode="topics",
        data_dir=tmp_path,
        forum_chat=-100100,
        main_forum_chat=-100200,
        oa_forum_chat=-100300,
    )
    core = BridgeCore(cfg, store, wechat=SimpleNamespace(), bot=bot)  # type: ignore[arg-type]
    store.set_mode("topics")

    try:
        # 1. Uncurated direct & group chats auto-land in Archive (-100100), keeping Main (-100200) clean
        c_stranger, t_stranger = await core.resolve_target("wxid_stranger", fallback_name="路人甲")
        c_noise, t_noise = await core.resolve_target("noise@chatroom", is_group=True, fallback_name="闲聊群")
        assert (c_stranger, c_noise) == (-100100, -100100)
        assert t_stranger > 0 and t_noise > 0

        # 2. Promote `wxid_vip` (and an existing Archive chat `wxid_stranger`) into Main (-100200)
        mv_vip = await core.move_thread_to_forum_topic("wxid_vip", target_forum=-100200, fallback_name="核心客户")
        assert mv_vip["status"] == "moved"
        assert mv_vip["tg_chat"] == -100200
        assert mv_vip["old_binding"] is None

        mv_stranger = await core.move_thread_to_forum_topic("wxid_stranger", target_forum=-100200, fallback_name="路人甲")
        assert mv_stranger["status"] == "moved"
        assert mv_stranger["old_binding"] == (-100100, t_stranger)
        assert await core.resolve_target("wxid_stranger") == (-100200, mv_stranger["tg_topic"])
        assert core.resolve_existing_target("wxid_vip") == (-100200, mv_vip["tg_topic"])
        assert store.link_title("wxid_vip", topics=True, forum_chat=store.forum_chat) == "核心客户"

        # Idempotent move when already in Main
        mv_again = await core.move_thread_to_forum_topic("wxid_vip", target_forum=-100200, fallback_name="核心客户")
        assert mv_again["status"] == "already_in_forum"
        assert mv_again["tg_topic"] == mv_vip["tg_topic"]

        # 3. Official Account priority:
        #    - Unbound `gh_news` -> OA (-100300)
        #    - Legacy `gh_legacy_arc` in Archive (-100100) -> still diverts to OA (-100300)
        #    - Explicitly curated `gh_bank` in Main (-100200) -> STAYS in Main (-100200)!
        assert (await core.resolve_target("gh_news", is_official_account=True, fallback_name="早报"))[0] == -100300
        store.link_topic("gh_legacy_arc", -100100, 555, "旧订阅号")
        assert (await core.resolve_target("gh_legacy_arc", is_official_account=True, fallback_name="旧订阅号"))[0] == -100300

        mv_bank = await core.move_thread_to_forum_topic(
            "gh_bank",
            target_forum=-100200,
            is_official_account=True,
            fallback_name="招商银行",
        )
        assert await core.resolve_target("gh_bank", is_official_account=True, fallback_name="招商银行") == (
            -100200,
            mv_bank["tg_topic"],
        )

        # 4. Deleted topic recreation keeps Main sessions in Main while active, and falls back after disable
        old_vip_tid = mv_vip["tg_topic"]
        rec_chat, rec_tid = await core._recreate_deleted_topic("wxid_vip", fallback_name="核心客户")
        assert rec_chat == -100200
        assert rec_tid != old_vip_tid

        counts = store.count_topics_by_chat()
        assert counts[-100200] == 3  # wxid_vip, wxid_stranger, gh_bank

        # Supergroup ID migration updates main_forum_chat
        assert core.handle_chat_migration(-100200, -100299) is True
        assert store.main_forum_chat == -100299

        # After disabling main_forum_chat, deleting a topic there drains back to Archive (-100100)
        store.disable_forum_slot("main_forum_chat")
        drain_chat, _ = await core._recreate_deleted_topic("wxid_vip", fallback_name="核心客户")
        assert drain_chat == -100100
    finally:
        store.close()
