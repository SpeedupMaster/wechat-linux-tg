"""Regression tests for GitHub Issue #5:
1. Unnamed WeChat group temporary title synthesis & strict anti-wrong-chat UI verification
2. Scheme B general contact/group title auto-sync, manual rename lock, and staged unnamed group polling
3. Optional original image landing grace window (`original_grace_s`) and cross-device self-sent image active fetch (`auto_fetch_self_images`)
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest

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
