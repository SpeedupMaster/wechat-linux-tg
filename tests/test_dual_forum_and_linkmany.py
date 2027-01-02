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


@pytest.mark.asyncio
async def test_mainforum_and_forum_commands_mutual_exclusion_and_off_persistence(tmp_path: Path) -> None:
    store = Store(tmp_path / "cmd_forum.db")
    store.owner = 7001
    bot = _FakeForumBot()
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", bridge_mode="topics", data_dir=tmp_path)
    core = BridgeCore(cfg, store, wechat=SimpleNamespace(), bot=bot)  # type: ignore[arg-type]
    store.set_mode("topics")

    try:
        # Private /mainforum shows overview without mutating
        r_priv = await core.commands.handle_command(
            text="/mainforum",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        assert r_priv is not None
        assert store.main_forum_chat is None

        # Set Archive/default forum in -100100
        await core.commands.handle_command(
            text="/forum",
            chat_id=-100100,
            sender_id=7001,
            is_private=False,
            is_forum=True,
        )
        assert store.forum_chat == -100100

        # Setting /mainforum on the SAME group -100100 must be rejected
        r_conflict = await core.commands.handle_command(
            text="/mainforum",
            chat_id=-100100,
            sender_id=7001,
            is_private=False,
            is_forum=True,
        )
        assert r_conflict is not None
        assert store.main_forum_chat is None

        # Setting /mainforum on distinct supergroup -100200 succeeds
        await core.commands.handle_command(
            text="/mainforum",
            chat_id=-100200,
            sender_id=7001,
            is_private=False,
            is_forum=True,
        )
        assert store.main_forum_chat == -100200

        # Setting /forum on -100200 while it is main_forum_chat is also rejected
        await core.commands.handle_command(
            text="/forum",
            chat_id=-100200,
            sender_id=7001,
            is_private=False,
            is_forum=True,
        )
        assert store.forum_chat == -100100

        # /mainforum off writes explicit '0' disable marker
        await core.commands.handle_command(
            text="/mainforum off",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        assert store.main_forum_chat is None
        assert store.get("main_forum_chat") == "0"
    finally:
        store.close()


@pytest.mark.asyncio
async def test_tomain_and_toarchive_single_chat_promotion_demotion_and_picker(tmp_path: Path) -> None:
    store = Store(tmp_path / "tomain.db")
    store.owner = 7001
    bot = _FakeForumBot()

    class _FakeWechat:
        async def contacts(self) -> list[dict[str, Any]]:
            return [
                {"wxid": "wxid_alice", "remark": "阿丽", "nickname": "Alice"},
                {"wxid": "wxid_alex", "remark": "阿乐", "nickname": "Alex"},
                {"wxid": "gh_bank", "nickname": "招行通知", "is_official_account": True},
            ]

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
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=bot)  # type: ignore[arg-type]
    store.set_mode("topics")

    try:
        # 1. Start with wxid_alice bound in Archive (-100100, 11)
        store.link_topic("wxid_alice", -100100, 11, "阿丽")

        # Run `/tomain` with no args directly inside Archive topic (-100100, 11)
        await core.commands.handle_command(
            text="/tomain",
            chat_id=-100100,
            topic_id=11,
            sender_id=7001,
            is_private=False,
            is_forum=True,
        )
        new_bind = store.topic_for_thread("wxid_alice")
        assert new_bind is not None and new_bind[0] == -100200 and new_bind[1] > 0
        main_tid = new_bind[1]
        assert (-100100, 11) in bot.closed_topics

        # 2. Run `/toarchive 阿` in private DM -> triggers picker between 阿丽 & 阿乐; select 阿丽
        bot.sent_messages.clear()
        await core.commands.handle_command(
            text="/toarchive 阿",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        assert bot.sent_messages, "Expected picker message"
        picker_msg = bot.sent_messages[-1]
        picker_btns = picker_msg.get("buttons") or []
        alice_cb: bytes | str | None = None
        for row in picker_btns:
            for btn in row:
                lbl = getattr(btn, "text", "")
                raw_data = getattr(getattr(btn, "type", None), "data", None) or getattr(btn, "data", None)
                if "阿丽" in lbl and raw_data:
                    alice_cb = raw_data
                    break
        assert alice_cb is not None
        cb_res = await core.commands.handle_ui_callback(
            alice_cb,
            sender_id=7001,
            chat_id=7001,
            msg_id=int(picker_msg["id"]),
        )
        assert cb_res["status"] == "toarchive"
        arc_bind = store.topic_for_thread("wxid_alice")
        assert arc_bind is not None and arc_bind[0] == -100100 and arc_bind[1] != 11
        assert (-100200, main_tid) in bot.closed_topics

        # 3. Curate OA `gh_bank` to Main via `/tomain gh_bank`, then `/toarchive gh_bank` -> lands in OA (-100300)!
        await core.commands.handle_command(
            text="/tomain gh_bank",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        oa_main = store.topic_for_thread("gh_bank")
        assert oa_main is not None and oa_main[0] == -100200

        await core.commands.handle_command(
            text="/toarchive gh_bank",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        oa_arc = store.topic_for_thread("gh_bank")
        assert oa_arc is not None and oa_arc[0] == -100300
    finally:
        store.close()


@pytest.mark.asyncio
async def test_status_and_chats_display_dual_forum_tiers_and_counts(tmp_path: Path) -> None:
    store = Store(tmp_path / "status_chats.db")
    store.owner = 7001
    bot = _FakeForumBot()

    class _FakeWechat:
        async def status(self) -> dict[str, Any]:
            return {"login_state": "online", "wxid": "wxid_me", "nickname": "Me", "db_ready": True}

        async def contacts(self) -> list[dict[str, Any]]:
            return []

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
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=bot)  # type: ignore[arg-type]
    store.set_mode("topics")

    try:
        store.link_topic("wxid_vip", -100200, 21, "VIP好友")
        store.link_topic("wxid_arc1", -100100, 31, "普通群A")
        store.link_topic("wxid_arc2", -100100, 32, "普通群B")
        store.link_topic("gh_daily", -100300, 41, "日报号")

        st_txt = await core.commands.handle_command(
            text="/status",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        assert st_txt is not None
        assert "-100200" in st_txt and "-100100" in st_txt and "-100300" in st_txt

        chats_txt = await core.commands.handle_command(
            text="/chats",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        assert chats_txt is not None
        assert "主群话题" in chats_txt
        assert "归档话题" in chats_txt
        assert "公众号话题" in chats_txt
    finally:
        store.close()



def _extract_inline_buttons(msg: dict[str, Any]) -> list[tuple[str, bytes]]:
    out: list[tuple[str, bytes]] = []
    for row in msg.get("buttons") or []:
        for btn in row:
            lbl = str(getattr(btn, "text", "") or "")
            raw = getattr(getattr(btn, "type", None), "data", None) or getattr(btn, "data", None)
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
            if isinstance(raw, bytes):
                out.append((lbl, raw))
    return out


@pytest.mark.asyncio
async def test_linkmany_filter_tabs_pagination_selection_persistence_and_callback_byte_cap(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "linkmany.db")
    store.owner = 7001
    bot = _FakeForumBot()

    contacts_fixture: list[dict[str, Any]] = [
        {"wxid": f"wxid_friend_{i}", "remark": f"好友{i:02d}", "nickname": f"Friend{i}"}
        for i in range(1, 8)
    ] + [
        {"wxid": f"team_{j}@chatroom", "nickname": f"核心群{j:02d}", "is_group": True}
        for j in range(1, 6)
    ] + [
        {"wxid": "gh_noise_oa", "nickname": "营销订阅号", "is_official_account": True},
    ]

    class _FakeWechat:
        async def contacts(self) -> list[dict[str, Any]]:
            return contacts_fixture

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
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=bot)  # type: ignore[arg-type]
    store.set_mode("topics")
    core.commands._linkmany_step_delay_sec = 0.0

    try:
        # Pre-bind friend_1 in Archive (-100100, 11) and friend_2 already in Main (-100200, 21)
        store.link_topic("wxid_friend_1", -100100, 11, "好友01")
        store.link_topic("wxid_friend_2", -100200, 21, "好友02")

        await core.commands.handle_command(
            text="/linkmany",
            chat_id=7001,
            sender_id=7001,
            is_private=True,
        )
        assert bot.sent_messages, "Expected /linkmany panel"
        panel = bot.sent_messages[-1]
        panel_id = int(panel["id"])
        btns = _extract_inline_buttons(panel)
        assert btns
        # Every callback_data MUST stay <= 24 bytes (well under Telegram's 64-byte hard cap)
        assert all(len(cb) <= 24 for _, cb in btns)
        # Noisy gh_* OA excluded by default when no keyword is provided
        assert all("营销订阅号" not in lbl for lbl, _ in btns)

        # 1. Select `好友01` (currently in Archive -> sorted to top of Page 1!)
        f1_cb = next(cb for lbl, cb in btns if "好友01" in lbl)
        await core.commands.handle_ui_callback(f1_cb, sender_id=7001, chat_id=7001, msg_id=panel_id)
        latest = bot.edited_messages[-1]

        # 2. Flip to Page 2: already-in-Main `好友02` is sorted to the tail on Page 2; clicking it does NOT select it
        p2_cb = next(cb for _lbl, cb in _extract_inline_buttons(latest) if b":p:1" in cb)
        await core.commands.handle_ui_callback(p2_cb, sender_id=7001, chat_id=7001, msg_id=panel_id)
        p2_panel = bot.edited_messages[-1]
        already_cb = next(cb for lbl, cb in _extract_inline_buttons(p2_panel) if "好友02" in lbl)
        r_already = await core.commands.handle_ui_callback(
            already_cb,
            sender_id=7001,
            chat_id=7001,
            msg_id=panel_id,
        )
        assert r_already["status"] == "already_bound"

        p2_item_cb = next(
            cb for lbl, cb in _extract_inline_buttons(p2_panel) if b":t:" in cb and "⬜" in lbl
        )
        await core.commands.handle_ui_callback(p2_item_cb, sender_id=7001, chat_id=7001, msg_id=panel_id)

        # 3. Switch to `群聊` filter tab and ensure selection count (2) persisted, then select one more group if unchecked
        grp_tab_cb = next(
            cb for _lbl, cb in _extract_inline_buttons(bot.edited_messages[-1]) if b":f:group" in cb
        )
        await core.commands.handle_ui_callback(grp_tab_cb, sender_id=7001, chat_id=7001, msg_id=panel_id)
        grp_panel = bot.edited_messages[-1]
        unchecked_grp_cb = next(
            cb for lbl, cb in _extract_inline_buttons(grp_panel) if b":t:" in cb and "⬜" in lbl
        )
        await core.commands.handle_ui_callback(unchecked_grp_cb, sender_id=7001, chat_id=7001, msg_id=panel_id)

        # Verify commit button shows 3 selected items
        commit_panel = bot.edited_messages[-1]
        commit_lbl, commit_cb = next(
            (lbl, cb) for lbl, cb in _extract_inline_buttons(commit_panel) if b":ok" in cb
        )
        assert "3" in commit_lbl

        # 4. Execute batch commit!
        res = await core.commands.handle_ui_callback(commit_cb, sender_id=7001, chat_id=7001, msg_id=panel_id)
        assert res["status"] == "linkmany_done"
        assert res["moved"] == 3

        # `wxid_friend_1` moved from Archive (-100100, 11) -> Main (-100200, >0), and old topic (11) closed!
        f1_new = store.topic_for_thread("wxid_friend_1")
        assert f1_new is not None and f1_new[0] == -100200 and f1_new[1] > 0
        assert (-100100, 11) in bot.closed_topics
    finally:
        store.close()


@pytest.mark.asyncio
async def test_linkmany_in_custom_supergroup_floodwait_retry_and_fail_closed_auth(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path / "linkmany_fw.db")
    store.owner = 7001

    class _FakeFloodError(Exception):
        def __init__(self, seconds: float) -> None:
            super().__init__(f"FloodWait {seconds}s")
            self.seconds = seconds

    class _FloodBot(_FakeForumBot):
        def __init__(self) -> None:
            super().__init__()
            self.fail_schedule: list[float] = []

        async def create_forum_topic(self, forum_chat: int, *, title: str, icon_color: int) -> int:
            if self.fail_schedule:
                wait_s = self.fail_schedule.pop(0)
                if wait_s > 0:
                    raise _FakeFloodError(wait_s)
            return await super().create_forum_topic(forum_chat, title=title, icon_color=icon_color)

    bot = _FloodBot()

    class _FakeWechat:
        async def contacts(self) -> list[dict[str, Any]]:
            return [
                {"wxid": "rd_1@chatroom", "nickname": "研发一组", "is_group": True},
                {"wxid": "rd_2@chatroom", "nickname": "研发二组", "is_group": True},
                {"wxid": "rd_3@chatroom", "nickname": "研发三组", "is_group": True},
            ]

    cfg = BridgeConfig(
        tg_api_id=1,
        tg_api_hash="h",
        tg_bot_token="1:A",
        bridge_mode="topics",
        data_dir=tmp_path,
        forum_chat=-100100,
        main_forum_chat=-100200,
    )
    core = BridgeCore(cfg, store, wechat=_FakeWechat(), bot=bot)  # type: ignore[arg-type]
    store.set_mode("topics")
    core.commands._linkmany_step_delay_sec = 0.0

    try:
        # Invoke `/linkmany 研发` inside a third-party custom Forum Supergroup (-100555)
        await core.commands.handle_command(
            text="/linkmany 研发",
            chat_id=-100555,
            sender_id=7001,
            is_private=False,
            is_forum=True,
        )
        panel = bot.sent_messages[-1]
        panel_id = int(panel["id"])
        btns = _extract_inline_buttons(panel)

        # Fail-closed auth: non-owner & None sender_id strictly rejected
        any_cb = btns[0][1]
        assert (
            await core.commands.handle_ui_callback(any_cb, sender_id=9999, chat_id=-100555, msg_id=panel_id)
        )["status"] == "forbidden"
        assert (
            await core.commands.handle_ui_callback(any_cb, sender_id=None, chat_id=-100555, msg_id=panel_id)
        )["status"] == "forbidden"

        # Select all on current page (`a:0`)
        sel_all_cb = next(cb for _lbl, cb in btns if b":a:" in cb)
        await core.commands.handle_ui_callback(sel_all_cb, sender_id=7001, chat_id=-100555, msg_id=panel_id)
        commit_cb = next(
            cb for _lbl, cb in _extract_inline_buttons(bot.edited_messages[-1]) if b":ok" in cb
        )

        # Schedule a short recoverable FloodWait (0.02s <= 30s) on item 2 -> auto-retried & all 3 succeed in -100555!
        bot.fail_schedule = [0.0, 0.02]
        res_ok = await core.commands.handle_ui_callback(
            commit_cb,
            sender_id=7001,
            chat_id=-100555,
            msg_id=panel_id,
        )
        assert res_ok["status"] == "linkmany_done"
        assert res_ok["moved"] == 3
        for gid in ("rd_1@chatroom", "rd_2@chatroom", "rd_3@chatroom"):
            hit = store.topic_for_thread(gid)
            assert hit is not None and hit[0] == -100555 and hit[1] > 0

        # Now open `/linkmany 研发` in Main (-100200) with a long FloodWait (45s > 30s) on item 2 -> stops cleanly!
        await core.commands.handle_command(
            text="/linkmany 研发",
            chat_id=-100200,
            sender_id=7001,
            is_private=False,
            is_forum=True,
        )
        panel2 = bot.sent_messages[-1]
        pid2 = int(panel2["id"])
        sel_all2 = next(cb for _lbl, cb in _extract_inline_buttons(panel2) if b":a:" in cb)
        await core.commands.handle_ui_callback(sel_all2, sender_id=7001, chat_id=-100200, msg_id=pid2)
        commit2 = next(
            cb for _lbl, cb in _extract_inline_buttons(bot.edited_messages[-1]) if b":ok" in cb
        )
        bot.fail_schedule = [0.0, 45.0]
        res_partial = await core.commands.handle_ui_callback(
            commit2,
            sender_id=7001,
            chat_id=-100200,
            msg_id=pid2,
        )
        assert res_partial["status"] == "linkmany_partial"
        assert res_partial["moved"] == 1
        assert "45" in bot.edited_messages[-1]["text"]
    finally:
        store.close()
