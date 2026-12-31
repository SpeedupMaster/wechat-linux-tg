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
        call_relay_enabled=True,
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
    cfg = BridgeConfig(
        tg_api_id=123,
        tg_api_hash="abc",
        tg_bot_token="1:B",
        data_dir=tmp_path,
        call_relay_enabled=True,
    )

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

    # Portrait WeChat window (480x640, mobile caller) -> 9:16 portrait output without upscaling past grab
    assert resolve_voip_video_dimensions(480, 640, quality="360p", auto_orientation=True) == (360, 640)
    assert resolve_voip_video_dimensions(480, 640, quality="480p", auto_orientation=True) == (360, 640)
    assert resolve_voip_video_dimensions(480, 640, quality="720p", auto_orientation=True) == (360, 640)
    assert tg_resolve_dims(480, 640, quality="480p", auto_orientation=True) == (480, 854)

    # Landscape WeChat window (860x540, desktop caller) or auto_orientation=False -> 16:9 landscape output (no upscale)
    assert resolve_voip_video_dimensions(860, 540, quality="480p", auto_orientation=True) == (854, 480)
    assert resolve_voip_video_dimensions(480, 640, quality="720p", auto_orientation=False) == (480, 270)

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
        call_relay_enabled=True,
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

        # Verify Telegram P2P call initialized in 480p portrait clamped to grab bounds (382x680 @ 20fps, no upscale)!
        assert p2p_driver.connect_calls[0]["video_width"] == 382
        assert p2p_driver.connect_calls[0]["video_height"] == 680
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


# ---------------------------------------------------------------------------
# 4. VoIP CPU & Memory Optimizations (240p/eco, Shallow AT-SPI, Dedup, SHM,
#    Uplink Throttle/Backpressure, Lazy PyTgCalls, KeyExtractor Write Dedup)
# ---------------------------------------------------------------------------


def test_voip_240p_eco_profile_ffmpeg_vf_and_infra_guards() -> None:
    import xml.etree.ElementTree as ET

    from tg_bridge.calls import resolve_voip_video_dimensions as tg_resolve_dims
    from tg_bridge.calls import resolve_voip_video_profile as tg_resolve_prof
    from wechat_box.voip import (
        _build_downlink_video_vf,
        _build_uplink_video_vf,
        resolve_voip_video_dimensions,
        resolve_voip_video_profile,
    )

    # 1. 240p / eco / ultralow profile parity across wechat_box and tg_bridge
    for alias in ("240p", "240", "eco", "ultralow", "ECO"):
        wx_p = resolve_voip_video_profile(alias)
        tg_p = tg_resolve_prof(alias)
        assert wx_p.name == "240p"
        assert (wx_p.long_side, wx_p.short_side, wx_p.fps) == (426, 240, 12)
        assert (wx_p.uplink_width, wx_p.uplink_height) == (426, 240)
        assert tg_p.name == "240p"
        assert (tg_p.long_side, tg_p.short_side, tg_p.fps) == (426, 240, 12)

    assert resolve_voip_video_dimensions(360, 640, quality="eco", auto_orientation=True) == (240, 426)
    assert resolve_voip_video_dimensions(800, 450, quality="240p", auto_orientation=True) == (426, 240)
    assert resolve_voip_video_dimensions(360, 640, quality="240p", auto_orientation=False) == (360, 202)
    assert tg_resolve_dims(360, 640, quality="eco", auto_orientation=True) == (240, 426)
    assert tg_resolve_dims(800, 450, quality="240p", auto_orientation=True) == (426, 240)
    assert tg_resolve_dims(360, 640, quality="240p", auto_orientation=False) == (426, 240)

    # 2. FFmpeg filtergraph minimization (omit no-op -vf, fast_bilinear, omit pad on matching aspect)
    assert _build_downlink_video_vf(426, 240, 426, 240) == ""
    assert _build_downlink_video_vf(1280, 720, 640, 360) == "scale=640:360:flags=fast_bilinear"
    dl_pad = _build_downlink_video_vf(480, 640, 360, 640)
    assert "flags=fast_bilinear" in dl_pad and "pad=360:640:" in dl_pad

    assert _build_uplink_video_vf(426, 240, 0, 426, 240) == ""
    assert _build_uplink_video_vf(1280, 720, 0, 640, 360) == "scale=640:360:flags=fast_bilinear"
    ul_rot = _build_uplink_video_vf(240, 426, 90, 426, 240)
    assert ul_rot == "transpose=1"
    ul_rot_crop = _build_uplink_video_vf(480, 640, 180, 426, 240, fit="crop")
    assert ul_rot_crop.startswith("hflip,vflip,scale=426:240:") and "crop=426:240" in ul_rot_crop
    # Default fit="auto": portrait input into landscape output -> pad (orientation mismatch)
    assert "pad=426:240:" in _build_uplink_video_vf(480, 640, 180, 426, 240)
    ul_rot_pad = _build_uplink_video_vf(480, 640, 180, 426, 240, fit="pad")
    assert ul_rot_pad.startswith("hflip,vflip,scale=426:240:") and "pad=426:240:" in ul_rot_pad

    # 3. Mesa llvmpipe thread cap in sanitize_wechat_env (default 2, respects caller override)
    env_default = sanitize_wechat_env({"PATH": "/usr/bin"})
    assert env_default["LP_NUM_THREADS"] == "2"
    env_custom = sanitize_wechat_env({"PATH": "/usr/bin", "LP_NUM_THREADS": "1"})
    assert env_custom["LP_NUM_THREADS"] == "1"

    # 4. Container allocator arena bounding & Openbox VoIP window geometry guard
    repo_root = Path(__file__).resolve().parent.parent
    assert "MALLOC_ARENA_MAX=2" in (repo_root / "Dockerfile.bridge").read_text(encoding="utf-8")
    assert "MALLOC_ARENA_MAX=2" in (repo_root / "Dockerfile.wechat").read_text(encoding="utf-8")
    compose_txt = (repo_root / "compose.yaml").read_text(encoding="utf-8")
    assert compose_txt.count('MALLOC_ARENA_MAX: "${MALLOC_ARENA_MAX:-2}"') == 2

    rc_root = ET.fromstring((repo_root / "docker" / "openbox" / "rc.xml").read_text(encoding="utf-8"))
    ns = {"ob": "http://openbox.org/3.4/rc"}
    apps = rc_root.findall(".//ob:application", ns)
    assert apps[0].attrib.get("class") == "wechat*" and apps[0].attrib.get("type") == "normal"
    voip_rules = {
        app.attrib.get("title"): app
        for app in apps[1:]
        if app.attrib.get("class") == "wechat*" and app.attrib.get("title")
    }
    for expected_title in ("*通话*", "*通話*", "*VoIP*", "*Voice Call*", "*Video Call*"):
        assert expected_title in voip_rules, f"Missing Openbox VoIP override for {expected_title}"
        rule = voip_rules[expected_title]
        assert rule.findtext("ob:decor", namespaces=ns) == "no"
        assert rule.findtext("ob:maximized", namespaces=ns) == "no"
        assert rule.findtext("ob:layer", namespaces=ns) == "above"
        assert rule.findtext("ob:size/ob:width", namespaces=ns) == "default"
        assert rule.findtext("ob:size/ob:height", namespaces=ns) == "default"
        assert rule.findtext("ob:position/ob:x", namespaces=ns) == "-8"
        assert rule.findtext("ob:position/ob:y", namespaces=ns) == "8"


async def test_shallow_atspi_voip_polling_and_adaptive_interval() -> None:
    from wechat_box.atspi_tree import LinuxAtspiBackend

    class _FakeStateSet:
        def __init__(self, states: list[str]) -> None:
            self._states = states

        def get_states(self) -> list[str]:
            return list(self._states)

    class _FakeComp:
        def __init__(self, bounds: tuple[int, int, int, int]) -> None:
            self._bounds = bounds

        def get_extents(self, _coord_type: Any) -> Any:
            return SimpleNamespace(
                x=self._bounds[0],
                y=self._bounds[1],
                width=self._bounds[2],
                height=self._bounds[3],
            )

    class _FakeText:
        def __init__(self, text: str) -> None:
            self._text = text

        def get_character_count(self) -> int:
            return len(self._text)

        def get_text(self, start: int, end: int) -> str:
            return self._text[start:end]

    class _FakeNativeAcc:
        def __init__(
            self,
            role: str,
            name: str = "",
            *,
            text: str = "",
            states: list[str] | None = None,
            bounds: tuple[int, int, int, int] = (0, 0, 0, 0),
            children: list[_FakeNativeAcc] | None = None,
            forbid_child_traversal: bool = False,
        ) -> None:
            self._role = role
            self._name = name
            self._text = text
            self._states = states or ["visible", "showing"]
            self._bounds = bounds
            self._children = list(children or [])
            self._forbid = forbid_child_traversal
            self.child_reads = 0

        def get_role_name(self) -> str:
            return self._role

        def get_name(self) -> str:
            return self._name

        def get_text_iface(self) -> Any:
            return _FakeText(self._text) if self._text else None

        def get_state_set(self) -> Any:
            return _FakeStateSet(self._states)

        def get_component_iface(self) -> Any:
            return _FakeComp(self._bounds)

        def get_action_iface(self) -> Any:
            return None

        def get_child_count(self) -> int:
            self.child_reads += 1
            if self._forbid:
                raise AssertionError(f"Shallow VoIP poller must not traverse {self._role}:{self._name}")
            return len(self._children)

        def get_child_at_index(self, idx: int) -> _FakeNativeAcc:
            return self._children[idx]

    class _FakeAtspiMod:
        CoordType = SimpleNamespace(SCREEN=0)

        def __init__(self, app: _FakeNativeAcc) -> None:
            self._desktop = _FakeNativeAcc("desktop", "desktop", children=[app])

        def get_desktop(self, _idx: int) -> _FakeNativeAcc:
            return self._desktop

        @staticmethod
        def state_get_name(st: str) -> str:
            return st

    # 1. Idle: main 1280x800 "微信" frame + "朋友圈" frame MUST NOT be traversed; returns None
    main_frame = _FakeNativeAcc(
        "frame",
        "微信",
        bounds=(0, 0, 1280, 800),
        forbid_child_traversal=True,
    )
    moments_frame = _FakeNativeAcc(
        "frame",
        "朋友圈",
        bounds=(100, 50, 600, 700),
        forbid_child_traversal=True,
    )
    app_idle = _FakeNativeAcc("application", "wechat", bounds=(0, 0, 1280, 800), children=[main_frame, moments_frame])
    backend = LinuxAtspiBackend()
    backend._atspi = _FakeAtspiMod(app_idle)
    assert backend.get_voip_window_root() is None
    assert main_frame.child_reads == 0
    assert moments_frame.child_reads == 0

    # 2. Active VoIP dialog alongside main "微信" frame: snapshots ONLY VoIP dialog, skips main frame
    voip_dialog = _FakeNativeAcc(
        "dialog",
        "语音通话",
        bounds=(420, 80, 360, 560),
        children=[
            _FakeNativeAcc("label", "Alice", text="Alice"),
            _FakeNativeAcc("label", "邀请你语音通话", text="邀请你语音通话"),
            _FakeNativeAcc("push button", "拒绝", bounds=(460, 540, 60, 60)),
            _FakeNativeAcc("push button", "接受", bounds=(680, 540, 60, 60)),
        ],
    )
    app_ringing = _FakeNativeAcc(
        "application",
        "wechat",
        bounds=(0, 0, 1280, 800),
        children=[main_frame, moments_frame, voip_dialog],
    )
    backend._atspi = _FakeAtspiMod(app_ringing)
    shallow_root = backend.get_voip_window_root()
    assert shallow_root is not None
    assert main_frame.child_reads == 0
    assert moments_frame.child_reads == 0
    snap = inspect_voip_window(shallow_root)
    assert snap.state == "ringing_in"
    assert snap.media == "voice"
    assert snap.peer_name == "Alice"

    # 2b. Secondary landscape Qt "微信" (854x480) VoIP frame alongside 1280x800 main "微信" frame:
    #     must skip ONLY the largest-area main frame (still 0 child reads) and detect the landscape VoIP frame!
    landscape_voip_frame = _FakeNativeAcc(
        "frame",
        "微信",
        bounds=(213, 160, 854, 480),
        children=[
            _FakeNativeAcc("label", "Alice", text="Alice"),
            _FakeNativeAcc("label", "01:12", text="01:12"),
            _FakeNativeAcc("push button", "关闭摄像头", bounds=(460, 560, 48, 48)),
            _FakeNativeAcc("push button", "挂断", bounds=(610, 560, 48, 48)),
        ],
    )
    app_landscape = _FakeNativeAcc(
        "application",
        "wechat",
        bounds=(0, 0, 1280, 800),
        children=[main_frame, moments_frame, landscape_voip_frame],
    )
    backend._atspi = _FakeAtspiMod(app_landscape)
    landscape_root = backend.get_voip_window_root()
    assert landscape_root is not None
    assert main_frame.child_reads == 0
    assert moments_frame.child_reads == 0
    snap_land = inspect_voip_window(landscape_root)
    assert snap_land.state == "connected"
    assert snap_land.media == "video"
    assert snap_land.peer_name == "Alice"
    assert snap_land.window_bounds == (213, 160, 854, 480)

    # 3. Standalone VoIP root (no main window / no workspace input): snapshots root directly
    standalone_app = _FakeNativeAcc(
        "application",
        "wechat",
        bounds=(420, 80, 360, 560),
        children=[
            _FakeNativeAcc("label", "Alice", text="Alice"),
            _FakeNativeAcc("label", "00:19", text="00:19"),
            _FakeNativeAcc("push button", "挂断", bounds=(570, 540, 60, 60)),
        ],
    )
    backend._atspi = _FakeAtspiMod(standalone_app)
    standalone_root = backend.get_voip_window_root()
    assert standalone_root is not None
    snap_sa = inspect_voip_window(standalone_root)
    assert snap_sa.state == "connected"
    assert snap_sa.duration_text == "00:19"

    # 4. VoipManager uses get_voip_window_root() and adapts poll interval in connected state
    class _SpyAtspi(FakeAtspi):
        def __init__(self, root: AtspiNode) -> None:
            super().__init__(root)
            self.voip_root_calls = 0
            self.full_root_calls = 0

        def get_wechat_root(self) -> AtspiNode | None:
            self.full_root_calls += 1
            return self.root

        def get_voip_window_root(self) -> AtspiNode | None:
            self.voip_root_calls += 1
            return self.root

    incoming_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 360, 560),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你语音通话"),
            AtspiNode(role="push button", name="拒绝", actions=["click"]),
            AtspiNode(role="push button", name="接受", actions=["click"]),
        ],
    )
    spy_atspi = _SpyAtspi(AtspiNode(role="application", name="wechat", children=[incoming_win]))
    watcher = FakeWatcher()
    ui = UIQueue(atspi=spy_atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))

    voip = VoipManager(atspi=spy_atspi, ui_queue=ui, watcher=watcher, poll_interval=0.4)
    assert voip._next_poll_interval() == pytest.approx(0.4)

    await voip.poll_once()
    assert spy_atspi.voip_root_calls == 1
    assert spy_atspi.full_root_calls == 0
    assert voip.current_call is not None and voip.current_call.state == "ringing_in"
    assert voip._next_poll_interval() == pytest.approx(0.4)

    # Transition to connected -> poll interval expands to 1.2s
    spy_atspi.root = AtspiNode(
        role="application",
        name="wechat",
        children=[
            AtspiNode(
                role="window",
                name="语音通话",
                bounds=(400, 80, 360, 560),
                children=[
                    AtspiNode(role="label", name="Alice"),
                    AtspiNode(role="label", name="00:05"),
                    AtspiNode(role="push button", name="挂断"),
                ],
            )
        ],
    )
    await voip.poll_once()
    assert voip.current_call is not None and voip.current_call.state == "connected"
    assert voip._next_poll_interval() == pytest.approx(1.2)

    # Fast test poll_interval (< 0.2s) remains untouched even when connected
    fast_voip = VoipManager(atspi=spy_atspi, ui_queue=ui, watcher=watcher, poll_interval=0.1)
    fast_voip._current = voip.current_call
    assert fast_voip._next_poll_interval() == pytest.approx(0.1)


async def test_downlink_static_video_frame_deduplication_and_keepalive(tmp_path: Path) -> None:
    import aiohttp

    frame_a = b"\x11" * ((240 * 426 * 3) // 2)
    frame_b = b"\x22" * ((240 * 426 * 3) // 2)
    frame_c = b"\x33" * ((426 * 240 * 3) // 2)

    # 15 identical frame_a (at 12fps -> frame #1 emitted, #2..#12 skipped, #13 keepalive emitted, #14..#15 skipped),
    # then changed frame_b (emitted), 3 duplicate frame_b (skipped), then resized frame_c (emitted).
    stream_frames = (
        [(240, 426, frame_a)] * 15
        + [(240, 426, frame_b)] * 4
        + [(426, 240, frame_c)]
    )

    class _BurstVideoBackend(FakeVoipMediaBackend):
        async def iter_downlink_video(
            self,
            _bounds_fn: Callable[[], tuple[int, int, int, int]],
        ) -> AsyncIterator[tuple[int, int, bytes]]:
            for item in self.downlink_video:
                yield item
                await asyncio.sleep(0)
            while not self.closed:
                await asyncio.sleep(0.05)

    watcher = FakeWatcher()
    incoming_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="拒绝", actions=["click"]),
            AtspiNode(role="push button", name="接受", actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=incoming_win))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    backend = _BurstVideoBackend(downlink_audio=[], downlink_video=stream_frames)
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        media_backend_factory=lambda: backend,
        video_quality="240p",
        auto_orientation=True,
        shm_dir=None,
    )
    server = WeChatdServer(
        token="dedup-tok",
        watcher=watcher,
        ui_queue=ui,
        atspi=atspi,
        voip=voip,
        host="127.0.0.1",
        port=0,
        staging_dir=tmp_path / "staging",
    )
    await server.start()
    try:
        await voip.poll_once()
        assert voip.current_call is not None
        call_id = voip.current_call.call_id

        received: list[tuple[int, int, bytes]] = []
        ws_url = f"http://127.0.0.1:{server.bound_port}/v1/calls/{call_id}/media"
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(ws_url, headers={"Authorization": "Bearer dedup-tok"}) as ws,
        ):
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    kind, w, h, _rot, payload = unpack_voip_frame(msg.data)
                    if kind == VOIP_KIND_VIDEO:
                        received.append((w, h, payload))
                        if (w, h) == (426, 240):
                            break
        assert len(received) == 4
        assert received == [
            (240, 426, frame_a),
            (240, 426, frame_a),
            (240, 426, frame_b),
            (426, 240, frame_c),
        ]
    finally:
        await server.stop()


async def test_voip_shm_e2e_downlink_uplink_unlink_and_inline_fallback(tmp_path: Path) -> None:
    import mmap
    import os

    import aiohttp

    from tg_bridge.calls import (
        VOIP_KIND_VIDEO_SHM as TG_KIND_SHM,
    )
    from tg_bridge.calls import (
        VOIP_SHM_PTR_STRUCT as TG_SHM_PTR,
    )
    from wechat_box.voip import (
        VOIP_KIND_VIDEO_SHM,
        VOIP_SHM_PTR_STRUCT,
        VOIP_SHM_SLOT_SIZE,
    )

    # 1. Binary framing & pointer validation parity
    assert VOIP_KIND_VIDEO_SHM == TG_KIND_SHM == 3
    ptr = VOIP_SHM_PTR_STRUCT.pack(VOIP_SHM_SLOT_SIZE, (426 * 240 * 3) // 2)
    packed = pack_voip_frame(VOIP_KIND_VIDEO_SHM, 426, 240, ptr, rotation=90)
    assert len(packed) == 16
    assert tg_unpack_frame(packed) == (3, 426, 240, 90, ptr)
    assert unpack_voip_frame(tg_pack_frame(TG_KIND_SHM, 426, 240, ptr, rotation=180)) == (3, 426, 240, 180, ptr)
    with pytest.raises(ValueError, match="SHM"):
        unpack_voip_frame(pack_voip_frame(VOIP_KIND_VIDEO_SHM, 426, 240, b"short"))
    with pytest.raises(ValueError, match="SHM"):
        tg_unpack_frame(tg_pack_frame(TG_KIND_SHM, 426, 240, b"short"))

    # 2. Wire-level SHM test: media.ready["shm"], media.shm_ack -> immediate unlink,
    #    16-byte kind=3 downlink slots [0, 1] + uplink slot [2], and out-of-bounds rejection.
    shm_dir = tmp_path / "shm"
    shm_dir.mkdir()
    dl_f1 = b"\x41" * ((240 * 426 * 3) // 2)
    dl_f2 = b"\x42" * ((240 * 426 * 3) // 2)
    ul_f1 = b"\x51" * ((426 * 240 * 3) // 2)
    ul_f2 = b"\x52" * ((426 * 240 * 3) // 2)

    ack_gate = asyncio.Event()

    class _GatedShmBackend(FakeVoipMediaBackend):
        async def iter_downlink_video(
            self,
            _bounds_fn: Callable[[], tuple[int, int, int, int]],
        ) -> AsyncIterator[tuple[int, int, bytes]]:
            await ack_gate.wait()
            for item in self.downlink_video:
                yield item
                await asyncio.sleep(0.01)
            while not self.closed:
                await asyncio.sleep(0.05)

    watcher = FakeWatcher()
    incoming_win = AtspiNode(
        role="dialog",
        name="VoIP",
        bounds=(400, 80, 360, 640),
        children=[
            AtspiNode(role="label", name="Alice"),
            AtspiNode(role="label", name="邀请你视频通话"),
            AtspiNode(role="push button", name="拒绝", actions=["click"]),
            AtspiNode(role="push button", name="接受", actions=["click"]),
            AtspiNode(role="push button", name="挂断", actions=["click"]),
        ],
    )
    atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=incoming_win))
    ui = UIQueue(atspi=atspi, x11=FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False))
    wire_backend = _GatedShmBackend(downlink_audio=[], downlink_video=[(240, 426, dl_f1), (240, 426, dl_f2)])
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
        media_backend_factory=lambda: wire_backend,
        video_quality="240p",
        auto_orientation=True,
        shm_dir=shm_dir,
    )
    server = WeChatdServer(
        token="shm-tok",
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
    try:
        await voip.poll_once()
        assert voip.current_call is not None
        call_id = voip.current_call.call_id

        ws_url = f"http://127.0.0.1:{server.bound_port}/v1/calls/{call_id}/media"
        async with (
            aiohttp.ClientSession() as http,
            http.ws_connect(ws_url, headers={"Authorization": "Bearer shm-tok"}) as ws,
        ):
            ready_msg = await ws.receive_json()
            assert ready_msg["type"] == "media.ready"
            shm_meta = ready_msg["shm"]
            assert shm_meta["dl_slots"] == [0, 1, 2, 3]
            assert shm_meta["ul_slots"] == [4, 5, 6, 7]
            slot_size = int(shm_meta["slot_size"])
            shm_path = Path(shm_meta["path"])
            assert shm_path.is_file()

            fd = os.open(str(shm_path), os.O_RDWR)
            try:
                mm = mmap.mmap(fd, slot_size * 8, access=mmap.ACCESS_WRITE)
            finally:
                os.close(fd)

            try:
                await ws.send_json({"type": "media.shm_ack"})
                if os.name != "nt":
                    for _ in range(30):
                        if not shm_path.exists():
                            break
                        await asyncio.sleep(0.01)
                    # On POSIX, server immediately unlinks .shm on media.shm_ack while mmap stays live!
                    assert not shm_path.exists()
                    assert list(shm_dir.glob("*.shm")) == []
                else:
                    # On Windows NTFS, unlink is deferred until open mmap handles close on teardown.
                    await asyncio.sleep(0.05)

                ack_gate.set()
                dl_received: list[tuple[int, int, int, bytes]] = []
                while len(dl_received) < 2:
                    msg = await ws.receive(timeout=3.0)
                    assert msg.type == aiohttp.WSMsgType.BINARY
                    assert len(msg.data) == 16
                    kind, w, h, _rot, payload = unpack_voip_frame(msg.data)
                    assert kind == VOIP_KIND_VIDEO_SHM
                    off, flen = TG_SHM_PTR.unpack(payload)
                    dl_received.append((off, w, h, bytes(mm[off : off + flen])))

                assert dl_received[0] == (0, 240, 426, dl_f1)
                assert dl_received[1] == (slot_size, 240, 426, dl_f2)

                # Send invalid out-of-bounds SHM pointer (must be safely ignored)
                bad_ptr = TG_SHM_PTR.pack(slot_size * 8, len(ul_f1))
                await ws.send_bytes(tg_pack_frame(TG_KIND_SHM, 426, 240, bad_ptr))

                # Send valid uplink SHM frame in first uplink slot (slot 4)
                ul_off = slot_size * 4
                mm[ul_off : ul_off + len(ul_f1)] = ul_f1
                await ws.send_bytes(
                    tg_pack_frame(TG_KIND_SHM, 426, 240, TG_SHM_PTR.pack(ul_off, len(ul_f1)), rotation=90)
                )
                await asyncio.wait_for(wire_backend.uplink_video_event.wait(), timeout=3.0)
                assert wire_backend.uplink_video == [(426, 240, 90, ul_f1)]
            finally:
                mm.close()
        await voip.hangup(call_id)
    finally:
        await server.stop()

    assert not shm_path.exists()
    assert list(shm_dir.glob("*.shm")) == []

    # 3. Full E2E BridgeCore <-> WeChatdServer over SHM (and then fallback with shm_dir=None)
    for use_shm in (True, False):
        e2e_shm_dir = (tmp_path / "e2e_shm") if use_shm else None
        if e2e_shm_dir is not None:
            e2e_shm_dir.mkdir(exist_ok=True)
        e2e_watcher = FakeWatcher()
        e2e_atspi = FakeAtspi(_make_main_and_voip_tree("Alice", voip_window=incoming_win))
        e2e_ui = UIQueue(atspi=e2e_atspi, x11=FakeX11(), watcher=e2e_watcher, jitter=JitterConfig(enabled=False))
        e2e_media = FakeVoipMediaBackend(
            downlink_audio=[],
            downlink_video=[(240, 426, dl_f1), (240, 426, dl_f2)],
        )
        e2e_voip = VoipManager(
            atspi=e2e_atspi,
            ui_queue=e2e_ui,
            watcher=e2e_watcher,
            supervisor=fake_sup,
            media_backend_factory=lambda m=e2e_media: m,
            video_quality="240p",
            auto_orientation=True,
            shm_dir=e2e_shm_dir,
        )
        e2e_server = WeChatdServer(
            token="e2e-shm-tok",
            watcher=e2e_watcher,
            ui_queue=e2e_ui,
            atspi=e2e_atspi,
            supervisor=fake_sup,
            voip=e2e_voip,
            host="127.0.0.1",
            port=0,
            staging_dir=tmp_path / f"staging_{use_shm}",
        )
        await e2e_server.start()

        store = Store(tmp_path / f"bridge_shm_{use_shm}.db")
        owner_id = 10001
        store.owner = owner_id
        store.link("wxid_alice", -20001, "Alice")
        p2p_driver = FakeTgP2PDriver(connect_outcome="connected")
        client = WeChatdClient(base_url=f"http://127.0.0.1:{e2e_server.bound_port}", token="e2e-shm-tok")
        cfg = BridgeConfig(
            tg_api_id=12345,
            tg_api_hash="hash",
            tg_bot_token="123:ABC",
            data_dir=tmp_path,
            call_relay_enabled=True,
            voip_video_quality="240p",
            voip_auto_orientation=True,
        )
        core = BridgeCore(
            config=cfg,
            store=store,
            wechat=client,
            bot=FakeBotClient(),
            user=FakeMTProtoAccount(owner_id, username="owner_shm", phone="15550001111"),
            relay=FakeMTProtoAccount(20002, username="relay_shm", phone="15550002222"),
            user_authorized=True,
            relay_authorized=True,
            call_driver=p2p_driver,
        )
        sse_task = asyncio.create_task(core.run_sse_loop())
        try:
            await e2e_voip.poll_once()
            await asyncio.wait_for(p2p_driver.connected_event.wait(), timeout=3.0)
            for _ in range(50):
                if len(p2p_driver.sent_video) >= 2:
                    break
                await asyncio.sleep(0.02)
            assert p2p_driver.sent_video == [
                (owner_id, 240, 426, dl_f1),
                (owner_id, 240, 426, dl_f2),
            ]

            sess = core.calls.active_session
            assert sess is not None
            if use_shm:
                assert sess.shm_mm is not None
                assert e2e_shm_dir is not None
                if os.name != "nt":
                    for _ in range(30):
                        if not list(e2e_shm_dir.glob("*.shm")):
                            break
                        await asyncio.sleep(0.01)
                    assert list(e2e_shm_dir.glob("*.shm")) == []
            else:
                assert sess.shm_mm is None

            # Send 2 uplink video frames (space past 12fps throttle window)
            await p2p_driver.simulate_owner_camera(owner_id, 426, 240, 0, ul_f1)
            sess.last_ul_video_ts = (sess.last_ul_video_ts or time.monotonic()) - 0.5
            await p2p_driver.simulate_owner_camera(owner_id, 426, 240, 90, ul_f2)
            for _ in range(40):
                if len(e2e_media.uplink_video) >= 2:
                    break
                await asyncio.sleep(0.02)
            assert e2e_media.uplink_video == [
                (426, 240, 0, ul_f1),
                (426, 240, 90, ul_f2),
            ]
            if use_shm:
                assert sess.shm_ul_seq == 2
            else:
                assert sess.shm_ul_seq == 0

            await p2p_driver.simulate_owner_hangup(owner_id)
            for _ in range(30):
                if not e2e_voip.has_active_call:
                    break
                await asyncio.sleep(0.03)
            assert sess.shm_mm is None
            await e2e_voip.stop()
            if e2e_shm_dir is not None:
                assert list(e2e_shm_dir.glob("*.shm")) == []
        finally:
            await core.stop()
            sse_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sse_task
            await client.close()
            await e2e_server.stop()
            store.close()


async def test_tg_bridge_uplink_video_fps_throttle_and_socket_backpressure(tmp_path: Path) -> None:
    from tg_bridge.calls import BridgedCallSession, CallBridgeManager

    class _FakeTransport:
        def __init__(self) -> None:
            self.buf_size = 0

        def get_write_buffer_size(self) -> int:
            return self.buf_size

    class _FakeWs:
        def __init__(self) -> None:
            self.closed = False
            self.transport_obj = _FakeTransport()
            self._writer = SimpleNamespace(transport=self.transport_obj)
            self.sent: list[bytes] = []

        async def send_bytes(self, data: bytes) -> None:
            self.sent.append(data)

    store = Store(tmp_path / "throttle.db")
    store.owner = 10001
    cfg = BridgeConfig(tg_api_id=1, tg_api_hash="h", tg_bot_token="1:A", data_dir=tmp_path, voip_video_quality="240p")
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=WeChatdClient(base_url="http://127.0.0.1:9", token="t"),
        bot=FakeBotClient(),
        call_driver=FakeTgP2PDriver(),
    )
    mgr: CallBridgeManager = core.calls
    fake_ws = _FakeWs()
    sess = BridgedCallSession(
        call_id="wxcall_thr",
        thread_id="wxid_alice",
        peer_name="Alice",
        media="video",
        direction="inbound",
        wx_state="connected",
        tg_state="connected",
        virtual_cam_ready=True,
        video_quality="240p",
        video_width=426,
        video_height=240,
        video_fps=12,
        owner_id=10001,
        media_ws=fake_ws,  # type: ignore[arg-type]
    )
    mgr._session = sess

    i420 = b"\x66" * ((426 * 240 * 3) // 2)
    try:
        # 1. First frame passes; immediate back-to-back frame is dropped by 12fps throttle
        await mgr._on_tg_video_frame(10001, 426, 240, 0, i420)
        await mgr._on_tg_video_frame(10001, 426, 240, 0, i420)
        assert len(fake_ws.sent) == 1
        ts_after_first = sess.last_ul_video_ts
        assert ts_after_first is not None

        # 2. Once >= 0.92 / 12s elapses, next frame passes
        sess.last_ul_video_ts = ts_after_first - 0.1
        await mgr._on_tg_video_frame(10001, 426, 240, 0, i420)
        assert len(fake_ws.sent) == 2

        # 3. Under socket write-buffer backpressure (> max(len*2, 262144)), frame is dropped
        #    and `last_ul_video_ts` is NOT advanced so recovery is immediate.
        aged_ts = (sess.last_ul_video_ts or time.monotonic()) - 1.0
        sess.last_ul_video_ts = aged_ts
        fake_ws.transport_obj.buf_size = 512 * 1024
        await mgr._on_tg_video_frame(10001, 426, 240, 0, i420)
        assert len(fake_ws.sent) == 2
        assert sess.last_ul_video_ts == aged_ts

        # 4. Once backpressure clears, next frame is forwarded immediately
        fake_ws.transport_obj.buf_size = 0
        await mgr._on_tg_video_frame(10001, 426, 240, 0, i420)
        assert len(fake_ws.sent) == 3
    finally:
        await core.wechat.close()
        store.close()


async def test_tg_bridge_lazy_pytgcalls_and_raw_incoming_call_discard(tmp_path: Path) -> None:
    from telethon.tl import functions, types

    class _RelayWithEvents(FakeMTProtoAccount):
        def __init__(self, user_id: int) -> None:
            super().__init__(user_id, username="relay_lazy", phone="15550002222")
            self.handlers: list[tuple[Any, Any]] = []

        def add_event_handler(self, callback: Any, event: Any = None) -> None:
            self.handlers.append((callback, event))

        def remove_event_handler(self, callback: Any, _event: Any = None) -> int:
            before = len(self.handlers)
            self.handlers = [(cb, ev) for cb, ev in self.handlers if cb != callback]
            return before - len(self.handlers)

    store = Store(tmp_path / "lazy.db")
    owner_id = 10001
    store.owner = owner_id
    bot = FakeBotClient()
    owner_user = FakeMTProtoAccount(owner_id, username="owner_lazy", phone="15550001111")
    relay = _RelayWithEvents(20002)
    cfg = BridgeConfig(
        tg_api_id=123,
        tg_api_hash="hash",
        tg_bot_token="123:ABC",
        data_dir=tmp_path,
        call_relay_enabled=True,
    )
    core = BridgeCore(
        config=cfg,
        store=store,
        wechat=WeChatdClient(base_url="http://127.0.0.1:9", token="t"),
        bot=bot,
        user=owner_user,
        relay=relay,
        user_authorized=True,
        relay_authorized=True,
        call_driver=None,
    )
    try:
        # 1. ensure_driver_ready() stays lazy: does NOT construct/start PyTgCallsP2PDriver!
        await core.calls.ensure_driver_ready()
        await core.calls.ensure_driver_ready()  # idempotent
        assert core.calls._driver is None
        assert len(relay.handlers) == 1
        raw_handler = relay.handlers[0][0]

        # 2. Raw incoming PhoneCallRequested from owner while idle is cleanly discarded + hints user
        proto = types.PhoneCallProtocol(min_layer=65, max_layer=92, library_versions=["4.0.0"])
        upd_owner = types.UpdatePhoneCall(
            phone_call=types.PhoneCallRequested(
                id=777,
                access_hash=888,
                date=0,
                admin_id=owner_id,
                participant_id=20002,
                g_a_hash=b"\x00" * 32,
                protocol=proto,
            )
        )
        await raw_handler(upd_owner)
        discards = [r for r in relay.requests if isinstance(r, functions.phone.DiscardCallRequest)]
        assert len(discards) == 1
        assert discards[0].peer.id == 777
        assert discards[0].peer.access_hash == 888
        assert isinstance(discards[0].reason, types.PhoneCallDiscardReasonBusy)
        assert any("当前没有待接听的微信来电" in m["text"] for m in bot.sent)
        assert core.calls._driver is None

        # 3. Non-owner incoming PhoneCallRequested is discarded without messaging owner
        sent_before = len(bot.sent)
        upd_stranger = types.UpdatePhoneCall(
            phone_call=types.PhoneCallRequested(
                id=999,
                access_hash=111,
                date=0,
                admin_id=999999,
                participant_id=20002,
                g_a_hash=b"\x00" * 32,
                protocol=proto,
            )
        )
        await raw_handler(upd_stranger)
        discards = [r for r in relay.requests if isinstance(r, functions.phone.DiscardCallRequest)]
        assert len(discards) == 2
        assert discards[1].peer.id == 999
        assert len(bot.sent) == sent_before
        assert core.calls._driver is None

        # 4. stop() detaches the raw handler cleanly
        await core.calls.stop()
        assert relay.handlers == []
    finally:
        await core.wechat.close()
        store.close()


def test_key_extractor_skips_redundant_cache_disk_writes(tmp_path: Path) -> None:
    import hashlib
    import hmac
    import struct

    from wechat_box.key_extractor import (
        SQLCIPHER4_HMAC_SIZE,
        SQLCIPHER4_PAGE_SIZE,
        SQLCIPHER4_SALT_SIZE,
        KeyExtractor,
        derive_sqlcipher4_hmac_key,
        verify_sqlcipher4_page1,
    )

    def _make_sqlcipher4_page1(raw_key: bytes, salt: bytes) -> bytes:
        body = bytes((i * 17 + 3) & 0xFF for i in range(SQLCIPHER4_PAGE_SIZE - SQLCIPHER4_SALT_SIZE - SQLCIPHER4_HMAC_SIZE))
        mac_key = derive_sqlcipher4_hmac_key(raw_key, salt)
        mac = hmac.new(mac_key, body + struct.pack("<I", 1), hashlib.sha512).digest()
        page1 = salt + body + mac
        assert verify_sqlcipher4_page1(page1, raw_key)
        return page1

    db_dir = tmp_path / "db_storage"
    (db_dir / "message").mkdir(parents=True)
    (db_dir / "contact").mkdir(parents=True)
    cache_path = tmp_path / "db_keys.json"
    proc_root = tmp_path / "proc"
    pid_dir = proc_root / "4242"
    pid_dir.mkdir(parents=True)

    key1 = bytes(range(1, 33))
    salt1 = bytes(range(101, 117))
    (db_dir / "message" / "message_0.db").write_bytes(_make_sqlcipher4_page1(key1, salt1))

    key2 = bytes(range(41, 73))
    salt2 = bytes(range(121, 137))

    mem_blob = (
        b"\x00" * 64
        + f"x'{key1.hex()}{salt1.hex()}'".encode("ascii")
        + b"\x00" * 64
        + f"x'{key2.hex()}{salt2.hex()}'".encode("ascii")
        + b"\x00" * 64
    )
    (pid_dir / "mem").write_bytes(mem_blob)
    (pid_dir / "maps").write_text(f"00000000-{len(mem_blob):08x} rw-p 00000000 00:00 0 [heap]\n", encoding="utf-8")

    extractor = KeyExtractor(db_dir, cache_path, proc_root=proc_root)
    save_calls = 0
    orig_save = extractor.save_cached_keys

    def _counting_save(keys: dict[str, str]) -> None:
        nonlocal save_calls
        save_calls += 1
        orig_save(keys)

    extractor.save_cached_keys = _counting_save  # type: ignore[method-assign]

    # 1. Initial extraction persists keys once
    res1 = extractor.extract_for_pid(4242)
    assert res1 == {"message/message_0.db": key1.hex()}
    assert save_calls == 1
    st1 = cache_path.stat()

    # 2. Subsequent poll with unchanged keys MUST skip save_cached_keys disk write
    res2 = extractor.extract_for_pid(4242)
    assert res2 == res1
    assert save_calls == 1
    st2 = cache_path.stat()
    assert st2.st_ino == st1.st_ino and st2.st_mtime_ns == st1.st_mtime_ns

    # 3. Adding a new encrypted DB updates keys and persists once more
    (db_dir / "contact" / "contact.db").write_bytes(_make_sqlcipher4_page1(key2, salt2))
    res3 = extractor.extract_for_pid(4242)
    assert res3 == {
        "message/message_0.db": key1.hex(),
        "contact/contact.db": key2.hex(),
    }
    assert save_calls == 2


# ---------------------------------------------------------------------------
# 6. WeChat Linux 4.1.13 Qt6 QML Incoming Call & Answer Button Regressions
# ---------------------------------------------------------------------------


def test_atspi_voip_depth22_qml_window_and_unnamed_notification_banner() -> None:
    from wechat_box.ui.atspi_driver import LinuxAtspiBackend

    class _FakeAcc:
        def __init__(
            self,
            role: str,
            name: str = "",
            *,
            bounds: tuple[int, int, int, int] = (0, 0, 0, 0),
            states: tuple[str, ...] = ("enabled", "showing", "visible"),
            actions: tuple[str, ...] = (),
            children: list[_FakeAcc] | None = None,
        ) -> None:
            self._role = role
            self._name = name
            self._bounds = bounds
            self._states = states
            self._actions = actions
            self._children = list(children or [])

        def get_role_name(self) -> str:
            return self._role

        def get_name(self) -> str:
            return self._name

        def get_description(self) -> str:
            return ""

        def get_text_iface(self) -> Any:
            return None

        def get_state_set(self) -> Any:
            return SimpleNamespace(get_states=lambda: list(self._states))

        def get_component_iface(self) -> Any:
            bx, by, bw, bh = self._bounds
            return SimpleNamespace(
                get_extents=lambda _coord: SimpleNamespace(x=bx, y=by, width=bw, height=bh),
            )

        def get_action_iface(self) -> Any:
            if not self._actions:
                return None
            return SimpleNamespace(
                get_n_actions=lambda: len(self._actions),
                get_action_name=lambda idx: self._actions[idx],
                do_action=lambda _idx: True,
            )

        def get_child_count(self) -> int:
            return len(self._children)

        def get_child_at_index(self, idx: int) -> _FakeAcc:
            return self._children[idx]

    # Case A: Main "WeChat" frame (bounds 0,0,0,0) + secondary 22-layer Qt6 QML VoIP window ("WeChat", bounds 0,0,0,0)
    # whose inner QML tree holds real bounds (892, 8, 380, 640) and depth-21 leaf controls in English UI.
    leaf_row = _FakeAcc(
        "panel",
        "",
        bounds=(892, 500, 380, 110),
        children=[
            _FakeAcc("static", "Alice", bounds=(980, 120, 120, 28)),
            _FakeAcc("static", "Alice invites you to a video call", bounds=(930, 160, 280, 24)),
            _FakeAcc("push button", "Decline", bounds=(950, 530, 60, 60), actions=("press",)),
            _FakeAcc("push button", "Accept", bounds=(1150, 530, 60, 60), actions=("press",)),
        ],
    )
    deep_qml = leaf_row
    for _ in range(20):
        deep_qml = _FakeAcc("panel", "", bounds=(892, 8, 380, 640), children=[deep_qml])

    main_frame = _FakeAcc(
        "frame",
        "WeChat",
        bounds=(0, 0, 0, 0),
        children=[
            _FakeAcc("entry", "Search", bounds=(70, 30, 200, 30), states=("editable", "showing", "visible")),
        ],
    )
    voip_frame = _FakeAcc("window", "WeChat", bounds=(0, 0, 0, 0), children=[deep_qml])
    app_a = _FakeAcc("application", "wechat", children=[main_frame, voip_frame])

    be = LinuxAtspiBackend()
    be._atspi = SimpleNamespace(
        CoordType=SimpleNamespace(SCREEN=0),
        state_get_name=lambda s: s,
        get_desktop=lambda _idx: SimpleNamespace(
            get_child_count=lambda: 1,
            get_child_at_index=lambda _i: app_a,
        ),
    )

    voip_root_a = be.get_voip_window_root()
    snap_a = inspect_voip_window(voip_root_a)
    assert snap_a.state == "ringing_in"
    assert snap_a.media == "video"
    assert snap_a.peer_name == "Alice"
    assert snap_a.window_bounds == (892, 8, 380, 640)
    assert snap_a.answer_button is not None
    assert snap_a.answer_button.center == (1180, 560)

    # Case B: Frameless unnamed top-level QML incoming-call banner (`role="panel"`, `name=""`)
    # with icon-only unnamed circular Reject & Accept buttons!
    toast_banner = _FakeAcc(
        "panel",
        "",
        bounds=(912, 8, 360, 88),
        children=[
            _FakeAcc("static", "Bob", bounds=(968, 22, 120, 22)),
            _FakeAcc("static", "invites you to a voice call", bounds=(968, 48, 180, 20)),
            _FakeAcc("push button", "", bounds=(1180, 36, 32, 32), actions=("press",)),
            _FakeAcc("push button", "", bounds=(1226, 36, 32, 32), actions=("press",)),
        ],
    )
    app_b = _FakeAcc("application", "wechat", children=[main_frame, toast_banner])
    be._atspi = SimpleNamespace(
        CoordType=SimpleNamespace(SCREEN=0),
        state_get_name=lambda s: s,
        get_desktop=lambda _idx: SimpleNamespace(
            get_child_count=lambda: 1,
            get_child_at_index=lambda _i: app_b,
        ),
    )

    voip_root_b = be.get_voip_window_root()
    snap_b = inspect_voip_window(voip_root_b)
    assert snap_b.state == "ringing_in"
    assert snap_b.media == "voice"
    assert snap_b.peer_name == "Bob"
    assert snap_b.window_bounds == (912, 8, 360, 88)
    assert snap_b.answer_button is not None
    assert snap_b.answer_button.center == (1242, 52)
    assert snap_b.reject_button is not None
    assert snap_b.reject_button.center == (1196, 52)


def test_qml_static_caption_below_circle_and_video_switch_priority() -> None:
    # 1. Separate unnamed circular QML button (60x60) ABOVE `role="static"` caption ("接受" / "拒绝")
    #    plus a "语音接听" / "切到语音接听" secondary control higher up in the incoming video call window.
    voip_win = AtspiNode(
        role="window",
        name="视频通话",
        bounds=(400, 80, 480, 640),
        children=[
            AtspiNode(role="static", name="Alice", bounds=(580, 140, 120, 28)),
            AtspiNode(role="static", name="邀请你进行视频通话", bounds=(540, 180, 200, 24)),
            # Secondary "switch to voice answer" appears EARLIER in pre-order traversal!
            AtspiNode(role="panel", name="", bounds=(764, 410, 60, 48), actions=["press"]),
            AtspiNode(role="static", name="语音接听", bounds=(764, 462, 60, 18)),
            # Main Decline circular icon + static caption below it
            AtspiNode(role="panel", name="", bounds=(456, 500, 60, 60)),
            AtspiNode(role="static", name="拒绝", bounds=(464, 570, 44, 20)),
            # Main Accept circular icon + static caption below it
            AtspiNode(role="panel", name="", bounds=(764, 500, 60, 60)),
            AtspiNode(role="static", name="接受", bounds=(772, 570, 44, 20)),
        ],
    )
    snap = inspect_voip_window(AtspiNode(role="application", name="wechat", children=[voip_win]))
    assert snap.state == "ringing_in"
    assert snap.media == "video"
    assert snap.answer_button is not None
    # Click center MUST hit the 60x60 circular button (y=500..560), NOT "语音接听" (y=410..480) or caption (y=570..590)!
    assert snap.answer_button.center == (794, 530)
    assert snap.reject_button is not None
    assert snap.reject_button.center == (486, 530)

    # 2. Tall QML column container wrapping both upper circular icon and lower static text caption
    col_voip_win = AtspiNode(
        role="window",
        name="Voice Call",
        bounds=(880, 8, 360, 640),
        children=[
            AtspiNode(role="static", name="Charlie", bounds=(980, 110, 140, 26)),
            AtspiNode(role="static", name="Waiting for Charlie to accept", bounds=(930, 150, 260, 22)),
            AtspiNode(
                role="panel",
                name="",
                bounds=(1030, 510, 60, 96),
                children=[
                    AtspiNode(role="image", name="", bounds=(1030, 510, 60, 60)),
                    AtspiNode(role="static", name="Cancel", bounds=(1036, 584, 48, 20)),
                ],
            ),
        ],
    )
    snap_dial = inspect_voip_window(AtspiNode(role="application", name="wechat", children=[col_voip_win]))
    # "Waiting for Charlie to accept" MUST NOT match "accept" as answer_button!
    assert snap_dial.state == "dialing_out"
    assert snap_dial.answer_button is None
    assert snap_dial.hangup_button is not None
    assert snap_dial.hangup_button.center == (1060, 540)


def test_pillow_voip_buttons_top_right_banner_4_1_13_green_and_green_noise_clustering() -> None:
    # Case A: 1280x800 desktop with main chat noise (unread red dot, outgoing green bubbles, green Send(S) pill)
    # AND a compact top-right incoming-call banner at (912, 8, 360, 84) with 30x30 Red & WeChat 4.1.13 Green circles.
    desktop = Image.new("RGB", (1280, 800), (250, 250, 250))
    draw = ImageDraw.Draw(desktop)
    # Left session list unread red badge (16x16)
    draw.ellipse((270, 140, 286, 156), fill=(250, 81, 81))
    # Outgoing light-green 4.1.13 chat bubble (#A6F29C)
    draw.rectangle((920, 420, 1210, 462), fill=(166, 242, 156))
    # Active rectangular green Send(S) composer button (84x34, aspect ~2.47)
    draw.rectangle((1156, 740, 1240, 774), fill=(7, 193, 96))
    # Top-right incoming call toast banner (912, 8, 360, 84)
    draw.rectangle((912, 8, 1272, 92), fill=(38, 40, 44))
    # 30x30 Red Reject circle at (1184, 35, 30, 30) -> center (1199, 50) with white handset bar
    draw.ellipse((1184, 35, 1214, 65), fill=(250, 81, 81))
    draw.rectangle((1192, 48, 1206, 52), fill=(255, 255, 255))
    # 30x30 4.1.13 sRGB Green Accept circle at (1228, 35, 30, 30) -> center (1243, 50) with white handset cutout
    draw.ellipse((1228, 35, 1258, 65), fill=(76, 217, 100))
    draw.rectangle((1237, 45, 1249, 55), fill=(255, 255, 255))

    buf_a = io.BytesIO()
    desktop.save(buf_a, format="PNG")
    png_a = buf_a.getvalue()

    for test_bounds in ((912, 8, 360, 84), (0, 0, 1280, 800), None):
        pts_a = find_voip_action_buttons_pillow(png_a, bounds=test_bounds)
        assert pts_a["accept"] is not None, f"Failed for bounds={test_bounds}"
        assert 1233 <= pts_a["accept"][0] <= 1253 and 40 <= pts_a["accept"][1] <= 60
        assert pts_a["hangup"] is not None, f"Failed hangup for bounds={test_bounds}"
        assert 1189 <= pts_a["hangup"][0] <= 1209 and 40 <= pts_a["hangup"][1] <= 60

    # Case B: Incoming video call window (880, 8, 380, 640) with large green blurred avatar patch above buttons
    vid_img = Image.new("RGB", (1280, 800), (24, 26, 30))
    vdraw = ImageDraw.Draw(vid_img)
    # Green foliage in caller's blurred avatar / video preview inside lower-middle region
    vdraw.rectangle((910, 300, 1180, 430), fill=(35, 178, 85))
    # Actual bottom circular Red (940, 540, 60, 60) & Green (1140, 540, 60, 60) buttons
    vdraw.ellipse((940, 540, 1000, 600), fill=(250, 81, 81))
    vdraw.ellipse((1140, 540, 1200, 600), fill=(7, 193, 96))
    buf_b = io.BytesIO()
    vid_img.save(buf_b, format="PNG")

    pts_b = find_voip_action_buttons_pillow(buf_b.getvalue(), bounds=(880, 8, 380, 640))
    assert pts_b["accept"] is not None
    assert 1158 <= pts_b["accept"][0] <= 1182 and 558 <= pts_b["accept"][1] <= 582
    assert pts_b["hangup"] is not None
    assert 958 <= pts_b["hangup"][0] <= 982 and 558 <= pts_b["hangup"][1] <= 582


async def test_click_voip_control_answer_qml_atspi_noop_top_band_and_ring_banner_transition() -> None:
    # Simulates real WeChat 4.1.13 Qt6 QML:
    # 1) Top-right incoming call banner at y=4..68 where Accept button center is y=28 (< 36)!
    # 2) AT-SPI `click_node` returns True (Qt6 QML pressAction no-op) WITHOUT answering the call.
    # 3) First X11 click only focuses the unfocused popup window; second X11 click inside the green circle
    #    actually answers and opens an accidentally-maximized 1280x800 connected video window!
    state = {"phase": "ringing_unfocused", "x11_accept_clicks": 0}

    def _render_live_png() -> bytes:
        img = Image.new("RGB", (1280, 800), (245, 245, 245))
        draw = ImageDraw.Draw(img)
        if state["phase"] != "connected":
            draw.rectangle((912, 4, 1272, 68), fill=(36, 38, 42))
            draw.ellipse((1184, 13, 1214, 43), fill=(250, 81, 81))
            draw.ellipse((1228, 13, 1258, 43), fill=(7, 193, 96))
        else:
            draw.rectangle((0, 0, 1280, 800), fill=(20, 22, 26))
            draw.ellipse((608, 690, 672, 754), fill=(250, 81, 81))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    def _current_voip_tree() -> AtspiNode:
        if state["phase"] != "connected":
            win = AtspiNode(
                role="window",
                name="WeChat",
                bounds=(912, 4, 360, 64),
                children=[
                    AtspiNode(role="static", name="Alice", bounds=(964, 12, 100, 20)),
                    AtspiNode(role="static", name="invites you to a video call", bounds=(964, 36, 190, 18)),
                    AtspiNode(role="push button", name="Decline", bounds=(1184, 13, 30, 30), actions=["press"]),
                    AtspiNode(role="push button", name="Accept", bounds=(1228, 13, 30, 30), actions=["press"]),
                ],
            )
        else:
            win = AtspiNode(
                role="window",
                name="Video Call",
                bounds=(0, 0, 1280, 800),
                children=[
                    AtspiNode(role="static", name="Alice", bounds=(580, 80, 120, 28)),
                    AtspiNode(role="static", name="00:01", bounds=(600, 650, 80, 24)),
                    AtspiNode(role="push button", name="Hang Up", bounds=(608, 690, 64, 64), actions=["press"]),
                ],
            )
        return AtspiNode(role="application", name="wechat", children=[win])

    class _QmlNoopAtspi:
        def __init__(self) -> None:
            self.atspi_clicks = 0

        def get_wechat_root(self) -> AtspiNode:
            return _current_voip_tree()

        def get_voip_window_root(self) -> AtspiNode:
            return _current_voip_tree()

        def click_node(self, _node: AtspiNode) -> bool:
            # Qt6 QQuickAccessibleAttached returns True for press without firing QML MouseArea!
            self.atspi_clicks += 1
            return True

    class _FocusFirstX11(FakeX11):
        def __init__(self) -> None:
            super().__init__()
            self.raised: list[tuple[int, int, int, int]] = []
            self.configured: list[tuple[tuple[int, int, int, int], int, int]] = []

        async def capture_screen_png(self) -> bytes:
            return _render_live_png()

        async def raise_voip_window(
            self,
            bounds: tuple[int, int, int, int],
        ) -> tuple[int, int, int, int] | None:
            self.raised.append(bounds)
            return (912, 4, 360, 64) if state["phase"] != "connected" else (0, 0, 1280, 800)

        async def configure_voip_window(
            self,
            bounds: tuple[int, int, int, int],
            target_width: int,
            target_height: int,
        ) -> tuple[int, int, int, int] | None:
            self.configured.append((bounds, target_width, target_height))
            return (1280 - target_width - 8, 8, target_width, target_height)

        async def move_mouse(self, x: int, y: int) -> None:
            self.events.append(("move_mouse", (x, y)))

        async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
            await super().click(x, y, button=button, clicks=clicks)
            if 1228 <= x <= 1258 and 13 <= y <= 43:
                state["x11_accept_clicks"] += 1
                if state["phase"] == "ringing_unfocused":
                    state["phase"] = "ringing_focused"
                elif state["phase"] == "ringing_focused":
                    state["phase"] = "connected"

    watcher = FakeWatcher()
    qml_atspi = _QmlNoopAtspi()
    fx11 = _FocusFirstX11()
    ui = UIQueue(
        atspi=qml_atspi,  # type: ignore[arg-type]
        x11=fx11,
        watcher=watcher,
        jitter=JitterConfig(enabled=False),
        switch_settle_sec=0.02,
    )
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_mic_ready=True,
        virtual_spk_ready=True,
        virtual_cam_ready=False,
        config=SimpleNamespace(display=":1", vnc_geometry="1280x800"),
    )
    voip = VoipManager(atspi=qml_atspi, ui_queue=ui, watcher=watcher, supervisor=fake_sup)  # type: ignore[arg-type]

    # 1. Detect inbound video call from compact top-right banner
    await voip.poll_once()
    assert voip.current_call is not None
    assert voip.current_call.state == "ringing_in"

    # 2. Answer call: must overcome y<36 top-band check, Qt6 AT-SPI no-op, AND unfocused first click!
    await voip.answer()
    assert state["phase"] == "connected"
    assert state["x11_accept_clicks"] == 2

    # 3. Simulate an intermediate poll if WeChat briefly hadn't closed the ring banner yet, followed by connected window:
    #    poll_once on connected 1280x800 window MUST still configure/unmaximize it to 360x640!
    await voip.poll_once()
    assert len(fx11.configured) == 1
    assert fx11.configured[0][1] == 360 and fx11.configured[0][2] >= 640


async def test_x11_find_and_raise_voip_window_never_picks_fullscreen_main_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    from wechat_box.x11_input import LinuxX11Backend

    monkeypatch.setattr(shutil, "which", lambda cmd: f"/usr/bin/{cmd}" if cmd == "xdotool" else None)
    x11 = LinuxX11Backend(display=":1", viewport=(1280, 800), jitter=JitterConfig(enabled=False))
    x11._xtest = None

    ran_cmds: list[list[str]] = []

    async def _fake_run_cmd(args: list[str]) -> bytes:
        ran_cmds.append(list(args))
        if args[:3] == ["xdotool", "search", "--onlyvisible"]:
            return b"1001\n1002\n"
        if args[:3] == ["xdotool", "getwindowgeometry", "--shell"]:
            wid = args[3]
            if wid == "1001":
                return b"WINDOW=1001\nX=0\nY=0\nWIDTH=1280\nHEIGHT=800\n"
            return b"WINDOW=1002\nX=912\nY=8\nWIDTH=360\nHEIGHT=88\n"
        if args[:2] == ["xdotool", "getwindowname"]:
            return b"WeChat\n"
        return b""

    monkeypatch.setattr(x11, "_run_cmd", _fake_run_cmd)

    # Even when AT-SPI fallback passed fullscreen bounds (0, 0, 1280, 800) or (0, 0, 0, 0),
    # _find_voip_x11_window / raise_voip_window MUST pick standalone VoIP window 1002, NEVER main window 1001!
    for fallback_bounds in ((0, 0, 1280, 800), (0, 0, 0, 0)):
        geom = await x11.raise_voip_window(fallback_bounds)
        assert geom == (912, 8, 360, 88)
        raise_calls = [c for c in ran_cmds if "windowraise" in c]
        assert raise_calls
        assert "1002" in raise_calls[-1]
        assert "1001" not in raise_calls[-1]
        assert "windowsize" not in raise_calls[-1]


async def test_call_relay_enabled_env_toggle(tmp_path: Path) -> None:
    """CALL_RELAY_ENABLED controls whether auxiliary TG relay call answering/bridging is enabled."""
    from tg_bridge.config import load_config

    base_env = {"TG_API_ID": "123", "TG_API_HASH": "hash", "TG_BOT_TOKEN": "1:tok"}

    # 1. Config parsing: env-only CALL_RELAY_ENABLED, default False; no alias and no config.toml duplication
    cfg_default = load_config(env=base_env, dotenv_path=None, toml_path=None)
    assert cfg_default.call_relay_enabled is False

    cfg_env_on = load_config(env={**base_env, "CALL_RELAY_ENABLED": "1"}, dotenv_path=None, toml_path=None)
    assert cfg_env_on.call_relay_enabled is True

    cfg_env_true = load_config(env={**base_env, "CALL_RELAY_ENABLED": "true"}, dotenv_path=None, toml_path=None)
    assert cfg_env_true.call_relay_enabled is True

    cfg_env_off = load_config(env={**base_env, "CALL_RELAY_ENABLED": "0"}, dotenv_path=None, toml_path=None)
    assert cfg_env_off.call_relay_enabled is False

    cfg_unknown_alias = load_config(env={**base_env, "TG_RELAY_CALL_ENABLED": "1"}, dotenv_path=None, toml_path=None)
    assert cfg_unknown_alias.call_relay_enabled is False

    toml_file = tmp_path / "config.toml"
    toml_file.write_text("[bridge]\ncall_relay_enabled = true\n[media]\ncall_relay_enabled = true\n", encoding="utf-8")
    cfg_toml_ignored = load_config(env=base_env, dotenv_path=None, toml_path=toml_file)
    assert cfg_toml_ignored.call_relay_enabled is False

    # 2. Runtime behavior when call_relay_enabled=False
    store = Store(tmp_path / "bridge_relay_off.db")
    owner_id = 55509
    peer_chat_id = -88901
    store.owner = owner_id
    store.link("wxid_alice", peer_chat_id, "Alice")

    bot = FakeBotClient()
    owner_user = FakeMTProtoAccount(owner_id, username="owner555")
    valid_relay = FakeMTProtoAccount(77709, username="helper777")
    p2p_driver = FakeTgP2PDriver(connect_outcome="connected")
    wechat_stub = SimpleNamespace(
        calls_current=lambda: asyncio.sleep(0, result={"active_call": None}),
        hangup_call=lambda _cid: asyncio.sleep(0, result={"ok": True}),
    )
    cfg_off = BridgeConfig(
        tg_api_id=123,
        tg_api_hash="abc",
        tg_bot_token="1:B",
        data_dir=tmp_path,
        call_relay_enabled=False,
    )
    core = BridgeCore(
        config=cfg_off,
        store=store,
        wechat=wechat_stub,  # type: ignore[arg-type]
        bot=bot,
        user=owner_user,
        relay=valid_relay,
        user_authorized=True,
        relay_authorized=True,
        call_driver=p2p_driver,
    )

    try:
        # relay_ready MUST be False even when a relay object was supplied
        assert core.relay_enabled is False
        assert core.relay_ready is False

        # /status relay summary reports disabled cleanly
        summary = await core.calls.get_relay_summary()
        assert "CALL_RELAY_ENABLED" in summary and "已关闭" in summary

        # /login relay refuses cleanly instead of starting login flow
        login_reply = await core.commands.handle_command(
            text="/login relay",
            chat_id=owner_id,
            sender_id=owner_id,
            is_private=True,
        )
        assert login_reply is not None and "CALL_RELAY_ENABLED" in login_reply
        assert core.relay_login.active is False

        # /call and start_outbound_call refuse cleanly with CALL_RELAY_ENABLED hint
        out_res = await core.calls.start_outbound_call(
            thread_id="wxid_alice",
            peer_name="Alice",
            media="voice",
            notify_chat_id=peer_chat_id,
        )
        assert out_res["ok"] is False
        assert "CALL_RELAY_ENABLED" in str(out_res["message"])

        # Incoming WeChat call sends card with reject button only, does NOT ring TG or nag /login relay
        await core.calls.on_call_offered(
            {
                "call_id": "call_off_1",
                "thread_id": "wxid_alice",
                "peer_name": "Alice",
                "media": "voice",
                "state": "ringing_in",
            }
        )
        await asyncio.sleep(0.05)
        assert p2p_driver.connect_calls == []
        assert bot.sent
        card = bot.sent[-1]
        assert "CALL_RELAY_ENABLED" in card["text"]
        assert "/login relay" not in card["text"]
        btn_texts = [btn.text for row in (card.get("buttons") or []) for btn in row]
        assert any("拒接" in t for t in btn_texts)
        assert not any("呼叫我的 TG" in t for t in btn_texts)

        # Clicking a stale "ring" button returns disabled alert toast
        ring_res = await core.calls.handle_callback(
            f"{CALL_CALLBACK_PREFIX}ring:call_off_1",
            sender_id=owner_id,
            chat_id=peer_chat_id,
            msg_id=card["id"],
        )
        assert ring_res["alert"] is True
        assert "CALL_RELAY_ENABLED" in ring_res["toast"]
    finally:
        await core.stop()
        store.close()



