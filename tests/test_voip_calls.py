"""Unit, protocol, and end-to-end integration tests for 1-on-1 VoIP voice/video call bridging.

Covers:
- Dual isolated PulseAudio null-sinks (`wx_spk -> wx_mic` vs `wx_voip_out`) preventing VoIP echo loopback
- AT-SPI2 1-on-1 VoIP dial button lookup, VoIP window state classification, anti-history-bubble false-positive guard,
  group conference rejection (`is_group_call=True`), and Pillow red/green circular button visual fallback
- `UIQueue` active-VoIP hold-to-talk guard (501 fallback), strict 1-on-1 enforcement, and anti-wrong-chat 409 check
- `VoipManager` + `WeChatdServer` `/v1/calls/*` REST control, SSE events (`call.offered`, `call.updated`, `call.ended`),
  and full-duplex binary WebSocket media streaming (`PCM16LE 960B` + `640x360 I420`)
- `tg_bridge` `/login relay` anti-self-bind validation, dynamic caller-ID contact sync, inbound native TG P2P ringing,
  answer/decline/hangup/mute sync, and outbound `/call` + `/vcall` + `/hangup` end-to-end media flow
"""

from __future__ import annotations

import asyncio
import io
import time
import wave
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image, ImageDraw

from tg_bridge.calls import (
    CALL_CALLBACK_PREFIX,
    VOIP_AUDIO_FRAME_BYTES,
    VOIP_KIND_AUDIO,
    VOIP_KIND_VIDEO,
    VOIP_VIDEO_HEIGHT,
    VOIP_VIDEO_WIDTH,
)
from tg_bridge.calls import (
    pack_voip_frame as tg_pack_frame,
)
from tg_bridge.calls import (
    unpack_voip_frame as tg_unpack_frame,
)
from tg_bridge.client import WeChatdClient
from tg_bridge.core import BridgeConfig, BridgeCore
from tg_bridge.login import RELAY_NUMPAD_PREFIX
from tg_bridge.store import Store
from wechat_box.atspi_tree import (
    AtspiNode,
    find_voip_action_buttons_pillow,
    find_voip_dial_button,
    inspect_voip_window,
)
from wechat_box.process import build_pulseaudio_setup_commands, sanitize_wechat_env
from wechat_box.server import WeChatdServer
from wechat_box.ui_queue import UIQueue, UIQueueError
from wechat_box.voip import (
    VOIP_VIDEO_FRAME_BYTES,
    VoipManager,
    clamp_x11_grab_region,
    pack_voip_frame,
    unpack_voip_frame,
)
from wechat_box.x11_input import JitterConfig

# ---------------------------------------------------------------------------
# Fakes & Test Fixtures
# ---------------------------------------------------------------------------


def _make_voip_screen_png(
    *,
    with_accept: bool = True,
    with_hangup: bool = True,
    size: tuple[int, int] = (480, 640),
) -> bytes:
    img = Image.new("RGB", size, (28, 30, 34))
    draw = ImageDraw.Draw(img)
    if with_hangup:
        # Red circular Reject/Hangup button (#FA5151)
        draw.ellipse((110, 490, 174, 554), fill=(250, 81, 81))
    if with_accept:
        # Green circular Accept button (#07C160)
        draw.ellipse((306, 490, 370, 554), fill=(7, 193, 96))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_main_and_voip_tree(
    active_chat_title: str = "Alice",
    *,
    voip_window: AtspiNode | None = None,
    include_dial_buttons: bool = True,
    extra_chat_bubbles: list[AtspiNode] | None = None,
) -> AtspiNode:
    children: list[AtspiNode] = [
        AtspiNode(role="push button", name="聊天", bounds=(10, 80, 40, 40)),
        AtspiNode(role="push button", name="通讯录", bounds=(10, 140, 40, 40)),
        AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
        AtspiNode(role="label", name=active_chat_title, text=active_chat_title, bounds=(380, 22, 260, 30)),
        AtspiNode(
            role="text",
            name="输入消息",
            bounds=(380, 620, 820, 110),
            states=frozenset({"visible", "editable"}),
        ),
        AtspiNode(role="push button", name="发送(S)", bounds=(1150, 740, 80, 34)),
        AtspiNode(role="push button", name="按住说话", bounds=(1060, 740, 70, 34)),
    ]
    if include_dial_buttons:
        children.extend(
            [
                AtspiNode(role="push button", name="语音聊天", bounds=(1110, 585, 32, 32), actions=["click"]),
                AtspiNode(role="push button", name="视频聊天", bounds=(1155, 585, 32, 32), actions=["click"]),
            ]
        )
    if extra_chat_bubbles:
        children.extend(extra_chat_bubbles)
    if voip_window is not None:
        children.append(voip_window)
    return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=children)


class FakeAtspi:
    def __init__(self, root: AtspiNode | None = None) -> None:
        self.root = root
        self.clicked: list[str] = []
        self.allow_native_click = True
        self.on_click: Callable[[AtspiNode], None] | None = None

    def get_wechat_root(self) -> AtspiNode | None:
        return self.root

    def click_node(self, node: AtspiNode) -> bool:
        if not self.allow_native_click:
            return False
        self.clicked.append(node.display_text)
        if self.on_click is not None:
            self.on_click(node)
        return True


class FakeX11:
    def __init__(self, screen_png: bytes | None = None) -> None:
        self.events: list[tuple[str, Any]] = []
        self.screen_png = screen_png or _make_voip_screen_png()

    async def set_clipboard_text(self, text: str) -> None:
        self.events.append(("clipboard_text", text))

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        self.events.append(("clipboard_png", len(png_bytes)))

    async def set_clipboard_files(self, paths: Any) -> None:
        self.events.append(("clipboard_files", [str(p) for p in paths]))

    async def hotkey(self, *keys: str) -> None:
        self.events.append(("hotkey", tuple(keys)))

    async def key_press(self, key: str) -> None:
        self.events.append(("key_press", key))

    async def type_text(self, text: str) -> None:
        self.events.append(("type_text", text))

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        self.events.append(("click", (x, y, button, clicks)))

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        self.events.append(("mouse_down", (x, y, button)))

    async def mouse_up(self, *, button: int = 1) -> None:
        self.events.append(("mouse_up", button))

    async def key_down(self, key: str) -> None:
        self.events.append(("key_down", key))

    async def key_up(self, key: str) -> None:
        self.events.append(("key_up", key))

    async def capture_screen_png(self) -> bytes:
        return self.screen_png


class FakeWatcher:
    def __init__(self) -> None:
        self.self_wxid = "wxid_self"
        self.self_nickname = "Me"
        self.is_ready = True
        self._events: list[dict[str, Any]] = []
        self._cond = asyncio.Condition()
        self.contacts: list[dict[str, Any]] = [
            {
                "wxid": "wxid_alice",
                "remark": "Alice",
                "nickname": "Alice Wonderland",
                "alias": "alice_wx",
                "is_group": False,
                "is_official_account": False,
            },
            {
                "wxid": "wxid_bob",
                "remark": "张三",
                "nickname": "Bob",
                "alias": "zhangsan",
                "is_group": False,
                "is_official_account": False,
            },
            {
                "wxid": "998877@chatroom",
                "remark": "",
                "nickname": "项目群",
                "alias": "",
                "is_group": True,
                "is_official_account": False,
            },
            {
                "wxid": "gh_daily",
                "remark": "",
                "nickname": "日报公众号",
                "alias": "",
                "is_group": False,
                "is_official_account": True,
            },
        ]

    def get_contacts(self) -> list[dict[str, Any]]:
        return list(self.contacts)

    def resolve_contact_target(self, thread_id: str) -> dict[str, Any] | None:
        for c in self.contacts:
            if c["wxid"] == thread_id:
                title = c["remark"] or c["nickname"] or thread_id
                return {
                    "wxid": thread_id,
                    "is_group": c["is_group"],
                    "search_term": title,
                    "expected_titles": [title],
                }
        return None

    def get_max_local_id(self, _thread_id: str) -> int:
        return 1

    def emit_event(self, event_type: str, data: dict[str, Any]) -> dict[str, Any]:
        ev = {
            "id": len(self._events) + 1,
            "type": event_type,
            "timestamp": int(time.time()),
            "data": data,
        }
        self._events.append(ev)
        return ev

    def get_events_after(self, cursor: int, limit: int = 200) -> list[dict[str, Any]]:
        return [e for e in self._events if int(e["id"]) > cursor][:limit]

    async def wait_for_events(self, cursor: int, timeout: float = 1.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            ready = self.get_events_after(cursor)
            if ready:
                return ready
            await asyncio.sleep(0.02)
        return []


class FakeVoipMediaBackend:
    """In-memory full-duplex VoIP media backend for deterministic WebSocket streaming tests."""

    def __init__(self, *, downlink_audio: list[bytes], downlink_video: list[bytes]) -> None:
        self.downlink_audio = list(downlink_audio)
        self.downlink_video = list(downlink_video)
        self.uplink_audio: list[bytes] = []
        self.uplink_video: list[tuple[int, int, int, bytes]] = []
        self.closed = False
        self.uplink_audio_event = asyncio.Event()
        self.uplink_video_event = asyncio.Event()

    async def iter_downlink_audio(self) -> AsyncIterator[bytes]:
        for chunk in self.downlink_audio:
            yield chunk
            await asyncio.sleep(0.01)
        while not self.closed:
            await asyncio.sleep(0.05)

    async def write_uplink_audio(self, pcm_bytes: bytes) -> None:
        self.uplink_audio.append(pcm_bytes)
        self.uplink_audio_event.set()

    async def iter_downlink_video(
        self,
        _bounds_fn: Callable[[], tuple[int, int, int, int]],
    ) -> AsyncIterator[tuple[int, int, bytes]]:
        for item in self.downlink_video:
            if isinstance(item, tuple):
                yield item
            else:
                yield (VOIP_VIDEO_WIDTH, VOIP_VIDEO_HEIGHT, item)
            await asyncio.sleep(0.01)
        while not self.closed:
            await asyncio.sleep(0.05)

    async def write_uplink_video(self, width: int, height: int, rotation: int, i420_bytes: bytes) -> None:
        self.uplink_video.append((width, height, rotation, i420_bytes))
        self.uplink_video_event.set()

    async def close(self) -> None:
        self.closed = True


class FakeBotClient:
    def __init__(self) -> None:
        self._seq = 100
        self.sent: list[dict[str, Any]] = []
        self.edited: list[dict[str, Any]] = []
        self.deleted: list[tuple[int, list[int]]] = []

    async def get_me(self) -> Any:
        return SimpleNamespace(id=900001, username="wxbridge_bot")

    async def send_message(self, chat_id: int, text: str, **kwargs: Any) -> Any:
        self._seq += 1
        self.sent.append({"id": self._seq, "chat_id": int(chat_id), "text": text, **kwargs})
        return SimpleNamespace(id=self._seq)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs: Any) -> Any:
        self.edited.append({"chat_id": int(chat_id), "msg_id": int(msg_id), "text": text, **kwargs})
        return SimpleNamespace(id=msg_id)

    async def delete_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        self.deleted.append((int(chat_id), list(msg_ids)))


class FakeMTProtoAccount:
    def __init__(self, user_id: int, *, username: str = "", phone: str = "") -> None:
        self.user_id = user_id
        self.username = username
        self.phone = phone
        self.logged_out = False
        self.connected = True
        self.requests: list[Any] = []
        self.code_sent_to = ""

    def is_connected(self) -> bool:
        return self.connected

    async def connect(self) -> None:
        self.connected = True

    async def get_me(self) -> Any:
        return SimpleNamespace(id=self.user_id, username=self.username, phone=self.phone, first_name="RelayHelper")

    async def get_entity(self, ref: Any) -> Any:
        return SimpleNamespace(id=999, username=str(ref))

    async def get_input_entity(self, ref: Any) -> Any:
        return SimpleNamespace(id=999, username=str(ref))

    async def send_code_request(self, phone: str) -> Any:
        self.code_sent_to = phone
        return SimpleNamespace(phone_code_hash="hash_123")

    async def sign_in(self, **_kwargs: Any) -> Any:
        return await self.get_me()

    async def log_out(self) -> bool:
        self.logged_out = True
        return True

    async def __call__(self, req: Any) -> Any:
        self.requests.append(req)
        return SimpleNamespace(users=[])


class FakeTgP2PDriver:
    """Controllable fake native Telegram P2P VoIP driver."""

    def __init__(self, *, connect_outcome: str = "connected") -> None:
        self.connect_outcome = connect_outcome
        self.connect_calls: list[dict[str, Any]] = []
        self.sent_audio: list[tuple[int, bytes]] = []
        self.sent_video: list[tuple[int, int, int, bytes]] = []
        self.left_users: list[int] = []
        self.audio_received_event = asyncio.Event()
        self.video_received_event = asyncio.Event()
        self.connected_event = asyncio.Event()

        self._on_audio: Callable[[int, bytes], Awaitable[None]] | None = None
        self._on_video: Callable[[int, int, int, int, bytes], Awaitable[None]] | None = None
        self._on_hangup: Callable[[int, str], Awaitable[None]] | None = None
        self._on_incoming: Callable[[int], Awaitable[None]] | None = None

    def bind_callbacks(
        self,
        *,
        on_audio_frame: Callable[[int, bytes], Awaitable[None]],
        on_video_frame: Callable[[int, int, int, int, bytes], Awaitable[None]],
        on_remote_hangup: Callable[[int, str], Awaitable[None]],
        on_incoming_call: Callable[[int], Awaitable[None]],
    ) -> None:
        self._on_audio = on_audio_frame
        self._on_video = on_video_frame
        self._on_hangup = on_remote_hangup
        self._on_incoming = on_incoming_call

    async def connect_p2p(
        self,
        user_id: int,
        *,
        video: bool = False,
        record_camera: bool = False,
        timeout: int = 55,
        video_width: int = 0,
        video_height: int = 0,
        video_fps: int = 0,
    ) -> str:
        self.connect_calls.append(
            {
                "user_id": user_id,
                "video": video,
                "record_camera": record_camera,
                "timeout": timeout,
                "video_width": video_width,
                "video_height": video_height,
                "video_fps": video_fps,
            }
        )
        self.connected_event.set()
        return self.connect_outcome

    async def send_audio(self, user_id: int, pcm_bytes: bytes) -> None:
        self.sent_audio.append((user_id, pcm_bytes))
        self.audio_received_event.set()

    async def send_video(self, user_id: int, width: int, height: int, i420_bytes: bytes) -> None:
        self.sent_video.append((user_id, width, height, i420_bytes))
        self.video_received_event.set()

    async def leave(self, user_id: int) -> None:
        self.left_users.append(user_id)

    async def close(self) -> None:
        pass

    async def simulate_owner_mic(self, owner_id: int, pcm_bytes: bytes) -> None:
        assert self._on_audio is not None
        await self._on_audio(owner_id, pcm_bytes)

    async def simulate_owner_camera(self, owner_id: int, width: int, height: int, rot: int, i420: bytes) -> None:
        assert self._on_video is not None
        await self._on_video(owner_id, width, height, rot, i420)

    async def simulate_owner_hangup(self, owner_id: int) -> None:
        assert self._on_hangup is not None
        await self._on_hangup(owner_id, "DISCARDED_CALL")


# ---------------------------------------------------------------------------
# 1. Dual Virtual Soundcard, Binary Framing & AT-SPI2 / Pillow VoIP Inspection
# ---------------------------------------------------------------------------


def test_dual_pulseaudio_isolation_eliminates_echo_loopback() -> None:
    cmds = build_pulseaudio_setup_commands(
        sink_name="wx_spk",
        source_name="wx_mic",
        output_sink_name="wx_voip_out",
    )
    assert any("module-null-sink" in c and "sink_name=wx_spk" in c for c in cmds)
    assert any("module-null-sink" in c and "sink_name=wx_voip_out" in c for c in cmds)
    assert any("module-remap-source" in c and "master=wx_spk.monitor" in c and "source_name=wx_mic" in c for c in cmds)
    # Default sink / WeChat PULSE_SINK points to wx_voip_out, isolated from wx_spk -> wx_mic!
    assert ["pactl", "set-default-sink", "wx_voip_out"] in cmds
    assert ["pactl", "set-default-source", "wx_mic"] in cmds

    env = sanitize_wechat_env(
        {"PATH": "/usr/bin"},
        pulse_source="wx_mic",
        pulse_sink="wx_voip_out",
    )
    assert env["PULSE_SOURCE"] == "wx_mic"
    assert env["PULSE_SINK"] == "wx_voip_out"


def test_voip_binary_frame_roundtrip_and_bounds_clamping() -> None:
    pcm = b"\x12\x34" * 480
    assert len(pcm) == VOIP_AUDIO_FRAME_BYTES == 960
    packed_a = pack_voip_frame(VOIP_KIND_AUDIO, 48000, 1, pcm)
    kind, rate, ch, rot, out_pcm = tg_unpack_frame(packed_a)
    assert (kind, rate, ch, rot, out_pcm) == (VOIP_KIND_AUDIO, 48000, 1, 0, pcm)

    i420 = b"\x80" * ((320 * 180 * 3) // 2)
    packed_v = tg_pack_frame(VOIP_KIND_VIDEO, 320, 180, i420, rotation=90)
    v_kind, w, h, v_rot, out_v = unpack_voip_frame(packed_v)
    assert (v_kind, w, h, v_rot, out_v) == (VOIP_KIND_VIDEO, 320, 180, 90, i420)

    with pytest.raises(ValueError, match="I420"):
        unpack_voip_frame(pack_voip_frame(VOIP_KIND_VIDEO, 640, 360, b"too_short"))

    assert clamp_x11_grab_region((-15, 20, 481, 639), screen_size=(1280, 800)) == (0, 20, 480, 638)
    assert clamp_x11_grab_region((0, 0, 10, 10), screen_size=(1280, 800)) == (0, 0, 1280, 800)


def test_atspi_voip_window_states_group_filter_and_pillow_fallback() -> None:
    # 1. Main chat with Type 50 call history bubble MUST NOT trigger active VoIP detection
    history_bubble = AtspiNode(role="panel", name="语音通话 01:23", text="邀请你语音通话 01:23", bounds=(420, 320, 180, 44))
    idle_tree = _make_main_and_voip_tree("Alice", extra_chat_bubbles=[history_bubble])
    assert inspect_voip_window(idle_tree).state == "idle"
    assert find_voip_dial_button(idle_tree, media="voice") is not None
    assert find_voip_dial_button(idle_tree, media="video") is not None

    # 2. Incoming 1-on-1 video call window
    incoming_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 480, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="拒绝", bounds=(450, 580, 64, 64)),
            AtspiNode(role="push button", name="接受", bounds=(760, 580, 64, 64)),
        ],
    )
    snap_in = inspect_voip_window(_make_main_and_voip_tree("Alice", voip_window=incoming_win))
    assert snap_in.state == "ringing_in"
    assert snap_in.media == "video"
    assert snap_in.is_group_call is False
    assert snap_in.peer_name == "Alice"
    assert snap_in.answer_button is not None
    assert snap_in.reject_button is not None

    # 3. Group conference call invitation MUST set is_group_call=True
    group_win = AtspiNode(
        role="dialog",
        name="通话",
        bounds=(400, 80, 480, 640),
        children=[
            AtspiNode(role="label", name="项目群"),
            AtspiNode(role="label", name="邀请你加入群语音通话"),
            AtspiNode(role="push button", name="拒绝"),
            AtspiNode(role="push button", name="接受"),
        ],
    )
    snap_grp = inspect_voip_window(_make_main_and_voip_tree("Alice", voip_window=group_win))
    assert snap_grp.is_group_call is True

    # 4. Connected call with MM:SS timer
    conn_win = AtspiNode(
        role="window",
        name="语音通话",
        bounds=(440, 100, 360, 560),
        children=[
            AtspiNode(role="label", name="张三"),
            AtspiNode(role="label", name="00:42"),
            AtspiNode(role="push button", name="静音"),
            AtspiNode(role="push button", name="挂断"),
        ],
    )
    snap_conn = inspect_voip_window(_make_main_and_voip_tree("Alice", voip_window=conn_win))
    assert snap_conn.state == "connected"
    assert snap_conn.media == "voice"
    assert snap_conn.peer_name == "张三"
    assert snap_conn.duration_text == "00:42"

    # 5. Pure-Pillow circular green/red button fallback
    pts = find_voip_action_buttons_pillow(_make_voip_screen_png(with_accept=True, with_hangup=True))
    assert pts["accept"] is not None and 310 <= pts["accept"][0] <= 365
    assert pts["hangup"] is not None and 115 <= pts["hangup"][0] <= 170


# ---------------------------------------------------------------------------
# 2. UIQueue Anti-Wrong-Chat, Group Rejection & Active-Call Mic Contention Guard
# ---------------------------------------------------------------------------


async def test_ui_queue_voip_single_chat_only_title_guard_and_voice_bar_guard(tmp_path: Path) -> None:
    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("Wrong Friend"))
    x11 = FakeX11()
    ui = UIQueue(
        atspi=atspi,
        x11=x11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.0,
    )

    # 1. Group chat & Official Account strictly rejected
    with pytest.raises(UIQueueError) as exc_grp:
        await ui.dial_voip_call("998877@chatroom", media="voice")
    assert exc_grp.value.code == "group_call_unsupported"
    assert exc_grp.value.status_code == 400

    with pytest.raises(UIQueueError) as exc_oa:
        await ui.dial_voip_call("gh_daily", media="voice")
    assert exc_oa.value.code == "not_eligible"

    # 2. Mandatory anti-wrong-chat top-bar verification aborts dialing on mismatch
    with pytest.raises(UIQueueError) as exc_mis:
        await ui.dial_voip_call("wxid_alice", media="voice")
    assert exc_mis.value.code == "target_mismatch"
    assert exc_mis.value.status_code == 409
    assert atspi.clicked == []

    # 3. Hold-to-talk `send_voice` falls back cleanly (501 voice_unavailable) during active VoIP call
    wav_path = tmp_path / "note.wav"
    with wave.open(str(wav_path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 16000)

    ui.set_voip_active_fn(lambda: True)
    with pytest.raises(UIQueueError) as exc_busy:
        await ui.send_voice("wxid_alice", wav_path)
    assert exc_busy.value.code == "voice_unavailable"
    assert exc_busy.value.status_code == 501


# ---------------------------------------------------------------------------
# 3. Cross-Service End-to-End 1-on-1 VoIP Audio + Video Bridging
# ---------------------------------------------------------------------------


async def test_e2e_inbound_video_call_answer_full_duplex_media_mute_and_tg_hangup(tmp_path: Path) -> None:
    watcher = FakeWatcher()
    incoming_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 480, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="拒绝", bounds=(450, 580, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="接受", bounds=(760, 580, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="挂断", bounds=(605, 580, 64, 64), actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=incoming_win))
    x11 = FakeX11()
    ui = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)

    dl_pcm = b"\x21\x43" * 480  # 960 bytes (10 ms @ 48 kHz mono)
    dl_i420 = b"\x7f" * VOIP_VIDEO_FRAME_BYTES  # 640x360 I420
    fake_media = FakeVoipMediaBackend(downlink_audio=[dl_pcm], downlink_video=[dl_i420])
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_mic_ready=True,
        virtual_spk_ready=True,
        virtual_cam_ready=True,
        resolved_v4l2_device="/dev/video0",
    )

    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: fake_media,
        idle_miss_threshold=2,
    )
    ui.set_voip_active_fn(lambda: voip.has_active_call)

    server = WeChatdServer(
        token="secret-voip-token",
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
    alice_tg_group = -20001
    store.owner = owner_id
    store.link("wxid_alice", alice_tg_group, "Alice")

    bot = FakeBotClient()
    owner_user = FakeMTProtoAccount(owner_id, username="owner_main", phone="15550001111")
    relay_user = FakeMTProtoAccount(20002, username="relay_helper", phone="15550002222")
    p2p_driver = FakeTgP2PDriver(connect_outcome="connected")

    client = WeChatdClient(
        base_url=f"http://127.0.0.1:{server.bound_port}",
        token="secret-voip-token",
    )
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
    )
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=client,
        bot=bot,
        user=owner_user,
        relay=relay_user,
        user_authorized=True,
        relay_authorized=True,
        call_driver=p2p_driver,
    )

    sse_task = asyncio.create_task(core.run_sse_loop())
    try:
        # 1. WeChat VoipManager detects Alice's incoming 1v1 video call -> emits `call.offered`
        await voip.poll_once()
        await asyncio.wait_for(p2p_driver.connected_event.wait(), timeout=3.0)

        # Verify Relay P2P rang owner with video=True & camera recording enabled
        assert len(p2p_driver.connect_calls) == 1
        assert p2p_driver.connect_calls[0]["user_id"] == owner_id
        assert p2p_driver.connect_calls[0]["video"] is True
        assert p2p_driver.connect_calls[0]["record_camera"] is True

        # Verify dynamic caller-ID contact import on owner's account ("微信·Alice 📹")
        assert any(
            any("微信·Alice" in str(getattr(c, "first_name", "")) for c in (getattr(r, "contacts", None) or []))
            for r in owner_user.requests
        )

        # 2. Verify WeChat "接受" button was clicked and downlink audio + video streamed to TG owner!
        await asyncio.wait_for(p2p_driver.audio_received_event.wait(), timeout=3.0)
        await asyncio.wait_for(p2p_driver.video_received_event.wait(), timeout=3.0)
        assert "接受" in atspi.clicked
        assert p2p_driver.sent_audio[0] == (owner_id, dl_pcm)
        assert p2p_driver.sent_video[0] == (owner_id, VOIP_VIDEO_WIDTH, VOIP_VIDEO_HEIGHT, dl_i420)

        # 3. Simulate TG owner speaking into microphone & sending camera frame -> arrives in WeChat backend!
        ul_pcm = b"\x55\x66" * 480
        ul_cam = b"\x90" * ((320 * 240 * 3) // 2)
        await p2p_driver.simulate_owner_mic(owner_id, ul_pcm)
        await p2p_driver.simulate_owner_camera(owner_id, 320, 240, 90, ul_cam)
        await asyncio.wait_for(fake_media.uplink_audio_event.wait(), timeout=3.0)
        await asyncio.wait_for(fake_media.uplink_video_event.wait(), timeout=3.0)
        assert fake_media.uplink_audio == [ul_pcm]
        assert fake_media.uplink_video == [(320, 240, 90, ul_cam)]

        # 4. Toggle inline Mute button (`wxcall:mute:<call_id>`) -> uplink audio suppressed!
        active_sess = core.calls.active_session
        assert active_sess is not None
        call_id = active_sess.call_id
        mute_res = await core.calls.handle_callback(
            f"{CALL_CALLBACK_PREFIX}mute:{call_id}",
            sender_id=owner_id,
            chat_id=alice_tg_group,
            msg_id=active_sess.card_msg_id or 101,
        )
        assert "静音" in mute_res["toast"]
        await p2p_driver.simulate_owner_mic(owner_id, b"\x77\x88" * 480)
        await asyncio.sleep(0.05)
        assert len(fake_media.uplink_audio) == 1  # No new frame sent while muted!

        # 5. Simulate owner hanging up the native Telegram phone call -> hangs up WeChat!
        await p2p_driver.simulate_owner_hangup(owner_id)
        for _ in range(30):
            if not voip.has_active_call:
                break
            await asyncio.sleep(0.05)
        assert not voip.has_active_call
        assert "挂断" in atspi.clicked
        assert any("已挂断" in m["text"] for m in bot.edited)
    finally:
        await core.stop()
        sse_task.cancel()
        try:
            await sse_task
        except asyncio.CancelledError:
            pass
        await client.close()
        await server.stop()
        store.close()


async def test_e2e_inbound_decline_outbound_pinyin_call_and_relay_self_login_guard(tmp_path: Path) -> None:
    watcher = FakeWatcher()
    atspi = FakeAtspi(_make_main_and_voip_tree("张三"))
    x11 = FakeX11()
    ui = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    fake_media = FakeVoipMediaBackend(downlink_audio=[b"\x11\x22" * 480], downlink_video=[])
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        media_backend_factory=lambda: fake_media,
    )

    server = WeChatdServer(
        token="tok-2",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()

    store = Store(tmp_path / "bridge2.db")
    owner_id = 55501
    group_tg_chat = -88801
    store.owner = owner_id
    store.link("998877@chatroom", group_tg_chat, "👥 项目群")

    bot = FakeBotClient()
    owner_user = FakeMTProtoAccount(owner_id, username="owner555")
    # First test anti-self-bind guard: accidentally logging into `owner_id` on `relay`!
    wrong_relay = FakeMTProtoAccount(owner_id, username="owner555")
    p2p_driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="tok-2")
    cfg = BridgeConfig(tg_api_id=123, tg_api_hash="abc", tg_bot_token="1:B", data_dir=tmp_path)

    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=client,
        bot=bot,
        user=owner_user,
        relay=wrong_relay,
        user_authorized=True,
        relay_authorized=False,
        call_driver=p2p_driver,
    )

    try:
        # 1. `/login relay` numpad flow rejects owner's own TG account and logs out wrong_relay
        await core.commands.handle_command(text="/login relay", chat_id=owner_id, sender_id=owner_id, is_private=True)
        for d in "+8613800138000":
            await core.relay_login.handle_callback(f"{RELAY_NUMPAD_PREFIX}d:{d}", sender_id=owner_id)
        await core.relay_login.handle_callback(f"{RELAY_NUMPAD_PREFIX}ok", sender_id=owner_id)
        for d in "12345":
            await core.relay_login.handle_callback(f"{RELAY_NUMPAD_PREFIX}d:{d}", sender_id=owner_id)
        txt, _ = await core.relay_login.handle_callback(f"{RELAY_NUMPAD_PREFIX}ok", sender_id=owner_id)
        assert "主人自己的 Telegram 账号" in txt
        assert wrong_relay.logged_out is True
        assert core.relay_ready is False

        # Switch to a valid distinct auxiliary relay account
        valid_relay = FakeMTProtoAccount(77702, username="helper777")
        core.relay = valid_relay
        core.relay_authorized = True

        # 2. `/call` inside a bound WeChat group (`@chatroom`) is strictly rejected
        grp_reply = await core.commands.handle_command(
            text="/call",
            chat_id=group_tg_chat,
            sender_id=owner_id,
            is_private=False,
        )
        assert grp_reply is not None and "仅支持单聊好友" in grp_reply

        # 3. Outbound `/call zs` (pinyin search for "张三" -> `wxid_bob`) from Bot private chat!
        # Simulate WeChat opening the dialing window when "语音聊天" is clicked
        def _on_click(node: AtspiNode) -> None:
            if node.display_text == "语音聊天":
                dial_win = AtspiNode(
                    role="window",
                    name="语音通话",
                    bounds=(440, 100, 360, 560),
                    children=[
                        AtspiNode(role="label", name="张三"),
                        AtspiNode(role="label", name="正在等待对方接受邀请..."),
                        AtspiNode(role="push button", name="取消", bounds=(590, 560, 60, 60), actions=["click"]),
                    ],
                )
                atspi.root = _make_main_and_voip_tree("张三", voip_window=dial_win)

        atspi.on_click = _on_click
        res_call = await core.commands.handle_command(
            text="/call zs",
            chat_id=owner_id,
            sender_id=owner_id,
            is_private=True,
        )
        assert res_call == "calling"
        await asyncio.wait_for(p2p_driver.audio_received_event.wait(), timeout=3.0)
        assert "语音聊天" in atspi.clicked
        assert voip.has_active_call
        assert p2p_driver.sent_audio[0][1] == b"\x11\x22" * 480

        # 4. `/hangup` command terminates both Telegram P2P leg and WeChat VoIP window
        hang_reply = await core.commands.handle_command(
            text="/hangup",
            chat_id=owner_id,
            sender_id=owner_id,
            is_private=True,
        )
        assert hang_reply is not None and "已挂断" in hang_reply
        assert not voip.has_active_call
        assert owner_id in p2p_driver.left_users
        assert "取消" in atspi.clicked

        # 5. Inbound call declined on Telegram phone (`connect_outcome="declined"`) -> clicks WeChat "拒绝"
        p2p_driver.connect_outcome = "declined"
        in_win = AtspiNode(
            role="dialog",
            name="VoIP",
            bounds=(400, 80, 480, 640),
            children=[
                AtspiNode(role="label", name="张三"),
                AtspiNode(role="label", name="邀请你语音通话"),
                AtspiNode(role="push button", name="拒绝", bounds=(450, 580, 64, 64), actions=["click"]),
                AtspiNode(role="push button", name="接受", bounds=(760, 580, 64, 64), actions=["click"]),
            ],
        )
        atspi.root = _make_main_and_voip_tree("张三", voip_window=in_win)
        await voip.poll_once()
        offered_ev = watcher.get_events_after(0)[-1]
        assert offered_ev["type"] == "call.offered"
        await core.handle_event(offered_ev)
        for _ in range(30):
            if not voip.has_active_call:
                break
            await asyncio.sleep(0.05)
        assert not voip.has_active_call
        assert "拒绝" in atspi.clicked
    finally:
        await core.stop()
        await client.close()
        await server.stop()
        store.close()


async def test_voip_video_quality_presets_portrait_adaptation_and_midcall_rotation(tmp_path: Path) -> None:
    from tg_bridge.calls import resolve_voip_video_dimensions as tg_resolve_dims
    from tg_bridge.calls import resolve_voip_video_profile as tg_resolve_prof
    from tg_bridge.core import load_config
    from wechat_box.__main__ import load_daemon_config
    from wechat_box.voip import resolve_voip_video_dimensions, resolve_voip_video_profile

    # 1. Preset resolution & FPS tiers (360p / 480p / 720p + aliases) and portrait/landscape auto-fit
    assert resolve_voip_video_profile("360p").fps == 15
    assert resolve_voip_video_profile("480p").fps == 20
    assert resolve_voip_video_profile("720p").fps == 24
    assert tg_resolve_prof("hd").name == "720p"
    assert tg_resolve_prof("invalid-tier").name == "360p"

    # Portrait WeChat window (480x640, mobile caller) -> 9:16 portrait output without side black bars
    assert resolve_voip_video_dimensions(480, 640, quality="360p", auto_orientation=True) == (360, 640)
    assert resolve_voip_video_dimensions(480, 640, quality="480p", auto_orientation=True) == (480, 854)
    assert resolve_voip_video_dimensions(480, 640, quality="720p", auto_orientation=True) == (720, 1280)
    assert tg_resolve_dims(480, 640, quality="480p", auto_orientation=True) == (480, 854)

    # Landscape WeChat window (860x540, desktop caller) or auto_orientation=False -> 16:9 landscape output
    assert resolve_voip_video_dimensions(860, 540, quality="480p", auto_orientation=True) == (854, 480)
    assert resolve_voip_video_dimensions(480, 640, quality="720p", auto_orientation=False) == (1280, 720)

    # 2. Config loader parity across both containers
    d_cfg = load_daemon_config(
        env={
            "WECHATD_TOKEN": "tok",
            "VOIP_VIDEO_QUALITY": "720p",
            "VOIP_VIDEO_AUTO_ORIENTATION": "false",
        }
    )
    assert d_cfg.voip_video_quality == "720p"
    assert d_cfg.voip_auto_orientation is False

    b_cfg = load_config(
        env={
            "TG_API_ID": "12345",
            "TG_API_HASH": "hash",
            "TG_BOT_TOKEN": "123:ABC",
            "VOIP_VIDEO_QUALITY": "480p",
            "VOIP_VIDEO_AUTO_ORIENTATION": "true",
        },
        dotenv_path=None,
        toml_path=None,
    )
    assert b_cfg.voip_video_quality == "480p"
    assert b_cfg.voip_auto_orientation is True

    # 3. Cross-service E2E 480p portrait call (`480x854 @ 20fps`) rotating mid-call to landscape (`854x480`)
    watcher = FakeWatcher()
    portrait_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(420, 60, 420, 680),  # Portrait (gh > gw)
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="拒绝", bounds=(450, 580, 64, 64), actions=["click"]),
            AtspiNode(role="push button", name="接受", bounds=(760, 580, 64, 64), actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=portrait_win))
    x11 = FakeX11()
    ui = UIQueue(atspi=atspi, x11=x11, watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)

    portrait_frame = b"\x33" * ((480 * 854 * 3) // 2)
    landscape_frame = b"\x44" * ((854 * 480 * 3) // 2)
    fake_media = FakeVoipMediaBackend(
        downlink_audio=[],
        downlink_video=[
            (480, 854, portrait_frame),
            (854, 480, landscape_frame),
        ],
    )
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_mic_ready=True,
        virtual_spk_ready=True,
        virtual_cam_ready=False,
        resolved_v4l2_device="",
    )
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        media_backend_factory=lambda: fake_media,
        video_quality="480p",
        auto_orientation=True,
    )
    server = WeChatdServer(
        token="secret-480p",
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
    store.owner = owner_id
    store.link("wxid_alice", -20001, "Alice")

    bot = FakeBotClient()
    owner_user = FakeMTProtoAccount(owner_id, username="owner_main", phone="15550001111")
    relay_user = FakeMTProtoAccount(20002, username="relay_helper", phone="15550002222")
    p2p_driver = FakeTgP2PDriver(connect_outcome="connected")
    client = WeChatdClient(base_url=f"http://127.0.0.1:{server.bound_port}", token="secret-480p")
    cfg = BridgeConfig(
        tg_api_id=12345,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
        voip_video_quality="480p",
        voip_auto_orientation=True,
    )
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=client,
        bot=bot,
        user=owner_user,
        relay=relay_user,
        user_authorized=True,
        relay_authorized=True,
        call_driver=p2p_driver,
    )

    sse_task = asyncio.create_task(core.run_sse_loop())
    try:
        st = await client.status()
        assert st["voip_video_quality"] == "480p"
        assert st["voip_video_fps"] == 20
        assert st["voip_auto_orientation"] is True

        await voip.poll_once()
        await asyncio.wait_for(p2p_driver.connected_event.wait(), timeout=3.0)

        # Verify Telegram P2P call initialized directly in 480p portrait (480x854 @ 20fps)!
        assert p2p_driver.connect_calls[0]["video_width"] == 480
        assert p2p_driver.connect_calls[0]["video_height"] == 854
        assert p2p_driver.connect_calls[0]["video_fps"] == 20

        # Wait for both portrait and rotated landscape frames to arrive on Telegram P2P driver
        for _ in range(40):
            if len(p2p_driver.sent_video) >= 2:
                break
            await asyncio.sleep(0.03)
        assert len(p2p_driver.sent_video) == 2
        assert p2p_driver.sent_video[0] == (owner_id, 480, 854, portrait_frame)
        assert p2p_driver.sent_video[1] == (owner_id, 854, 480, landscape_frame)

        # Verify `/status` reports 480p@20fps · 横竖自适应
        status_reply = await core.commands.handle_command(
            text="/status",
            chat_id=owner_id,
            sender_id=owner_id,
            is_private=True,
        )
        assert status_reply is not None
        assert "480p@20fps" in status_reply
        assert "横竖自适应" in status_reply
    finally:
        sse_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sse_task
        await core.stop()
        await client.close()
        await server.stop()
        store.close()

