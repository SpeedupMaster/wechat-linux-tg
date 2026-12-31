"""1-on-1 WeChat <-> Native Telegram P2P VoIP audio/video call bridge (`py-tgcalls` + Relay User).

Design invariants:
- Strictly 1-on-1 direct friend calls ONLY (group/conference calls are rejected/ignored).
- Uses an auxiliary Telegram user session (`relay.session`) to ring/answer the owner's main
  Telegram account with native 1-on-1 P2P VoIP calls (`phone.requestCall` / `phone.acceptCall`).
- Lazily loads `pytgcalls` / `ntgcalls` only when the auxiliary relay account is active so
  memory usage stays zero-overhead when unused.
- Bridges full-duplex 48 kHz mono 10 ms PCM16LE (`960 B`) audio and `640x360` 15 fps `I420`
  video frames over `wechatd`'s `/v1/calls/{call_id}/media` binary WebSocket.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import mmap
import os
import re
import secrets
import stat
import struct
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

import aiohttp
from telethon import Button, events
from telethon.tl import functions, types
from telethon.tl.functions.contacts import AddContactRequest, ImportContactsRequest

from .client import WeChatdError
from .formatting import escape_html

if TYPE_CHECKING:
    from .core import BridgeCore

log = logging.getLogger(__name__)

CALL_CALLBACK_PREFIX = "wxcall:"
_CALL_RECORD_MERGE_WINDOW_SEC = 90.0
_CALL_DURATION_RE = re.compile(
    r"(?:(?:通话时长|通話時長|聊天时长|duration)\s*[:：]?\s*|^)(\d{1,3}):(\d{2})(?::(\d{2}))?\b",
    re.IGNORECASE,
)
_OUTGOING_ONLY_CALL_STATUSES = frozenset({
    "canceled",
    "cancelled",
    "declined_by_peer",
    "rejected",
    "busy_peer",
    "not_answered_by_peer",
    "no_answer",
    "unsupported_by_peer",
})
_INCOMING_ONLY_CALL_STATUSES = frozenset({
    "canceled_by_peer",
    "declined",
    "busy",
    "not_answered",
    "missed",
    "answered_elsewhere",
    "declined_elsewhere",
})


def _extract_call_duration_seconds(call_info: dict[str, Any]) -> int | None:
    """Parse positive call duration seconds from `duration_sec`, `duration_text`, or `text`."""
    raw_sec = call_info.get("duration_sec")
    if isinstance(raw_sec, (int, float)) and not isinstance(raw_sec, bool) and int(raw_sec) > 0:
        return int(raw_sec)
    for field_name in ("duration_text", "text"):
        raw = str(call_info.get(field_name) or "").strip()
        if not raw:
            continue
        m = _CALL_DURATION_RE.search(raw)
        if m:
            a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
            sec = a * 3600 + b * 60 + int(c) if c is not None else a * 60 + b
            if sec > 0:
                return sec
    return None

# Binary WebSocket media framing matching `wechat_box.voip`
VOIP_FRAME_MAGIC = 0x57
VOIP_KIND_AUDIO = 1
VOIP_KIND_VIDEO = 2
VOIP_KIND_VIDEO_SHM = 3
_FRAME_HDR = struct.Struct("!BBHHH")
VOIP_HEADER_SIZE = _FRAME_HDR.size
VOIP_SHM_PROTOCOL_VERSION = 2
VOIP_SHM_PTR_STRUCT = struct.Struct("!II")  # v1 legacy: (offset_bytes, frame_bytes) = 8 bytes
VOIP_SHM_PTR_V2_STRUCT = struct.Struct("!IIQ")  # v2 seqlock: (offset_bytes, frame_bytes, seq) = 16 bytes
_VALID_SHM_PTR_SIZES = (VOIP_SHM_PTR_STRUCT.size, VOIP_SHM_PTR_V2_STRUCT.size)
VOIP_SHM_SLOT_HDR_STRUCT = struct.Struct("!QHHI")  # (seqlock, width, height, frame_len) = 16 bytes
VOIP_SHM_SLOT_HDR_SIZE = VOIP_SHM_SLOT_HDR_STRUCT.size  # 16 bytes
VOIP_SHM_SEQLOCK_STRUCT = struct.Struct("!Q")
VOIP_SHM_CTRL_STRUCT = struct.Struct("!QQ")  # (dl_consumed_seq, ul_consumed_seq) = 16 bytes
VOIP_SHM_CTRL_SIZE = VOIP_SHM_CTRL_STRUCT.size
VOIP_SHM_STALL_RECOVERY_SEC = 1.0

VOIP_AUDIO_SAMPLE_RATE = 48000
VOIP_AUDIO_CHANNELS = 1
VOIP_AUDIO_FRAME_BYTES = (VOIP_AUDIO_SAMPLE_RATE // 100) * VOIP_AUDIO_CHANNELS * 2  # 960 bytes (10 ms)
VOIP_AUDIO_CHUNK_BYTES = VOIP_AUDIO_FRAME_BYTES * 2  # 1920 bytes (20 ms IPC quantum)
VOIP_MAX_INLINE_VIDEO_BYTES = (1280 * 720 * 3) // 2  # 1382400 bytes cap when SHM is unattached

VOIP_VIDEO_WIDTH = 640
VOIP_VIDEO_HEIGHT = 360
VOIP_VIDEO_FPS = 15


@dataclass(frozen=True)
class VoipVideoProfile:
    """Self-contained VoIP video quality tier (`240p`, `360p`, `480p`, `720p`) for `tg-bridge`."""

    name: str
    long_side: int
    short_side: int
    fps: int


VOIP_VIDEO_PRESETS: dict[str, VoipVideoProfile] = {
    "240p": VoipVideoProfile(name="240p", long_side=426, short_side=240, fps=12),
    "360p": VoipVideoProfile(name="360p", long_side=640, short_side=360, fps=15),
    "480p": VoipVideoProfile(name="480p", long_side=854, short_side=480, fps=20),
    "720p": VoipVideoProfile(name="720p", long_side=1280, short_side=720, fps=24),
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
    profile = resolve_voip_video_profile(quality)
    if auto_orientation and int(grab_height) > int(grab_width):
        w, h = profile.short_side, profile.long_side
    else:
        w, h = profile.long_side, profile.short_side
    return (w - (w % 2), h - (h % 2))


def downsample_i420_to_fit(
    width: int,
    height: int,
    i420_bytes: bytes | bytearray | memoryview,
    *,
    max_bytes: int,
) -> tuple[int, int, bytes | bytearray | memoryview]:
    """Halve an oversized planar I420 frame via C-accelerated Pillow box filtering until `<= max_bytes`."""
    expected_len = (width * height * 3) // 2
    if max_bytes <= 0 or len(i420_bytes) <= max_bytes or len(i420_bytes) != expected_len:
        return width, height, i420_bytes

    from PIL import Image

    nw, nh = int(width), int(height)
    while (nw * nh * 3) // 2 > max_bytes and nw > 64 and nh > 64:
        nw = max(64, (nw // 2) - ((nw // 2) % 2))
        nh = max(64, (nh // 2) - ((nh // 2) % 2))
        if (nw, nh) == (width, height):
            break

    if (nw, nh) == (width, height):
        return width, height, i420_bytes

    mv = memoryview(i420_bytes)
    y_len = width * height
    uv_w, uv_h = width // 2, height // 2
    uv_len = uv_w * uv_h
    nuv_w, nuv_h = nw // 2, nh // 2

    y_img = Image.frombuffer("L", (width, height), mv[:y_len], "raw", "L", 0, 1)
    u_img = Image.frombuffer("L", (uv_w, uv_h), mv[y_len : y_len + uv_len], "raw", "L", 0, 1)
    v_img = Image.frombuffer("L", (uv_w, uv_h), mv[y_len + uv_len :], "raw", "L", 0, 1)
    box = Image.Resampling.BOX
    out = b"".join(
        (
            y_img.resize((nw, nh), box).tobytes(),
            u_img.resize((nuv_w, nuv_h), box).tobytes(),
            v_img.resize((nuv_w, nuv_h), box).tobytes(),
        )
    )
    return nw, nh, out


def write_shm_slot_v2(
    mm: mmap.mmap | bytearray | memoryview,
    offset: int,
    slot_size: int,
    *,
    seq: int,
    width: int,
    height: int,
    payload: bytes | bytearray | memoryview,
) -> bool:
    """Write a video frame into an SHM v2 slot using an odd/even seqlock header."""
    frame_len = len(payload)
    if (
        seq <= 0
        or width <= 0
        or height <= 0
        or frame_len <= 0
        or offset < 0
        or slot_size <= VOIP_SHM_SLOT_HDR_SIZE
        or frame_len > (slot_size - VOIP_SHM_SLOT_HDR_SIZE)
    ):
        return False
    data_off = offset + VOIP_SHM_SLOT_HDR_SIZE
    end_off = data_off + frame_len
    if end_off > len(mm):
        return False
    odd_seq = (int(seq) << 1) | 1
    even_seq = int(seq) << 1
    try:
        VOIP_SHM_SEQLOCK_STRUCT.pack_into(mm, offset, odd_seq)
        VOIP_SHM_SLOT_HDR_STRUCT.pack_into(mm, offset, odd_seq, width, height, frame_len)
        mm[data_off:end_off] = payload
        VOIP_SHM_SEQLOCK_STRUCT.pack_into(mm, offset, even_seq)
        return True
    except (ValueError, BufferError, OSError, struct.error):
        return False


def read_shm_slot_v2(
    mm: mmap.mmap | bytearray | memoryview,
    offset: int,
    slot_size: int,
    *,
    expected_seq: int,
    width: int,
    height: int,
    frame_len: int,
    allowed_slots: tuple[int, ...] | frozenset[int] | None = None,
) -> bytes | None:
    """Read and verify a video frame from an SHM v2 seqlock slot; returns None on tear/mismatch."""
    expected_len = (width * height * 3) // 2
    if (
        expected_seq <= 0
        or width <= 0
        or height <= 0
        or frame_len <= 0
        or frame_len != expected_len
        or offset < 0
        or slot_size <= VOIP_SHM_SLOT_HDR_SIZE
        or frame_len > (slot_size - VOIP_SHM_SLOT_HDR_SIZE)
    ):
        return None
    if allowed_slots is not None:
        if (offset % slot_size) != 0 or (offset // slot_size) not in allowed_slots:
            return None
    data_off = offset + VOIP_SHM_SLOT_HDR_SIZE
    end_off = data_off + frame_len
    if end_off > len(mm):
        return None
    expected_even = int(expected_seq) << 1
    try:
        seq1, hdr_w, hdr_h, hdr_len = VOIP_SHM_SLOT_HDR_STRUCT.unpack_from(mm, offset)
        if seq1 != expected_even or hdr_w != width or hdr_h != height or hdr_len != frame_len:
            return None
        raw = bytes(mm[data_off:end_off])
        (seq2,) = VOIP_SHM_SEQLOCK_STRUCT.unpack_from(mm, offset)
        if seq2 != expected_even:
            return None
        return raw
    except (ValueError, BufferError, OSError, struct.error):
        return None


def read_shm_consumed_seq(mm: mmap.mmap | bytearray | memoryview, ctrl_field_offset: int) -> int:
    if ctrl_field_offset < 0 or ctrl_field_offset + VOIP_SHM_SEQLOCK_STRUCT.size > len(mm):
        return 0
    try:
        return int(VOIP_SHM_SEQLOCK_STRUCT.unpack_from(mm, ctrl_field_offset)[0])
    except (ValueError, BufferError, OSError, struct.error):
        return 0


def write_shm_consumed_seq(mm: mmap.mmap | bytearray | memoryview, ctrl_field_offset: int, seq: int) -> None:
    if ctrl_field_offset < 0 or ctrl_field_offset + VOIP_SHM_SEQLOCK_STRUCT.size > len(mm):
        return
    with contextlib.suppress(ValueError, BufferError, OSError, struct.error):
        VOIP_SHM_SEQLOCK_STRUCT.pack_into(mm, ctrl_field_offset, max(0, int(seq)))


def pack_voip_frame(
    kind: int,
    param1: int,
    param2: int,
    payload: bytes | bytearray | memoryview,
    *,
    rotation: int = 0,
) -> bytes:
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


def unpack_voip_frame(data: bytes | bytearray | memoryview) -> tuple[int, int, int, int, memoryview]:
    mv = memoryview(data)
    if len(mv) < VOIP_HEADER_SIZE:
        raise ValueError(f"Truncated VoIP frame ({len(mv)} bytes)")
    magic, kind, p1, p2, rot = _FRAME_HDR.unpack_from(mv, 0)
    if magic != VOIP_FRAME_MAGIC:
        raise ValueError(f"Bad VoIP frame magic 0x{magic:02x}")
    payload = mv[VOIP_HEADER_SIZE:]
    payload_len = len(payload)
    if kind == VOIP_KIND_VIDEO:
        expected = (p1 * p2 * 3) // 2
        if p1 <= 0 or p2 <= 0 or payload_len != expected:
            raise ValueError(f"Invalid I420 frame length {payload_len} for {p1}x{p2}")
    elif kind == VOIP_KIND_VIDEO_SHM:
        if p1 <= 0 or p2 <= 0 or payload_len not in _VALID_SHM_PTR_SIZES:
            raise ValueError(f"Invalid SHM video pointer length {payload_len} for {p1}x{p2}")
    elif kind != VOIP_KIND_AUDIO:
        raise ValueError(f"Unknown VoIP frame kind: {kind}")
    return kind, p1, p2, rot, payload


def _format_mmss(seconds: int) -> str:
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{rem:02d}"
    return f"{mins:02d}:{rem:02d}"


_DEFAULT_CALL_TZ = timezone(timedelta(hours=8))
_MIN_VALID_WALL_TS = 946_684_800  # 2000-01-01T00:00:00Z
_CST_TZ_ALIASES = frozenset({
    "asia/shanghai",
    "asia/chongqing",
    "asia/hong_kong",
    "asia/taipei",
    "prc",
    "cst-8",
})


def _resolve_call_tz() -> tzinfo:
    tz_name = (os.environ.get("TZ") or "").strip()
    if tz_name:
        low = tz_name.lower()
        if low in _CST_TZ_ALIASES:
            return _DEFAULT_CALL_TZ
        if low in {"utc", "etc/utc", "gmt"}:
            return UTC
        with contextlib.suppress(Exception):
            return ZoneInfo(tz_name)
    local_tz = datetime.now().astimezone().tzinfo
    if local_tz is not None:
        off = local_tz.utcoffset(None)
        if off and off.total_seconds() != 0:
            return local_tz
    return _DEFAULT_CALL_TZ


def _format_call_duration(seconds: int) -> str:
    """Format call duration compactly as `m:ss` (e.g. `0:46`, `3:45`) or `h:mm:ss`."""
    sec = max(0, int(seconds))
    mins, rem = divmod(sec, 60)
    hrs, mins = divmod(mins, 60)
    if hrs > 0:
        return f"{hrs}:{mins:02d}:{rem:02d}"
    return f"{mins}:{rem:02d}"


def _format_connect_hhmm(wall_ts: float | int | None) -> str:
    if wall_ts is None:
        return ""
    ts = float(wall_ts)
    if ts < _MIN_VALID_WALL_TS:
        return ""
    return datetime.fromtimestamp(ts, tz=_resolve_call_tz()).strftime("%H:%M")


def _format_call_duration_line(
    seconds: int,
    *,
    connected_wall_ts: float | int | None = None,
) -> str:
    dur_txt = _format_call_duration(seconds)
    hhmm = _format_connect_hhmm(connected_wall_ts)
    if hhmm:
        return f"时长：<b>{dur_txt}</b>（<code>{hhmm}</code> 接通）"
    return f"时长：<b>{dur_txt}</b>"


@runtime_checkable
class TgP2PCallDriver(Protocol):
    """Injectable native Telegram 1-on-1 P2P VoIP driver interface."""

    def bind_callbacks(
        self,
        *,
        on_audio_frame: Callable[[int, bytes], Awaitable[None]],
        on_video_frame: Callable[[int, int, int, int, bytes], Awaitable[None]],
        on_remote_hangup: Callable[[int, str], Awaitable[None]],
        on_incoming_call: Callable[[int], Awaitable[None]],
    ) -> None: ...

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
    ) -> str: ...

    async def send_audio(self, user_id: int, pcm_bytes: bytes) -> None: ...

    async def send_video(self, user_id: int, width: int, height: int, i420_bytes: bytes) -> None: ...

    async def leave(self, user_id: int) -> None: ...

    async def close(self) -> None: ...


class PyTgCallsP2PDriver:
    """Production `py-tgcalls` / `ntgcalls` driver bound to the auxiliary Relay Telethon client."""

    def __init__(self, relay_client: Any, *, video_quality: str | VoipVideoProfile = "360p") -> None:
        self._relay = relay_client
        self._default_profile = resolve_voip_video_profile(video_quality)
        self._pytg: Any = None
        self._started = False
        self._start_lock = asyncio.Lock()

        self._not_in_call_exc: type[BaseException] | None = None
        self._device_enum: Any = None
        self._frame_cls: Any = None

        self._tx_audio_buf = bytearray()
        self._rx_audio_buf = bytearray()

        self._on_audio_frame: Callable[[int, bytes], Awaitable[None]] | None = None
        self._on_video_frame: Callable[[int, int, int, int, bytes], Awaitable[None]] | None = None
        self._on_remote_hangup: Callable[[int, str], Awaitable[None]] | None = None
        self._on_incoming_call: Callable[[int], Awaitable[None]] | None = None

    def bind_callbacks(
        self,
        *,
        on_audio_frame: Callable[[int, bytes], Awaitable[None]],
        on_video_frame: Callable[[int, int, int, int, bytes], Awaitable[None]],
        on_remote_hangup: Callable[[int, str], Awaitable[None]],
        on_incoming_call: Callable[[int], Awaitable[None]],
    ) -> None:
        self._on_audio_frame = on_audio_frame
        self._on_video_frame = on_video_frame
        self._on_remote_hangup = on_remote_hangup
        self._on_incoming_call = on_incoming_call

    def clear_buffers(self) -> None:
        self._tx_audio_buf.clear()
        self._rx_audio_buf.clear()

    async def ensure_started(self) -> Any:
        if self._started and self._pytg is not None:
            return self._pytg
        async with self._start_lock:
            if self._started and self._pytg is not None:
                return self._pytg

            from ntgcalls import VideoRotation
            from pytgcalls import PyTgCalls, filters
            from pytgcalls.exceptions import NotInCallError
            from pytgcalls.types import ChatUpdate, Device, Direction, Frame, StreamFrames

            self._not_in_call_exc = NotInCallError
            self._device_enum = Device
            self._frame_cls = Frame

            call_py = PyTgCalls(self._relay)

            rot_map = {
                VideoRotation.VIDEO_ROTATION_0: 0,
                VideoRotation.VIDEO_ROTATION_90: 90,
                VideoRotation.VIDEO_ROTATION_180: 180,
                VideoRotation.VIDEO_ROTATION_270: 270,
            }

            @call_py.on_update(filters.stream_frame(Direction.INCOMING, Device.MICROPHONE))
            async def _on_mic_frames(_: Any, update: StreamFrames) -> None:
                cb = self._on_audio_frame
                if cb is None or not update.frames:
                    return
                raw = update.frames[0].frame
                if not raw:
                    return
                chat_id = int(update.chat_id)
                raw_len = len(raw)
                # Fast-path exact 20 ms (1920 B) or 10 ms (960 B) frames without extra splitting or bytearray churn
                if not self._rx_audio_buf:
                    if raw_len in (VOIP_AUDIO_FRAME_BYTES, VOIP_AUDIO_CHUNK_BYTES):
                        await cb(chat_id, raw if isinstance(raw, bytes) else bytes(raw))
                        return
                    if raw_len > VOIP_AUDIO_CHUNK_BYTES and (raw_len % VOIP_AUDIO_FRAME_BYTES) == 0:
                        is_bytes = isinstance(raw, bytes)
                        off = 0
                        while off + VOIP_AUDIO_CHUNK_BYTES <= raw_len:
                            chunk = raw[off : off + VOIP_AUDIO_CHUNK_BYTES]
                            await cb(chat_id, chunk if is_bytes else bytes(chunk))
                            off += VOIP_AUDIO_CHUNK_BYTES
                        if off < raw_len:
                            tail = raw[off:]
                            await cb(chat_id, tail if is_bytes else bytes(tail))
                        return
                # P2P call has a single remote peer; prefer 20 ms (1920 B) chunks to halve IPC syscall rate
                self._rx_audio_buf.extend(raw)
                while len(self._rx_audio_buf) >= VOIP_AUDIO_CHUNK_BYTES:
                    chunk = bytes(self._rx_audio_buf[:VOIP_AUDIO_CHUNK_BYTES])
                    del self._rx_audio_buf[:VOIP_AUDIO_CHUNK_BYTES]
                    await cb(chat_id, chunk)
                if len(self._rx_audio_buf) >= VOIP_AUDIO_FRAME_BYTES:
                    chunk = bytes(self._rx_audio_buf[:VOIP_AUDIO_FRAME_BYTES])
                    del self._rx_audio_buf[:VOIP_AUDIO_FRAME_BYTES]
                    await cb(chat_id, chunk)

            @call_py.on_update(filters.stream_frame(Direction.INCOMING, Device.CAMERA))
            async def _on_cam_frames(_: Any, update: StreamFrames) -> None:
                cb = self._on_video_frame
                if cb is None or not update.frames:
                    return
                fr = update.frames[0]
                w = int(fr.info.width or 0)
                h = int(fr.info.height or 0)
                if w <= 0 or h <= 0 or not fr.frame:
                    return
                deg = int(rot_map.get(fr.info.rotation, 0))
                await cb(int(update.chat_id), w, h, deg, fr.frame)

            @call_py.on_update(filters.chat_update(ChatUpdate.Status.LEFT_CALL))
            async def _on_left(_: Any, update: ChatUpdate) -> None:
                cb = self._on_remote_hangup
                if cb is not None:
                    await cb(int(update.chat_id), str(update.status))

            @call_py.on_update(filters.chat_update(ChatUpdate.Status.INCOMING_CALL))
            async def _on_incoming(_: Any, update: ChatUpdate) -> None:
                cb = self._on_incoming_call
                if cb is not None:
                    await cb(int(update.chat_id))

            await call_py.start()
            self._pytg = call_py
            self._started = True
            log.info("PyTgCalls P2P VoIP engine initialized on auxiliary relay account")
            return call_py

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
        from pytgcalls.exceptions import CallBusy, CallDeclined, CallDiscarded, TimedOutAnswer
        from pytgcalls.types import CallConfig, ExternalMedia, MediaStream, RecordStream
        from pytgcalls.types.raw import AudioParameters, VideoParameters

        call_py = await self.ensure_started()
        self.clear_buffers()

        audio_params = AudioParameters(bitrate=VOIP_AUDIO_SAMPLE_RATE, channels=VOIP_AUDIO_CHANNELS)
        video_params: Any = None
        if video:
            vw = int(video_width) if int(video_width) > 0 else self._default_profile.long_side
            vh = int(video_height) if int(video_height) > 0 else self._default_profile.short_side
            vfps = int(video_fps) if int(video_fps) > 0 else self._default_profile.fps
            vw -= vw % 2
            vh -= vh % 2
            video_params = VideoParameters(
                width=max(64, vw),
                height=max(64, vh),
                frame_rate=max(5, vfps),
            )
        ext_media = (ExternalMedia.AUDIO | ExternalMedia.VIDEO) if video else ExternalMedia.AUDIO

        try:
            await call_py.play(
                int(user_id),
                MediaStream(
                    ext_media,
                    audio_parameters=audio_params,
                    video_parameters=video_params,
                ),
                config=CallConfig(timeout=max(10, int(timeout))),
            )
            await call_py.record(
                int(user_id),
                RecordStream(
                    audio=True,
                    audio_parameters=audio_params,
                    camera=bool(video and record_camera),
                ),
            )
            return "connected"
        except CallBusy:
            return "busy"
        except CallDeclined:
            return "declined"
        except CallDiscarded:
            return "discarded"
        except TimedOutAnswer:
            return "timeout"

    async def send_audio(self, user_id: int, pcm_bytes: bytes) -> None:
        if not self._started or self._pytg is None or not pcm_bytes:
            return
        not_in_call = self._not_in_call_exc
        device_enum = self._device_enum
        if not_in_call is None or device_enum is None:
            from pytgcalls.exceptions import NotInCallError
            from pytgcalls.types import Device

            not_in_call = self._not_in_call_exc = NotInCallError
            device_enum = self._device_enum = Device

        uid = int(user_id)
        mic = device_enum.MICROPHONE
        pytg = self._pytg
        pcm_len = len(pcm_bytes)

        if not self._tx_audio_buf:
            if pcm_len == VOIP_AUDIO_FRAME_BYTES:
                try:
                    await pytg.send_frame(uid, mic, pcm_bytes if isinstance(pcm_bytes, bytes) else bytes(pcm_bytes))
                except not_in_call:
                    self._tx_audio_buf.clear()
                return
            if pcm_len > VOIP_AUDIO_FRAME_BYTES and (pcm_len % VOIP_AUDIO_FRAME_BYTES) == 0:
                is_bytes = isinstance(pcm_bytes, bytes)
                for off in range(0, pcm_len, VOIP_AUDIO_FRAME_BYTES):
                    chunk = pcm_bytes[off : off + VOIP_AUDIO_FRAME_BYTES]
                    try:
                        await pytg.send_frame(uid, mic, chunk if is_bytes else bytes(chunk))
                    except not_in_call:
                        self._tx_audio_buf.clear()
                        return
                return

        self._tx_audio_buf.extend(pcm_bytes)
        while len(self._tx_audio_buf) >= VOIP_AUDIO_FRAME_BYTES:
            chunk = bytes(self._tx_audio_buf[:VOIP_AUDIO_FRAME_BYTES])
            del self._tx_audio_buf[:VOIP_AUDIO_FRAME_BYTES]
            try:
                await pytg.send_frame(uid, mic, chunk)
            except not_in_call:
                self._tx_audio_buf.clear()
                return

    async def send_video(self, user_id: int, width: int, height: int, i420_bytes: bytes) -> None:
        if not self._started or self._pytg is None or not i420_bytes:
            return
        not_in_call = self._not_in_call_exc
        device_enum = self._device_enum
        frame_cls = self._frame_cls
        if not_in_call is None or device_enum is None or frame_cls is None:
            from pytgcalls.exceptions import NotInCallError
            from pytgcalls.types import Device, Frame

            not_in_call = self._not_in_call_exc = NotInCallError
            device_enum = self._device_enum = Device
            frame_cls = self._frame_cls = Frame

        try:
            await self._pytg.send_frame(
                int(user_id),
                device_enum.CAMERA,
                i420_bytes,
                frame_cls.Info(width=int(width), height=int(height)),
            )
        except not_in_call:
            return

    async def leave(self, user_id: int) -> None:
        if not self._started or self._pytg is None:
            return
        self.clear_buffers()
        with contextlib.suppress(Exception):
            await self._pytg.leave_call(int(user_id))

    async def downgrade_to_voice(self, user_id: int) -> None:
        """Reconfigure an active Telegram P2P call down to audio-only, stopping mobile camera drain."""
        if not self._started or self._pytg is None:
            return
        from pytgcalls.types import ExternalMedia, MediaStream, RecordStream
        from pytgcalls.types.raw import AudioParameters

        uid = int(user_id)
        audio_params = AudioParameters(bitrate=VOIP_AUDIO_SAMPLE_RATE, channels=VOIP_AUDIO_CHANNELS)
        with contextlib.suppress(Exception):
            await self._pytg.play(
                uid,
                MediaStream(ExternalMedia.AUDIO, audio_parameters=audio_params),
            )
        with contextlib.suppress(Exception):
            await self._pytg.record(
                uid,
                RecordStream(audio=True, audio_parameters=audio_params, camera=False),
            )

    async def close(self) -> None:
        self.clear_buffers()


@dataclass
class BridgedCallSession:
    """Tracks the paired state of a 1-on-1 WeChat call and its native Telegram P2P leg."""

    call_id: str
    thread_id: str
    peer_name: str
    media: str  # "voice" | "video"
    direction: str  # "inbound" | "outbound"
    wx_state: str  # "ringing_in" | "dialing_out" | "connected" | "ended"
    tg_state: str = "idle"  # "idle" | "ringing" | "connected" | "ended"
    muted: bool = False
    camera_enabled: bool = True
    virtual_cam_ready: bool = False
    video_quality: str = "360p"
    video_width: int = 0
    video_height: int = 0
    video_fps: int = 0
    owner_id: int = 0
    card_chat_id: int = 0
    card_topic_id: int = 0
    card_msg_id: int | None = None
    card_owner: str = "bot"  # "bot" | "user"
    cmd_msg_id: int | None = None
    outgoing_finalized: bool = False
    started_at: float = field(default_factory=time.monotonic)
    connected_at: float | None = None
    connected_wall_ts: float | None = None
    ended_at_mono: float | None = None
    ended_wall_ts: float | None = None
    end_reason: str = ""
    was_connected: bool = False
    ended_by_tg: bool = False
    record_merged: bool = False
    duration_merged: bool = False
    answered_elsewhere: bool = False
    last_render_key: tuple[str, tuple[str, ...]] | None = None
    merged_wx_msgs: list[tuple[str, str]] = field(default_factory=list)
    worker_task: asyncio.Task[None] | None = None
    media_ws: aiohttp.ClientWebSocketResponse | None = None
    closing: bool = False
    last_ul_video_ts: float | None = None
    ul_video_due_offset: float = 0.0
    shm_mm: mmap.mmap | None = None
    shm_slot_size: int = 0
    shm_dl_slots: tuple[int, ...] = ()
    shm_ul_slots: tuple[int, ...] = ()
    shm_ul_seq: int = 0
    shm_version: int = 1
    shm_ctrl_offset: int = 0
    shm_dl_consumed_seq: int = 0
    shm_ul_stall_since: float | None = None
    dl_video_task: asyncio.Task[None] | None = None
    wx_revision: int = 0
    pending_mute_sync: bool = False
    pending_camera_sync: bool = False
    card_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)


class CallBridgeManager:
    """Orchestrates 1-on-1 WeChat <-> Native Telegram P2P calls via the auxiliary Relay account."""

    def __init__(
        self,
        core: BridgeCore,
        *,
        driver: TgP2PCallDriver | None = None,
        ring_timeout_sec: int = 55,
        video_quality: str | VoipVideoProfile = "360p",
        auto_orientation: bool = True,
    ) -> None:
        self.core = core
        self._driver: TgP2PCallDriver | None = driver
        self.ring_timeout_sec = max(10, int(ring_timeout_sec))
        self._stale_ringing_sec = max(75.0, float(self.ring_timeout_sec) + 20.0)
        self.video_profile = resolve_voip_video_profile(video_quality)
        self.auto_orientation = bool(auto_orientation)
        self._session: BridgedCallSession | None = None
        self._lock = asyncio.Lock()
        self._relay_me_cache: Any = None
        self._raw_call_handler_relay: Any = None
        self._owner_imported_for_relay: Any = None
        self._last_synced_caller_label: tuple[Any, str] | None = None
        self._ended_call_ids: OrderedDict[str, float] = OrderedDict()
        self._recent_calls: OrderedDict[str, BridgedCallSession] = OrderedDict()
        self._dial_tokens: OrderedDict[str, tuple[str, str, str, int]] = OrderedDict()
        self._card_tasks: set[asyncio.Task[None]] = set()
        if self._driver is not None:
            self._bind_driver(self._driver)

    def is_inbound_ringing(self) -> bool:
        """Return True while an unanswered WeChat 1-on-1 incoming call is actively ringing."""
        sess = self._session
        return bool(
            sess is not None
            and not sess.closing
            and sess.wx_state == "ringing_in"
            and sess.tg_state != "connected"
            and (time.monotonic() - sess.started_at) < self._stale_ringing_sec
        )

    def _bind_driver(self, drv: TgP2PCallDriver) -> None:
        drv.bind_callbacks(
            on_audio_frame=self._on_tg_audio_frame,
            on_video_frame=self._on_tg_video_frame,
            on_remote_hangup=self._on_tg_remote_hangup,
            on_incoming_call=self._on_tg_incoming_call,
        )

    def _get_or_create_driver(self) -> TgP2PCallDriver | None:
        if self._driver is not None:
            return self._driver
        if self.core.relay is None or not self.core.relay_ready:
            return None
        self._driver = PyTgCallsP2PDriver(self.core.relay, video_quality=self.video_profile)
        self._bind_driver(self._driver)
        return self._driver

    @property
    def active_session(self) -> BridgedCallSession | None:
        return self._session

    def _ensure_raw_call_handler(self) -> None:
        """Idempotently attach a lightweight Telethon raw UpdatePhoneCall handler to `relay`."""
        relay = self.core.relay
        if relay is None or not hasattr(relay, "add_event_handler"):
            return
        if self._raw_call_handler_relay is relay:
            return
        old_relay = self._raw_call_handler_relay
        if old_relay is not None and hasattr(old_relay, "remove_event_handler"):
            with contextlib.suppress(Exception):
                old_relay.remove_event_handler(self._on_raw_phone_call_update)
        relay.add_event_handler(self._on_raw_phone_call_update, events.Raw(types=types.UpdatePhoneCall))
        self._raw_call_handler_relay = relay

    async def _on_raw_phone_call_update(self, update: Any) -> None:
        """Handle incoming Telegram phone calls while PyTgCalls is still lazily unloaded."""
        if self._driver is not None and not (
            isinstance(self._driver, PyTgCallsP2PDriver) and not self._driver._started
        ):
            return
        pc = getattr(update, "phone_call", None)
        if not isinstance(pc, types.PhoneCallRequested):
            return

        caller_id = int(getattr(pc, "admin_id", 0) or 0)
        owner = int(self.core.store.owner or 0)
        sess = self._session

        relay = self.core.relay
        if relay is not None and callable(relay):
            with contextlib.suppress(Exception):
                await relay(
                    functions.phone.DiscardCallRequest(
                        peer=types.InputPhoneCall(
                            id=int(getattr(pc, "id", 0) or 0),
                            access_hash=int(getattr(pc, "access_hash", 0) or 0),
                        ),
                        duration=0,
                        reason=types.PhoneCallDiscardReasonBusy(),
                        connection_id=0,
                    )
                )

        if (
            sess is not None
            and sess.wx_state == "ringing_in"
            and sess.tg_state != "connected"
            and owner
            and caller_id == owner
        ):
            await self._on_tg_incoming_call(caller_id)
            return

        if owner and caller_id == owner and self.core.bot is not None:
            with contextlib.suppress(Exception):
                await self.core.bot.send_message(
                    owner,
                    "💡 当前没有待接听的微信来电。\n如需主动呼叫微信好友，请在好友会话中发送 <code>/call</code>（语音）或 <code>/vcall</code>（视频）。",
                    parse_mode="html",
                )

    async def ensure_driver_ready(self) -> None:
        """Sync mutual contacts and attach lightweight raw call listener without eagerly loading PyTgCalls."""
        if not self.core.relay_ready or self.core.relay is None:
            return
        await self.sync_mutual_call_contacts()
        if self._driver is None or (isinstance(self._driver, PyTgCallsP2PDriver) and not self._driver._started):
            self._ensure_raw_call_handler()

    async def get_relay_summary(self) -> str:
        """Human-readable auxiliary relay account status line for `/status`."""
        if not getattr(self.core, "relay_enabled", True):
            return "已关闭（<code>CALL_RELAY_ENABLED=0</code>）"
        if self.core.relay is None or not self.core.relay_ready:
            return "未授权（发送 <code>/login relay</code> 配置后启用原生单聊电话）"
        try:
            me = self._relay_me_cache or await self.core.relay.get_me()
            self._relay_me_cache = me
            uname = getattr(me, "username", None)
            uid = getattr(me, "id", "")
            fname = getattr(me, "first_name", "") or ""
            tag = f"@{uname}" if uname else (fname or str(uid))
            return f"✅ 已就绪 ({escape_html(tag)}, ID <code>{uid}</code>)"
        except Exception:
            return "✅ 已授权"

    async def validate_relay_not_owner(self) -> str | None:
        """Reject `/login relay` if the user accidentally signed into their own main owner account."""
        if self.core.relay is None:
            return "未配置辅助通话客户端。"
        try:
            me = await self.core.relay.get_me()
        except Exception as exc:
            return f"无法读取辅助号信息：{exc}"
        if me is None:
            return "辅助号登录未完成。"

        relay_id = int(getattr(me, "id", 0) or 0)
        owner_id = int(self.core.store.owner or 0)
        if not owner_id and self.core.user is not None and self.core.user_ready:
            with contextlib.suppress(Exception):
                u_me = await self.core.user.get_me()
                owner_id = int(getattr(u_me, "id", 0) or 0)

        if owner_id and relay_id == owner_id:
            with contextlib.suppress(Exception):
                await self.core.relay.log_out()
            self._relay_me_cache = None
            self._owner_imported_for_relay = None
            self._last_synced_caller_label = None
            return (
                "检测到你登录的是主人自己的 Telegram 账号！自己无法给自己拨打原生 TG 电话，"
                "请换用另一个独立的辅助 Telegram 小号。"
            )

        self._relay_me_cache = me
        return None

    async def sync_mutual_call_contacts(self, *, caller_label: str = "") -> None:
        """Establish mutual contact trust & entity cache between `user` (owner) and `relay`."""
        relay = self.core.relay
        user = self.core.user
        if relay is None or not self.core.relay_ready or not callable(relay):
            return

        try:
            relay_me = self._relay_me_cache or await asyncio.wait_for(relay.get_me(), timeout=3.0)
            self._relay_me_cache = relay_me
            need_owner_import = self._owner_imported_for_relay is not relay
            first_name = (caller_label or "📞 微信通话助手").strip()[:40]
            need_relay_label = (
                user is not None
                and self.core.user_ready
                and callable(user)
                and relay_me is not None
                and self._last_synced_caller_label != (user, first_name)
            )
            if not need_owner_import and not need_relay_label:
                return

            # 1. Help `relay` resolve & cache `owner` once per relay client instance
            if need_owner_import and user is not None and self.core.user_ready and callable(user):
                owner_me = await asyncio.wait_for(user.get_me(), timeout=3.0)
                if owner_me is not None:
                    o_phone = str(getattr(owner_me, "phone", "") or "").strip()
                    o_uname = str(getattr(owner_me, "username", "") or "").strip()
                    if o_phone:
                        await asyncio.wait_for(
                            relay(
                                ImportContactsRequest(
                                    contacts=[
                                        types.InputPhoneContact(
                                            client_id=1,
                                            phone=f"+{o_phone.lstrip('+')}",
                                            first_name="Owner",
                                            last_name="",
                                        )
                                    ]
                                )
                            ),
                            timeout=3.0,
                        )
                        self._owner_imported_for_relay = relay
                    elif o_uname:
                        await asyncio.wait_for(relay.get_entity(o_uname), timeout=3.0)
                        self._owner_imported_for_relay = relay

            # 2. Help `owner` trust `relay` (bypassing "Calls: My Contacts") & show dynamic WeChat caller ID!
            if need_relay_label and user is not None and relay_me is not None:
                r_phone = str(getattr(relay_me, "phone", "") or "").strip()
                r_uname = str(getattr(relay_me, "username", "") or "").strip()
                if r_phone:
                    await asyncio.wait_for(
                        user(
                            ImportContactsRequest(
                                contacts=[
                                    types.InputPhoneContact(
                                        client_id=2,
                                        phone=f"+{r_phone.lstrip('+')}",
                                        first_name=first_name,
                                        last_name="",
                                    )
                                ]
                            )
                        ),
                        timeout=2.0,
                    )
                    self._last_synced_caller_label = (user, first_name)
                elif r_uname:
                    r_ent = await asyncio.wait_for(user.get_input_entity(r_uname), timeout=2.0)
                    await asyncio.wait_for(
                        user(
                            AddContactRequest(
                                id=r_ent,
                                first_name=first_name,
                                last_name="",
                                phone="",
                            )
                        ),
                        timeout=2.0,
                    )
                    self._last_synced_caller_label = (user, first_name)
        except Exception:
            log.debug("Failed to sync mutual call contacts", exc_info=True)

    @staticmethod
    def _ended_connected_headline(sess: BridgedCallSession) -> str:
        if sess.ended_by_tg or sess.end_reason in {"tg_hangup", "hangup"}:
            return "⚪ 通话已结束（已挂断）"
        if sess.end_reason == "remote_ended":
            return "⚪ 通话已结束（对方已挂断）"
        return "⚪ 通话已结束"

    def _render_call_card(
        self,
        sess: BridgedCallSession,
        *,
        headline: str,
        duration_line: str = "",
        detail: str = "",
        ended: bool = False,
    ) -> tuple[str, list[list[Any]] | None]:
        icon = "📹" if sess.media == "video" else "📞"
        is_video = sess.media == "video"
        is_outbound = sess.direction == "outbound"
        peer = escape_html(sess.peer_name or sess.thread_id or "微信好友")
        if is_outbound:
            title = f"{icon} <b>{'微信视频通话' if is_video else '微信语音通话'}</b>"
            who_line = f"呼叫：<b>{peer}</b>"
        else:
            title = f"{icon} <b>{'微信视频来电' if is_video else '微信语音来电'}</b>"
            who_line = f"来电人：<b>{peer}</b>"
        quote_lines = [who_line, f"状态：{headline}"]
        if sess.media == "video" and not ended and sess.video_width > 0 and sess.video_height > 0:
            orient = "竖屏" if sess.video_height > sess.video_width else "横屏"
            qname = escape_html(sess.video_quality or self.video_profile.name)
            fps = sess.video_fps or self.video_profile.fps
            quote_lines.append(f"画质：<code>{sess.video_width}×{sess.video_height} @ {fps}fps</code>（{qname} · {orient}）")
        if sess.muted and not ended:
            quote_lines.append("麦克风：🔇 已静音")
        if sess.media == "video" and sess.virtual_cam_ready and not sess.camera_enabled and not ended:
            quote_lines.append("己方画面：📷 已关闭")
        if duration_line:
            quote_lines.append(duration_line)
        quote_block = "<blockquote>" + "\n".join(quote_lines) + "</blockquote>"
        text = f"{title}\n{quote_block}"
        if detail:
            text = f"{text}\n{detail}"

        if ended:
            return text, None

        rows: list[list[Any]] = []
        cid = sess.call_id
        if sess.wx_state == "ringing_in" and sess.tg_state != "connected":
            if self.core.relay_ready:
                rows.append(
                    [
                        Button.inline("📲 呼叫我的 TG 接听", f"{CALL_CALLBACK_PREFIX}ring:{cid}"),
                        Button.inline("❌ 拒接", f"{CALL_CALLBACK_PREFIX}reject:{cid}"),
                    ]
                )
            else:
                rows.append([Button.inline("❌ 拒接微信来电", f"{CALL_CALLBACK_PREFIX}reject:{cid}")])
        else:
            mute_btn = (
                Button.inline("🔊 取消静音", f"{CALL_CALLBACK_PREFIX}unmute:{cid}")
                if sess.muted
                else Button.inline("🔇 静音麦克风", f"{CALL_CALLBACK_PREFIX}mute:{cid}")
            )
            rows.append(
                [
                    mute_btn,
                    Button.inline("📴 挂断通话", f"{CALL_CALLBACK_PREFIX}hangup:{cid}"),
                ]
            )
            if sess.media == "video":
                if sess.virtual_cam_ready:
                    cam_btn = (
                        Button.inline("📷 关闭画面", f"{CALL_CALLBACK_PREFIX}camoff:{cid}")
                        if sess.camera_enabled
                        else Button.inline("📷 开启画面", f"{CALL_CALLBACK_PREFIX}camon:{cid}")
                    )
                    rows.append(
                        [
                            cam_btn,
                            Button.inline("📞 切到语音", f"{CALL_CALLBACK_PREFIX}to_voice:{cid}"),
                        ]
                    )
                else:
                    rows.append([Button.inline("📞 切到语音通话", f"{CALL_CALLBACK_PREFIX}to_voice:{cid}")])
        return text, rows

    @staticmethod
    def _card_render_key(text: str, buttons: list[list[Any]] | None) -> tuple[str, tuple[str, ...]]:
        return (text, tuple(str(getattr(b, "text", "")) for row in (buttons or []) for b in row))

    async def _finalize_outgoing_call_card(
        self,
        sess: BridgedCallSession,
        text: str,
        render_key: tuple[str, tuple[str, ...]],
    ) -> bool:
        """Delete temporary bot control card and repost the ended outgoing call card on the RIGHT via `user`."""
        chat_id = sess.card_chat_id
        if isinstance(sess.cmd_msg_id, int) and sess.cmd_msg_id > 0:
            cmd_id = sess.cmd_msg_id
            sess.cmd_msg_id = None
            user_client = getattr(self.core, "user", None)
            if self.core.user_ready and user_client is not None and hasattr(user_client, "delete_messages"):
                with contextlib.suppress(Exception):
                    await user_client.delete_messages(chat_id, [cmd_id])
            elif self.core.bot is not None and hasattr(self.core.bot, "delete_messages"):
                with contextlib.suppress(Exception):
                    await self.core.bot.delete_messages(chat_id, [cmd_id])

        if not self.core._can_send_as_user(need_file=False):
            return False

        old_bot_msg_id = sess.card_msg_id if sess.card_owner == "bot" else None
        send_kw: dict[str, Any] = {"parse_mode": "html", "link_preview": False, "silent": True}
        if sess.card_topic_id:
            send_kw["reply_to"] = sess.card_topic_id

        try:
            sent = await self.core._send_as_user_guarded(
                chat_id,
                lambda: self.core.user.send_message(chat_id, text, **send_kw),
                has_media=False,
                html_text=text,
            )
        except Exception as exc:
            log.debug("Could not repost outgoing call card %s via user client (%s); keeping bot card", sess.call_id, exc)
            return False

        sent_id = getattr(sent, "id", None)
        sess.card_owner = "user"
        sess.card_msg_id = int(sent_id) if isinstance(sent_id, int) else None
        sess.last_render_key = render_key
        if isinstance(sent_id, int):
            for wx_uid, wx_svr in sess.merged_wx_msgs:
                self.core.store.map_message(chat_id, "user", sent_id, sess.thread_id, wx_uid or None, wx_svr or None)
                if chat_id < -1000000000000:
                    self.core.store.map_message(chat_id, "bot", sent_id, sess.thread_id, wx_uid or None, wx_svr or None)

        if isinstance(old_bot_msg_id, int) and self.core.bot is not None:
            deleted_old = False
            if hasattr(self.core.bot, "delete_messages"):
                try:
                    await self.core.bot.delete_messages(chat_id, [old_bot_msg_id])
                    deleted_old = True
                except Exception:
                    deleted_old = False
            if not deleted_old and hasattr(self.core.bot, "edit_message"):
                with contextlib.suppress(Exception):
                    await self.core.bot.edit_message(chat_id, old_bot_msg_id, text, buttons=None, parse_mode="html")
        return True

    def _remember_recent_call(self, sess: BridgedCallSession) -> None:
        if sess.ended_at_mono is None:
            sess.ended_at_mono = time.monotonic()
        if sess.ended_wall_ts is None:
            sess.ended_wall_ts = time.time()
        if sess.connected_at is not None:
            sess.was_connected = True
        self._recent_calls[sess.call_id] = sess
        self._recent_calls.move_to_end(sess.call_id)
        while len(self._recent_calls) > 32:
            self._recent_calls.popitem(last=False)

    @staticmethod
    def render_call_record_card(
        peer_name: str,
        call_info: dict[str, Any],
        *,
        is_outgoing: bool = False,
        create_time: int = 0,
    ) -> str:
        """Render a standalone WeChat `type=50` 1-on-1 call record in the blockquote call-card format."""
        media = str(call_info.get("media") or "").strip().lower()
        is_video = media == "video"
        icon = "📹" if is_video else "📞"
        peer = escape_html(peer_name or "微信好友")
        if is_outgoing:
            title = f"{icon} <b>{'微信视频通话' if is_video else '微信语音通话'}</b>"
            who_line = f"呼叫：<b>{peer}</b>"
        else:
            title = f"{icon} <b>{'微信视频来电' if is_video else '微信语音来电'}</b>"
            who_line = f"来电人：<b>{peer}</b>"

        raw_text = str(call_info.get("text") or "").strip()
        dur_sec = _extract_call_duration_seconds(call_info)
        status_raw = str(call_info.get("status") or "").strip().lower()
        quote_lines = [who_line]
        if dur_sec is not None and dur_sec > 0:
            if status_raw == "answered_elsewhere" or "其他设备" in raw_text:
                quote_lines.append("状态：⚪ 已在其他设备接听")
            else:
                quote_lines.append("状态：⚪ 通话已结束")
            conn_ts = (
                float(max(_MIN_VALID_WALL_TS, int(create_time) - dur_sec))
                if int(create_time or 0) >= _MIN_VALID_WALL_TS
                else None
            )
            quote_lines.append(_format_call_duration_line(dur_sec, connected_wall_ts=conn_ts))
        elif status_raw in ("canceled", "cancelled") or raw_text == "已取消":
            quote_lines.append("状态：⚪ 已取消" if is_outgoing else "状态：⚪ 对方已取消")
        elif raw_text in ("通话结束", "通话已结束"):
            quote_lines.append("状态：⚪ 通话已结束")
        elif raw_text:
            clean_status = escape_html(raw_text)
            prefix = "状态：" if clean_status.startswith("⚪") else "状态：⚪ "
            quote_lines.append(f"{prefix}{clean_status}")
        else:
            quote_lines.append("状态：⚪ 通话已结束")
        return f"{title}\n<blockquote>" + "\n".join(quote_lines) + "</blockquote>"

    @classmethod
    def render_outgoing_call_record_card(
        cls,
        peer_name: str,
        call_info: dict[str, Any],
        *,
        create_time: int = 0,
    ) -> str:
        """Render a standalone outgoing WeChat call record (e.g. dialed on phone) as a clean right-side card."""
        return cls.render_call_record_card(
            peer_name,
            call_info,
            is_outgoing=True,
            create_time=create_time,
        )

    async def try_merge_call_record(self, data: dict[str, Any]) -> bool:
        """Absorb a live `type=50` call record into a recently ended direct call card and update it in place."""
        thread_id = str(data.get("thread_id") or "").strip()
        if not thread_id or thread_id.endswith(("@chatroom", "@im.chatroom")) or bool(data.get("is_group")):
            return False

        call_info = data.get("call") if isinstance(data.get("call"), dict) else {}
        is_outgoing = bool(data.get("is_sender"))
        status_raw = str(call_info.get("status") or "").strip().lower()
        raw_text = str(call_info.get("text") or "").strip()
        dur_sec = _extract_call_duration_seconds(call_info)
        now = time.monotonic()

        candidates: list[BridgedCallSession] = list(reversed(self._recent_calls.values()))
        if self._session is not None and self._session.closing and self._session.call_id not in self._recent_calls:
            candidates.insert(0, self._session)

        is_elsewhere_duration = (
            not is_outgoing
            and status_raw not in (_OUTGOING_ONLY_CALL_STATUSES | _INCOMING_ONLY_CALL_STATUSES)
            and (dur_sec is not None or status_raw == "connected")
        )

        match: BridgedCallSession | None = None
        merged_elsewhere = False
        for sess in candidates:
            if sess.thread_id != thread_id or not sess.card_chat_id or sess.card_msg_id is None:
                continue
            sess_outgoing = sess.direction == "outbound"
            elapsed = max(0.0, now - (sess.ended_at_mono or sess.started_at))

            if sess.record_merged:
                if (
                    is_elsewhere_duration
                    and not sess_outgoing
                    and not sess.was_connected
                    and sess.answered_elsewhere
                    and not sess.duration_merged
                    and not sess.ended_by_tg
                ):
                    in_win = (
                        abs(elapsed - dur_sec) <= _CALL_RECORD_MERGE_WINDOW_SEC
                        if dur_sec is not None
                        else elapsed <= _CALL_RECORD_MERGE_WINDOW_SEC
                    )
                    if in_win:
                        match = sess
                        merged_elsewhere = True
                        break
                continue

            if status_raw in _OUTGOING_ONLY_CALL_STATUSES and not sess_outgoing:
                continue
            if status_raw in _INCOMING_ONLY_CALL_STATUSES and sess_outgoing:
                continue
            if status_raw not in (_OUTGOING_ONLY_CALL_STATUSES | _INCOMING_ONLY_CALL_STATUSES) and sess_outgoing != is_outgoing:
                continue

            if sess.was_connected:
                if elapsed <= _CALL_RECORD_MERGE_WINDOW_SEC:
                    match = sess
                    break
                continue

            if is_elsewhere_duration and not sess_outgoing and not sess.ended_by_tg:
                in_win = (
                    abs(elapsed - dur_sec) <= _CALL_RECORD_MERGE_WINDOW_SEC
                    if dur_sec is not None
                    else elapsed <= _CALL_RECORD_MERGE_WINDOW_SEC
                )
                if in_win:
                    match = sess
                    merged_elsewhere = True
                    break
                continue

            if elapsed <= _CALL_RECORD_MERGE_WINDOW_SEC:
                match = sess
                break

        if match is None:
            return False

        match.record_merged = True
        if status_raw == "answered_elsewhere" or "其他设备" in raw_text:
            match.answered_elsewhere = True

        create_time = int(data.get("create_time") or 0)
        new_headline = ""
        new_duration_line = ""
        new_detail = ""
        if merged_elsewhere:
            match.duration_merged = True
            match.answered_elsewhere = True
            new_headline = "⚪ 已在其他设备接听"
            if dur_sec is not None and dur_sec > 0:
                conn_ts = (
                    float(max(_MIN_VALID_WALL_TS, create_time - dur_sec))
                    if create_time >= _MIN_VALID_WALL_TS
                    else None
                )
                new_duration_line = _format_call_duration_line(dur_sec, connected_wall_ts=conn_ts)
            elif raw_text and "其他设备" not in raw_text:
                new_detail = escape_html(raw_text)
        elif dur_sec is not None and dur_sec > 0:
            if match.was_connected:
                new_headline = self._ended_connected_headline(match)
            elif match.ended_by_tg:
                new_headline = "⚪ 通话已结束（已挂断）"
            else:
                new_headline = "⚪ 通话已结束"
            conn_ts = match.connected_wall_ts
            if conn_ts is None and create_time >= _MIN_VALID_WALL_TS:
                conn_ts = float(max(_MIN_VALID_WALL_TS, create_time - dur_sec))
            new_duration_line = _format_call_duration_line(dur_sec, connected_wall_ts=conn_ts)
        elif not match.ended_by_tg and raw_text:
            clean_txt = escape_html(raw_text)
            new_headline = clean_txt if clean_txt.startswith("⚪") else f"⚪ {clean_txt}"

        if new_headline:
            await self._send_or_update_card(
                match,
                headline=new_headline,
                duration_line=new_duration_line,
                detail=new_detail,
                ended=True,
            )

        msg_uid = str(data.get("msg_uid") or "")
        svr_id = str(data.get("svr_id") or "")
        if msg_uid or svr_id:
            match.merged_wx_msgs.append((msg_uid, svr_id))
            if match.card_msg_id is not None:
                self.core.store.map_message(
                    match.card_chat_id,
                    match.card_owner,
                    match.card_msg_id,
                    thread_id,
                    msg_uid or None,
                    svr_id or None,
                )
                if match.card_chat_id < -1000000000000:
                    other = "bot" if match.card_owner == "user" else "user"
                    self.core.store.map_message(
                        match.card_chat_id,
                        other,
                        match.card_msg_id,
                        thread_id,
                        msg_uid or None,
                        svr_id or None,
                    )
        return True

    def register_dial_callback(
        self,
        *,
        thread_id: str,
        peer_name: str = "",
        media: str = "voice",
        topic_id: int = 0,
    ) -> str:
        """Register a compact, reusable `wxcall:cb:<tok>` inline callback token for 1-tap call-back."""
        norm_media = "video" if (media or "").strip().lower() == "video" else "voice"
        tok = secrets.token_hex(5)
        self._dial_tokens[tok] = (str(thread_id).strip(), str(peer_name).strip(), norm_media, int(topic_id or 0))
        while len(self._dial_tokens) > 300:
            self._dial_tokens.popitem(last=False)
        return f"{CALL_CALLBACK_PREFIX}cb:{tok}"

    async def _send_or_update_card(
        self,
        sess: BridgedCallSession,
        *,
        headline: str,
        duration_line: str = "",
        detail: str = "",
        ended: bool = False,
    ) -> None:
        if not sess.card_chat_id or self.core.bot is None:
            return
        async with sess.card_lock:
            text, buttons = self._render_call_card(
                sess,
                headline=headline,
                duration_line=duration_line,
                detail=detail,
                ended=ended,
            )
            render_key = self._card_render_key(text, buttons)

            if ended and sess.direction == "outbound" and not sess.outgoing_finalized:
                sess.outgoing_finalized = True
                if await self._finalize_outgoing_call_card(sess, text, render_key):
                    return

            if sess.last_render_key == render_key and sess.card_msg_id is not None:
                return

            if sess.card_owner == "user" and sess.card_msg_id is not None:
                user_client = getattr(self.core, "user", None)
                if user_client is not None and hasattr(user_client, "edit_message"):
                    with contextlib.suppress(Exception):
                        await user_client.edit_message(
                            sess.card_chat_id,
                            sess.card_msg_id,
                            text,
                            parse_mode="html",
                            link_preview=False,
                        )
                        sess.last_render_key = render_key
                return

            if sess.card_msg_id is not None:
                try:
                    await self.core.bot.edit_message(
                        sess.card_chat_id,
                        sess.card_msg_id,
                        text,
                        buttons=buttons,
                        parse_mode="html",
                    )
                    sess.last_render_key = render_key
                    return
                except Exception:
                    if ended:
                        return
            send_kw: dict[str, Any] = {"parse_mode": "html"}
            if buttons:
                send_kw["buttons"] = buttons
            if sess.card_topic_id:
                send_kw["reply_to"] = sess.card_topic_id
            with contextlib.suppress(Exception):
                sent = await self.core.bot.send_message(sess.card_chat_id, text, **send_kw)
                sess.card_msg_id = getattr(sent, "id", None)
                sess.last_render_key = render_key

    def _schedule_card_update(
        self,
        sess: BridgedCallSession,
        *,
        headline: str,
        duration_line: str = "",
        detail: str = "",
        ended: bool = False,
    ) -> None:
        """Schedule a non-blocking Telegram call card edit so audio streaming starts with zero lag."""
        task = asyncio.create_task(
            self._send_or_update_card(
                sess,
                headline=headline,
                duration_line=duration_line,
                detail=detail,
                ended=ended,
            ),
            name=f"call-card-{sess.call_id}",
        )
        self._card_tasks.add(task)
        task.add_done_callback(self._card_tasks.discard)

    def _resolve_fast_notify_target(self, thread_id: str) -> tuple[int, int]:
        """Non-blocking O(1) lookup of an existing bound chat/topic, falling back to owner DM."""
        owner = int(self.core.store.owner or 0)
        if thread_id and not thread_id.endswith(("@chatroom", "@im.chatroom")) and not thread_id.startswith("gh_"):
            existing_fn = getattr(self.core, "resolve_existing_target", None)
            if callable(existing_fn):
                with contextlib.suppress(Exception):
                    hit = existing_fn(thread_id, is_official_account=False)
                    if hit and hit[0]:
                        return int(hit[0]), int(hit[1] or 0)
        return owner, 0

    async def _resolve_notify_target(self, thread_id: str, peer_name: str) -> tuple[int, int]:
        chat_id, topic_id = self._resolve_fast_notify_target(thread_id)
        owner = int(self.core.store.owner or 0)
        if chat_id and chat_id != owner:
            return chat_id, topic_id
        if thread_id and not thread_id.endswith(("@chatroom", "@im.chatroom")) and not thread_id.startswith("gh_"):
            try:
                resolved_chat, resolved_topic = await self.core.resolve_target(
                    thread_id,
                    is_group=False,
                    is_official_account=False,
                    fallback_name=peer_name or thread_id,
                )
                if resolved_chat:
                    return int(resolved_chat), int(resolved_topic or 0)
            except Exception:
                log.debug("Falling back to owner private chat for call card (%s)", thread_id, exc_info=True)
        return owner, 0

    async def _on_tg_audio_frame(self, chat_id: int, pcm_bytes: bytes) -> None:
        sess = self._session
        if sess is None or sess.closing or sess.muted or int(chat_id) != sess.owner_id:
            return
        ws = sess.media_ws
        if ws is not None and not ws.closed:
            frame = pack_voip_frame(
                VOIP_KIND_AUDIO,
                VOIP_AUDIO_SAMPLE_RATE,
                VOIP_AUDIO_CHANNELS,
                pcm_bytes,
            )
            with contextlib.suppress(Exception):
                await ws.send_bytes(frame)

    @staticmethod
    def _close_session_shm(sess: BridgedCallSession) -> None:
        mm = sess.shm_mm
        sess.shm_mm = None
        sess.shm_slot_size = 0
        sess.shm_dl_slots = ()
        sess.shm_ul_slots = ()
        sess.shm_ul_seq = 0
        sess.shm_version = 1
        sess.shm_ctrl_offset = 0
        sess.shm_dl_consumed_seq = 0
        sess.shm_ul_stall_since = None
        if mm is not None:
            with contextlib.suppress(Exception):
                mm.close()

    async def _maybe_attach_shm(
        self,
        sess: BridgedCallSession,
        ws: aiohttp.ClientWebSocketResponse,
        shm_meta: Any,
    ) -> None:
        if not isinstance(shm_meta, dict) or sess.shm_mm is not None:
            return
        shm_path = str(shm_meta.get("path") or "").strip()
        try:
            slot_size = int(shm_meta.get("slot_size") or 0)
        except (TypeError, ValueError):
            return
        dl_raw = shm_meta.get("dl_slots")
        ul_raw = shm_meta.get("ul_slots")
        if (
            not shm_path
            or slot_size <= 0
            or not isinstance(dl_raw, list)
            or not isinstance(ul_raw, list)
            or not dl_raw
            or not ul_raw
        ):
            return
        try:
            dl_slots = tuple(int(s) for s in dl_raw)
            ul_slots = tuple(int(s) for s in ul_raw)
        except (TypeError, ValueError):
            return
        all_slots = dl_slots + ul_slots
        if any(s < 0 for s in all_slots) or (set(dl_slots) & set(ul_slots)):
            return
        total_slots = max(all_slots) + 1
        map_size = slot_size * total_slots
        if not os.path.isfile(shm_path):
            return

        try:
            proto_ver = int(shm_meta.get("version") or 1)
        except (TypeError, ValueError):
            proto_ver = 1
        try:
            header_size = int(shm_meta.get("header_size") or 0)
            ctrl_offset = int(shm_meta.get("ctrl_offset") or 0)
            ctrl_size = int(shm_meta.get("ctrl_size") or 0)
        except (TypeError, ValueError):
            header_size = ctrl_offset = ctrl_size = 0

        use_v2 = (
            proto_ver >= VOIP_SHM_PROTOCOL_VERSION
            and header_size == VOIP_SHM_SLOT_HDR_SIZE
            and slot_size > VOIP_SHM_SLOT_HDR_SIZE
            and ctrl_offset >= map_size
            and ctrl_size >= VOIP_SHM_CTRL_SIZE
        )
        required_size = (ctrl_offset + ctrl_size) if use_v2 else map_size

        fd: int | None = None
        try:
            fd = os.open(shm_path, os.O_RDWR)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size < required_size:
                return
            mm = mmap.mmap(fd, required_size, access=mmap.ACCESS_WRITE)
            sess.shm_mm = mm
            sess.shm_slot_size = slot_size
            sess.shm_dl_slots = dl_slots
            sess.shm_ul_slots = ul_slots
            sess.shm_ul_seq = 0
            sess.shm_version = VOIP_SHM_PROTOCOL_VERSION if use_v2 else 1
            sess.shm_ctrl_offset = ctrl_offset if use_v2 else 0
            sess.shm_dl_consumed_seq = 0
            sess.shm_ul_stall_since = None
            ack_msg: dict[str, Any] = {"type": "media.shm_ack"}
            if use_v2:
                ack_msg["version"] = VOIP_SHM_PROTOCOL_VERSION
            await ws.send_json(ack_msg)
        except Exception:
            log.debug("VoIP SHM attach failed (%s); keeping WS video framing", shm_path, exc_info=True)
            self._close_session_shm(sess)
        finally:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)

    async def _on_tg_video_frame(
        self,
        chat_id: int,
        width: int,
        height: int,
        rotation: int,
        i420_bytes: bytes,
    ) -> None:
        sess = self._session
        if (
            sess is None
            or sess.closing
            or sess.media != "video"
            or not sess.camera_enabled
            or not sess.virtual_cam_ready
            or int(chat_id) != sess.owner_id
            or width <= 0
            or height <= 0
            or not i420_bytes
        ):
            return
        ws = sess.media_ws
        if ws is None or ws.closed:
            return

        # Phase-accurate token-bucket rate limiter so 30fps mobile cameras hit 12/15/20/24fps smoothly
        now = time.monotonic()
        target_fps = max(5, int(sess.video_fps or self.video_profile.fps))
        interval = 1.0 / target_fps
        early_tol = min(0.45 * interval, 0.022)
        reset_schedule = (
            sess.last_ul_video_ts is None
            or sess.ul_video_due_offset <= 0.0
            or now < sess.last_ul_video_ts
            or (now - sess.last_ul_video_ts) >= max(interval * 1.5, 0.25)
        )
        due_ts = (sess.last_ul_video_ts + sess.ul_video_due_offset) if sess.last_ul_video_ts is not None else now
        if not reset_schedule and now < (due_ts - early_tol):
            return

        mm = sess.shm_mm
        slot_size = sess.shm_slot_size
        ul_slots = sess.shm_ul_slots
        if mm is not None and bool(ul_slots):
            max_fit = (
                (slot_size - VOIP_SHM_SLOT_HDR_SIZE)
                if sess.shm_version >= VOIP_SHM_PROTOCOL_VERSION
                else slot_size
            )
        else:
            max_fit = VOIP_MAX_INLINE_VIDEO_BYTES
        if max_fit > 0 and len(i420_bytes) > max_fit:
            width, height, scaled_payload = downsample_i420_to_fit(
                width,
                height,
                i420_bytes,
                max_bytes=max_fit,
            )
            i420_bytes = scaled_payload if isinstance(scaled_payload, bytes) else bytes(scaled_payload)

        frame: bytes | None = None
        frame_len = len(i420_bytes)
        use_shm_v2 = (
            mm is not None
            and sess.shm_version >= VOIP_SHM_PROTOCOL_VERSION
            and bool(ul_slots)
            and 0 < frame_len <= (slot_size - VOIP_SHM_SLOT_HDR_SIZE)
        )
        use_shm_v1 = (
            not use_shm_v2
            and mm is not None
            and sess.shm_version < VOIP_SHM_PROTOCOL_VERSION
            and bool(ul_slots)
            and 0 < frame_len <= slot_size
        )

        if use_shm_v2 and mm is not None:
            ul_consumed = read_shm_consumed_seq(mm, sess.shm_ctrl_offset + 8)
            in_flight = (sess.shm_ul_seq - ul_consumed) if sess.shm_ul_seq >= ul_consumed else 0
            if in_flight >= len(ul_slots):
                if sess.shm_ul_stall_since is None:
                    sess.shm_ul_stall_since = now
                    return
                if (now - sess.shm_ul_stall_since) < VOIP_SHM_STALL_RECOVERY_SEC:
                    # Backpressure: all uplink SHM slots still hold unconsumed frames
                    return
                # Stall fallback: overwrite oldest slot safely (seqlock protects reader)
                sess.shm_ul_stall_since = now
            else:
                sess.shm_ul_stall_since = None
            next_seq = sess.shm_ul_seq + 1
            slot_idx = ul_slots[(next_seq - 1) % len(ul_slots)]
            offset = slot_size * slot_idx
            if write_shm_slot_v2(
                mm,
                offset,
                slot_size,
                seq=next_seq,
                width=width,
                height=height,
                payload=i420_bytes,
            ):
                sess.shm_ul_seq = next_seq
                ptr = VOIP_SHM_PTR_V2_STRUCT.pack(offset, frame_len, next_seq)
                frame = pack_voip_frame(VOIP_KIND_VIDEO_SHM, width, height, ptr, rotation=rotation)
        else:
            # Drop uplink video frames under socket backpressure to keep audio low-latency & RAM bounded
            writer = getattr(ws, "_writer", None)
            transport = getattr(writer, "transport", None) if writer is not None else getattr(ws, "transport", None)
            get_buf_size = getattr(transport, "get_write_buffer_size", None) if transport is not None else None
            if callable(get_buf_size):
                with contextlib.suppress(Exception):
                    if int(get_buf_size()) > max(len(i420_bytes) * 2, 262144):
                        return
            if use_shm_v1 and mm is not None:
                slot_idx = ul_slots[sess.shm_ul_seq % len(ul_slots)]
                offset = slot_size * slot_idx
                with contextlib.suppress(ValueError, BufferError, OSError):
                    if offset >= 0 and offset + frame_len <= len(mm):
                        mm[offset : offset + frame_len] = i420_bytes
                        sess.shm_ul_seq += 1
                        ptr = VOIP_SHM_PTR_STRUCT.pack(offset, frame_len)
                        frame = pack_voip_frame(VOIP_KIND_VIDEO_SHM, width, height, ptr, rotation=rotation)

        if frame is None:
            if sess.closing:
                return
            frame = pack_voip_frame(VOIP_KIND_VIDEO, width, height, i420_bytes, rotation=rotation)

        if reset_schedule:
            next_due = now + interval
        else:
            next_due = max(now - early_tol, due_ts) + interval
        sess.last_ul_video_ts = now
        sess.ul_video_due_offset = max(0.001, next_due - now)
        with contextlib.suppress(Exception):
            await ws.send_bytes(frame)

    async def _on_tg_remote_hangup(self, chat_id: int, _status_name: str) -> None:
        sess = self._session
        if sess is None or sess.closing or int(chat_id) != sess.owner_id:
            return
        await self._terminate_both_legs(sess, reason="tg_hangup", hangup_wx=True, hangup_tg=False)

    async def _on_tg_incoming_call(self, chat_id: int) -> None:
        """If the owner calls the Relay account directly while a WeChat 1v1 call is ringing, answer & bridge it!"""
        owner = int(self.core.store.owner or 0)
        if not owner or int(chat_id) != owner:
            drv = self._get_or_create_driver()
            if drv is not None:
                await drv.leave(int(chat_id))
            return

        sess = self._session
        if sess is not None and sess.wx_state == "ringing_in" and sess.tg_state != "connected":
            if sess.worker_task is None or sess.worker_task.done():
                sess.worker_task = asyncio.create_task(
                    self._bridge_inbound_worker(sess),
                    name=f"call-inbound-{sess.call_id}",
                )
            return

        # No ringing WeChat call: decline cleanly and hint `/call` or `/vcall`
        drv = self._get_or_create_driver()
        if drv is not None:
            await drv.leave(owner)
        if self.core.bot is not None:
            with contextlib.suppress(Exception):
                await self.core.bot.send_message(
                    owner,
                    "💡 当前没有待接听的微信来电。\n如需主动呼叫微信好友，请在好友会话中发送 <code>/call</code>（语音）或 <code>/vcall</code>（视频）。",
                    parse_mode="html",
                )

    def _extract_video_spec(self, data: dict[str, Any]) -> tuple[str, int, int, int]:
        qname = resolve_voip_video_profile(data.get("video_quality") or self.video_profile).name
        prof = resolve_voip_video_profile(qname)
        vw = int(data.get("video_width") or 0)
        vh = int(data.get("video_height") or 0)
        vfps = int(data.get("video_fps") or prof.fps)
        if vw <= 0 or vh <= 0:
            raw_b = data.get("window_bounds")
            bw = int(raw_b[2]) if isinstance(raw_b, (list, tuple)) and len(raw_b) >= 4 else 0
            bh = int(raw_b[3]) if isinstance(raw_b, (list, tuple)) and len(raw_b) >= 4 else 0
            is_ring_banner = str(data.get("state") or "") == "ringing_in" and (bh < 260 or (bw * bh) < 120_000)
            if bw >= 64 and bh >= 64 and not is_ring_banner:
                vw, vh = resolve_voip_video_dimensions(
                    bw,
                    bh,
                    quality=prof,
                    auto_orientation=self.auto_orientation,
                )
            elif self.auto_orientation:
                vw, vh = prof.short_side, prof.long_side
            else:
                vw, vh = prof.long_side, prof.short_side
        return qname, vw, vh, vfps

    async def _pump_wechat_media_ws(self, sess: BridgedCallSession, drv: TgP2PCallDriver) -> None:
        """Pump downlink audio & video from `wechatd` WebSocket into Telegram P2P WebRTC stream."""
        if not sess.call_id or sess.closing:
            return

        video_queue: asyncio.Queue[tuple[int, int, bytes | memoryview]] = asyncio.Queue(maxsize=1)
        video_task: asyncio.Task[None] | None = None

        async def _video_sender_loop() -> None:
            try:
                while not sess.closing and self._session is sess:
                    width, height, raw_frame = await video_queue.get()
                    if sess.closing or self._session is not sess:
                        break
                    i420_bytes = raw_frame if isinstance(raw_frame, bytes) else bytes(raw_frame)
                    await drv.send_video(sess.owner_id, width, height, i420_bytes)
            except asyncio.CancelledError:
                raise
            except Exception:
                if not sess.closing:
                    log.debug("WeChat VoIP downlink video sender stopped (%s)", sess.call_id, exc_info=True)

        def _enqueue_video(width: int, height: int, raw_frame: bytes | memoryview) -> None:
            nonlocal video_task
            if (width, height) != (sess.video_width, sess.video_height):
                sess.video_width, sess.video_height = width, height
            if video_task is None or video_task.done():
                video_task = asyncio.create_task(
                    _video_sender_loop(),
                    name=f"call-dl-video-{sess.call_id}",
                )
                sess.dl_video_task = video_task
            if video_queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    video_queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                video_queue.put_nowait((width, height, raw_frame))

        try:
            while not sess.closing and self._session is sess:
                ws_not_found = False
                should_check_orphan = False
                try:
                    async with self.core.wechat.connect_call_media(sess.call_id) as ws:
                        sess.media_ws = ws
                        async for msg in ws:
                            if sess.closing or self._session is not sess:
                                break
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                with contextlib.suppress(Exception):
                                    meta = msg.json()
                                    if isinstance(meta, dict) and meta.get("type") == "media.ready":
                                        vmeta = meta.get("video") if isinstance(meta.get("video"), dict) else {}
                                        sess.virtual_cam_ready = bool(
                                            vmeta.get("uplink_enabled", sess.virtual_cam_ready)
                                        )
                                        if vmeta.get("quality"):
                                            sess.video_quality = resolve_voip_video_profile(
                                                str(vmeta["quality"])
                                            ).name
                                        if int(vmeta.get("width") or 0) > 0:
                                            sess.video_width = int(vmeta["width"])
                                        if int(vmeta.get("height") or 0) > 0:
                                            sess.video_height = int(vmeta["height"])
                                        if int(vmeta.get("fps") or 0) > 0:
                                            sess.video_fps = int(vmeta["fps"])
                                        await self._maybe_attach_shm(sess, ws, meta.get("shm"))
                            elif msg.type == aiohttp.WSMsgType.BINARY:
                                try:
                                    kind, p1, p2, _rot, payload = unpack_voip_frame(msg.data)
                                except ValueError:
                                    continue
                                if kind == VOIP_KIND_AUDIO:
                                    await drv.send_audio(sess.owner_id, bytes(payload))
                                elif kind == VOIP_KIND_VIDEO and sess.media == "video":
                                    _enqueue_video(p1, p2, payload)
                                elif kind == VOIP_KIND_VIDEO_SHM:
                                    mm = sess.shm_mm
                                    if mm is None:
                                        continue
                                    raw_i420: bytes | None = None
                                    if len(payload) == VOIP_SHM_PTR_V2_STRUCT.size:
                                        offset, frame_len, ptr_seq = VOIP_SHM_PTR_V2_STRUCT.unpack_from(payload, 0)
                                        if sess.media == "video":
                                            raw_i420 = read_shm_slot_v2(
                                                mm,
                                                offset,
                                                sess.shm_slot_size,
                                                expected_seq=ptr_seq,
                                                width=p1,
                                                height=p2,
                                                frame_len=frame_len,
                                                allowed_slots=sess.shm_dl_slots,
                                            )
                                        slot_valid = (
                                            ptr_seq > 0
                                            and sess.shm_slot_size > VOIP_SHM_SLOT_HDR_SIZE
                                            and (offset % sess.shm_slot_size) == 0
                                            and (offset // sess.shm_slot_size) in sess.shm_dl_slots
                                        )
                                        if (
                                            slot_valid
                                            and sess.shm_version >= VOIP_SHM_PROTOCOL_VERSION
                                            and ptr_seq > sess.shm_dl_consumed_seq
                                        ):
                                            sess.shm_dl_consumed_seq = ptr_seq
                                            write_shm_consumed_seq(
                                                mm, sess.shm_ctrl_offset, sess.shm_dl_consumed_seq
                                            )
                                    elif len(payload) == VOIP_SHM_PTR_STRUCT.size and sess.media == "video":
                                        offset, frame_len = VOIP_SHM_PTR_STRUCT.unpack_from(payload, 0)
                                        expected = (p1 * p2 * 3) // 2
                                        if (
                                            p1 > 0
                                            and p2 > 0
                                            and frame_len == expected
                                            and offset >= 0
                                            and frame_len > 0
                                        ):
                                            with contextlib.suppress(ValueError, BufferError, OSError):
                                                if offset + frame_len <= len(mm):
                                                    raw_i420 = bytes(mm[offset : offset + frame_len])
                                    if raw_i420 is not None:
                                        _enqueue_video(p1, p2, raw_i420)
                            elif msg.type in (
                                aiohttp.WSMsgType.CLOSE,
                                aiohttp.WSMsgType.CLOSING,
                                aiohttp.WSMsgType.CLOSED,
                                aiohttp.WSMsgType.ERROR,
                            ):
                                break
                    if not sess.closing and self._session is sess:
                        should_check_orphan = True
                except asyncio.CancelledError:
                    raise
                except aiohttp.WSServerHandshakeError as exc:
                    if exc.status == 404:
                        ws_not_found = True
                    elif not sess.closing:
                        log.warning("WeChat VoIP media WebSocket handshake failed (%s): %s", sess.call_id, exc)
                        should_check_orphan = True
                except Exception as exc:
                    if not sess.closing:
                        log.warning("WeChat VoIP media WebSocket ended (%s): %s", sess.call_id, exc)
                        should_check_orphan = True
                finally:
                    if sess.media_ws is not None:
                        sess.media_ws = None
                    self._close_session_shm(sess)

                if sess.closing or self._session is not sess:
                    break

                if not ws_not_found and should_check_orphan:
                    with contextlib.suppress(Exception):
                        snap = await self.core.wechat.calls_current()
                        active = snap.get("active_call")
                        if not isinstance(active, dict) or str(active.get("call_id") or "") != sess.call_id:
                            ws_not_found = True

                if ws_not_found:
                    await self._terminate_both_legs(
                        sess,
                        reason="remote_ended",
                        hangup_wx=False,
                        hangup_tg=True,
                    )
                    return

                await asyncio.sleep(0.15)
        finally:
            if video_task is not None:
                if not video_task.done():
                    video_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await video_task
            sess.dl_video_task = None
            if sess.media_ws is not None:
                sess.media_ws = None
            self._close_session_shm(sess)
            clear_fn = getattr(drv, "clear_buffers", None)
            if callable(clear_fn):
                with contextlib.suppress(Exception):
                    clear_fn()

    async def _prepare_call_leg(self, sess: BridgedCallSession, drv: TgP2PCallDriver) -> None:
        media_badge = "📹" if sess.media == "video" else "📞"
        label = f"微信·{sess.peer_name} {media_badge}"
        ensure_fn = getattr(drv, "ensure_started", None)
        if callable(ensure_fn):
            await asyncio.gather(
                self.sync_mutual_call_contacts(caller_label=label),
                ensure_fn(),
            )
        else:
            await self.sync_mutual_call_contacts(caller_label=label)

    async def _downgrade_tg_leg_to_voice(self, sess: BridgedCallSession) -> None:
        if sess.tg_state != "connected" or not sess.owner_id:
            return
        drv = self._driver
        downgrade_fn = getattr(drv, "downgrade_to_voice", None) if drv is not None else None
        if callable(downgrade_fn):
            with contextlib.suppress(Exception):
                await downgrade_fn(sess.owner_id)

    async def _bridge_inbound_worker(self, sess: BridgedCallSession) -> None:
        drv = self._get_or_create_driver()
        if drv is None or not sess.owner_id:
            return

        sess.tg_state = "ringing"
        await self._prepare_call_leg(sess, drv)

        outcome = await drv.connect_p2p(
            sess.owner_id,
            video=(sess.media == "video"),
            record_camera=sess.virtual_cam_ready,
            timeout=self.ring_timeout_sec,
            video_width=sess.video_width,
            video_height=sess.video_height,
            video_fps=sess.video_fps,
        )
        if sess.closing or self._session is not sess:
            await drv.leave(sess.owner_id)
            return

        if outcome == "connected":
            sess.tg_state = "connected"
            try:
                ans_res = await self.core.wechat.answer_call(sess.call_id)
            except Exception as exc:
                log.warning("Failed answering WeChat call %s: %s", sess.call_id, exc)
                await self._terminate_both_legs(
                    sess,
                    reason="wx_answer_failed",
                    hangup_wx=True,
                    hangup_tg=True,
                    custom_detail=f"⚠️ 接听微信通话窗口失败：{escape_html(str(exc))}",
                )
                return

            ans_call = ans_res.get("call") if isinstance(ans_res, dict) and isinstance(ans_res.get("call"), dict) else {}
            sess.wx_revision = max(sess.wx_revision, int(ans_call.get("revision") or 0))
            sess.wx_state = "connected"
            sess.connected_at = time.monotonic()
            if sess.connected_wall_ts is None:
                sess.connected_wall_ts = time.time()
            cam_note = ""
            if sess.media == "video" and not sess.virtual_cam_ready:
                cam_note = "ℹ️ 当前容器未挂载虚拟摄像头（支持双向语音 + 观看对方实时视频）"
            # Update Telegram card in the background so audio streaming connects immediately with zero first-word clipping
            self._schedule_card_update(sess, headline="🟢 通话中", detail=cam_note)
            await self._pump_wechat_media_ws(sess, drv)
            return

        sess.tg_state = "idle"
        if outcome == "declined":
            await self._terminate_both_legs(
                sess,
                reason="rejected",
                hangup_wx=True,
                hangup_tg=False,
                reject_wx=True,
            )
        elif outcome in {"busy", "timeout", "discarded"} and not sess.closing and self._session is sess:
            await self._send_or_update_card(
                sess,
                headline="🟡 来电未接起",
                detail="提示：若微信仍在响铃，可点击下方按钮重新呼叫你的 Telegram 接听。",
            )

    async def _bridge_outbound_worker(self, sess: BridgedCallSession) -> None:
        drv = self._get_or_create_driver()
        if drv is None or not sess.owner_id:
            return

        sess.tg_state = "ringing"
        await self._prepare_call_leg(sess, drv)

        outcome = await drv.connect_p2p(
            sess.owner_id,
            video=(sess.media == "video"),
            record_camera=sess.virtual_cam_ready,
            timeout=self.ring_timeout_sec,
            video_width=sess.video_width,
            video_height=sess.video_height,
            video_fps=sess.video_fps,
        )
        if sess.closing or self._session is not sess:
            await drv.leave(sess.owner_id)
            return

        if outcome != "connected":
            self._session = None
            sess.closing = True
            sess.ended_at_mono = time.monotonic()
            sess.ended_wall_ts = time.time()
            sess.ended_by_tg = True
            self._remember_recent_call(sess)
            reason_map = {
                "declined": "你已取消接听 Telegram 回拨，未向微信好友发起呼叫。",
                "busy": "你的 Telegram 当前正忙，未能建立通话。",
                "timeout": "Telegram 回拨超时未接听，已取消外呼。",
            }
            await self._send_or_update_card(
                sess,
                headline="⚪ 外呼已取消",
                detail=reason_map.get(outcome, "Telegram 通话未建立，已取消外呼。"),
                ended=True,
            )
            return

        sess.tg_state = "connected"
        self._schedule_card_update(
            sess,
            headline="🟡 正在拨打微信好友...",
            detail="已在微信端发起呼叫，请在电话中等待对方接听。",
        )

        try:
            res = await self.core.wechat.dial_call(sess.thread_id, media=sess.media)
        except Exception as exc:
            await drv.leave(sess.owner_id)
            self._session = None
            sess.closing = True
            await self._send_or_update_card(
                sess,
                headline="⚪ 发起通话失败",
                detail=f"⚠️ {escape_html(str(exc))}",
                ended=True,
            )
            return

        call_obj = res.get("call") if isinstance(res.get("call"), dict) else {}
        sess.call_id = str(call_obj.get("call_id") or sess.call_id)
        sess.wx_revision = max(sess.wx_revision, int(call_obj.get("revision") or 0))
        sess.wx_state = str(call_obj.get("state") or "dialing_out")
        sess.virtual_cam_ready = bool(call_obj.get("virtual_cam_ready", sess.virtual_cam_ready))
        qname, vw, vh, vfps = self._extract_video_spec(call_obj)
        sess.video_quality, sess.video_width, sess.video_height, sess.video_fps = qname, vw, vh, vfps
        if call_obj.get("peer_name"):
            sess.peer_name = str(call_obj["peer_name"])
        if sess.wx_state == "connected" and sess.connected_at is None:
            sess.connected_at = time.monotonic()
            if sess.connected_wall_ts is None:
                sess.connected_wall_ts = time.time()

        if (sess.pending_mute_sync or sess.muted) and sess.call_id and not sess.call_id.startswith("pending_"):
            try:
                mute_res = await self.core.wechat.mute_call(sess.muted, call_id=sess.call_id)
                mute_call_obj = (
                    mute_res.get("call")
                    if isinstance(mute_res, dict) and isinstance(mute_res.get("call"), dict)
                    else {}
                )
                sess.wx_revision = max(sess.wx_revision, int(mute_call_obj.get("revision") or 0))
            except Exception:
                log.debug("Failed syncing pre-dial mute state for %s", sess.call_id, exc_info=True)
            finally:
                sess.pending_mute_sync = False

        if (sess.pending_camera_sync or not sess.camera_enabled) and sess.call_id and not sess.call_id.startswith("pending_"):
            try:
                cam_res = await self.core.wechat.set_call_camera(sess.camera_enabled, call_id=sess.call_id)
                cam_call_obj = (
                    cam_res.get("call")
                    if isinstance(cam_res, dict) and isinstance(cam_res.get("call"), dict)
                    else {}
                )
                sess.wx_revision = max(sess.wx_revision, int(cam_call_obj.get("revision") or 0))
            except Exception:
                log.debug("Failed syncing pre-dial camera state for %s", sess.call_id, exc_info=True)
            finally:
                sess.pending_camera_sync = False

        self._schedule_card_update(
            sess,
            headline="🟢 通话中" if sess.wx_state == "connected" else "🟡 正在等待对方接听...",
        )
        await self._pump_wechat_media_ws(sess, drv)

    async def _terminate_both_legs(
        self,
        sess: BridgedCallSession,
        *,
        reason: str,
        hangup_wx: bool,
        hangup_tg: bool,
        reject_wx: bool = False,
        duration_sec: int | None = None,
        custom_detail: str = "",
    ) -> None:
        if sess.closing:
            return
        sess.closing = True
        sess.ended_at_mono = time.monotonic()
        sess.ended_wall_ts = time.time()
        sess.end_reason = reason
        if reason in {"rejected", "tg_hangup", "hangup"}:
            sess.ended_by_tg = True
        if sess.connected_at is not None:
            sess.was_connected = True
        if sess.call_id and not sess.call_id.startswith("pending_"):
            self._remember_ended_call_id(sess.call_id)
        if self._session is sess:
            self._session = None
        self._remember_recent_call(sess)

        ws = sess.media_ws
        sess.media_ws = None
        if ws is not None and not ws.closed:
            with contextlib.suppress(Exception):
                await ws.close()

        task = sess.worker_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

        self._close_session_shm(sess)

        if hangup_tg and self._driver is not None and sess.owner_id:
            with contextlib.suppress(Exception):
                await self._driver.leave(sess.owner_id)

        if hangup_wx and sess.call_id and not sess.call_id.startswith("pending_"):
            with contextlib.suppress(Exception):
                if reject_wx or sess.wx_state == "ringing_in":
                    await self.core.wechat.reject_call(sess.call_id)
                else:
                    await self.core.wechat.hangup_call(sess.call_id)

        elapsed = duration_sec
        if elapsed is None and sess.connected_at is not None:
            elapsed = max(0, int(round(time.monotonic() - sess.connected_at)))

        has_connected = sess.was_connected or bool(elapsed and elapsed > 0)
        if has_connected and reason in {"tg_hangup", "hangup", "remote_ended"}:
            headline = self._ended_connected_headline(sess)
        else:
            headline_map = {
                "rejected": "⚪ 已拒接",
                "cancelled": "⚪ 对方已取消" if sess.direction == "inbound" else "⚪ 已取消",
                "tg_hangup": "⚪ 通话已结束（已挂断）",
                "hangup": "⚪ 通话已结束（已挂断）",
                "remote_ended": "⚪ 通话已结束",
                "wx_answer_failed": "⚪ 接听失败",
            }
            headline = headline_map.get(reason, "⚪ 通话已结束")

        duration_line = ""
        if not custom_detail and elapsed and elapsed > 0:
            conn_ts = sess.connected_wall_ts
            if conn_ts is None and sess.ended_wall_ts is not None:
                conn_ts = sess.ended_wall_ts - elapsed
            duration_line = _format_call_duration_line(elapsed, connected_wall_ts=conn_ts)
        await self._send_or_update_card(
            sess,
            headline=headline,
            duration_line=duration_line,
            detail=custom_detail,
            ended=True,
        )

        if self._driver is not None:
            clear_fn = getattr(self._driver, "clear_buffers", None)
            if callable(clear_fn):
                with contextlib.suppress(Exception):
                    clear_fn()

    # --- SSE event handlers from wechatd -----------------------------------

    def _remember_ended_call_id(self, call_id: str) -> None:
        clean = (call_id or "").strip()
        if not clean:
            return
        self._ended_call_ids[clean] = time.monotonic()
        self._ended_call_ids.move_to_end(clean)
        while len(self._ended_call_ids) > 64:
            self._ended_call_ids.popitem(last=False)

    def _pop_stale_ringing_session_locked(self) -> BridgedCallSession | None:
        cur = self._session
        if (
            cur is not None
            and not cur.closing
            and cur.wx_state == "ringing_in"
            and cur.tg_state != "connected"
            and (time.monotonic() - cur.started_at) >= self._stale_ringing_sec
        ):
            self._session = None
            return cur
        return None

    async def _send_busy_call_notice(
        self,
        *,
        thread_id: str,
        peer_name: str,
        media: str,
        busy_peer_name: str,
    ) -> None:
        if self.core.bot is None:
            return
        chat_id, topic_id = self._resolve_fast_notify_target(thread_id)
        if not chat_id:
            return
        icon = "📹" if media == "video" else "📞"
        kind_label = "视频来电" if media == "video" else "语音来电"
        text = (
            f"{icon} 收到来自 <b>{escape_html(peer_name)}</b> 的微信单聊{kind_label}"
            f"（当前正与 <b>{escape_html(busy_peer_name)}</b> 通话占线中）"
        )
        send_kw: dict[str, Any] = {"parse_mode": "html", "silent": True}
        if topic_id > 0:
            send_kw["reply_to"] = topic_id
        if self.core.relay_ready and thread_id:
            cb = self.register_dial_callback(
                thread_id=thread_id,
                peer_name=peer_name,
                media=media,
                topic_id=topic_id,
            )
            btn_label = "📹 结束后回拨视频" if media == "video" else "📞 结束后回拨语音"
            send_kw["buttons"] = [[Button.inline(btn_label, cb)]]
        with contextlib.suppress(Exception):
            await self.core.bot.send_message(chat_id, text, **send_kw)

    async def on_call_offered(self, data: dict[str, Any], *, event_timestamp: int = 0) -> None:
        """Handle `call.offered` SSE event for an incoming 1-on-1 WeChat call."""
        if event_timestamp > 0 and (time.time() - event_timestamp) > 65:
            log.info("Ignoring stale replayed call.offered event (%ss old)", int(time.time() - event_timestamp))
            return

        thread_id = str(data.get("thread_id") or "").strip()
        if thread_id.endswith(("@chatroom", "@im.chatroom")) or thread_id.startswith("gh_"):
            return

        owner = int(self.core.store.owner or 0)
        if not owner:
            return

        call_id = str(data.get("call_id") or "").strip()
        if not call_id:
            return
        peer_name = str(data.get("peer_name") or thread_id or "微信好友").strip()
        media = "video" if str(data.get("media") or "") == "video" else "voice"
        vcam_ready = bool(data.get("virtual_cam_ready", False))
        qname, vw, vh, vfps = self._extract_video_spec(data)
        init_rev = int(data.get("revision") or 0)

        stale_sess: BridgedCallSession | None = None
        busy_peer: str | None = None
        sess: BridgedCallSession | None = None

        async with self._lock:
            if call_id in self._ended_call_ids:
                return
            stale_sess = self._pop_stale_ringing_session_locked()
            if self._session is not None and not self._session.closing:
                if self._session.call_id == call_id:
                    return
                busy_peer = self._session.peer_name or self._session.thread_id or "微信好友"
            else:
                chat_id, topic_id = self._resolve_fast_notify_target(thread_id)
                sess = BridgedCallSession(
                    call_id=call_id,
                    thread_id=thread_id,
                    peer_name=peer_name,
                    media=media,
                    direction="inbound",
                    wx_state="ringing_in",
                    virtual_cam_ready=vcam_ready,
                    video_quality=qname,
                    video_width=vw,
                    video_height=vh,
                    video_fps=vfps,
                    owner_id=owner,
                    card_chat_id=chat_id,
                    card_topic_id=topic_id,
                    wx_revision=init_rev,
                )
                self._session = sess
                if self.core.relay_ready:
                    sess.worker_task = asyncio.create_task(
                        self._bridge_inbound_worker(sess),
                        name=f"call-inbound-{call_id}",
                    )

        if stale_sess is not None:
            await self._terminate_both_legs(
                stale_sess,
                reason="cancelled",
                hangup_wx=False,
                hangup_tg=True,
            )

        if busy_peer is not None:
            await self._send_busy_call_notice(
                thread_id=thread_id,
                peer_name=peer_name,
                media=media,
                busy_peer_name=busy_peer,
            )
            return

        if sess is None or sess.closing:
            return

        if self.core.relay_ready:
            detail = "📲 正在通过辅助号呼叫你的 Telegram，直接接听原生电话即可通话！"
        elif not getattr(self.core, "relay_enabled", True):
            detail = "ℹ️ 已关闭 TG 小号接听（<code>CALL_RELAY_ENABLED=0</code>），请在手机微信接听或点击下方拒接。"
        else:
            detail = (
                "⚠️ 尚未授权辅助通话 TG 小号（私聊 Bot 发送 <code>/login relay</code> 配置后，"
                "微信来电将直接触发手机原生电话响铃）。"
            )
        await self._send_or_update_card(sess, headline="🟡 正在响铃", detail=detail)

    async def on_call_updated(self, data: dict[str, Any]) -> None:
        """Handle `call.updated` SSE event from `wechatd`."""
        call_id = str(data.get("call_id") or "").strip()
        should_update_card = False
        downgraded_to_voice = False
        peer_name_resolved = False
        cam_note = ""

        async with self._lock:
            sess = self._session
            if sess is None or sess.closing:
                return
            if call_id and not sess.call_id.startswith("pending_") and call_id != sess.call_id:
                return

            ev_rev = int(data.get("revision") or 0)
            if ev_rev > 0 and ev_rev < sess.wx_revision:
                return
            if ev_rev > sess.wx_revision:
                sess.wx_revision = ev_rev

            new_state = str(data.get("state") or sess.wx_state)
            sess.wx_state = new_state
            if not sess.thread_id and data.get("thread_id"):
                sess.thread_id = str(data["thread_id"]).strip()
            if not sess.pending_mute_sync and "muted" in data:
                sess.muted = bool(data["muted"])
            if not sess.pending_camera_sync and "camera_enabled" in data:
                sess.camera_enabled = bool(data["camera_enabled"])
            if data.get("peer_name") and str(data["peer_name"]) != sess.peer_name:
                sess.peer_name = str(data["peer_name"])
                peer_name_resolved = True
                should_update_card = True
            if data.get("media") in ("voice", "video"):
                new_media = str(data["media"])
                if sess.media == "video" and new_media == "voice":
                    downgraded_to_voice = True
                    should_update_card = True
                sess.media = new_media
            if data.get("video_width") and data.get("video_height"):
                qname, vw, vh, vfps = self._extract_video_spec(data)
                sess.video_quality, sess.video_width, sess.video_height, sess.video_fps = qname, vw, vh, vfps
            if new_state == "connected" and sess.connected_at is None:
                sess.connected_at = time.monotonic()
                if sess.connected_wall_ts is None:
                    sess.connected_wall_ts = time.time()

            if new_state == "connected":
                should_update_card = True
                if sess.media == "video" and not sess.virtual_cam_ready:
                    cam_note = "ℹ️ 当前容器未挂载虚拟摄像头（支持双向语音 + 观看对方实时视频）"

        if peer_name_resolved and not sess.closing:
            media_badge = "📹" if sess.media == "video" else "📞"
            with contextlib.suppress(Exception):
                await self.sync_mutual_call_contacts(caller_label=f"微信·{sess.peer_name} {media_badge}")
        if downgraded_to_voice and not sess.closing:
            await self._downgrade_tg_leg_to_voice(sess)
        if should_update_card and not sess.closing:
            headline = (
                "🟢 通话中"
                if sess.wx_state == "connected"
                else ("🟡 正在响铃" if sess.wx_state == "ringing_in" else "🟡 正在等待对方接听...")
            )
            await self._send_or_update_card(sess, headline=headline, detail=cam_note)

    async def on_call_ended(self, data: dict[str, Any]) -> None:
        """Handle `call.ended` SSE event from `wechatd`."""
        call_id = str(data.get("call_id") or "").strip()
        async with self._lock:
            if call_id:
                self._remember_ended_call_id(call_id)
            sess = self._session
            if sess is None or sess.closing:
                return
            if call_id and not sess.call_id.startswith("pending_") and call_id != sess.call_id:
                return

        reason = str(data.get("reason") or "remote_ended")
        dur_raw = data.get("duration_sec")
        dur_sec = int(dur_raw) if isinstance(dur_raw, (int, float)) else None
        await self._terminate_both_legs(
            sess,
            reason=reason,
            hangup_wx=False,
            hangup_tg=True,
            duration_sec=dur_sec,
        )

    # --- Outbound call initiation & slash/button controls ------------------

    async def start_outbound_call(
        self,
        *,
        thread_id: str,
        peer_name: str = "",
        media: str = "voice",
        notify_chat_id: int,
        notify_topic_id: int = 0,
        cmd_msg_id: int | None = None,
    ) -> dict[str, Any]:
        """Initiate a 1-on-1 outbound WeChat voice or video call from Telegram."""
        clean_tid = (thread_id or "").strip()
        if not clean_tid:
            return {"ok": False, "message": "⚠️ 未指定要呼叫的微信单聊好友。"}
        if clean_tid.endswith(("@chatroom", "@im.chatroom")):
            return {"ok": False, "message": "⚠️ 仅支持单聊好友音视频通话（不支持微信群通话）。"}
        if clean_tid.startswith("gh_") or clean_tid in {"weixin", "filehelper"}:
            return {"ok": False, "message": "⚠️ 公众号或系统账号不支持发起音视频通话。"}

        owner = int(self.core.store.owner or 0)
        if not owner:
            return {"ok": False, "message": "⚠️ 桥接尚未绑定主人账号。"}
        if not getattr(self.core, "relay_enabled", True):
            return {
                "ok": False,
                "message": (
                    "⚠️ <b>TG 小号音视频通话功能已关闭</b>（<code>CALL_RELAY_ENABLED=0</code>）\n"
                    "如需启用，请在 <code>.env</code> 中设置 <code>CALL_RELAY_ENABLED=1</code> 后重启 <code>tg-bridge</code>。"
                ),
            }
        if not self.core.relay_ready or (self._driver is None and self.core.relay is None):
            return {
                "ok": False,
                "message": (
                    "⚠️ <b>尚未登录辅助通话 Telegram 小号</b>\n"
                    "请私聊机器人发送 <code>/login relay</code>（数字键盘）或 <code>/login relay qr</code>（扫码）"
                    "授权一个独立的辅助 TG 小号，即可接打原生单聊语音/视频电话。"
                ),
            }

        norm_media = "video" if (media or "").strip().lower() == "video" else "voice"
        virtual_cam = False
        remote_quality = self.video_profile.name
        remote_auto_orient = self.auto_orientation
        with contextlib.suppress(Exception):
            snap = await self.core.wechat.calls_current()
            if snap.get("active_call"):
                return {"ok": False, "message": "⚠️ 微信端当前已有正在进行的通话，请先发送 <code>/hangup</code> 挂断。"}
            virtual_cam = bool(snap.get("virtual_cam_ready", False))
            if snap.get("video_quality"):
                remote_quality = resolve_voip_video_profile(str(snap["video_quality"])).name
            if "auto_orientation" in snap:
                remote_auto_orient = bool(snap["auto_orientation"])

        prof = resolve_voip_video_profile(remote_quality)
        init_vw, init_vh = (
            (prof.short_side, prof.long_side)
            if remote_auto_orient
            else (prof.long_side, prof.short_side)
        )

        stale_sess: BridgedCallSession | None = None
        async with self._lock:
            stale_sess = self._pop_stale_ringing_session_locked()
            if self._session is not None and not self._session.closing:
                return {"ok": False, "message": "⚠️ 当前已有正在进行的单聊通话，请先挂断。"}

            resolved_name = peer_name or self.core.contact_display_name(clean_tid) or clean_tid
            sess = BridgedCallSession(
                call_id=f"pending_{int(time.time() * 1000)}",
                thread_id=clean_tid,
                peer_name=resolved_name,
                media=norm_media,
                direction="outbound",
                wx_state="dialing_out",
                virtual_cam_ready=virtual_cam,
                video_quality=prof.name,
                video_width=init_vw,
                video_height=init_vh,
                video_fps=prof.fps,
                owner_id=owner,
                card_chat_id=int(notify_chat_id),
                card_topic_id=int(notify_topic_id or 0),
                cmd_msg_id=int(cmd_msg_id) if (cmd_msg_id is not None and int(cmd_msg_id) > 0) else None,
            )
            self._session = sess
            sess.worker_task = asyncio.create_task(
                self._bridge_outbound_worker(sess),
                name=f"call-outbound-{clean_tid}",
            )

        if stale_sess is not None:
            await self._terminate_both_legs(
                stale_sess,
                reason="cancelled",
                hangup_wx=False,
                hangup_tg=True,
            )

        await self._send_or_update_card(
            sess,
            headline="🟡 正在呼叫你的 Telegram...",
            detail="📲 请先接听辅助号打来的 Telegram 原生电话，接通后将立即为你拨打微信好友。",
        )
        return {"ok": True, "call_id": sess.call_id}

    async def hangup_active_call(self) -> tuple[bool, str]:
        """Hang up any active or ringing 1-on-1 call (from `/hangup`)."""
        sess = self._session
        if sess is None:
            # Best-effort cleanup on wechatd in case state was out of sync
            with contextlib.suppress(Exception):
                snap = await self.core.wechat.calls_current()
                if snap.get("active_call"):
                    await self.core.wechat.hangup_call()
                    return True, "📴 已挂断微信端单聊通话。"
            return False, "当前没有正在进行的单聊通话。"

        await self._terminate_both_legs(
            sess,
            reason="hangup",
            hangup_wx=True,
            hangup_tg=True,
        )
        return True, f"📴 已挂断与 <b>{escape_html(sess.peer_name)}</b> 的单聊通话。"

    async def handle_callback(
        self,
        callback_data: str | bytes,
        *,
        sender_id: int | None,
        chat_id: int,
        msg_id: int,
    ) -> dict[str, Any]:
        """Handle `wxcall:<action>:<call_id>` inline button presses."""
        _ = (chat_id, msg_id)
        raw = callback_data.decode("utf-8", errors="ignore") if isinstance(callback_data, bytes) else str(callback_data)
        if not raw.startswith(CALL_CALLBACK_PREFIX):
            return {"toast": "", "alert": False}

        owner = self.core.store.owner
        if owner is None or sender_id is None or int(sender_id) != int(owner):
            return {"toast": "⛔ 仅主人可控制通话", "alert": True}

        rest = raw[len(CALL_CALLBACK_PREFIX) :]
        action, _, call_id = rest.partition(":")
        action = action.strip().lower()
        call_id = call_id.strip()

        if action in {"cb", "dial"}:
            dial_tid = ""
            dial_name = ""
            dial_media = "voice"
            dial_topic = 0
            if action == "cb":
                saved = self._dial_tokens.get(call_id)
                if saved is None:
                    dial_tid = self.core.resolve_thread_for_tg(chat_id, 0) or ""
                else:
                    dial_tid, dial_name, dial_media, dial_topic = saved
            else:
                m_part, _, tid_part = call_id.partition(":")
                dial_media = "video" if m_part.strip().lower() == "video" else "voice"
                dial_tid = tid_part.strip()
            if not dial_tid:
                return {"toast": "⚠️ 回拨链接已过期，请直接发送 /call", "alert": True}
            dial_res = await self.start_outbound_call(
                thread_id=dial_tid,
                peer_name=dial_name or self.core.contact_display_name(dial_tid),
                media=dial_media,
                notify_chat_id=chat_id,
                notify_topic_id=dial_topic,
            )
            if not dial_res.get("ok"):
                return {"toast": str(dial_res.get("message") or "无法发起通话")[:180], "alert": True}
            return {"toast": "📲 正在呼叫你的 Telegram...", "alert": False}

        sess = self._session
        if sess is None or (call_id and sess.call_id != call_id):
            if action in {"reject", "hangup"} and call_id and not call_id.startswith("pending_"):
                with contextlib.suppress(WeChatdError, Exception):
                    await self.core.wechat.hangup_call(call_id)
            return {"toast": "该通话已结束", "alert": False}

        if action == "reject":
            await self._terminate_both_legs(
                sess,
                reason="rejected",
                hangup_wx=True,
                hangup_tg=True,
                reject_wx=True,
            )
            return {"toast": "❌ 已拒接微信来电", "alert": False}

        if action == "hangup":
            await self._terminate_both_legs(
                sess,
                reason="hangup",
                hangup_wx=True,
                hangup_tg=True,
            )
            return {"toast": "📴 已挂断通话", "alert": False}

        if action in {"mute", "unmute"}:
            target_mute = action == "mute"
            sess.muted = target_mute
            if sess.call_id.startswith("pending_"):
                sess.pending_mute_sync = True
            else:
                sess.pending_mute_sync = True
                try:
                    mute_res = await self.core.wechat.mute_call(target_mute, call_id=sess.call_id)
                    mute_call_obj = (
                        mute_res.get("call")
                        if isinstance(mute_res, dict) and isinstance(mute_res.get("call"), dict)
                        else {}
                    )
                    sess.wx_revision = max(sess.wx_revision, int(mute_call_obj.get("revision") or 0))
                except Exception:
                    log.debug("Failed toggling mute on wechatd for %s", sess.call_id, exc_info=True)
                finally:
                    sess.pending_mute_sync = False
            await self._send_or_update_card(
                sess,
                headline="🟢 通话中" if sess.wx_state == "connected" else "🟡 正在等待对方接听...",
            )
            return {"toast": "🔇 已静音麦克风" if target_mute else "🔊 已取消静音", "alert": False}

        if action in {"camoff", "camon"}:
            if sess.media != "video":
                return {"toast": "当前为语音通话", "alert": False}
            target_cam = action == "camon"
            sess.camera_enabled = target_cam
            if sess.call_id.startswith("pending_"):
                sess.pending_camera_sync = True
            else:
                sess.pending_camera_sync = True
                try:
                    cam_res = await self.core.wechat.set_call_camera(target_cam, call_id=sess.call_id)
                    cam_obj = (
                        cam_res.get("call")
                        if isinstance(cam_res, dict) and isinstance(cam_res.get("call"), dict)
                        else {}
                    )
                    sess.wx_revision = max(sess.wx_revision, int(cam_obj.get("revision") or 0))
                except Exception:
                    log.debug("Failed toggling camera on wechatd for %s", sess.call_id, exc_info=True)
                finally:
                    sess.pending_camera_sync = False
            await self._send_or_update_card(
                sess,
                headline="🟢 通话中" if sess.wx_state == "connected" else "🟡 正在等待对方接听...",
            )
            return {"toast": "📷 已开启己方画面" if target_cam else "📷 已关闭己方画面", "alert": False}

        if action == "to_voice":
            if sess.media != "video":
                return {"toast": "当前已是语音通话", "alert": False}
            if not sess.call_id.startswith("pending_"):
                try:
                    sw_res = await self.core.wechat.switch_call_to_voice(sess.call_id)
                    sw_obj = (
                        sw_res.get("call")
                        if isinstance(sw_res, dict) and isinstance(sw_res.get("call"), dict)
                        else {}
                    )
                    sess.wx_revision = max(sess.wx_revision, int(sw_obj.get("revision") or 0))
                except Exception as exc:
                    return {"toast": f"⚠️ 切换语音失败：{str(exc)[:120]}", "alert": True}
            sess.media = "voice"
            sess.camera_enabled = False
            await self._downgrade_tg_leg_to_voice(sess)
            await self._send_or_update_card(
                sess,
                headline="🟢 通话中" if sess.wx_state == "connected" else "🟡 正在等待对方接听...",
            )
            return {"toast": "📞 已切换为语音通话", "alert": False}

        if action == "ring":
            if not getattr(self.core, "relay_enabled", True):
                return {"toast": "已关闭 TG 小号接听（CALL_RELAY_ENABLED=0）", "alert": True}
            if not self.core.relay_ready:
                return {"toast": "请先私聊 Bot 发送 /login relay 登录辅助号", "alert": True}
            if sess.worker_task is None or sess.worker_task.done():
                sess.worker_task = asyncio.create_task(
                    self._bridge_inbound_worker(sess),
                    name=f"call-inbound-retry-{sess.call_id}",
                )
                return {"toast": "📲 正在重新呼叫你的 Telegram...", "alert": False}
            return {"toast": "正在呼叫中，请在 Telegram 接听", "alert": False}

        return {"toast": "", "alert": False}

    async def stop(self) -> None:
        sess = self._session
        if sess is not None:
            await self._terminate_both_legs(
                sess,
                reason="hangup",
                hangup_wx=False,
                hangup_tg=True,
            )
        for task in list(self._card_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._card_tasks.clear()
        old_relay = self._raw_call_handler_relay
        self._raw_call_handler_relay = None
        if old_relay is not None and hasattr(old_relay, "remove_event_handler"):
            with contextlib.suppress(Exception):
                old_relay.remove_event_handler(self._on_raw_phone_call_update)
        if self._driver is not None:
            await self._driver.close()
