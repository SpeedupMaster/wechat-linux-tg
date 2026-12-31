"""TDD & end-to-end regression tests for reliable messaging during active 1-on-1 VoIP calls.

Covers:
1. Occlusion-safe clicking & X11 keyboard-focus transfer in `UIQueue` so `send_text` / `send_media`
   to the same chat or another chat (`Ctrl+F` search) never clicks or types into an overlapping VoIP window.
2. AT-SPI2 VoIP container isolation across `get_chat_workspace_root`, `read_active_chat_title`,
   `classify_ui_window_context`, `is_media_preview_window_open`, and `find_outgoing_message_bubble`.
3. Lossless `quote_prefix` degradation when a replied bubble is covered by the VoIP window (zero video
   window movement), vs automatic VoIP window relocation (staying `ABOVE`) when `/recall` requires the bubble.
4. `LinuxX11Backend.configure_voip_window` top-right docking + `--add ABOVE` + `windowraise`,
   `VoipManager.poll_once` docking for centered video/voice windows, and Openbox `rc.xml` rule precedence.
5. Cross-service E2E live video call with concurrent inbound messages, same-chat & cross-group outbound
   messages, and voice-note -> `.m4a` fallback without interrupting video/audio streams.
"""

from __future__ import annotations

import asyncio
import fnmatch
import io
import shutil
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image
from test_voip_calls import (
    FakeAtspi,
    FakeBotClient,
    FakeMTProtoAccount,
    FakeTgP2PDriver,
    FakeVoipMediaBackend,
    FakeWatcher,
    FakeX11,
    _make_main_and_voip_tree,
)

from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.store import Store
from wechat_box.atspi_tree import AtspiNode, LinuxAtspiBackend
from wechat_box.server import WeChatdServer
from wechat_box.ui.locators_chat import (
    classify_ui_window_context,
    find_outgoing_message_bubble,
    is_media_preview_window_open,
    read_active_chat_title,
)
from wechat_box.ui_queue import UIQueue
from wechat_box.voip import VOIP_VIDEO_FRAME_BYTES, VoipManager
from wechat_box.x11_input import JitterConfig, LinuxX11Backend

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_png(path: Path) -> Path:
    img = Image.new("RGB", (64, 64), (40, 160, 100))
    img.save(path, format="PNG")
    return path


def _make_wav_bytes(duration_sec: float = 2.0, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x10\x00" * int(duration_sec * sample_rate))
    return buf.getvalue()


def _point_in_rect(x: int, y: int, rect: tuple[int, int, int, int]) -> bool:
    rx, ry, rw, rh = rect
    return rw > 0 and rh > 0 and rx <= x < (rx + rw) and ry <= y < (ry + rh)


class _StackingWindowSimX11(FakeX11):
    """Simulates X11 hit-testing and per-window InputFocus with an Always-On-Top VoIP window."""

    def __init__(
        self,
        *,
        voip_bounds: tuple[int, int, int, int],
        input_bounds: tuple[int, int, int, int] = (380, 620, 820, 110),
        search_bounds: tuple[int, int, int, int] = (80, 20, 220, 32),
        initial_focus: str = "voip",
        viewport: tuple[int, int] = (1280, 800),
    ) -> None:
        super().__init__()
        self.voip_bounds = voip_bounds
        self.input_bounds = input_bounds
        self.search_bounds = search_bounds
        self.focused_window = initial_focus  # "voip" | "main"
        self.focused_widget = ""  # "composer" | "search" | "other"
        self.viewport = viewport
        self.voip_clicks: list[tuple[int, int, int]] = []
        self.voip_keys: list[Any] = []
        self.main_clicks: list[tuple[int, int, int]] = []
        self.main_keys: list[Any] = []
        self.mouse_pos: tuple[int, int] = (0, 0)
        self.clipboard_kind = ""
        self.clipboard_payload: Any = None
        self.submitted_to_composer = 0
        self.relocations: list[tuple[int, int, int, int]] = []
        self.on_main_search_submit: Any = None
        self.on_main_right_click: Any = None
        self.on_main_left_click: Any = None

    async def move_mouse(self, x: int, y: int) -> None:
        self.mouse_pos = (x, y)
        self.events.append(("move_mouse", (x, y)))

    async def set_clipboard_text(self, text: str) -> None:
        await super().set_clipboard_text(text)
        self.clipboard_kind = "text"
        self.clipboard_payload = text

    async def set_clipboard_files(self, paths: Any) -> None:
        await super().set_clipboard_files(paths)
        self.clipboard_kind = "files"
        self.clipboard_payload = [str(p) for p in paths]

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        await super().set_clipboard_png(png_bytes)
        self.clipboard_kind = "png"
        self.clipboard_payload = len(png_bytes)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        await super().click(x, y, button=button, clicks=clicks)
        self.mouse_pos = (x, y)
        if _point_in_rect(x, y, self.voip_bounds):
            self.focused_window = "voip"
            self.focused_widget = ""
            self.voip_clicks.append((x, y, button))
            return
        self.focused_window = "main"
        self.main_clicks.append((x, y, button))
        if _point_in_rect(x, y, self.input_bounds) and button == 1:
            self.focused_widget = "composer"
        elif _point_in_rect(x, y, self.search_bounds) and button == 1:
            self.focused_widget = "search"
        else:
            self.focused_widget = "other"
        if button == 3 and self.on_main_right_click is not None:
            self.on_main_right_click(x, y)
        elif button == 1 and self.on_main_left_click is not None:
            self.on_main_left_click(x, y)

    async def hotkey(self, *keys: str) -> None:
        await super().hotkey(*keys)
        combo = tuple(k.lower() for k in keys)
        if self.focused_window != "main":
            self.voip_keys.append(("hotkey", combo))
            return
        self.main_keys.append(("hotkey", combo))
        if combo == ("ctrl", "f"):
            self.focused_widget = "search"
        elif combo == ("ctrl", "v") and self.focused_widget == "search" and self.clipboard_kind == "text":
            if self.on_main_search_submit is not None:
                self.on_main_search_submit("query", str(self.clipboard_payload))

    async def key_press(self, key: str) -> None:
        await super().key_press(key)
        if self.focused_window != "main":
            self.voip_keys.append(("key_press", key))
            return
        self.main_keys.append(("key_press", key))
        if key == "Return":
            if self.focused_widget == "composer":
                self.submitted_to_composer += 1
            elif self.focused_widget == "search" and self.on_main_search_submit is not None:
                self.on_main_search_submit("confirm", str(self.clipboard_payload or ""))

    async def relocate_voip_window(
        self,
        bounds: tuple[int, int, int, int],
        avoid_bounds: tuple[int, int, int, int],
    ) -> tuple[int, int, int, int] | None:
        _, _, bw, bh = bounds
        ax, _ay, aw, _ah = avoid_bounds
        vp_w, vp_h = self.viewport
        # Move opposite horizontally from avoid_bounds
        nx = 8 if (ax + aw // 2) >= (vp_w // 2) else max(8, vp_w - bw - 8)
        ny = 8 if bh + 16 <= vp_h else 0
        self.voip_bounds = (nx, ny, bw, bh)
        self.relocations.append(self.voip_bounds)
        return self.voip_bounds


class _FocusVerifiedWatcher(FakeWatcher):
    """Confirms outbound DB rows ONLY when X11 Return actually reached the main window composer."""

    def __init__(self, sim_x11: _StackingWindowSimX11) -> None:
        super().__init__()
        self._sim = sim_x11
        self._local_ids: dict[str, int] = {}
        self._confirmed_submissions = 0

    def get_max_local_id(self, thread_id: str) -> int:
        return self._local_ids.get(thread_id, 1)

    async def wait_for_outbound_message(
        self,
        thread_id: str,
        after_local_id: int,
        timeout: float = 0.2,
    ) -> dict[str, Any] | None:
        deadline = asyncio.get_running_loop().time() + min(timeout, 0.15)
        while True:
            if self._sim.submitted_to_composer > self._confirmed_submissions:
                self._confirmed_submissions = self._sim.submitted_to_composer
                lid = after_local_id + 1
                self._local_ids[thread_id] = lid
                return {"local_id": lid, "svr_id": f"svr_{lid}", "msg_uid": f"{thread_id}:{lid}"}
            if asyncio.get_running_loop().time() >= deadline:
                return None
            await asyncio.sleep(0.01)


# ---------------------------------------------------------------------------
# 1. Occlusion-Safe Clicking & Focus Transfer (Same-Chat + Cross-Chat Ctrl+F)
# ---------------------------------------------------------------------------


async def test_send_text_and_media_during_voip_avoids_voip_window_and_transfers_focus(
    tmp_path: Path,
) -> None:
    # Active video call window at (460, 80, 360, 640) covers input_box.center == (790, 675)!
    voip_win = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(460, 80, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice", bounds=(500, 120, 120, 28)),
            AtspiNode(role="label", name="01:15", bounds=(580, 560, 80, 24)),
            AtspiNode(role="push button", name="挂断", bounds=(608, 620, 64, 64), actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=voip_win))
    atspi.allow_native_click = False  # Force real X11 coordinate clicks so hit-testing is exercised

    sim_x11 = _StackingWindowSimX11(voip_bounds=(460, 80, 360, 640), initial_focus="voip")
    watcher = _FocusVerifiedWatcher(sim_x11)
    ui = UIQueue(
        atspi=atspi,
        x11=sim_x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        db_confirm_timeout=0.2,
    )
    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher)
    ui.set_voip_active_fn(lambda: voip.has_active_call)
    if hasattr(ui, "set_voip_manager"):
        ui.set_voip_manager(voip)

    # Seed active connected call in VoipManager
    incoming = AtspiNode(
        role="dialog",
        name="视频通话",
        bounds=(460, 80, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="接受", bounds=(700, 620, 64, 64), actions=["click"]),
        ],
    )
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=incoming)
    await voip.poll_once()
    atspi.allow_native_click = True
    await voip.answer()
    atspi.allow_native_click = False
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=voip_win)
    await voip.poll_once()
    sim_x11.voip_clicks.clear()
    sim_x11.voip_keys.clear()
    sim_x11.focused_window = "voip"
    sim_x11.focused_widget = ""

    # 1a. Same-chat send_text while centered VoIP window covers input_box.center (790, 675)
    res_txt = await ui.send_text("wxid_alice", "边打视频边发消息")
    assert res_txt["ok"] is True
    assert sim_x11.voip_clicks == []
    assert sim_x11.voip_keys == []
    assert not _point_in_rect(sim_x11.mouse_pos[0], sim_x11.mouse_pos[1], sim_x11.voip_bounds)

    # 1b. Same-chat send_media while 720p portrait VoIP window (552, 8, 720, 1280) covers right side of input_box
    voip_720 = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(552, 8, 720, 1280),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="01:20"),
            AtspiNode(role="push button", name="挂断", bounds=(880, 1180, 64, 64)),
        ],
    )
    sim_x11.viewport = (1280, 1322)
    sim_x11.voip_bounds = (552, 8, 720, 1280)
    sim_x11.focused_window = "voip"
    sim_x11.focused_widget = ""
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=voip_720)
    await voip.poll_once()

    img_file = _make_png(tmp_path / "chart.png")
    res_img = await ui.send_media("wxid_alice", "image", img_file)
    assert res_img["ok"] is True
    assert sim_x11.voip_clicks == []
    assert sim_x11.voip_keys == []

    # 1c. Cross-chat send_text via Ctrl+F search while VoIP window initially holds X11 InputFocus
    sim_x11.viewport = (1280, 800)
    top_right_voip = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(912, 8, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="01:35"),
            AtspiNode(role="push button", name="挂断", bounds=(1060, 560, 64, 64)),
        ],
    )
    sim_x11.voip_bounds = (912, 8, 360, 640)
    sim_x11.focused_window = "voip"
    sim_x11.focused_widget = ""
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=top_right_voip)
    await voip.poll_once()

    def _on_search(stage: str, query: str) -> None:
        if stage == "query" and "张三" in query:
            cand_list = AtspiNode(
                role="list",
                name="搜索结果",
                bounds=(80, 56, 220, 120),
                children=[
                    AtspiNode(role="list item", name="张三", text="张三", bounds=(80, 88, 220, 40)),
                ],
            )
            tree = _make_main_and_voip_tree("Alice", voip_window=top_right_voip)
            tree.children.append(cand_list)
            atspi.root = tree
        elif stage == "confirm":
            atspi.root = _make_main_and_voip_tree("张三", voip_window=top_right_voip)

    def _on_left_click(cx: int, cy: int) -> None:
        if _point_in_rect(cx, cy, (80, 88, 220, 40)):
            atspi.root = _make_main_and_voip_tree("张三", voip_window=top_right_voip)

    sim_x11.on_main_search_submit = _on_search
    sim_x11.on_main_left_click = _on_left_click

    res_cross = await ui.send_text("wxid_bob", "通话期间给张三发消息")
    assert res_cross["ok"] is True
    assert sim_x11.voip_clicks == []
    assert sim_x11.voip_keys == [], f"Keystrokes leaked to VoIP window: {sim_x11.voip_keys}"


# ---------------------------------------------------------------------------
# 2. AT-SPI2 VoIP Container Isolation Across Chat Locators & Workspace Root
# ---------------------------------------------------------------------------


def test_atspi_chat_locators_and_workspace_root_isolate_voip_window_nodes() -> None:
    # Case A: Top-right VoIP dialog with right-side labels & "挂断" button at (1060, 560)
    voip_dialog = AtspiNode(
        role="dialog",
        name="视频通话",
        bounds=(912, 8, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice", text="Alice", bounds=(940, 24, 120, 26)),
            AtspiNode(role="label", name="00:42", text="00:42", bounds=(1040, 480, 80, 24)),
            AtspiNode(role="push button", name="挂断", bounds=(1060, 560, 64, 64)),
        ],
    )
    real_outgoing_bubble = AtspiNode(
        role="list item",
        name="收到请回复",
        text="收到请回复",
        bounds=(860, 320, 160, 40),
    )
    tree_a = _make_main_and_voip_tree(
        "项目群 (8)",
        voip_window=voip_dialog,
        extra_chat_bubbles=[real_outgoing_bubble],
    )
    assert classify_ui_window_context(tree_a) == "main_window"
    found_bubble = find_outgoing_message_bubble(tree_a, outbound_offset=0)
    assert found_bubble is not None
    assert found_bubble.display_text == "收到请回复"

    # Case B: Secondary VoIP window named "微信" (smaller than main window, active) at x=330 (< chat title x=410)
    main_frame = AtspiNode(
        role="window",
        name="微信",
        bounds=(0, 0, 1280, 800),
        children=[
            AtspiNode(role="push button", name="聊天", bounds=(10, 80, 40, 40)),
            AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
            AtspiNode(role="label", name="项目群 (8)", text="项目群 (8)", bounds=(410, 22, 240, 30)),
            AtspiNode(
                role="text",
                name="输入消息",
                bounds=(380, 620, 820, 110),
                states=frozenset({"visible", "editable"}),
            ),
        ],
    )
    voip_secondary_win = AtspiNode(
        role="window",
        name="微信",
        bounds=(330, 12, 360, 640),
        states=frozenset({"visible", "showing", "active"}),
        children=[
            AtspiNode(role="label", name="Alice", text="Alice", bounds=(340, 22, 120, 26)),
            AtspiNode(role="label", name="00:19", text="00:19", bounds=(450, 480, 80, 24)),
            AtspiNode(role="push button", name="挂断", bounds=(478, 560, 64, 64)),
        ],
    )
    tree_b = AtspiNode(
        role="application",
        name="wechat",
        bounds=(0, 0, 1280, 800),
        children=[main_frame, voip_secondary_win],
    )
    assert read_active_chat_title(tree_b) == "项目群 (8)"
    assert is_media_preview_window_open(tree_b) is False
    assert classify_ui_window_context(tree_b) == "main_window"

    # Case C: LinuxAtspiBackend.get_chat_workspace_root prunes role="dialog" VoIP windows too
    class _FakeAcc:
        def __init__(
            self,
            role: str,
            name: str,
            bounds: tuple[int, int, int, int] = (0, 0, 1280, 800),
            children: list[_FakeAcc] | None = None,
        ) -> None:
            self._role = role
            self._name = name
            self._bounds = bounds
            self._children = children or []

        def get_role_name(self) -> str:
            return self._role

        def get_name(self) -> str:
            return self._name

        def get_description(self) -> str:
            return ""

        def get_text_iface(self) -> Any:
            return None

        def get_state_set(self) -> Any:
            return SimpleNamespace(get_states=lambda: ["visible", "showing"])

        def get_component_iface(self) -> Any:
            x, y, w, h = self._bounds
            return SimpleNamespace(get_extents=lambda _c: SimpleNamespace(x=x, y=y, width=w, height=h))

        def get_action_iface(self) -> Any:
            return None

        def get_child_count(self) -> int:
            return len(self._children)

        def get_child_at_index(self, idx: int) -> _FakeAcc:
            return self._children[idx]

    app_acc = _FakeAcc(
        "application",
        "wechat",
        children=[
            _FakeAcc(
                "frame",
                "微信",
                (0, 0, 1280, 800),
                children=[_FakeAcc("label", "项目群 (8)", (410, 22, 240, 30))],
            ),
            _FakeAcc(
                "dialog",
                "视频通话",
                (912, 8, 360, 640),
                children=[_FakeAcc("label", "Alice", (940, 24, 120, 26))],
            ),
        ],
    )
    be = LinuxAtspiBackend()
    be._atspi = SimpleNamespace(
        CoordType=SimpleNamespace(SCREEN=0),
        state_get_name=lambda s: s,
        get_desktop=lambda _i: _FakeAcc("desktop", "root", children=[app_acc]),
    )
    ws_root = be.get_chat_workspace_root()
    assert ws_root is not None
    child_names = [c.name for c in ws_root.children]
    assert child_names == ["微信"]


# ---------------------------------------------------------------------------
# 3. Occluded Bubble: Native Quote Degrades Cleanly vs Revoke Relocates VoIP
# ---------------------------------------------------------------------------


async def test_occluded_bubble_native_quote_degrades_cleanly_while_revoke_relocates_voip_window() -> None:
    voip_top_right = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(912, 8, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice", bounds=(960, 80, 120, 28)),
            AtspiNode(role="label", name="02:10", bounds=(1040, 500, 80, 24)),
            AtspiNode(role="push button", name="挂断", bounds=(1060, 560, 64, 64), actions=["click"]),
        ],
    )
    occluded_bubble = AtspiNode(
        role="list item",
        name="刚才那句话",
        text="刚才那句话",
        bounds=(1020, 420, 140, 40),
    )
    atspi = FakeAtspi(
        _make_main_and_voip_tree(
            "Alice",
            voip_window=voip_top_right,
            extra_chat_bubbles=[occluded_bubble],
        )
    )
    atspi.allow_native_click = False
    sim_x11 = _StackingWindowSimX11(voip_bounds=(912, 8, 360, 640), initial_focus="voip")

    class _QuoteRevokeWatcher(_FocusVerifiedWatcher):
        def __init__(self) -> None:
            super().__init__(sim_x11)
            self.revoked_confirmed = False

        def inspect_target_message(
            self,
            thread_id: str,
            *,
            msg_uid: str = "",
            svr_id: str = "",
        ) -> dict[str, Any]:
            return {
                "thread_id": thread_id,
                "msg_uid": msg_uid or "wxid_alice:5",
                "svr_id": svr_id or "5005",
                "local_id": 5,
                "msg_type": "text",
                "is_outbound": True,
                "text": "刚才那句话",
                "side_offset": 0,
                "total_offset": 0,
            }

        def inspect_revocable_message(
            self,
            thread_id: str,
            *,
            msg_uid: str = "",
            svr_id: str = "",
        ) -> dict[str, Any]:
            _ = (thread_id, msg_uid, svr_id)
            return {
                "local_id": 5,
                "svr_id": "5005",
                "msg_type": "text",
                "text": "刚才那句话",
                "eligible": True,
                "outbound_offset": 0,
            }

        async def wait_for_revoke_confirm(self, *_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
            return {"local_id": 6} if self.revoked_confirmed else None

    watcher = _QuoteRevokeWatcher()
    ui = UIQueue(
        atspi=atspi,
        x11=sim_x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        db_confirm_timeout=0.2,
    )
    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher)
    ui.set_voip_active_fn(lambda: voip.has_active_call)
    if hasattr(ui, "set_voip_manager"):
        ui.set_voip_manager(voip)

    # Seed connected call at (912, 8, 360, 640)
    voip._current = voip._current  # ensure initialized via dial/inbound
    in_dialog = AtspiNode(
        role="dialog",
        name="视频通话",
        bounds=(912, 8, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="接受", bounds=(1100, 560, 64, 64), actions=["click"]),
        ],
    )
    atspi.root = _make_main_and_voip_tree("Alice", voip_window=in_dialog)
    await voip.poll_once()
    atspi.allow_native_click = True
    await voip.answer()
    atspi.allow_native_click = False
    atspi.root = _make_main_and_voip_tree(
        "Alice",
        voip_window=voip_top_right,
        extra_chat_bubbles=[occluded_bubble],
    )
    await voip.poll_once()
    sim_x11.voip_clicks.clear()
    sim_x11.relocations.clear()

    # Part A: Reply to occluded bubble -> degrades to quote_prefix WITHOUT right-clicking or moving VoIP window!
    res_q = await ui.send_text(
        "wxid_alice",
        "补充说明",
        quote_prefix="「我：刚才那句话」",
        reply_msg_uid="wxid_alice:5",
    )
    assert res_q["ok"] is True
    assert res_q["native_quote"] is False
    assert sim_x11.voip_clicks == []
    assert sim_x11.relocations == []
    assert sim_x11.clipboard_payload == "「我：刚才那句话」\n补充说明"

    # Part B: Revoke that same occluded bubble -> slides VoIP window out of the way (staying ABOVE) & right-clicks!
    def _on_right_click(rx: int, ry: int) -> None:
        if _point_in_rect(rx, ry, (1020, 420, 140, 40)):
            relocated_voip = AtspiNode(
                role="window",
                name="视频通话",
                bounds=sim_x11.voip_bounds,
                children=voip_top_right.children,
            )
            popup = AtspiNode(
                role="popup menu",
                name="menu",
                bounds=(980, 450, 100, 44),
                children=[
                    AtspiNode(role="menu item", name="撤回", bounds=(985, 456, 90, 30)),
                ],
            )
            atspi.root = _make_main_and_voip_tree(
                "Alice",
                voip_window=relocated_voip,
                extra_chat_bubbles=[occluded_bubble, popup],
            )

    def _on_menu_click(lx: int, ly: int) -> None:
        if _point_in_rect(lx, ly, (985, 456, 90, 30)):
            watcher.revoked_confirmed = True

    sim_x11.on_main_right_click = _on_right_click
    sim_x11.on_main_left_click = _on_menu_click

    rev_res = await ui.revoke_message("wxid_alice", msg_uid="wxid_alice:5")
    assert rev_res["ok"] is True
    assert rev_res["revoked"] is True
    assert sim_x11.voip_clicks == []
    assert len(sim_x11.relocations) == 1
    assert voip.current_call is not None
    assert voip.current_call.window_bounds == sim_x11.voip_bounds


# ---------------------------------------------------------------------------
# 4. X11 Top-Right + ABOVE Docking, VoipManager Poll & Openbox Rule Precedence
# ---------------------------------------------------------------------------


def _eval_openbox_rules(
    rc_path: Path,
    *,
    wm_class: str,
    title: str,
    win_type: str = "normal",
) -> dict[str, str]:
    """Evaluate Openbox 3.4 `<applications>` rules top-to-bottom (later matches override)."""
    ns = {"ob": "http://openbox.org/3.4/rc"}
    tree = ET.parse(rc_path)
    props: dict[str, str] = {}
    for app in tree.findall(".//ob:applications/ob:application", ns):
        cls_pat = app.attrib.get("class")
        title_pat = app.attrib.get("title")
        type_pat = app.attrib.get("type")
        if cls_pat is not None and not fnmatch.fnmatchcase(wm_class, cls_pat):
            continue
        if title_pat is not None and not fnmatch.fnmatchcase(title, title_pat):
            continue
        if type_pat is not None and not fnmatch.fnmatchcase(win_type, type_pat):
            continue
        for tag in ("decor", "maximized", "layer", "focus"):
            el = app.find(f"ob:{tag}", ns)
            if el is not None and el.text:
                props[tag] = el.text.strip()
        pos = app.find("ob:position", ns)
        if pos is not None:
            x_el = pos.find("ob:x", ns)
            y_el = pos.find("ob:y", ns)
            if x_el is not None and x_el.text:
                props["x"] = x_el.text.strip()
            if y_el is not None and y_el.text:
                props["y"] = y_el.text.strip()
    return props


async def test_x11_top_right_above_dock_voip_poll_and_openbox_rule_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Part A: LinuxX11Backend.configure_voip_window docks top-right (912, 8) and sets ABOVE + windowraise
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/xdotool" if name == "xdotool" else None)
    x11 = LinuxX11Backend(display=":1", viewport=(1280, 800), use_xtest=False)
    ran_cmds: list[list[str]] = []

    async def _fake_run_cmd(cmd: list[str], **_kw: Any) -> bytes:
        ran_cmds.append(list(cmd))
        if cmd[:2] == ["xdotool", "search"]:
            return b"10001\n10002\n"
        if cmd[:2] == ["xdotool", "getwindowgeometry"]:
            wid = cmd[-1]
            if wid == "10001":
                return b"X=0\nY=0\nWIDTH=1280\nHEIGHT=800\n"
            return b"X=460\nY=80\nWIDTH=360\nHEIGHT=640\n"
        return b""

    monkeypatch.setattr(x11, "_run_cmd", _fake_run_cmd)
    docked = await x11.configure_voip_window((460, 80, 360, 640), 360, 640)
    assert docked == (912, 8, 360, 640)
    state_cmd = ran_cmds[-1]
    assert "--add" in state_cmd and "ABOVE" in state_cmd
    assert "windowraise" in state_cmd

    # Relocating away from a right-side bubble (1020, 420, 140, 40) slides VoIP to top-left (8, 8) keeping ABOVE
    async def _fake_run_cmd_docked(cmd: list[str], **_kw: Any) -> bytes:
        ran_cmds.append(list(cmd))
        if cmd[:2] == ["xdotool", "search"]:
            return b"10001\n10002\n"
        if cmd[:2] == ["xdotool", "getwindowgeometry"]:
            wid = cmd[-1]
            if wid == "10001":
                return b"X=0\nY=0\nWIDTH=1280\nHEIGHT=800\n"
            return b"X=912\nY=8\nWIDTH=360\nHEIGHT=640\n"
        return b""

    monkeypatch.setattr(x11, "_run_cmd", _fake_run_cmd_docked)
    relocated = await x11.relocate_voip_window((912, 8, 360, 640), (1020, 420, 140, 40))
    assert relocated == (8, 8, 360, 640)
    reloc_cmd = ran_cmds[-1]
    assert "--add" in reloc_cmd and "ABOVE" in reloc_cmd
    assert "windowraise" in reloc_cmd

    # Part B: VoipManager.poll_once docks centered video AND centered voice windows once connected
    configured: list[tuple[tuple[int, int, int, int], int, int]] = []

    class _DockTrackingX11(FakeX11):
        async def configure_voip_window(
            self,
            bounds: tuple[int, int, int, int],
            target_width: int,
            target_height: int,
        ) -> tuple[int, int, int, int] | None:
            configured.append((bounds, target_width, target_height))
            return (1280 - target_width - 8, 8, target_width, target_height)

    for media_kind, win_name, init_bounds in (
        ("video", "视频通话", (460, 80, 360, 640)),
        ("voice", "语音通话", (460, 120, 360, 560)),
    ):
        configured.clear()
        watcher = FakeWatcher()
        in_win = AtspiNode(
            role="dialog",
            name=win_name,
            bounds=init_bounds,
            children=[
                AtspiNode(role="label", name="Alice"),
                AtspiNode(role="label", name=f"邀请你{win_name}"),
                AtspiNode(role="push button", name="接受", actions=["click"]),
            ],
        )
        atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=in_win))
        ui = UIQueue(
            atspi=atspi,
            x11=_DockTrackingX11(),
            watcher=watcher,
            jitter=JitterConfig(enabled=False),
            switch_settle_sec=0.0,
        )
        sup = SimpleNamespace(is_wechat_running=True, config=SimpleNamespace(display=":1", vnc_geometry="1280x800"))
        voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher, supervisor=sup, video_quality="360p")
        await voip.poll_once()
        await voip.answer()
        conn_children = [
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="00:03"),
            AtspiNode(role="push button", name="挂断", actions=["click"]),
        ]
        if media_kind == "video":
            conn_children.append(AtspiNode(role="push button", name="切到语音", actions=["click"]))
        atspi.root = _make_main_and_voip_tree(
            "Alice",
            voip_window=AtspiNode(role="window", name=win_name, bounds=init_bounds, children=conn_children),
        )
        await voip.poll_once()
        assert len(configured) == 1, f"Expected centered {media_kind} window to dock top-right"
        assert voip.current_call is not None
        assert voip.current_call.window_bounds[0] == 912

    # Part C: Openbox rc.xml top-to-bottom rule evaluation keeps VoIP windows ABOVE & top-right (-8, 8)
    rc_path = REPO_ROOT / "docker" / "openbox" / "rc.xml"
    main_props = _eval_openbox_rules(rc_path, wm_class="wechat", title="微信", win_type="normal")
    assert main_props.get("maximized") in {"true", "yes"}
    assert main_props.get("layer", "normal") == "normal"

    for voip_title in ("视频通话", "视频聊天", "语音通话", "语音聊天", "VoIP", "Video Call", "Voice Call", "来电"):
        v_props = _eval_openbox_rules(rc_path, wm_class="wechat", title=voip_title, win_type="normal")
        assert v_props.get("layer") == "above", f"{voip_title} missing <layer>above</layer>: {v_props}"
        assert v_props.get("maximized") == "no"
        assert v_props.get("x") == "-8", f"{voip_title} x not docked top-right: {v_props}"
        assert v_props.get("y") == "8", f"{voip_title} y not docked top-right: {v_props}"


# ---------------------------------------------------------------------------
# 5. End-to-End Live Video Call + Concurrent Bidirectional Messaging
# ---------------------------------------------------------------------------


async def test_e2e_video_call_live_streaming_with_concurrent_same_chat_other_chat_and_voice_note(
    tmp_path: Path,
) -> None:
    voip_ring = AtspiNode(
        role="dialog",
        name="视频通话",
        bounds=(460, 80, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="接受", bounds=(700, 580, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="挂断", bounds=(520, 580, 64, 64), actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=voip_ring))
    sim_x11 = _StackingWindowSimX11(voip_bounds=(460, 80, 360, 640), initial_focus="voip")
    watcher = _FocusVerifiedWatcher(sim_x11)

    ui = UIQueue(
        atspi=atspi,
        x11=sim_x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
        db_confirm_timeout=0.4,
    )
    dl_pcm = b"\x31\x13" * 480
    dl_i420 = b"\x6a" * VOIP_VIDEO_FRAME_BYTES
    fake_media = FakeVoipMediaBackend(downlink_audio=[dl_pcm], downlink_video=[dl_i420])
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_mic_ready=True,
        virtual_spk_ready=True,
        virtual_cam_ready=False,
        resolved_v4l2_device="",
        config=SimpleNamespace(display=":1", vnc_geometry="1280x800"),
    )
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: fake_media,
    )
    ui.set_voip_active_fn(lambda: voip.has_active_call)
    if hasattr(ui, "set_voip_manager"):
        ui.set_voip_manager(voip)

    server = WeChatdServer(
        token="coexist-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        supervisor=fake_sup,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "bridge.db")
    owner_id = 10001
    alice_tg_chat = -20001
    group_tg_chat = -20002
    store.owner = owner_id
    store.link("wxid_alice", alice_tg_chat, "Alice")
    store.link("998877@chatroom", group_tg_chat, "项目群")

    bot = FakeBotClient()
    driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="coexist-tok")
    core = BridgeCore(
        config=BridgeConfig(
            tg_api_id=1,
            tg_api_hash="h",
            tg_bot_token="1:A",
            data_dir=tmp_path,
            call_relay_enabled=True,
        ),
        store=store,
        wechat=client,
        bot=bot,
        user=FakeMTProtoAccount(owner_id, username="owner", phone="15550001111"),
        relay=FakeMTProtoAccount(20002, username="relay", phone="15550002222"),
        user_authorized=True,
        relay_authorized=True,
        call_driver=driver,
    )
    sse_task = asyncio.create_task(core.run_sse_loop())

    try:
        # 1. Start and connect the 1-on-1 video call with Alice
        await voip.poll_once()
        await asyncio.wait_for(driver.connected_event.wait(), timeout=3.0)
        await asyncio.wait_for(driver.video_received_event.wait(), timeout=3.0)

        voip_connected = AtspiNode(
            role="window",
            name="视频通话",
            bounds=(460, 80, 360, 640),
            children=[
                AtspiNode(role="label", name="Alice"),
                AtspiNode(role="label", name="00:10"),
                AtspiNode(role="push button", name="挂断", bounds=(608, 620, 64, 64), actions=["click"]),
                AtspiNode(role="push button", name="切到语音", bounds=(500, 620, 64, 64), actions=["click"]),
            ],
        )
        atspi.allow_native_click = False
        atspi.root = _make_main_and_voip_tree("Alice", voip_window=voip_connected)
        await voip.poll_once()
        sim_x11.voip_clicks.clear()
        sim_x11.voip_keys.clear()
        sim_x11.focused_window = "voip"
        sim_x11.focused_widget = ""

        def _on_search(stage: str, query: str) -> None:
            if stage == "confirm" and "项目群" in query:
                atspi.root = _make_main_and_voip_tree("项目群 (8)", voip_window=voip_connected)
            elif stage == "confirm" and "Alice" in query:
                atspi.root = _make_main_and_voip_tree("Alice", voip_window=voip_connected)

        sim_x11.on_main_search_submit = _on_search

        # 2. Inbound WeChat message from Alice during the video call -> arrives on Telegram
        watcher.emit_event(
            "message.created",
            {
                "msg_uid": "wxid_alice:99",
                "svr_id": "990099",
                "local_id": 99,
                "thread_id": "wxid_alice",
                "sender_id": "wxid_alice",
                "sender_name": "Alice",
                "is_sender": False,
                "is_group": False,
                "msg_type": "text",
                "text": "能听到我说话吗？链接发你了",
                "timestamp": 1700000000,
            },
        )
        for _ in range(40):
            if any("链接发你了" in m["text"] and m["chat_id"] == alice_tg_chat for m in bot.sent):
                break
            await asyncio.sleep(0.03)
        assert any("链接发你了" in m["text"] and m["chat_id"] == alice_tg_chat for m in bot.sent)

        # 3. Outbound TG text message to Alice (same chat) during the video call
        out_same = await core.handle_tg_outgoing(
            tg_chat=alice_tg_chat,
            tg_msg_id=301,
            text="听得很清楚，画面也很稳！",
        )
        assert out_same is not None and out_same["ok"] is True

        # 4. Outbound TG text message to another group ("项目群") during the video call
        out_grp = await core.handle_tg_outgoing(
            tg_chat=group_tg_chat,
            tg_msg_id=302,
            text="我正在通话，稍后回复大家",
        )
        assert out_grp is not None and out_grp["ok"] is True

        # 5. Outbound TG voice note to Alice during the video call -> auto-degrades to .m4a file via send_media!
        wav_2s = _make_wav_bytes(2.0)

        async def _fake_m4a(_raw: bytes, fmt: str = "m4a", **_kw: Any) -> tuple[bytes, str]:
            return b"FAKE_M4A_AUDIO", f"voice.{fmt}"

        with (
            patch("tg_bridge.media._run_subprocess", new=AsyncMock(return_value=wav_2s)),
            patch("tg_bridge.core.tg_voice_to_audio_file", side_effect=_fake_m4a),
        ):
            out_voice = await core.handle_tg_outgoing(
                tg_chat=alice_tg_chat,
                tg_msg_id=303,
                media_kind="voice",
                media_bytes=b"OggS_voice_during_call",
                voice_duration=2.0,
            )
        assert out_voice is not None and out_voice["ok"] is True
        assert sim_x11.clipboard_kind == "files"
        assert any(p.endswith("voice.m4a") for p in sim_x11.clipboard_payload)

        # 6. Zero clicks or keystrokes hit the VoIP window, and the video call is STILL connected & streaming!
        assert sim_x11.voip_clicks == []
        assert sim_x11.voip_keys == []
        assert voip.has_active_call is True
        assert core.calls.active_session is not None
        assert core.calls.active_session.wx_state == "connected"

        await driver.simulate_owner_mic(owner_id, b"\x42\x24" * 480)
        await asyncio.wait_for(fake_media.uplink_audio_event.wait(), timeout=2.0)
        assert fake_media.uplink_audio[-1] == b"\x42\x24" * 480
    finally:
        await core.stop()
        sse_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sse_task
        await client.close()
        await server.stop()
        store.close()
