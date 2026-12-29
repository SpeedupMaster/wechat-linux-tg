"""Unit tests for virtual camera uplink feeder, crop/pad fit, and non-upscaling downlink dimensions.

Covers:
- Persistent `VirtualCamFeeder` started on video call offered/dial/answer when `virtual_cam_ready`
  and stopped on `_finish_call`/`stop` (never started for voice calls).
- Low-FPS placeholder I420 frames before first TG frame and fallback after >stale_timeout stall.
- Two-stage uplink topology: rotation/resolution changes replace only the scaler subprocess
  while keeping the V4L2 writer subprocess alive without interruption.
- `voip_uplink_fit` (`crop` default vs `pad`) in `_build_uplink_video_vf`, `config.py`, and `config.example.toml`.
- Non-upscaling `resolve_voip_video_dimensions` consistent between `VoipCall.to_dict` and FFmpeg downlink.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import shutil
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from wechat_box.atspi_tree import AtspiNode
from wechat_box.config import load_daemon_config
from wechat_box.ui_queue import UIQueue, UIQueueError
from wechat_box.voip import (
    LinuxVoipMediaBackend,
    VoipCall,
    VoipManager,
    _build_uplink_video_vf,
    resolve_voip_video_dimensions,
)
from wechat_box.x11_input import JitterConfig

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Fake subprocess & UI helpers (Windows-safe: no real ffmpeg/v4l2 required)
# ---------------------------------------------------------------------------


class _FakeStdin:
    def __init__(self, on_write: Any = None) -> None:
        self.chunks: list[bytes] = []
        self.closed = False
        self._on_write = on_write
        self.write_event = asyncio.Event()

    def write(self, data: bytes) -> None:
        if self.closed:
            raise BrokenPipeError("stdin closed")
        raw = bytes(data)
        self.chunks.append(raw)
        if self._on_write is not None:
            self._on_write(raw)
        self.write_event.set()

    async def drain(self) -> None:
        if self.closed:
            raise BrokenPipeError("stdin closed")
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True


class _FakeStdout:
    def __init__(self) -> None:
        self._buf = bytearray()
        self._eof = False
        self._cond = asyncio.Condition()

    def feed(self, data: bytes) -> None:
        self._buf.extend(data)

    async def feed_async(self, data: bytes) -> None:
        async with self._cond:
            self._buf.extend(data)
            self._cond.notify_all()

    async def set_eof(self) -> None:
        async with self._cond:
            self._eof = True
            self._cond.notify_all()

    async def readexactly(self, n: int) -> bytes:
        async with self._cond:
            while len(self._buf) < n and not self._eof:
                await self._cond.wait()
            if len(self._buf) < n:
                partial = bytes(self._buf)
                self._buf.clear()
                raise asyncio.IncompleteReadError(partial, n)
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out


class _FakeSubprocess:
    def __init__(
        self,
        cmd: list[str],
        *,
        scaler_out_bytes: int = 0,
        scaler_fill_byte: int = 0xAA,
        downlink_frames: list[bytes] | None = None,
    ) -> None:
        self.cmd = list(cmd)
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self._exit_event = asyncio.Event()
        self.stdout = _FakeStdout()
        self._scaler_out_bytes = scaler_out_bytes
        self._scaler_fill_byte = scaler_fill_byte
        self._in_accum = 0

        if downlink_frames:
            for f in downlink_frames:
                self.stdout.feed(f)

        on_write = None
        if scaler_out_bytes > 0:
            # Parse input -s WxH to emit 1 scaled output frame per input frame received
            in_frame_bytes = self._parse_input_frame_bytes(cmd)

            def _on_scaler_write(chunk: bytes) -> None:
                self._in_accum += len(chunk)
                while in_frame_bytes > 0 and self._in_accum >= in_frame_bytes:
                    self._in_accum -= in_frame_bytes
                    frame = bytes([self._scaler_fill_byte]) * self._scaler_out_bytes
                    asyncio.get_running_loop().create_task(self.stdout.feed_async(frame))

            on_write = _on_scaler_write

        self.stdin = _FakeStdin(on_write=on_write)

    @staticmethod
    def _parse_input_frame_bytes(cmd: list[str]) -> int:
        if "-s" in cmd:
            idx = cmd.index("-s")
            if idx + 1 < len(cmd) and "x" in cmd[idx + 1]:
                w_s, h_s = cmd[idx + 1].split("x", 1)
                return (int(w_s) * int(h_s) * 3) // 2
        return 0

    @property
    def is_v4l2_writer(self) -> bool:
        return "v4l2" in self.cmd

    @property
    def is_scaler(self) -> bool:
        return "rawvideo" in self.cmd and "pipe:1" in self.cmd and "x11grab" not in self.cmd

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self.stdin.close()
        self._exit_event.set()
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().create_task(self.stdout.set_eof())

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdin.close()
        self._exit_event.set()
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop().create_task(self.stdout.set_eof())

    async def wait(self) -> int:
        await self._exit_event.wait()
        return self.returncode if self.returncode is not None else 0


def _make_main_tree(active_chat: str = "Alice", *, voip_window: AtspiNode | None = None) -> AtspiNode:
    children: list[AtspiNode] = [
        AtspiNode(role="push button", name="聊天", bounds=(10, 80, 40, 40)),
        AtspiNode(role="entry", name="搜索", bounds=(80, 20, 220, 32), states=frozenset({"visible", "editable"})),
        AtspiNode(role="label", name=active_chat, text=active_chat, bounds=(380, 22, 260, 30)),
        AtspiNode(role="push button", name="语音聊天", bounds=(1110, 585, 32, 32), actions=["click"]),
        AtspiNode(role="push button", name="视频聊天", bounds=(1155, 585, 32, 32), actions=["click"]),
    ]
    if voip_window is not None:
        children.append(voip_window)
    return AtspiNode(role="application", name="wechat", bounds=(0, 0, 1280, 800), children=children)


class _FakeAtspi:
    def __init__(self, root: AtspiNode) -> None:
        self.root = root
        self.clicked: list[str] = []

    def get_wechat_root(self) -> AtspiNode | None:
        return self.root

    def get_voip_window_root(self) -> AtspiNode | None:
        return self.root

    def click_node(self, node: AtspiNode) -> bool:
        self.clicked.append(node.display_text)
        return True


class _FakeX11:
    async def set_clipboard_text(self, text: str) -> None:
        pass

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        pass

    async def set_clipboard_files(self, paths: Any) -> None:
        pass

    async def hotkey(self, *keys: str) -> None:
        pass

    async def key_press(self, key: str) -> None:
        pass

    async def type_text(self, text: str) -> None:
        pass

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        pass

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        pass

    async def mouse_up(self, *, button: int = 1) -> None:
        pass

    async def key_down(self, key: str) -> None:
        pass

    async def key_up(self, key: str) -> None:
        pass

    async def capture_screen_png(self) -> bytes:
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (20, 20, 20)).save(buf, format="PNG")
        return buf.getvalue()


class _FakeWatcher:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.contacts = [
            {
                "wxid": "wxid_alice",
                "remark": "Alice",
                "nickname": "Alice",
                "alias": "alice",
                "is_group": False,
                "is_official_account": False,
            }
        ]

    def get_contacts(self) -> list[dict[str, Any]]:
        return list(self.contacts)

    def resolve_contact_target(self, thread_id: str) -> dict[str, Any] | None:
        for c in self.contacts:
            if c["wxid"] == thread_id:
                return {
                    "wxid": thread_id,
                    "is_group": False,
                    "search_term": c["remark"],
                    "expected_titles": [c["remark"]],
                }
        return None

    def emit_event(self, event_type: str, data: dict[str, Any]) -> None:
        self.events.append((event_type, data))


# ---------------------------------------------------------------------------
# Req 5: voip_uplink_fit ("crop" default vs "pad") & config parsing
# ---------------------------------------------------------------------------


def test_uplink_video_vf_crop_default_and_pad_mode() -> None:
    # Explicit fit="crop": portrait 360x640 into 640x480 uses increase + crop (no black bars)
    vf_crop = _build_uplink_video_vf(360, 640, 0, 640, 480, fit="crop")
    assert vf_crop == "scale=640:480:force_original_aspect_ratio=increase:flags=fast_bilinear,crop=640:480"
    assert "pad=" not in vf_crop
    assert "decrease" not in vf_crop
    # Default fit="auto": orientation mismatch (portrait into landscape) pads instead of cropping
    assert "pad=640:480:" in _build_uplink_video_vf(360, 640, 0, 640, 480)

    # Explicit fit="crop" with rotation=90
    vf_rot_crop = _build_uplink_video_vf(640, 360, 90, 640, 480, fit="crop")
    assert vf_rot_crop == (
        "transpose=1,scale=640:480:force_original_aspect_ratio=increase:flags=fast_bilinear,crop=640:480"
    )

    # Explicit fit="pad": preserves decrease + pad
    vf_pad = _build_uplink_video_vf(360, 640, 0, 640, 480, fit="pad")
    assert vf_pad == (
        "scale=640:480:force_original_aspect_ratio=decrease:flags=fast_bilinear,pad=640:480:(ow-iw)/2:(oh-ih)/2"
    )

    # Exact match / same aspect unaffected by fit mode
    assert _build_uplink_video_vf(640, 480, 0, 640, 480, fit="crop") == ""
    assert _build_uplink_video_vf(1280, 720, 0, 640, 360, fit="crop") == "scale=640:360:flags=fast_bilinear"


def test_config_voip_uplink_fit_env_toml_and_example(tmp_path: Path) -> None:
    # Default when unset
    cfg_default = load_daemon_config(env={"WECHATD_TOKEN": "t"}, config_path=tmp_path / "missing.toml")
    assert cfg_default.voip_uplink_fit == "auto"

    # TOML value
    toml_file = tmp_path / "cfg.toml"
    toml_file.write_text('[media]\nvoip_uplink_fit = "pad"\n', encoding="utf-8")
    cfg_toml = load_daemon_config(env={"WECHATD_TOKEN": "t"}, config_path=toml_file)
    assert cfg_toml.voip_uplink_fit == "pad"

    # Env overrides TOML
    cfg_env = load_daemon_config(
        env={"WECHATD_TOKEN": "t", "VOIP_UPLINK_FIT": "CROP"},
        config_path=toml_file,
    )
    assert cfg_env.voip_uplink_fit == "crop"

    # Invalid value falls back safely to "auto"
    cfg_invalid = load_daemon_config(
        env={"WECHATD_TOKEN": "t", "VOIP_UPLINK_FIT": "stretch"},
        config_path=tmp_path / "missing.toml",
    )
    assert cfg_invalid.voip_uplink_fit == "auto"

    # config.example.toml documents voip_uplink_fit = "auto"
    with (REPO_ROOT / "config.example.toml").open("rb") as fh:
        example_cfg = tomllib.load(fh)
    assert example_cfg["media"]["voip_uplink_fit"] == "auto"


# ---------------------------------------------------------------------------
# Req 6: Downlink dimensions never upscale past grab region
# ---------------------------------------------------------------------------


def test_resolve_voip_video_dimensions_never_upscales_and_stays_even() -> None:
    # 720p portrait on 1280x800 Xvfb: grab 480x760 must NOT upscale to 720x1280!
    w1, h1 = resolve_voip_video_dimensions(480, 760, quality="720p", auto_orientation=True)
    assert w1 <= 480 and h1 <= 760
    assert w1 >= 64 and h1 >= 64
    assert w1 % 2 == 0 and h1 % 2 == 0
    assert abs((w1 / h1) - (720 / 1280)) < 0.02

    # 720p portrait on 600x800 -> exact 450x800 (9:16, no upscale)
    assert resolve_voip_video_dimensions(600, 800, quality="720p", auto_orientation=True) == (450, 800)

    # 720p portrait on 480x640 -> exact 360x640 (no upscale)
    assert resolve_voip_video_dimensions(480, 640, quality="720p", auto_orientation=True) == (360, 640)

    # 720p landscape on 1280x800 -> 1280x720 (fits within grab without upscaling)
    assert resolve_voip_video_dimensions(1280, 800, quality="720p", auto_orientation=True) == (1280, 720)

    # 720p landscape on smaller 800x500 window -> 800x450 (16:9, <= grab)
    assert resolve_voip_video_dimensions(800, 500, quality="720p", auto_orientation=True) == (800, 450)

    # 720p forced landscape on 480x640 portrait window -> 480x270 (16:9, <= grab)
    assert resolve_voip_video_dimensions(480, 640, quality="720p", auto_orientation=False) == (480, 270)

    # Very small grab 80x80 -> even and >= 64 and <= 80
    ws, hs = resolve_voip_video_dimensions(80, 80, quality="720p", auto_orientation=True)
    assert 64 <= ws <= 80 and 64 <= hs <= 80
    assert ws % 2 == 0 and hs % 2 == 0

    # Odd grab 481x641 -> even and <= grab
    wo, ho = resolve_voip_video_dimensions(481, 641, quality="720p", auto_orientation=True)
    assert wo <= 481 and ho <= 641
    assert wo % 2 == 0 and ho % 2 == 0


async def test_downlink_to_dict_matches_ffmpeg_output_for_720p_small_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bounds = (400, 20, 480, 760)
    call = VoipCall(
        call_id="wxcall_720",
        thread_id="wxid_alice",
        peer_name="Alice",
        media="video",
        direction="inbound",
        state="connected",
        window_bounds=bounds,
    )
    from wechat_box.voip import resolve_voip_video_profile

    prof_720 = resolve_voip_video_profile("720p")
    meta = call.to_dict(video_profile=prof_720, auto_orientation=True, screen_size=(1280, 800))
    expected_w, expected_h = meta["video_width"], meta["video_height"]
    assert expected_w <= 480 and expected_h <= 760

    expected_frame = b"\x22" * ((expected_w * expected_h * 3) // 2)
    spawned_cmds: list[list[str]] = []

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeSubprocess:
        spawned_cmds.append(list(cmd))
        return _FakeSubprocess(list(cmd), downlink_frames=[expected_frame])

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    backend = LinuxVoipMediaBackend(
        screen_geometry="1280x800",
        video_quality="720p",
        auto_orientation=True,
    )
    try:
        async for out_w, out_h, frame in backend.iter_downlink_video(lambda: bounds):
            assert (out_w, out_h) == (expected_w, expected_h)
            assert frame == expected_frame
            break
    finally:
        await backend.close()

    assert len(spawned_cmds) == 1
    cmd = spawned_cmds[0]
    assert "-vf" in cmd
    vf_arg = cmd[cmd.index("-vf") + 1]
    assert f"scale={expected_w}:{expected_h}:" in vf_arg


# ---------------------------------------------------------------------------
# Req 3: Persistent VirtualCamFeeder started on offered/dial/answer + placeholder
# ---------------------------------------------------------------------------


async def test_dial_video_call_starts_feeder_and_writes_placeholder_without_uplink(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd))
        spawned.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    watcher = _FakeWatcher()
    atspi = _FakeAtspi(_make_main_tree("Alice"))
    ui = UIQueue(atspi=atspi, x11=_FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_cam_ready=True,
        resolved_v4l2_device="/dev/video0",
        config=SimpleNamespace(display=":1", vnc_geometry="1280x800"),
    )
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        video_quality="360p",
    )

    try:
        res = await voip.dial("wxid_alice", media="video")
        assert res["ok"] is True

        # No TG uplink frames pushed at all — writer process MUST already be spawned and pushing placeholders!
        for _ in range(40):
            if spawned and spawned[0].stdin.chunks:
                break
            await asyncio.sleep(0.02)

        assert len(spawned) == 1
        writer = spawned[0]
        assert writer.is_v4l2_writer
        assert "/dev/video0" in writer.cmd
        # Mobile-first default: 9:16 portrait virtual camera (360p -> 360x640)
        assert "360x640" in writer.cmd
        assert writer.returncode is None

        expected_frame_bytes = (360 * 640 * 3) // 2
        total_bytes = b"".join(writer.stdin.chunks)
        assert len(total_bytes) >= expected_frame_bytes
        first_frame = total_bytes[:expected_frame_bytes]
        y_size = 360 * 640
        # Valid I420 neutral chroma (U/V == 0x80, not green 0x00)
        assert set(first_frame[y_size:]) == {0x80}

        # Hang up -> feeder stops and terminates v4l2 writer
        await voip.hangup()
        assert writer.terminated is True
    finally:
        await voip.stop()


async def test_voice_call_does_not_start_feeder_and_offered_video_call_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spawned: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd))
        spawned.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    watcher = _FakeWatcher()
    atspi = _FakeAtspi(_make_main_tree("Alice"))
    ui = UIQueue(atspi=atspi, x11=_FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_cam_ready=True,
        resolved_v4l2_device="/dev/video0",
        config=SimpleNamespace(display=":1", vnc_geometry="1280x800"),
    )
    voip = VoipManager(atspi=atspi, ui_queue=ui, watcher=watcher, supervisor=fake_sup, video_quality="240p")

    try:
        # 1. Voice dial must NOT start virtual camera feeder
        await voip.dial("wxid_alice", media="voice")
        await asyncio.sleep(0.05)
        assert spawned == []
        await voip.hangup()

        # 2. Failed video dial must clean up feeder
        atspi.root = _make_main_tree("Wrong Friend")
        with pytest.raises(UIQueueError):
            await voip.dial("wxid_alice", media="video")
        for proc in spawned:
            assert proc.terminated is True
        spawned.clear()

        # 3. Inbound video call offered starts feeder immediately; answer keeps same writer alive; stop closes it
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
        atspi.root = _make_main_tree("Alice", voip_window=incoming_win)
        await voip.poll_once()
        for _ in range(40):
            if spawned and spawned[0].stdin.chunks:
                break
            await asyncio.sleep(0.02)
        assert len(spawned) == 1
        writer = spawned[0]
        assert writer.is_v4l2_writer and writer.returncode is None

        # Answer does NOT spawn a duplicate writer
        await voip.answer()
        await asyncio.sleep(0.05)
        assert len(spawned) == 1
        assert writer.terminated is False

        # Stop terminates writer cleanly
        await voip.stop()
        assert writer.terminated is True
    finally:
        await voip.stop()


async def test_feeder_switches_to_real_frames_and_falls_back_after_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wechat_box.voip import VirtualCamFeeder, make_i420_placeholder

    spawned: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeSubprocess:
        proc = _FakeSubprocess(list(cmd))
        spawned.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    w, h = 160, 120
    frame_bytes = (w * h * 3) // 2
    placeholder = make_i420_placeholder(w, h)
    real_frame = b"\x55" * frame_bytes

    feeder = VirtualCamFeeder(
        device="/dev/video0",
        width=w,
        height=h,
        fps=15,
        placeholder_fps=25.0,  # 40ms for fast deterministic test
        stale_timeout_sec=0.12,
    )
    await feeder.start()
    try:
        # 1. Wait for initial placeholder frame(s)
        for _ in range(30):
            if spawned and len(spawned[0].stdin.chunks) >= 2:
                break
            await asyncio.sleep(0.02)
        assert len(spawned) == 1
        writer = spawned[0]
        assert writer.stdin.chunks[0] == placeholder

        # 2. Push real frame (matching size -> bypasses scaler directly to writer)
        await feeder.push_frame(w, h, 0, real_frame)
        for _ in range(30):
            if real_frame in writer.stdin.chunks:
                break
            await asyncio.sleep(0.01)
        assert real_frame in writer.stdin.chunks
        real_idx = len(writer.stdin.chunks) - 1 - writer.stdin.chunks[::-1].index(real_frame)

        # 3. Stall > stale_timeout_sec (TG user turned off camera) -> falls back to placeholder
        await asyncio.sleep(0.22)
        after_stall = writer.stdin.chunks[real_idx + 1 :]
        assert len(after_stall) >= 1
        assert all(chunk == placeholder for chunk in after_stall)
        # Still the exact same v4l2 writer process!
        assert len(spawned) == 1
        assert writer.terminated is False
    finally:
        await feeder.stop()
    assert spawned[0].terminated is True


# ---------------------------------------------------------------------------
# Req 4: Rotation / resolution change does NOT restart persistent V4L2 writer
# ---------------------------------------------------------------------------


async def test_rotation_and_resolution_change_keep_v4l2_writer_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wechat_box.voip import VirtualCamFeeder

    out_w, out_h = 640, 480
    out_bytes = (out_w * out_h * 3) // 2
    writers: list[_FakeSubprocess] = []
    scalers: list[_FakeSubprocess] = []
    scaler_fill = [0x61, 0x62, 0x63]

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeSubprocess:
        cmd_list = list(cmd)
        if "v4l2" in cmd_list:
            proc = _FakeSubprocess(cmd_list)
            writers.append(proc)
            return proc
        fill = scaler_fill[min(len(scalers), len(scaler_fill) - 1)]
        proc = _FakeSubprocess(cmd_list, scaler_out_bytes=out_bytes, scaler_fill_byte=fill)
        scalers.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    feeder = VirtualCamFeeder(
        device="/dev/video0",
        width=out_w,
        height=out_h,
        fps=15,
        fit="crop",
        placeholder_fps=4.0,
        stale_timeout_sec=1.0,
    )
    backend = LinuxVoipMediaBackend(
        v4l2_device_fn=lambda: "/dev/video0",
        video_quality="360p",
        uplink_fit="crop",
        vcam_feeder=feeder,
    )
    await feeder.start()
    try:
        # 1. Portrait 360x640 rotation=0 -> spawns scaler #1 with increase+crop
        f1_in = b"\x31" * ((360 * 640 * 3) // 2)
        await backend.write_uplink_video(360, 640, 0, f1_in)
        scaled_1 = bytes([0x61]) * out_bytes
        for _ in range(40):
            if writers and scaled_1 in writers[0].stdin.chunks:
                break
            await asyncio.sleep(0.01)
        assert len(writers) == 1
        assert len(scalers) == 1
        assert scaled_1 in writers[0].stdin.chunks
        vf1 = scalers[0].cmd[scalers[0].cmd.index("-vf") + 1]
        assert "force_original_aspect_ratio=increase" in vf1 and "crop=640:480" in vf1

        # 2. Rotate to 90 deg -> terminates ONLY scaler #1, spawns scaler #2; V4L2 writer #1 untouched!
        f2_in = b"\x32" * ((360 * 640 * 3) // 2)
        await backend.write_uplink_video(360, 640, 90, f2_in)
        scaled_2 = bytes([0x62]) * out_bytes
        for _ in range(40):
            if scaled_2 in writers[0].stdin.chunks:
                break
            await asyncio.sleep(0.01)
        assert len(writers) == 1, "V4L2 writer must NOT be respawned on rotation change!"
        assert writers[0].terminated is False
        assert len(scalers) == 2
        assert scalers[0].terminated is True
        assert scalers[1].terminated is False
        vf2 = scalers[1].cmd[scalers[1].cmd.index("-vf") + 1]
        assert vf2.startswith("transpose=1,")
        assert scaled_2 in writers[0].stdin.chunks

        # 3. Direct-match frame 640x480 rotation=0 -> terminates scaler #2, writes directly to same writer
        f3_direct = b"\x77" * out_bytes
        await backend.write_uplink_video(640, 480, 0, f3_direct)
        for _ in range(40):
            if f3_direct in writers[0].stdin.chunks:
                break
            await asyncio.sleep(0.01)
        assert len(writers) == 1
        assert len(scalers) == 2  # No third scaler spawned for exact match
        assert scalers[1].terminated is True
        assert writers[0].terminated is False
        assert f3_direct in writers[0].stdin.chunks

        # 4. Closing backend must NOT stop externally-owned feeder (owned by VoipManager)
        await backend.close()
        assert feeder.is_running is True
        assert writers[0].terminated is False
    finally:
        await feeder.stop()

    assert writers[0].terminated is True


async def test_standalone_backend_pad_mode_scaler_recovery_and_midcall_voice_downgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out_w, out_h = 426, 240
    out_bytes = (out_w * out_h * 3) // 2
    writers: list[_FakeSubprocess] = []
    scalers: list[_FakeSubprocess] = []

    async def _fake_exec(*cmd: str, **_kwargs: Any) -> _FakeSubprocess:
        cmd_list = list(cmd)
        if "v4l2" in cmd_list:
            proc = _FakeSubprocess(cmd_list)
            writers.append(proc)
            return proc
        proc = _FakeSubprocess(cmd_list, scaler_out_bytes=out_bytes, scaler_fill_byte=0x73)
        scalers.append(proc)
        return proc

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}" if name == "ffmpeg" else None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    # 1. Standalone backend (no injected feeder) lazily creates & owns a pad-mode feeder
    backend = LinuxVoipMediaBackend(
        v4l2_device_fn=lambda: "/dev/video2",
        video_quality="240p",
        uplink_fit="pad",
        uplink_orientation="landscape",
    )
    in_frame = b"\x22" * ((360 * 640 * 3) // 2)
    await backend.write_uplink_video(360, 640, 0, in_frame)
    scaled = bytes([0x73]) * out_bytes
    for _ in range(40):
        if writers and scaled in writers[0].stdin.chunks:
            break
        await asyncio.sleep(0.01)
    assert len(writers) == 1
    assert len(scalers) == 1
    vf = scalers[0].cmd[scalers[0].cmd.index("-vf") + 1]
    assert "force_original_aspect_ratio=decrease" in vf and "pad=426:240:" in vf

    # Malformed payload ignored without crashing or restarting writer
    await backend.write_uplink_video(360, 640, 0, b"bad_short")
    # Simulate scaler crash -> next frame respawns scaler only, writer untouched
    scalers[0].terminate()
    await backend.write_uplink_video(360, 640, 0, in_frame)
    for _ in range(40):
        if len(scalers) >= 2:
            break
        await asyncio.sleep(0.01)
    assert len(writers) == 1
    assert writers[0].terminated is False
    assert len(scalers) == 2

    # Standalone backend.close() stops its owned feeder
    await backend.close()
    assert writers[0].terminated is True
    assert scalers[1].terminated is True

    # 2. VoipManager._default_media_backend wires VoipManager's feeder & uplink_fit,
    #    and mid-call video -> voice downgrade stops the feeder.
    writers.clear()
    scalers.clear()
    watcher = _FakeWatcher()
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
    atspi = _FakeAtspi(_make_main_tree("Alice", voip_window=incoming_win))
    ui = UIQueue(atspi=atspi, x11=_FakeX11(), watcher=watcher, jitter=JitterConfig(enabled=False), switch_settle_sec=0.0)
    fake_sup = SimpleNamespace(
        is_wechat_running=True,
        virtual_cam_ready=True,
        resolved_v4l2_device="/dev/video3",
        config=SimpleNamespace(display=":1", vnc_geometry="1280x800"),
    )
    voip = VoipManager(
        atspi=atspi,
        ui_queue=ui,
        watcher=watcher,
        supervisor=fake_sup,
        video_quality="240p",
        uplink_fit="pad",
    )
    try:
        assert voip.uplink_fit == "pad"
        assert voip.get_snapshot()["uplink_fit"] == "pad"
        await voip.poll_once()
        for _ in range(40):
            if writers and writers[0].stdin.chunks:
                break
            await asyncio.sleep(0.01)
        assert len(writers) == 1
        assert "/dev/video3" in writers[0].cmd

        default_be = voip._default_media_backend()
        assert isinstance(default_be, LinuxVoipMediaBackend)
        assert default_be.uplink_fit == "pad"
        assert default_be._external_vcam_feeder is voip._vcam_feeder

        # Connected and downgraded to voice-only -> feeder stopped automatically
        voice_win = AtspiNode(
            role="window",
            name="语音通话",
            bounds=(400, 80, 360, 560),
            children=[
                AtspiNode(role="label", name="Alice"),
                AtspiNode(role="label", name="00:10"),
                AtspiNode(role="push button", name="静音"),
                AtspiNode(role="push button", name="挂断"),
            ],
        )
        atspi.root = _make_main_tree("Alice", voip_window=voice_win)
        await voip.poll_once()
        assert writers[0].terminated is True
        assert voip._vcam_feeder is None
    finally:
        await voip.stop()
