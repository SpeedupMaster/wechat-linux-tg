"""Tests for historical viewport upward-scroll bubble search & bottom restoration (4.5 + 4.6.1)."""

from __future__ import annotations

import hashlib
import sqlite3
import time
from pathlib import Path
from typing import Any

from wechat_box.config import load_daemon_config
from wechat_box.db_watcher import DBWatcher
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui.locators_chat import (
    find_visible_chat_row_for_targets,
    match_multiselect_checkboxes,
)
from wechat_box.ui.models import AtspiNode


def _make_row(text: str, y: int, h: int = 56) -> AtspiNode:
    return AtspiNode(
        role="list item",
        name=text,
        text=text,
        bounds=(360, y, 880, h),
    )


def _setup_watcher_with_messages(tmp_path: Path, *, total_messages: int = 45) -> tuple[DBWatcher, SQLCipherPool, int]:
    acct_dir = tmp_path / "wxid_me_scroll"
    db_dir = acct_dir / "db_storage"
    media_root = acct_dir / "msg"
    db_dir.mkdir(parents=True)
    media_root.mkdir(parents=True)

    cdb = db_dir / "contact" / "contact.db"
    cdb.parent.mkdir(parents=True)
    cconn = sqlite3.connect(str(cdb))
    cconn.execute("CREATE TABLE contact (username TEXT, alias TEXT, nick_name TEXT, remark TEXT, type INTEGER)")
    cconn.execute("INSERT INTO contact VALUES ('wxid_alice', 'alice_alias', 'Alice', '爱丽丝备注', 0)")
    cconn.execute("INSERT INTO contact VALUES ('wxid_me', 'me_alias', '我的昵称', '', 0)")
    cconn.commit()
    cconn.close()

    t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
    m0 = db_dir / "message" / "message_0.db"
    m0.parent.mkdir(parents=True)
    now_ts = int(time.time())
    mconn = sqlite3.connect(str(m0))
    mconn.execute("PRAGMA journal_mode = WAL")
    mconn.execute("CREATE TABLE Name2Id (user_name TEXT)")
    mconn.execute("INSERT INTO Name2Id VALUES ('wxid_alice')")
    mconn.execute(
        f'CREATE TABLE "{t_alice}" ('
        "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
        "create_time INTEGER, is_sender INTEGER, message_content BLOB, packed_info_data BLOB)"
    )
    # local_id=1: incoming baseline
    mconn.execute(
        f'INSERT INTO "{t_alice}" VALUES (1, 5001, 1, ?, 0, ?, NULL)',
        (now_ts - 60, "开场消息"),
    )
    # local_id=2: self-sent file (49/6 XML) within 3-hour recall window, followed by incoming messages 3..total_messages
    file_xml = (
        "<msg><appmsg appid=\"\" sdkver=\"0\">"
        "<title>季度复盘报告.pdf</title><type>6</type>"
        "<appattach><totallen>2097152</totallen><fileext>pdf</fileext></appattach>"
        "</appmsg></msg>"
    )
    mconn.execute(
        f'INSERT INTO "{t_alice}" VALUES (2, 5002, 49, ?, 1, ?, NULL)',
        (now_ts - 30, file_xml),
    )
    for lid in range(3, total_messages + 1):
        mconn.execute(
            f'INSERT INTO "{t_alice}" VALUES (?, ?, 1, ?, 0, ?, NULL)',
            (lid, 5000 + lid, now_ts - 20 + (lid % 15), f"群友刷屏消息-{lid}"),
        )
    mconn.commit()
    mconn.close()

    pool = SQLCipherPool(db_dir)
    watcher = DBWatcher(
        pool,
        tmp_path / "events.db",
        media_root=media_root,
        start_from_high_watermark=False,
        self_wxid="wxid_me",
        self_nickname="我的昵称",
    )
    watcher.get_contacts()
    return watcher, pool, now_ts


def test_daemon_config_loads_toml_only_history_scroll_settings(tmp_path: Path) -> None:
    # 1. Defaults when no config.toml is present
    default_cfg = load_daemon_config({}, config_path=tmp_path / "missing.toml")
    assert default_cfg.history_max_offset == 80
    assert default_cfg.history_max_scroll_steps == 8

    # 2. Loaded from [ui] in config.toml; environment variables do NOT override or exist for these knobs
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(
        "[ui]\nhistory_max_offset = 110\nhistory_max_scroll_steps = 6\n",
        encoding="utf-8",
    )
    cfg = load_daemon_config(
        {
            "UI_HISTORY_MAX_OFFSET": "999",
            "HISTORY_MAX_OFFSET": "999",
            "UI_HISTORY_MAX_SCROLL_STEPS": "99",
        },
        config_path=toml_file,
    )
    assert cfg.history_max_offset == 110
    assert cfg.history_max_scroll_steps == 6

    # 3. Negative values clamp cleanly to 0 (single-viewport mode)
    neg_toml = tmp_path / "neg.toml"
    neg_toml.write_text(
        "[ui]\nhistory_max_offset = -5\nhistory_max_scroll_steps = -2\n",
        encoding="utf-8",
    )
    neg_cfg = load_daemon_config({}, config_path=neg_toml)
    assert neg_cfg.history_max_offset == 0
    assert neg_cfg.history_max_scroll_steps == 0


def test_inspect_revocable_message_supports_max_offset_and_row_alignment_metadata(tmp_path: Path) -> None:
    watcher, pool, now_ts = _setup_watcher_with_messages(tmp_path, total_messages=45)
    try:
        # Default call without max_offset preserves _VIEWPORT_OFFSET_LIMIT = 25 bound
        rev_default = watcher.inspect_revocable_message("wxid_alice", msg_uid="wxid_alice:2", now_ts=now_ts)
        assert rev_default is not None
        assert rev_default["eligible"] is True
        assert rev_default["total_offset"] == 25

        # Explicit max_offset counts full 43 newer messages and includes row-matching metadata
        rev_ext = watcher.inspect_revocable_message(
            "wxid_alice",
            msg_uid="wxid_alice:2",
            now_ts=now_ts,
            max_offset=85,
        )
        assert rev_ext is not None
        assert rev_ext["eligible"] is True
        assert rev_ext["total_offset"] == 43
        assert rev_ext["outbound_offset"] == 0
        assert rev_ext["side_offset"] == 0
        assert rev_ext["is_outbound"] is True
        assert rev_ext["msg_uid"] == "wxid_alice:2"
        assert rev_ext["filename"] == "季度复盘报告.pdf"
        assert "我的昵称" in rev_ext["sender_aliases"]
    finally:
        pool.close()


def test_window_dp_pass0_generic_media_guard_and_unambiguous_tie_rejection() -> None:
    # A. Pass 0 (`at_bottom=True`): generic media target with total_offset=20 MUST NOT match a 4-row bottom viewport
    # even if window_messages tail contains unrecognized card labels that could tempt DP to align an older slice.
    target_old_img: dict[str, Any] = {
        "local_id": 10,
        "msg_uid": "wxid_alice:10",
        "msg_type": "image",
        "is_outbound": False,
        "sender_name": "Alice",
        "text": "[图片]",
        "filename": "",
        "side_offset": 12,
        "total_offset": 20,
    }
    window_msgs: list[dict[str, Any]] = [
        target_old_img,
        {"local_id": 11, "msg_type": "image", "is_outbound": False, "sender_name": "Alice", "text": "[图片]", "filename": ""},
        {"local_id": 12, "msg_type": "image", "is_outbound": False, "sender_name": "Alice", "text": "[图片]", "filename": ""},
        {"local_id": 13, "msg_type": "image", "is_outbound": False, "sender_name": "Alice", "text": "[图片]", "filename": ""},
        # Tail messages 27..30 have exotic/unmatched labels in WCDB so naive DP would score 10..13 higher than 27..30!
        {"local_id": 27, "msg_type": "unknown", "is_outbound": False, "sender_name": "Bob", "text": "", "filename": ""},
        {"local_id": 28, "msg_type": "unknown", "is_outbound": False, "sender_name": "Bob", "text": "", "filename": ""},
        {"local_id": 29, "msg_type": "unknown", "is_outbound": False, "sender_name": "Bob", "text": "", "filename": ""},
        {"local_id": 30, "msg_type": "unknown", "is_outbound": False, "sender_name": "Bob", "text": "", "filename": ""},
    ]
    bottom_rows = [
        _make_row("Alice [图片]", 200),
        _make_row("Alice [图片]", 270),
        _make_row("Alice [图片]", 340),
        _make_row("Alice [图片]", 410),
    ]
    hit_pass0 = find_visible_chat_row_for_targets(
        bottom_rows,
        [target_old_img],
        self_nickname="我的昵称",
        at_bottom=True,
        window_messages=window_msgs,
    )
    assert hit_pass0 is None

    # B. `require_unambiguous=True`: in a purely homogeneous stream of 10 identical self-sent stickers with zero text anchors,
    # a 3-row viewport of identical stickers has multiple tied optimal alignments -> MUST return None for destructive recall!
    homo_window = [
        {
            "local_id": lid,
            "msg_uid": f"wxid_alice:{lid}",
            "msg_type": "sticker",
            "is_outbound": True,
            "sender_name": "我的昵称",
            "text": "[动画表情]",
            "filename": "",
            "total_offset": 10 - lid,
        }
        for lid in range(1, 11)
    ]
    homo_rows = [
        _make_row("我的昵称 [动画表情]", 200),
        _make_row("我的昵称 [动画表情]", 280),
        _make_row("我的昵称 [动画表情]", 360),
    ]
    ambig_hit = find_visible_chat_row_for_targets(
        homo_rows,
        [homo_window[2]],  # local_id=3
        self_nickname="我的昵称",
        at_bottom=False,
        window_messages=homo_window,
        require_unambiguous=True,
    )
    assert ambig_hit is None
    assert (
        match_multiselect_checkboxes(
            homo_rows,
            [homo_window[2]],
            self_nickname="我的昵称",
            window_messages=homo_window,
            require_unambiguous=True,
        )
        == {}
    )

    # C. As soon as a single distinctive neighbor text message is visible in the scrolled viewport,
    # `require_unambiguous=True` locks onto the exact sticker row unambiguously!
    anchored_window = list(homo_window)
    anchored_window[3] = {
        "local_id": 4,
        "msg_uid": "wxid_alice:4",
        "msg_type": "text",
        "is_outbound": False,
        "sender_name": "Alice",
        "text": "这张表情包太逗了",
        "filename": "",
        "total_offset": 6,
    }
    anchored_rows = [
        _make_row("我的昵称 [动画表情]", 200),  # local_id=2
        _make_row("我的昵称 [动画表情]", 280),  # local_id=3 (target!)
        _make_row("Alice 这张表情包太逗了", 360),  # local_id=4 (anchor!)
    ]
    unambig_hit = find_visible_chat_row_for_targets(
        anchored_rows,
        [anchored_window[2]],  # local_id=3
        self_nickname="我的昵称",
        at_bottom=False,
        window_messages=anchored_window,
        require_unambiguous=True,
    )
    assert unambig_hit is not None
    assert unambig_hit[0] is anchored_rows[1]
    assert unambig_hit[1]["local_id"] == 3
