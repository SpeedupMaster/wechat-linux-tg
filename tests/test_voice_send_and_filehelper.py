"""Regression tests for voice sending to `filehelper` (`文件传输助手` / `File Transfer`),
`Ctrl+F` search candidate filtering & confirmation, XTest click flushing, and WeChat 4.1.13 voice controls.
"""

from __future__ import annotations

import asyncio
import sqlite3
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from wechat_box.atspi_tree import (
    AtspiNode,
    LinuxAtspiBackend,
    find_search_candidates,
    find_send_button,
    find_visible_session_item,
    find_voice_button,
)
from wechat_box.db_watcher import DBWatcher
from wechat_box.sqlcipher_pool import SQLCipherPool
from wechat_box.ui_queue import UIQueue
from wechat_box.x11_input import JitterConfig, _XTestDriver


def _write_wav(path: Path, duration_sec: float = 1.6, sample_rate: int = 16000) -> Path:
    n_frames = int(round(duration_sec * sample_rate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x20\x00" * n_frames)
    return path


class _PyGState:
    def __init__(self, nick: str) -> None:
        self.value_nick = nick


class _PyGStateSet:
    def __init__(self, nicks: tuple[str, ...]) -> None:
        self._states = [_PyGState(n) for n in nicks]

    def get_states(self) -> list[_PyGState]:
        return list(self._states)


class _PyGComp:
    def __init__(self, bounds: tuple[int, int, int, int]) -> None:
        self._b = bounds

    def get_extents(self, _coord_type: int) -> Any:
        x, y, w, h = self._b
        return SimpleNamespace(x=x, y=y, width=w, height=h)


class _PyGAcc:
    def __init__(
        self,
        role: str,
        name: str = "",
        *,
        description: str = "",
        states: tuple[str, ...] = ("enabled", "sensitive", "showing", "visible"),
        bounds: tuple[int, int, int, int] = (0, 0, 0, 0),
        children: list[_PyGAcc] | None = None,
    ) -> None:
        self._role = role
        self._name = name
        self._description = description
        self._states = states
        self._bounds = bounds
        self._children = list(children or [])

    def get_role_name(self) -> str:
        return self._role

    def get_name(self) -> str:
        return self._name

    def get_description(self) -> str:
        return self._description

    def get_text_iface(self) -> Any:
        return None

    def get_state_set(self) -> _PyGStateSet:
        return _PyGStateSet(self._states)

    def get_component_iface(self) -> _PyGComp:
        return _PyGComp(self._bounds)

    def get_action_iface(self) -> Any:
        return None

    def get_child_count(self) -> int:
        return len(self._children)

    def get_child_at_index(self, idx: int) -> _PyGAcc:
        return self._children[idx]


class _PyGAtspiModule:
    CoordType = SimpleNamespace(SCREEN=0)

    def __init__(self, app: _PyGAcc) -> None:
        self._desktop = _PyGAcc("desktop", "desktop", children=[app])

    def get_desktop(self, _idx: int) -> _PyGAcc:
        return self._desktop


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
    conn.execute("INSERT INTO contact VALUES ('wxid_baozi', '', '宝子', '', 0, 3)")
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


async def test_filehelper_target_resolution_and_english_ui_visible_session_voice_send(tmp_path: Path) -> None:
    """English WeChat (`LANG=C.UTF-8`, 1280x1322, app bounds 0x0) switches `'宝子'` -> `'File Transfer'` at y=952 & sends voice via `tool button`."""
    pool, watcher = _init_contact_db(tmp_path)
    wav_path = _write_wav(tmp_path / "voice1.wav", duration_sec=2.0)
    atspi = LinuxAtspiBackend()

    try:
        target = watcher.resolve_contact_target("filehelper")
        assert target is not None
        assert "文件传输助手" in target["expected_titles"]
        assert "File Transfer" in target["expected_titles"]

        state = {"active_title": "宝子", "outbound_ready": False}
        ops: list[tuple[str, Any]] = []

        class _DynamicHeaderAcc(_PyGAcc):
            def get_name(self) -> str:
                return state["active_title"]

        # Note: application node has (0, 0, 0, 0) bounds while main_win is 1280x1322;
        # File Transfer sits at y=920..984 (center y=952 > 800)!
        chats_list = _PyGAcc(
            "list",
            "Chats",
            bounds=(61, 81, 240, 1200),
            children=[
                _PyGAcc("list item", "宝子\n[语音]", bounds=(61, 146, 240, 64)),
                _PyGAcc("list item", "File Transfer\n[文件]", bounds=(61, 920, 240, 64)),
            ],
        )
        messages_list = _PyGAcc("list", "Messages", bounds=(301, 81, 978, 1100))
        search_entry = _PyGAcc(
            "entry",
            "Search",
            states=("enabled", "sensitive", "editable", "showing", "visible"),
            bounds=(61, 38, 220, 32),
        )
        header_lbl = _DynamicHeaderAcc("label", "", bounds=(317, 47, 160, 22))
        input_box = _PyGAcc(
            "text",
            "Input",
            states=("enabled", "sensitive", "editable", "showing", "visible"),
            bounds=(320, 1190, 920, 60),
        )
        # QML Send(S) button wrapping a static text child + tool button voice icon using description="Hold to Talk"
        send_btn = _PyGAcc(
            "push button",
            "",
            bounds=(1150, 1255, 80, 34),
            children=[_PyGAcc("static", "Send(S)", bounds=(1160, 1262, 60, 20))],
        )
        voice_tool_btn = _PyGAcc(
            "tool button",
            "",
            description="Hold to Talk",
            bounds=(1090, 1255, 48, 34),
        )
        main_win = _PyGAcc(
            "frame",
            "微信",
            states=("enabled", "active", "showing", "visible"),
            bounds=(0, 0, 1280, 1322),
            children=[search_entry, chats_list, messages_list, header_lbl, input_box, voice_tool_btn, send_btn],
        )
        app = _PyGAcc("application", "wechat", bounds=(0, 0, 0, 0), children=[main_win])
        atspi._atspi = _PyGAtspiModule(app)

        class _SimX11:
            async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
                _ = clicks
                ops.append(("click", (x, y, button)))
                if 61 <= x <= 301 and 920 <= y <= 984:
                    state["active_title"] = "File Transfer"

            async def hotkey(self, *keys: str) -> None:
                ops.append(("hotkey", tuple(keys)))

            async def key_press(self, key: str) -> None:
                ops.append(("key_press", key))

            async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
                ops.append(("mouse_down", (x, y, button)))

            async def mouse_up(self, *, button: int = 1) -> None:
                ops.append(("mouse_up", button))
                state["outbound_ready"] = True

            async def set_clipboard_text(self, text: str) -> None:
                ops.append(("clip_text", text))

        class _SimPlayer:
            def is_available(self) -> bool:
                return True

            async def play_wav(self, path: Path) -> None:
                ops.append(("play_wav", path.name))

        async def _fake_wait_outbound(tid: str, _after_id: int, **_kw: Any) -> dict[str, Any] | None:
            if state["outbound_ready"] and tid == "filehelper":
                return {"local_id": 88, "svr_id": "990088", "msg_uid": "filehelper:88"}
            return None

        watcher.get_max_local_id = lambda _tid: 87  # type: ignore[method-assign]
        watcher.wait_for_outbound_message = _fake_wait_outbound  # type: ignore[method-assign]

        q = UIQueue(
            atspi=atspi,
            x11=_SimX11(),  # type: ignore[arg-type]
            watcher=watcher,
            audio_player=_SimPlayer(),
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.02,
            voice_pre_roll_sec=0.0,
            voice_post_roll_sec=0.0,
        )

        res = await q.send_voice("filehelper", wav_path)
        assert res["ok"] is True
        assert res["msg_uid"] == "filehelper:88"
        # Clicked visible 'File Transfer' directly at (181, 952) without falling back to Ctrl+F!
        assert ("click", (181, 952, 1)) in ops
        assert ("hotkey", ("ctrl", "f")) not in ops
        assert ("mouse_down", (1114, 1272, 1)) in ops
        assert ("play_wav", "voice1.wav") in ops
        assert ("mouse_up", 1) in ops
    finally:
        atspi.close()
        await watcher.stop()
        pool.close()


async def test_filehelper_english_ui_ctrl_f_skips_web_search_row_and_switches_via_localized_term(
    tmp_path: Path,
) -> None:
    """Reproduces exact production bug: `'宝子'` active, `File Transfer` off-screen, `'文件传输助手'` only yields Web Search row at (233, 121)."""
    pool, watcher = _init_contact_db(tmp_path)
    wav_path = _write_wav(tmp_path / "voice2.wav", duration_sec=2.0)

    try:
        state: dict[str, Any] = {
            "active_title": "宝子",
            "search_open": False,
            "query": "",
            "clip": "",
            "outbound_ready": False,
        }
        ops: list[tuple[str, Any]] = []

        def _build_root() -> AtspiNode:
            extra_nodes: list[AtspiNode] = []
            search_states = (
                frozenset({"enabled", "editable", "focused", "showing", "visible"})
                if state["search_open"]
                else frozenset({"enabled", "editable", "showing", "visible"})
            )
            if state["search_open"] and state["query"]:
                q_str = state["query"]
                dropdown_children: list[AtspiNode] = []
                if q_str.lower() in {"file transfer", "filehelper"}:
                    dropdown_children.extend(
                        [
                            AtspiNode(role="label", name="Features", bounds=(61, 72, 344, 22)),
                            AtspiNode(
                                role="list item",
                                name="File Transfer",
                                text="File Transfer",
                                bounds=(61, 95, 344, 52),
                            ),
                        ]
                    )
                # Always appends WeChat's bottom Web Search echo row at (233, 121) when no contact above it!
                web_y = 175 if dropdown_children else 95
                dropdown_children.extend(
                    [
                        AtspiNode(role="label", name="Web Search", bounds=(61, web_y - 23, 344, 22)),
                        AtspiNode(
                            role="list item",
                            name=q_str,
                            text=q_str,
                            bounds=(61, web_y, 344, 52),
                        ),
                    ]
                )
                extra_nodes.append(
                    AtspiNode(
                        role="list",
                        name="Search Results",
                        bounds=(61, 70, 344, 240),
                        children=dropdown_children,
                    )
                )

            main_win = AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                states=frozenset({"enabled", "active", "showing", "visible"}),
                children=[
                    AtspiNode(role="entry", name="Search", bounds=(61, 38, 220, 32), states=search_states),
                    AtspiNode(
                        role="list",
                        name="Chats",
                        bounds=(61, 81, 240, 718),
                        children=[AtspiNode(role="list item", name="宝子", bounds=(61, 81, 240, 64))],
                    ),
                    AtspiNode(role="label", name=state["active_title"], bounds=(317, 47, 160, 22)),
                    AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
                    AtspiNode(
                        role="text",
                        name="Input",
                        bounds=(320, 660, 920, 70),
                        states=frozenset({"enabled", "editable", "showing", "visible"}),
                    ),
                    AtspiNode(role="push button", name="Voice", bounds=(1090, 740, 48, 34)),
                    AtspiNode(role="push button", name="Send(S)", bounds=(1150, 740, 80, 34)),
                    *extra_nodes,
                ],
            )
            return AtspiNode(role="application", name="wechat", bounds=(0, 0, 0, 0), children=[main_win])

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
                if state["search_open"] and (x, y) == (233, 121):
                    # Clicking real contact row switches chat; clicking Web Search row just closes search overlay!
                    if state["query"].lower() in {"file transfer", "filehelper"}:
                        state["active_title"] = "File Transfer"
                    state["search_open"] = False
                    state["query"] = ""

            async def key_press(self, key: str) -> None:
                ops.append(("key", key))
                if key == "Escape":
                    state["search_open"] = False
                    state["query"] = ""

            async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
                ops.append(("mouse_down", (x, y, button)))

            async def mouse_up(self, *, button: int = 1) -> None:
                ops.append(("mouse_up", button))
                state["outbound_ready"] = True

        class _SimPlayer:
            def is_available(self) -> bool:
                return True

            async def play_wav(self, path: Path) -> None:
                ops.append(("play_wav", path.name))

        async def _fake_wait_outbound(tid: str, _after_id: int, **_kw: Any) -> dict[str, Any] | None:
            if state["outbound_ready"] and tid == "filehelper":
                return {"local_id": 12, "svr_id": "770012", "msg_uid": "filehelper:12"}
            return None

        watcher.get_max_local_id = lambda _tid: 11  # type: ignore[method-assign]
        watcher.wait_for_outbound_message = _fake_wait_outbound  # type: ignore[method-assign]

        q = UIQueue(
            atspi=_FakeAtspi(),  # type: ignore[arg-type]
            x11=_SimX11(),  # type: ignore[arg-type]
            watcher=watcher,
            audio_player=_SimPlayer(),
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.02,
            voice_pre_roll_sec=0.0,
            voice_post_roll_sec=0.0,
        )

        res = await q.send_voice("filehelper", wav_path)
        assert res["ok"] is True
        assert state["active_title"] == "File Transfer"
        assert ("play_wav", "voice2.wav") in ops
    finally:
        await watcher.stop()
        pool.close()


async def test_search_candidates_exclude_chat_history_and_web_search_and_confirm_with_double_click() -> None:
    """`find_search_candidates` excludes `聊天记录`/`搜一搜` rows; `UIQueue` waits past frame-1 lag and double-clicks highlighted QML candidate without pressing `Return`."""
    dropdown = AtspiNode(
        role="list",
        name="搜索结果",
        bounds=(61, 70, 344, 340),
        children=[
            AtspiNode(role="label", name="聊天记录", bounds=(61, 72, 344, 22)),
            AtspiNode(role="list item", name="张三\n3条相关聊天记录", bounds=(61, 95, 344, 52)),
            AtspiNode(role="label", name="搜一搜", bounds=(61, 152, 344, 22)),
            AtspiNode(role="list item", name="搜一搜 张三", bounds=(61, 175, 344, 52)),
            AtspiNode(role="label", name="联系人", bounds=(61, 232, 344, 22)),
            AtspiNode(role="list item", name="张三", bounds=(61, 255, 344, 52)),
        ],
    )
    root = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="entry", name="搜索", bounds=(61, 38, 220, 32), states=frozenset({"visible", "editable"})),
            dropdown,
        ],
    )
    cands = find_search_candidates(root)
    assert [c.display_text for c in cands] == ["张三"]

    # Frame 1 after Ctrl+V has only web-search row; Frame 2 adds real contact; single-click highlights row (popup stays open),
    # follow-up double-click opens chat while sending ZERO Return keys before verification!
    state = {"active_title": "宝子", "polls": 0, "selected_cand": False, "search_open": False}
    ops: list[tuple[str, Any]] = []

    def _dynamic_root() -> AtspiNode:
        extra: list[AtspiNode] = []
        s_states = (
            frozenset({"visible", "editable", "focused"})
            if state["search_open"]
            else frozenset({"visible", "editable"})
        )
        if state["search_open"]:
            state["polls"] += 1
            items = [
                AtspiNode(role="label", name="搜一搜", bounds=(61, 72, 344, 22)),
                AtspiNode(role="list item", name="搜一搜 张三", bounds=(61, 95, 344, 52)),
            ]
            if state["polls"] >= 2:
                items = [
                    AtspiNode(role="label", name="联系人", bounds=(61, 72, 344, 22)),
                    AtspiNode(role="list item", name="张三", bounds=(61, 95, 344, 52)),
                    *items,
                ]
            extra.append(AtspiNode(role="list", name="搜索结果", bounds=(61, 70, 344, 260), children=items))

        return AtspiNode(
            role="frame",
            name="微信",
            bounds=(0, 0, 1280, 800),
            children=[
                AtspiNode(role="entry", name="搜索", bounds=(61, 38, 220, 32), states=s_states),
                AtspiNode(role="label", name=state["active_title"], bounds=(317, 47, 120, 22)),
                AtspiNode(role="text", name="输入", bounds=(320, 660, 900, 80), states=frozenset({"visible", "editable"})),
                AtspiNode(role="push button", name="发送(S)", bounds=(1150, 740, 80, 34)),
                *extra,
            ],
        )

    class _LagAtspi:
        def get_wechat_root(self) -> AtspiNode:
            return _dynamic_root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return _dynamic_root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _LagX11:
        async def set_clipboard_text(self, text: str) -> None:
            ops.append(("clip", text))

        async def hotkey(self, *keys: str) -> None:
            combo = "+".join(k.lower() for k in keys)
            ops.append(("hotkey", combo))
            if combo == "ctrl+f":
                state["search_open"] = True
                state["polls"] = 0

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = button
            ops.append(("click", (x, y, clicks)))
            if state["search_open"] and (x, y) == (233, 121) and state["polls"] >= 2:
                if clicks >= 2 and state["selected_cand"]:
                    state["active_title"] = "张三"
                    state["search_open"] = False
                else:
                    # Simulate Qt6 QML search list where single click highlights candidate without closing popup yet
                    state["selected_cand"] = True

        async def key_press(self, key: str) -> None:
            ops.append(("key", key))

    class _LagWatcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {"thread_id": "wxid_zs", "search_term": "张三", "expected_titles": ["张三"], "is_group": False}

        def get_max_local_id(self, _tid: str) -> int:
            return 1

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 2, "svr_id": "9002", "msg_uid": "wxid_zs:2"}

    q = UIQueue(
        atspi=_LagAtspi(),  # type: ignore[arg-type]
        x11=_LagX11(),  # type: ignore[arg-type]
        watcher=_LagWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.04,
    )
    res = await q.send_text("wxid_zs", "你好")
    assert res["ok"] is True
    assert state["active_title"] == "张三"
    assert ("click", (233, 121, 2)) in ops


def test_xtest_driver_flushes_motion_and_press_before_release(monkeypatch: Any) -> None:
    """`_XTestDriver.click` and `mouse_down` must flush motion and button-press events separately for Qt6 QML popups."""
    events: list[tuple[Any, ...]] = []

    class _FakeLibX11:
        def XOpenDisplay(self, _d: bytes) -> int:
            return 0x1234

        def XDefaultScreen(self, _dpy: int) -> int:
            return 0

        def XDefaultRootWindow(self, _dpy: int) -> int:
            return 1

        def XGetWindowAttributes(self, _dpy: int, _root: int, _attrs: Any) -> int:
            return 0

        def XFlush(self, _dpy: int) -> int:
            events.append(("XFlush",))
            return 1

        def XSync(self, _dpy: int, _discard: int) -> int:
            events.append(("XSync",))
            return 1

        def XCloseDisplay(self, _dpy: int) -> int:
            return 0

    class _FakeLibXtst:
        def XTestFakeMotionEvent(self, _dpy: int, _scr: int, x: int, y: int, _delay: int) -> int:
            events.append(("Motion", x, y))
            return 1

        def XTestFakeButtonEvent(self, _dpy: int, btn: int, is_press: int, _delay: int) -> int:
            events.append(("Button", btn, is_press))
            return 1

    monkeypatch.setattr("wechat_box.x11_input._get_libx11", lambda: _FakeLibX11())
    monkeypatch.setattr("wechat_box.x11_input._get_libxtst", lambda: _FakeLibXtst())

    drv = _XTestDriver(":1", fallback_viewport=(1280, 800))
    assert drv.click(233, 121) is True
    assert events == [
        ("Motion", 233, 121),
        ("XFlush",),
        ("Button", 1, 1),
        ("XFlush",),
        ("Button", 1, 0),
        ("XSync",),
    ]

    events.clear()
    assert drv.mouse_down(1114, 757) is True
    assert events == [
        ("Motion", 1114, 757),
        ("XFlush",),
        ("Button", 1, 1),
        ("XSync",),
    ]


async def test_find_voice_button_ignores_chat_bubbles_supports_unnamed_qml_sibling_and_click_to_record_finish(
    tmp_path: Path,
) -> None:
    """`find_voice_button` ignores chat text bubbles containing `'发送语音'`, finds unnamed QML mic beside `Send(S)`, and completes click-to-record."""
    # 1. Chat message bubble inside Messages saying "测试发送语音失败" must NEVER hijack find_voice_button!
    tree_with_msg_mention = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(
                role="list",
                name="Messages",
                bounds=(301, 81, 978, 578),
                children=[
                    AtspiNode(role="label", name="刚才测试发送语音失败", bounds=(369, 520, 220, 32)),
                ],
            ),
            AtspiNode(role="push button", name="Emoji", bounds=(320, 628, 28, 28)),
            AtspiNode(role="push button", name="Voice Input", bounds=(460, 628, 28, 28)),
            AtspiNode(role="text", name="Input", bounds=(320, 660, 920, 70), states=frozenset({"visible", "editable"})),
            AtspiNode(
                role="push button",
                name="",
                bounds=(1150, 740, 80, 34),
                children=[AtspiNode(role="static", name="Send(S)", bounds=(1160, 747, 60, 20))],
            ),
        ],
    )
    assert find_send_button(tree_with_msg_mention) is not None
    assert find_voice_button(tree_with_msg_mention) is None

    # 2. Adding WeChat 4.1.13's unnamed QML icon button immediately left of Send(S) matches cleanly!
    unnamed_mic = AtspiNode(role="push button", name="", bounds=(1090, 740, 48, 34))
    tree_with_unnamed_mic = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[*tree_with_msg_mention.children, unnamed_mic],
    )
    assert find_voice_button(tree_with_unnamed_mic) is unnamed_mic

    # 3. Click-to-record completion fallback: if releasing mouse leaves WeChat's composer recording bar open
    #    ("Cancel" + "Send"), UIQueue clicks the recording finish button to deliver the voice message!
    wav_path = _write_wav(tmp_path / "voice3.wav", duration_sec=1.5)
    rec_state = {"recording_bar": False, "sent": False}
    ops: list[tuple[str, Any]] = []

    def _rec_root() -> AtspiNode:
        composer_btns = (
            [
                AtspiNode(role="push button", name="Cancel", bounds=(1030, 740, 60, 34)),
                AtspiNode(role="push button", name="Send", bounds=(1100, 740, 70, 34)),
            ]
            if rec_state["recording_bar"]
            else [
                unnamed_mic,
                AtspiNode(role="push button", name="Send(S)", bounds=(1150, 740, 80, 34)),
            ]
        )
        return AtspiNode(
            role="frame",
            name="微信",
            bounds=(0, 0, 1280, 800),
            children=[
                AtspiNode(role="label", name="File Transfer", bounds=(317, 47, 160, 22)),
                AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
                AtspiNode(role="text", name="Input", bounds=(320, 660, 920, 70), states=frozenset({"visible", "editable"})),
                *composer_btns,
            ],
        )

    class _RecAtspi:
        def get_wechat_root(self) -> AtspiNode:
            return _rec_root()

        def get_chat_workspace_root(self, **_kw: Any) -> AtspiNode:
            return _rec_root()

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _RecX11:
        async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
            ops.append(("mouse_down", (x, y, button)))

        async def mouse_up(self, *, button: int = 1) -> None:
            ops.append(("mouse_up", button))
            # Simulate click-to-record UI staying in recording bar until finish button is clicked
            rec_state["recording_bar"] = True

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = (button, clicks)
            ops.append(("click", (x, y)))
            if rec_state["recording_bar"] and (x, y) == (1135, 757):
                rec_state["recording_bar"] = False
                rec_state["sent"] = True

    class _RecWatcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "filehelper",
                "search_term": "File Transfer",
                "expected_titles": ["文件传输助手", "File Transfer"],
                "is_group": False,
            }

        def get_max_local_id(self, _tid: str) -> int:
            return 5

        async def wait_for_outbound_message(self, _tid: str, _after: int, *, timeout: float = 1.0) -> dict[str, Any] | None:
            if rec_state["sent"]:
                return {"local_id": 6, "svr_id": "66006", "msg_uid": "filehelper:6"}
            await asyncio.sleep(min(0.02, timeout))
            return None

    class _RecPlayer:
        def is_available(self) -> bool:
            return True

        async def play_wav(self, path: Path) -> None:
            ops.append(("play_wav", path.name))

    q = UIQueue(
        atspi=_RecAtspi(),  # type: ignore[arg-type]
        x11=_RecX11(),  # type: ignore[arg-type]
        watcher=_RecWatcher(),
        audio_player=_RecPlayer(),
        jitter=JitterConfig(enabled=False),
        db_confirm_timeout=0.1,
        voice_pre_roll_sec=0.0,
        voice_post_roll_sec=0.0,
    )
    res = await q.send_voice("filehelper", wav_path)
    assert res["ok"] is True
    assert res["local_id"] == 6
    assert ("click", (1135, 757)) in ops


def test_find_visible_session_item_rejects_scrolled_out_and_search_occluded_rows() -> None:
    """Chats rows scrolled above container/search bar (e.g. center (181, 48)) or occluded by search overlay must be skipped."""
    search_entry = AtspiNode(
        role="entry",
        name="Search",
        bounds=(61, 38, 220, 32),
        states=frozenset({"enabled", "editable", "showing", "visible"}),
    )
    chats_list = AtspiNode(
        role="list",
        name="Chats",
        bounds=(61, 81, 240, 718),
        children=[
            # Scrolled above Chats top (y=81): center is (181, 48), landing on the Search input bar!
            AtspiNode(role="list item", name="宝子\n[语音]", bounds=(61, 16, 240, 64)),
            # Partially clipped at top whose center (77) is still above Chats.y (81)
            AtspiNode(role="list item", name="半截上沿", bounds=(61, 45, 240, 64)),
            # Cleanly visible row inside Chats viewport: center (181, 113)
            AtspiNode(role="list item", name="正常可见", bounds=(61, 81, 240, 64)),
            # Scrolled below Chats bottom (y=799): center is (181, 802)
            AtspiNode(role="list item", name="底部超界", bounds=(61, 770, 240, 64)),
        ],
    )
    main_win = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        states=frozenset({"enabled", "active", "showing", "visible"}),
        children=[
            search_entry,
            chats_list,
            AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
        ],
    )
    root = AtspiNode(role="application", name="wechat", bounds=(0, 0, 0, 0), children=[main_win])

    assert find_visible_session_item(root, "宝子") is None
    assert find_visible_session_item(root, "半截上沿") is None
    assert find_visible_session_item(root, "底部超界") is None
    visible_node = find_visible_session_item(root, "正常可见")
    assert visible_node is not None
    assert visible_node.center == (181, 113)

    # Even when Chats container lacks bounds, search_box.bottom still guards against clicking (181, 48).
    chats_no_bounds = AtspiNode(
        role="list",
        name="Chats",
        bounds=(0, 0, 0, 0),
        children=[
            AtspiNode(role="list item", name="宝子", bounds=(61, 16, 240, 64)),
            AtspiNode(role="list item", name="正常可见", bounds=(61, 81, 240, 64)),
        ],
    )
    root_no_container_bounds = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 0, 0),
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                states=frozenset({"enabled", "active", "showing", "visible"}),
                children=[search_entry, chats_no_bounds],
            )
        ],
    )
    assert find_visible_session_item(root_no_container_bounds, "宝子") is None
    assert find_visible_session_item(root_no_container_bounds, "正常可见") is not None

    # When search overlay is open (Search focused / dropdown covering Chats), background Chats rows are occluded.
    focused_search = AtspiNode(
        role="entry",
        name="Search",
        text="bao",
        bounds=(61, 38, 220, 32),
        states=frozenset({"enabled", "editable", "focused", "showing", "visible"}),
    )
    search_dropdown = AtspiNode(
        role="list",
        name="Search Results",
        bounds=(61, 70, 260, 220),
        children=[
            AtspiNode(role="label", name="Contacts", bounds=(61, 72, 260, 24)),
            AtspiNode(role="list item", name="宝子", bounds=(61, 98, 260, 56)),
        ],
    )
    occluded_root = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 0, 0),
        children=[
            AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                states=frozenset({"enabled", "active", "showing", "visible"}),
                children=[focused_search, chats_list, search_dropdown],
            )
        ],
    )
    assert find_visible_session_item(occluded_root, "正常可见") is None


async def test_scrolled_out_session_item_at_search_bar_coords_falls_back_to_ctrl_f_search() -> None:
    """Reproduces production bug: scrolled-out '宝子' at (181, 48) with active_title=None must fall back to Ctrl+F."""
    state: dict[str, Any] = {
        "active_title": None,
        "search_open": True,
        "query": "bao",
        "clip": "",
        "sent": False,
    }
    ops: list[tuple[str, Any]] = []

    def _build_root() -> AtspiNode:
        search_states = (
            frozenset({"enabled", "editable", "focused", "showing", "visible"})
            if state["search_open"]
            else frozenset({"enabled", "editable", "showing", "visible"})
        )
        extra_nodes: list[AtspiNode] = []
        if state["search_open"] and state["query"]:
            q_low = state["query"].strip().lower()
            dropdown_children: list[AtspiNode] = []
            if q_low in {"bao", "宝子", "bowie", "f-beeeeee"}:
                dropdown_children.extend(
                    [
                        AtspiNode(role="label", name="Contacts", bounds=(61, 72, 260, 24)),
                        AtspiNode(role="list item", name="宝子", text="宝子", bounds=(61, 98, 260, 56)),
                    ]
                )
            extra_nodes.append(
                AtspiNode(
                    role="list",
                    name="Search Results",
                    bounds=(61, 70, 260, 220),
                    children=dropdown_children,
                )
            )
        if state["active_title"]:
            extra_nodes.append(AtspiNode(role="label", name=state["active_title"], bounds=(317, 47, 160, 22)))

        main_win = AtspiNode(
            role="frame",
            name="微信",
            bounds=(0, 0, 1280, 800),
            states=frozenset({"enabled", "active", "showing", "visible"}),
            children=[
                AtspiNode(
                    role="entry",
                    name="Search",
                    text=state["query"],
                    bounds=(61, 38, 220, 32),
                    states=search_states,
                ),
                AtspiNode(
                    role="list",
                    name="Chats",
                    bounds=(61, 81, 240, 718),
                    children=[
                        # Exact production bounds causing center=(181, 48)
                        AtspiNode(role="list item", name="宝子", bounds=(61, 16, 240, 64)),
                    ],
                ),
                AtspiNode(role="list", name="Messages", bounds=(301, 81, 978, 578)),
                AtspiNode(
                    role="text",
                    name="Input",
                    bounds=(320, 660, 920, 70),
                    states=frozenset({"enabled", "editable", "showing", "visible"}),
                ),
                AtspiNode(role="push button", name="Send(S)", bounds=(1150, 740, 80, 34)),
                *extra_nodes,
            ],
        )
        return AtspiNode(role="application", name="wechat", bounds=(0, 0, 0, 0), children=[main_win])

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

        async def key_press(self, key: str) -> None:
            ops.append(("key", key))
            if key == "Return" and state["active_title"] == "宝子":
                state["sent"] = True

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = (button, clicks)
            ops.append(("click", (x, y)))
            # Clicking search candidate '宝子' at (61..321, 98..154) opens the chat and dismisses overlay
            if state["search_open"] and 61 <= x <= 321 and 98 <= y <= 154:
                state["active_title"] = "宝子"
                state["search_open"] = False
            elif 1150 <= x <= 1230 and 740 <= y <= 774 and state["active_title"] == "宝子":
                state["sent"] = True

    class _SimWatcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "wxid_baozi",
                "search_term": "宝子",
                "search_terms": ["宝子", "Bowie", "F-Beeeeee"],
                "expected_titles": ["宝子", "Bowie", "F-Beeeeee"],
                "unique_display_title": "宝子",
                "unique_display_titles": ["宝子", "Bowie"],
                "is_group": False,
            }

        def get_max_local_id(self, _tid: str) -> int:
            return 10

        async def wait_for_outbound_message(self, _tid: str, _after: int, *, timeout: float = 1.0) -> dict[str, Any] | None:
            if state["sent"]:
                return {"local_id": 11, "svr_id": "110011", "msg_uid": "wxid_baozi:11"}
            await asyncio.sleep(min(0.02, timeout))
            return None

    q = UIQueue(
        atspi=_FakeAtspi(),  # type: ignore[arg-type]
        x11=_SimX11(),  # type: ignore[arg-type]
        watcher=_SimWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.05,
        strict_title_verify=True,
        title_verify_retries=2,
        title_verify_interval_ms=10.0,
    )

    res = await q.send_text("wxid_baozi", "你好")
    assert res["ok"] is True
    assert res["local_id"] == 11
    # Must NEVER click the off-viewport Chats item at (181, 48)!
    assert ("click", (181, 48)) not in ops
    assert ("hotkey", "ctrl+f") in ops
    assert ("click", (191, 126)) in ops
