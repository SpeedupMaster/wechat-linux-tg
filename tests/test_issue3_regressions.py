"""Regression tests for GitHub Issue #3 (Linux WeChat 4.1.13.29 arm64 bugs & performance)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from wechat_box.atspi_tree import (
    AtspiNode,
    LinuxAtspiBackend,
    find_chat_input_box,
    find_search_candidates,
    find_send_button,
    read_active_chat_title,
)
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue, UIQueueError
from wechat_box.x11_input import JitterConfig


class _PyGObjectEnumState:
    """Mimics real PyGObject `Atspi.StateType` enum value which exposes `.value_nick`."""

    def __init__(self, nick: str) -> None:
        self.value_nick = nick


class _FakeStateSet:
    def __init__(self, nicks: tuple[str, ...]) -> None:
        self._states = [_PyGObjectEnumState(n) for n in nicks]

    def get_states(self) -> list[_PyGObjectEnumState]:
        return list(self._states)


class _FakeComp:
    def __init__(self, bounds: tuple[int, int, int, int]) -> None:
        self._b = bounds

    def get_extents(self, _coord_type: int) -> Any:
        x, y, w, h = self._b
        return SimpleNamespace(x=x, y=y, width=w, height=h)


class _FakePyGObjectAcc:
    def __init__(
        self,
        role: str,
        name: str = "",
        *,
        states: tuple[str, ...] = ("enabled", "sensitive", "showing", "visible"),
        bounds: tuple[int, int, int, int] = (0, 0, 100, 30),
        children: list[_FakePyGObjectAcc] | None = None,
        forbid_children: bool = False,
    ) -> None:
        self._role = role
        self._name = name
        self._states = states
        self._bounds = bounds
        self._children = list(children or [])
        self._forbid_children = forbid_children
        self.child_reads = 0

    def get_role_name(self) -> str:
        return self._role

    def get_name(self) -> str:
        return self._name

    def get_text_iface(self) -> Any:
        return None

    def get_state_set(self) -> _FakeStateSet:
        return _FakeStateSet(self._states)

    def get_component_iface(self) -> _FakeComp:
        return _FakeComp(self._bounds)

    def get_action_iface(self) -> Any:
        return None

    def get_child_count(self) -> int:
        self.child_reads += 1
        if self._forbid_children:
            raise AssertionError(f"Must not traverse children of pruned node {self._role}:{self._name}")
        return len(self._children)

    def get_child_at_index(self, idx: int) -> _FakePyGObjectAcc:
        return self._children[idx]


class _FakePyGObjectAtspiModule:
    """Real PyGObject `gi.repository.Atspi` does NOT have `state_get_name`."""

    CoordType = SimpleNamespace(SCREEN=0)

    def __init__(self, app: _FakePyGObjectAcc) -> None:
        self._desktop = _FakePyGObjectAcc("desktop", "desktop", children=[app])

    def get_desktop(self, _idx: int) -> _FakePyGObjectAcc:
        return self._desktop


def test_pygobject_atspi_value_nick_states_without_state_get_name() -> None:
    """Bug 1.1: PyGObject Atspi has no `state_get_name`; backend must read `st.value_nick`."""
    visible_input = _FakePyGObjectAcc(
        "text",
        "输入",
        states=("enabled", "sensitive", "editable", "showing", "visible"),
        bounds=(320, 660, 900, 100),
    )
    hidden_input = _FakePyGObjectAcc(
        "text",
        "隐藏输入",
        states=("enabled", "sensitive", "editable"),
        bounds=(0, 0, 0, 0),
    )
    main_frame = _FakePyGObjectAcc(
        "frame",
        "微信",
        states=("enabled", "active", "showing", "visible"),
        bounds=(0, 0, 1280, 800),
        children=[visible_input, hidden_input],
    )
    app = _FakePyGObjectAcc("application", "wechat", bounds=(0, 0, 1280, 800), children=[main_frame])

    backend = LinuxAtspiBackend()
    backend._atspi = _FakePyGObjectAtspiModule(app)
    root = backend.get_wechat_root()
    assert root is not None
    frame_node = root.children[0]
    vis_node = frame_node.children[0]
    assert {"showing", "visible", "editable"}.issubset(vis_node.states)
    assert vis_node.is_visible is True

    # Hidden child lacking showing/visible must NOT be considered visible
    hidden_without_showing = AtspiNode(
        role="text",
        name="隐藏输入",
        states=frozenset({"enabled", "sensitive", "editable"}),
        bounds=(320, 660, 900, 100),
    )
    assert hidden_without_showing.is_visible is False


async def test_zero_bounds_hidden_input_never_matched_or_blindly_pasted() -> None:
    """Bug 1.1: Zero-bounds `(0,0,0,0)` input/send nodes must not match, and missing input must abort paste."""
    root = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
            AtspiNode(role="label", name="文件传输助手", text="文件传输助手", bounds=(317, 47, 120, 20)),
            # Unopened/hidden composer stubs with (0, 0, 0, 0) bounds
            AtspiNode(role="text", name="输入", bounds=(0, 0, 0, 0)),
            AtspiNode(role="push button", name="发送", bounds=(0, 0, 0, 0)),
        ],
    )
    assert find_chat_input_box(root) is None
    assert find_send_button(root) is None

    pasted: list[str] = []

    class _MinimalX11:
        async def set_clipboard_text(self, text: str) -> None:
            pasted.append(f"clip:{text}")

        async def hotkey(self, *keys: str) -> None:
            pasted.append("hotkey:" + "+".join(keys))

        async def key_press(self, key: str) -> None:
            pasted.append(f"key:{key}")

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            pasted.append(f"click:{x},{y}")

    class _MinimalAtspi:
        def get_wechat_root(self) -> AtspiNode:
            return root

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _MinimalWatcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {"thread_id": "filehelper", "search_term": "文件传输助手", "expected_titles": ["文件传输助手"], "is_group": False}

        def get_max_local_id(self, _tid: str) -> int:
            return 10

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 11, "svr_id": "999", "msg_uid": "filehelper:11"}

    q = UIQueue(
        atspi=_MinimalAtspi(),  # type: ignore[arg-type]
        x11=_MinimalX11(),  # type: ignore[arg-type]
        watcher=_MinimalWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        title_verify_retries=1,
        title_verify_interval_ms=0.0,
    )
    with pytest.raises(UIQueueError) as exc_info:
        await q.send_text("filehelper", "secret message")
    assert exc_info.value.code == "target_mismatch"
    assert "hotkey:ctrl+v" not in pasted
    assert "key:Return" not in pasted


def test_read_active_chat_title_excludes_messages_area_and_zero_bounds() -> None:
    """Bug 1.1: `read_active_chat_title` must ignore zero-bounds headings and `y >= messages_y` message bubbles."""
    root = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="list", name="会话", bounds=(61, 81, 240, 718)),
            AtspiNode(
                role="list",
                name="消息",
                bounds=(301, 81, 978, 578),
                children=[
                    AtspiNode(role="label", name="误判气泡文本", text="误判气泡文本", bounds=(330, 92, 160, 22)),
                ],
            ),
            # Cached hidden heading with zero bounds
            AtspiNode(role="heading", name="旧缓存会话", text="旧缓存会话", bounds=(0, 0, 0, 0)),
        ],
    )
    assert read_active_chat_title(root) is None


async def test_search_candidates_exclude_occluded_chats_list_multiline_and_block_window_close() -> None:
    """Bug 2.1: Search candidates must exclude background '会话'/'Chats' list, match first line only, and block y<36 window close."""
    close_btn = AtspiNode(role="push button", name="关闭", text="关闭", bounds=(1235, 1, 44, 32))
    bg_chats_list = AtspiNode(
        role="list",
        name="会话",
        bounds=(61, 81, 240, 718),
        children=[
            AtspiNode(
                role="list item",
                name="文件传输助手\n[贴纸]",
                text="文件传输助手\n[贴纸]",
                bounds=(61, 81, 240, 65),
            ),
        ],
    )
    root_with_only_bg_chats = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="entry", name="搜索", bounds=(61, 38, 220, 32), states=frozenset({"visible", "editable"})),
            bg_chats_list,
            close_btn,
        ],
    )
    # Background '会话' list items MUST NOT leak into search candidates when dropdown hasn't rendered
    assert find_search_candidates(root_with_only_bg_chats) == []

    # Multi-line candidate preview must NOT false-match a contact mentioned only on line 2
    preview_cand = AtspiNode(
        role="list item",
        name="张三\n昨天提到了 文件传输助手 的消息",
        text="张三\n昨天提到了 文件传输助手 的消息",
        bounds=(61, 90, 220, 52),
    )
    real_cand = AtspiNode(
        role="list item",
        name="文件传输助手\n功能",
        text="文件传输助手\n功能",
        bounds=(61, 145, 220, 52),
    )

    clicked_coords: list[tuple[int, int]] = []

    class _RecX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            clicked_coords.append((x, y))

    class _NoActionAtspi:
        def get_wechat_root(self) -> AtspiNode:
            return root_with_only_bg_chats

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    q = UIQueue(
        atspi=_NoActionAtspi(),  # type: ignore[arg-type]
        x11=_RecX11(),  # type: ignore[arg-type]
        watcher=SimpleNamespace(),
        jitter=JitterConfig(enabled=False),
    )
    picked = q._pick_search_candidate([preview_cand, real_cand], ["文件传输助手"], "文件传输助手")
    assert picked is real_cand

    # If only preview_cand is present (mentioning target only in line 2), must return None!
    assert q._pick_search_candidate([preview_cand], ["文件传输助手"], "文件传输助手") is None

    # Clicking top-right window Close button (1235, 1, 44, 32) -> center (1257, 17) MUST be blocked!
    ok = await q._click_node_or_coords(close_btn)
    assert ok is False
    assert clicked_coords == []


async def test_pruned_workspace_snapshot_and_status_lock_avoidance() -> None:
    """Perf 1 & 2: Pruned snapshot skips hidden subtrees & Messages children; /v1/status reads cached state while UIQueue is busy."""
    hidden_popup = _FakePyGObjectAcc(
        "frame",
        "隐藏浮窗",
        states=("enabled", "sensitive"),
        bounds=(0, 0, 400, 300),
        children=[_FakePyGObjectAcc("label", "不应遍历")],
        forbid_children=True,
    )
    messages_list = _FakePyGObjectAcc(
        "list",
        "消息",
        states=("enabled", "sensitive", "showing", "visible"),
        bounds=(301, 81, 978, 578),
        children=[_FakePyGObjectAcc("list item", f"msg-{i}") for i in range(50)],
        forbid_children=True,
    )
    header_lbl = _FakePyGObjectAcc(
        "label",
        "测试群 (12)",
        states=("enabled", "sensitive", "showing", "visible"),
        bounds=(317, 47, 80, 20),
    )
    input_box = _FakePyGObjectAcc(
        "text",
        "输入",
        states=("enabled", "sensitive", "editable", "showing", "visible"),
        bounds=(320, 670, 900, 90),
    )
    main_frame = _FakePyGObjectAcc(
        "frame",
        "微信",
        states=("enabled", "active", "showing", "visible"),
        bounds=(0, 0, 1280, 800),
        children=[messages_list, header_lbl, input_box],
    )
    app = _FakePyGObjectAcc(
        "application",
        "wechat",
        bounds=(0, 0, 1280, 800),
        children=[hidden_popup, main_frame],
    )
    backend = LinuxAtspiBackend()
    backend._atspi = _FakePyGObjectAtspiModule(app)

    pruned = await backend.async_get_chat_workspace_root(include_messages=False)
    assert pruned is not None
    assert hidden_popup.child_reads == 0
    assert messages_list.child_reads == 0
    assert read_active_chat_title(pruned) == "测试群 (12)"
    assert find_chat_input_box(pruned) is not None

    # While UIQueue has an active operation, /v1/status must NOT invoke a live full-tree get_wechat_root()
    live_scans = 0

    class _CountingAtspi:
        def get_wechat_root(self) -> AtspiNode:
            nonlocal live_scans
            live_scans += 1
            return AtspiNode(
                role="frame",
                name="微信",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(role="push button", name="聊天", bounds=(10, 80, 40, 40)),
                    AtspiNode(role="push button", name="通讯录", bounds=(10, 140, 40, 40)),
                ],
            )

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    catspi = _CountingAtspi()
    q = UIQueue(
        atspi=catspi,  # type: ignore[arg-type]
        x11=SimpleNamespace(),  # type: ignore[arg-type]
        watcher=SimpleNamespace(is_ready=True, self_wxid="wxid_1", self_nickname="Me"),
        jitter=JitterConfig(enabled=False),
    )
    srv = WeChatdServer(
        token="tok-123",
        watcher=SimpleNamespace(is_ready=True, self_wxid="wxid_1", self_nickname="Me"),
        ui_queue=q,
        atspi=catspi,  # type: ignore[arg-type]
    )
    # Prime status cache once while idle
    s1 = await srv._compute_status_async()
    assert s1["login_state"] == "online"
    assert live_scans == 1

    # Simulate UIQueue busy -> _compute_status_async must return cached snapshot with 0 new AT-SPI scans
    q._queued_count = 1
    s2 = await srv._compute_status_async()
    assert s2["login_state"] == "online"
    assert s2["ui_queue_depth"] == 1
    assert live_scans == 1


async def test_x11_libxtst_driver_viewport_clamping_and_xdotool_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug 2.2 & Perf 4: LinuxX11Backend uses libXtst when available, clamps out-of-viewport coords, and falls back to xdotool."""
    from wechat_box.x11_input import LinuxX11Backend

    xtest_calls: list[tuple[Any, ...]] = []
    subproc_cmds: list[list[str]] = []

    class _FakeXTestDriver:
        def __init__(self, *, fail_keys: set[str] | None = None) -> None:
            self.fail_keys = fail_keys or set()
            self.viewport = (1280, 800)

        def get_viewport(self) -> tuple[int, int]:
            return self.viewport

        def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> bool:
            xtest_calls.append(("click", x, y, button, clicks))
            return True

        def mouse_down(self, x: int, y: int, *, button: int = 1) -> bool:
            xtest_calls.append(("mouse_down", x, y, button))
            return True

        def mouse_up(self, *, button: int = 1) -> bool:
            xtest_calls.append(("mouse_up", button))
            return True

        def hotkey(self, keys: list[str]) -> bool:
            if any(k in self.fail_keys for k in keys):
                return False
            xtest_calls.append(("hotkey", tuple(keys)))
            return True

        def key_press(self, key: str) -> bool:
            if key in self.fail_keys:
                return False
            xtest_calls.append(("key_press", key))
            return True

        def key_down(self, key: str) -> bool:
            xtest_calls.append(("key_down", key))
            return True

        def key_up(self, key: str) -> bool:
            xtest_calls.append(("key_up", key))
            return True

        def type_text(self, text: str, *, delay_ms: int = 18) -> bool:
            if not text.isascii():
                return False
            xtest_calls.append(("type_text", text, delay_ms))
            return True

    x11 = LinuxX11Backend(
        display=":1",
        jitter=JitterConfig(enabled=False),
        viewport=(1280, 800),
        xtest_driver=_FakeXTestDriver(),
    )

    async def _fake_run_cmd(cmd: list[str], **_kw: Any) -> bytes:
        subproc_cmds.append(list(cmd))
        return b""

    monkeypatch.setattr(x11, "_run_cmd", _fake_run_cmd)

    # 1. Out-of-viewport click (181, 828) on 1280x800 must clamp to (181, 799) and use XTest (0 subprocesses!)
    await x11.click(181, 828)
    await x11.hotkey("ctrl", "v")
    await x11.key_press("Return")
    assert ("click", 181, 799, 1, 1) in xtest_calls
    assert ("hotkey", ("ctrl", "v")) in xtest_calls
    assert ("key_press", "Return") in xtest_calls
    assert subproc_cmds == []

    # 2. Non-ASCII type_text ("@张三") cleanly falls back to xdotool type
    await x11.type_text("@张三")
    assert len(subproc_cmds) == 1
    assert subproc_cmds[0][:2] == ["xdotool", "type"]

    # 3. When XTest is unavailable (xtest_driver=False), xdotool click ALSO clamps out-of-viewport (-15, 828) -> (0, 799)
    subproc_cmds.clear()
    x11_fallback = LinuxX11Backend(
        display=":1",
        jitter=JitterConfig(enabled=False),
        viewport=(1280, 800),
        use_xtest=False,
    )
    monkeypatch.setattr(x11_fallback, "_run_cmd", _fake_run_cmd)
    await x11_fallback.click(-15, 828)
    assert subproc_cmds == [["xdotool", "mousemove", "--sync", "0", "799", "click", "--repeat", "1", "1"]]


def test_static_png_zero_reencode_passthrough(tmp_path: Any) -> None:
    """Perf 6: Static PNG files must be returned byte-for-byte without Pillow re-encoding."""
    import io

    from PIL import Image

    from wechat_box.ui.queue import _is_static_image_to_png

    img = Image.new("RGBA", (64, 64), (10, 200, 120, 255))
    buf = io.BytesIO()
    # Embed custom tEXt metadata via pnginfo or distinct compression level so re-encoding would alter bytes
    img.save(buf, format="PNG", compress_level=9)
    orig_bytes = buf.getvalue()
    png_file = tmp_path / "sticker.png"
    png_file.write_bytes(orig_bytes)

    out = _is_static_image_to_png(png_file)
    assert out == orig_bytes


async def test_basic_group_dual_id_space_never_double_sends(tmp_path: Any) -> None:
    """Bug 1.2: In `mode='groups'` Basic Groups (`tg_chat > -1000000000000`), dual bot+user listeners must send once."""
    import httpx

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    sent_payloads: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/text":
            import json

            body = json.loads(req.content.decode("utf-8"))
            sent_payloads.append(body)
            idx = len(sent_payloads)
            return httpx.Response(
                200,
                json={"ok": True, "thread_id": body["thread_id"], "local_id": idx, "svr_id": f"svr_{idx}", "msg_uid": f"{body['thread_id']}:{idx}"},
            )
        return httpx.Response(200, json={"ok": True, "contacts": []})

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    basic_chat_id = -456789012  # Basic Group (> -1000000000000)
    store.link("wxid_alice", basic_chat_id, "Alice")

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_message(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(id=1)

    class _UserStub:
        def is_connected(self) -> bool:
            return True

    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), _UserStub(), user_authorized=True)
    try:
        # Same user message observed with distinct msg.id in bot mailbox (id=15) vs user mailbox (id=9412)
        bot_ev = SimpleNamespace(
            chat_id=basic_chat_id,
            sender_id=42,
            is_private=False,
            message=SimpleNamespace(id=15, sender_id=42, raw_text="你好 Alice", date=1735440000, reply_to=None, fwd_from=None),
        )
        user_ev = SimpleNamespace(
            chat_id=basic_chat_id,
            sender_id=42,
            is_private=False,
            message=SimpleNamespace(id=9412, sender_id=42, raw_text="你好 Alice", date=1735440000, reply_to=None, fwd_from=None),
        )
        await asyncio.gather(
            core.handle_telethon_outgoing_event(bot_ev, via_bot=True),
            core.handle_telethon_outgoing_event(user_ev, via_bot=False),
        )
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["text"] == "你好 Alice"

        # Two genuinely separate identical-text messages from user side must BOTH send
        for mid in (9413, 9414):
            ev = SimpleNamespace(
                chat_id=basic_chat_id,
                sender_id=42,
                is_private=False,
                message=SimpleNamespace(id=mid, sender_id=42, raw_text="收到", date=1735440001, reply_to=None, fwd_from=None),
            )
            await core.handle_telethon_outgoing_event(ev, via_bot=False)
        assert len(sent_payloads) == 3
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_timeout_exception_notifies_tg_and_svr_id_zero_echo_suppressed(tmp_path: Any) -> None:
    """Bug 1.3: `httpx.TimeoutException` notifies Telegram, and `svr_id='0'` outbound rows still suppress SSE echo via `msg_uid`."""
    import httpx

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    mode = {"timeout": True}

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/send/text":
            if mode["timeout"]:
                raise httpx.ReadTimeout("wechatd UI lock timed out", request=req)
            return httpx.Response(
                200,
                json={"ok": True, "thread_id": "wxid_bob", "local_id": 77, "svr_id": "0", "msg_uid": "wxid_bob:77"},
            )
        return httpx.Response(200, json={"ok": True, "contacts": []})

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    tg_chat = -1001234567890
    store.link("wxid_bob", tg_chat, "Bob")

    bot_notices: list[str] = []

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_message(self, _cid: int, text: str, **_kw: Any) -> Any:
            bot_notices.append(text)
            return SimpleNamespace(id=len(bot_notices))

    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), None)
    try:
        # 1. ReadTimeout must NOT bubble unhandled; must notify Telegram user
        res_timeout = await core.handle_tg_outgoing(tg_chat=tg_chat, tg_msg_id=501, text="测试超时")
        assert res_timeout is None
        assert len(bot_notices) == 1
        assert "超时" in bot_notices[0]

        # 2. Outbound confirmed with svr_id="0" + msg_uid="wxid_bob:77" must suppress SSE echo!
        bot_notices.clear()
        mode["timeout"] = False
        res_ok = await core.handle_tg_outgoing(tg_chat=tg_chat, tg_msg_id=502, text="正常消息")
        assert res_ok is not None

        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_bob",
                    "msg_uid": "wxid_bob:77",
                    "svr_id": "0",
                    "is_sender": True,
                    "is_group": False,
                    "msg_type": "text",
                    "text": "正常消息",
                },
            }
        )
        # Echo MUST be suppressed (0 bot messages sent back to TG!)
        assert bot_notices == []
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_server_handler_cancellation_aborts_queued_zombie_send_on_client_disconnect() -> None:
    """Bug 1.3: Disconnected client requests waiting on `UIQueue._lock` must cancel instead of executing minutes later."""
    import aiohttp

    executed_texts: list[str] = []

    root = AtspiNode(
        role="frame",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
            AtspiNode(role="label", name="Alice", text="Alice", bounds=(317, 47, 120, 20)),
            AtspiNode(role="text", name="输入", bounds=(380, 620, 820, 110), states=frozenset({"visible", "editable"})),
            AtspiNode(role="push button", name="发送(S)", bounds=(1150, 740, 80, 34)),
        ],
    )

    class _RecX11:
        async def set_clipboard_text(self, text: str) -> None:
            executed_texts.append(text)

        async def hotkey(self, *_keys: str) -> None:
            pass

        async def key_press(self, _key: str) -> None:
            pass

        async def click(self, *_a: Any, **_kw: Any) -> None:
            pass

    class _WatcherStub:
        is_ready = True
        self_wxid = "wxid_me"
        self_nickname = "Me"

        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {"thread_id": "wxid_alice", "search_term": "Alice", "expected_titles": ["Alice"], "is_group": False}

        def get_max_local_id(self, _tid: str) -> int:
            return 1

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 2, "svr_id": "888", "msg_uid": "wxid_alice:2"}

    q = UIQueue(
        atspi=SimpleNamespace(get_wechat_root=lambda: root, click_node=lambda _n: False),  # type: ignore[arg-type]
        x11=_RecX11(),  # type: ignore[arg-type]
        watcher=_WatcherStub(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    srv = WeChatdServer(
        token="secret-tok",
        watcher=_WatcherStub(),
        ui_queue=q,
        atspi=SimpleNamespace(get_wechat_root=lambda: root, click_node=lambda _n: False),  # type: ignore[arg-type]
        host="127.0.0.1",
        port=0,
    )
    await srv.start()
    try:
        url = f"http://127.0.0.1:{srv.bound_port}/v1/send/text"
        headers = {"Authorization": "Bearer secret-tok"}

        # Hold UIQueue._lock artificially while client times out and disconnects
        await q._lock.acquire()
        try:
            timeout = aiohttp.ClientTimeout(total=0.12)
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                with pytest.raises(TimeoutError):
                    await session.post(url, json={"thread_id": "wxid_alice", "text": "zombie_must_not_send"})
            await asyncio.sleep(0.08)
        finally:
            q._lock.release()

        # Give event loop plenty of time after lock release: zombie request MUST NOT execute!
        await asyncio.sleep(0.15)
        assert executed_texts == []
    finally:
        await srv.stop()


async def test_avatar_132px_upscaled_big_head_url_priority_and_rpc_error_distinction(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bug 3: 132x132 avatars must upscale >=512px, prefer 640x640 big_head_url, and report Telegram RPC errors distinctly."""
    import io

    import httpx
    from PIL import Image

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.media import normalize_avatar_jpeg
    from tg_bridge.store import Store

    # 1. 132x132 RGBA PNG (`filehelper` in head_image.db) must upscale to >= 512x512 RGB JPEG
    small_png_buf = io.BytesIO()
    Image.new("RGBA", (132, 132), (40, 190, 90, 255)).save(small_png_buf, format="PNG")
    small_png = small_png_buf.getvalue()

    norm_jpg = normalize_avatar_jpeg(small_png)
    with Image.open(io.BytesIO(norm_jpg)) as out_img:
        assert out_img.format == "JPEG"
        assert out_img.size[0] >= 512 and out_img.size[1] >= 512

    # 2. High-res 640x640 `avatar_url` (`big_head_url`) takes priority over 132x132 `head_image.db`,
    #    falling back to `head_image.db` when `avatar_url` is absent (e.g. `filehelper`).
    hd_jpg_buf = io.BytesIO()
    Image.new("RGB", (640, 640), (220, 60, 40)).save(hd_jpg_buf, format="JPEG", quality=92)
    hd_jpg = hd_jpg_buf.getvalue()

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/contacts":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "contacts": [
                        {
                            "wxid": "wxid_alice",
                            "alias": "",
                            "nickname": "Alice",
                            "remark": "",
                            "is_group": False,
                            "is_official_account": False,
                            "avatar_url": "https://wx.qlogo.cn/mmhead/alice/0",
                        },
                        {
                            "wxid": "filehelper",
                            "alias": "",
                            "nickname": "文件传输助手",
                            "remark": "",
                            "is_group": False,
                            "is_official_account": False,
                            "avatar_url": "",
                        },
                    ],
                },
            )
        if req.url.path in ("/v1/avatars/wxid_alice", "/v1/avatars/filehelper"):
            return httpx.Response(200, content=small_png, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    async def _fake_stream_public_http(url: str, **_kw: Any) -> tuple[bytes, str, str, int] | None:
        if "wx.qlogo.cn/mmhead/alice" in url:
            return hd_jpg, "image/jpeg", url, 200
        return None

    monkeypatch.setattr("tg_bridge.routing.stream_public_http", _fake_stream_public_http, raising=False)
    monkeypatch.setattr("tg_bridge.formatting.stream_public_http", _fake_stream_public_http)

    uploaded_photos: list[tuple[int, bytes]] = []
    sent_replies: list[str] = []
    fail_rpc = {"err": False}

    class _AvatarBotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_message(self, _cid: int, text: str, **_kw: Any) -> Any:
            sent_replies.append(text)
            return SimpleNamespace(id=len(sent_replies))

        async def set_chat_photo(self, chat_id: int, jpeg_bytes: bytes) -> None:
            if fail_rpc["err"]:
                raise RuntimeError("CHAT_ADMIN_REQUIRED")
            uploaded_photos.append((chat_id, jpeg_bytes))

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("wxid_alice", -400001, "Alice")
    store.link("filehelper", -400002, "文件传输助手")

    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _AvatarBotStub(), None)
    try:
        # Contact cache initially empty -> auto-refreshes and picks 640x640 `big_head_url` over 132x132 `head_image.db`
        ok_alice = await core._sync_chat_avatar(-400001, "wxid_alice", force=True)
        assert ok_alice is True
        with Image.open(io.BytesIO(uploaded_photos[-1][1])) as alice_img:
            assert alice_img.size == (640, 640)

        # `filehelper` has no `avatar_url` -> falls back to `head_image.db` 132x132 and upscales to 512x512
        ok_fh = await core._sync_chat_avatar(-400002, "filehelper", force=True)
        assert ok_fh is True
        with Image.open(io.BytesIO(uploaded_photos[-1][1])) as fh_img:
            assert fh_img.size == (512, 512)

        # RPC failure on `/avatar` must report the Telegram failure instead of "暂未获取到可用的微信头像"
        fail_rpc["err"] = True
        reply = await core.commands.handle_command(
            text="/avatar",
            chat_id=-400002,
            sender_id=42,
            is_private=False,
        )
        assert "暂未获取到可用的微信头像" not in (reply or "")
        assert "CHAT_ADMIN_REQUIRED" in (reply or "") or "设置" in (reply or "")
    finally:
        await core.stop()
        await wechat.close()
        store.close()


def test_v4_v2_uin_username_key_derivation_pkcs7_1024_and_non_image_sample0(tmp_path: Any) -> None:
    """Bug 4.1: Derive V4 V2 AES & XOR keys from `(uin, username)` + `<username>_<suffix4>` without standalone hex key in memory."""
    import hashlib
    import struct

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    from wechat_box.dat_decrypt import V4_MAGIC_V2, decrypt_dat_bytes
    from wechat_box.key_extractor import KeyExtractor

    username = "wxid_arm64user99"
    uin = 3187654400  # Low byte is 0x00, second byte is (uin >> 8) & 0xFF != 0!
    suffix4 = hashlib.md5(str(uin).encode("ascii")).hexdigest()[:4]
    expected_aes_key = hashlib.md5(f"{uin}{username}".encode()).hexdigest()[:16].encode("ascii")
    expected_xor_key = next(((uin >> (8 * s)) & 0xFF for s in range(4) if ((uin >> (8 * s)) & 0xFF) != 0), 0)
    assert expected_xor_key != 0

    acct_dir = tmp_path / "xwechat_files" / f"{username}_{suffix4}"
    db_storage = acct_dir / "db_storage"
    attach_dir = acct_dir / "msg" / "attach" / "aa"
    db_storage.mkdir(parents=True)
    attach_dir.mkdir(parents=True)

    cipher = Cipher(algorithms.AES(expected_aes_key), modes.ECB())

    def _build_4_1_13_v4_v2_dat(plain: bytes) -> bytes:
        # Linux WeChat 4.1.13 layout: 1024B AES head + 16B full PKCS7 (0x10*16) + middle + XOR tail
        aes_size = 1024
        xor_size = 64
        enc = cipher.encryptor()
        aes_ct = enc.update(plain[:aes_size] + (b"\x10" * 16)) + enc.finalize()
        middle = plain[aes_size:-xor_size]
        tail_enc = bytes(b ^ expected_xor_key for b in plain[-xor_size:])
        hdr = V4_MAGIC_V2 + struct.pack("<IIB", aes_size, xor_size, 0)
        return hdr + aes_ct + middle + tail_enc

    # Sample 0 (`00_non_image.dat`) sorts BEFORE `01_thumb_t.dat` and has arbitrary binary header (not JPEG/PNG)
    non_img_plain = (b"\x00\x01\x02\x03CUSTOM_BIN_PAYLOAD" * 80)[:1400]
    (attach_dir / "00_non_image.dat").write_bytes(_build_4_1_13_v4_v2_dat(non_img_plain))

    # Sample 1 (`01_wxgf_t.dat`) is a WXGF image (no fixed tail signature, so tail decryption relies on xor_key!)
    wxgf_plain = b"wxgf\x10" + (b"\xaa\x55\xcc\x33" * 360)
    wxgf_dat = _build_4_1_13_v4_v2_dat(wxgf_plain)
    (attach_dir / "01_wxgf_t.dat").write_bytes(wxgf_dat)

    # Fake `/proc/<pid>/mem` containing ONLY binary C++ struct `[username ... uint32(uin)]` — ZERO hex key strings!
    proc_pid = tmp_path / "proc" / "4242"
    proc_pid.mkdir(parents=True)
    mem_blob = (
        b"\x00" * 128
        + username.encode("utf-8")
        + b"\x00" * 21
        + struct.pack("<I", uin)
        + b"\x00" * 256
    )
    (proc_pid / "maps").write_text(
        f"00000000-0000{len(mem_blob):04x} rw-p 00000000 00:00 0 [heap]\n",
        encoding="utf-8",
    )
    (proc_pid / "mem").write_bytes(mem_blob)

    extractor = KeyExtractor(
        db_storage_dir=db_storage,
        keys_cache_path=tmp_path / "cache" / "db_keys.json",
        proc_root=tmp_path / "proc",
    )
    recovered_aes = extractor.extract_dat_aes_key_for_pid(4242, media_root=acct_dir)
    assert recovered_aes == expected_aes_key

    cached_aes, cached_xor = extractor.load_cached_dat_keys()
    assert cached_aes == expected_aes_key
    assert cached_xor == expected_xor_key

    dec_bytes, dec_mime = decrypt_dat_bytes(wxgf_dat, xor_key=cached_xor, aes_key=cached_aes)
    assert dec_mime == "image/wxgf"
    assert dec_bytes == wxgf_plain


async def test_inbound_media_http_500_reports_decrypt_failure_not_unlanded(tmp_path: Any) -> None:
    """Bug 4.3: HTTP 500 from `/v1/media/*` must report decryption failure instead of misleading `（未下载）`."""
    import httpx

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.startswith("/v1/media/"):
            return httpx.Response(
                500,
                json={"ok": False, "error": "internal_error", "message": "V4 V2 .dat requires a 16-byte aes_key"},
            )
        return httpx.Response(200, json={"ok": True, "contacts": []})

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
        album_window_sec=0.0,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("room1@chatroom", -100555666, "测试群")

    sent_texts: list[str] = []

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_message(self, _cid: int, text: str, **_kw: Any) -> Any:
            sent_texts.append(text)
            return SimpleNamespace(id=len(sent_texts))

    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), None)
    try:
        await core.handle_event(
            {
                "id": 10,
                "type": "message.created",
                "data": {
                    "thread_id": "room1@chatroom",
                    "msg_uid": "room1@chatroom:227",
                    "svr_id": "998877",
                    "is_sender": False,
                    "is_group": True,
                    "sender_name": "群友A",
                    "msg_type": "image",
                    "text": "",
                    "media": {"available": False, "has_thumb": True, "filename": "img227.jpg", "size": 0},
                },
            }
        )
        assert len(sent_texts) == 1
        assert "（未下载）" not in sent_texts[0]
        assert "解密失败" in sent_texts[0]
    finally:
        await core.stop()
        await wechat.close()
        store.close()


async def test_inspector_fast_50ms_outbound_poll_does_not_wait_500ms_media_backoff(tmp_path: Any) -> None:
    """Perf 5: `wait_for_outbound_message` must poll at ~50ms instead of sleeping `wait_backoff_s[0]=0.5s`."""
    import hashlib
    import sqlite3
    import time

    from wechat_box.db_watcher import DBWatcher
    from wechat_box.sqlcipher_pool import SQLCipherPool

    db_storage = tmp_path / "xwechat_files" / "wxid_me_1234" / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    msg_db = db_storage / "message" / "message_0.db"
    tname = f"Msg_{hashlib.md5(b'wxid_alice').hexdigest()}"

    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (1, 100, 1, 1, "init")')
    conn.commit()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=db_storage.parent,
        poll_interval=0.5,
        wait_backoff_s=(0.5, 1.0, 2.0, 4.0, 6.0),
    )

    async def _delayed_insert() -> None:
        await asyncio.sleep(0.06)
        conn.execute(f'INSERT INTO "{tname}" VALUES (2, 101, 1, 1, "hello")')
        conn.commit()

    t0 = time.monotonic()
    insert_task = asyncio.create_task(_delayed_insert())
    hit = await watcher.wait_for_outbound_message("wxid_alice", after_local_id=1, timeout=2.0)
    elapsed = time.monotonic() - t0
    await insert_task
    conn.close()
    pool.close()

    assert hit is not None and hit["local_id"] == 2
    # Must resolve around ~60-180ms via 50ms fast poll, well below media wait_backoff_s[0] (500ms)!
    assert elapsed < 0.35


def test_telethon_socks5_proxy_parse_and_compose_novnc_container_bind() -> None:
    """Deploy notes: Telethon `TG_PROXY=socks5://...` requires `python-socks[asyncio]`, and `compose.yaml` sets `NOVNC_HOST` to `0.0.0.0` inside container."""
    from pathlib import Path

    from telethon.network.connection.connection import Connection

    from tg_bridge.config import parse_proxy_url
    from wechat_box.config import load_daemon_config

    proxy_cfg = parse_proxy_url("socks5://user:pass@127.0.0.1:1080")
    assert isinstance(proxy_cfg, dict)
    # Real Telethon Connection._parse_proxy raises `ModuleNotFoundError: No module named 'socks'` if python_socks is absent!
    parsed_tuple = Connection._parse_proxy(**proxy_cfg)
    assert parsed_tuple is not None

    repo_root = Path(__file__).resolve().parent.parent
    dockerfile_bridge = (repo_root / "Dockerfile.bridge").read_text(encoding="utf-8")
    assert "python-socks[asyncio]" in dockerfile_bridge

    compose_text = (repo_root / "compose.yaml").read_text(encoding="utf-8")
    assert 'NOVNC_HOST: "${NOVNC_HOST:-0.0.0.0}"' in compose_text
    assert '127.0.0.1:${NOVNC_PORT:-6080}:6080' in compose_text

    # Verify load_daemon_config honors container env NOVNC_HOST=0.0.0.0 while keeping bare default 127.0.0.1
    assert load_daemon_config(env={}).novnc_host == "127.0.0.1"
    assert load_daemon_config(env={"NOVNC_HOST": "0.0.0.0"}).novnc_host == "0.0.0.0"


# ===========================================================================
# Issue #3 Follow-up (#issuecomment-8175677331) + Bidirectional Original Image
# ===========================================================================


def _build_depth22_wechat_app(
    active_title_holder: dict[str, str | None],
    *,
    session_titles: tuple[str, ...] = ("目标好友",),
    extra_top_windows: list[_FakePyGObjectAcc] | None = None,
) -> _FakePyGObjectAcc:
    """Build a real 23-layer WeChat 4.1.13.29 AT-SPI tree where header label sits at depth=22."""

    class _DynamicHeaderAcc(_FakePyGObjectAcc):
        def get_name(self) -> str:
            return active_title_holder.get("title") or ""

    header_label_d22 = _DynamicHeaderAcc(
        "label",
        "",
        bounds=(317, 47, 96, 18),
    )
    # depth=1 is main `frame` ("微信"); header_label must sit at depth=22 (21 hops below frame)
    # depth=20 is `filler (317, 37, 844, 39)`, depth=21 is inner `panel`, depth=22 is `label`.
    d21 = _FakePyGObjectAcc("panel", "", bounds=(317, 40, 200, 30), children=[header_label_d22])
    node = _FakePyGObjectAcc("filler", "", bounds=(317, 37, 844, 39), children=[d21])  # depth 20
    for _depth in range(19, 1, -1):
        node = _FakePyGObjectAcc("panel", "", bounds=(301, 37, 978, 760), children=[node])

    session_items = [
        _FakePyGObjectAcc(
            "list item",
            f"{title}\n最近一条消息",
            bounds=(61, 81 + idx * 64, 240, 64),
        )
        for idx, title in enumerate(session_titles)
    ]
    chats_list = _FakePyGObjectAcc("list", "会话", bounds=(61, 81, 240, 718), children=session_items)
    messages_list = _FakePyGObjectAcc(
        "list",
        "消息",
        bounds=(301, 81, 978, 578),
        children=[_FakePyGObjectAcc("panel", "图片气泡", bounds=(360, 260, 140, 120))],
    )
    search_entry = _FakePyGObjectAcc(
        "entry",
        "搜索",
        states=("enabled", "sensitive", "editable", "showing", "visible"),
        bounds=(61, 38, 220, 32),
    )
    input_box = _FakePyGObjectAcc(
        "text",
        "输入",
        states=("enabled", "sensitive", "editable", "showing", "visible"),
        bounds=(320, 660, 920, 100),
    )
    send_btn = _FakePyGObjectAcc("push button", "发送(S)", bounds=(1160, 740, 80, 32))

    main_frame = _FakePyGObjectAcc(
        "frame",
        "微信",
        states=("enabled", "active", "showing", "visible"),
        bounds=(0, 0, 1280, 800),
        children=[search_entry, chats_list, messages_list, node, input_box, send_btn],
    )
    top_children = [main_frame, *(extra_top_windows or [])]
    return _FakePyGObjectAcc("application", "wechat", bounds=(0, 0, 1280, 800), children=top_children)


async def test_workspace_depth_22_header_switches_once_without_ctrl_f_and_skips_same_chat() -> None:
    """Follow-up 1: Depth-22 header must be readable in workspace snapshot; click left session once, 0 Ctrl+F, 0 Esc."""
    title_state: dict[str, str | None] = {"title": "旧联系人"}
    app = _build_depth22_wechat_app(title_state, session_titles=("目标好友", "旧联系人"))
    backend = LinuxAtspiBackend()
    backend._atspi = _FakePyGObjectAtspiModule(app)

    # Pruned workspace snapshot default depth must reach depth=22 header while still pruning Messages
    snap = await backend.async_get_chat_workspace_root(include_messages=False)
    assert snap is not None
    assert read_active_chat_title(snap) == "旧联系人"

    ops: list[tuple[Any, ...]] = []
    switch_on_left_click = {"enabled": True}

    class _SimX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            ops.append(("click", x, y, button))
            # Left session row 0 center is (181, 113)
            if switch_on_left_click["enabled"] and x < 301 and 81 <= y <= 145:
                title_state["title"] = "目标好友"

        async def hotkey(self, *keys: str) -> None:
            ops.append(("hotkey", tuple(keys)))

        async def key_press(self, key: str) -> None:
            ops.append(("key", key))

        async def set_clipboard_text(self, text: str) -> None:
            ops.append(("clip_text", text))

    class _SimWatcher:
        def __init__(self) -> None:
            self.lid = 10

        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "wxid_target",
                "search_term": "目标好友",
                "expected_titles": ["目标好友"],
                "unique_display_title": "目标好友",
                "is_group": False,
            }

        def get_max_local_id(self, _tid: str) -> int:
            return self.lid

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            self.lid += 1
            return {"local_id": self.lid, "svr_id": f"svr_{self.lid}", "msg_uid": f"wxid_target:{self.lid}"}

    q = UIQueue(
        atspi=backend,
        x11=_SimX11(),  # type: ignore[arg-type]
        watcher=_SimWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.02,
        strict_title_verify=True,
        title_verify_retries=2,
        title_verify_interval_ms=10.0,
    )

    # 1. Switch from "旧联系人" -> "目标好友" via left session click: 1 left click, 0 Ctrl+F, 0 Escape
    res1 = await q.send_text("wxid_target", "第一条消息")
    assert res1["ok"] is True
    left_clicks_1 = [op for op in ops if op[0] == "click" and op[1] < 301]
    assert len(left_clicks_1) == 1
    assert ("hotkey", ("ctrl", "f")) not in ops
    assert ("key", "Escape") not in ops

    # 2. Consecutive send to same active chat: 0 left clicks, 0 Ctrl+F, 0 Escape
    ops.clear()
    res2 = await q.send_text("wxid_target", "第二条同会话消息")
    assert res2["ok"] is True
    left_clicks_2 = [op for op in ops if op[0] == "click" and op[1] < 301]
    assert len(left_clicks_2) == 0
    assert ("hotkey", ("ctrl", "f")) not in ops
    assert ("key", "Escape") not in ops

    # 3. Left session clicked, but header stays None even after deepened re-read -> safe abort, 0 Ctrl+F, 0 Escape!
    ops.clear()
    title_state["title"] = None
    switch_on_left_click["enabled"] = False
    with pytest.raises(UIQueueError) as exc_info:
        await q.send_text("wxid_target", "标题不可读时绝不盲发")
    assert exc_info.value.code == "target_mismatch"
    assert ("hotkey", ("ctrl", "f")) not in ops
    assert ("key", "Escape") not in ops
    assert ("hotkey", ("ctrl", "v")) not in ops
    assert ("key", "Return") not in ops


async def test_scoped_escape_never_hits_main_window_and_exit_confirm_dialog_halts_ui(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Follow-up 2: Never send Escape to main window; dismiss real menus/previews; halt if '是否退出微信' dialog appears."""
    import logging

    title_state: dict[str, str | None] = {"title": "目标好友"}
    extra_windows: list[_FakePyGObjectAcc] = []

    def _rebuild_backend() -> LinuxAtspiBackend:
        app = _build_depth22_wechat_app(title_state, session_titles=("目标好友",), extra_top_windows=extra_windows)
        b = LinuxAtspiBackend()
        b._atspi = _FakePyGObjectAtspiModule(app)
        return b

    ops: list[tuple[Any, ...]] = []
    on_click_hook: dict[str, Any] = {"fn": None}

    class _SimX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            ops.append(("click", x, y, button))
            if callable(on_click_hook["fn"]):
                on_click_hook["fn"](x, y, button)

        async def hotkey(self, *keys: str) -> None:
            ops.append(("hotkey", tuple(keys)))

        async def key_press(self, key: str) -> None:
            ops.append(("key", key))

        async def set_clipboard_text(self, text: str) -> None:
            ops.append(("clip_text", text))

        async def capture_screen_png(self) -> bytes:
            return b""

    class _DynamicAtspi:
        def get_wechat_root(self) -> AtspiNode | None:
            return _rebuild_backend().get_wechat_root()

        def get_chat_workspace_root(self, **kw: Any) -> AtspiNode | None:
            return _rebuild_backend().get_chat_workspace_root(**kw)

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _MediaWatcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "wxid_target",
                "search_term": "目标好友",
                "expected_titles": ["目标好友"],
                "unique_display_title": "目标好友",
                "is_group": False,
            }

        def get_max_local_id(self, _tid: str) -> int:
            return 10

        def inspect_target_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "local_id": 9,
                "svr_id": "555",
                "msg_uid": "wxid_target:9",
                "msg_type": "image",
                "is_outbound": False,
                "side_offset": 0,
                "total_offset": 0,
                "filename": "img9.jpg",
                "text": "",
            }

        async def wait_for_media_landing(self, *_a: Any, **_kw: Any) -> None:
            return None

    q = UIQueue(
        atspi=_DynamicAtspi(),  # type: ignore[arg-type]
        x11=_SimX11(),  # type: ignore[arg-type]
        watcher=_MediaWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
        strict_title_verify=True,
        title_verify_retries=1,
        title_verify_interval_ms=0.0,
    )

    # A. trigger_media_download when neither right-click menu nor left-click preview window opens -> 0 Escape!
    res_dl = await q.trigger_media_download("wxid_target", msg_uid="wxid_target:9")
    assert res_dl["triggered"] is True
    assert ("key", "Escape") not in ops

    # B. When left-click DOES open a separate image preview window, Escape IS sent once and audit-logged cleanly
    ops.clear()

    def _open_preview_on_left_click(_x: int, _y: int, button: int) -> None:
        if button == 1:
            extra_windows.clear()
            extra_windows.append(
                _FakePyGObjectAcc(
                    "frame",
                    "图片查看",
                    states=("enabled", "active", "showing", "visible"),
                    bounds=(100, 60, 1080, 680),
                    children=[_FakePyGObjectAcc("push button", "查看原图", bounds=(580, 690, 100, 32))],
                )
            )

    on_click_hook["fn"] = _open_preview_on_left_click
    with caplog.at_level(logging.INFO):
        res_dl2 = await q.trigger_media_download("wxid_target", msg_uid="wxid_target:9")
    assert res_dl2["triggered"] is True
    assert ops.count(("key", "Escape")) == 1
    assert any("Escape" in rec.message and "window_type=" in rec.message for rec in caplog.records)
    assert all("目标好友" not in rec.message for rec in caplog.records if "UI key action" in rec.message)

    # C. If '是否退出微信' confirmation dialog is visible, UIQueue halts immediately with 0 Return / 0 Escape / 0 clicks!
    ops.clear()
    on_click_hook["fn"] = None
    extra_windows.clear()
    extra_windows.append(
        _FakePyGObjectAcc(
            "dialog",
            "提示",
            states=("enabled", "active", "showing", "visible"),
            bounds=(440, 300, 400, 200),
            children=[
                _FakePyGObjectAcc("label", "是否退出微信？", bounds=(480, 340, 240, 28)),
                _FakePyGObjectAcc("push button", "取消", bounds=(520, 430, 80, 32)),
                _FakePyGObjectAcc("push button", "确定", bounds=(640, 430, 80, 32)),
            ],
        )
    )
    with pytest.raises(UIQueueError) as exit_exc:
        await q.send_text("wxid_target", "测试")
    assert exit_exc.value.code == "wechat_exit_prompt"
    assert ops == []


async def test_media_locator_prefers_attach_and_hd_over_cache_b_dat_regardless_of_root_order(
    tmp_path: Any,
) -> None:
    """Follow-up 3: Prefer attach & HD original over `cache/*_b.dat` in any root order; preserve declared_size & upgrade index."""
    import hashlib
    import os
    import sqlite3
    from pathlib import Path

    from wechat_box.db_watcher import DBWatcher
    from wechat_box.sqlcipher_pool import SQLCipherPool
    from wechat_box.watcher.media_locator import MediaFileLocator

    acct_root = tmp_path / "xwechat_files" / "wxid_me_1234"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    attach_dir = acct_root / "msg" / "attach" / "99aabbcc" / "2026-12" / "Img"
    cache_dir = acct_root / "cache" / "2026-12" / "Message" / "99aabbcc"
    attach_dir.mkdir(parents=True)
    cache_dir.mkdir(parents=True)

    file_id = "227_1735440500"
    thumb_f = attach_dir / f"{file_id}_t.dat"
    cache_b_f = cache_dir / f"{file_id}_b.dat"
    attach_std_f = attach_dir / f"{file_id}.dat"

    thumb_f.write_bytes(b"T" * 10_066)
    cache_b_f.write_bytes(b"B" * 83_566)
    attach_std_f.write_bytes(b"A" * 326_085)

    # 1. Regardless of `[acct_root/msg, acct_root/cache]` vs `[acct_root/cache, acct_root/msg]`,
    #    MediaFileLocator MUST pick `msg/attach/.../<id>.dat` (326KB), NEVER `cache/.../<id>_b.dat` (83KB)!
    loc1 = MediaFileLocator()
    f1, t1 = loc1.locate([acct_root / "msg", acct_root / "cache"], [file_id])
    assert f1 == attach_std_f
    assert t1 == thumb_f

    loc2 = MediaFileLocator()
    f2, t2 = loc2.locate([acct_root / "cache", acct_root / "msg"], [file_id])
    assert f2 == attach_std_f
    assert t2 == thumb_f

    # 2. Sequential landing + declared_size preservation + non-short-circuit `trigger_media_download`
    attach_std_f.unlink()
    msg_db = db_storage / "message" / "message_0.db"
    tid = "wxid_friend"
    tname = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    img_md5 = "1234567890abcdef1234567890abcdef"
    img_xml = f'<msg><img md5="{img_md5}" hdlength="1258512" length="326054" cdnthumbwidth="96" cdnthumbheight="210" /></msg>'

    # Re-create with MD5 files sequentially: first `_t.dat` + `cache/_b.dat`
    md5_thumb = attach_dir / f"{img_md5}_t.dat"
    md5_cache_b = cache_dir / f"{img_md5}_b.dat"
    md5_attach_std = attach_dir / f"{img_md5}.dat"
    md5_attach_hd = attach_dir / f"{img_md5}_h.dat"

    md5_thumb.write_bytes(b"\xff\xd8\xff\xe0" + b"T" * 10_062)
    md5_cache_b.write_bytes(b"\xff\xd8\xff\xe0" + b"B" * 83_562)

    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (5, 90005, 3, 0, ?)', (img_xml,))
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_root / "msg",
        bootstrap_from_zero=True,
        media_wait_timeout=0.0,
    )
    try:
        await watcher.poll_once(force=True)
        events = watcher.get_events_after(0)
        img_ev = next(e for e in events if e["type"] == "message.created")
        ev_media = img_ev["data"]["media"]
        # Both declared_size (1,258,512) and local_size (83,566) are preserved, and preview is NOT marked original!
        assert ev_media["declared_size"] == 1_258_512
        assert ev_media["local_size"] == 83_566
        assert ev_media["quality"] == "preview"
        assert ev_media["is_original"] is False

        # Even though `_b.dat` is indexed as `full_path`, `trigger_media_download` MUST NOT return `already_ready=True`!
        title_state: dict[str, str | None] = {"title": "好友甲"}
        app = _build_depth22_wechat_app(title_state, session_titles=("好友甲",))
        atspi = LinuxAtspiBackend()
        atspi._atspi = _FakePyGObjectAtspiModule(app)
        watcher._contacts_cache[tid] = {
            "wxid": tid,
            "alias": "",
            "nickname": "好友甲",
            "remark": "",
            "is_group": False,
        }

        class _NoopX11:
            async def click(self, *_a: Any, **_kw: Any) -> None:
                # Simulate WeChat writing HD original when bubble is clicked!
                md5_attach_std.write_bytes(b"\xff\xd8\xff\xe0" + b"A" * 326_081)
                md5_attach_hd.write_bytes(b"\xff\xd8\xff\xe0" + b"H" * 1_258_508)
                st = attach_dir.stat()
                os.utime(attach_dir, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

            async def hotkey(self, *_a: Any) -> None:
                pass

            async def key_press(self, *_a: Any) -> None:
                pass

            async def capture_screen_png(self) -> bytes:
                return b""

        q = UIQueue(
            atspi=atspi,
            x11=_NoopX11(),  # type: ignore[arg-type]
            watcher=watcher,
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.0,
        )
        trig = await q.trigger_media_download(tid, msg_uid=f"{tid}:5")
        assert trig["already_ready"] is False
        assert trig["triggered"] is True

        landed = await watcher.wait_for_media_landing(tid, msg_uid=f"{tid}:5", timeout=1.0)
        assert landed is not None
        assert Path(landed["path"]) == md5_attach_hd
        assert landed["is_original"] is True
        assert landed["quality"] == "original"
    finally:
        watcher._event_store.close()
        pool.close()


async def test_bidirectional_original_image_auto_fetch_uncompressed_tg_and_direct_file_to_wechat(
    tmp_path: Any,
) -> None:
    """Bidirectional original images: WeChat->TG auto-fetches original & displays inline Photo; TG->WeChat pastes raw file."""
    import io

    import httpx
    from PIL import Image

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import MEDIA_FETCH_CALLBACK_PREFIX, BridgeConfig, BridgeCore
    from tg_bridge.store import Store

    # Build a 229x500 preview JPEG and a 1080x2356 original JPEG
    prev_buf = io.BytesIO()
    Image.new("RGB", (229, 500), (80, 120, 200)).save(prev_buf, format="JPEG")
    preview_jpg = prev_buf.getvalue()

    orig_buf = io.BytesIO()
    Image.new("RGB", (1080, 2356), (20, 180, 90)).save(orig_buf, format="JPEG", quality=95)
    orig_jpg = orig_buf.getvalue()

    state = {"auto_hd_succeeds": True, "fetch_calls": 0}

    def _wx_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path in (
            "/v1/media/wxid_alice:101/fetch",
            "/v1/media/wxid_alice:201/fetch",
            "/v1/media/wxid_alice:202/fetch",
        ):
            state["fetch_calls"] += 1
            uid_hit = req.url.path.split("/")[3]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "status": "ready",
                    "msg_uid": uid_hit,
                    "triggered": True,
                    "filename": f"{uid_hit.replace(':', '_')}.jpg",
                    "mime": "image/jpeg",
                    "size": len(orig_jpg),
                    "declared_size": len(orig_jpg),
                    "quality": "original",
                    "is_original": True,
                },
            )
        if req.url.path in (
            "/v1/media/wxid_alice:101",
            "/v1/media/wxid_alice:201",
            "/v1/media/wxid_alice:202",
        ):
            return httpx.Response(200, content=orig_jpg, headers={"Content-Type": "image/jpeg"})
        if req.url.path == "/v1/media/wxid_alice:102/fetch":
            state["fetch_calls"] += 1
            # Simulate case where WeChat only yielded 229x500 preview (not confirmed original)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "status": "ready",
                    "msg_uid": "wxid_alice:102",
                    "triggered": True,
                    "filename": "img102.jpg",
                    "mime": "image/jpeg",
                    "size": len(preview_jpg),
                    "declared_size": 1_258_512,
                    "quality": "preview",
                    "is_original": False,
                },
            )
        if req.url.path == "/v1/media/wxid_alice:102":
            return httpx.Response(200, content=preview_jpg, headers={"Content-Type": "image/jpeg"})
        return httpx.Response(200, json={"ok": True, "contacts": []})

    sent_files: list[dict[str, Any]] = []
    edited_msgs: list[dict[str, Any]] = []

    class _BotStub:
        async def get_me(self) -> Any:
            return SimpleNamespace(id=999999, username="test_bot")

        async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
            if isinstance(file, list):
                raws = [f.getvalue() if hasattr(f, "getvalue") else b"" for f in file]
                sent_files.append({"chat_id": chat_id, "raws": raws, "count": len(file), **kw})
                return [SimpleNamespace(id=len(sent_files) * 10 + i) for i in range(len(file))]
            raw = file.getvalue() if hasattr(file, "getvalue") else b""
            sent_files.append({"chat_id": chat_id, "raw": raw, "name": getattr(file, "name", ""), **kw})
            return SimpleNamespace(id=len(sent_files))

        async def send_message(self, chat_id: int, text: str, **kw: Any) -> Any:
            return SimpleNamespace(id=900, chat_id=chat_id, text=text, **kw)

        async def edit_message(self, chat_id: int, msg_id: int, text: str, **kw: Any) -> Any:
            edited_msgs.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kw})
            return SimpleNamespace(id=msg_id)

    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:tok",
        bridge_mode="groups",
        wechatd_url="http://wechatd",
        wechatd_token="tok",
        data_dir=tmp_path,
        album_window_sec=0.0,
    )
    store = Store(cfg.resolved_db_path)
    store.owner = 42
    store.link("wxid_alice", -100777888, "Alice")

    wechat = WeChatdClient(base_url="http://wechatd", token="tok", transport=httpx.MockTransport(_wx_handler))
    core = BridgeCore(cfg, store, wechat, _BotStub(), None)
    try:
        # 1. WeChat -> TG: Incoming image with only preview on disk auto-fetches original & displays inline Photo!
        await core.handle_event(
            {
                "id": 1,
                "type": "message.created",
                "data": {
                    "thread_id": "wxid_alice",
                    "msg_uid": "wxid_alice:101",
                    "svr_id": "70101",
                    "is_sender": False,
                    "is_group": False,
                    "sender_name": "Alice",
                    "msg_type": "image",
                    "media": {
                        "available": True,
                        "has_thumb": True,
                        "filename": "img101.jpg",
                        "size": len(preview_jpg),
                        "declared_size": len(orig_jpg),
                        "hd_size": len(orig_jpg),
                        "quality": "preview",
                        "is_original": False,
                    },
                },
            }
        )
        assert state["fetch_calls"] == 1
        assert len(sent_files) == 1
        assert sent_files[0]["force_document"] is False
        assert sent_files[0]["raw"] == orig_jpg
        assert not sent_files[0].get("buttons")

        # 2. Manual callback when WeChat still only has 229x500 preview: updates in-place as inline Photo (`force_document=False`),
        #    reports "当前可用版本" + "229×500", and KEEPS retry button!
        core._remember_unlanded_media(
            -100777888,
            55,
            msg_type="image",
            filename="img102.jpg",
            base_text="Alice",
        )
        store.map_message(-100777888, "bot", 55, "wxid_alice", "wxid_alice:102", "70102")
        cb_res = await core.handle_media_fetch_callback(
            f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
            sender_id=42,
            chat_id=-100777888,
            msg_id=55,
        )
        assert cb_res["status"] == "delivered"
        assert edited_msgs[-1]["msg_id"] == 55
        assert edited_msgs[-1]["force_document"] is False
        assert edited_msgs[-1]["file"].getvalue() == preview_jpg
        assert "当前可用版本" in edited_msgs[-1]["text"]
        assert "229×500" in edited_msgs[-1]["text"]
        assert edited_msgs[-1].get("buttons") is not None

        # 2b. WeChat -> TG multi-image album also auto-fetches & delivers inline Photo Album (force_document=False)
        core.config.album_window_sec = 5.0
        sent_files.clear()
        for idx, uid in enumerate(("wxid_alice:201", "wxid_alice:202"), start=10):
            await core.handle_event(
                {
                    "id": idx,
                    "type": "message.created",
                    "data": {
                        "thread_id": "wxid_alice",
                        "msg_uid": uid,
                        "svr_id": f"70{idx}",
                        "is_sender": False,
                        "is_group": False,
                        "sender_name": "Alice",
                        "msg_type": "image",
                        "media": {
                            "available": True,
                            "has_thumb": True,
                            "filename": f"alb_{idx}.jpg",
                            "declared_size": len(orig_jpg),
                            "is_original": False,
                        },
                    },
                }
            )
        await core.flush_album("wxid_alice")
        assert len(sent_files) == 1
        assert sent_files[0]["count"] == 2
        assert sent_files[0]["force_document"] is False
        assert sent_files[0]["raws"] == [orig_jpg, orig_jpg]
    finally:
        await core.stop()
        await wechat.close()
        store.close()

    # 3. TG -> WeChat: `UIQueue.send_media(..., "image", jpg_path)` pastes raw file via `set_clipboard_files` (0 PNG re-encode!)
    jpg_file = tmp_path / "camera_orig.jpg"
    jpg_file.write_bytes(orig_jpg)
    title_holder: dict[str, str | None] = {"title": "Alice"}
    app = _build_depth22_wechat_app(title_holder, session_titles=("Alice",))
    atspi = LinuxAtspiBackend()
    atspi._atspi = _FakePyGObjectAtspiModule(app)
    x11_calls: list[tuple[str, Any]] = []

    class _RecClipX11:
        async def set_clipboard_png(self, data: bytes) -> None:
            x11_calls.append(("png", len(data)))

        async def set_clipboard_files(self, paths: Any) -> None:
            x11_calls.append(("files", [str(p) for p in paths]))

        async def set_clipboard_text(self, text: str) -> None:
            x11_calls.append(("text", text))

        async def click(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def hotkey(self, *keys: str) -> None:
            x11_calls.append(("hotkey", tuple(keys)))

        async def key_press(self, key: str) -> None:
            x11_calls.append(("key", key))

    class _SimpleW:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {"thread_id": "wxid_alice", "search_term": "Alice", "expected_titles": ["Alice"], "is_group": False}

        def get_max_local_id(self, _tid: str) -> int:
            return 1

        async def wait_for_outbound_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {"local_id": 2, "svr_id": "8802", "msg_uid": "wxid_alice:2"}

    q_out = UIQueue(
        atspi=atspi,
        x11=_RecClipX11(),  # type: ignore[arg-type]
        watcher=_SimpleW(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    out_ok = await q_out.send_media("wxid_alice", "image", jpg_file)
    assert out_ok["ok"] is True
    assert not any(kind == "png" for kind, _ in x11_calls)
    assert ("files", [str(jpg_file.resolve())]) in x11_calls


# ===========================================================================
# Issue #3 Follow-up Round 2 (#issuecomment-8179525764)
# ===========================================================================


async def test_runtime_new_message_table_emits_first_message_while_filtering_pre_startup_history(
    tmp_path: Any,
) -> None:
    """Bug #3-R2-1: Lazily created `Msg_<md5>` tables at runtime must NOT skip `local_id=1`, while skipping old roam history & dup `svr_id`."""
    import hashlib
    import sqlite3

    from wechat_box.__main__ import WeChatBoxDaemon
    from wechat_box.config import DaemonConfig
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.sqlcipher_pool import SQLCipherPool

    acct_root = tmp_path / "xwechat_files" / "wxid_owner_abcd"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    msg_db = db_storage / "message" / "message_0.db"

    existing_tid = "10001@chatroom"
    existing_table = f"Msg_{hashlib.md5(existing_tid.encode()).hexdigest()}"
    startup_ts = 1_798_617_000

    conn = sqlite3.connect(msg_db)
    conn.execute(
        """
        CREATE TABLE Name2Id (
            rowid INTEGER PRIMARY KEY,
            user_name TEXT
        )
        """
    )
    conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (existing_tid,))
    conn.execute(
        f"""
        CREATE TABLE "{existing_table}" (
            local_id INTEGER PRIMARY KEY,
            server_id INTEGER,
            local_type INTEGER,
            create_time INTEGER,
            is_sender INTEGER,
            message_content TEXT
        )
        """
    )
    for lid in (1, 2, 3):
        conn.execute(
            f'INSERT INTO "{existing_table}" VALUES (?, ?, 1, ?, 0, ?)',
            (lid, 50000 + lid, startup_ts - 600 + lid, f"startup-history-{lid}"),
        )
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_root / "msg",
        start_from_high_watermark=True,
        media_wait_timeout=0.0,
    )
    # Pin startup reference timestamp deterministically
    if hasattr(watcher, "_started_at_unix"):
        watcher._started_at_unix = startup_ts  # type: ignore[attr-defined]

    try:
        # 1. Startup baseline scan: existing historical table rows 1..3 MUST be skipped
        emitted_boot = await watcher.poll_once(force=True)
        assert emitted_boot == 0
        assert watcher.get_events_after(0) == []

        # 2. Runtime lazy table creation: group receives its first message (`local_id=1`) during runtime!
        lazy_group_tid = "20002@chatroom"
        lazy_group_table = f"Msg_{hashlib.md5(lazy_group_tid.encode()).hexdigest()}"
        live_msg_ts = startup_ts + 480

        conn = sqlite3.connect(msg_db)
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, ?)", (lazy_group_tid,))
        conn.execute(
            f"""
            CREATE TABLE "{lazy_group_table}" (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                create_time INTEGER,
                is_sender INTEGER,
                message_content TEXT
            )
            """
        )
        conn.execute(
            f'INSERT INTO "{lazy_group_table}" VALUES (1, 880001, 1, ?, 0, ?)',
            (live_msg_ts, "运行期新表首条群消息绝不能被静默跳过"),
        )
        conn.commit()
        conn.close()

        emitted_runtime = await watcher.poll_once(force=True)
        assert emitted_runtime == 1
        evs = watcher.get_events_after(0)
        assert len(evs) == 1
        assert evs[0]["type"] == "message.created"
        assert evs[0]["data"]["thread_id"] == lazy_group_tid
        assert evs[0]["data"]["local_id"] == 1
        assert evs[0]["data"]["svr_id"] == "880001"
        assert evs[0]["data"]["text"] == "运行期新表首条群消息绝不能被静默跳过"

        # 3. Runtime roam-history sync + duplicate `svr_id` protection:
        #    A newly synced table has pre-startup history (`create_time = 1_700_000_000`, years/hours before startup)
        #    plus one fresh live message (`create_time = live_msg_ts + 2`), and a second shard table repeats `svr_id=880001`.
        roam_tid = "30003@chatroom"
        roam_table = f"Msg_{hashlib.md5(roam_tid.encode()).hexdigest()}"
        msg_db_1 = db_storage / "message" / "message_1.db"

        conn0 = sqlite3.connect(msg_db)
        conn0.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (3, ?)", (roam_tid,))
        conn0.execute(
            f"""
            CREATE TABLE "{roam_table}" (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                create_time INTEGER,
                is_sender INTEGER,
                message_content TEXT
            )
            """
        )
        conn0.execute(
            f'INSERT INTO "{roam_table}" VALUES (1, 890001, 1, ?, 0, ?)',
            (1_700_000_000, "旧漫游历史消息不应补发"),
        )
        conn0.execute(
            f'INSERT INTO "{roam_table}" VALUES (2, 890002, 1, ?, 0, ?)',
            (live_msg_ts + 2, "漫游表尾随的实时新消息应正常转发"),
        )
        conn0.commit()
        conn0.close()

        conn1 = sqlite3.connect(msg_db_1)
        conn1.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn1.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, ?)", (lazy_group_tid,))
        conn1.execute(
            f"""
            CREATE TABLE "{lazy_group_table}" (
                local_id INTEGER PRIMARY KEY,
                server_id INTEGER,
                local_type INTEGER,
                create_time INTEGER,
                is_sender INTEGER,
                message_content TEXT
            )
            """
        )
        conn1.execute(
            f'INSERT INTO "{lazy_group_table}" VALUES (1, 880001, 1, ?, 0, ?)',
            (live_msg_ts, "跨分片重复svr_id不应重复发"),
        )
        conn1.commit()
        conn1.close()

        emitted_roam = await watcher.poll_once(force=True)
        assert emitted_roam == 1
        evs_after = watcher.get_events_after(evs[-1]["id"])
        assert len(evs_after) == 1
        assert evs_after[0]["data"]["thread_id"] == roam_tid
        assert evs_after[0]["data"]["local_id"] == 2
        assert evs_after[0]["data"]["svr_id"] == "890002"
    finally:
        await watcher.stop()
        pool.close()

    # 4. Daemon restart on the SAME WeChat account directory must NOT wipe persisted `table_cursors`!
    cfg = DaemonConfig(
        wechat_home=tmp_path,
        sock_path=None,
        tcp_host="127.0.0.1",
        tcp_port=0,
        token="tok",
        staging_dir=tmp_path / "staging",
    )
    daemon = WeChatBoxDaemon(cfg)
    try:
        # Ensure events.db cursor written before daemon boot is preserved for same `db_storage`
        daemon._watcher._set_cursor("message/message_0.db", existing_table, 3)
        assert daemon._initial_discovered_db_dir == db_storage
        assert daemon._watcher._get_cursor("message/message_0.db", existing_table) == 3
    finally:
        daemon._watcher._event_store.close()
        daemon.atspi.close()


async def test_image_bubble_locates_full_width_bottom_659_row_and_non_white_photo_pillow() -> None:
    """Bug #3-R2-2a: Locate incoming image in full-width row `(301, 461, 978, 198)` (`bottom=659 > 630`) and non-white Pillow photo."""
    import io

    from PIL import Image, ImageDraw

    # Build a realistic 1280x800 WeChat light-theme chat screenshot:
    # - Chat pane background: #EDEDED (237, 237, 237) in x=[301, 1279], y=[81, 659]
    # - Older incoming row 0 (y=360..445): avatar at (319, 372, 355, 408) + white text bubble at (369, 378, 560, 422)
    # - Bottom incoming image row 1 (y=461..659, bottom=659): avatar at (319, 475, 355, 511) +
    #   dark navy/amber 150x149 photo thumbnail at (369, 492, 519, 641) with ZERO #FFFFFF pixels!
    img = Image.new("RGB", (1280, 800), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle((301, 81, 1279, 659), fill=(237, 237, 237))
    # Older incoming white text bubble
    draw.rectangle((319, 372, 355, 408), fill=(90, 140, 200))
    draw.rectangle((369, 378, 560, 422), fill=(255, 255, 255))
    # Target bottom incoming image row (non-white photo!)
    draw.rectangle((319, 475, 355, 511), fill=(90, 140, 200))
    draw.rectangle((369, 492, 519, 641), fill=(28, 54, 98))
    draw.rectangle((395, 520, 490, 610), fill=(196, 112, 42))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    screen_png = buf.getvalue()

    def _make_tree(*, include_row_items: bool) -> _FakePyGObjectAcc:
        row_children = (
            [
                _FakePyGObjectAcc("list item", "", bounds=(301, 360, 978, 85)),
                _FakePyGObjectAcc("list item", "", bounds=(301, 461, 978, 198)),
            ]
            if include_row_items
            else []
        )
        messages_list = _FakePyGObjectAcc("list", "消息", bounds=(301, 81, 978, 578), children=row_children)
        chats_list = _FakePyGObjectAcc(
            "list",
            "会话",
            bounds=(61, 81, 240, 718),
            children=[_FakePyGObjectAcc("list item", "测试群\n[图片]", bounds=(61, 81, 240, 64))],
        )
        header_lbl = _FakePyGObjectAcc("label", "测试群 (8)", bounds=(317, 47, 110, 18))
        search_entry = _FakePyGObjectAcc(
            "entry",
            "搜索",
            states=("enabled", "sensitive", "editable", "showing", "visible"),
            bounds=(61, 38, 220, 32),
        )
        input_box = _FakePyGObjectAcc(
            "text",
            "输入",
            states=("enabled", "sensitive", "editable", "showing", "visible"),
            bounds=(320, 660, 920, 100),
        )
        main_frame = _FakePyGObjectAcc(
            "frame",
            "微信",
            states=("enabled", "active", "showing", "visible"),
            bounds=(0, 0, 1280, 800),
            children=[search_entry, chats_list, messages_list, header_lbl, input_box],
        )
        return _FakePyGObjectAcc("application", "wechat", bounds=(0, 0, 1280, 800), children=[main_frame])

    for include_rows in (True, False):
        clicks: list[tuple[int, int, int]] = []
        backend = LinuxAtspiBackend()
        backend._atspi = _FakePyGObjectAtspiModule(_make_tree(include_row_items=include_rows))

        class _ImgX11:
            def __init__(self, rec: list[tuple[int, int, int]]) -> None:
                self._rec = rec

            async def click(self, x: int, y: int, *, button: int = 1, clicks_n: int = 1) -> None:
                _ = clicks_n
                self._rec.append((x, y, button))

            async def hotkey(self, *_a: Any) -> None:
                pass

            async def key_press(self, *_a: Any) -> None:
                pass

            async def capture_screen_png(self) -> bytes:
                return screen_png

        class _ImgWatcher:
            def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
                return {
                    "thread_id": "888@chatroom",
                    "search_term": "测试群",
                    "expected_titles": ["测试群", "测试群 (8)"],
                    "unique_display_title": "测试群",
                    "is_group": True,
                }

            def inspect_target_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
                return {
                    "local_id": 2,
                    "svr_id": "99002",
                    "msg_uid": "888@chatroom:2",
                    "msg_type": "image",
                    "is_outbound": False,
                    "side_offset": 0,
                    "total_offset": 0,
                    "filename": "",
                    "text": "",
                }

            async def wait_for_media_landing(self, *_a: Any, **_kw: Any) -> None:
                return None

        q = UIQueue(
            atspi=backend,
            x11=_ImgX11(clicks),  # type: ignore[arg-type]
            watcher=_ImgWatcher(),
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.0,
        )
        res = await q.trigger_media_download("888@chatroom", msg_uid="888@chatroom:2")
        assert res["ok"] is True
        assert clicks, f"Expected bubble click (include_rows={include_rows})"
        cx, cy, _btn = clicks[0]
        # Must click INSIDE the bottom 150x149 photo (369..519, 492..641), NEVER the older white bubble (y<445) or empty right side (x>550)!
        assert 369 <= cx <= 519, f"Click x={cx} missed photo [369, 519] (include_rows={include_rows})"
        assert 492 <= cy <= 641, f"Click y={cy} missed photo [492, 641] (include_rows={include_rows})"


async def test_active_window_focus_overrides_background_moments_and_preview_button_avoids_chat_labels() -> None:
    """Bug #3-R2-2b: Inactive background `朋友圈` must not override active `微信` or `图片查看`; preview button never matches main chat text."""
    from wechat_box.ui.locators_chat import classify_ui_window_context

    bg_moments = _FakePyGObjectAcc(
        "frame",
        "朋友圈",
        # Visible in background, NOT active!
        states=("enabled", "sensitive", "showing", "visible"),
        bounds=(310, 40, 660, 720),
        children=[_FakePyGObjectAcc("push button", "刷新", bounds=(340, 64, 32, 28))],
    )
    title_state: dict[str, str | None] = {"title": "目标好友"}
    extra_windows: list[_FakePyGObjectAcc] = [bg_moments]

    def _build_current_backend(*, main_active: bool = True) -> LinuxAtspiBackend:
        app = _build_depth22_wechat_app(title_state, session_titles=("目标好友",), extra_top_windows=extra_windows)
        main_frame = app._children[0]
        main_frame._states = (
            ("enabled", "active", "showing", "visible")
            if main_active
            else ("enabled", "showing", "visible")
        )
        # Add a misleading chat message bubble mentioning "查看原图" inside the main chat window!
        for child in main_frame._children:
            if child._role == "list" and child._name == "消息":
                child._children.insert(
                    0,
                    _FakePyGObjectAcc("label", "刚才点击查看原图和下载没成功", bounds=(360, 140, 260, 32)),
                )
        b = LinuxAtspiBackend()
        b._atspi = _FakePyGObjectAtspiModule(app)
        return b

    # 1. Main `微信` is active while `朋友圈` sits unfocused in background -> MUST be `main_window`, NOT `moments_window`!
    root_main_active = _build_current_backend(main_active=True).get_wechat_root()
    assert classify_ui_window_context(root_main_active) == "main_window"

    # 2. Left-clicking image opens active `图片查看` with `"查看原图 (1.1M)"` while `朋友圈` stays in background:
    #    MUST click `"查看原图 (1.1M)"` (at y=690, NEVER the chat label at y=140!) and send Escape to close `图片查看`!
    ops: list[tuple[Any, ...]] = []
    preview_open = {"active": False}

    class _DynAtspi:
        def get_wechat_root(self) -> AtspiNode | None:
            return _build_current_backend(main_active=not preview_open["active"]).get_wechat_root()

        def get_chat_workspace_root(self, **kw: Any) -> AtspiNode | None:
            return _build_current_backend(main_active=not preview_open["active"]).get_chat_workspace_root(**kw)

        def click_node(self, _node: AtspiNode) -> bool:
            return False

    class _DynX11:
        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            _ = clicks
            ops.append(("click", x, y, button))
            if button == 1 and not preview_open["active"] and 200 <= y <= 350:
                preview_open["active"] = True
                extra_windows.append(
                    _FakePyGObjectAcc(
                        "frame",
                        "图片查看",
                        states=("enabled", "active", "showing", "visible"),
                        bounds=(100, 50, 1080, 700),
                        children=[
                            _FakePyGObjectAcc("push button", "查看原图 (1.1M)", bounds=(570, 690, 140, 32)),
                        ],
                    )
                )

        async def hotkey(self, *keys: str) -> None:
            ops.append(("hotkey", tuple(keys)))

        async def key_press(self, key: str) -> None:
            ops.append(("key", key))
            if key == "Escape" and preview_open["active"]:
                preview_open["active"] = False
                extra_windows[:] = [bg_moments]

        async def capture_screen_png(self) -> bytes:
            return b""

    class _DynWatcher:
        def resolve_contact_target(self, _tid: str) -> dict[str, Any]:
            return {
                "thread_id": "wxid_target",
                "search_term": "目标好友",
                "expected_titles": ["目标好友"],
                "unique_display_title": "目标好友",
                "is_group": False,
            }

        def inspect_target_message(self, *_a: Any, **_kw: Any) -> dict[str, Any]:
            return {
                "local_id": 9,
                "svr_id": "555",
                "msg_uid": "wxid_target:9",
                "msg_type": "image",
                "is_outbound": False,
                "side_offset": 0,
                "total_offset": 0,
                "filename": "",
                "text": "",
            }

        async def wait_for_media_landing(self, *_a: Any, **_kw: Any) -> None:
            return None

    q = UIQueue(
        atspi=_DynAtspi(),  # type: ignore[arg-type]
        x11=_DynX11(),  # type: ignore[arg-type]
        watcher=_DynWatcher(),
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.01,
    )
    trig_res = await q.trigger_media_download("wxid_target", msg_uid="wxid_target:9")
    assert trig_res["ok"] is True
    assert trig_res.get("button_clicked") is True
    # Clicked "查看原图 (1.1M)" center (640, 706), NOT misleading chat label (490, 156)!
    assert ("click", 640, 706, 1) in ops
    assert ("click", 490, 156, 1) not in ops
    # Escape was NOT skipped by background `朋友圈`!
    assert ops.count(("key", "Escape")) >= 1
    assert preview_open["active"] is False


async def test_untriggered_original_fetch_fails_fast_without_120s_hang_and_surfaces_tg_feedback(
    tmp_path: Any,
) -> None:
    """Bug #3-R2-2c: When '查看原图' is not clicked and disk file does not change, `/fetch` (timeout=120s) returns in <4s instead of hanging 120s."""
    import hashlib
    import io
    import sqlite3
    import time

    import aiohttp
    import httpx
    from PIL import Image

    from tg_bridge.client import WeChatdClient
    from tg_bridge.core import MEDIA_FETCH_CALLBACK_PREFIX, BridgeConfig, BridgeCore
    from tg_bridge.store import Store
    from wechat_box.db_watcher import DBWatcher
    from wechat_box.sqlcipher_pool import SQLCipherPool

    acct_root = tmp_path / "xwechat_files" / "wxid_me_9999"
    db_storage = acct_root / "db_storage"
    (db_storage / "message").mkdir(parents=True)
    attach_dir = acct_root / "msg" / "attach" / "aabbccdd" / "2026-12" / "Img"
    attach_dir.mkdir(parents=True)

    tid = "wxid_sender"
    tname = f"Msg_{hashlib.md5(tid.encode()).hexdigest()}"
    img_md5 = "fedcba0987654321fedcba0987654321"

    # Build a 1280x1274 standard attach JPEG (~586 KB padded) while XML declares hdlength=1,180,328
    img_buf = io.BytesIO()
    Image.new("RGB", (1280, 1274), (60, 130, 190)).save(img_buf, format="JPEG", quality=85)
    base_jpg = img_buf.getvalue()
    # Pad trailing bytes to exact 586,448 B (valid JPEG, < 90% of 1,180,328 B -> quality='attach', is_original=False)
    attach_bytes = base_jpg + (b"\x00" * max(0, 586_448 - len(base_jpg)))
    (attach_dir / f"{img_md5}.dat").write_bytes(attach_bytes)

    img_xml = f'<msg><img md5="{img_md5}" hdlength="1180328" length="{len(attach_bytes)}" /></msg>'
    msg_db = db_storage / "message" / "message_0.db"
    conn = sqlite3.connect(msg_db)
    conn.execute(
        f'CREATE TABLE "{tname}" (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, create_time INTEGER, is_sender INTEGER, message_content TEXT)'
    )
    conn.execute(f'INSERT INTO "{tname}" VALUES (2, 770002, 3, 1798618000, 0, ?)', (img_xml,))
    conn.commit()
    conn.close()

    pool = SQLCipherPool(db_storage, keys={})
    watcher = DBWatcher(
        pool=pool,
        event_db_path=tmp_path / "events.db",
        media_root=acct_root / "msg",
        bootstrap_from_zero=True,
        media_wait_timeout=0.0,
        wait_backoff_s=(0.15, 0.25),
    )
    watcher._contacts_cache[tid] = {
        "wxid": tid,
        "alias": "",
        "nickname": "目标好友",
        "remark": "",
        "is_group": False,
    }

    # AT-SPI tree where clicking the image bubble does NOT expose a "查看原图" button and NO _h.dat is ever written
    title_state: dict[str, str | None] = {"title": "目标好友"}
    app = _build_depth22_wechat_app(title_state, session_titles=("目标好友",))
    atspi = LinuxAtspiBackend()
    atspi._atspi = _FakePyGObjectAtspiModule(app)

    class _IdleX11:
        async def click(self, *_a: Any, **_kw: Any) -> None:
            pass

        async def hotkey(self, *_a: Any) -> None:
            pass

        async def key_press(self, *_a: Any) -> None:
            pass

        async def capture_screen_png(self) -> bytes:
            return b""

    q = UIQueue(
        atspi=atspi,
        x11=_IdleX11(),  # type: ignore[arg-type]
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )
    server = WeChatdServer(
        token="secret-tok",
        watcher=watcher,
        ui_queue=q,
        atspi=atspi,
        sock_path=None,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await watcher.poll_once(force=True)
    await server.start()
    try:
        assert server.bound_port is not None
        base_url = f"http://127.0.0.1:{server.bound_port}"

        t0 = time.monotonic()
        async with aiohttp.ClientSession(headers={"Authorization": "Bearer secret-tok"}) as http:
            # Caller passes default `timeout=120.0`, yet untriggered download MUST return within < 4.5s!
            resp = await asyncio.wait_for(
                http.post(
                    f"{base_url}/v1/media/{tid}:2/fetch",
                    json={"thread_id": tid, "timeout": 120.0},
                ),
                timeout=4.5,
            )
            elapsed = time.monotonic() - t0
            body = await resp.json()

        assert resp.status == 200
        assert elapsed < 4.5
        assert body["is_original"] is False
        assert body["triggered"] is False
        assert body["quality"] == "attach"
        assert body["size"] == 586_448
        assert body["declared_size"] == 1_180_328

        # Verify TG bridge callback surfaces clear untriggered feedback + resolution + declared size & keeps retry button
        sent_files: list[dict[str, Any]] = []
        edited_msgs: list[dict[str, Any]] = []

        class _BotStub:
            async def get_me(self) -> Any:
                return SimpleNamespace(id=999999, username="test_bot")

            async def send_file(self, chat_id: int, file: Any, **kw: Any) -> Any:
                raw = file.getvalue() if hasattr(file, "getvalue") else b""
                sent_files.append({"chat_id": chat_id, "raw": raw, **kw})
                return SimpleNamespace(id=len(sent_files))

            async def edit_message(self, chat_id: int, msg_id: int, text: str, **kw: Any) -> Any:
                edited_msgs.append({"chat_id": chat_id, "msg_id": msg_id, "text": text, **kw})
                return SimpleNamespace(id=msg_id)

        cfg = BridgeConfig(
            tg_api_id=12345,
            tg_api_hash="hash",
            tg_bot_token="123:tok",
            bridge_mode="groups",
            wechatd_url=base_url,
            wechatd_token="secret-tok",
            data_dir=tmp_path / "tg_data",
        )
        store = Store(cfg.resolved_db_path)
        store.owner = 42
        store.link(tid, -100999111, "目标好友")
        wechat_client = WeChatdClient(base_url=base_url, token="secret-tok", transport=httpx.AsyncHTTPTransport())
        core = BridgeCore(cfg, store, wechat_client, _BotStub(), None)
        try:
            core._remember_unlanded_media(
                -100999111,
                77,
                msg_type="image",
                filename="photo.jpg",
                base_text="目标好友",
            )
            store.map_message(-100999111, "bot", 77, tid, f"{tid}:2", "770002")
            t_cb = time.monotonic()
            cb_res = await asyncio.wait_for(
                core.handle_media_fetch_callback(
                    f"{MEDIA_FETCH_CALLBACK_PREFIX}run",
                    sender_id=42,
                    chat_id=-100999111,
                    msg_id=77,
                ),
                timeout=4.5,
            )
            assert (time.monotonic() - t_cb) < 4.5
            assert cb_res["status"] == "delivered"
            assert cb_res["is_original"] is False
            assert "查看原图" in edited_msgs[-1]["text"]
            assert "1280×1274" in edited_msgs[-1]["text"]
            assert edited_msgs[-1].get("buttons") is not None

            # Also verify initial SSE `available=False` + auto-fetch 422 still probes late-landed `tier=full`
            # (`586,448 B` `1280x1274` attach) instead of degrading to the 150x149 thumbnail!
            thumb_buf = io.BytesIO()
            Image.new("RGB", (150, 149), (60, 130, 190)).save(thumb_buf, format="JPEG", quality=75)
            (attach_dir / f"{img_md5}_t.dat").write_bytes(thumb_buf.getvalue())
            # Simulate stale media_index row written at t+3s before `<md5>.dat` finished landing
            watcher._event_store.record_media_index(
                {
                    "msg_uid": f"{tid}:2",
                    "thread_id": tid,
                    "local_id": 2,
                    "msg_type": "image",
                    "media": {"md5": img_md5, "declared_size": 1_180_328, "hd_size": 1_180_328},
                },
                None,
                attach_dir / f"{img_md5}_t.dat",
                is_dat=0,
            )

            def _fetch_422_but_real_media_get(req: httpx.Request) -> httpx.Response:
                if req.url.path.endswith("/fetch"):
                    return httpx.Response(
                        422,
                        json={"ok": False, "error": "media_download_ui_failed", "message": "locate failed"},
                    )
                if req.url.path == f"/v1/media/{tid}:2":
                    tier_q = req.url.params.get("tier", "full")
                    resolved = watcher.resolve_media(f"{tid}:2", tier=tier_q)
                    if resolved is None:
                        return httpx.Response(404, json={"ok": False, "error": "media_not_found"})
                    return httpx.Response(
                        200,
                        content=resolved["path"].read_bytes(),
                        headers={"Content-Type": "image/jpeg"},
                    )
                return httpx.Response(200, json={"ok": True, "contacts": []})

            sent_files.clear()
            cfg_422 = BridgeConfig(
                tg_api_id=12345,
                tg_api_hash="hash",
                tg_bot_token="123:tok",
                bridge_mode="groups",
                wechatd_url="http://wechatd",
                wechatd_token="secret-tok",
                data_dir=tmp_path / "tg_data_422",
                album_window_sec=0.0,
            )
            store_422 = Store(cfg_422.resolved_db_path)
            store_422.owner = 42
            store_422.link(tid, -100999111, "目标好友")
            client_422 = WeChatdClient(
                base_url="http://wechatd",
                token="secret-tok",
                transport=httpx.MockTransport(_fetch_422_but_real_media_get),
            )
            core_422 = BridgeCore(cfg_422, store_422, client_422, _BotStub(), None)
            try:
                await core_422.handle_event(
                    {
                        "id": 99,
                        "type": "message.created",
                        "data": {
                            "thread_id": tid,
                            "msg_uid": f"{tid}:2",
                            "svr_id": "770002",
                            "is_sender": False,
                            "is_group": False,
                            "sender_name": "目标好友",
                            "msg_type": "image",
                            "media": {
                                "available": False,
                                "has_thumb": True,
                                "filename": "photo.jpg",
                                "declared_size": 1_180_328,
                                "hd_size": 1_180_328,
                                "quality": "thumb",
                                "is_original": False,
                            },
                        },
                    }
                )
                assert len(sent_files) == 1
                # Delivered the 586,448 B 1280x1274 attach file as inline Photo (NOT the 150x149 thumb!)
                assert len(sent_files[0]["raw"]) == 586_448
                assert sent_files[0]["force_document"] is False
                assert sent_files[0].get("buttons") is not None
            finally:
                await core_422.stop()
                await client_422.close()
                store_422.close()
        finally:
            await core.stop()
            await wechat_client.close()
            store.close()
    finally:
        await server.stop()
        await watcher.stop()
        pool.close()







