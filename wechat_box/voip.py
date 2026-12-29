"""Zero-injection 1-on-1 VoIP call state manager and full-duplex PulseAudio/X11 media streamer.

Strictly enforces Route B invariants:
- 100% unmodified official Linux WeChat 4.x binary (zero LD_PRELOAD / Frida / protocol hooks).
- 1-on-1 direct friend calls ONLY (group/conference calls are strictly rejected/ignored).
- Isolated full-duplex PulseAudio routing:
  - Downlink audio captured from `<output_sink>.monitor` (`wx_voip_out.monitor`).
  - Uplink audio played into `<mic_feed_sink>` (`wx_spk` -> `wx_mic`).
- Video downlink captured from WeChat's X11 VoIP window via `ffmpeg -f x11grab` (`640x360` I420);
  optional video uplink written to V4L2 loopback (`/dev/video*`) when present on host.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mmap
import os
import secrets
import shutil
import struct
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from wechat_box.atspi_tree import (
    AtspiBackend,
    VoipWindowSnapshot,
    async_get_voip_window_root,
    inspect_voip_window,
)
from wechat_box.process import DEFAULT_PULSE_SINK, DEFAULT_PULSE_VOIP_OUT_SINK
from wechat_box.protocols import VoipMediaBackend
from wechat_box.ui_queue import UIQueue, UIQueueError

logger = logging.getLogger(__name__)

# Compact 8-byte binary WebSocket media frame header:
# magic(u8=0x57 'W'), kind(u8: 1=audio_s16le, 2=video_i420, 3=video_shm_ptr),
# param1(u16), param2(u16), rotation(u16)
VOIP_FRAME_MAGIC = 0x57
VOIP_KIND_AUDIO = 1
VOIP_KIND_VIDEO = 2
VOIP_KIND_VIDEO_SHM = 3
_FRAME_HDR = struct.Struct("!BBHHH")
VOIP_HEADER_SIZE = _FRAME_HDR.size  # 8 bytes

# Shared-memory video frame ring layout:
# 4 slots x 1382400 bytes (720p I420 max) = 5529600 bytes total:
# slots [0, 1] for downlink (wechat-box -> tg-bridge), slots [2, 3] for uplink (tg-bridge -> wechat-box).
VOIP_SHM_PTR_STRUCT = struct.Struct("!II")  # (offset_bytes, frame_bytes) = 8 bytes
VOIP_SHM_SLOT_SIZE = (1280 * 720 * 3) // 2  # 1382400 bytes
VOIP_SHM_TOTAL_SLOTS = 4

# 10 ms PCM16LE @ 48 kHz mono = 480 samples = 960 bytes (matches WebRTC/NTgCalls 10 ms frame quantum)
VOIP_AUDIO_SAMPLE_RATE = 48000
VOIP_AUDIO_CHANNELS = 1
VOIP_AUDIO_FRAME_SAMPLES = VOIP_AUDIO_SAMPLE_RATE // 100
VOIP_AUDIO_FRAME_BYTES = VOIP_AUDIO_FRAME_SAMPLES * VOIP_AUDIO_CHANNELS * 2  # 960 bytes

# Default 360p baseline constants (kept for backward compatibility)
VOIP_VIDEO_WIDTH = 640
VOIP_VIDEO_HEIGHT = 360
VOIP_VIDEO_FPS = 15
VOIP_VIDEO_FRAME_BYTES = (VOIP_VIDEO_WIDTH * VOIP_VIDEO_HEIGHT * 3) // 2


@dataclass(frozen=True)
class VoipVideoProfile:
    """Configurable VoIP video resolution & framerate tier (`240p`, `360p`, `480p`, `720p`)."""

    name: str
    long_side: int
    short_side: int
    fps: int
    uplink_width: int
    uplink_height: int


VOIP_VIDEO_PRESETS: dict[str, VoipVideoProfile] = {
    "240p": VoipVideoProfile(
        name="240p",
        long_side=426,
        short_side=240,
        fps=12,
        uplink_width=426,
        uplink_height=240,
    ),
    "360p": VoipVideoProfile(
        name="360p",
        long_side=640,
        short_side=360,
        fps=15,
        uplink_width=640,
        uplink_height=480,
    ),
    "480p": VoipVideoProfile(
        name="480p",
        long_side=854,
        short_side=480,
        fps=20,
        uplink_width=640,
        uplink_height=480,
    ),
    "720p": VoipVideoProfile(
        name="720p",
        long_side=1280,
        short_side=720,
        fps=24,
        uplink_width=1280,
        uplink_height=720,
    ),
}

_QUALITY_ALIASES: dict[str, str] = {
    "240": "240p",
    "240p": "240p",
    "eco": "240p",
    "ultralow": "240p",
    "360": "360p",
    "360p": "360p",
    "low": "360p",
    "480": "480p",
    "480p": "480p",
    "sd": "480p",
    "medium": "480p",
    "720": "720p",
    "720p": "720p",
    "hd": "720p",
    "high": "720p",
}


def resolve_voip_video_profile(quality: str | VoipVideoProfile | None = "360p") -> VoipVideoProfile:
    """Normalize a user-configured quality string (`240p`/`360p`/`480p`/`720p`) into a `VoipVideoProfile`."""
    if isinstance(quality, VoipVideoProfile):
        return quality
    key = _QUALITY_ALIASES.get(str(quality or "").strip().lower(), "360p")
    return VOIP_VIDEO_PRESETS[key]


def resolve_voip_video_dimensions(
    grab_width: int,
    grab_height: int,
    *,
    quality: str | VoipVideoProfile | None = "360p",
    auto_orientation: bool = True,
) -> tuple[int, int]:
    """Choose even `(out_width, out_height)` matching the VoIP window's portrait vs landscape aspect."""
    profile = resolve_voip_video_profile(quality)
    if auto_orientation and int(grab_height) > int(grab_width):
        w, h = profile.short_side, profile.long_side
    else:
        w, h = profile.long_side, profile.short_side
    # Enforce even dimensions required by I420 (yuv420p) 4:2:0 chroma subsampling
    return (w - (w % 2), h - (h % 2))


def _build_downlink_video_vf(in_w: int, in_h: int, out_w: int, out_h: int) -> str:
    """Build minimal FFmpeg `-vf` filtergraph for downlink x11grab scaling (empty string if no-op)."""
    if in_w == out_w and in_h == out_h:
        return ""
    if in_w * out_h == in_h * out_w:
        return f"scale={out_w}:{out_h}:flags=fast_bilinear"
    return (
        f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=fast_bilinear,"
        f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2"
    )


def _build_uplink_video_vf(in_w: int, in_h: int, rotation: int, out_w: int, out_h: int) -> str:
    """Build minimal FFmpeg `-vf` filtergraph for uplink v4l2 rotation/scaling (empty string if no-op)."""
    filters: list[str] = []
    eff_w, eff_h = in_w, in_h
    if rotation == 90:
        filters.append("transpose=1")
        eff_w, eff_h = in_h, in_w
    elif rotation == 180:
        filters.extend(("hflip", "vflip"))
    elif rotation == 270:
        filters.append("transpose=2")
        eff_w, eff_h = in_h, in_w

    if eff_w != out_w or eff_h != out_h:
        if eff_w * out_h == eff_h * out_w:
            filters.append(f"scale={out_w}:{out_h}:flags=fast_bilinear")
        else:
            filters.append(
                f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=fast_bilinear"
            )
            filters.append(f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2")

    return ",".join(filters)


def _validate_voip_frame_payload(kind: int, param1: int, param2: int, payload_len: int) -> None:
    if kind not in (VOIP_KIND_AUDIO, VOIP_KIND_VIDEO, VOIP_KIND_VIDEO_SHM):
        raise ValueError(f"Unknown VoIP frame kind: {kind}")
    if kind == VOIP_KIND_VIDEO:
        expected = (param1 * param2 * 3) // 2
        if param1 <= 0 or param2 <= 0 or payload_len != expected:
            raise ValueError(
                f"Invalid I420 payload length {payload_len} for {param1}x{param2} (expected {expected})"
            )
    elif kind == VOIP_KIND_VIDEO_SHM:
        if param1 <= 0 or param2 <= 0 or payload_len != VOIP_SHM_PTR_STRUCT.size:
            raise ValueError(
                f"Invalid SHM video pointer payload length {payload_len} "
                f"for {param1}x{param2} (expected {VOIP_SHM_PTR_STRUCT.size})"
            )


def pack_voip_frame(
    kind: int,
    param1: int,
    param2: int,
    payload: bytes | bytearray | memoryview,
    *,
    rotation: int = 0,
) -> bytes:
    """Pack an 8-byte binary header + raw PCM16LE, I420, or SHM pointer payload."""
    hdr = _FRAME_HDR.pack(
        VOIP_FRAME_MAGIC,
        int(kind) & 0xFF,
        int(param1) & 0xFFFF,
        int(param2) & 0xFFFF,
        int(rotation) & 0xFFFF,
    )
    if isinstance(payload, bytes):
        return hdr + payload
    return b"".join((hdr, payload))


def unpack_voip_frame(data: bytes | bytearray | memoryview) -> tuple[int, int, int, int, bytes]:
    """Unpack an 8-byte binary media frame into `(kind, param1, param2, rotation, payload)`."""
    if isinstance(data, bytes):
        if len(data) < VOIP_HEADER_SIZE:
            raise ValueError(f"Truncated VoIP media frame ({len(data)} < {VOIP_HEADER_SIZE} bytes)")
        magic, kind, param1, param2, rotation = _FRAME_HDR.unpack_from(data, 0)
        if magic != VOIP_FRAME_MAGIC:
            raise ValueError(f"Invalid VoIP frame magic: 0x{magic:02x}")
        _validate_voip_frame_payload(kind, param1, param2, len(data) - VOIP_HEADER_SIZE)
        return kind, param1, param2, rotation, data[VOIP_HEADER_SIZE:]

    mv = memoryview(data)
    if len(mv) < VOIP_HEADER_SIZE:
        raise ValueError(f"Truncated VoIP media frame ({len(mv)} < {VOIP_HEADER_SIZE} bytes)")
    magic, kind, param1, param2, rotation = _FRAME_HDR.unpack_from(mv, 0)
    if magic != VOIP_FRAME_MAGIC:
        raise ValueError(f"Invalid VoIP frame magic: 0x{magic:02x}")
    _validate_voip_frame_payload(kind, param1, param2, len(mv) - VOIP_HEADER_SIZE)
    return kind, param1, param2, rotation, bytes(mv[VOIP_HEADER_SIZE:])


def clamp_x11_grab_region(
    bounds: tuple[int, int, int, int],
    *,
    screen_size: tuple[int, int] = (1280, 800),
) -> tuple[int, int, int, int]:
    """Clamp VoIP window bounds inside the X11 screen and align width/height to even pixels >= 64."""
    sw, sh = max(128, int(screen_size[0])), max(128, int(screen_size[1]))
    sw -= sw % 2
    sh -= sh % 2
    bx, by, bw, bh = bounds
    if bw < 64 or bh < 64:
        return (0, 0, sw, sh)
    x = max(0, min(sw - 64, int(bx)))
    y = max(0, min(sh - 64, int(by)))
    w = min(sw - x, max(64, int(bw)))
    h = min(sh - y, max(64, int(bh)))
    w -= w % 2
    h -= h % 2
    if w < 64 or h < 64:
        return (0, 0, sw, sh)
    return (x, y, w, h)


def parse_geometry_wh(geometry: str) -> tuple[int, int]:
    raw = (geometry or "1280x800").strip().lower()
    if "x" in raw:
        parts = raw.split("x", 1)
        with contextlib.suppress(ValueError):
            return max(128, int(parts[0])), max(128, int(parts[1]))
    return (1280, 800)


class LinuxVoipMediaBackend:
    """Production PulseAudio (`pacat`) + FFmpeg (`x11grab` / optional `v4l2`) VoIP media backend."""

    def __init__(
        self,
        *,
        display: str = ":1",
        screen_geometry: str = "1280x800",
        mic_feed_sink: str = DEFAULT_PULSE_SINK,
        output_sink: str = DEFAULT_PULSE_VOIP_OUT_SINK,
        v4l2_device_fn: Callable[[], str] | None = None,
        video_quality: str | VoipVideoProfile = "360p",
        auto_orientation: bool = True,
    ) -> None:
        self.display = display
        self.screen_size = parse_geometry_wh(screen_geometry)
        self.mic_feed_sink = mic_feed_sink
        self.output_sink = output_sink
        self._v4l2_device_fn = v4l2_device_fn or (lambda: "")
        self.video_profile = resolve_voip_video_profile(video_quality)
        self.auto_orientation = bool(auto_orientation)

        self._audio_tx_proc: asyncio.subprocess.Process | None = None
        self._audio_tx_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=25)
        self._audio_tx_task: asyncio.Task[None] | None = None

        self._video_tx_proc: asyncio.subprocess.Process | None = None
        self._video_tx_spec: tuple[int, int, int, str] | None = None
        self._video_tx_queue: asyncio.Queue[tuple[int, int, int, bytes] | None] = asyncio.Queue(maxsize=2)
        self._video_tx_task: asyncio.Task[None] | None = None

        self._rx_procs: set[asyncio.subprocess.Process] = set()
        self._closed = False

    def _base_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        return env

    async def _terminate_proc(self, proc: asyncio.subprocess.Process | None) -> None:
        if proc is None or proc.returncode is not None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()

    async def iter_downlink_audio(self) -> AsyncIterator[bytes]:
        exe = shutil.which("pacat")
        if exe is None:
            logger.warning("pacat not found; VoIP downlink audio capture unavailable")
            return
        monitor_src = f"{self.output_sink}.monitor"
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--record",
            f"--device={monitor_src}",
            "--format=s16le",
            f"--rate={VOIP_AUDIO_SAMPLE_RATE}",
            f"--channels={VOIP_AUDIO_CHANNELS}",
            "--raw",
            "--latency-msec=20",
            env=self._base_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        self._rx_procs.add(proc)
        try:
            assert proc.stdout is not None
            while not self._closed:
                chunk = await proc.stdout.readexactly(VOIP_AUDIO_FRAME_BYTES)
                yield chunk
        except (asyncio.IncompleteReadError, asyncio.CancelledError):
            return
        finally:
            self._rx_procs.discard(proc)
            await self._terminate_proc(proc)

    def _ensure_audio_tx_worker(self) -> None:
        if self._audio_tx_task is None or self._audio_tx_task.done():
            self._audio_tx_task = asyncio.create_task(self._audio_tx_loop(), name="voip-audio-uplink")

    async def _audio_tx_loop(self) -> None:
        exe = shutil.which("pacat")
        if exe is None:
            logger.warning("pacat not found; VoIP uplink audio playback unavailable")
            return
        try:
            while not self._closed:
                item = await self._audio_tx_queue.get()
                if item is None:
                    break
                if self._audio_tx_proc is None or self._audio_tx_proc.returncode is not None:
                    self._audio_tx_proc = await asyncio.create_subprocess_exec(
                        exe,
                        "--playback",
                        f"--device={self.mic_feed_sink}",
                        "--format=s16le",
                        f"--rate={VOIP_AUDIO_SAMPLE_RATE}",
                        f"--channels={VOIP_AUDIO_CHANNELS}",
                        "--raw",
                        "--latency-msec=20",
                        env=self._base_env(),
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                if self._audio_tx_proc.stdin is not None:
                    try:
                        self._audio_tx_proc.stdin.write(item)
                        await self._audio_tx_proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        await self._terminate_proc(self._audio_tx_proc)
                        self._audio_tx_proc = None
        except asyncio.CancelledError:
            pass
        finally:
            await self._terminate_proc(self._audio_tx_proc)
            self._audio_tx_proc = None

    async def write_uplink_audio(self, pcm_bytes: bytes) -> None:
        if self._closed or not pcm_bytes:
            return
        self._ensure_audio_tx_worker()
        if self._audio_tx_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._audio_tx_queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._audio_tx_queue.put_nowait(pcm_bytes)

    async def iter_downlink_video(
        self,
        bounds_fn: Callable[[], tuple[int, int, int, int]],
    ) -> AsyncIterator[tuple[int, int, bytes]]:
        exe = shutil.which("ffmpeg")
        if exe is None:
            logger.warning("ffmpeg not found; VoIP downlink video capture unavailable")
            return

        fps = self.video_profile.fps
        check_every = max(5, fps)

        while not self._closed:
            gx, gy, gw, gh = clamp_x11_grab_region(bounds_fn(), screen_size=self.screen_size)
            out_w, out_h = resolve_voip_video_dimensions(
                gw,
                gh,
                quality=self.video_profile,
                auto_orientation=self.auto_orientation,
            )
            frame_bytes = (out_w * out_h * 3) // 2
            vf = _build_downlink_video_vf(gw, gh, out_w, out_h)
            cmd: list[str] = [
                exe,
                "-loglevel",
                "error",
                "-nostdin",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-fflags",
                "nobuffer",
                "-f",
                "x11grab",
                "-draw_mouse",
                "0",
                "-framerate",
                str(fps),
                "-video_size",
                f"{gw}x{gh}",
                "-i",
                f"{self.display}+{gx},{gy}",
            ]
            if vf:
                cmd.extend(["-vf", vf])
            cmd.extend(
                [
                    "-pix_fmt",
                    "yuv420p",
                    "-f",
                    "rawvideo",
                    "pipe:1",
                ]
            )
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                env=self._base_env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=max(262144, frame_bytes * 2),
            )
            self._rx_procs.add(proc)
            reconfigure = False
            frames_in_epoch = 0
            try:
                assert proc.stdout is not None
                while not self._closed:
                    frame = await proc.stdout.readexactly(frame_bytes)
                    frames_in_epoch += 1
                    yield (out_w, out_h, frame)

                    if frames_in_epoch % check_every == 0:
                        nx, ny, nw, nh = clamp_x11_grab_region(bounds_fn(), screen_size=self.screen_size)
                        nout_w, nout_h = resolve_voip_video_dimensions(
                            nw,
                            nh,
                            quality=self.video_profile,
                            auto_orientation=self.auto_orientation,
                        )
                        if (
                            (nout_w, nout_h) != (out_w, out_h)
                            or abs(nx - gx) >= 8
                            or abs(ny - gy) >= 8
                            or abs(nw - gw) >= 8
                            or abs(nh - gh) >= 8
                        ):
                            reconfigure = True
                            break
            except (asyncio.IncompleteReadError, asyncio.CancelledError):
                return
            finally:
                self._rx_procs.discard(proc)
                await self._terminate_proc(proc)

            if not reconfigure:
                return

    def _ensure_video_tx_worker(self) -> None:
        if self._video_tx_task is None or self._video_tx_task.done():
            self._video_tx_task = asyncio.create_task(self._video_tx_loop(), name="voip-video-uplink")

    async def _video_tx_loop(self) -> None:
        exe = shutil.which("ffmpeg")
        if exe is None:
            return
        ul_w = self.video_profile.uplink_width
        ul_h = self.video_profile.uplink_height
        ul_fps = self.video_profile.fps
        try:
            while not self._closed:
                item = await self._video_tx_queue.get()
                if item is None:
                    break
                width, height, rotation, i420_bytes = item
                dev = (self._v4l2_device_fn() or "").strip()
                if not dev:
                    continue
                spec = (width, height, rotation, dev)
                if self._video_tx_proc is None or self._video_tx_proc.returncode is not None or self._video_tx_spec != spec:
                    await self._terminate_proc(self._video_tx_proc)
                    vf = _build_uplink_video_vf(width, height, rotation, ul_w, ul_h)
                    cmd: list[str] = [
                        exe,
                        "-loglevel",
                        "error",
                        "-threads",
                        "1",
                        "-filter_threads",
                        "1",
                        "-fflags",
                        "nobuffer",
                        "-f",
                        "rawvideo",
                        "-pix_fmt",
                        "yuv420p",
                        "-s",
                        f"{width}x{height}",
                        "-r",
                        str(ul_fps),
                        "-i",
                        "pipe:0",
                    ]
                    if vf:
                        cmd.extend(["-vf", vf])
                    cmd.extend(
                        [
                            "-pix_fmt",
                            "yuv420p",
                            "-f",
                            "v4l2",
                            dev,
                        ]
                    )
                    self._video_tx_proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        env=self._base_env(),
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    self._video_tx_spec = spec

                if self._video_tx_proc.stdin is not None:
                    try:
                        self._video_tx_proc.stdin.write(i420_bytes)
                        await self._video_tx_proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        await self._terminate_proc(self._video_tx_proc)
                        self._video_tx_proc = None
                        self._video_tx_spec = None
        except asyncio.CancelledError:
            pass
        finally:
            await self._terminate_proc(self._video_tx_proc)
            self._video_tx_proc = None
            self._video_tx_spec = None

    async def write_uplink_video(
        self,
        width: int,
        height: int,
        rotation: int,
        i420_bytes: bytes,
    ) -> None:
        if self._closed or not i420_bytes or not (self._v4l2_device_fn() or "").strip():
            return
        self._ensure_video_tx_worker()
        if self._video_tx_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._video_tx_queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._video_tx_queue.put_nowait((width, height, rotation, i420_bytes))

    async def close(self) -> None:
        self._closed = True
        for proc in list(self._rx_procs):
            await self._terminate_proc(proc)
        self._rx_procs.clear()

        if self._audio_tx_task is not None:
            with contextlib.suppress(asyncio.QueueFull):
                self._audio_tx_queue.put_nowait(None)
            self._audio_tx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._audio_tx_task
            self._audio_tx_task = None
        await self._terminate_proc(self._audio_tx_proc)
        self._audio_tx_proc = None

        if self._video_tx_task is not None:
            with contextlib.suppress(asyncio.QueueFull):
                self._video_tx_queue.put_nowait(None)
            self._video_tx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._video_tx_task
            self._video_tx_task = None
        await self._terminate_proc(self._video_tx_proc)
        self._video_tx_proc = None


@dataclass
class VoipCall:
    """In-memory state for a single 1-on-1 WeChat VoIP call."""

    call_id: str
    thread_id: str
    peer_name: str
    media: str  # "voice" | "video"
    direction: str  # "inbound" | "outbound"
    state: str  # "ringing_in" | "dialing_out" | "connected"
    muted: bool = False
    duration_text: str = ""
    window_bounds: tuple[int, int, int, int] = (0, 0, 1280, 800)
    revision: int = 1
    started_at: float = field(default_factory=time.monotonic)
    connected_at: float | None = None
    dial_grace_until: float = 0.0
    idle_misses: int = 0

    def to_dict(
        self,
        *,
        virtual_cam_ready: bool = False,
        video_profile: VoipVideoProfile | None = None,
        auto_orientation: bool = True,
        screen_size: tuple[int, int] = (1280, 800),
    ) -> dict[str, Any]:
        duration_sec = 0
        if self.connected_at is not None:
            duration_sec = max(0, int(round(time.monotonic() - self.connected_at)))
        prof = video_profile or VOIP_VIDEO_PRESETS["360p"]
        _, _, gw, gh = clamp_x11_grab_region(self.window_bounds, screen_size=screen_size)
        vw, vh = resolve_voip_video_dimensions(
            gw,
            gh,
            quality=prof,
            auto_orientation=auto_orientation,
        )
        return {
            "call_id": self.call_id,
            "thread_id": self.thread_id,
            "peer_name": self.peer_name,
            "media": self.media,
            "direction": self.direction,
            "state": self.state,
            "muted": self.muted,
            "duration_text": self.duration_text,
            "duration_sec": duration_sec,
            "window_bounds": list(self.window_bounds),
            "revision": self.revision,
            "virtual_cam_ready": virtual_cam_ready,
            "video_quality": prof.name,
            "video_width": vw,
            "video_height": vh,
            "video_fps": prof.fps,
            "video_orientation": "portrait" if vh > vw else "landscape",
        }


class VoipManager:
    """Coordinates 1-on-1 WeChat VoIP window polling, UI controls, SSE events, and media WebSockets."""

    def __init__(
        self,
        *,
        atspi: AtspiBackend,
        ui_queue: UIQueue,
        watcher: Any,
        supervisor: Any | None = None,
        media_backend_factory: Callable[[], VoipMediaBackend] | None = None,
        poll_interval: float = 0.4,
        idle_miss_threshold: int = 3,
        dial_grace_sec: float = 6.0,
        video_quality: str | VoipVideoProfile = "360p",
        auto_orientation: bool = True,
        shm_dir: Path | str | None = None,
    ) -> None:
        self._atspi = atspi
        self._ui_queue = ui_queue
        self._watcher = watcher
        self._supervisor = supervisor
        self._poll_interval = max(0.05, float(poll_interval))
        self._idle_miss_threshold = max(1, int(idle_miss_threshold))
        self._dial_grace_sec = max(0.5, float(dial_grace_sec))
        self._video_profile = resolve_voip_video_profile(video_quality)
        self._auto_orientation = bool(auto_orientation)
        self._shm_dir: Path | None = Path(shm_dir) if shm_dir is not None else None
        self._media_backend_factory = media_backend_factory or self._default_media_backend

        self._current: VoipCall | None = None
        self._active_ws: web.WebSocketResponse | None = None
        self._stop_event = asyncio.Event()
        self._poll_task: asyncio.Task[None] | None = None
        self._op_lock = asyncio.Lock()
        # Suppress re-offering the exact same incoming window right after local reject/hangup
        self._suppress_inbound_until: float = 0.0
        # Deferred SHM unlinks (required on Windows NTFS when mmap handles are still open)
        self._pending_unlink_shm: set[Path] = set()

    def _drain_pending_unlink_shm(self) -> None:
        if not self._pending_unlink_shm:
            return
        for path in list(self._pending_unlink_shm):
            try:
                path.unlink(missing_ok=True)
                self._pending_unlink_shm.discard(path)
            except PermissionError:
                pass
            except OSError:
                self._pending_unlink_shm.discard(path)

    def _sweep_orphan_shm(self) -> None:
        self._drain_pending_unlink_shm()
        if self._shm_dir is None or not self._shm_dir.is_dir():
            return
        with contextlib.suppress(OSError):
            for entry in self._shm_dir.glob("voip_*.shm"):
                with contextlib.suppress(OSError):
                    entry.unlink(missing_ok=True)

    @property
    def video_profile(self) -> VoipVideoProfile:
        return self._video_profile

    @property
    def auto_orientation(self) -> bool:
        return self._auto_orientation

    @property
    def _screen_size(self) -> tuple[int, int]:
        cfg = getattr(self._supervisor, "config", None)
        geometry = str(getattr(cfg, "vnc_geometry", "1280x800") or "1280x800")
        return parse_geometry_wh(geometry)

    def _call_dict(self, call: VoipCall) -> dict[str, Any]:
        return call.to_dict(
            virtual_cam_ready=self.virtual_cam_ready,
            video_profile=self._video_profile,
            auto_orientation=self._auto_orientation,
            screen_size=self._screen_size,
        )

    def _default_media_backend(self) -> VoipMediaBackend:
        sup = self._supervisor
        cfg = getattr(sup, "config", None)
        display = str(getattr(cfg, "display", ":1") or ":1")
        geometry = str(getattr(cfg, "vnc_geometry", "1280x800") or "1280x800")
        mic_sink = str(getattr(cfg, "pulse_sink_name", DEFAULT_PULSE_SINK) or DEFAULT_PULSE_SINK)
        out_sink = str(
            getattr(cfg, "pulse_output_sink_name", DEFAULT_PULSE_VOIP_OUT_SINK)
            or DEFAULT_PULSE_VOIP_OUT_SINK
        )
        return LinuxVoipMediaBackend(
            display=display,
            screen_geometry=geometry,
            mic_feed_sink=mic_sink,
            output_sink=out_sink,
            v4l2_device_fn=lambda: str(getattr(sup, "resolved_v4l2_device", "") or ""),
            video_quality=self._video_profile,
            auto_orientation=self._auto_orientation,
        )

    @property
    def virtual_cam_ready(self) -> bool:
        return bool(getattr(self._supervisor, "virtual_cam_ready", False))

    @property
    def virtual_audio_ready(self) -> bool:
        if self._supervisor is None:
            return True
        return bool(getattr(self._supervisor, "virtual_mic_ready", False))

    @property
    def has_active_call(self) -> bool:
        return self._current is not None

    @property
    def current_call(self) -> VoipCall | None:
        return self._current

    def get_snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "capabilities": {
                "direct_voice": True,
                "direct_video_downlink": True,
                "direct_video_uplink": self.virtual_cam_ready,
                "group_calls": False,
            },
            "virtual_audio_ready": self.virtual_audio_ready,
            "virtual_cam_ready": self.virtual_cam_ready,
            "video_quality": self._video_profile.name,
            "video_fps": self._video_profile.fps,
            "auto_orientation": self._auto_orientation,
            "active_call": self._call_dict(self._current) if self._current is not None else None,
        }

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        emit_fn = getattr(self._watcher, "emit_event", None)
        if callable(emit_fn):
            emit_fn(event_type, payload)

    def _resolve_peer_thread_id(self, peer_name: str) -> tuple[str, bool]:
        """Resolve `(thread_id, is_group_only)` for a display name shown in WeChat's VoIP window."""
        clean = (peer_name or "").strip()
        if not clean:
            return "", False
        get_contacts = getattr(self._watcher, "get_contacts", None)
        contacts: list[dict[str, Any]] = get_contacts() if callable(get_contacts) else []
        if not contacts:
            return "", False

        direct_contacts: list[dict[str, Any]] = []
        group_matches = 0
        clean_l = clean.lower()
        for c in contacts:
            wxid = str(c.get("wxid") or "").strip()
            if not wxid or wxid.startswith("gh_") or wxid in {"weixin", "filehelper"}:
                continue
            is_grp = bool(c.get("is_group")) or wxid.endswith(("@chatroom", "@im.chatroom"))
            remark = str(c.get("remark") or "").strip()
            nick = str(c.get("nickname") or "").strip()
            if is_grp:
                if clean in {remark, nick} or clean_l in {remark.lower(), nick.lower()}:
                    group_matches += 1
                continue
            direct_contacts.append(c)

        # 1. Exact remark match
        for c in direct_contacts:
            if str(c.get("remark") or "").strip() == clean:
                return str(c["wxid"]), False
        # 2. Exact nickname match
        for c in direct_contacts:
            if str(c.get("nickname") or "").strip() == clean:
                return str(c["wxid"]), False
        # 3. Case-insensitive remark/nickname/alias/wxid match
        for c in direct_contacts:
            fields = (
                str(c.get("remark") or "").strip().lower(),
                str(c.get("nickname") or "").strip().lower(),
                str(c.get("alias") or "").strip().lower(),
                str(c.get("wxid") or "").strip().lower(),
            )
            if clean_l in fields:
                return str(c["wxid"]), False

        return "", (group_matches > 0)

    async def _close_active_ws(self) -> None:
        ws = self._active_ws
        self._active_ws = None
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await ws.close()

    async def _finish_call(self, reason: str) -> dict[str, Any] | None:
        call = self._current
        if call is None:
            return None
        self._current = None
        call.revision += 1
        await self._close_active_ws()
        snap = self._call_dict(call)
        snap["state"] = "ended"
        snap["reason"] = reason
        self._emit("call.ended", snap)
        logger.info(
            "1v1 VoIP call ended: call_id=%s thread=%s peer=%s reason=%s duration=%ss",
            call.call_id,
            call.thread_id or "<unknown>",
            call.peer_name or "<unknown>",
            reason,
            snap["duration_sec"],
        )
        self._drain_pending_unlink_shm()
        return snap

    async def poll_once(self) -> None:
        """Inspect the AT-SPI2 tree once and synchronize 1-on-1 call lifecycle state."""
        async with self._op_lock:
            self._drain_pending_unlink_shm()
            running = (
                bool(getattr(self._supervisor, "is_wechat_running", True))
                if self._supervisor is not None
                else True
            )
            if not running:
                if self._current is not None:
                    await self._finish_call("wechat_offline")
                return

            root = await async_get_voip_window_root(self._atspi)
            snap: VoipWindowSnapshot = inspect_voip_window(root)
            now = time.monotonic()

            if snap.state == "idle":
                self._suppress_inbound_until = 0.0
                if self._current is None:
                    return
                if now < self._current.dial_grace_until:
                    return
                self._current.idle_misses += 1
                if self._current.idle_misses >= self._idle_miss_threshold:
                    reason = (
                        "cancelled"
                        if self._current.state in {"ringing_in", "dialing_out"}
                        else "remote_ended"
                    )
                    await self._finish_call(reason)
                return

            # Enforce 1v1-only rule: ignore group conference windows completely
            if snap.is_group_call:
                return

            if self._current is None:
                if now < self._suppress_inbound_until:
                    return
                if snap.state != "ringing_in":
                    # Do not adopt unknown non-ringing windows unless initiated by us
                    return
                thread_id, is_group_only = self._resolve_peer_thread_id(snap.peer_name)
                if is_group_only:
                    return
                call = VoipCall(
                    call_id=f"wxcall_{secrets.token_hex(6)}",
                    thread_id=thread_id,
                    peer_name=snap.peer_name or thread_id or "微信好友",
                    media=snap.media,
                    direction="inbound",
                    state="ringing_in",
                    window_bounds=snap.window_bounds,
                )
                self._current = call
                payload = self._call_dict(call)
                self._emit("call.offered", payload)
                logger.info(
                    "Inbound 1v1 VoIP call offered: call_id=%s thread=%s peer=%s media=%s video=%sx%s@%s",
                    call.call_id,
                    call.thread_id or "<unmatched>",
                    call.peer_name,
                    call.media,
                    payload["video_width"],
                    payload["video_height"],
                    payload["video_fps"],
                )
                return

            # Update existing tracked call
            call = self._current
            call.idle_misses = 0
            prev_portrait = call.window_bounds[3] > call.window_bounds[2]
            new_portrait = snap.window_bounds[3] > snap.window_bounds[2]
            call.window_bounds = snap.window_bounds
            if snap.peer_name and (not call.peer_name or call.peer_name == call.thread_id):
                call.peer_name = snap.peer_name
            if not call.thread_id and call.peer_name:
                resolved_tid, is_grp = self._resolve_peer_thread_id(call.peer_name)
                if is_grp:
                    await self._finish_call("group_ignored")
                    return
                if resolved_tid:
                    call.thread_id = resolved_tid

            changed = False
            if snap.state == "connected" and call.state != "connected":
                call.state = "connected"
                if call.connected_at is None:
                    call.connected_at = now
                changed = True
            if snap.media != call.media and call.state == "connected":
                # E.g. video call switched down to voice-only mid-call
                call.media = snap.media
                changed = True
            if call.media == "video" and self._auto_orientation and new_portrait != prev_portrait:
                changed = True
            if snap.duration_text and snap.duration_text != call.duration_text:
                call.duration_text = snap.duration_text

            if changed:
                call.revision += 1
                self._emit("call.updated", self._call_dict(call))

    def _next_poll_interval(self) -> float:
        if (
            self._current is not None
            and self._current.state == "connected"
            and self._poll_interval >= 0.2
        ):
            return max(self._poll_interval, 1.2)
        return self._poll_interval

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("VoIP window poll iteration failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._next_poll_interval())

    async def start(self) -> None:
        self._stop_event.clear()
        self._sweep_orphan_shm()
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop(), name="voip-poller")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None
        await self._close_active_ws()
        self._current = None
        self._drain_pending_unlink_shm()

    def _require_matching_call(self, call_id: str | None) -> VoipCall:
        if self._current is None:
            raise UIQueueError("call_not_found", "当前没有正在进行的单聊通话")
        if call_id and call_id != self._current.call_id:
            raise UIQueueError("call_not_found", f"通话 {call_id} 已结束或不存在")
        return self._current

    async def dial(self, thread_id: str, *, media: str = "voice") -> dict[str, Any]:
        """Initiate an outbound 1-on-1 voice or video call to a direct WeChat contact."""
        norm_media = "video" if (media or "").strip().lower() == "video" else "voice"
        async with self._op_lock:
            if self._current is not None:
                raise UIQueueError("call_busy", "当前已有正在进行的单聊通话，请先挂断")

            res = await self._ui_queue.dial_voip_call(thread_id, media=norm_media)
            now = time.monotonic()
            win_state = str(res.get("window_state") or "idle")
            init_state = "connected" if win_state == "connected" else "dialing_out"
            raw_bounds = res.get("window_bounds") or [0, 0, 1280, 800]
            bounds = (int(raw_bounds[0]), int(raw_bounds[1]), int(raw_bounds[2]), int(raw_bounds[3]))

            call = VoipCall(
                call_id=f"wxcall_{secrets.token_hex(6)}",
                thread_id=str(res["thread_id"]),
                peer_name=str(res.get("peer_name") or thread_id),
                media=norm_media,
                direction="outbound",
                state=init_state,
                window_bounds=bounds,
                connected_at=now if init_state == "connected" else None,
                dial_grace_until=now + self._dial_grace_sec,
            )
            self._current = call
            payload = self._call_dict(call)
            self._emit("call.updated", payload)
            return {"ok": True, "call": payload}

    async def answer(self, call_id: str | None = None) -> dict[str, Any]:
        """Answer an incoming 1-on-1 WeChat call."""
        async with self._op_lock:
            call = self._require_matching_call(call_id)
            if call.state == "ringing_in":
                await self._ui_queue.click_voip_control("answer")
                call.state = "connected"
                if call.connected_at is None:
                    call.connected_at = time.monotonic()
                call.dial_grace_until = time.monotonic() + 3.0
                call.revision += 1
                self._emit("call.updated", self._call_dict(call))
            return {"ok": True, "call": self._call_dict(call)}

    async def reject(self, call_id: str | None = None) -> dict[str, Any]:
        """Reject an incoming 1-on-1 WeChat call."""
        async with self._op_lock:
            self._require_matching_call(call_id)
            self._suppress_inbound_until = time.monotonic() + 2.5
            with contextlib.suppress(UIQueueError):
                await self._ui_queue.click_voip_control("reject")
            ended = await self._finish_call("rejected")
            return {"ok": True, "call": ended}

    async def hangup(self, call_id: str | None = None) -> dict[str, Any]:
        """Hang up an active or dialing 1-on-1 WeChat call."""
        async with self._op_lock:
            if self._current is None:
                return {"ok": True, "call": None}
            if call_id and call_id != self._current.call_id:
                return {"ok": True, "call": None}
            if self._current.state == "ringing_in":
                self._suppress_inbound_until = time.monotonic() + 2.5
            with contextlib.suppress(UIQueueError):
                await self._ui_queue.click_voip_control("hangup")
            ended = await self._finish_call("hangup")
            return {"ok": True, "call": ended}

    async def set_mute(self, muted: bool, *, call_id: str | None = None) -> dict[str, Any]:
        """Mute or unmute microphone uplink for the active 1-on-1 call."""
        async with self._op_lock:
            call = self._require_matching_call(call_id)
            target_muted = bool(muted)
            if call.muted != target_muted:
                call.muted = target_muted
                call.revision += 1
                self._emit("call.updated", self._call_dict(call))
            return {"ok": True, "call": self._call_dict(call)}

    async def handle_media_ws(self, request: web.Request, call_id: str) -> web.WebSocketResponse:
        """Serve full-duplex binary PCM16LE + I420 (inline or mmap SHM) WebSocket stream for `call_id`."""
        call = self._require_matching_call(call_id)
        await self._close_active_ws()

        ws = web.WebSocketResponse(max_msg_size=4 * 1024 * 1024, heartbeat=15.0)
        await ws.prepare(request)
        self._active_ws = ws

        backend = self._media_backend_factory()
        call_meta = self._call_dict(call)

        shm_path: Path | None = None
        shm_mm: mmap.mmap | None = None
        shm_total_size = VOIP_SHM_SLOT_SIZE * VOIP_SHM_TOTAL_SLOTS
        dl_shm_active = False

        if call.media == "video" and self._shm_dir is not None:
            try:
                if self._shm_dir.is_dir() and os.access(self._shm_dir, os.W_OK):
                    candidate = self._shm_dir / f"voip_{call.call_id}_{secrets.token_hex(4)}.shm"
                    fd = os.open(str(candidate), os.O_CREAT | os.O_RDWR | os.O_EXCL, 0o600)
                    try:
                        os.ftruncate(fd, shm_total_size)
                        shm_mm = mmap.mmap(fd, shm_total_size, access=mmap.ACCESS_WRITE)
                        shm_path = candidate
                    except Exception:
                        with contextlib.suppress(OSError):
                            candidate.unlink(missing_ok=True)
                        raise
                    finally:
                        os.close(fd)
            except Exception:
                logger.debug("Shared-memory VoIP ring unavailable; using inline WS frames", exc_info=True)
                if shm_mm is not None:
                    with contextlib.suppress(Exception):
                        shm_mm.close()
                    shm_mm = None
                if shm_path is not None:
                    with contextlib.suppress(OSError):
                        shm_path.unlink(missing_ok=True)
                    shm_path = None

        stop_local = asyncio.Event()
        audio_task: asyncio.Task[None] | None = None
        video_task: asyncio.Task[None] | None = None

        async def _pump_downlink_audio() -> None:
            try:
                async for pcm in backend.iter_downlink_audio():
                    if stop_local.is_set() or ws.closed or self._current is not call:
                        break
                    frame = pack_voip_frame(
                        VOIP_KIND_AUDIO,
                        VOIP_AUDIO_SAMPLE_RATE,
                        VOIP_AUDIO_CHANNELS,
                        pcm,
                    )
                    await ws.send_bytes(frame)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("VoIP downlink audio pump stopped", exc_info=True)

        async def _pump_downlink_video() -> None:
            if call.media != "video":
                return
            dl_shm_seq = 0
            prev_frame: bytes | None = None
            prev_dims: tuple[int, int] | None = None
            skipped_run = 0
            keepalive_every = max(1, int(self._video_profile.fps))
            last_sent_at = 0.0
            keepalive_sec = 0.85
            try:
                async for width, height, i420 in backend.iter_downlink_video(lambda: call.window_bounds):
                    if stop_local.is_set() or ws.closed or self._current is not call:
                        break
                    if call.media != "video":
                        break

                    now = time.monotonic()
                    is_duplicate = (
                        prev_frame is not None
                        and prev_dims == (width, height)
                        and i420 == prev_frame
                    )
                    if is_duplicate:
                        if skipped_run + 1 < keepalive_every and (now - last_sent_at) < keepalive_sec:
                            skipped_run += 1
                            continue

                    transport = request.transport
                    use_shm = dl_shm_active and shm_mm is not None and len(i420) <= VOIP_SHM_SLOT_SIZE
                    max_buf = 65536 if use_shm else max(VOIP_VIDEO_FRAME_BYTES * 2, len(i420) * 2)
                    if transport is not None and transport.get_write_buffer_size() > max_buf:
                        # Drop video frame on local socket backpressure so audio stays zero-lag
                        continue

                    prev_frame = i420
                    prev_dims = (width, height)
                    skipped_run = 0
                    last_sent_at = now

                    if use_shm and shm_mm is not None:
                        slot_idx = dl_shm_seq & 1
                        dl_shm_seq += 1
                        offset = slot_idx * VOIP_SHM_SLOT_SIZE
                        frame_len = len(i420)
                        shm_mm[offset : offset + frame_len] = i420
                        ptr_bytes = VOIP_SHM_PTR_STRUCT.pack(offset, frame_len)
                        frame = pack_voip_frame(VOIP_KIND_VIDEO_SHM, width, height, ptr_bytes)
                    else:
                        frame = pack_voip_frame(VOIP_KIND_VIDEO, width, height, i420)
                    await ws.send_bytes(frame)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("VoIP downlink video pump stopped", exc_info=True)

        try:
            ready_payload: dict[str, Any] = {
                "type": "media.ready",
                "call_id": call.call_id,
                "media": call.media,
                "audio": {
                    "sample_rate": VOIP_AUDIO_SAMPLE_RATE,
                    "channels": VOIP_AUDIO_CHANNELS,
                    "frame_bytes": VOIP_AUDIO_FRAME_BYTES,
                },
                "video": {
                    "quality": call_meta["video_quality"],
                    "width": call_meta["video_width"],
                    "height": call_meta["video_height"],
                    "fps": call_meta["video_fps"],
                    "orientation": call_meta["video_orientation"],
                    "auto_orientation": self._auto_orientation,
                    "uplink_enabled": self.virtual_cam_ready and call.media == "video",
                },
            }
            if shm_mm is not None and shm_path is not None:
                ready_payload["shm"] = {
                    "path": str(shm_path),
                    "slot_size": VOIP_SHM_SLOT_SIZE,
                    "dl_slots": [0, 1],
                    "ul_slots": [2, 3],
                }
            await ws.send_json(ready_payload)

            audio_task = asyncio.create_task(_pump_downlink_audio(), name=f"voip-dl-audio-{call.call_id}")
            video_task = asyncio.create_task(_pump_downlink_video(), name=f"voip-dl-video-{call.call_id}")

            async for msg in ws:
                if self._current is not call:
                    break
                if msg.type == WSMsgType.BINARY:
                    try:
                        kind, p1, p2, rot, payload = unpack_voip_frame(msg.data)
                    except ValueError:
                        continue
                    if kind == VOIP_KIND_AUDIO:
                        if not call.muted:
                            await backend.write_uplink_audio(payload)
                    elif kind == VOIP_KIND_VIDEO and call.media == "video":
                        await backend.write_uplink_video(p1, p2, rot, payload)
                    elif kind == VOIP_KIND_VIDEO_SHM and call.media == "video" and shm_mm is not None:
                        offset, frame_len = VOIP_SHM_PTR_STRUCT.unpack_from(payload, 0)
                        expected_len = (p1 * p2 * 3) // 2
                        if (
                            expected_len > 0
                            and frame_len == expected_len
                            and frame_len <= VOIP_SHM_SLOT_SIZE
                            and offset + frame_len <= len(shm_mm)
                        ):
                            i420_bytes = bytes(shm_mm[offset : offset + frame_len])
                            await backend.write_uplink_video(p1, p2, rot, i420_bytes)
                elif msg.type == WSMsgType.TEXT:
                    with contextlib.suppress(Exception):
                        ctrl = json.loads(msg.data)
                        if isinstance(ctrl, dict) and ctrl.get("type") == "media.shm_ack" and shm_mm is not None:
                            dl_shm_active = True
                            if shm_path is not None:
                                try:
                                    shm_path.unlink(missing_ok=True)
                                    shm_path = None
                                except PermissionError:
                                    # On Windows NTFS, unlink fails while mmap handles remain open;
                                    # retain shm_path so teardown retries immediately after shm_mm.close().
                                    pass
                                except OSError:
                                    shm_path = None
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        finally:
            stop_local.set()
            dl_shm_active = False
            for t in (audio_task, video_task):
                if t is not None:
                    t.cancel()
            for t in (audio_task, video_task):
                if t is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await t
            await backend.close()
            if shm_mm is not None:
                with contextlib.suppress(Exception):
                    shm_mm.close()
                shm_mm = None
            if shm_path is not None:
                try:
                    shm_path.unlink(missing_ok=True)
                except PermissionError:
                    self._pending_unlink_shm.add(shm_path)
                except OSError:
                    pass
                shm_path = None
            self._drain_pending_unlink_shm()
            if self._active_ws is ws:
                self._active_ws = None

        return ws
