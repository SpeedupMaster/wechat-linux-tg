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


# ---------------------------------------------------------------------------
# Task 2: Sliding-viewport AT-SPI + X11 harness for UIQueue scroll search
# ---------------------------------------------------------------------------


class _SlidingChatHarness:
    """Simulates a 32-message Qt6 QListView with `button=4` (up) / `button=5` (down) wheel scrolling."""

    VIEWPORT_TOP = 96
    VIEWPORT_BOTTOM = 680

    def __init__(
        self,
        messages: list[dict[str, Any]],
        *,
        min_loaded_index: int = 0,
        visible_count: int = 8,
        clip_top_lid: int | None = None,
        revoke_menu_enabled: bool = True,
    ) -> None:
        self.messages = messages
        self.min_loaded_index = max(0, min_loaded_index)
        self.visible_count = visible_count
        self.max_start = max(self.min_loaded_index, len(messages) - visible_count)
        self.view_start = self.max_start
        self.clip_top_lid = clip_top_lid
        self._clip_nudged = False
        self.revoke_menu_enabled = revoke_menu_enabled

        self.stage = "chat"  # chat | context_menu
        self.context_target_lid: int | None = None
        self.context_is_avatar = False
        self.quote_attached_for_lid: int | None = None
        self.revoked_lids: list[int] = []
        self.downloaded_lids: list[int] = []
        self.patted_lids: list[int] = []
        self.pasted_texts: list[str] = []
        self.sent_texts: list[tuple[str, int | None]] = []
        self.escape_presses = 0
        self.wheel_up_clicks = 0
        self.wheel_down_clicks = 0
        self._current_clip = ""
        self._menu_items: list[AtspiNode] = []
        self._row_bounds_by_lid: dict[int, tuple[int, int, int, int]] = {}
        self._avatar_bounds_by_lid: dict[int, tuple[int, int, int, int]] = {}

    def _row_text(self, msg: dict[str, Any]) -> str:
        sender = "我的昵称" if msg.get("is_outbound") else str(msg.get("sender_name") or "爱丽丝")
        mtype = str(msg.get("msg_type") or "text")
        if mtype == "file":
            return f"{sender} [文件] {msg.get('filename') or msg.get('text') or 'file.bin'}"
        if mtype == "sticker":
            return f"{sender} [动画表情]"
        if mtype == "image":
            return f"{sender} [图片]"
        if mtype == "video":
            return f"{sender} [视频]"
        return f"{sender} {msg.get('text') or ''}".strip()

    def build_root(self) -> AtspiNode:
        self._row_bounds_by_lid.clear()
        self._avatar_bounds_by_lid.clear()
        slice_msgs = self.messages[self.view_start : self.view_start + self.visible_count]
        row_nodes: list[AtspiNode] = []
        extra_children: list[AtspiNode] = []
        y = 112
        for idx, m in enumerate(slice_msgs):
            lid = int(m["local_id"])
            h = 100 if m.get("msg_type") == "file" else 62
            row_y = y
            if idx == 0 and self.clip_top_lid == lid and not self._clip_nudged:
                # Top-clipped 100px file card: starts at y=30 so [96..130] (34px: >=28 listed, <44 nudged!) is visible
                row_y = 30
                y = 136
            else:
                y += h + 6
            bounds = (310, row_y, 940, h)
            self._row_bounds_by_lid[lid] = bounds
            row_nodes.append(
                AtspiNode(
                    role="list item",
                    name=self._row_text(m),
                    text=self._row_text(m),
                    bounds=bounds,
                )
            )
            av_x = 1205 if m.get("is_outbound") else 332
            av_bounds = (av_x, max(self.VIEWPORT_TOP + 4, row_y + 8), 36, 36)
            self._avatar_bounds_by_lid[lid] = av_bounds
            extra_children.append(
                AtspiNode(
                    role="image",
                    name=f"{m.get('sender_name') or '爱丽丝'} 头像",
                    bounds=av_bounds,
                )
            )

        children: list[AtspiNode] = [
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                states=frozenset({"active", "visible", "showing"}),
                children=[
                    AtspiNode(role="push button", name="微信", bounds=(12, 80, 40, 40), actions=["click"]),
                    AtspiNode(
                        role="list",
                        name="会话",
                        bounds=(60, 80, 240, 700),
                        children=[
                            AtspiNode(
                                role="list item",
                                name="测试项目群",
                                text="测试项目群",
                                bounds=(64, 110, 230, 56),
                                states=frozenset({"selected", "visible", "showing"}),
                                actions=["click"],
                            )
                        ],
                    ),
                    AtspiNode(role="label", name="测试项目群 (8)", text="测试项目群 (8)", bounds=(340, 24, 300, 36)),
                    AtspiNode(
                        role="list",
                        name="消息",
                        bounds=(310, self.VIEWPORT_TOP, 950, self.VIEWPORT_BOTTOM - self.VIEWPORT_TOP),
                        children=row_nodes,
                    ),
                    *extra_children,
                    AtspiNode(
                        role="text",
                        name="输入",
                        bounds=(320, 700, 840, 70),
                        states=frozenset({"editable", "focusable", "focused", "visible", "showing"}),
                        actions=["click"],
                    ),
                    AtspiNode(role="push button", name="发送(S)", bounds=(1170, 735, 80, 32), actions=["click"]),
                ],
            )
        ]

        if self.stage == "context_menu":
            self._menu_items = []
            if self.context_is_avatar:
                self._menu_items.append(
                    AtspiNode(role="menu item", name="拍一拍", text="拍一拍", bounds=(420, 300, 100, 28), actions=["click"])
                )
            else:
                self._menu_items.append(
                    AtspiNode(role="menu item", name="引用", text="引用", bounds=(600, 300, 100, 28), actions=["click"])
                )
                tgt = next((m for m in self.messages if int(m["local_id"]) == self.context_target_lid), None)
                if tgt and tgt.get("msg_type") in {"file", "video", "image"}:
                    self._menu_items.append(
                        AtspiNode(role="menu item", name="下载", text="下载", bounds=(600, 330, 100, 28), actions=["click"])
                    )
                if tgt and tgt.get("is_outbound") and self.revoke_menu_enabled:
                    self._menu_items.append(
                        AtspiNode(role="menu item", name="撤回", text="撤回", bounds=(600, 360, 100, 28), actions=["click"])
                    )
            children.append(
                AtspiNode(
                    role="popup menu",
                    name="菜单",
                    bounds=(590, 292, 120, 110),
                    children=list(self._menu_items),
                )
            )
        return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=children)


class _HarnessAtspi:
    def __init__(self, h: _SlidingChatHarness) -> None:
        self._h = h

    def get_wechat_root(self) -> AtspiNode | None:
        return self._h.build_root()

    def click_node(self, node: AtspiNode) -> bool:
        if self._h.stage == "context_menu":
            lbl = (node.display_text or node.name).strip()
            lid = self._h.context_target_lid
            if lbl == "引用" and lid is not None:
                self._h.quote_attached_for_lid = lid
                self._h.stage = "chat"
                return True
            if lbl == "撤回" and lid is not None:
                self._h.revoked_lids.append(lid)
                self._h.stage = "chat"
                return True
            if lbl == "下载" and lid is not None:
                self._h.downloaded_lids.append(lid)
                self._h.stage = "chat"
                return True
            if lbl == "拍一拍" and lid is not None:
                self._h.patted_lids.append(lid)
                self._h.stage = "chat"
                return True
        return False


class _HarnessX11:
    def __init__(self, h: _SlidingChatHarness) -> None:
        self._h = h

    async def set_clipboard_text(self, text: str) -> None:
        self._h._current_clip = text

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        _ = png_bytes

    async def set_clipboard_files(self, paths: Any) -> None:
        _ = paths

    async def clear_clipboard(self) -> None:
        self._h._current_clip = ""

    async def hotkey(self, *keys: str) -> None:
        kl = tuple(k.lower() for k in keys)
        if kl == ("ctrl", "v"):
            self._h.pasted_texts.append(self._h._current_clip)

    async def key_press(self, key: str) -> None:
        kl = key.lower()
        if kl in ("escape", "esc"):
            self._h.escape_presses += 1
            if self._h.stage == "context_menu":
                self._h.stage = "chat"
            else:
                # Bare Escape when no overlay is open would wipe composer quote chip!
                self._h.quote_attached_for_lid = None
        elif kl in ("return", "enter"):
            body = "".join(self._h.pasted_texts[-1:])
            self._h.sent_texts.append((body, self._h.quote_attached_for_lid))
            self._h.quote_attached_for_lid = None

    async def type_text(self, text: str) -> None:
        self._h.pasted_texts.append(text)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        self._h.build_root()
        if button == 4:
            self._h.wheel_up_clicks += clicks
            if clicks <= 2 and self._h.clip_top_lid is not None:
                self._h._clip_nudged = True
            else:
                # 5 clicks shifts ~4 rows up
                shift = max(1, (clicks * 4) // 5)
                self._h.view_start = max(self._h.min_loaded_index, self._h.view_start - shift)
            return
        if button == 5:
            self._h.wheel_down_clicks += clicks
            shift = max(1, (clicks * 4) // 5)
            self._h.view_start = min(self._h.max_start, self._h.view_start + shift)
            return
        if button == 3:
            # Must click strictly inside unclipped message viewport!
            assert self._h.VIEWPORT_TOP < y < self._h.VIEWPORT_BOTTOM, f"Clicked outside viewport y={y}"
            for lid, (ax, ay, aw, ah) in self._h._avatar_bounds_by_lid.items():
                if ax <= x <= ax + aw and ay <= y <= ay + ah:
                    self._h.stage = "context_menu"
                    self._h.context_target_lid = lid
                    self._h.context_is_avatar = True
                    return
            for lid, (rx, ry, rw, rh) in self._h._row_bounds_by_lid.items():
                vis_t = max(ry, self._h.VIEWPORT_TOP)
                vis_b = min(ry + rh, self._h.VIEWPORT_BOTTOM)
                if rx <= x <= rx + rw and vis_t <= y <= vis_b:
                    self._h.stage = "context_menu"
                    self._h.context_target_lid = lid
                    self._h.context_is_avatar = False
                    return

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        _ = (x, y, button)

    async def mouse_up(self, *, button: int = 1) -> None:
        _ = button

    async def key_down(self, key: str) -> None:
        _ = key

    async def key_up(self, key: str) -> None:
        _ = key

    async def capture_screen_png(self) -> bytes:
        return b""


class _HarnessWatcher:
    def __init__(self, messages: list[dict[str, Any]], *, eligible_lids: set[int] | None = None) -> None:
        self.messages = messages
        self.self_nickname = "我的昵称"
        self.eligible_lids = eligible_lids if eligible_lids is not None else {int(m["local_id"]) for m in messages if m.get("is_outbound")}
        self._next_out_lid = max(int(m["local_id"]) for m in messages) + 1
        self.media_landed = False

    def resolve_contact_target(self, thread_id: str) -> dict[str, Any] | None:
        if thread_id == "999@chatroom":
            return {
                "wxid": thread_id,
                "is_group": True,
                "search_queries": ["测试项目群"],
                "expected_titles": ["测试项目群"],
            }
        return None

    def get_max_local_id(self, thread_id: str) -> int:
        _ = thread_id
        return max(int(m["local_id"]) for m in self.messages)

    def _find_msg(self, msg_uid: str = "", svr_id: str = "") -> dict[str, Any] | None:
        for m in self.messages:
            if (msg_uid and m.get("msg_uid") == msg_uid) or (svr_id and str(m.get("svr_id")) == str(svr_id)):
                return dict(m)
        return None

    def inspect_target_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        max_offset: int = 25,
    ) -> dict[str, Any] | None:
        _ = thread_id
        hit = self._find_msg(msg_uid=msg_uid, svr_id=svr_id)
        if hit is None:
            return None
        hit["total_offset"] = min(int(hit["total_offset"]), max_offset)
        hit["side_offset"] = min(int(hit["side_offset"]), max_offset)
        return hit

    def inspect_revocable_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        now_ts: float | int | None = None,
        max_offset: int = 25,
    ) -> dict[str, Any] | None:
        _ = (thread_id, now_ts)
        hit = self._find_msg(msg_uid=msg_uid, svr_id=svr_id)
        if hit is None:
            return None
        lid = int(hit["local_id"])
        out = dict(hit)
        out["eligible"] = lid in self.eligible_lids
        out["reason"] = "" if out["eligible"] else "expired"
        out["total_offset"] = min(int(hit["total_offset"]), max_offset)
        out["outbound_offset"] = min(int(hit.get("outbound_offset", hit["side_offset"])), max_offset)
        out["side_offset"] = out["outbound_offset"]
        return out

    def list_recent_messages_window(
        self,
        thread_id: str,
        *,
        min_local_id: int,
        context_before: int = 4,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        _ = thread_id
        lo = max(1, min_local_id - context_before)
        out = [dict(m) for m in self.messages if int(m["local_id"]) >= lo]
        return out[: context_before + limit]

    async def wait_for_outbound_message(self, thread_id: str, after_local_id: int, timeout: float = 8.0) -> dict[str, Any]:
        _ = (after_local_id, timeout)
        lid = self._next_out_lid
        self._next_out_lid += 1
        return {"local_id": lid, "svr_id": str(9000 + lid), "msg_uid": f"{thread_id}:{lid}"}

    async def wait_for_revoke_confirm(self, thread_id: str, target_local_id: int, after_local_id: int, **kw: Any) -> dict[str, Any]:
        _ = (thread_id, after_local_id, kw)
        return {"confirmed": True, "local_id": target_local_id, "svr_id": str(8000 + target_local_id)}

    async def wait_for_media_landing(self, thread_id: str, *, msg_uid: str = "", svr_id: str = "", timeout: float = 0.0, **kw: Any) -> dict[str, Any] | None:
        _ = (thread_id, msg_uid, svr_id, timeout, kw)
        if not self.media_landed:
            return None
        return {"size": 4096, "quality": "original", "is_original": True, "msg_uid": msg_uid}

    async def wait_for_pat_confirm(self, thread_id: str, after_local_id: int, *, timeout: float = 4.0) -> dict[str, Any]:
        _ = (thread_id, after_local_id, timeout)
        return {"confirmed": True, "local_id": 999, "svr_id": "9999", "text": "我 拍了拍 爱丽丝"}


def _build_32_chat_messages() -> list[dict[str, Any]]:
    total = 32
    msgs: list[dict[str, Any]] = []
    for lid in range(1, total + 1):
        total_off = total - lid
        if lid == 5:
            msgs.append(
                {
                    "local_id": 5,
                    "svr_id": "8005",
                    "msg_uid": "999@chatroom:5",
                    "msg_type": "file",
                    "is_outbound": False,
                    "sender_name": "鲍勃",
                    "text": "季度数据归档.zip",
                    "filename": "季度数据归档.zip",
                    "side_offset": 24,
                    "total_offset": total_off,
                }
            )
        elif lid == 6:
            # Self-sent text followed by 26 incoming messages -> outbound_offset=0, total_offset=26!
            msgs.append(
                {
                    "local_id": 6,
                    "svr_id": "8006",
                    "msg_uid": "999@chatroom:6",
                    "msg_type": "text",
                    "is_outbound": True,
                    "sender_name": "我的昵称",
                    "sender_aliases": ["我的昵称"],
                    "text": "发错群的草稿文本",
                    "filename": "",
                    "outbound_offset": 0,
                    "side_offset": 0,
                    "total_offset": total_off,
                }
            )
        elif lid == 7:
            msgs.append(
                {
                    "local_id": 7,
                    "svr_id": "8007",
                    "msg_uid": "999@chatroom:7",
                    "msg_type": "text",
                    "is_outbound": False,
                    "sender_name": "爱丽丝",
                    "text": "请确认周五上线窗口",
                    "filename": "",
                    "side_offset": 23,
                    "total_offset": total_off,
                }
            )
        elif lid == 8:
            msgs.append(
                {
                    "local_id": 8,
                    "svr_id": "8008",
                    "msg_uid": "999@chatroom:8",
                    "msg_type": "text",
                    "is_outbound": False,
                    "sender_name": "爱丽丝",
                    "text": "收到请拍一拍我",
                    "filename": "",
                    "side_offset": 22,
                    "total_offset": total_off,
                }
            )
        else:
            msgs.append(
                {
                    "local_id": lid,
                    "svr_id": str(8000 + lid),
                    "msg_uid": f"999@chatroom:{lid}",
                    "msg_type": "text",
                    "is_outbound": False,
                    "sender_name": "群友甲" if lid % 2 == 0 else "群友乙",
                    "text": f"讨论消息-{lid}",
                    "filename": "",
                    "side_offset": total_off,
                    "total_offset": total_off,
                }
            )
    return msgs


async def test_native_quote_scrolls_up_without_bare_escape_and_restores_bottom() -> None:
    from wechat_box.ui.queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    msgs = _build_32_chat_messages()
    harness = _SlidingChatHarness(msgs)
    watcher = _HarnessWatcher(msgs)
    ui = UIQueue(
        atspi=_HarnessAtspi(harness),
        x11=_HarnessX11(harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )

    # Reply to local_id=7 (total_offset=25): scrolls up, attaches quote chip, 0 bare Escape, sends native quote, restores bottom!
    res = await ui.send_text(
        "999@chatroom",
        "确认周五晚十点发布",
        quote_prefix="「爱丽丝：请确认周五上线窗口」\n- - - - -\n",
        reply_msg_uid="999@chatroom:7",
    )
    assert res["ok"] is True
    assert res["native_quote"] is True
    assert harness.wheel_up_clicks > 0
    assert harness.escape_presses == 0
    assert harness.sent_texts == [("确认周五晚十点发布", 7)]
    assert harness.view_start == harness.max_start

    # Stagnation fallback: min_loaded_index=12 so local_id=2 cannot be reached -> degrades to quote_prefix & restores bottom!
    stagnant_harness = _SlidingChatHarness(msgs, min_loaded_index=12)
    ui_stag = UIQueue(
        atspi=_HarnessAtspi(stagnant_harness),
        x11=_HarnessX11(stagnant_harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )
    res_fb = await ui_stag.send_text(
        "999@chatroom",
        "补充说明",
        quote_prefix="「群友甲：讨论消息-2」\n- - - - -\n",
        reply_msg_uid="999@chatroom:2",
    )
    assert res_fb["native_quote"] is False
    assert stagnant_harness.sent_texts == [("「群友甲：讨论消息-2」\n- - - - -\n补充说明", None)]
    assert stagnant_harness.view_start == stagnant_harness.max_start


async def test_revoke_message_scrolls_up_on_group_flood_and_restores_bottom_on_error() -> None:
    import pytest

    from wechat_box.ui.queue import UIQueue, UIQueueError
    from wechat_box.x11_input import JitterConfig

    msgs = _build_32_chat_messages()
    # 1. Success: local_id=6 has outbound_offset=0, total_offset=26 -> scrolls up, revokes, restores bottom!
    harness = _SlidingChatHarness(msgs)
    watcher = _HarnessWatcher(msgs)
    ui = UIQueue(
        atspi=_HarnessAtspi(harness),
        x11=_HarnessX11(harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )
    rev_res = await ui.revoke_message("999@chatroom", msg_uid="999@chatroom:6")
    assert rev_res["ok"] is True
    assert rev_res["revoked"] is True
    assert harness.revoked_lids == [6]
    assert harness.view_start == harness.max_start

    # 2. Error path (`revoke` item missing in context menu -> recall_window_expired): dismisses menu AND restores bottom!
    exp_harness = _SlidingChatHarness(msgs, revoke_menu_enabled=False)
    ui_exp = UIQueue(
        atspi=_HarnessAtspi(exp_harness),
        x11=_HarnessX11(exp_harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )
    with pytest.raises(UIQueueError) as exc_info:
        await ui_exp.revoke_message("999@chatroom", msg_uid="999@chatroom:6")
    assert exc_info.value.code == "recall_window_expired"
    assert exp_harness.stage == "chat"
    assert exp_harness.view_start == exp_harness.max_start

    # 3. Homogeneous ambiguous stickers (`require_unambiguous=True`): refuses blind recall & restores bottom!
    homo_msgs = [
        {
            "local_id": lid,
            "svr_id": str(7000 + lid),
            "msg_uid": f"999@chatroom:{lid}",
            "msg_type": "sticker",
            "is_outbound": True,
            "sender_name": "我的昵称",
            "sender_aliases": ["我的昵称"],
            "text": "[动画表情]",
            "filename": "",
            "outbound_offset": 24 - lid,
            "side_offset": 24 - lid,
            "total_offset": 24 - lid,
        }
        for lid in range(1, 25)
    ]
    homo_harness = _SlidingChatHarness(homo_msgs)
    homo_watcher = _HarnessWatcher(homo_msgs)
    ui_homo = UIQueue(
        atspi=_HarnessAtspi(homo_harness),
        x11=_HarnessX11(homo_harness),
        watcher=homo_watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )
    with pytest.raises(UIQueueError) as homo_exc:
        await ui_homo.revoke_message("999@chatroom", msg_uid="999@chatroom:6")
    assert homo_exc.value.code == "revoke_ui_failed"
    assert homo_harness.revoked_lids == []
    assert homo_harness.view_start == homo_harness.max_start


async def test_trigger_media_download_and_pat_scroll_up_nudge_top_clip_and_restore_bottom() -> None:
    import pytest

    from wechat_box.ui.queue import UIQueue, UIQueueError
    from wechat_box.x11_input import JitterConfig

    msgs = _build_32_chat_messages()
    # 1. Media download on local_id=5 (total_offset=27) with top-edge clipping requiring clicks=2 micro-nudge!
    dl_harness = _SlidingChatHarness(msgs, clip_top_lid=5)
    watcher = _HarnessWatcher(msgs)
    ui = UIQueue(
        atspi=_HarnessAtspi(dl_harness),
        x11=_HarnessX11(dl_harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )
    trig = await ui.trigger_media_download("999@chatroom", msg_uid="999@chatroom:5")
    assert trig["ok"] is True
    assert trig["triggered"] is True
    assert trig["button_clicked"] is True
    assert dl_harness._clip_nudged is True
    assert dl_harness.downloaded_lids == [5]
    assert dl_harness.view_start == dl_harness.max_start

    # 2. Exceeding history_max_offset or hitting top stagnation raises media_out_of_view (422) and restores bottom!
    stag_dl = _SlidingChatHarness(msgs, min_loaded_index=12)
    ui_stag_dl = UIQueue(
        atspi=_HarnessAtspi(stag_dl),
        x11=_HarnessX11(stag_dl),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
        history_max_offset=40,
    )
    with pytest.raises(UIQueueError) as dl_exc:
        await ui_stag_dl.trigger_media_download("999@chatroom", msg_uid="999@chatroom:5")
    assert dl_exc.value.code == "media_out_of_view"
    assert stag_dl.view_start == stag_dl.max_start

    ui_capped = UIQueue(
        atspi=_HarnessAtspi(dl_harness),
        x11=_HarnessX11(dl_harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
        history_max_offset=20,
    )
    with pytest.raises(UIQueueError) as cap_exc:
        await ui_capped.trigger_media_download("999@chatroom", msg_uid="999@chatroom:5")
    assert cap_exc.value.code == "media_out_of_view"

    # 3. Pat on local_id=8 (total_offset=24): scrolls up, right-clicks avatar -> "拍一拍", restores bottom!
    pat_harness = _SlidingChatHarness(msgs)
    ui_pat = UIQueue(
        atspi=_HarnessAtspi(pat_harness),
        x11=_HarnessX11(pat_harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )
    pat_res = await ui_pat.pat_message("999@chatroom", msg_uid="999@chatroom:8")
    assert pat_res["ok"] is True
    assert pat_res["patted"] is True
    assert pat_harness.patted_lids == [8]
    assert pat_harness.view_start == pat_harness.max_start


# ---------------------------------------------------------------------------
# Task 3: End-to-End WeChatdServer + WeChatdClient + BridgeCore Integration
# ---------------------------------------------------------------------------


async def test_e2e_bridge_media_fetch_callback_and_compound_replace_text_over_http(tmp_path: Path) -> None:
    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import MEDIA_FETCH_CALLBACK_PREFIX, BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.server import WeChatdServer
    from wechat_box.ui.queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    landed_zip = tmp_path / "季度数据归档.zip"
    zip_payload = b"PK\x03\x04quarterly-archive-payload-2027"

    msgs = _build_32_chat_messages()
    # Prepend an ancient beyond-budget message with chronological local_id=0 and total_offset=95
    msgs.insert(
        0,
        {
            "local_id": 0,
            "svr_id": "8000",
            "msg_uid": "999@chatroom:0",
            "msg_type": "file",
            "is_outbound": False,
            "sender_name": "远古群友",
            "text": "去年归档.tar.gz",
            "filename": "去年归档.tar.gz",
            "side_offset": 90,
            "total_offset": 95,
        },
    )

    harness = _SlidingChatHarness(msgs)
    watcher = _HarnessWatcher(msgs)

    async def _wait_for_media_landing_on_click(
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        timeout: float = 0.0,
        **kw: Any,
    ) -> dict[str, Any] | None:
        _ = (thread_id, svr_id, kw)
        if msg_uid == "999@chatroom:5" and (5 in harness.downloaded_lids or landed_zip.is_file()):
            if not landed_zip.is_file():
                landed_zip.write_bytes(zip_payload)
            return {
                "path": landed_zip,
                "filename": "季度数据归档.zip",
                "mime": "application/zip",
                "size": len(zip_payload),
                "declared_size": len(zip_payload),
                "quality": "original",
                "is_original": True,
                "is_dat": False,
                "msg_uid": "999@chatroom:5",
            }
        if timeout > 0:
            return None
        return None

    def _resolve_media_from_disk(msg_uid: str, *, tier: str = "full") -> dict[str, Any] | None:
        _ = tier
        if msg_uid == "999@chatroom:5" and landed_zip.is_file():
            return {
                "path": landed_zip,
                "filename": "季度数据归档.zip",
                "mime": "application/zip",
                "size": len(zip_payload),
                "is_dat": False,
            }
        return None

    watcher.wait_for_media_landing = _wait_for_media_landing_on_click  # type: ignore[method-assign]
    watcher.resolve_media = _resolve_media_from_disk  # type: ignore[attr-defined]

    atspi = _HarnessAtspi(harness)
    ui = UIQueue(
        atspi=atspi,
        x11=_HarnessX11(harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
        history_max_offset=80,
        history_max_scroll_steps=8,
    )
    server = WeChatdServer(
        token="e2e-scroll-token",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    sent_files: list[dict[str, Any]] = []
    edited_msgs: list[dict[str, Any]] = []
    deleted_msgs: list[tuple[int, list[int]]] = []

    class _FakeBot:
        async def edit_message(self, chat_id: int, msg_id: int, text: str, **kw: Any) -> Any:
            edited_msgs.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kw})
            return type("_Msg", (), {"id": msg_id})()

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            data = file.read() if hasattr(file, "read") else Path(file).read_bytes()
            sent_files.append({"chat_id": chat_id, "data": data, **kw})
            return type("_Msg", (), {"id": 777})()

        async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
            deleted_msgs.append((chat_id, list(msg_ids)))

    try:
        async with WeChatdClient(
            base_url=f"http://127.0.0.1:{server.bound_port}",
            token="e2e-scroll-token",
        ) as client:
            cfg = BridgeConfig(
                tg_api_id=None,
                tg_api_hash="",
                tg_bot_token="123456:ABCDEF",
                tg_transport="bot_api",
                bridge_mode="topics",
                wechatd_url=f"http://127.0.0.1:{server.bound_port}",
                wechatd_token="e2e-scroll-token",
                data_dir=tmp_path / "bridge_data",
                album_window_sec=0.0,
            )
            store = Store(cfg.resolved_db_path)
            store.owner = 42
            tg_chat = -100555666777
            store.forum_chat = tg_chat
            store.link_topic("999@chatroom", tg_chat, 11, "测试项目群")
            store.map_message(tg_chat, "bot", 501, "999@chatroom", "999@chatroom:5", "8005")
            store.map_message(tg_chat, "bot", 502, "999@chatroom", "999@chatroom:0", "8000")

            core = BridgeCore(cfg, store, client, _FakeBot(), None)
            core._remember_unlanded_media(
                tg_chat,
                501,
                msg_type="file",
                filename="季度数据归档.zip",
                base_text="📎 <b>鲍勃</b> 发送了未落地大文件：<code>季度数据归档.zip</code>",
                has_media=False,
            )
            core._remember_unlanded_media(
                tg_chat,
                502,
                msg_type="file",
                filename="去年归档.tar.gz",
                base_text="📎 <b>远古群友</b> 发送了未落地大文件：<code>去年归档.tar.gz</code>",
                has_media=False,
            )

            # A. Beyond history_max_offset (total_offset=95 > 80) -> 422 media_out_of_view with 0 scroll clicks!
            cb_far = await core.handle_media_fetch_callback(
                f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
                sender_id=42,
                chat_id=tg_chat,
                msg_id=502,
            )
            assert cb_far["status"] == "error"
            assert cb_far["error"] == "media_out_of_view"
            assert harness.wheel_up_clicks == 0

            # B. Scrolled-out unlanded file (local_id=5, total_offset=27) -> scrolls up, clicks 下载,
            # restores Messages viewport to bottom, streams file back to Telegram, and deletes placeholder!
            cb_ok = await core.handle_media_fetch_callback(
                f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
                sender_id=42,
                chat_id=tg_chat,
                msg_id=501,
            )
            assert cb_ok["status"] == "delivered"
            assert len(sent_files) == 1
            assert sent_files[0]["data"] == zip_payload
            assert (tg_chat, [501]) in deleted_msgs
            assert harness.downloaded_lids == [5]
            assert harness.view_start == harness.max_start

            # C. Compound `/v1/replace_text` where BOTH revoked message (local_id=6, total_offset=26)
            # AND quoted target (local_id=7, total_offset=25) require independent upward scrolls & bottom restores!
            harness.escape_presses = 0
            rep_res = await client.replace_text(
                "999@chatroom",
                "修正后的周五晚十点上线通知",
                msg_uid="999@chatroom:6",
                quote_prefix="「爱丽丝：请确认周五上线窗口」\n- - - - -\n",
                reply_msg_uid="999@chatroom:7",
            )
            assert rep_res["ok"] is True
            assert rep_res["replaced"] is True
            assert rep_res["native_quote"] is True
            assert harness.revoked_lids == [6]
            assert harness.escape_presses == 0
            assert harness.sent_texts == [("修正后的周五晚十点上线通知", 7)]
            assert harness.view_start == harness.max_start

            # D. Passive inbound hooks (`recover_channels_decode_key` & `hydrate_chat_history_media`)
            # keep fast single-screen skip (0 wheel clicks) when total_offset > 15 (Spec §2 Non-Goals).
            before_up = harness.wheel_up_clicks
            ch_key = await ui.recover_channels_decode_key(
                "999@chatroom",
                msg_uid="999@chatroom:7",
                scan_fn=lambda **_kw: "passive-scan-only",
            )
            assert ch_key == "passive-scan-only"
            hyd = await ui.hydrate_chat_history_media(
                "999@chatroom",
                msg_uid="999@chatroom:7",
                probe_fn=lambda: None,
            )
            assert hyd is None
            assert harness.wheel_up_clicks == before_up
            store.close()
    finally:
        await server.stop()


# ---------------------------------------------------------------------------
# Final Review Fixes: RED -> GREEN reproduction tests for all 5 findings
# ---------------------------------------------------------------------------


def test_review_fix_1_system_rows_do_not_undercount_offsets_or_truncate_window_tail(tmp_path: Path) -> None:
    watcher, pool, now_ts = _setup_watcher_with_messages(tmp_path, total_messages=2)
    try:
        t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
        m0 = tmp_path / "wxid_me_scroll" / "db_storage" / "message" / "message_0.db"
        conn = sqlite3.connect(str(m0))
        # local_id=3: self-sent image (type=3) within 2-min recall window
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (3, 6003, 3, ?, 1, ?, NULL)',
            (now_ts - 25, "<msg><img length=\"102400\" md5=\"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\" /></msg>"),
        )
        # local_id=4..38: 35 system/pat/recall rows (10000 and 10002)
        for lid in range(4, 39):
            sys_type = 10000 if lid % 2 == 0 else 10002
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (?, ?, ?, ?, 0, ?, NULL)',
                (lid, 6000 + lid, sys_type, now_ts - 20, "系统提示"),
            )
        # local_id=39..67: 29 incoming text rows + local_id=68: brand-new self-sent image at bottom (total 30 non-system rows after lid=3)
        for lid in range(39, 68):
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (?, ?, 1, ?, 0, ?, NULL)',
                (lid, 6000 + lid, now_ts - 10, f"普通消息-{lid}"),
            )
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (68, 6068, 3, ?, 1, ?, NULL)',
            (now_ts - 2, "<msg><img length=\"204800\" md5=\"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\" /></msg>"),
        )
        conn.commit()
        conn.close()

        rev = watcher.inspect_revocable_message(
            "wxid_alice",
            msg_uid="wxid_alice:3",
            now_ts=now_ts,
            max_offset=40,
        )
        assert rev is not None
        assert rev["total_offset"] == 30
        assert rev["outbound_offset"] == 1

        win = watcher.list_recent_messages_window(
            "wxid_alice",
            min_local_id=3,
            context_before=2,
            limit=35,
        )
        win_lids = [int(m["local_id"]) for m in win]
        assert 3 in win_lids
        assert 68 in win_lids
        assert win_lids[-1] == 68
    finally:
        pool.close()


def test_review_fix_2_real_wcdb_synthetic_media_filenames_and_voice_row_matching(tmp_path: Path) -> None:
    from wechat_box.ui.locators_chat import _target_has_distinctive_text

    watcher, pool, now_ts = _setup_watcher_with_messages(tmp_path, total_messages=2)
    try:
        t_alice = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
        m0 = tmp_path / "wxid_me_scroll" / "db_storage" / "message" / "message_0.db"
        conn = sqlite3.connect(str(m0))
        # local_id=3: incoming image (parse_wcdb_message synthesizes filename "<md5>.jpg")
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (3, 7003, 3, ?, 0, ?, NULL)',
            (now_ts - 40, "<msg><img length=\"81920\" md5=\"11223344556677889900aabbccddeeff\" /></msg>"),
        )
        # local_id=4: incoming voice (type=34, parse_wcdb_message synthesizes filename "voice_7004.silk")
        conn.execute(
            f'INSERT INTO "{t_alice}" VALUES (4, 7004, 34, ?, 0, ?, NULL)',
            (now_ts - 35, "<msg><voicemsg voicelength=\"5000\" /></msg>"),
        )
        for lid in range(5, 28):
            conn.execute(
                f'INSERT INTO "{t_alice}" VALUES (?, ?, 1, ?, 0, ?, NULL)',
                (lid, 7000 + lid, now_ts - 15, f"后续文本-{lid}"),
            )
        conn.commit()
        conn.close()

        img_meta = watcher.inspect_target_message("wxid_alice", msg_uid="wxid_alice:3", max_offset=40)
        voice_meta = watcher.inspect_target_message("wxid_alice", msg_uid="wxid_alice:4", max_offset=40)
        assert img_meta is not None and img_meta["filename"].endswith(".jpg")
        assert voice_meta is not None and voice_meta["filename"].endswith(".silk")

        # Synthetic filenames for image/voice MUST NOT count as distinctive UI text!
        assert _target_has_distinctive_text(img_meta) is False
        assert _target_has_distinctive_text(voice_meta) is False

        # Pass-0 generic-media guard blocks real WCDB image when total_offset > len(rows) + 2
        bottom_rows = [
            _make_row("爱丽丝备注 [图片]", 200),
            _make_row("爱丽丝备注 [图片]", 270),
            _make_row("爱丽丝备注 [图片]", 340),
        ]
        fake_tail_win = [
            img_meta,
            {"local_id": 25, "msg_type": "unknown", "is_outbound": False, "sender_name": "Bob", "text": "", "filename": ""},
            {"local_id": 26, "msg_type": "unknown", "is_outbound": False, "sender_name": "Bob", "text": "", "filename": ""},
            {"local_id": 27, "msg_type": "unknown", "is_outbound": False, "sender_name": "Bob", "text": "", "filename": ""},
        ]
        assert (
            find_visible_chat_row_for_targets(
                bottom_rows,
                [img_meta],
                self_nickname="我的昵称",
                at_bottom=True,
                window_messages=fake_tail_win,
            )
            is None
        )

        # Voice rows match `[语音]` / `Voice` tokens when scrolled into view!
        scrolled_voice_rows = [
            _make_row("爱丽丝备注 [图片]", 200),
            _make_row("爱丽丝备注 [语音] 5\"", 270),
            _make_row("爱丽丝备注 后续文本-5", 340),
        ]
        win_full = watcher.list_recent_messages_window("wxid_alice", min_local_id=3, context_before=1, limit=40)
        voice_hit = find_visible_chat_row_for_targets(
            scrolled_voice_rows,
            [voice_meta],
            self_nickname="我的昵称",
            at_bottom=False,
            window_messages=win_full,
        )
        assert voice_hit is not None
        assert voice_hit[0] is scrolled_voice_rows[1]
    finally:
        pool.close()


async def test_review_fix_3_pat_tall_row_top_aligned_avatar_and_top_clip_nudge() -> None:
    from wechat_box.ui.queue import UIQueue
    from wechat_box.x11_input import JitterConfig

    msgs = _build_32_chat_messages()
    # Turn local_id=8 (total_offset=24) into a 190px tall image row
    msgs[7] = {
        "local_id": 8,
        "svr_id": "8008",
        "msg_uid": "999@chatroom:8",
        "msg_type": "image",
        "is_outbound": False,
        "sender_name": "爱丽丝",
        "text": "[图片]",
        "filename": "8008.jpg",
        "side_offset": 22,
        "total_offset": 24,
    }

    class _TallAvatarHarness(_SlidingChatHarness):
        def build_root(self) -> AtspiNode:
            self._row_bounds_by_lid.clear()
            self._avatar_bounds_by_lid.clear()
            slice_msgs = self.messages[self.view_start : self.view_start + self.visible_count]
            row_nodes: list[AtspiNode] = []
            extra_children: list[AtspiNode] = []
            y = 112
            for idx, m in enumerate(slice_msgs):
                lid = int(m["local_id"])
                h = 190 if lid == 8 else 62
                if idx == 0 and self.clip_top_lid == lid and not self._clip_nudged:
                    # Top-clipped 190px image row at y=60: vis_h = 250 - 96 = 154 >= 44,
                    # YET its top-aligned 36x36 avatar at y=68..104 is clipped above VIEWPORT_TOP=96!
                    row_y = 60
                    y = 256
                else:
                    row_y = y
                    y += h + 6
                bounds = (310, row_y, 940, h)
                self._row_bounds_by_lid[lid] = bounds
                row_nodes.append(
                    AtspiNode(
                        role="list item",
                        name=self._row_text(m),
                        text=self._row_text(m),
                        bounds=bounds,
                    )
                )
                # Real WeChat 4.x avatar sits near the TOP of the 190px row (row_y + 8), NOT at row center (row_y + 95)!
                av_y = row_y + 8
                if av_y >= self.VIEWPORT_TOP:
                    av_x = 1205 if m.get("is_outbound") else 332
                    av_bounds = (av_x, av_y, 36, 36)
                    self._avatar_bounds_by_lid[lid] = av_bounds
                    extra_children.append(
                        AtspiNode(
                            role="image",
                            name=f"{m.get('sender_name') or '爱丽丝'} 头像",
                            bounds=av_bounds,
                        )
                    )
            saved_rows = dict(self._row_bounds_by_lid)
            saved_avatars = dict(self._avatar_bounds_by_lid)
            base_root = super().build_root()
            self._row_bounds_by_lid = saved_rows
            self._avatar_bounds_by_lid = saved_avatars
            # Replace list rows & avatar children with our tall top-aligned layout
            frame = base_root.children[0]
            new_frame_children = [
                c
                for c in frame.children
                if not (c.role == "image" and "头像" in c.name) and not (c.role == "list" and c.name == "消息")
            ]
            new_frame_children.insert(
                3,
                AtspiNode(
                    role="list",
                    name="消息",
                    bounds=(310, self.VIEWPORT_TOP, 950, self.VIEWPORT_BOTTOM - self.VIEWPORT_TOP),
                    children=row_nodes,
                ),
            )
            new_frame_children[4:4] = extra_children
            new_frame = AtspiNode(
                role=frame.role,
                name=frame.name,
                bounds=frame.bounds,
                states=frame.states,
                children=new_frame_children,
            )
            return AtspiNode(
                role="application",
                name="wechat",
                bounds=(0, 0, 1280, 800),
                children=[new_frame, *base_root.children[1:]],
            )

    # Set visible_count=8 and view_start=24; after 4 steps of 4 rows -> view_start=8 (`lid=9..16`),
    # wait: to make lid=8 land at idx==0 (`view_start=7`), use 31 messages (`max_start=23`, 4 steps * 4 = 16 -> `23 - 16 = 7` = index of lid=8)!
    msgs_31 = msgs[:31]
    for m in msgs_31:
        m["total_offset"] = 31 - int(m["local_id"])
    tall_harness = _TallAvatarHarness(msgs_31, clip_top_lid=8)
    watcher = _HarnessWatcher(msgs_31)
    ui = UIQueue(
        atspi=_HarnessAtspi(tall_harness),
        x11=_HarnessX11(tall_harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
    )
    pat_res = await ui.pat_message("999@chatroom", msg_uid="999@chatroom:8")
    assert pat_res["ok"] is True
    assert pat_res["patted"] is True
    assert tall_harness._clip_nudged is True
    assert tall_harness.patted_lids == [8]
    assert tall_harness.view_start == tall_harness.max_start


def test_review_fix_4_missing_window_messages_refuses_scrolled_generic_media_and_ties() -> None:
    generic_sticker = {
        "local_id": 5,
        "msg_uid": "wxid_alice:5",
        "msg_type": "sticker",
        "is_outbound": True,
        "sender_name": "我的昵称",
        "text": "[动画表情]",
        "filename": "5.gif",
        "side_offset": 8,
        "total_offset": 18,
    }
    single_newer_sticker_row = [_make_row("我的昵称 [动画表情]", 240)]

    # Without window_messages, scrolled pass (`at_bottom=False`) MUST NOT match a single newer generic sticker!
    assert (
        find_visible_chat_row_for_targets(
            single_newer_sticker_row,
            [generic_sticker],
            self_nickname="我的昵称",
            at_bottom=False,
            window_messages=None,
        )
        is None
    )

    # `match_multiselect_checkboxes(..., window_messages=None, require_unambiguous=True)` MUST drop tied rows!
    two_tied_rows = [
        _make_row("我的昵称 [动画表情]", 200),
        _make_row("我的昵称 [动画表情]", 280),
    ]
    assert (
        match_multiselect_checkboxes(
            two_tied_rows,
            [generic_sticker],
            self_nickname="我的昵称",
            window_messages=None,
            require_unambiguous=True,
        )
        == {}
    )


async def test_review_fix_5_history_max_offset_le_15_disables_upward_scrolling() -> None:
    import pytest

    from wechat_box.ui.queue import UIQueue, UIQueueError
    from wechat_box.x11_input import JitterConfig

    msgs = _build_32_chat_messages()
    # Target local_id=20 has total_offset = 12 (<= 15), but sits above the 8-row bottom viewport (`25..32`)
    harness = _SlidingChatHarness(msgs)
    watcher = _HarnessWatcher(msgs)
    ui_single = UIQueue(
        atspi=_HarnessAtspi(harness),
        x11=_HarnessX11(harness),
        watcher=watcher,
        jitter=JitterConfig(min_ms=0.0, max_ms=0.0),
        switch_settle_sec=0.0,
        history_max_offset=15,
        history_max_scroll_steps=8,
    )
    res_q = await ui_single.send_text(
        "999@chatroom",
        "单屏模式不滚轮",
        quote_prefix="「群友甲：讨论消息-20」\n- - - - -\n",
        reply_msg_uid="999@chatroom:20",
    )
    assert res_q["native_quote"] is False
    assert harness.wheel_up_clicks == 0

    with pytest.raises(UIQueueError):
        await ui_single.trigger_media_download("999@chatroom", msg_uid="999@chatroom:20")
    assert harness.wheel_up_clicks == 0



