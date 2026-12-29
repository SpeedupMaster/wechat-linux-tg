"""Regression tests for GitHub Issue #5:
1. Unnamed WeChat group temporary title synthesis & strict anti-wrong-chat UI verification
2. Scheme B general contact/group title auto-sync, manual rename lock, and staged unnamed group polling
3. Optional original image landing grace window (`original_grace_s`) and cross-device self-sent image active fetch (`auto_fetch_self_images`)
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from wechat_box.atspi_tree import AtspiNode
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.watcher.contacts_repo import ContactsRepository


def _create_contact_db(
    db_path: Path,
    *,
    contacts: list[dict[str, Any]],
    chat_rooms: list[dict[str, Any]] | None = None,
    chatroom_members: list[dict[str, Any]] | None = None,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS contact (
                username TEXT,
                alias TEXT DEFAULT '',
                nick_name TEXT DEFAULT '',
                remark TEXT DEFAULT '',
                big_head_url TEXT DEFAULT '',
                quan_pin TEXT DEFAULT '',
                pin_yin_initial TEXT DEFAULT '',
                signature TEXT DEFAULT '',
                province TEXT DEFAULT '',
                city TEXT DEFAULT '',
                country TEXT DEFAULT '',
                verify_flag INTEGER DEFAULT 0,
                type INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS chat_room (
                username TEXT,
                owner TEXT DEFAULT '',
                announcement TEXT DEFAULT '',
                member_list TEXT DEFAULT '',
                display_name_list TEXT DEFAULT '',
                chatroom_notify INTEGER DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS chatroom_member (
                room_id TEXT,
                wxid TEXT,
                nickname TEXT DEFAULT '',
                display_name TEXT DEFAULT '',
                avatar_url TEXT DEFAULT ''
            );
            """
        )
        conn.execute("DELETE FROM contact")
        conn.execute("DELETE FROM chat_room")
        conn.execute("DELETE FROM chatroom_member")
        for c in contacts:
            conn.execute(
                "INSERT INTO contact(username, alias, nick_name, remark, verify_flag, type) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    c.get("username", ""),
                    c.get("alias", ""),
                    c.get("nick_name", ""),
                    c.get("remark", ""),
                    int(c.get("verify_flag", 0)),
                    int(c.get("type", 0)),
                ),
            )
        for r in chat_rooms or []:
            conn.execute(
                "INSERT INTO chat_room(username, owner, announcement, member_list, display_name_list, chatroom_notify) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    r.get("username", ""),
                    r.get("owner", ""),
                    r.get("announcement", ""),
                    r.get("member_list", ""),
                    r.get("display_name_list", ""),
                    int(r.get("chatroom_notify", 1)),
                ),
            )
        for m in chatroom_members or []:
            conn.execute(
                "INSERT INTO chatroom_member(room_id, wxid, nickname, display_name, avatar_url) VALUES (?, ?, ?, ?, ?)",
                (
                    m.get("room_id", ""),
                    m.get("wxid", ""),
                    m.get("nickname", ""),
                    m.get("display_name", ""),
                    m.get("avatar_url", ""),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _build_contacts_repo(
    db_storage_dir: Path,
    *,
    self_wxid: str = "wxid_self",
) -> tuple[ContactsRepository, list[tuple[str, dict[str, Any]]], dict[str, int]]:
    pool = SQLCipherPool(db_storage_dir=db_storage_dir, keys={})
    events: list[tuple[str, dict[str, Any]]] = []
    state = {"sig_rev": 1}
    ident = {"wxid": self_wxid, "nick": ""}

    def _db_sig(_rel: str) -> tuple[int, int, int, int]:
        rev = state["sig_rev"]
        return (rev, rev, 0, 0)

    repo = ContactsRepository(
        pool,
        db_sig_fn=_db_sig,
        emit_event_fn=lambda ev_type, payload: (events.append((ev_type, dict(payload))) or len(events)),
        on_ready_fn=lambda: None,
        get_self_wxid_fn=lambda: ident["wxid"],
        set_self_wxid_fn=lambda v: ident.__setitem__("wxid", v),
        get_self_nickname_fn=lambda: ident["nick"],
        set_self_nickname_fn=lambda v: ident.__setitem__("nick", v),
    )
    return repo, events, state


def test_unnamed_target_dedupes_preserves_order_excludes_self_and_prefers_display_name(tmp_path: Path) -> None:
    db_dir = tmp_path / "wxid_self_1a2b" / "db_storage"
    _create_contact_db(
        db_dir / "contact.db",
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "wxid_a", "nick_name": "甲原名", "remark": "甲好友备注"},
            {"username": "wxid_b", "nick_name": "乙原名", "remark": "乙好友备注"},
            {"username": "wxid_c", "nick_name": "丙原名"},
            {"username": "wxid_d", "nick_name": "丁原名"},
            {"username": "wxid_e", "nick_name": "戊原名"},
            {"username": "11111@chatroom", "nick_name": "", "remark": "", "alias": ""},
        ],
        chat_rooms=[
            {
                "username": "11111@chatroom",
                "owner": "wxid_a",
                "member_list": "wxid_self;wxid_a;wxid_b;wxid_c;wxid_d;wxid_e",
            }
        ],
        # 11 rows with duplicate wxids mimicking real WCDB chatroom_member dump in Issue #5
        chatroom_members=[
            {"room_id": "11111@chatroom", "wxid": "wxid_a", "nickname": "甲原名", "display_name": "甲群名片"},
            {"room_id": "11111@chatroom", "wxid": "wxid_self", "nickname": "我自己", "display_name": "我群名片"},
            {"room_id": "11111@chatroom", "wxid": "wxid_b", "nickname": "乙原名", "display_name": ""},
            {"room_id": "11111@chatroom", "wxid": "wxid_a", "nickname": "甲原名", "display_name": "甲群名片"},
            {"room_id": "11111@chatroom", "wxid": "wxid_c", "nickname": "丙原名", "display_name": ""},
            {"room_id": "11111@chatroom", "wxid": "wxid_b", "nickname": "乙原名", "display_name": ""},
            {"room_id": "11111@chatroom", "wxid": "wxid_d", "nickname": "丁原名", "display_name": "丁群名片"},
            {"room_id": "11111@chatroom", "wxid": "wxid_self", "nickname": "我自己", "display_name": ""},
            {"room_id": "11111@chatroom", "wxid": "wxid_e", "nickname": "戊原名", "display_name": ""},
            {"room_id": "11111@chatroom", "wxid": "wxid_c", "nickname": "丙原名", "display_name": ""},
            {"room_id": "11111@chatroom", "wxid": "wxid_e", "nickname": "戊原名", "display_name": ""},
        ],
    )
    repo, _, _ = _build_contacts_repo(db_dir, self_wxid="")

    target = repo.resolve_contact_target("11111@chatroom")
    assert target is not None
    expected_temp = "甲群名片、乙好友备注、丙原名、丁群名片、戊原名"
    assert target["thread_id"] == "11111@chatroom"
    assert target["is_group"] is True
    assert target["is_temporary_title"] is True
    assert target["ambiguous_reason"] == ""
    assert target["expected_member_count"] == 6
    assert target["require_member_count"] is False
    assert target["search_term"] == expected_temp
    assert target["expected_titles"] == [expected_temp]
    assert target["unique_display_title"] == expected_temp


def test_unnamed_target_fails_closed_on_same_members_duplicate_group(tmp_path: Path) -> None:
    db_dir = tmp_path / "wxid_self_1a2b" / "db_storage"
    _create_contact_db(
        db_dir / "contact.db",
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "wxid_a", "nick_name": "张三"},
            {"username": "wxid_b", "nick_name": "李四"},
            {"username": "11111@chatroom"},
            {"username": "22222@chatroom"},
        ],
        chat_rooms=[
            {"username": "11111@chatroom", "member_list": "wxid_self;wxid_a;wxid_b"},
            {"username": "22222@chatroom", "member_list": "wxid_self;wxid_a;wxid_b"},
        ],
    )
    repo, _, _ = _build_contacts_repo(db_dir)

    t1 = repo.resolve_contact_target("11111@chatroom")
    t2 = repo.resolve_contact_target("22222@chatroom")
    assert t1 is not None and t2 is not None
    assert t1["is_temporary_title"] is True
    assert t1["ambiguous_reason"] == "duplicate_temporary_title"
    assert t1["unique_display_title"] == ""
    assert t2["ambiguous_reason"] == "duplicate_temporary_title"


def test_unnamed_target_same_title_different_group_count_requires_count_and_clears_left_pane_unique(
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "wxid_self_1a2b" / "db_storage"
    _create_contact_db(
        db_dir / "contact.db",
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "wxid_a", "nick_name": "张三"},
            {"username": "wxid_b", "nick_name": "李四"},
            {"username": "11111@chatroom"},
            # A named group whose formal name happens to equal "张三、李四" but has 9 members
            {"username": "33333@chatroom", "nick_name": "张三、李四"},
        ],
        chat_rooms=[
            {"username": "11111@chatroom", "member_list": "wxid_self;wxid_a;wxid_b"},
            {
                "username": "33333@chatroom",
                "member_list": "wxid_self;wxid_a;wxid_b;u4;u5;u6;u7;u8;u9",
            },
        ],
    )
    repo, _, _ = _build_contacts_repo(db_dir)

    target = repo.resolve_contact_target("11111@chatroom")
    assert target is not None
    assert target["is_temporary_title"] is True
    assert target["ambiguous_reason"] == ""
    assert target["expected_member_count"] == 3
    assert target["require_member_count"] is True
    assert target["unique_display_title"] == ""
    assert target["expected_titles"] == ["张三、李四"]


def test_unnamed_target_fails_closed_on_missing_self_or_unsynced_member_or_count_mismatch(
    tmp_path: Path,
) -> None:
    # 1. Missing self_wxid (unrecognizable parent folder and empty initial self_wxid)
    db_dir_no_self = tmp_path / "unknown_dir" / "db_storage"
    _create_contact_db(
        db_dir_no_self / "contact.db",
        contacts=[
            {"username": "wxid_a", "nick_name": "张三"},
            {"username": "wxid_b", "nick_name": "李四"},
            {"username": "11111@chatroom"},
        ],
        chat_rooms=[{"username": "11111@chatroom", "member_list": "wxid_a;wxid_b"}],
    )
    repo_no_self, _, _ = _build_contacts_repo(db_dir_no_self, self_wxid="")
    t_no_self = repo_no_self.resolve_contact_target("11111@chatroom")
    assert t_no_self is not None
    assert t_no_self["is_temporary_title"] is True
    assert t_no_self["ambiguous_reason"] == "missing_self_identity"

    # 2. Member without synced nickname/display_name (raw wxid fallback)
    db_dir_unsynced = tmp_path / "wxid_self_1a2b" / "db_storage"
    _create_contact_db(
        db_dir_unsynced / "contact.db",
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "wxid_a", "nick_name": "张三"},
            {"username": "11111@chatroom"},
            {"username": "22222@chatroom"},
        ],
        chat_rooms=[
            {"username": "11111@chatroom", "member_list": "wxid_self;wxid_a;wxid_unsynced_99"},
            {"username": "22222@chatroom", "member_list": "wxid_self;wxid_a;wxid_b;wxid_c"},
        ],
        chatroom_members=[
            # 22222@chatroom has only 2 rows in chatroom_member while chat_room.member_list has 4
            {"room_id": "22222@chatroom", "wxid": "wxid_self", "nickname": "我自己"},
            {"room_id": "22222@chatroom", "wxid": "wxid_a", "nickname": "张三"},
        ],
    )
    repo_bad, _, _ = _build_contacts_repo(db_dir_unsynced)
    t_unsynced = repo_bad.resolve_contact_target("11111@chatroom")
    assert t_unsynced is not None
    assert t_unsynced["ambiguous_reason"] == "incomplete_member_names"

    t_mismatch = repo_bad.resolve_contact_target("22222@chatroom")
    assert t_mismatch is not None
    assert t_mismatch["ambiguous_reason"] == "member_count_mismatch"


def test_named_groups_and_direct_contacts_keep_existing_target_resolution(tmp_path: Path) -> None:
    db_dir = tmp_path / "wxid_self_1a2b" / "db_storage"
    _create_contact_db(
        db_dir / "contact.db",
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "wxid_friend", "alias": "friend_id", "nick_name": "好友昵称", "remark": "好友备注"},
            {"username": "55555@chatroom", "nick_name": "项目正式群"},
        ],
    )
    repo, _, _ = _build_contacts_repo(db_dir)

    t_friend = repo.resolve_contact_target("wxid_friend")
    assert t_friend is not None
    assert t_friend.get("is_temporary_title", False) is False
    assert t_friend.get("expected_member_count") is None
    assert t_friend["search_term"] == "friend_id"

    t_group = repo.resolve_contact_target("55555@chatroom")
    assert t_group is not None
    assert t_group.get("is_temporary_title", False) is False
    assert t_group.get("expected_member_count") is None
    assert t_group["search_term"] == "项目正式群"
    assert t_group["expected_titles"] == ["项目正式群"]


def test_contacts_repo_emits_contact_updated_when_new_named_group_enters_cache_after_initial_sync(
    tmp_path: Path,
) -> None:
    db_dir = tmp_path / "wxid_self_1a2b" / "db_storage"
    db_file = db_dir / "contact.db"
    _create_contact_db(
        db_file,
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
        ],
    )
    repo, events, state = _build_contacts_repo(db_dir)
    repo.refresh_contacts_if_needed(force=True)
    assert events == []

    # Step 1: Newly joined unnamed group + newly joined already-named group enter contact.db
    state["sig_rev"] += 1
    _create_contact_db(
        db_file,
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "88888@chatroom", "nick_name": "", "remark": ""},
            {"username": "99999@chatroom", "nick_name": "直接命名新群", "remark": ""},
        ],
    )
    repo.refresh_contacts_if_needed(force=True)

    # Only 99999@chatroom (which has a real display name) emits contact.updated on initial insertion
    assert [e[1]["wxid"] for e in events if e[0] == "contact.updated"] == ["99999@chatroom"]

    # Step 2: 88888@chatroom later receives a formal group name
    events.clear()
    state["sig_rev"] += 1
    _create_contact_db(
        db_file,
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "88888@chatroom", "nick_name": "后补正式群名", "remark": ""},
            {"username": "99999@chatroom", "nick_name": "直接命名新群", "remark": ""},
        ],
    )
    repo.refresh_contacts_if_needed(force=True)
    assert [(e[0], e[1]["wxid"], e[1]["nickname"]) for e in events] == [
        ("contact.updated", "88888@chatroom", "后补正式群名")
    ]


# ==============================================================================
# Task 2: UI strict unnamed group navigation, member-count verification & retry
# ==============================================================================


def _make_unnamed_group_ui_tree(
    active_title: str,
    *,
    sibling_count_text: str = "",
    session_items: list[tuple[str, bool]] | None = None,
    search_candidates: list[str] | None = None,
) -> AtspiNode:
    """Build realistic WeChat 4.x 1280x800 workspace tree with optional session list, sibling count, and search list."""
    children: list[AtspiNode] = [
        AtspiNode(role="push button", name="聊天", bounds=(10, 80, 40, 40)),
        AtspiNode(
            role="entry",
            name="搜索",
            bounds=(80, 20, 200, 30),
            states=frozenset({"visible", "showing", "editable"}),
        ),
        AtspiNode(
            role="label",
            name=active_title,
            text=active_title,
            bounds=(340, 24, 240, 28),
            states=frozenset({"visible", "showing"}),
        ),
        AtspiNode(
            role="list",
            name="消息",
            bounds=(310, 72, 950, 520),
            states=frozenset({"visible", "showing"}),
        ),
        AtspiNode(
            role="text",
            name="输入",
            bounds=(340, 620, 860, 110),
            states=frozenset({"visible", "showing", "editable"}),
        ),
        AtspiNode(
            role="push button",
            name="发送(S)",
            bounds=(1140, 740, 80, 34),
            states=frozenset({"visible", "showing"}),
        ),
    ]
    if sibling_count_text:
        children.append(
            AtspiNode(
                role="label",
                name=sibling_count_text,
                text=sibling_count_text,
                bounds=(590, 24, 52, 28),
                states=frozenset({"visible", "showing"}),
            )
        )
    if session_items is not None:
        s_nodes: list[AtspiNode] = []
        for idx, (s_title, is_sel) in enumerate(session_items):
            st = {"visible", "showing"}
            if is_sel:
                st.add("selected")
            s_nodes.append(
                AtspiNode(
                    role="list item",
                    name=f"{s_title}\n最近消息",
                    text=f"{s_title}\n最近消息",
                    bounds=(70, 80 + idx * 60, 220, 54),
                    states=frozenset(st),
                )
            )
        children.append(
            AtspiNode(
                role="list",
                name="会话",
                bounds=(65, 70, 235, 680),
                states=frozenset({"visible", "showing"}),
                children=s_nodes,
            )
        )
    if search_candidates is not None:
        c_nodes = [
            AtspiNode(
                role="list item",
                name=cand,
                text=cand,
                bounds=(75, 90 + idx * 48, 215, 42),
                states=frozenset({"visible", "showing"}),
            )
            for idx, cand in enumerate(search_candidates)
        ]
        children.append(
            AtspiNode(
                role="list",
                name="搜索结果",
                bounds=(70, 65, 230, 500),
                states=frozenset({"visible", "showing"}),
                children=c_nodes,
            )
        )
    return AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        states=frozenset({"visible", "showing", "active"}),
        children=children,
    )


def test_title_count_extraction_and_member_count_matching() -> None:
    from wechat_box.ui.locators_chat import read_active_chat_member_count
    from wechat_box.ui.models import extract_group_title_count, titles_match

    assert extract_group_title_count("甲、乙、丙 (4)") == 4
    assert extract_group_title_count("甲、乙（12）") == 12
    assert extract_group_title_count("普通好友") is None

    # Same synthesized title with different group counts MUST be rejected
    assert titles_match("甲、乙、丙 (6)", ["甲、乙、丙"], expected_member_count=6) is True
    assert titles_match("甲、乙、丙 (9)", ["甲、乙、丙"], expected_member_count=6) is False

    # Non-numeric trailing parens inside a member's own nickname ("乙(技术)") pass without external count,
    # whereas numeric trailing parens ("乙(2)") require confirmed (3) count so they never collide with inline group count
    assert titles_match("甲、乙(2) (3)", ["甲、乙(2)"], expected_member_count=3) is True
    assert titles_match("甲、乙 (3)", ["甲、乙(2)"], expected_member_count=3) is False
    assert (
        titles_match(
            "甲、乙(技术)",
            ["甲、乙(技术)"],
            expected_member_count=3,
            require_member_count=False,
        )
        is True
    )

    # require_member_count enforces count presence (either inline or via sibling header label)
    assert (
        titles_match(
            "甲、乙、丙",
            ["甲、乙、丙"],
            expected_member_count=4,
            require_member_count=True,
        )
        is False
    )
    assert (
        titles_match(
            "甲、乙、丙",
            ["甲、乙、丙"],
            expected_member_count=4,
            require_member_count=True,
            actual_member_count=4,
        )
        is True
    )

    # Truncated title in top bar must fail closed
    assert titles_match("甲、乙、丙... (6)", ["甲、乙、丙、丁、戊"], expected_member_count=6) is False

    # Sibling "(6)" header node detection
    tree_sibling = _make_unnamed_group_ui_tree("甲、乙、丙、丁、戊", sibling_count_text="(6)")
    assert read_active_chat_member_count(tree_sibling, "甲、乙、丙、丁、戊") == 6


@pytest.mark.asyncio
async def test_ui_unnamed_group_sends_via_unique_visible_session_and_rejects_count_or_row_mismatch() -> None:
    from wechat_box.ui_queue import UIQueue, UIQueueError
    from wechat_box.x11_input import JitterConfig

    temp_title = "甲群名片、乙备注、丙"
    target_dict: dict[str, Any] = {
        "thread_id": "11111@chatroom",
        "search_term": temp_title,
        "expected_titles": [temp_title],
        "is_group": True,
        "unique_display_title": temp_title,
        "is_temporary_title": True,
        "expected_member_count": 4,
        "require_member_count": False,
        "ambiguous_reason": "",
    }

    # Case 1: Left-pane unique click -> right-pane header shows "(4)" & selected row matches -> send succeeds
    ui_state: dict[str, Any] = {
        "simulate_switch": True,
        "tree": _make_unnamed_group_ui_tree(
            "文件传输助手",
            session_items=[("文件传输助手", True), (temp_title, False)],
        ),
    }
    actions: list[str] = []

    class _X11:
        async def set_clipboard_text(self, text: str) -> None:
            actions.append(f"clip:{text}")

        async def hotkey(self, *keys: str) -> None:
            actions.append("hotkey:" + "+".join(keys))

        async def key_press(self, key: str) -> None:
            actions.append(f"key:{key}")

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            actions.append(f"click:{x},{y}")
            # Clicking the second session item (y around 140..194) switches active header to target (4)
            if ui_state["simulate_switch"] and 65 <= x <= 300 and 130 <= y <= 200:
                ui_state["tree"] = _make_unnamed_group_ui_tree(
                    f"{temp_title} (4)",
                    session_items=[("文件传输助手", False), (temp_title, True)],
                )

    class _Atspi:
        def get_wechat_root(self) -> AtspiNode:
            return ui_state["tree"]

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _Watcher:
        def resolve_contact_target(self, _tid: str, *, force_refresh: bool = False) -> dict[str, Any]:
            return dict(target_dict)

        def get_max_local_id(self, _tid: str) -> int:
            return 100

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 101, "svr_id": "5001", "msg_uid": "11111@chatroom:101"}

    q = UIQueue(
        atspi=_Atspi(),  # type: ignore[arg-type]
        x11=_X11(),  # type: ignore[arg-type]
        watcher=_Watcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        title_verify_retries=1,
        title_verify_interval_ms=0.0,
    )
    res = await q.send_text("11111@chatroom", "测试临时群发送")
    assert res["ok"] is True
    assert "hotkey:ctrl+f" not in actions
    assert "clip:测试临时群发送" in actions

    # Case 2: Active top-bar shows "(9)" instead of expected "(4)" -> MUST abort without pasting!
    actions.clear()
    ui_state["tree"] = _make_unnamed_group_ui_tree(
        f"{temp_title} (9)",
        session_items=[(temp_title, True)],
    )
    with pytest.raises(UIQueueError) as exc_wrong_cnt:
        await q.send_text("11111@chatroom", "绝不能发出去")
    assert exc_wrong_cnt.value.code == "target_mismatch"
    assert "clip:绝不能发出去" not in actions

    # Case 3: Header matches "(4)" but left-pane selected row remains stuck on ANOTHER session -> MUST abort!
    actions.clear()
    ui_state["simulate_switch"] = False
    ui_state["tree"] = _make_unnamed_group_ui_tree(
        f"{temp_title} (4)",
        session_items=[("另一个群", True), (temp_title, False)],
    )
    with pytest.raises(UIQueueError) as exc_wrong_sel:
        await q.send_text("11111@chatroom", "绝不能发出去2")
    assert exc_wrong_sel.value.code == "target_mismatch"
    assert "clip:绝不能发出去2" not in actions


@pytest.mark.asyncio
async def test_ui_unnamed_group_blocks_ambiguous_target_and_disables_ctrl_f_substring_or_blind_return() -> None:
    from wechat_box.ui_queue import UIQueue, UIQueueError
    from wechat_box.x11_input import JitterConfig

    actions: list[str] = []
    current_target: dict[str, Any] = {
        "thread_id": "11111@chatroom",
        "search_term": "",
        "expected_titles": [],
        "is_group": True,
        "unique_display_title": "",
        "is_temporary_title": True,
        "expected_member_count": 3,
        "require_member_count": True,
        "ambiguous_reason": "duplicate_temporary_title",
    }
    ui_state = {
        "tree": _make_unnamed_group_ui_tree(
            "文件传输助手",
            search_candidates=["张三、李四、王五"],
        )
    }

    class _X11:
        async def set_clipboard_text(self, text: str) -> None:
            actions.append(f"clip:{text}")

        async def hotkey(self, *keys: str) -> None:
            actions.append("hotkey:" + "+".join(keys))

        async def key_press(self, key: str) -> None:
            actions.append(f"key:{key}")

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            actions.append(f"click:{x},{y}")

    class _Atspi:
        def get_wechat_root(self) -> AtspiNode:
            return ui_state["tree"]

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _Watcher:
        def resolve_contact_target(self, _tid: str, *, force_refresh: bool = False) -> dict[str, Any]:
            return dict(current_target)

        def get_max_local_id(self, _tid: str) -> int:
            return 1

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 2, "svr_id": "2", "msg_uid": "11111@chatroom:2"}

    q = UIQueue(
        atspi=_Atspi(),  # type: ignore[arg-type]
        x11=_X11(),  # type: ignore[arg-type]
        watcher=_Watcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        title_verify_retries=1,
        title_verify_interval_ms=0.0,
    )

    # Subcase A: ambiguous_reason non-empty -> aborts before touching X11 at all
    with pytest.raises(UIQueueError) as exc_amb:
        await q.send_text("11111@chatroom", "msg")
    assert exc_amb.value.code == "target_mismatch"
    assert actions == []

    # Subcase B: Ctrl+F search only finds superstring "张三、李四、王五" for "张三、李四"
    # Must NOT substring-match and must NOT press Return to blindly confirm top search hit!
    current_target = {
        "thread_id": "11111@chatroom",
        "search_term": "张三、李四",
        "expected_titles": ["张三、李四"],
        "is_group": True,
        "unique_display_title": "",
        "is_temporary_title": True,
        "expected_member_count": 3,
        "require_member_count": False,
        "ambiguous_reason": "",
    }
    with pytest.raises(UIQueueError) as exc_sub:
        await q.send_text("11111@chatroom", "msg")
    assert exc_sub.value.code == "target_mismatch"
    assert "key:Return" not in actions
    assert "clip:msg" not in actions

    # Subcase C: Ctrl+F search finds TWO identical exact candidates "张三、李四" -> ambiguous, no Return/click
    actions.clear()
    ui_state["tree"] = _make_unnamed_group_ui_tree(
        "文件传输助手",
        search_candidates=["张三、李四", "张三、李四"],
    )
    with pytest.raises(UIQueueError) as exc_dup_cand:
        await q.send_text("11111@chatroom", "msg")
    assert exc_dup_cand.value.code == "target_mismatch"
    assert "key:Return" not in actions
    assert "clip:msg" not in actions


@pytest.mark.asyncio
async def test_ui_unnamed_group_reresolves_once_when_group_was_just_renamed() -> None:
    from wechat_box.ui_queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    resolve_calls: list[bool] = []
    ui_state = {
        "tree": _make_unnamed_group_ui_tree(
            "刚设置的正式群名 (3)",
            session_items=[("刚设置的正式群名", True)],
        )
    }
    actions: list[str] = []

    class _X11:
        async def set_clipboard_text(self, text: str) -> None:
            actions.append(f"clip:{text}")

        async def hotkey(self, *keys: str) -> None:
            actions.append("hotkey:" + "+".join(keys))

        async def key_press(self, key: str) -> None:
            actions.append(f"key:{key}")

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            actions.append(f"click:{x},{y}")

    class _Atspi:
        def get_wechat_root(self) -> AtspiNode:
            return ui_state["tree"]

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _Watcher:
        def resolve_contact_target(self, _tid: str, *, force_refresh: bool = False) -> dict[str, Any]:
            resolve_calls.append(force_refresh)
            if not force_refresh:
                return {
                    "thread_id": "11111@chatroom",
                    "search_term": "张三、李四",
                    "expected_titles": ["张三、李四"],
                    "is_group": True,
                    "unique_display_title": "张三、李四",
                    "is_temporary_title": True,
                    "expected_member_count": 3,
                    "require_member_count": False,
                    "ambiguous_reason": "",
                }
            return {
                "thread_id": "11111@chatroom",
                "search_term": "刚设置的正式群名",
                "expected_titles": ["刚设置的正式群名"],
                "is_group": True,
                "unique_display_title": "刚设置的正式群名",
            }

        def get_max_local_id(self, _tid: str) -> int:
            return 50

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 51, "svr_id": "9001", "msg_uid": "11111@chatroom:51"}

    q = UIQueue(
        atspi=_Atspi(),  # type: ignore[arg-type]
        x11=_X11(),  # type: ignore[arg-type]
        watcher=_Watcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        title_verify_retries=1,
        title_verify_interval_ms=0.0,
    )
    res = await q.send_text("11111@chatroom", "改名后立刻发送成功")
    assert res["ok"] is True
    assert resolve_calls == [False, True]
    assert "clip:改名后立刻发送成功" in actions


# ==============================================================================
# Task 3: Watcher optional original image landing grace window (original_grace_s)
# ==============================================================================


def test_original_grace_config_loading_from_toml_and_env(tmp_path: Path) -> None:
    from wechat_box.config import load_daemon_config

    toml_file = tmp_path / "config.toml"
    toml_file.write_text("[media]\nmax_wait_s = 15.0\noriginal_grace_s = 2.5\n", encoding="utf-8")

    cfg_default = load_daemon_config({}, config_path=tmp_path / "nonexistent.toml")
    assert cfg_default.media_original_grace_s == 0.0

    cfg_toml = load_daemon_config({}, config_path=toml_file)
    assert cfg_toml.media_original_grace_s == 2.5

    cfg_env = load_daemon_config({"MEDIA_ORIGINAL_GRACE_S": "3.2"}, config_path=toml_file)
    assert cfg_env.media_original_grace_s == 3.2


@pytest.mark.asyncio
async def test_original_grace_waits_for_staged_hd_image_and_exits_early_when_hd_lands(tmp_path: Path) -> None:
    import asyncio
    import time

    from wechat_box.db_watcher import DBWatcher

    account_dir = tmp_path / "wxid_self_1a2b"
    db_dir = account_dir / "db_storage"
    attach_dir = account_dir / "msg" / "attach" / "aa" / "2026-12" / "Img"
    attach_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)

    md5_hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    thumb_file = attach_dir / f"{md5_hex}_t.dat"
    std_file = attach_dir / f"{md5_hex}.dat"
    hd_file = attach_dir / f"{md5_hex}_h.dat"

    thumb_file.write_bytes(b"\x01" * 7_875)
    std_file.write_bytes(b"\x02" * 179_926)

    # 1. Baseline (original_grace_s = 0.0): emits standard .dat immediately with is_original=False
    pool0 = SQLCipherPool(db_storage_dir=db_dir, keys={})
    w0 = DBWatcher(
        pool=pool0,
        event_db_path=tmp_path / "events0.db",
        media_root=account_dir,
        media_wait_timeout=1.0,
        media_original_grace_s=0.0,
    )
    emitted0: list[dict[str, Any]] = []
    w0.emit_event = lambda ev_type, payload: (emitted0.append(dict(payload)) or 1)  # type: ignore[method-assign]
    msg_data0: dict[str, Any] = {
        "msg_uid": "11111@chatroom:1",
        "thread_id": "11111@chatroom",
        "local_id": 1,
        "svr_id": "7001",
        "msg_type": "image",
        "media": {"md5": md5_hex, "hd_size": 982_082, "declared_size": 982_082},
    }
    done_sync = w0._handle_media_message(msg_data0, {"md5": md5_hex})
    assert done_sync is True
    assert len(emitted0) == 1
    assert emitted0[0]["media"]["quality"] == "attach"
    assert emitted0[0]["media"]["is_original"] is False
    w0._event_store.close()

    # 2. Enabled (original_grace_s = 1.8): standard .dat is already on disk, _h.dat lands 0.12s later ->
    #    must wait asynchronously, capture _h.dat, and exit early well before 1.8s!
    pool1 = SQLCipherPool(db_storage_dir=db_dir, keys={})
    w1 = DBWatcher(
        pool=pool1,
        event_db_path=tmp_path / "events1.db",
        media_root=account_dir,
        media_wait_timeout=1.0,
        media_original_grace_s=1.8,
    )
    emitted1: list[dict[str, Any]] = []
    w1.emit_event = lambda ev_type, payload: (emitted1.append(dict(payload)) or 1)  # type: ignore[method-assign]
    msg_data1: dict[str, Any] = {
        "msg_uid": "11111@chatroom:2",
        "thread_id": "11111@chatroom",
        "local_id": 2,
        "svr_id": "7002",
        "msg_type": "image",
        "media": {"md5": md5_hex, "hd_size": 982_082, "declared_size": 982_082},
    }

    t0 = time.monotonic()
    done_immediately = w1._handle_media_message(msg_data1, {"md5": md5_hex})
    assert done_immediately is False
    assert emitted1 == []

    async def _land_hd() -> None:
        await asyncio.sleep(0.12)
        hd_file.write_bytes(b"\x03" * 982_113)

    land_task = asyncio.create_task(_land_hd())
    await asyncio.gather(*list(w1._pending_media_tasks), land_task)
    elapsed = time.monotonic() - t0

    assert len(emitted1) == 1
    assert emitted1[0]["media"]["quality"] == "original"
    assert emitted1[0]["media"]["is_original"] is True
    assert emitted1[0]["media"]["local_size"] == 982_113
    assert elapsed < 0.9, f"Expected early exit as soon as _h.dat landed, took {elapsed:.2f}s"
    w1._event_store.close()


@pytest.mark.asyncio
async def test_original_grace_zero_delay_for_confirmed_original_and_no_extra_wait_on_thumb_only(
    tmp_path: Path,
) -> None:
    import asyncio
    import time

    from wechat_box.db_watcher import DBWatcher

    account_dir = tmp_path / "wxid_self_1a2b"
    db_dir = account_dir / "db_storage"
    attach_dir = account_dir / "msg" / "attach" / "bb" / "2026-12" / "Img"
    attach_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)

    # Subcase A: Already confirmed original on disk -> synchronous immediate emit (0ms grace delay)
    orig_md5 = "11112222333344445555666677778888"
    (attach_dir / f"{orig_md5}_h.dat").write_bytes(b"\x04" * 500_000)

    pool = SQLCipherPool(db_storage_dir=db_dir, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=account_dir,
        media_wait_timeout=0.12,
        media_original_grace_s=2.0,
    )
    emitted: list[dict[str, Any]] = []
    watcher.emit_event = lambda ev_type, payload: (emitted.append(dict(payload)) or 1)  # type: ignore[method-assign]

    done_orig = watcher._handle_media_message(
        {
            "msg_uid": "11111@chatroom:10",
            "thread_id": "11111@chatroom",
            "local_id": 10,
            "svr_id": "8010",
            "msg_type": "image",
            "media": {"md5": orig_md5, "hd_size": 500_000},
        },
        {"md5": orig_md5},
    )
    assert done_orig is True
    assert len(emitted) == 1
    assert emitted[0]["media"]["is_original"] is True

    # Subcase B: Only _t.dat thumbnail exists (no .dat ever lands) -> must stop at media_wait_timeout (0.12s),
    # NEVER adding media_original_grace_s (2.0s) to the empty wait!
    emitted.clear()
    thumb_only_md5 = "9999aaaabbbbccccddddeeeeffff0000"
    (attach_dir / f"{thumb_only_md5}_t.dat").write_bytes(b"\x05" * 9_000)

    t0 = time.monotonic()
    done_thumb = watcher._handle_media_message(
        {
            "msg_uid": "11111@chatroom:11",
            "thread_id": "11111@chatroom",
            "local_id": 11,
            "svr_id": "8011",
            "msg_type": "image",
            "media": {"md5": thumb_only_md5, "hd_size": 450_000},
        },
        {"md5": thumb_only_md5},
    )
    assert done_thumb is False
    await asyncio.gather(*list(watcher._pending_media_tasks))
    elapsed = time.monotonic() - t0

    assert len(emitted) == 1
    assert emitted[0]["media"]["available"] is False
    assert emitted[0]["media"]["has_thumb"] is True
    assert elapsed < 0.75, f"Thumb-only wait must not add original_grace_s (2.0s), took {elapsed:.2f}s"
    watcher._event_store.close()


# ==============================================================================
# Task 4: Scheme B general title auto-sync, manual rename lock & staged polling
# ==============================================================================


class _Issue5FakeWeChatd:
    def __init__(self, contacts_list: list[dict[str, Any]] | None = None) -> None:
        self.contacts_list: list[dict[str, Any]] = list(contacts_list or [])
        self.contacts_calls: int = 0
        self.fetch_calls: list[dict[str, Any]] = []
        self.full_media: dict[str, tuple[bytes, str]] = {}
        self.thumb_media: dict[str, tuple[bytes, str]] = {}

    async def contacts(self) -> list[dict[str, Any]]:
        self.contacts_calls += 1
        return [dict(c) for c in self.contacts_list]

    async def avatar(self, _wxid: str) -> None:
        return None

    async def fetch_media(self, msg_uid: str, **kwargs: Any) -> dict[str, Any]:
        self.fetch_calls.append({"msg_uid": msg_uid, **kwargs})
        return {"ok": True, "msg_uid": msg_uid, "is_original": True}

    async def download_media(self, msg_uid: str, *, tier: str = "full") -> tuple[bytes, str]:
        from tg_bridge.client import NotFoundError

        table = self.full_media if tier == "full" else self.thumb_media
        if msg_uid not in table:
            raise NotFoundError(404, "not_found", f"{msg_uid} {tier} missing")
        return table[msg_uid]


class _Issue5FakeBot:
    def __init__(self) -> None:
        self._msg_seq = 100
        self._topic_seq = 500
        self.sent_messages: list[dict[str, Any]] = []
        self.sent_files: list[dict[str, Any]] = []
        self.created_topics: list[dict[str, Any]] = []
        self.edited_titles: list[tuple[int, int, str]] = []
        self.live_chat_titles: dict[int, str] = {}
        self.fail_next_title_edit: Exception | None = None

    async def get_me(self) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(id=999999, username="wxbridge_test_bot")

    async def get_entity(self, chat_id: int) -> Any:
        from types import SimpleNamespace

        title = self.live_chat_titles.get(int(chat_id), "")
        return SimpleNamespace(id=int(chat_id), title=title)

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        self._msg_seq += 1
        self.sent_messages.append({"id": self._msg_seq, "chat_id": chat_id, "text": text, **kwargs})
        return SimpleNamespace(id=self._msg_seq)

    async def send_file(self, chat_id: int, file: Any, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        if isinstance(file, list):
            msgs = []
            for _ in file:
                self._msg_seq += 1
                msgs.append(SimpleNamespace(id=self._msg_seq))
            self.sent_files.append({"chat_id": chat_id, "file": file, "is_album": True, **kwargs})
            return msgs
        self._msg_seq += 1
        self.sent_files.append({"id": self._msg_seq, "chat_id": chat_id, "file": file, "is_album": False, **kwargs})
        return SimpleNamespace(id=self._msg_seq)

    async def create_forum_topic(self, forum_chat: int, *, title: str, icon_color: int) -> int:
        self._topic_seq += 1
        self.created_topics.append(
            {"forum_chat": forum_chat, "topic_id": self._topic_seq, "title": title, "icon_color": icon_color}
        )
        return self._topic_seq

    async def edit_forum_topic_title(self, chat_id: int, topic_id: int, title: str) -> None:
        if self.fail_next_title_edit is not None:
            exc = self.fail_next_title_edit
            self.fail_next_title_edit = None
            raise exc
        self.edited_titles.append((int(chat_id), int(topic_id), title))

    async def edit_chat_title(self, chat_id: int, title: str) -> None:
        if self.fail_next_title_edit is not None:
            exc = self.fail_next_title_edit
            self.fail_next_title_edit = None
            raise exc
        self.edited_titles.append((int(chat_id), 0, title))
        self.live_chat_titles[int(chat_id)] = title


class _Issue5FakeUser:
    def __init__(self, bot: _Issue5FakeBot) -> None:
        self._group_seq = -1002000000000
        self._bot = bot

    def is_connected(self) -> bool:
        return True

    async def create_bridge_group(self, title: str, *, bot: Any = None) -> int:
        self._group_seq -= 1
        self._bot.live_chat_titles[self._group_seq] = title
        return self._group_seq


def _make_issue5_bridge(
    tmp_path: Path,
    *,
    mode: str = "groups",
    store: Any | None = None,
    contacts_list: list[dict[str, Any]] | None = None,
    auto_fetch_self_images: bool = False,
) -> tuple[Any, Any, _Issue5FakeBot, _Issue5FakeUser, _Issue5FakeWeChatd]:
    from tg_bridge.config import BridgeConfig
    from tg_bridge.core import BridgeCore
    from tg_bridge.store import Store

    cfg_kwargs: dict[str, Any] = {
        "tg_api_id": 12345,
        "tg_api_hash": "hash_abc",
        "tg_bot_token": "12345:TEST_TOKEN",
        "bridge_mode": mode,
        "wechatd_url": "http://wechatd",
        "wechatd_token": "test-token",
        "data_dir": tmp_path,
        "album_window_sec": 5.0,
        "group_create_min_interval_sec": 0.0,
    }
    if "auto_fetch_self_images" in BridgeConfig.__dataclass_fields__:
        cfg_kwargs["auto_fetch_self_images"] = auto_fetch_self_images
    cfg = BridgeConfig(**cfg_kwargs)
    st = store if store is not None else Store(tmp_path / f"bridge_{mode}.db")
    st.owner = 424242
    if mode == "topics":
        st.forum_chat = -1001999999999
    bot = _Issue5FakeBot()
    user = _Issue5FakeUser(bot)
    wx = _Issue5FakeWeChatd(contacts_list)
    core = BridgeCore(cfg, st, wx, bot=bot, user=user, user_authorized=True)  # type: ignore[arg-type]
    return core, st, bot, user, wx


@pytest.mark.asyncio
async def test_title_sync_scheme_b_updates_groups_and_topics_with_remark_priority_and_ignores_unnamed(
    tmp_path: Path,
) -> None:
    # 1. Groups mode: unnamed @chatroom + already-named direct contact
    core, store, bot, _user, _wx = _make_issue5_bridge(tmp_path, mode="groups")
    try:
        core._contacts["wxid_bob"] = {"wxid": "wxid_bob", "nickname": "Bob", "remark": "", "is_group": False}
        bob_chat, _ = await core.resolve_target("wxid_bob", is_group=False)
        room_chat, _ = await core.resolve_target("11111@chatroom", is_group=True)
        assert store.thread_title("11111@chatroom") == "👥 11111@chatroom"
        assert "11111@chatroom" in core._pending_unnamed_groups

        # Still unnamed contact.updated must NOT rename or drop pending status
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "", "remark": "", "is_group": True},
            }
        )
        assert bot.edited_titles == []
        assert "11111@chatroom" in core._pending_unnamed_groups

        # Formal group name set -> auto-syncs immediately and exits pending poll queue
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "周末聚餐群", "remark": "", "is_group": True},
            }
        )
        assert (room_chat, 0, "👥 周末聚餐群") in bot.edited_titles
        assert store.thread_title("11111@chatroom") == "👥 周末聚餐群"
        assert "11111@chatroom" not in core._pending_unnamed_groups

        # Group remark set -> takes priority over formal group name (remark -> nickname)
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "周末聚餐群", "remark": "置顶聚餐", "is_group": True},
            }
        )
        assert bot.edited_titles[-1] == (room_chat, 0, "👥 置顶聚餐")
        assert store.thread_title("11111@chatroom") == "👥 置顶聚餐"

        # Scheme B: already-named friend remark change ALSO syncs automatically
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "wxid_bob", "nickname": "Bob", "remark": "老鲍", "is_group": False},
            }
        )
        assert bot.edited_titles[-1] == (bob_chat, 0, "老鲍")
        assert store.thread_title("wxid_bob") == "老鲍"
    finally:
        await core.stop()
        store.close()

    # 2. Topics mode: forum topic auto-sync
    core_t, store_t, bot_t, _u_t, _wx_t = _make_issue5_bridge(tmp_path / "topics", mode="topics")
    try:
        forum_chat, topic_id = await core_t.resolve_target("22222@chatroom", is_group=True)
        assert topic_id > 0
        await core_t.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "22222@chatroom", "nickname": "技术讨论组", "remark": "", "is_group": True},
            }
        )
        assert bot_t.edited_titles == [(forum_chat, topic_id, "👥 技术讨论组")]
        assert store_t.topic_title("22222@chatroom") == "👥 技术讨论组"
    finally:
        await core_t.stop()
        store_t.close()


@pytest.mark.asyncio
async def test_title_sync_manual_rename_protection_locks_and_unlocks_on_rename_or_rebind(
    tmp_path: Path,
) -> None:
    core, store, bot, _user, wx = _make_issue5_bridge(tmp_path, mode="groups")
    try:
        room_chat, _ = await core.resolve_target("11111@chatroom", is_group=True)

        # Bridge-initiated edit echoing back as a Telegram service action must NOT lock title_custom
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "桥接自动群名", "remark": "", "is_group": True},
            }
        )
        assert core.note_telegram_title_edited(room_chat, "👥 桥接自动群名") is False
        assert store.is_thread_title_custom("11111@chatroom") is False

        # User manually renames TG group in Telegram -> locks title_custom=True
        assert core.note_telegram_title_edited(room_chat, "我自己手改的TG群名") is True
        assert store.is_thread_title_custom("11111@chatroom") is True
        bot.live_chat_titles[room_chat] = "我自己手改的TG群名"

        # Subsequent WeChat rename must NOT overwrite the user's manual TG title
        bot.edited_titles.clear()
        wx.contacts_list = [{"wxid": "11111@chatroom", "nickname": "微信新群名2", "remark": "", "is_group": True}]
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "微信新群名2", "remark": "", "is_group": True},
            }
        )
        assert bot.edited_titles == []

        # Explicit /rename command unlocks title_custom and syncs latest WeChat title
        await core.commands._cmd_rename(chat_id=room_chat, topic_id=0, is_private=False)
        assert store.is_thread_title_custom("11111@chatroom") is False
        assert bot.edited_titles[-1] == (room_chat, 0, "👥 微信新群名2")

        # Offline manual rename (entity live title != stored_title without live service event) -> auto-detected & protected
        bot.edited_titles.clear()
        bot.live_chat_titles[room_chat] = "离线期间手动改的名"
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "微信新群名3", "remark": "", "is_group": True},
            }
        )
        assert bot.edited_titles == []
        assert store.is_thread_title_custom("11111@chatroom") is True
    finally:
        await core.stop()
        store.close()


@pytest.mark.asyncio
async def test_unnamed_poll_staged_schedule_backoff_unbind_cleanup_and_restart_recovery(
    tmp_path: Path,
) -> None:
    from tg_bridge.store import Store

    db_path = tmp_path / "poll_bridge.db"
    store = Store(db_path)
    core, store, bot, _user, wx = _make_issue5_bridge(
        tmp_path,
        mode="groups",
        store=store,
        contacts_list=[{"wxid": "33333@chatroom", "nickname": "", "remark": "", "is_group": True}],
    )
    try:
        t0 = 1_700_000_000.0
        store.link("33333@chatroom", -1003333333, "👥 33333@chatroom")
        store.db.execute("UPDATE threads SET created_at=? WHERE wx_thread='33333@chatroom'", (int(t0),))
        bot.live_chat_titles[-1003333333] = "👥 33333@chatroom"
        core._register_pending_unnamed_group("33333@chatroom", created_at=t0, now=t0)

        # Before 15s (t0 + 10s): not due yet -> zero /v1/contacts calls
        assert await core.poll_pending_unnamed_groups_once(now=t0 + 10.0) == 0
        assert wx.contacts_calls == 0

        # At t0 + 15s (stage 1: 0..5m -> +15s): checks once, still unnamed -> next due at t0 + 30s
        assert await core.poll_pending_unnamed_groups_once(now=t0 + 15.0) == 0
        assert wx.contacts_calls == 1
        assert core._pending_unnamed_groups["33333@chatroom"]["next_check_at"] == pytest.approx(t0 + 30.0)

        # At t0 + 600s (stage 2: 5..30m -> +60s): still unnamed -> next due at t0 + 660s
        assert await core.poll_pending_unnamed_groups_once(now=t0 + 600.0) == 0
        assert core._pending_unnamed_groups["33333@chatroom"]["next_check_at"] == pytest.approx(t0 + 660.0)

        # At t0 + 2000s (stage 3: 30..60m -> +300s): group gets formal name, but first TG edit fails -> backoff!
        wx.contacts_list = [{"wxid": "33333@chatroom", "nickname": "轮询补齐群名", "remark": "", "is_group": True}]
        bot.fail_next_title_edit = RuntimeError("transient telegram rpc failure")
        assert await core.poll_pending_unnamed_groups_once(now=t0 + 2000.0) == 0
        assert "33333@chatroom" in core._pending_unnamed_groups
        assert core._pending_unnamed_groups["33333@chatroom"]["next_check_at"] == pytest.approx(t0 + 2015.0)

        # Retry at t0 + 2015s succeeds -> updates TG title and stops polling
        assert await core.poll_pending_unnamed_groups_once(now=t0 + 2015.0) == 1
        assert (-1003333333, 0, "👥 轮询补齐群名") in bot.edited_titles
        assert "33333@chatroom" not in core._pending_unnamed_groups

        # Unbind cleanup + startup recovery for unfinished unnamed room (<60m) vs expired (>60m)
        now_real = time.time()
        store.link("44444@chatroom", -1004444444, "👥 44444@chatroom")
        store.db.execute("UPDATE threads SET created_at=? WHERE wx_thread='44444@chatroom'", (int(now_real - 120),))
        store.link("55555@chatroom", -1005555555, "👥 55555@chatroom")
        store.db.execute("UPDATE threads SET created_at=? WHERE wx_thread='55555@chatroom'", (int(now_real - 4000),))

        # Restart a new BridgeCore on the same store -> recovers 44444@chatroom (<60m), skips 55555@chatroom (>60m)
        core2, _, _, _, _ = _make_issue5_bridge(tmp_path, mode="groups", store=store)
        try:
            assert "44444@chatroom" in core2._pending_unnamed_groups
            assert "55555@chatroom" not in core2._pending_unnamed_groups

            # /unlink removes pending room immediately
            await core2.commands._cmd_unlink(chat_id=-1004444444, topic_id=0, is_private=False)
            assert "44444@chatroom" not in core2._pending_unnamed_groups
        finally:
            await core2.stop()
    finally:
        await core.stop()
        store.close()


# ==============================================================================
# Task 5: Cross-device self-sent image active fetch (auto_fetch_self_images)
# ==============================================================================


def test_auto_fetch_self_images_config_loading_from_toml_and_env(tmp_path: Path) -> None:
    from tg_bridge.config import load_config

    base_env = {
        "TG_API_ID": "12345",
        "TG_API_HASH": "hash_abc",
        "TG_BOT_TOKEN": "12345:TEST_TOKEN",
    }
    missing_toml = tmp_path / "missing.toml"
    cfg_default = load_config(env=base_env, toml_path=missing_toml, dotenv_path=tmp_path / ".env.none")
    assert cfg_default.auto_fetch_self_images is False

    toml_file = tmp_path / "config.toml"
    toml_file.write_text("[media]\nauto_fetch_self_images = true\n", encoding="utf-8")
    cfg_toml = load_config(env=base_env, toml_path=toml_file, dotenv_path=tmp_path / ".env.none")
    assert cfg_toml.auto_fetch_self_images is True

    cfg_env = load_config(
        env={**base_env, "MEDIA_AUTO_FETCH_SELF_IMAGES": "false"},
        toml_path=toml_file,
        dotenv_path=tmp_path / ".env.none",
    )
    assert cfg_env.auto_fetch_self_images is False


@pytest.mark.asyncio
async def test_auto_fetch_self_images_fetches_single_and_album_cross_device_self_images_when_enabled(
    tmp_path: Path,
) -> None:
    import io

    from PIL import Image

    def _png(w: int, h: int, color: tuple[int, int, int]) -> bytes:
        im = Image.new("RGB", (w, h), color)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        return buf.getvalue()

    thumb_bytes = _png(32, 32, (120, 120, 120))
    hd_bytes = _png(512, 512, (20, 180, 90))

    # 1. Default (auto_fetch_self_images=False): self-sent cross-device image does NOT trigger fetch_media
    core_off, store_off, bot_off, _u_off, wx_off = _make_issue5_bridge(
        tmp_path / "off",
        mode="groups",
        auto_fetch_self_images=False,
    )
    try:
        wx_off.thumb_media["11111@chatroom:201"] = (thumb_bytes, "image/png")
        await core_off.handle_event(
            {
                "type": "message.created",
                "id": 1,
                "data": {
                    "thread_id": "11111@chatroom",
                    "msg_uid": "11111@chatroom:201",
                    "svr_id": "9201",
                    "is_sender": True,
                    "is_group": True,
                    "msg_type": "image",
                    "media": {
                        "available": False,
                        "has_thumb": True,
                        "is_original": False,
                        "quality": "thumb",
                        "declared_size": len(hd_bytes),
                        "filename": "self_phone.png",
                    },
                },
            }
        )
        await core_off.flush_album("11111@chatroom")
        assert wx_off.fetch_calls == []
    finally:
        await core_off.stop()
        store_off.close()

    # 2. Enabled (auto_fetch_self_images=True): both single self-sent image AND 2-image self-sent album
    #    trigger fetch_media and deliver full HD bytes!
    core_on, store_on, bot_on, _u_on, wx_on = _make_issue5_bridge(
        tmp_path / "on",
        mode="groups",
        auto_fetch_self_images=True,
    )

    async def _fetch_populates_hd(msg_uid: str, **kwargs: Any) -> dict[str, Any]:
        wx_on.fetch_calls.append({"msg_uid": msg_uid, **kwargs})
        wx_on.full_media[msg_uid] = (hd_bytes, "image/png")
        return {
            "ok": True,
            "msg_uid": msg_uid,
            "is_original": True,
            "size": len(hd_bytes),
            "declared_size": len(hd_bytes),
        }

    wx_on.fetch_media = _fetch_populates_hd  # type: ignore[method-assign]
    try:
        # Single cross-device self-sent image (buffered in album window then flushed as 1 item -> _send_media)
        uid_single = "11111@chatroom:301"
        wx_on.thumb_media[uid_single] = (thumb_bytes, "image/png")
        await core_on.handle_event(
            {
                "type": "message.created",
                "id": 10,
                "data": {
                    "thread_id": "11111@chatroom",
                    "msg_uid": uid_single,
                    "svr_id": "9301",
                    "is_sender": True,
                    "is_group": True,
                    "msg_type": "image",
                    "media": {
                        "available": False,
                        "has_thumb": True,
                        "is_original": False,
                        "quality": "thumb",
                        "declared_size": len(hd_bytes),
                        "filename": "self_single.png",
                    },
                },
            }
        )
        await core_on.flush_album("11111@chatroom")
        assert [c["msg_uid"] for c in wx_on.fetch_calls] == [uid_single]
        assert len(bot_on.sent_files) == 1
        sent_single_raw = bot_on.sent_files[0]["file"]
        sent_single_bytes = sent_single_raw.getvalue() if hasattr(sent_single_raw, "getvalue") else bytes(sent_single_raw)
        assert len(sent_single_bytes) == len(hd_bytes)

        # 2-image cross-device self-sent album (standard attach landed, is_original=False -> grouped via albums.py)
        wx_on.fetch_calls.clear()
        bot_on.sent_files.clear()
        for idx, uid_alb in enumerate(("11111@chatroom:302", "11111@chatroom:303"), start=11):
            wx_on.full_media[uid_alb] = (thumb_bytes, "image/png")
            await core_on.handle_event(
                {
                    "type": "message.created",
                    "id": idx,
                    "data": {
                        "thread_id": "11111@chatroom",
                        "msg_uid": uid_alb,
                        "svr_id": f"930{idx}",
                        "is_sender": True,
                        "is_group": True,
                        "msg_type": "image",
                        "media": {
                            "available": True,
                            "has_thumb": True,
                            "is_original": False,
                            "quality": "attach",
                            "declared_size": len(hd_bytes),
                            "filename": f"self_alb_{idx}.png",
                        },
                    },
                }
            )
        await core_on.flush_album("11111@chatroom")
        assert [c["msg_uid"] for c in wx_on.fetch_calls] == ["11111@chatroom:302", "11111@chatroom:303"]
        assert len(bot_on.sent_files) == 1
        assert bot_on.sent_files[0]["is_album"] is True
        for f_bio in bot_on.sent_files[0]["file"]:
            assert len(f_bio.getvalue()) == len(hd_bytes)
    finally:
        await core_on.stop()
        store_on.close()


@pytest.mark.asyncio
async def test_auto_fetch_self_images_skips_when_tg_outbound_echo_or_recent_tg_media_out_active(
    tmp_path: Path,
) -> None:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (24, 24), (90, 90, 90)).save(buf, format="PNG")
    thumb_bytes = buf.getvalue()

    core, store, bot, _user, wx = _make_issue5_bridge(
        tmp_path,
        mode="groups",
        auto_fetch_self_images=True,
    )
    try:
        # 1. Recorded TG outbound echo -> dropped at handle_event before reaching inbound fetch_media
        store.add_sent("11111@chatroom", "9401", wx_msg="11111@chatroom:401")
        await core.handle_event(
            {
                "type": "message.created",
                "id": 20,
                "data": {
                    "thread_id": "11111@chatroom",
                    "msg_uid": "11111@chatroom:401",
                    "svr_id": "9401",
                    "is_sender": True,
                    "is_group": True,
                    "msg_type": "image",
                    "media": {"available": False, "has_thumb": True, "is_original": False},
                },
            }
        )
        await core.flush_album("11111@chatroom")
        assert wx.fetch_calls == []
        assert bot.sent_files == []

        # 2. Unclaimed svr_id="0" arriving right after a TG outbound media send on the same thread ->
        #    secondary 10s _recent_tg_media_out guard prevents UI fetch_media loop!
        core.mark_recent_tg_media_out("11111@chatroom")
        assert core._should_auto_fetch_image("11111@chatroom", is_sender=True) is False
        assert core._should_auto_fetch_image("11111@chatroom", is_sender=False) is True

        wx.thumb_media["11111@chatroom:402"] = (thumb_bytes, "image/png")
        await core.handle_event(
            {
                "type": "message.created",
                "id": 21,
                "data": {
                    "thread_id": "11111@chatroom",
                    "msg_uid": "11111@chatroom:402",
                    "svr_id": "0",
                    "is_sender": True,
                    "is_group": True,
                    "msg_type": "image",
                    "media": {
                        "available": False,
                        "has_thumb": True,
                        "is_original": False,
                        "quality": "thumb",
                    },
                },
            }
        )
        await core.flush_album("11111@chatroom")
        assert wx.fetch_calls == []
    finally:
        await core.stop()
        store.close()


# ==============================================================================
# Whole-Branch Review Fixes (Critical C1-C2 & Important I1-I7)
# ==============================================================================


@pytest.mark.asyncio
async def test_review_c1_telethon_raw_message_service_locks_group_and_forum_topic_manual_renames(
    tmp_path: Path,
) -> None:
    from telethon import events
    from telethon.tl import types

    # Group mode: real Telethon UpdateNewChannelMessage carrying MessageService + MessageActionChatEditTitle
    core_g, store_g, _bot_g, _u_g, _wx_g = _make_issue5_bridge(tmp_path / "c1_g", mode="groups")
    try:
        room_chat, _ = await core_g.resolve_target("11111@chatroom", is_group=True)
        chan_id = int(str(abs(room_chat))[3:])  # strip -100 prefix -> PeerChannel id
        upd_group = types.UpdateNewChannelMessage(
            message=types.MessageService(
                id=42,
                peer_id=types.PeerChannel(channel_id=chan_id),
                date=None,  # type: ignore[arg-type]
                action=types.MessageActionChatEditTitle(title="用户手改群标题"),
            ),
            pts=1,
            pts_count=1,
        )
        # Confirm Telethon's events.NewMessage indeed ignores MessageService updates
        assert events.NewMessage().build(upd_group) is None
        assert core_g.handle_telethon_raw_service_update(upd_group) is True
        assert store_g.is_thread_title_custom("11111@chatroom") is True
        assert "11111@chatroom" not in core_g._pending_unnamed_groups
    finally:
        await core_g.stop()
        store_g.close()

    # Topics mode: MessageActionTopicEdit where reply_to.forum_topic is False and message.id != topic_id
    core_t, store_t, bot_t, _u_t, _wx_t = _make_issue5_bridge(tmp_path / "c1_t", mode="topics")
    try:
        forum_chat, topic_id = await core_t.resolve_target("22222@chatroom", is_group=True)
        forum_chan_id = int(str(abs(forum_chat))[3:])
        upd_topic = types.UpdateNewChannelMessage(
            message=types.MessageService(
                id=topic_id + 77,  # Service message's own ID is NEVER the root topic ID
                peer_id=types.PeerChannel(channel_id=forum_chan_id),
                date=None,  # type: ignore[arg-type]
                reply_to=types.MessageReplyHeader(
                    forum_topic=False,
                    reply_to_msg_id=topic_id,
                ),
                action=types.MessageActionTopicEdit(title="用户手改话题名"),
            ),
            pts=2,
            pts_count=1,
        )
        assert core_t.handle_telethon_raw_service_update(upd_topic) is True
        assert store_t.is_topic_title_custom("22222@chatroom") is True

        # Subsequent contact.updated must NOT overwrite the user's custom topic title
        await core_t.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "22222@chatroom", "nickname": "微信群名", "remark": "", "is_group": True},
            }
        )
        assert bot_t.edited_titles == []
    finally:
        await core_t.stop()
        store_t.close()


def test_review_c2_numeric_trailing_nickname_parens_never_match_wrong_group_count_or_normalized_session_row(
    tmp_path: Path,
) -> None:
    from wechat_box.ui.locators_chat import find_visible_session_item
    from wechat_box.ui.models import titles_match

    # 3-person unnamed group whose synthesized title ends with "(4)" (member nickname "乙(4)")
    # MUST NOT match a 4-person named group's inline top-bar header "甲、乙(4)" without confirmed (3) count!
    assert (
        titles_match(
            "甲、乙(4)",
            ["甲、乙(4)"],
            expected_member_count=3,
            require_member_count=False,
        )
        is False
    )
    # Matches when top bar actually appends the 3-member suffix "甲、乙(4) (3)" or sibling badge (3)
    assert (
        titles_match(
            "甲、乙(4) (3)",
            ["甲、乙(4)"],
            expected_member_count=3,
            require_member_count=False,
        )
        is True
    )
    assert (
        titles_match(
            "甲、乙(4)",
            ["甲、乙(4)"],
            expected_member_count=3,
            require_member_count=False,
            actual_member_count=3,
        )
        is True
    )

    # ContactsRepository must also set require_member_count=True when synthesized title ends in (digits)
    db_dir = tmp_path / "wxid_self_1a2b" / "db_storage"
    _create_contact_db(
        db_dir / "contact.db",
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "wxid_a", "nick_name": "甲"},
            {"username": "wxid_b", "nick_name": "乙(4)"},
            {"username": "11111@chatroom"},
        ],
        chat_rooms=[{"username": "11111@chatroom", "member_list": "wxid_self;wxid_a;wxid_b"}],
    )
    repo, _, _ = _build_contacts_repo(db_dir)
    t_num = repo.resolve_contact_target("11111@chatroom")
    assert t_num is not None
    assert t_num["require_member_count"] is True

    # find_visible_session_item with allow_normalized=False must NOT match "甲、乙" for "甲、乙(2)"
    tree = _make_unnamed_group_ui_tree("文件传输助手", session_items=[("甲、乙", False)])
    assert find_visible_session_item(tree, "甲、乙(2)", allow_normalized=False) is None


def test_review_i1_unnamed_group_rejects_raw_wxid_member_nick_and_absent_or_underscore_self_wxid(
    tmp_path: Path,
) -> None:
    # 1. Account wxid containing underscore: parent folder "wxid_foo_bar_1a2b" -> self_wxid "wxid_foo_bar"
    db_dir_us = tmp_path / "wxid_foo_bar_1a2b" / "db_storage"
    _create_contact_db(
        db_dir_us / "contact.db",
        contacts=[
            {"username": "wxid_a", "nick_name": "张三"},
            {"username": "wxid_b", "nick_name": "李四"},
            {"username": "11111@chatroom"},
        ],
        chat_rooms=[{"username": "11111@chatroom", "member_list": "wxid_foo_bar;wxid_a;wxid_b"}],
    )
    repo_us, _, _ = _build_contacts_repo(db_dir_us, self_wxid="")
    t_us = repo_us.resolve_contact_target("11111@chatroom")
    assert t_us is not None
    assert t_us["ambiguous_reason"] == ""
    assert t_us["expected_titles"] == ["张三、李四"]

    # 2. chatroom_member row populated with raw wxid placeholder (nickname == wxid) + self_wxid absent from room
    db_dir_raw = tmp_path / "wxid_self_1a2b" / "db_storage"
    _create_contact_db(
        db_dir_raw / "contact.db",
        contacts=[
            {"username": "wxid_self", "nick_name": "我自己"},
            {"username": "wxid_a", "nick_name": "张三"},
            {"username": "11111@chatroom"},
            {"username": "22222@chatroom"},
        ],
        chat_rooms=[
            {"username": "11111@chatroom", "member_list": "wxid_self;wxid_a;wxid_raw_placeholder"},
            {"username": "22222@chatroom", "member_list": "wxid_a;wxid_other"},
        ],
        chatroom_members=[
            {"room_id": "11111@chatroom", "wxid": "wxid_self", "nickname": "我自己"},
            {"room_id": "11111@chatroom", "wxid": "wxid_a", "nickname": "张三"},
            {"room_id": "11111@chatroom", "wxid": "wxid_raw_placeholder", "nickname": "wxid_raw_placeholder"},
            {"room_id": "22222@chatroom", "wxid": "wxid_a", "nickname": "张三"},
            {"room_id": "22222@chatroom", "wxid": "wxid_other", "nickname": "王五"},
        ],
    )
    repo_raw, _, _ = _build_contacts_repo(db_dir_raw)
    t_raw = repo_raw.resolve_contact_target("11111@chatroom")
    assert t_raw is not None
    assert t_raw["ambiguous_reason"] == "incomplete_member_names"

    t_no_self_in_room = repo_raw.resolve_contact_target("22222@chatroom")
    assert t_no_self_in_room is not None
    assert t_no_self_in_room["ambiguous_reason"] == "missing_self_identity"


@pytest.mark.asyncio
async def test_review_i2_elided_left_session_row_passes_after_full_header_match_and_push_button_count_badge() -> None:
    from wechat_box.ui.locators_chat import read_active_chat_title, read_sibling_header_member_count
    from wechat_box.ui_queue import UIQueue, UIQueueError
    from wechat_box.x11_input import JitterConfig

    full_temp = "甲群名片、乙好友备注、丙原名、丁群名片、戊原名"
    elided_row = "甲群名片、乙好友备注、丙..."
    target_dict = {
        "thread_id": "11111@chatroom",
        "search_term": full_temp,
        "expected_titles": [full_temp],
        "is_group": True,
        "unique_display_title": full_temp,
        "is_temporary_title": True,
        "expected_member_count": 6,
        "require_member_count": True,
        "ambiguous_reason": "",
    }

    # Build tree with push-button standalone "(6)" badge at y=42 and Qt-elided selected left row
    tree = _make_unnamed_group_ui_tree(full_temp, session_items=[(elided_row, True)])
    tree.children.append(
        AtspiNode(
            role="push button",
            name="(6)",
            text="(6)",
            bounds=(620, 42, 48, 24),
            states=frozenset({"visible", "showing"}),
        )
    )
    assert read_sibling_header_member_count(tree) == 6

    # Also verify standalone "(6)" inside a chat_title container is never mistaken for the chat title
    chat_title_panel = AtspiNode(
        role="panel",
        name="chat_title",
        bounds=(330, 36, 360, 30),
        states=frozenset({"visible", "showing"}),
        children=[
            AtspiNode(role="label", name="(6)", text="(6)", bounds=(335, 38, 40, 24), states=frozenset({"visible"})),
            AtspiNode(
                role="label",
                name=full_temp,
                text=full_temp,
                bounds=(380, 38, 280, 24),
                states=frozenset({"visible"}),
            ),
        ],
    )
    tree_panel = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        states=frozenset({"visible", "showing"}),
        children=[chat_title_panel],
    )
    assert read_active_chat_title(tree_panel) == full_temp

    actions: list[str] = []
    ui_state = {"tree": tree}

    class _X11:
        async def set_clipboard_text(self, text: str) -> None:
            actions.append(f"clip:{text}")

        async def hotkey(self, *keys: str) -> None:
            actions.append("hotkey:" + "+".join(keys))

        async def key_press(self, key: str) -> None:
            actions.append(f"key:{key}")

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            actions.append(f"click:{x},{y}")

    class _Atspi:
        def get_wechat_root(self) -> AtspiNode:
            return ui_state["tree"]

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _Watcher:
        def resolve_contact_target(self, _tid: str, *, force_refresh: bool = False) -> dict[str, Any]:
            return dict(target_dict)

        def get_max_local_id(self, _tid: str) -> int:
            return 10

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 11, "svr_id": "6011", "msg_uid": "11111@chatroom:11"}

    q = UIQueue(
        atspi=_Atspi(),  # type: ignore[arg-type]
        x11=_X11(),  # type: ignore[arg-type]
        watcher=_Watcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        title_verify_retries=1,
        title_verify_interval_ms=0.0,
    )
    res = await q.send_text("11111@chatroom", "长临时群发送成功")
    assert res["ok"] is True
    assert "clip:长临时群发送成功" in actions

    # Wrong elided prefix in left pane MUST still fail closed!
    ui_state["tree"] = _make_unnamed_group_ui_tree(f"{full_temp} (6)", session_items=[("王五、赵六...", True)])
    with pytest.raises(UIQueueError):
        await q.send_text("11111@chatroom", "不可发送")


@pytest.mark.asyncio
async def test_review_i3_rapid_back_to_back_bridge_renames_keep_both_echo_tokens_without_false_custom_lock(
    tmp_path: Path,
) -> None:
    core, store, _bot, _user, _wx = _make_issue5_bridge(tmp_path, mode="groups")
    try:
        room_chat, _ = await core.resolve_target("11111@chatroom", is_group=True)
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "第一次正式名", "remark": "", "is_group": True},
            }
        )
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "第一次正式名", "remark": "第二次群备注", "is_group": True},
            }
        )
        # Delayed Telegram service echo from the FIRST edit arrives AFTER the second edit completed:
        assert core.note_telegram_title_edited(room_chat, "👥 第一次正式名") is False
        assert store.is_thread_title_custom("11111@chatroom") is False
    finally:
        await core.stop()
        store.close()


@pytest.mark.asyncio
async def test_review_i4_cmd_link_syncs_or_baselines_group_title_without_false_offline_custom_lock(
    tmp_path: Path,
) -> None:
    core, store, bot, _user, _wx = _make_issue5_bridge(tmp_path, mode="groups")
    try:
        # User creates an existing TG group named "Temp" and runs /link 11111@chatroom while room is still unnamed
        existing_chat = -1007777777
        bot.live_chat_titles[existing_chat] = "Temp"
        await core.commands._cmd_link(arg="11111@chatroom", chat_id=existing_chat, topic_id=0, is_private=False)
        assert store.is_thread_title_custom("11111@chatroom") is False

        # Later WeChat sets formal group name -> MUST sync instead of falsely locking title_custom on "Temp"!
        await core.handle_event(
            {
                "type": "contact.updated",
                "data": {"wxid": "11111@chatroom", "nickname": "正式业务群", "remark": "", "is_group": True},
            }
        )
        assert store.is_thread_title_custom("11111@chatroom") is False
        assert bot.live_chat_titles[existing_chat] == "👥 正式业务群"
        assert store.thread_title("11111@chatroom") == "👥 正式业务群"

        # Fallback branch when bot lacks title-edit permission at /link time: baselines live entity title cleanly
        no_perm_chat = -1008888888
        bot.live_chat_titles[no_perm_chat] = "NoPermGroup"
        bot.fail_next_title_edit = RuntimeError("CHAT_ADMIN_REQUIRED")
        await core.commands._cmd_link(arg="99999@chatroom", chat_id=no_perm_chat, topic_id=0, is_private=False)
        assert store.thread_title("99999@chatroom") == "NoPermGroup"
    finally:
        await core.stop()
        store.close()


@pytest.mark.asyncio
async def test_review_i5_sync_bindings_never_downgrades_custom_or_existing_title_to_raw_chatroom_id(
    tmp_path: Path,
) -> None:
    core, store, bot, _user, _wx = _make_issue5_bridge(
        tmp_path,
        mode="groups",
        contacts_list=[{"wxid": "12345@chatroom", "nickname": "", "remark": "", "is_group": True}],
    )
    try:
        room_chat, _ = await core.resolve_target("12345@chatroom", is_group=True)
        # User gives the still-unnamed group a custom readable Telegram title
        assert core.note_telegram_title_edited(room_chat, "家人小群") is True
        bot.live_chat_titles[room_chat] = "家人小群"
        store.update_title("12345@chatroom", "家人小群")
        store.set_thread_title_custom("12345@chatroom", True)
        bot.edited_titles.clear()

        # Global /sync must NOT overwrite "家人小群" back to "👥 12345@chatroom"!
        await core.sync_bindings()
        assert bot.edited_titles == []
        assert store.thread_title("12345@chatroom") == "家人小群"
        assert store.is_thread_title_custom("12345@chatroom") is True
    finally:
        await core.stop()
        store.close()


@pytest.mark.asyncio
async def test_review_i6_and_i7_45s_echo_guard_covers_max_wait_s_and_partial_hd_write_waits_until_complete(
    tmp_path: Path,
) -> None:
    import asyncio

    from wechat_box.db_watcher import DBWatcher

    # 1. I6: 20 seconds after mark_recent_tg_media_out (exceeding max_wait_s=15.0s), echo guard MUST still hold!
    core, store, _bot, _user, _wx = _make_issue5_bridge(tmp_path / "i6", mode="groups", auto_fetch_self_images=True)
    try:
        core._recent_tg_media_out["11111@chatroom"] = time.monotonic() - 20.0
        assert core._should_auto_fetch_image("11111@chatroom", is_sender=True) is False
    finally:
        await core.stop()
        store.close()

    # 2. I7: Partial 4 KiB _h.dat write (when declared hd_size is 500,000 B) must NOT trigger premature emit!
    account_dir = tmp_path / "wxid_self_1a2b"
    db_dir = account_dir / "db_storage"
    attach_dir = account_dir / "msg" / "attach" / "cc" / "2026-12" / "Img"
    attach_dir.mkdir(parents=True, exist_ok=True)
    db_dir.mkdir(parents=True, exist_ok=True)

    md5_hex = "abcd1234abcd1234abcd1234abcd1234"
    hd_file = attach_dir / f"{md5_hex}_h.dat"
    # Only first 4,096 B chunk flushed initially out of 500,000 B
    hd_file.write_bytes(b"\x07" * 4_096)

    pool = SQLCipherPool(db_storage_dir=db_dir, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events_i7.db",
        media_root=account_dir,
        media_wait_timeout=1.0,
        media_original_grace_s=1.0,
    )
    emitted: list[dict[str, Any]] = []
    watcher.emit_event = lambda ev_type, payload: (emitted.append(dict(payload)) or 1)  # type: ignore[method-assign]

    done_sync = watcher._handle_media_message(
        {
            "msg_uid": "11111@chatroom:99",
            "thread_id": "11111@chatroom",
            "local_id": 99,
            "svr_id": "9999",
            "msg_type": "image",
            "media": {"md5": md5_hex, "hd_size": 500_000, "declared_size": 500_000},
        },
        {"md5": md5_hex},
    )
    # Must NOT emit synchronously on a half-written 4 KiB _h.dat!
    assert done_sync is False
    assert emitted == []

    async def _finish_hd_flush() -> None:
        await asyncio.sleep(0.08)
        hd_file.write_bytes(b"\x07" * 500_000)

    t_flush = asyncio.create_task(_finish_hd_flush())
    await asyncio.gather(*list(watcher._pending_media_tasks), t_flush)
    assert len(emitted) == 1
    assert emitted[0]["media"]["is_original"] is True
    assert emitted[0]["media"]["local_size"] == 500_000
    watcher._event_store.close()
