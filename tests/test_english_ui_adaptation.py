"""Regression tests for English WeChat Linux 4.x UI adaptation across search, filehelper, VoIP, payments, and pat."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from wechat_box.db_watcher import DBWatcher
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui.locators_chat import (
    detect_exit_confirm_dialog,
    detect_wechat_ui_english,
    find_payment_bubble,
    find_search_candidates,
    find_search_input,
    has_non_contact_search_only,
    inspect_payment_modal,
    is_non_contact_search_item,
)
from wechat_box.ui.locators_moments import find_chats_nav_button
from wechat_box.ui.locators_voip import inspect_voip_window
from wechat_box.ui.models import AtspiNode
from wechat_box.ui.queue import UIQueue
from wechat_box.x11_input import JitterConfig


def _init_contact_db(tmp_path: Path) -> tuple[SQLCipherPool, DBWatcher]:
    acct_dir = tmp_path / "xwechat_files" / "wxid_owner_1234"
    db_storage = acct_dir / "db_storage"
    (db_storage / "contact").mkdir(parents=True)
    contact_db = db_storage / "contact" / "contact.db"

    conn = sqlite3.connect(contact_db)
    conn.execute(
        "CREATE TABLE contact (username TEXT PRIMARY KEY, alias TEXT, nick_name TEXT, remark TEXT, verify_flag INTEGER, type INTEGER)"
    )
    conn.execute("INSERT INTO contact VALUES ('filehelper', '', '文件传输助手', '', 0, 3)")
    conn.execute("INSERT INTO contact VALUES ('weixin', '', '微信团队', '', 0, 3)")
    conn.execute("INSERT INTO contact VALUES ('wxid_alice', '', 'Alice', '', 0, 3)")
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_dir / "msg",
        media_wait_timeout=0.0,
    )
    return pool, watcher


def test_detect_wechat_ui_english_when_no_chat_open_and_mixed_internal_names() -> None:
    """English WeChat with no active chat and internal Chinese Qt accessibleNames must still detect English UI."""
    en_root = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 0, 0),
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 1322),
                states=frozenset({"enabled", "active", "showing", "visible"}),
                children=[
                    AtspiNode(role="push button", name="Minimize", bounds=(1160, 4, 28, 24)),
                    AtspiNode(role="push button", name="Maximize", bounds=(1192, 4, 28, 24)),
                    AtspiNode(role="push button", name="Close", bounds=(1224, 4, 28, 24)),
                    AtspiNode(
                        role="entry",
                        name="搜索",
                        text="Search",
                        bounds=(61, 38, 220, 32),
                        states=frozenset({"enabled", "editable", "showing", "visible"}),
                    ),
                    AtspiNode(
                        role="list",
                        name="会话",
                        bounds=(61, 81, 240, 1200),
                        children=[
                            AtspiNode(role="list item", name="宝子\n[Sticker]", bounds=(61, 81, 240, 64)),
                            AtspiNode(role="list item", name="Official Accounts\nnews", bounds=(61, 145, 240, 64)),
                            AtspiNode(role="list item", name="李鹏\nVoice Call", bounds=(61, 209, 240, 64)),
                            AtspiNode(role="list item", name="Weixin Team\nWelcome", bounds=(61, 600, 240, 64)),
                        ],
                    ),
                ],
            )
        ],
    )
    assert detect_wechat_ui_english(en_root) is True

    zh_root = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 0, 0),
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                states=frozenset({"enabled", "active", "showing", "visible"}),
                children=[
                    AtspiNode(role="push button", name="最小化", bounds=(1160, 4, 28, 24)),
                    AtspiNode(role="push button", name="关闭", bounds=(1224, 4, 28, 24)),
                    AtspiNode(
                        role="entry",
                        name="搜索",
                        text="",
                        bounds=(61, 38, 220, 32),
                        states=frozenset({"enabled", "editable", "showing", "visible"}),
                    ),
                    AtspiNode(
                        role="list",
                        name="会话",
                        bounds=(61, 81, 240, 700),
                        children=[
                            AtspiNode(role="list item", name="公众号\n推送", bounds=(61, 81, 240, 64)),
                            AtspiNode(role="list item", name="微信团队\n欢迎", bounds=(61, 145, 240, 64)),
                        ],
                    ),
                ],
            )
        ],
    )
    assert detect_wechat_ui_english(zh_root) is False


def test_english_search_filters_souyisou_extracts_qml_rows_and_ignores_search_browser_window() -> None:
    """English 'Search' / 'Weixin Search' rows must be excluded, QML child labels extracted, and popup browser ignored."""
    assert is_non_contact_search_item("Search 文件传输助手", "文件传输助手") is True
    assert is_non_contact_search_item("Search\n文件传输助手", "文件传输助手") is True
    assert is_non_contact_search_item("文件传输助手\nSearch Official Accounts, Mini Programs, Articles", "文件传输助手") is True
    assert is_non_contact_search_item("Weixin Search 文件传输助手", "文件传输助手") is True
    assert is_non_contact_search_item("File Transfer", "File Transfer") is False

    # Dropdown with ONLY English 'Search' section + query echo row must yield 0 candidates & non-contact-only=True
    only_web_root = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 0, 0),
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(
                        role="entry",
                        name="Search",
                        text="文件传输助手",
                        bounds=(61, 38, 220, 32),
                        states=frozenset({"visible", "editable", "focused"}),
                    ),
                    AtspiNode(
                        role="list",
                        name="Search Results",
                        bounds=(61, 70, 344, 220),
                        children=[
                            AtspiNode(role="label", name="Search", bounds=(61, 72, 344, 22)),
                            AtspiNode(
                                role="list item",
                                name="文件传输助手",
                                text="文件传输助手",
                                bounds=(61, 96, 344, 52),
                            ),
                        ],
                    ),
                ],
            )
        ],
    )
    assert find_search_candidates(only_web_root, search_term="文件传输助手") == []
    assert has_non_contact_search_only(only_web_root, search_term="文件传输助手") is True

    # QML unnamed list item wrapping child static 'File Transfer' under 'Features' must be found,
    # even when a stray '文件传输助手 - Search' browser frame is also open!
    qml_search_root = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 0, 0),
        children=[
            AtspiNode(
                role="frame",
                name="文件传输助手 - Search",
                bounds=(150, 160, 720, 680),
                children=[
                    AtspiNode(
                        role="entry",
                        name="Search",
                        text="文件传输助手",
                        bounds=(200, 210, 400, 36),
                        states=frozenset({"visible", "editable"}),
                    )
                ],
            ),
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(
                        role="entry",
                        name="Search",
                        text="File Transfer",
                        bounds=(61, 38, 220, 32),
                        states=frozenset({"visible", "editable", "focused"}),
                    ),
                    AtspiNode(
                        role="list",
                        name="",
                        bounds=(61, 70, 344, 220),
                        children=[
                            AtspiNode(role="label", name="Features", bounds=(61, 72, 344, 22)),
                            AtspiNode(
                                role="list item",
                                name="",
                                bounds=(61, 96, 344, 52),
                                children=[AtspiNode(role="static", name="File Transfer", bounds=(110, 110, 160, 24))],
                            ),
                        ],
                    ),
                ],
            ),
        ],
    )
    sb = find_search_input(qml_search_root)
    assert sb is not None
    assert sb.bounds == (61, 38, 220, 32)
    cands = find_search_candidates(qml_search_root, search_term="File Transfer")
    assert len(cands) == 1
    assert cands[0].display_text == "File Transfer"


async def test_filehelper_english_ui_no_active_chat_opens_file_transfer_and_never_opens_web_search(
    tmp_path: Path,
) -> None:
    """Reproduces Screenshot 1 & 2: no open chat, mixed internal names, English 'Search' row on Chinese query."""
    pool, watcher = _init_contact_db(tmp_path)
    try:
        # Also verify 'weixin' resolves 'Weixin Team'
        wx_target = watcher.resolve_contact_target("weixin")
        assert wx_target is not None
        assert "Weixin Team" in wx_target["expected_titles"]
        assert "Weixin Team" in wx_target.get("search_terms", [])

        state: dict[str, Any] = {
            "active_title": None,
            "search_open": False,
            "query": "",
            "clip": "",
            "web_search_tabs": [],
            "sent": False,
        }
        ops: list[tuple[str, Any]] = []

        def _build_root() -> AtspiNode:
            children: list[AtspiNode] = [
                AtspiNode(role="push button", name="Minimize", bounds=(1160, 4, 28, 24)),
                AtspiNode(role="push button", name="Close", bounds=(1224, 4, 28, 24)),
                AtspiNode(
                    role="entry",
                    name="搜索",
                    text=state["query"] or "Search",
                    bounds=(61, 38, 220, 32),
                    states=frozenset(
                        {"enabled", "editable", "showing", "visible", "focused"}
                        if state["search_open"]
                        else {"enabled", "editable", "showing", "visible"}
                    ),
                ),
                AtspiNode(
                    role="list",
                    name="会话",
                    bounds=(61, 81, 240, 1200),
                    children=[
                        AtspiNode(role="list item", name="宝子\n[Sticker]", bounds=(61, 81, 240, 64)),
                        AtspiNode(role="list item", name="Official Accounts\nnews", bounds=(61, 145, 240, 64)),
                        AtspiNode(role="list item", name="Weixin Team\nWelcome", bounds=(61, 400, 240, 64)),
                    ],
                ),
            ]
            if state["active_title"]:
                children.extend(
                    [
                        AtspiNode(role="label", name=state["active_title"], bounds=(317, 47, 160, 22)),
                        AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
                        AtspiNode(
                            role="text",
                            name="Input",
                            bounds=(320, 660, 920, 70),
                            states=frozenset({"enabled", "editable", "showing", "visible"}),
                        ),
                        AtspiNode(role="push button", name="Send(S)", bounds=(1150, 740, 80, 34)),
                    ]
                )
            if state["search_open"] and state["query"]:
                q = state["query"]
                rows: list[AtspiNode] = []
                if q.lower() in {"file transfer", "fi"}:
                    rows.extend(
                        [
                            AtspiNode(role="label", name="Features", bounds=(61, 72, 344, 22)),
                            AtspiNode(
                                role="list item",
                                name="",
                                bounds=(61, 96, 344, 52),
                                children=[AtspiNode(role="static", name="File Transfer", bounds=(110, 110, 160, 24))],
                            ),
                        ]
                    )
                web_y = 176 if rows else 96
                rows.extend(
                    [
                        AtspiNode(role="label", name="Search", bounds=(61, web_y - 24, 344, 22)),
                        AtspiNode(
                            role="list item",
                            name=f"Search {q}",
                            text=f"Search {q}",
                            bounds=(61, web_y, 344, 52),
                        ),
                    ]
                )
                children.append(AtspiNode(role="list", name="Search Results", bounds=(61, 70, 344, 260), children=rows))

            return AtspiNode(
                role="application",
                name="wechat",
                bounds=(0, 0, 0, 0),
                children=[AtspiNode(role="frame", name="微信", bounds=(0, 0, 1280, 800), children=children)],
            )

        class _FakeAtspi:
            def get_wechat_root(self) -> AtspiNode:
                return _build_root()

            def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
                return _build_root()

            def click_node(self, _node: AtspiNode) -> bool:
                return False

        class _SimX11:
            async def set_clipboard_text(self, text: str) -> None:
                state["clip"] = text
                ops.append(("clip", text))

            async def hotkey(self, *keys: str) -> None:
                combo = "+".join(k.lower() for k in keys)
                ops.append(("hotkey", combo))
                if combo == "ctrl+f":
                    state["search_open"] = True
                elif combo == "ctrl+v" and state["search_open"]:
                    state["query"] = state["clip"]

            async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
                _ = (button, clicks)
                ops.append(("click", (x, y)))
                if 61 <= x <= 281 and 38 <= y <= 70:
                    state["search_open"] = True
                    return
                if state["search_open"] and 61 <= x <= 405 and 96 <= y <= 148:
                    if state["query"].lower() == "file transfer":
                        state["active_title"] = "File Transfer"
                    else:
                        state["web_search_tabs"].append(state["query"])
                    state["search_open"] = False
                    state["query"] = ""

            async def key_press(self, key: str) -> None:
                ops.append(("key", key))
                if key == "Return":
                    if state["search_open"]:
                        if state["query"].lower() == "file transfer":
                            state["active_title"] = "File Transfer"
                        else:
                            state["web_search_tabs"].append(state["query"])
                        state["search_open"] = False
                        state["query"] = ""
                    elif state["active_title"] == "File Transfer":
                        state["sent"] = True
                elif key == "Escape":
                    state["search_open"] = False
                    state["query"] = ""

        async def _fake_wait_outbound(tid: str, _after_id: int, **_kw: Any) -> dict[str, Any] | None:
            if state["sent"] and tid == "filehelper":
                return {"local_id": 51, "svr_id": "550051", "msg_uid": "filehelper:51"}
            return None

        watcher.get_max_local_id = lambda _tid: 50  # type: ignore[method-assign]
        watcher.wait_for_outbound_message = _fake_wait_outbound  # type: ignore[method-assign]

        q = UIQueue(
            atspi=_FakeAtspi(),  # type: ignore[arg-type]
            x11=_SimX11(),  # type: ignore[arg-type]
            watcher=watcher,
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.02,
        )

        res = await q.send_text("filehelper", "hello")
        assert res["ok"] is True
        assert state["active_title"] == "File Transfer"
        assert state["web_search_tabs"] == []
        # Must search English 'File Transfer' first, never '文件传输助手'!
        assert ("clip", "File Transfer") in ops
        assert ("clip", "文件传输助手") not in ops
    finally:
        await watcher.stop()
        pool.close()


async def test_english_ui_search_never_presses_return_on_non_contact_only_dropdown(tmp_path: Path) -> None:
    """Even when a Chinese term is tried first and yields only an English 'Search' row, must skip without Return."""
    pool, watcher = _init_contact_db(tmp_path)
    try:
        state: dict[str, Any] = {
            "active_title": None,
            "search_open": False,
            "query": "",
            "clip": "",
            "web_search_tabs": [],
            "sent": False,
        }

        def _build_root() -> AtspiNode:
            # Deliberately minimal tree with no English workspace hints so '文件传输助手' is tried first
            children: list[AtspiNode] = [
                AtspiNode(
                    role="entry",
                    name="搜索",
                    text=state["query"],
                    bounds=(61, 38, 220, 32),
                    states=frozenset(
                        {"enabled", "editable", "showing", "visible", "focused"}
                        if state["search_open"]
                        else {"enabled", "editable", "showing", "visible"}
                    ),
                ),
            ]
            if state["active_title"]:
                children.extend(
                    [
                        AtspiNode(role="label", name=state["active_title"], bounds=(317, 47, 160, 22)),
                        AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
                        AtspiNode(
                            role="text",
                            name="Input",
                            bounds=(320, 660, 920, 70),
                            states=frozenset({"enabled", "editable", "showing", "visible"}),
                        ),
                    ]
                )
            if state["search_open"] and state["query"]:
                q = state["query"]
                rows: list[AtspiNode] = []
                if q.lower() == "file transfer":
                    rows.extend(
                        [
                            AtspiNode(role="label", name="Features", bounds=(61, 72, 344, 22)),
                            AtspiNode(role="list item", name="File Transfer", bounds=(61, 96, 344, 52)),
                        ]
                    )
                else:
                    rows.extend(
                        [
                            AtspiNode(role="label", name="Search", bounds=(61, 72, 344, 22)),
                            AtspiNode(role="list item", name=q, bounds=(61, 96, 344, 52)),
                        ]
                    )
                children.append(AtspiNode(role="list", name="Search Results", bounds=(61, 70, 344, 240), children=rows))

            return AtspiNode(
                role="application",
                name="wechat",
                bounds=(0, 0, 0, 0),
                children=[AtspiNode(role="frame", name="微信", bounds=(0, 0, 1280, 800), children=children)],
            )

        class _FakeAtspi:
            def get_wechat_root(self) -> AtspiNode:
                return _build_root()

            def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
                return _build_root()

            def click_node(self, _node: AtspiNode) -> bool:
                return False

        class _SimX11:
            async def set_clipboard_text(self, text: str) -> None:
                state["clip"] = text

            async def hotkey(self, *keys: str) -> None:
                combo = "+".join(k.lower() for k in keys)
                if combo == "ctrl+f":
                    state["search_open"] = True
                elif combo == "ctrl+v" and state["search_open"]:
                    state["query"] = state["clip"]

            async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
                _ = (button, clicks)
                if 61 <= x <= 281 and 38 <= y <= 70:
                    state["search_open"] = True
                    return
                if state["search_open"] and 61 <= x <= 405 and 96 <= y <= 148:
                    if state["query"].lower() == "file transfer":
                        state["active_title"] = "File Transfer"
                    else:
                        state["web_search_tabs"].append(state["query"])
                    state["search_open"] = False
                    state["query"] = ""

            async def key_press(self, key: str) -> None:
                if key == "Return":
                    if state["search_open"]:
                        state["web_search_tabs"].append(state["query"])
                        state["search_open"] = False
                    elif state["active_title"] == "File Transfer":
                        state["sent"] = True

        async def _fake_wait_outbound(tid: str, _after_id: int, **_kw: Any) -> dict[str, Any] | None:
            if state["sent"] and tid == "filehelper":
                return {"local_id": 61, "svr_id": "660061", "msg_uid": "filehelper:61"}
            return None

        watcher.get_max_local_id = lambda _tid: 60  # type: ignore[method-assign]
        watcher.wait_for_outbound_message = _fake_wait_outbound  # type: ignore[method-assign]

        q = UIQueue(
            atspi=_FakeAtspi(),  # type: ignore[arg-type]
            x11=_SimX11(),  # type: ignore[arg-type]
            watcher=watcher,
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.02,
        )

        res = await q.send_text("filehelper", "hi")
        assert res["ok"] is True
        assert state["active_title"] == "File Transfer"
        assert state["web_search_tabs"] == []
    finally:
        await watcher.stop()
        pool.close()


async def test_english_ui_hidden_dropdown_falls_back_to_return_on_english_term_first(tmp_path: Path) -> None:
    """When AT-SPI exposes zero dropdown items at all on English UI, blind Return must run on 'File Transfer' (not '檔案傳輸助手')."""
    pool, watcher = _init_contact_db(tmp_path)
    try:
        state: dict[str, Any] = {
            "active_title": None,
            "search_open": False,
            "query": "",
            "clip": "",
            "return_queries": [],
            "sent": False,
        }

        def _build_root() -> AtspiNode:
            children: list[AtspiNode] = [
                AtspiNode(
                    role="entry",
                    name="Search",
                    text=state["query"],
                    bounds=(61, 38, 220, 32),
                    states=frozenset({"enabled", "editable", "showing", "visible"}),
                ),
                AtspiNode(role="list", name="Chats", bounds=(61, 81, 240, 700)),
            ]
            if state["active_title"]:
                children.extend(
                    [
                        AtspiNode(role="label", name=state["active_title"], bounds=(317, 47, 160, 22)),
                        AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
                        AtspiNode(
                            role="text",
                            name="Input",
                            bounds=(320, 660, 920, 70),
                            states=frozenset({"enabled", "editable", "showing", "visible"}),
                        ),
                    ]
                )
            return AtspiNode(
                role="application",
                name="wechat",
                bounds=(0, 0, 0, 0),
                children=[AtspiNode(role="frame", name="Weixin", bounds=(0, 0, 1280, 800), children=children)],
            )

        class _HiddenDropdownAtspi:
            def get_wechat_root(self) -> AtspiNode:
                return _build_root()

            def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
                return _build_root()

            def click_node(self, _node: AtspiNode) -> bool:
                return False

        class _SimX11:
            async def set_clipboard_text(self, text: str) -> None:
                state["clip"] = text

            async def hotkey(self, *keys: str) -> None:
                combo = "+".join(k.lower() for k in keys)
                if combo == "ctrl+f":
                    state["search_open"] = True
                elif combo == "ctrl+v" and state["search_open"]:
                    state["query"] = state["clip"]

            async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
                _ = (button, clicks)
                if 61 <= x <= 281 and 38 <= y <= 70:
                    state["search_open"] = True

            async def key_press(self, key: str) -> None:
                if key == "Return":
                    if state["search_open"]:
                        state["return_queries"].append(state["query"])
                        if state["query"].lower() == "file transfer":
                            state["active_title"] = "File Transfer"
                        state["search_open"] = False
                        state["query"] = ""
                    elif state["active_title"] == "File Transfer":
                        state["sent"] = True

        async def _fake_wait_outbound(tid: str, _after_id: int, **_kw: Any) -> dict[str, Any] | None:
            if state["sent"] and tid == "filehelper":
                return {"local_id": 71, "svr_id": "770071", "msg_uid": "filehelper:71"}
            return None

        watcher.get_max_local_id = lambda _tid: 70  # type: ignore[method-assign]
        watcher.wait_for_outbound_message = _fake_wait_outbound  # type: ignore[method-assign]

        q = UIQueue(
            atspi=_HiddenDropdownAtspi(),  # type: ignore[arg-type]
            x11=_SimX11(),  # type: ignore[arg-type]
            watcher=watcher,
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.02,
        )

        res = await q.send_text("filehelper", "test")
        assert res["ok"] is True
        assert state["return_queries"] == ["File Transfer"]
    finally:
        await watcher.stop()
        pool.close()


def test_english_ui_locators_for_payments_voip_exit_and_moments() -> None:
    """Verify English UI locators across payments, VoIP peer extraction, exit dialog, and Moments nav."""
    # 1. Payment bubble + modals in English
    chat_root = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 578),
                children=[
                    AtspiNode(role="panel", name="Transfer\n¥100.00\nPending receipt", bounds=(360, 420, 240, 90)),
                    AtspiNode(role="panel", name="Weixin Red Packet\nBest wishes", bounds=(360, 520, 240, 90)),
                ],
            )
        ],
    )
    assert find_payment_bubble(chat_root, kind="transfer") is not None
    assert find_payment_bubble(chat_root, kind="red_packet") is not None

    done_modal = AtspiNode(
        role="dialog",
        name="Transfer",
        bounds=(400, 200, 320, 400),
        children=[AtspiNode(role="label", name="Already received", bounds=(440, 300, 200, 24))],
    )
    assert inspect_payment_modal(done_modal, kind="transfer")["state"] == "already_processed"

    mobile_modal = AtspiNode(
        role="dialog",
        name="Red Packet",
        bounds=(400, 200, 320, 400),
        children=[AtspiNode(role="label", name="Received a Red Packet. Please check on your phone.", bounds=(420, 300, 260, 40))],
    )
    assert inspect_payment_modal(mobile_modal, kind="red_packet")["state"] == "unsupported_on_desktop"

    # 2. Exit confirmation dialog in English ('Quit Weixin?')
    exit_dlg = AtspiNode(
        role="dialog",
        name="Weixin",
        bounds=(480, 320, 320, 160),
        children=[
            AtspiNode(role="label", name="Are you sure you want to quit Weixin?", bounds=(500, 350, 280, 24)),
            AtspiNode(role="push button", name="Cancel", bounds=(520, 420, 80, 32)),
        ],
    )
    assert detect_exit_confirm_dialog(exit_dlg) is True

    # 3. Incoming English call boilerplate must NOT be mis-extracted as peer_name
    voip_root = AtspiNode(
        role="frame",
        name="Voice Call",
        bounds=(900, 8, 360, 520),
        children=[
            AtspiNode(role="push button", name="Minimize", bounds=(1180, 12, 24, 24)),
            AtspiNode(role="push button", name="Decline", bounds=(950, 420, 56, 56)),
            AtspiNode(role="push button", name="Accept", bounds=(1150, 420, 56, 56)),
            AtspiNode(role="label", name="Voice Call", bounds=(1040, 320, 100, 24)),
            AtspiNode(role="label", name="Alice", bounds=(1040, 260, 80, 28)),
            AtspiNode(role="label", name="Incoming voice call", bounds=(1000, 290, 160, 24)),
        ],
    )
    snap = inspect_voip_window(voip_root)
    assert snap.state == "ringing_in"
    assert snap.media == "voice"
    assert snap.peer_name == "Alice"

    # 4. Moments nav restore button recognizes 'Weixin'
    nav_root = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 800),
        children=[AtspiNode(role="push button", name="Weixin", bounds=(12, 70, 36, 36))],
    )
    assert find_chats_nav_button(nav_root) is not None


async def test_english_pat_tickle_menu_and_wcdb_confirm(tmp_path: Path) -> None:
    """English WeChat labels 拍一拍 as 'Tickle' in context menu and 'tickled' in WCDB system text."""
    pool, watcher = _init_contact_db(tmp_path)
    try:
        # Set up a minimal message DB to verify query_pat_after & query_payment_claim_after in English
        msg_dir = pool.db_storage_dir / "message"
        msg_dir.mkdir(parents=True, exist_ok=True)
        msg_db = msg_dir / "message_0.db"
        import hashlib

        tname = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"
        conn = sqlite3.connect(msg_db)
        conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.execute("INSERT INTO Name2Id VALUES (1, 'wxid_alice')")
        conn.execute(
            f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, '
            f'create_time INTEGER, message_content TEXT, real_sender_id INTEGER, status INTEGER)'
        )
        conn.execute(
            f'INSERT INTO "{tname}" VALUES (10, 10010, 1, 1735000100, "hello", 1, 3)'
        )
        conn.execute(
            f'INSERT INTO "{tname}" VALUES (11, 10011, 10000, 1735000105, "You tickled Alice", 0, 3)'
        )
        conn.execute(
            f'INSERT INTO "{tname}" VALUES (12, 10012, 10000, 1735000110, "You received Alice\'s transfer", 0, 3)'
        )
        conn.execute(
            f'INSERT INTO "{tname}" VALUES (13, 10013, 10000, 1735000115, "You claimed Alice\'s Red Packet", 0, 3)'
        )
        conn.commit()
        conn.close()

        pat_hit = watcher._inspector.query_pat_after("wxid_alice", 10)
        assert pat_hit is not None
        assert "tickled" in pat_hit["text"].lower()

        tr_hit = watcher._inspector.query_payment_claim_after("wxid_alice", 11, kind="transfer")
        assert tr_hit is not None and tr_hit["confirmed"] is True

        rp_hit = watcher._inspector.query_payment_claim_after("wxid_alice", 12, kind="red_packet")
        assert rp_hit is not None and rp_hit["confirmed"] is True

        # Verify UIQueue.pat_message clicks 'Tickle' in English context menu
        state = {"menu_open": False, "tickled": False}

        def _build_root() -> AtspiNode:
            extra = (
                [
                    AtspiNode(
                        role="popup menu",
                        name="Menu",
                        bounds=(350, 420, 140, 100),
                        children=[AtspiNode(role="menu item", name="Tickle", bounds=(354, 428, 130, 30))],
                    )
                ]
                if state["menu_open"]
                else []
            )
            return AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(role="label", name="Alice", bounds=(317, 47, 120, 22)),
                    AtspiNode(
                        role="list",
                        name="Messages",
                        bounds=(301, 81, 978, 578),
                        children=[
                            AtspiNode(role="image", name="Alice avatar", bounds=(320, 420, 36, 36)),
                            AtspiNode(role="label", name="hello", bounds=(368, 422, 90, 32)),
                        ],
                    ),
                    *extra,
                ],
            )

        class _PatAtspi:
            def get_wechat_root(self) -> AtspiNode:
                return _build_root()

            def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
                return _build_root()

            def click_node(self, _node: AtspiNode) -> bool:
                return False

        class _PatX11:
            async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
                _ = clicks
                if button == 3:
                    state["menu_open"] = True
                elif state["menu_open"] and 354 <= x <= 484 and 428 <= y <= 458:
                    state["menu_open"] = False
                    state["tickled"] = True

            async def key_press(self, _key: str) -> None:
                state["menu_open"] = False

        watcher.inspect_target_message = lambda _tid, **_kw: {  # type: ignore[method-assign]
            "local_id": 10,
            "is_outbound": False,
            "side_offset": 0,
            "total_offset": 0,
            "text": "hello",
            "msg_type": "text",
            "sender_name": "Alice",
        }
        watcher.get_max_local_id = lambda _tid: 10  # type: ignore[method-assign]

        async def _wait_pat(_tid: str, _after: int, **_kw: Any) -> dict[str, Any] | None:
            return {"local_id": 11, "svr_id": "10011", "text": "You tickled Alice"} if state["tickled"] else None

        watcher.wait_for_pat_confirm = _wait_pat  # type: ignore[method-assign]

        q = UIQueue(
            atspi=_PatAtspi(),  # type: ignore[arg-type]
            x11=_PatX11(),  # type: ignore[arg-type]
            watcher=watcher,
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.0,
        )
        res = await q.pat_message("wxid_alice", msg_uid="wxid_alice:10")
        assert res["ok"] is True
        assert res["confirmed"] is True
        assert state["tickled"] is True
    finally:
        await watcher.stop()
        pool.close()


def test_english_logout_confirm_dialog_detected_and_not_misclassified() -> None:
    """WeChat 4.1.13 English 'Log out?' prompt must trigger exit-confirm guard, never signed_out or media_preview."""
    from wechat_box.ui.locators_chat import classify_ui_window_context, detect_logout_reason

    main_win = AtspiNode(
        role="frame",
        name="Weixin",
        bounds=(0, 0, 1280, 1322),
        states=frozenset({"visible", "showing"}),
        children=[
            AtspiNode(role="entry", name="Search", bounds=(80, 24, 200, 28), states=frozenset({"visible", "editable"})),
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 1100),
                children=[
                    AtspiNode(role="list item", name="please log out of the test server", bounds=(301, 900, 978, 48)),
                ],
            ),
            AtspiNode(role="text", name="Input", bounds=(340, 1190, 900, 110), states=frozenset({"visible", "editable"})),
        ],
    )
    # Normal chat containing the phrase "log out" must NOT trigger exit-confirm
    normal_app = AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 1322), children=[main_win])
    assert detect_exit_confirm_dialog(normal_app) is False

    # Actual WeChat 4.1.13 English logout confirmation dialog
    logout_confirm = AtspiNode(
        role="dialog",
        name="Weixin",
        bounds=(430, 500, 420, 220),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(
                role="label",
                name="You won't be notified of any new messages after logging out. Log out?",
                bounds=(460, 540, 360, 60),
            ),
            AtspiNode(role="push button", name="OK", bounds=(490, 640, 110, 36)),
            AtspiNode(role="push button", name="Cancel", bounds=(650, 640, 110, 36)),
        ],
    )
    app_with_prompt = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 1322),
        children=[main_win, logout_confirm],
    )
    assert detect_exit_confirm_dialog(app_with_prompt) is True
    assert classify_ui_window_context(app_with_prompt) == "exit_confirm_dialog"
    assert detect_logout_reason(app_with_prompt) == ""

    # Chinese equivalent logout confirmation dialog
    zh_confirm = AtspiNode(
        role="dialog",
        name="提示",
        bounds=(430, 500, 420, 220),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="label", name="退出登录后，将无法接收新消息。是否退出登录？", bounds=(460, 540, 360, 60)),
            AtspiNode(role="push button", name="确定", bounds=(490, 640, 110, 36)),
            AtspiNode(role="push button", name="取消", bounds=(650, 640, 110, 36)),
        ],
    )
    assert detect_exit_confirm_dialog(zh_confirm) is True
    assert detect_logout_reason(zh_confirm) == ""


def test_phone_call_on_another_device_banner_not_misclassified_as_kicked() -> None:
    """Answering a call on mobile shows 'You are on a call on another device.' in main chat — must stay online."""
    from wechat_box.ui.locators_chat import (
        detect_login_state,
        detect_logout_reason,
        find_logout_notice_dismiss_button,
    )

    # 1. Exact reported English WeChat 4.x banner inside main chat window
    en_call_banner_app = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 1322),
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 1280, 1322),
                states=frozenset({"visible", "showing", "active"}),
                children=[
                    AtspiNode(
                        role="entry",
                        name="Search",
                        bounds=(80, 24, 200, 28),
                        states=frozenset({"visible", "editable"}),
                    ),
                    AtspiNode(role="label", name="宝子", bounds=(320, 24, 120, 28)),
                    AtspiNode(
                        role="panel",
                        name="",
                        bounds=(301, 64, 978, 44),
                        children=[
                            AtspiNode(
                                role="label",
                                name="You are on a call on another device.",
                                bounds=(320, 74, 280, 24),
                            ),
                            AtspiNode(role="push button", name="Switch", bounds=(610, 72, 68, 28)),
                        ],
                    ),
                    AtspiNode(
                        role="text",
                        name="Input",
                        bounds=(340, 1190, 900, 110),
                        states=frozenset({"visible", "editable"}),
                    ),
                ],
            )
        ],
    )
    assert detect_logout_reason(en_call_banner_app) == ""
    assert detect_login_state(en_call_banner_app, wechat_running=True) == "online"

    # 2. Chinese equivalent call-on-another-device banner inside main chat window
    zh_call_banner_app = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                states=frozenset({"visible", "showing", "active"}),
                children=[
                    AtspiNode(
                        role="entry",
                        name="搜索",
                        bounds=(80, 24, 200, 28),
                        states=frozenset({"visible", "editable"}),
                    ),
                    AtspiNode(role="label", name="宝子", bounds=(320, 24, 120, 28)),
                    AtspiNode(role="label", name="你正在另一台设备上通话", bounds=(320, 74, 240, 24)),
                    AtspiNode(role="push button", name="切换", bounds=(570, 72, 56, 28)),
                    AtspiNode(
                        role="text",
                        name="输入",
                        bounds=(340, 620, 820, 110),
                        states=frozenset({"visible", "editable"}),
                    ),
                ],
            )
        ],
    )
    assert detect_logout_reason(zh_call_banner_app) == ""
    assert detect_login_state(zh_call_banner_app, wechat_running=True) == "online"

    # 3. Even standalone/floating call-on-another-device text without main workspace is NOT a kicked logout
    standalone_en_banner = AtspiNode(
        role="dialog",
        name="Weixin",
        bounds=(400, 80, 380, 60),
        children=[
            AtspiNode(role="label", name="You are on a call on another device.", bounds=(410, 95, 280, 24)),
            AtspiNode(role="push button", name="Switch", bounds=(700, 92, 68, 28)),
        ],
    )
    standalone_zh_banner = AtspiNode(
        role="dialog",
        name="微信",
        bounds=(400, 80, 380, 60),
        children=[
            AtspiNode(role="label", name="你正在另一台设备上通话", bounds=(410, 95, 240, 24)),
            AtspiNode(role="push button", name="切换", bounds=(660, 92, 56, 28)),
        ],
    )
    assert detect_logout_reason(standalone_en_banner) == ""
    assert detect_logout_reason(standalone_zh_banner) == ""

    # 4. Chat messages / Moments content mentioning login/logout keywords must NOT spoof logout when online
    chat_spoof_app = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(
                        role="entry",
                        name="Search",
                        bounds=(80, 24, 200, 28),
                        states=frozenset({"visible", "editable"}),
                    ),
                    AtspiNode(
                        role="list",
                        name="Messages",
                        bounds=(301, 81, 978, 520),
                        children=[
                            AtspiNode(
                                role="list item",
                                name="You have logged in to Weixin on another device.",
                                bounds=(320, 200, 600, 40),
                            ),
                            AtspiNode(
                                role="list item",
                                name="已在手机上退出微信",
                                bounds=(320, 260, 400, 40),
                            ),
                        ],
                    ),
                    AtspiNode(
                        role="text",
                        name="Input",
                        bounds=(340, 620, 820, 110),
                        states=frozenset({"visible", "editable"}),
                    ),
                ],
            ),
            AtspiNode(
                role="frame",
                name="Moments",
                bounds=(100, 100, 540, 700),
                children=[
                    AtspiNode(role="label", name="你的账号在另一台电脑登录", bounds=(120, 200, 300, 30)),
                ],
            ),
        ],
    )
    assert detect_logout_reason(chat_spoof_app) == ""
    assert detect_login_state(chat_spoof_app, wechat_running=True) == "online"

    # 5. Real English & Chinese kicked / signed-out modals floating over main workspace MUST still be detected
    en_kicked_modal = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 1322),
        children=[
            en_call_banner_app.children[0],
            AtspiNode(
                role="dialog",
                name="Weixin",
                bounds=(430, 500, 420, 220),
                states=frozenset({"visible", "showing", "active"}),
                children=[
                    AtspiNode(
                        role="label",
                        name="You have logged in to Weixin on another device.",
                        bounds=(460, 540, 360, 60),
                    ),
                    AtspiNode(role="push button", name="OK", bounds=(580, 640, 110, 36)),
                ],
            ),
        ],
    )
    assert detect_logout_reason(en_kicked_modal) == "kicked"
    assert detect_login_state(en_kicked_modal, wechat_running=True) == "qr_ready"
    dismiss_btn = find_logout_notice_dismiss_button(en_kicked_modal)
    assert dismiss_btn is not None and dismiss_btn.display_text == "OK"

    en_signed_out_modal = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 1322),
        children=[
            en_call_banner_app.children[0],
            AtspiNode(
                role="dialog",
                name="Weixin",
                bounds=(430, 500, 420, 220),
                children=[
                    AtspiNode(
                        role="label",
                        name="You have logged out of Weixin on your mobile device.",
                        bounds=(460, 540, 360, 60),
                    ),
                    AtspiNode(role="push button", name="OK", bounds=(580, 640, 110, 36)),
                ],
            ),
        ],
    )
    assert detect_logout_reason(en_signed_out_modal) == "signed_out"
    assert detect_login_state(en_signed_out_modal, wechat_running=True) == "qr_ready"

    # 6. Post-logout standalone login card (no main workspace) still reports kicked
    post_logout_card = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(
                role="frame",
                name="Weixin",
                bounds=(500, 200, 280, 370),
                children=[
                    AtspiNode(
                        role="label",
                        name="You have logged in to WeChat on another computer.",
                        bounds=(520, 260, 240, 48),
                    ),
                    AtspiNode(role="push button", name="Log In", bounds=(560, 440, 160, 40)),
                ],
            )
        ],
    )
    assert detect_logout_reason(post_logout_card) == "kicked"
    assert detect_login_state(post_logout_card, wechat_running=True) == "qr_ready"
