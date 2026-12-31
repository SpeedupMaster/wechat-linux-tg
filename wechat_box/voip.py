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
import stat
import struct
import sys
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

# Shared-memory video frame ring layout (protocol v2 with seqlock + consumer progress,
# backward-compatible with v1 legacy 8-byte pointer peers):
# 8 slots x (16-byte seqlock header + 1382400-byte 720p I420 max payload) + 16-byte control block:
# - slots [0, 1, 2, 3] for downlink (wechat-box -> tg-bridge)
# - slots [4, 5, 6, 7] for uplink (tg-bridge -> wechat-box)
# - control block at offset (total_slots * slot_size): (dl_consumed_seq: u64, ul_consumed_seq: u64)
VOIP_SHM_PROTOCOL_VERSION = 2
VOIP_SHM_PTR_STRUCT = struct.Struct("!II")  # v1 legacy: (offset_bytes, frame_bytes) = 8 bytes
VOIP_SHM_PTR_V2_STRUCT = struct.Struct("!IIQ")  # v2 seqlock: (offset_bytes, frame_bytes, seq) = 16 bytes
_VALID_SHM_PTR_SIZES = (VOIP_SHM_PTR_STRUCT.size, VOIP_SHM_PTR_V2_STRUCT.size)
VOIP_SHM_SLOT_HDR_STRUCT = struct.Struct("!QHHI")  # (seqlock, width, height, frame_len) = 16 bytes
VOIP_SHM_SLOT_HDR_SIZE = VOIP_SHM_SLOT_HDR_STRUCT.size  # 16 bytes
VOIP_SHM_SEQLOCK_STRUCT = struct.Struct("!Q")  # 8-byte seqlock counter
VOIP_SHM_CTRL_STRUCT = struct.Struct("!QQ")  # (dl_consumed_seq, ul_consumed_seq) = 16 bytes
VOIP_SHM_CTRL_SIZE = VOIP_SHM_CTRL_STRUCT.size  # 16 bytes
# 1080p (1920x1080 = 3,110,400 B) covers mobile 4:3 (1280x960 = 1,843,200 B) & 1080p camera frames natively
VOIP_SHM_MAX_FRAME_BYTES = (1920 * 1080 * 3) // 2  # 3110400 bytes (1080p I420 max)
VOIP_SHM_SLOT_SIZE = VOIP_SHM_SLOT_HDR_SIZE + VOIP_SHM_MAX_FRAME_BYTES  # 3110416 bytes
VOIP_SHM_DL_SLOTS: tuple[int, ...] = (0, 1, 2, 3)
VOIP_SHM_UL_SLOTS: tuple[int, ...] = (4, 5, 6, 7)
VOIP_SHM_TOTAL_SLOTS = len(VOIP_SHM_DL_SLOTS) + len(VOIP_SHM_UL_SLOTS)  # 8
VOIP_SHM_STALL_RECOVERY_SEC = 1.0

# 10 ms PCM16LE @ 48 kHz mono = 480 samples = 960 bytes (matches WebRTC/NTgCalls 10 ms frame quantum);
# downlink reads 20 ms (1920 bytes = 2 x 10 ms) per WebSocket packet to halve cross-process IPC churn.
VOIP_AUDIO_SAMPLE_RATE = 48000
VOIP_AUDIO_CHANNELS = 1
VOIP_AUDIO_FRAME_SAMPLES = VOIP_AUDIO_SAMPLE_RATE // 100
VOIP_AUDIO_FRAME_BYTES = VOIP_AUDIO_FRAME_SAMPLES * VOIP_AUDIO_CHANNELS * 2  # 960 bytes (10 ms)
VOIP_AUDIO_CHUNK_BYTES = VOIP_AUDIO_FRAME_BYTES * 2  # 1920 bytes (20 ms)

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


_UPLINK_FIT_MODES = ("auto", "crop", "pad")


def normalize_voip_uplink_fit(fit: str | None) -> str:
    """Normalize uplink virtual-camera aspect-fit mode to `'auto'` (default), `'crop'` or `'pad'`.

    `auto` crops when the TG frame and the virtual camera share orientation (small side bands only)
    and pads when they differ (TG phone turned sideways) so the whole picture stays visible.
    """
    key = str(fit or "").strip().lower()
    return key if key in _UPLINK_FIT_MODES else "auto"


def normalize_voip_uplink_orientation(orientation: str | None) -> str:
    """Normalize the virtual camera orientation to `'portrait'` (default, mobile peers) or `'landscape'`."""
    return "landscape" if str(orientation or "").strip().lower() == "landscape" else "portrait"


def resolve_voip_uplink_dimensions(
    quality: str | VoipVideoProfile | None = "360p",
    orientation: str | None = "portrait",
) -> tuple[int, int]:
    """Virtual camera output size: 9:16 portrait for phone peers, or the legacy landscape webcam size."""
    profile = resolve_voip_video_profile(quality)
    if normalize_voip_uplink_orientation(orientation) == "portrait":
        w, h = profile.short_side, profile.long_side
    else:
        w, h = profile.uplink_width, profile.uplink_height
    return (w - (w % 2), h - (h % 2))


def make_i420_placeholder(width: int, height: int, *, luma: int = 16) -> bytes:
    """Build a valid I420 (yuv420p) solid placeholder frame (studio-black Y=16, neutral UV=128)."""
    w = max(2, int(width) - (int(width) % 2))
    h = max(2, int(height) - (int(height) % 2))
    y_size = w * h
    uv_size = y_size // 2
    y_val = max(0, min(255, int(luma)))
    return bytes([y_val]) * y_size + b"\x80" * uv_size


def resolve_voip_video_dimensions(
    grab_width: int,
    grab_height: int,
    *,
    quality: str | VoipVideoProfile | None = "360p",
    auto_orientation: bool = True,
) -> tuple[int, int]:
    """Choose even `(out_width, out_height)` (>=64) fitting within both the profile and grab region."""
    profile = resolve_voip_video_profile(quality)
    gw = int(grab_width)
    gh = int(grab_height)
    if auto_orientation and gh > gw:
        w, h = profile.short_side, profile.long_side
    else:
        w, h = profile.long_side, profile.short_side

    if gw > 0 and gh > 0:
        max_w = max(64, gw - (gw % 2))
        max_h = max(64, gh - (gh % 2))
        if w > max_w or h > max_h:
            scale = min(max_w / w, max_h / h)
            w = int(round(w * scale))
            h = int(round(h * scale))
        w = min(max_w, max(64, w - (w % 2)))
        h = min(max_h, max(64, h - (h % 2)))
    else:
        w = max(64, w - (w % 2))
        h = max(64, h - (h % 2))

    # Enforce even dimensions required by I420 (yuv420p) 4:2:0 chroma subsampling
    return (w - (w % 2), h - (h % 2))


def _build_downlink_video_vf(
    in_w: int,
    in_h: int,
    out_w: int,
    out_h: int,
    *,
    fit: str = "pad",
) -> str:
    """Build minimal FFmpeg `-vf` filtergraph for downlink x11grab scaling (empty string if no-op)."""
    if in_w == out_w and in_h == out_h:
        return ""
    if in_w * out_h == in_h * out_w:
        return f"scale={out_w}:{out_h}:flags=fast_bilinear"
    mode = normalize_voip_uplink_fit(fit)
    if mode == "auto":
        mode = "crop" if (in_h > in_w) == (out_h > out_w) else "pad"
    if mode == "crop":
        return (
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase:flags=fast_bilinear,"
            f"crop={out_w}:{out_h}"
        )
    return (
        f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=fast_bilinear,"
        f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2"
    )


def resolve_effective_vnc_geometry(
    vnc_geometry: str,
    video_quality: str | VoipVideoProfile | None = "360p",
    *,
    auto_orientation: bool = True,
) -> str:
    """Expand default `1280x800` Xtigervnc height on `480p`/`720p` portrait so 9:16 mobile windows fit natively."""
    clean = (vnc_geometry or "1280x800").strip().lower()
    if clean != "1280x800" or not auto_orientation:
        return vnc_geometry or "1280x800"
    prof = resolve_voip_video_profile(video_quality)
    if prof.long_side <= 800:
        return "1280x800"
    target_h = prof.long_side + 42
    target_h += target_h % 2
    return f"1280x{target_h}"


def detect_i420_letterbox_crop(
    i420: bytes | bytearray | memoryview,
    width: int,
    height: int,
) -> tuple[int, int, int, int] | None:
    """Detect symmetric flat dark letterbox/pillarbox bars when a remote mobile peer rotates orientation.

    Returns even-aligned `(x, y, w, h)` of the active inner video when symmetric bars flip orientation
    (e.g. `16:9` landscape inside a `9:16` portrait WeChat window, or `9:16` portrait inside a `4:3`/`16:10`
    landscape window), or `None` when the frame fills its current orientation or is blank/all-dark.
    """
    expected_len = (width * height * 3) // 2
    if width < 128 or height < 128 or len(i420) != expected_len:
        return None

    mv = memoryview(i420)
    y_plane = mv[: width * height]

    x_start = max(4, int(width * 0.08))
    x_end = max(x_start + 1, int(width * 0.92))
    x_step = max(1, (x_end - x_start) // 16)
    xs = tuple(range(x_start, x_end, x_step))

    y_start = max(4, int(height * 0.08))
    y_end = max(y_start + 1, int(height * 0.92))
    y_step = max(1, (y_end - y_start) // 16)
    ys = tuple(range(y_start, y_end, y_step))

    def _is_dark_flat_row(ry: int) -> bool:
        base = ry * width
        lo = 255
        hi = 0
        for rx in xs:
            val = y_plane[base + rx]
            if val > 38:
                return False
            if val < lo:
                lo = val
            if val > hi:
                hi = val
        return (hi - lo) <= 4

    def _is_dark_flat_col(cx: int) -> bool:
        lo = 255
        hi = 0
        for ry in ys:
            val = y_plane[ry * width + cx]
            if val > 38:
                return False
            if val < lo:
                lo = val
            if val > hi:
                hi = val
        return (hi - lo) <= 4

    if height > width:
        # Portrait window: check for top + bottom symmetric letterbox bars around a landscape inner video
        max_scan = (height // 2) - 32
        top_bar = 0
        for ry in range(0, max_scan, 2):
            if _is_dark_flat_row(ry):
                top_bar = ry + 2
            else:
                break
        min_bar = int(height * 0.16)
        if top_bar < min_bar:
            return None
        bot_bar = 0
        for ry in range(height - 1, height - 1 - max_scan, -2):
            if _is_dark_flat_row(ry):
                bot_bar = (height - 1 - ry) + 2
            else:
                break
        if bot_bar < min_bar or abs(top_bar - bot_bar) > max(16, int(height * 0.08)):
            return None
        top_bar -= top_bar % 2
        bot_bar -= bot_bar % 2
        act_h = (height - top_bar - bot_bar) - ((height - top_bar - bot_bar) % 2)
        if act_h < 64 or width <= int(act_h * 1.15):
            return None
        # Confirm active center strip contains real non-dark video (not an all-black placeholder)
        lo_c, hi_c = 255, 0
        mid_step = max(2, act_h // 8)
        for ry in range(top_bar + 4, top_bar + act_h - 4, mid_step):
            base = ry * width
            for rx in xs:
                v = y_plane[base + rx]
                if v < lo_c:
                    lo_c = v
                if v > hi_c:
                    hi_c = v
        if hi_c < 48 and (hi_c - lo_c) < 16:
            return None
        return (0, top_bar, width, act_h)

    # Landscape window: check for left + right symmetric pillarbox bars around a portrait inner video
    max_scan_x = (width // 2) - 32
    left_bar = 0
    for cx in range(0, max_scan_x, 2):
        if _is_dark_flat_col(cx):
            left_bar = cx + 2
        else:
            break
    min_bar_x = int(width * 0.16)
    if left_bar < min_bar_x:
        return None
    right_bar = 0
    for cx in range(width - 1, width - 1 - max_scan_x, -2):
        if _is_dark_flat_col(cx):
            right_bar = (width - 1 - cx) + 2
        else:
            break
    if right_bar < min_bar_x or abs(left_bar - right_bar) > max(16, int(width * 0.08)):
        return None
    left_bar -= left_bar % 2
    right_bar -= right_bar % 2
    act_w = (width - left_bar - right_bar) - ((width - left_bar - right_bar) % 2)
    if act_w < 64 or height <= int(act_w * 1.15):
        return None
    lo_c, hi_c = 255, 0
    col_step = max(2, act_w // 8)
    for cx in range(left_bar + 4, left_bar + act_w - 4, col_step):
        for ry in ys:
            v = y_plane[ry * width + cx]
            if v < lo_c:
                lo_c = v
            if v > hi_c:
                hi_c = v
    if hi_c < 48 and (hi_c - lo_c) < 16:
        return None
    return (left_bar, 0, act_w, height)


def crop_i420_planar(
    i420: bytes | bytearray | memoryview,
    width: int,
    height: int,
    cx: int,
    cy: int,
    cw: int,
    ch: int,
) -> bytes:
    """Crop an even-aligned `(cx, cy, cw, ch)` sub-rectangle from a planar I420 frame."""
    if cx == 0 and cy == 0 and cw == width and ch == height:
        return i420 if isinstance(i420, bytes) else bytes(i420)
    mv = memoryview(i420)
    y_len = width * height
    uv_w, uv_h = width // 2, height // 2
    uv_len = uv_w * uv_h
    u_off = y_len
    v_off = y_len + uv_len

    # Fast zero-loop contiguous slice path for full-width vertical letterbox crop (portrait -> landscape)
    if cx == 0 and cw == width:
        y_slice = mv[cy * width : (cy + ch) * width]
        ucy = cy // 2
        uch = ch // 2
        u_slice = mv[u_off + ucy * uv_w : u_off + (ucy + uch) * uv_w]
        v_slice = mv[v_off + ucy * uv_w : v_off + (ucy + uch) * uv_w]
        return b"".join((y_slice, u_slice, v_slice))

    from PIL import Image

    ucx, ucy = cx // 2, cy // 2
    ucw, uch = cw // 2, ch // 2
    y_img = Image.frombuffer("L", (width, height), mv[:y_len], "raw", "L", 0, 1)
    u_img = Image.frombuffer("L", (uv_w, uv_h), mv[u_off:v_off], "raw", "L", 0, 1)
    v_img = Image.frombuffer("L", (uv_w, uv_h), mv[v_off:], "raw", "L", 0, 1)
    return b"".join(
        (
            y_img.crop((cx, cy, cx + cw, cy + ch)).tobytes(),
            u_img.crop((ucx, ucy, ucx + ucw, ucy + uch)).tobytes(),
            v_img.crop((ucx, ucy, ucx + ucw, ucy + uch)).tobytes(),
        )
    )


def _build_uplink_video_vf(
    in_w: int,
    in_h: int,
    rotation: int,
    out_w: int,
    out_h: int,
    *,
    fit: str = "auto",
) -> str:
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
        mode = normalize_voip_uplink_fit(fit)
        if mode == "auto":
            mode = "crop" if (eff_h > eff_w) == (out_h > out_w) else "pad"
        if eff_w * out_h == eff_h * out_w:
            filters.append(f"scale={out_w}:{out_h}:flags=fast_bilinear")
        elif mode == "pad":
            filters.append(
                f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease:flags=fast_bilinear"
            )
            filters.append(f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2")
        else:
            filters.append(
                f"scale={out_w}:{out_h}:force_original_aspect_ratio=increase:flags=fast_bilinear"
            )
            filters.append(f"crop={out_w}:{out_h}")

    return ",".join(filters)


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
        # 1. Mark slot write-in-progress (odd seqlock) before mutating metadata or payload
        VOIP_SHM_SEQLOCK_STRUCT.pack_into(mm, offset, odd_seq)
        # 2. Write metadata + payload
        VOIP_SHM_SLOT_HDR_STRUCT.pack_into(mm, offset, odd_seq, width, height, frame_len)
        mm[data_off:end_off] = payload
        # 3. Publish completed frame (even seqlock)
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
        if param1 <= 0 or param2 <= 0 or payload_len not in _VALID_SHM_PTR_SIZES:
            raise ValueError(
                f"Invalid SHM video pointer payload length {payload_len} "
                f"for {param1}x{param2} (expected one of {_VALID_SHM_PTR_SIZES})"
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


def unpack_voip_frame_view(data: bytes | bytearray | memoryview) -> tuple[int, int, int, int, memoryview]:
    """Zero-copy unpack of an 8-byte binary media frame returning a `memoryview` payload slice."""
    mv = memoryview(data)
    if len(mv) < VOIP_HEADER_SIZE:
        raise ValueError(f"Truncated VoIP media frame ({len(mv)} < {VOIP_HEADER_SIZE} bytes)")
    magic, kind, param1, param2, rotation = _FRAME_HDR.unpack_from(mv, 0)
    if magic != VOIP_FRAME_MAGIC:
        raise ValueError(f"Invalid VoIP frame magic: 0x{magic:02x}")
    _validate_voip_frame_payload(kind, param1, param2, len(mv) - VOIP_HEADER_SIZE)
    return kind, param1, param2, rotation, mv[VOIP_HEADER_SIZE:]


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

    kind, param1, param2, rotation, payload_mv = unpack_voip_frame_view(data)
    return kind, param1, param2, rotation, bytes(payload_mv)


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


def resolve_voip_shm_dir(sock_path: Path | str | None) -> Path | None:
    """Prefer a dedicated RAM `tmpfs` directory (`<sock_dir>/shm`) when mounted, else `<sock_dir>`."""
    if sock_path is None:
        return None
    parent = Path(sock_path).parent
    shm_sub = parent / "shm"
    with contextlib.suppress(OSError):
        if shm_sub.is_dir() and os.access(shm_sub, os.W_OK):
            return shm_sub
    return parent


# Linux 64-bit (`x86_64` / `aarch64`) V4L2 output ABI constants (`<linux/videodev2.h>`)
V4L2_BUF_TYPE_VIDEO_OUTPUT = 2
V4L2_PIX_FMT_YUV420 = 0x32315559  # v4l2_fourcc('Y', 'U', '1', '2') == planar I420 (yuv420p)
V4L2_FIELD_NONE = 1
V4L2_FORMAT_SIZE_LP64 = 208  # 4B type + 4B LP64 pointer-union pad + 200B union fmt
VIDIOC_S_FMT_LP64 = 0xC0D05605  # _IOWR('V', 5, struct v4l2_format)


def pack_v4l2_yuv420_format(width: int, height: int) -> bytearray:
    """Pack a 64-bit Linux `struct v4l2_format` configuring `YU12` (I420) output on `v4l2loopback`."""
    w = max(2, int(width) - (int(width) % 2))
    h = max(2, int(height) - (int(height) % 2))
    sizeimage = (w * h * 3) // 2
    buf = bytearray(V4L2_FORMAT_SIZE_LP64)
    struct.pack_into("<I", buf, 0, V4L2_BUF_TYPE_VIDEO_OUTPUT)
    struct.pack_into("<IIIIII", buf, 8, w, h, V4L2_PIX_FMT_YUV420, V4L2_FIELD_NONE, w, sizeimage)
    return buf


def open_v4l2_direct_writer(
    device: str,
    width: int,
    height: int,
    *,
    open_fn: Callable[[str, int], int] | None = None,
    fstat_fn: Callable[[int], Any] | None = None,
    ioctl_fn: Callable[..., Any] | None = None,
    close_fn: Callable[[int], Any] | None = None,
) -> int | None:
    """Open a Linux V4L2 loopback char device and configure `YU12` (`yuv420p`) output directly via `ioctl`.

    Eliminates spawning a dedicated `_writer_proc` `ffmpeg` process and lets `v4l2loopback` stamp
    monotonic kernel wallclock timestamps on every `write()`. Returns `None` on non-Linux hosts,
    non-char-device paths, or drivers altering format so callers seamlessly fall back to FFmpeg.
    """
    dev = (device or "").strip()
    if not dev:
        return None
    if ioctl_fn is None:
        if sys.platform != "linux" or struct.calcsize("P") != 8:
            return None
        try:
            import fcntl
        except ImportError:
            return None
        eff_ioctl: Callable[..., Any] = fcntl.ioctl
    else:
        eff_ioctl = ioctl_fn

    eff_open = open_fn or os.open
    eff_fstat = fstat_fn or os.fstat
    eff_close = close_fn or os.close
    flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0)

    fd: int | None = None
    try:
        fd = int(eff_open(dev, flags))
        st = eff_fstat(fd)
        if not stat.S_ISCHR(int(st.st_mode)):
            eff_close(fd)
            return None
        w = max(2, int(width) - (int(width) % 2))
        h = max(2, int(height) - (int(height) % 2))
        fmt_buf = pack_v4l2_yuv420_format(w, h)
        eff_ioctl(fd, VIDIOC_S_FMT_LP64, fmt_buf, True)
        ret_w, ret_h, ret_pixfmt = struct.unpack_from("<III", fmt_buf, 8)
        if (ret_w, ret_h, ret_pixfmt) != (w, h, V4L2_PIX_FMT_YUV420):
            eff_close(fd)
            return None
        return fd
    except Exception:
        if fd is not None:
            with contextlib.suppress(Exception):
                eff_close(fd)
        return None


class VirtualCamFeeder:
    """Persistent V4L2 loopback producer with direct kernel `ioctl`/`write` fast-path and replaceable scaler.

    Decouples the long-lived V4L2 output sink from variable Telegram camera geometry:
    - Direct V4L2 char-device writer (`VIDIOC_S_FMT` + `os.write`), automatically falling back to a
      persistent wallclock-timestamped `ffmpeg -use_wallclock_as_timestamps 1 ... -f v4l2 <dev>` writer.
    - Replaceable scaler (`ffmpeg -f rawvideo -s in_w x in_h -i pipe:0 -vf ... -f rawvideo pipe:1`):
      only spawned when `(in_w, in_h, rotation) != (W, H, 0)` and replaced independently on
      rotation or resolution changes without interrupting the V4L2 sink.
    - Placeholder frames: pushed at low `placeholder_fps` (default 4 fps) before real frames
      arrive and automatically resumed when no real frame arrives for `stale_timeout_sec` (1.0 s).
    """

    def __init__(
        self,
        *,
        device: str,
        width: int,
        height: int,
        fps: int = 15,
        fit: str = "auto",
        display: str = ":1",
        placeholder_fps: float = 4.0,
        stale_timeout_sec: float = 1.0,
        scaler_timeout_sec: float = 2.0,
        direct_v4l2_opener: Callable[[], int | None] | None = None,
        direct_v4l2_writer: Callable[[int, bytes | memoryview], int] | None = None,
        direct_v4l2_closer: Callable[[int], Any] | None = None,
    ) -> None:
        self.device = (device or "").strip()
        self.width = max(64, int(width) - (int(width) % 2))
        self.height = max(64, int(height) - (int(height) % 2))
        self.fps = max(1, int(fps))
        self.fit = normalize_voip_uplink_fit(fit)
        self.display = display
        self.placeholder_fps = max(0.5, float(placeholder_fps))
        self.stale_timeout_sec = max(0.05, float(stale_timeout_sec))
        self.scaler_timeout_sec = max(0.2, float(scaler_timeout_sec))

        self._out_frame_bytes = (self.width * self.height * 3) // 2
        self._placeholder_frame = make_i420_placeholder(self.width, self.height)

        self._direct_opener = direct_v4l2_opener
        self._direct_writer = direct_v4l2_writer or os.write
        self._direct_closer = direct_v4l2_closer or os.close
        self._direct_fd: int | None = None
        self._direct_disabled = False

        self._running = False
        self._task: asyncio.Task[None] | None = None
        self._writer_proc: asyncio.subprocess.Process | None = None
        self._scaler_proc: asyncio.subprocess.Process | None = None
        self._scaler_spec: tuple[int, int, int] | None = None
        self._frame_queue: asyncio.Queue[tuple[int, int, int, bytes] | None] = asyncio.Queue(maxsize=2)
        self._last_real_frame_at: float | None = None

        self.placeholder_frames_written = 0
        self.real_frames_written = 0

    @property
    def is_running(self) -> bool:
        return self._running and self._task is not None and not self._task.done()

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

    def _close_direct_v4l2(self) -> None:
        fd = self._direct_fd
        self._direct_fd = None
        if fd is not None:
            with contextlib.suppress(Exception):
                self._direct_closer(fd)

    def _write_direct_v4l2_sync(self, fd: int, frame_bytes: bytes) -> None:
        mv = memoryview(frame_bytes)
        total = len(mv)
        written = 0
        while written < total:
            n = int(self._direct_writer(fd, mv[written:] if written else frame_bytes))
            if n <= 0:
                raise OSError("Short/zero write to V4L2 device")
            written += n

    async def _ensure_writer(self, exe: str) -> asyncio.subprocess.Process:
        if self._writer_proc is not None and self._writer_proc.returncode is None:
            return self._writer_proc
        cmd: list[str] = [
            exe,
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-fflags",
            "nobuffer",
            "-use_wallclock_as_timestamps",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "yuv420p",
            "-s",
            f"{self.width}x{self.height}",
            "-r",
            str(self.fps),
            "-i",
            "pipe:0",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "v4l2",
            self.device,
        ]
        self._writer_proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=self._base_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        return self._writer_proc

    async def _write_to_writer(self, exe: str | None, frame_bytes: bytes) -> bool:
        if not self._direct_disabled:
            if self._direct_fd is None:
                opener = self._direct_opener or (
                    lambda: open_v4l2_direct_writer(self.device, self.width, self.height)
                )
                fd = await asyncio.to_thread(opener)
                if fd is not None:
                    self._direct_fd = fd
                else:
                    self._direct_disabled = True
            if self._direct_fd is not None:
                try:
                    await asyncio.to_thread(self._write_direct_v4l2_sync, self._direct_fd, frame_bytes)
                    return True
                except OSError:
                    self._close_direct_v4l2()
                    self._direct_disabled = True

        if not exe:
            return False
        try:
            proc = await self._ensure_writer(exe)
            if proc.stdin is None:
                return False
            proc.stdin.write(frame_bytes)
            await proc.stdin.drain()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            await self._terminate_proc(self._writer_proc)
            self._writer_proc = None
            return False

    async def _ensure_scaler(
        self,
        exe: str,
        in_w: int,
        in_h: int,
        rotation: int,
        vf: str,
    ) -> asyncio.subprocess.Process:
        spec = (in_w, in_h, rotation)
        if self._scaler_proc is not None and self._scaler_proc.returncode is None and self._scaler_spec == spec:
            return self._scaler_proc
        await self._terminate_proc(self._scaler_proc)
        cmd: list[str] = [
            exe,
            "-loglevel",
            "error",
            "-threads",
            "1",
            "-filter_threads",
            "1",
            "-sws_flags",
            "fast_bilinear",
            "-fflags",
            "nobuffer",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "yuv420p",
            "-s",
            f"{in_w}x{in_h}",
            "-i",
            "pipe:0",
            "-vf",
            vf,
            "-pix_fmt",
            "yuv420p",
            "-flush_packets",
            "1",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
        self._scaler_proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=self._base_env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=max(262144, self._out_frame_bytes * 2),
        )
        self._scaler_spec = spec
        return self._scaler_proc

    async def _drain_and_read_scaled(self, proc: asyncio.subprocess.Process) -> bytes:
        assert proc.stdin is not None and proc.stdout is not None
        _, out_bytes = await asyncio.gather(
            proc.stdin.drain(),
            proc.stdout.readexactly(self._out_frame_bytes),
        )
        return out_bytes

    async def _scale_frame(
        self,
        exe: str | None,
        in_w: int,
        in_h: int,
        rotation: int,
        i420_bytes: bytes,
    ) -> bytes | None:
        vf = _build_uplink_video_vf(in_w, in_h, rotation, self.width, self.height, fit=self.fit)
        if not vf:
            if self._scaler_proc is not None:
                await self._terminate_proc(self._scaler_proc)
                self._scaler_proc = None
                self._scaler_spec = None
            return i420_bytes if len(i420_bytes) == self._out_frame_bytes else None

        if not exe:
            return None
        try:
            proc = await self._ensure_scaler(exe, in_w, in_h, rotation, vf)
            if proc.stdin is None or proc.stdout is None:
                return None
            proc.stdin.write(i420_bytes)
            return await asyncio.wait_for(
                self._drain_and_read_scaled(proc),
                timeout=self.scaler_timeout_sec,
            )
        except (BrokenPipeError, ConnectionResetError, asyncio.IncompleteReadError, TimeoutError, OSError):
            await self._terminate_proc(self._scaler_proc)
            self._scaler_proc = None
            self._scaler_spec = None
            return None

    async def _loop(self) -> None:
        exe = shutil.which("ffmpeg")
        if not self.device or (exe is None and self._direct_opener is None and sys.platform != "linux"):
            logger.debug("VirtualCamFeeder unavailable (ffmpeg=%s, device=%r)", exe is not None, self.device)
            self._running = False
            return

        placeholder_interval = 1.0 / self.placeholder_fps
        try:
            # Immediately push one placeholder frame so v4l2loopback advertises a live producer
            if await self._write_to_writer(exe, self._placeholder_frame):
                self.placeholder_frames_written += 1
            elif exe is None and self._direct_disabled:
                self._running = False
                return

            while self._running:
                now = time.monotonic()
                if self._last_real_frame_at is None:
                    wait_sec = placeholder_interval
                else:
                    elapsed = now - self._last_real_frame_at
                    if elapsed >= self.stale_timeout_sec:
                        self._last_real_frame_at = None
                        wait_sec = placeholder_interval
                    else:
                        wait_sec = max(0.01, self.stale_timeout_sec - elapsed)

                try:
                    item = await asyncio.wait_for(self._frame_queue.get(), timeout=wait_sec)
                except TimeoutError:
                    if not self._running:
                        break
                    if self._last_real_frame_at is not None:
                        self._last_real_frame_at = None
                    if await self._write_to_writer(exe, self._placeholder_frame):
                        self.placeholder_frames_written += 1
                    else:
                        await asyncio.sleep(min(0.5, placeholder_interval))
                    continue

                if item is None:
                    break

                in_w, in_h, rotation, i420_bytes = item
                expected_in = (in_w * in_h * 3) // 2
                if in_w <= 0 or in_h <= 0 or len(i420_bytes) != expected_in:
                    continue

                out_frame = await self._scale_frame(exe, in_w, in_h, rotation, i420_bytes)
                if out_frame is None or len(out_frame) != self._out_frame_bytes:
                    continue

                if await self._write_to_writer(exe, out_frame):
                    self._last_real_frame_at = time.monotonic()
                    self.real_frames_written += 1
                else:
                    await asyncio.sleep(min(0.5, placeholder_interval))
        except asyncio.CancelledError:
            pass
        finally:
            self._running = False
            await self._terminate_proc(self._scaler_proc)
            self._scaler_proc = None
            self._scaler_spec = None
            await self._terminate_proc(self._writer_proc)
            self._writer_proc = None
            self._close_direct_v4l2()

    async def start(self) -> None:
        if self.is_running or not self.device:
            return
        while not self._frame_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._frame_queue.get_nowait()
        self._last_real_frame_at = None
        self._direct_disabled = False
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="voip-vcam-feeder")

    async def push_frame(
        self,
        width: int,
        height: int,
        rotation: int,
        i420_bytes: bytes,
    ) -> None:
        if not self._running or not i420_bytes:
            return
        if self._frame_queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._frame_queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._frame_queue.put_nowait((width, height, rotation, i420_bytes))

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            with contextlib.suppress(asyncio.QueueFull):
                self._frame_queue.put_nowait(None)
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._terminate_proc(self._scaler_proc)
        self._scaler_proc = None
        self._scaler_spec = None
        await self._terminate_proc(self._writer_proc)
        self._writer_proc = None
        self._close_direct_v4l2()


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
        downlink_fit: str = "auto",
        uplink_fit: str = "auto",
        uplink_orientation: str = "portrait",
        vcam_feeder: VirtualCamFeeder | None = None,
        letterbox_check_every: int = 0,
    ) -> None:
        self.display = display
        self.screen_size = parse_geometry_wh(screen_geometry)
        self.mic_feed_sink = mic_feed_sink
        self.output_sink = output_sink
        self._v4l2_device_fn = v4l2_device_fn or (lambda: "")
        self.video_profile = resolve_voip_video_profile(video_quality)
        self.auto_orientation = bool(auto_orientation)
        self.downlink_fit = normalize_voip_uplink_fit(downlink_fit)
        self.uplink_fit = normalize_voip_uplink_fit(uplink_fit)
        self.uplink_orientation = normalize_voip_uplink_orientation(uplink_orientation)
        self._letterbox_check_every = max(0, int(letterbox_check_every))

        self._audio_tx_proc: asyncio.subprocess.Process | None = None
        self._audio_tx_queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=12)
        self._audio_tx_task: asyncio.Task[None] | None = None

        self._external_vcam_feeder: VirtualCamFeeder | None = vcam_feeder
        self._owned_vcam_feeder: VirtualCamFeeder | None = None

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
        while not self._closed:
            proc = await asyncio.create_subprocess_exec(
                exe,
                "--record",
                f"--device={monitor_src}",
                "--format=s16le",
                f"--rate={VOIP_AUDIO_SAMPLE_RATE}",
                f"--channels={VOIP_AUDIO_CHANNELS}",
                "--raw",
                "--latency-msec=20",
                "--process-time-msec=10",
                env=self._base_env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            self._rx_procs.add(proc)
            try:
                assert proc.stdout is not None
                while not self._closed:
                    chunk = await proc.stdout.readexactly(VOIP_AUDIO_CHUNK_BYTES)
                    yield chunk
            except asyncio.IncompleteReadError as exc:
                partial = exc.partial
                if partial and (len(partial) % VOIP_AUDIO_FRAME_BYTES) == 0 and not self._closed:
                    yield partial
                if self._closed:
                    return
            except asyncio.CancelledError:
                return
            finally:
                self._rx_procs.discard(proc)
                await self._terminate_proc(proc)

            if not self._closed:
                await asyncio.sleep(0.15)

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
                        "--process-time-msec=10",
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
            # Trim stale jitter backlog down to ~40 ms so uplink latency snaps back immediately
            while self._audio_tx_queue.qsize() > 4:
                with contextlib.suppress(asyncio.QueueEmpty):
                    dropped = self._audio_tx_queue.get_nowait()
                    if dropped is None:
                        with contextlib.suppress(asyncio.QueueFull):
                            self._audio_tx_queue.put_nowait(None)
                        return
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
        lb_every = self._letterbox_check_every if self._letterbox_check_every > 0 else check_every

        while not self._closed:
            raw_bounds = bounds_fn()
            if int(raw_bounds[2]) < 64 or int(raw_bounds[3]) < 64:
                # Outbound/pending call before VoIP window maps: emit clean placeholder instead of root chat desktop!
                sw, sh = self.screen_size
                tw, th = (
                    (min(sw, self.video_profile.short_side), min(sh, self.video_profile.long_side))
                    if self.auto_orientation
                    else (min(sw, self.video_profile.long_side), min(sh, self.video_profile.short_side))
                )
                ph_w, ph_h = resolve_voip_video_dimensions(
                    tw,
                    th,
                    quality=self.video_profile,
                    auto_orientation=self.auto_orientation,
                )
                yield (ph_w, ph_h, make_i420_placeholder(ph_w, ph_h))
                if self._closed:
                    return
                await asyncio.sleep(0.08)
                continue

            gx, gy, gw, gh = clamp_x11_grab_region(raw_bounds, screen_size=self.screen_size)
            out_w, out_h = resolve_voip_video_dimensions(
                gw,
                gh,
                quality=self.video_profile,
                auto_orientation=self.auto_orientation,
            )
            frame_bytes = (out_w * out_h * 3) // 2
            vf = _build_downlink_video_vf(gw, gh, out_w, out_h, fit=self.downlink_fit)
            cmd: list[str] = [
                exe,
                "-loglevel",
                "error",
                "-nostdin",
                "-threads",
                "1",
                "-filter_threads",
                "1",
                "-sws_flags",
                "fast_bilinear",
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
            active_crop: tuple[int, int, int, int] | None = None
            pending_crop: tuple[int, int, int, int] | None = None
            pending_hits = 0
            clear_hits = 0
            try:
                assert proc.stdout is not None
                while not self._closed:
                    frame = await proc.stdout.readexactly(frame_bytes)
                    frames_in_epoch += 1

                    if self.auto_orientation and (frames_in_epoch == 1 or frames_in_epoch % lb_every == 0):
                        cand = detect_i420_letterbox_crop(frame, out_w, out_h)
                        if cand is not None:
                            clear_hits = 0
                            if active_crop is not None and all(
                                abs(cand[i] - active_crop[i]) <= 8 for i in range(4)
                            ):
                                pass
                            else:
                                if pending_crop is not None and all(
                                    abs(cand[i] - pending_crop[i]) <= 8 for i in range(4)
                                ):
                                    pending_hits += 1
                                else:
                                    pending_crop = cand
                                    pending_hits = 1
                                if pending_hits >= 2:
                                    active_crop = cand
                        else:
                            pending_crop = None
                            pending_hits = 0
                            if active_crop is not None:
                                clear_hits += 1
                                if clear_hits >= 2:
                                    active_crop = None

                    if active_crop is not None:
                        cx, cy, cw, ch = active_crop
                        yield (cw, ch, crop_i420_planar(frame, out_w, out_h, cx, cy, cw, ch))
                    else:
                        yield (out_w, out_h, frame)

                    if frames_in_epoch % check_every == 0:
                        next_raw = bounds_fn()
                        if int(next_raw[2]) < 64 or int(next_raw[3]) < 64:
                            continue
                        nx, ny, nw, nh = clamp_x11_grab_region(next_raw, screen_size=self.screen_size)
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

    async def write_uplink_video(
        self,
        width: int,
        height: int,
        rotation: int,
        i420_bytes: bytes,
    ) -> None:
        if self._closed or not i420_bytes:
            return
        feeder = self._external_vcam_feeder
        if feeder is None:
            dev = (self._v4l2_device_fn() or "").strip()
            if not dev:
                return
            if self._owned_vcam_feeder is None or not self._owned_vcam_feeder.is_running:
                ul_w, ul_h = resolve_voip_uplink_dimensions(self.video_profile, self.uplink_orientation)
                self._owned_vcam_feeder = VirtualCamFeeder(
                    device=dev,
                    width=ul_w,
                    height=ul_h,
                    fps=self.video_profile.fps,
                    fit=self.uplink_fit,
                    display=self.display,
                )
                await self._owned_vcam_feeder.start()
            feeder = self._owned_vcam_feeder
        await feeder.push_frame(width, height, rotation, i420_bytes)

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

        if self._owned_vcam_feeder is not None:
            await self._owned_vcam_feeder.stop()
            self._owned_vcam_feeder = None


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
    camera_enabled: bool = True
    duration_text: str = ""
    window_bounds: tuple[int, int, int, int] = (0, 0, 1280, 800)
    content_bounds: tuple[int, int, int, int] = (0, 0, 0, 0)
    window_configured: bool = False
    revision: int = 1
    started_at: float = field(default_factory=time.monotonic)
    connected_at: float | None = None
    dial_grace_until: float = 0.0
    idle_misses: int = 0

    @property
    def effective_grab_bounds(self) -> tuple[int, int, int, int]:
        if self.content_bounds[2] >= 64 and self.content_bounds[3] >= 64:
            return self.content_bounds
        return self.window_bounds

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
        eb = self.effective_grab_bounds
        sw, sh = max(128, int(screen_size[0])), max(128, int(screen_size[1]))
        unmapped = eb[2] < 64 or eb[3] < 64
        ringing_banner = self.state == "ringing_in" and (eb[3] < 260 or (eb[2] * eb[3]) < 120_000)
        if unmapped or ringing_banner:
            tw, th = (
                (min(sw, prof.short_side), min(sh, prof.long_side))
                if auto_orientation
                else (min(sw, prof.long_side), min(sh, prof.short_side))
            )
            vw, vh = resolve_voip_video_dimensions(
                tw,
                th,
                quality=prof,
                auto_orientation=auto_orientation,
            )
        else:
            _, _, gw, gh = clamp_x11_grab_region(eb, screen_size=screen_size)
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
            "camera_enabled": self.camera_enabled,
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
        vcam_feeder_factory: Callable[[], VirtualCamFeeder] | None = None,
        poll_interval: float = 0.4,
        idle_miss_threshold: int = 3,
        dial_grace_sec: float = 6.0,
        video_quality: str | VoipVideoProfile = "360p",
        auto_orientation: bool = True,
        uplink_fit: str = "auto",
        uplink_orientation: str = "portrait",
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
        self._uplink_fit = normalize_voip_uplink_fit(uplink_fit)
        self._uplink_orientation = normalize_voip_uplink_orientation(uplink_orientation)
        self._shm_dir: Path | None = Path(shm_dir) if shm_dir is not None else None
        self._media_backend_factory = media_backend_factory or self._default_media_backend
        self._vcam_feeder_factory = vcam_feeder_factory

        self._current: VoipCall | None = None
        bind_mgr = getattr(self._ui_queue, "set_voip_manager", None)
        if callable(bind_mgr):
            bind_mgr(self)
        self._active_ws: web.WebSocketResponse | None = None
        self._vcam_feeder: VirtualCamFeeder | None = None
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
    def uplink_fit(self) -> str:
        return self._uplink_fit

    @property
    def uplink_orientation(self) -> str:
        return self._uplink_orientation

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

    def _default_vcam_feeder(self) -> VirtualCamFeeder:
        sup = self._supervisor
        cfg = getattr(sup, "config", None)
        display = str(getattr(cfg, "display", ":1") or ":1")
        dev = str(getattr(sup, "resolved_v4l2_device", "") or "").strip()
        ul_w, ul_h = resolve_voip_uplink_dimensions(self._video_profile, self._uplink_orientation)
        return VirtualCamFeeder(
            device=dev,
            width=ul_w,
            height=ul_h,
            fps=self._video_profile.fps,
            fit=self._uplink_fit,
            display=display,
        )

    async def _ensure_vcam_feeder(self) -> VirtualCamFeeder | None:
        if not self.virtual_cam_ready:
            return None
        if self._vcam_feeder is not None and self._vcam_feeder.is_running:
            return self._vcam_feeder
        factory = self._vcam_feeder_factory or self._default_vcam_feeder
        feeder = factory()
        if not feeder.device:
            return None
        await feeder.start()
        self._vcam_feeder = feeder
        return feeder

    async def _stop_vcam_feeder(self) -> None:
        feeder = self._vcam_feeder
        self._vcam_feeder = None
        if feeder is not None:
            await feeder.stop()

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
            uplink_fit=self._uplink_fit,
            uplink_orientation=self._uplink_orientation,
            vcam_feeder=self._vcam_feeder,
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

    def get_active_window_bounds(self) -> tuple[int, int, int, int] | None:
        """Return the live X11 `(x, y, w, h)` bounds of an active VoIP window if mapped (`>=64x64`)."""
        call = self._current
        if call is None:
            return None
        wb = call.window_bounds
        if wb[2] < 64 or wb[3] < 64:
            return None
        return wb

    def notify_window_relocated(self, new_bounds: tuple[int, int, int, int]) -> None:
        """Immediately synchronize `window_bounds` & `content_bounds` when X11 docks/slides the VoIP window."""
        call = self._current
        if call is None or len(new_bounds) < 4 or new_bounds[2] < 64 or new_bounds[3] < 64:
            return
        nx, ny, nw, nh = int(new_bounds[0]), int(new_bounds[1]), int(new_bounds[2]), int(new_bounds[3])
        ox, oy, ow, oh = call.window_bounds
        cb = call.content_bounds
        if cb[2] == ow and cb[3] > 0 and nw == ow and nh == oh:
            top_crop = max(0, cb[1] - oy)
            call.content_bounds = (nx, ny + top_crop, nw, max(64, nh - top_crop))
        else:
            call.content_bounds = (nx, ny, nw, nh)
        call.window_bounds = (nx, ny, nw, nh)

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
            "uplink_fit": self._uplink_fit,
            "uplink_orientation": self._uplink_orientation,
            "uplink_width": resolve_voip_uplink_dimensions(self._video_profile, self._uplink_orientation)[0],
            "uplink_height": resolve_voip_uplink_dimensions(self._video_profile, self._uplink_orientation)[1],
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
        await self._stop_vcam_feeder()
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
                    content_bounds=snap.content_bounds,
                )
                x11_in = getattr(self._ui_queue, "_x11", None)
                raise_fn = getattr(x11_in, "raise_voip_window", None)
                if callable(raise_fn):
                    with contextlib.suppress(Exception):
                        raised_geom = await raise_fn(snap.window_bounds)
                        if (
                            isinstance(raised_geom, tuple)
                            and len(raised_geom) == 4
                            and raised_geom[2] >= 64
                            and raised_geom[3] >= 64
                        ):
                            call.window_bounds = raised_geom
                            if call.content_bounds == snap.window_bounds:
                                call.content_bounds = raised_geom
                self._current = call
                if call.media == "video":
                    await self._ensure_vcam_feeder()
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
            prev_eb = call.effective_grab_bounds
            prev_portrait = prev_eb[3] > prev_eb[2]
            call.window_bounds = snap.window_bounds
            call.content_bounds = snap.content_bounds
            new_eb = call.effective_grab_bounds
            new_portrait = new_eb[3] > new_eb[2]
            changed = False
            if snap.peer_name and (
                not call.peer_name
                or call.peer_name == call.thread_id
                or call.peer_name == "微信好友"
            ):
                if call.peer_name != snap.peer_name:
                    call.peer_name = snap.peer_name
                    changed = True
            if not call.thread_id and call.peer_name and call.peer_name != "微信好友":
                resolved_tid, is_grp = self._resolve_peer_thread_id(call.peer_name)
                if is_grp:
                    await self._finish_call("group_ignored")
                    return
                if resolved_tid:
                    call.thread_id = resolved_tid
                    changed = True

            if snap.state == "connected" and call.state != "connected":
                call.state = "connected"
                if call.connected_at is None:
                    call.connected_at = now
                changed = True
            if (
                call.state in {"connected", "dialing_out"}
                and snap.state != "ringing_in"
                and not call.window_configured
                and call.window_bounds[2] >= 64
                and call.window_bounds[3] >= 64
            ):
                call.window_configured = True
                x11 = getattr(self._ui_queue, "_x11", None)
                cfg_win_fn = getattr(x11, "configure_voip_window", None)
                if callable(cfg_win_fn):
                    sw, sh = self._screen_size
                    bx, _by, bw, bh = call.window_bounds
                    is_max = bw >= (sw - 24) and bh >= (sh - 24)
                    if call.media == "video":
                        tw, th = (
                            (min(sw, self._video_profile.short_side), min(sh, self._video_profile.long_side))
                            if self._auto_orientation
                            else (min(sw, self._video_profile.long_side), min(sh, self._video_profile.short_side))
                        )
                        is_accidentally_maximized = self._auto_orientation and sw > sh and is_max
                        is_undersized = bw < (tw - 16) or bh < (th - 16)
                        need_resize = is_accidentally_maximized or is_undersized
                        req_w = tw if need_resize else bw
                        req_h = th if need_resize else bh
                    else:
                        need_resize = is_max
                        req_w = min(sw, 360) if need_resize else bw
                        req_h = min(sh, 560) if need_resize else bh

                    not_docked_right = (sw - req_w) >= 64 and bx < max(8, sw - req_w - 32)
                    if need_resize or not_docked_right:
                        with contextlib.suppress(Exception):
                            resized = await cfg_win_fn(call.window_bounds, req_w, req_h)
                            if (
                                isinstance(resized, tuple)
                                and len(resized) == 4
                                and resized[2] >= 64
                                and resized[3] >= 64
                            ):
                                self.notify_window_relocated(resized)
                                if need_resize:
                                    call.content_bounds = resized
                                new_portrait = resized[3] > resized[2]
                                changed = True
            if snap.media != call.media and call.state == "connected":
                # E.g. video call switched down to voice-only mid-call
                call.media = snap.media
                changed = True
                if call.media == "video":
                    await self._ensure_vcam_feeder()
                else:
                    await self._stop_vcam_feeder()
            if call.media == "video" and self._auto_orientation and new_portrait != prev_portrait:
                changed = True
            if snap.duration_text and snap.duration_text != call.duration_text:
                call.duration_text = snap.duration_text

            if changed:
                call.revision += 1
                self._emit("call.updated", self._call_dict(call))

    def _next_poll_interval(self) -> float:
        if self._current is not None and self._current.idle_misses > 0:
            return min(self._poll_interval, 0.18)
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
        await self._stop_vcam_feeder()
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

            if norm_media == "video":
                await self._ensure_vcam_feeder()
            try:
                res = await self._ui_queue.dial_voip_call(thread_id, media=norm_media)
            except Exception:
                await self._stop_vcam_feeder()
                raise
            now = time.monotonic()
            win_state = str(res.get("window_state") or "idle")
            init_state = "connected" if win_state == "connected" else "dialing_out"
            raw_bounds = res.get("window_bounds") if win_state != "idle" else [0, 0, 0, 0]
            if not isinstance(raw_bounds, (list, tuple)) or len(raw_bounds) < 4:
                raw_bounds = [0, 0, 0, 0]
            bounds = (int(raw_bounds[0]), int(raw_bounds[1]), int(raw_bounds[2]), int(raw_bounds[3]))
            raw_content = res.get("content_bounds") if win_state != "idle" else [0, 0, 0, 0]
            if not isinstance(raw_content, (list, tuple)) or len(raw_content) < 4:
                raw_content = [0, 0, 0, 0]
            c_bounds = (int(raw_content[0]), int(raw_content[1]), int(raw_content[2]), int(raw_content[3]))

            call = VoipCall(
                call_id=f"wxcall_{secrets.token_hex(6)}",
                thread_id=str(res["thread_id"]),
                peer_name=str(res.get("peer_name") or thread_id),
                media=norm_media,
                direction="outbound",
                state=init_state,
                window_bounds=bounds,
                content_bounds=c_bounds,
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
            if call.media == "video":
                await self._ensure_vcam_feeder()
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

    async def set_camera(self, enabled: bool, *, call_id: str | None = None) -> dict[str, Any]:
        """Enable or disable uplink camera streaming for the active 1-on-1 video call."""
        async with self._op_lock:
            call = self._require_matching_call(call_id)
            target_enabled = bool(enabled)
            if call.camera_enabled != target_enabled:
                call.camera_enabled = target_enabled
                call.revision += 1
                self._emit("call.updated", self._call_dict(call))
            return {"ok": True, "call": self._call_dict(call)}

    async def switch_to_voice(self, call_id: str | None = None) -> dict[str, Any]:
        """Downgrade an active 1-on-1 video call to voice-only by clicking WeChat's '切到语音' button."""
        async with self._op_lock:
            call = self._require_matching_call(call_id)
            if call.media == "video":
                await self._ui_queue.click_voip_control("switch_voice")
                await self._stop_vcam_feeder()
                call.media = "voice"
                call.camera_enabled = False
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
        shm_ctrl_offset = VOIP_SHM_SLOT_SIZE * VOIP_SHM_TOTAL_SLOTS
        shm_total_size = shm_ctrl_offset + VOIP_SHM_CTRL_SIZE
        dl_shm_active = False
        dl_shm_version = 1
        ul_consumed_seq = 0
        dl_slots = VOIP_SHM_DL_SLOTS
        ul_slots_set = frozenset(VOIP_SHM_UL_SLOTS)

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
            dl_shm_stall_since: float | None = None
            prev_frame: bytes | None = None
            prev_dims: tuple[int, int] | None = None
            skipped_run = 0
            keepalive_every = max(1, int(self._video_profile.fps))
            last_sent_at = 0.0
            keepalive_sec = 0.85
            try:
                async for width, height, i420 in backend.iter_downlink_video(
                    lambda: call.effective_grab_bounds
                ):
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

                    max_shm_payload = (
                        VOIP_SHM_MAX_FRAME_BYTES
                        if dl_shm_version >= VOIP_SHM_PROTOCOL_VERSION
                        else VOIP_SHM_SLOT_SIZE
                    )
                    use_shm = dl_shm_active and shm_mm is not None and len(i420) <= max_shm_payload
                    if use_shm and shm_mm is not None and dl_shm_version >= VOIP_SHM_PROTOCOL_VERSION:
                        dl_consumed = read_shm_consumed_seq(shm_mm, shm_ctrl_offset)
                        in_flight = (dl_shm_seq - dl_consumed) if dl_shm_seq >= dl_consumed else 0
                        if in_flight >= len(dl_slots):
                            if dl_shm_stall_since is None:
                                dl_shm_stall_since = now
                                continue
                            if (now - dl_shm_stall_since) < VOIP_SHM_STALL_RECOVERY_SEC:
                                # Backpressure: all downlink SHM slots still hold unconsumed frames
                                continue
                            # Stall fallback: overwrite oldest slot safely (seqlock protects reader)
                            dl_shm_stall_since = now
                        else:
                            dl_shm_stall_since = None
                    else:
                        transport = request.transport
                        max_buf = 65536 if use_shm else max(VOIP_VIDEO_FRAME_BYTES * 2, len(i420) * 2)
                        if transport is not None and transport.get_write_buffer_size() > max_buf:
                            # Drop video frame on local socket backpressure so audio stays zero-lag
                            continue

                    prev_frame = i420
                    prev_dims = (width, height)
                    skipped_run = 0
                    last_sent_at = now

                    if use_shm and shm_mm is not None:
                        next_seq = dl_shm_seq + 1
                        slot_idx = dl_slots[(next_seq - 1) % len(dl_slots)]
                        offset = slot_idx * VOIP_SHM_SLOT_SIZE
                        frame_len = len(i420)
                        if dl_shm_version >= VOIP_SHM_PROTOCOL_VERSION:
                            if write_shm_slot_v2(
                                shm_mm,
                                offset,
                                VOIP_SHM_SLOT_SIZE,
                                seq=next_seq,
                                width=width,
                                height=height,
                                payload=i420,
                            ):
                                dl_shm_seq = next_seq
                                ptr_bytes = VOIP_SHM_PTR_V2_STRUCT.pack(offset, frame_len, next_seq)
                                frame = pack_voip_frame(VOIP_KIND_VIDEO_SHM, width, height, ptr_bytes)
                            else:
                                frame = pack_voip_frame(VOIP_KIND_VIDEO, width, height, i420)
                        else:
                            dl_shm_seq = next_seq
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
                    "dl_slots": list(VOIP_SHM_DL_SLOTS),
                    "ul_slots": list(VOIP_SHM_UL_SLOTS),
                    "version": VOIP_SHM_PROTOCOL_VERSION,
                    "header_size": VOIP_SHM_SLOT_HDR_SIZE,
                    "ctrl_offset": shm_ctrl_offset,
                    "ctrl_size": VOIP_SHM_CTRL_SIZE,
                }
            await ws.send_json(ready_payload)

            audio_task = asyncio.create_task(_pump_downlink_audio(), name=f"voip-dl-audio-{call.call_id}")
            video_task = asyncio.create_task(_pump_downlink_video(), name=f"voip-dl-video-{call.call_id}")

            async for msg in ws:
                if self._current is not call:
                    break
                if msg.type == WSMsgType.BINARY:
                    try:
                        kind, p1, p2, rot, payload_mv = unpack_voip_frame_view(msg.data)
                    except ValueError:
                        continue
                    if kind == VOIP_KIND_AUDIO:
                        if not call.muted:
                            await backend.write_uplink_audio(bytes(payload_mv))
                    elif kind == VOIP_KIND_VIDEO and call.media == "video" and call.camera_enabled:
                        await backend.write_uplink_video(p1, p2, rot, bytes(payload_mv))
                    elif kind == VOIP_KIND_VIDEO_SHM and shm_mm is not None:
                        if len(payload_mv) == VOIP_SHM_PTR_V2_STRUCT.size:
                            offset, frame_len, ptr_seq = VOIP_SHM_PTR_V2_STRUCT.unpack_from(payload_mv, 0)
                            i420_bytes = (
                                read_shm_slot_v2(
                                    shm_mm,
                                    offset,
                                    VOIP_SHM_SLOT_SIZE,
                                    expected_seq=ptr_seq,
                                    width=p1,
                                    height=p2,
                                    frame_len=frame_len,
                                    allowed_slots=ul_slots_set,
                                )
                                if (call.media == "video" and call.camera_enabled)
                                else None
                            )
                            slot_valid = (
                                ptr_seq > 0
                                and (offset % VOIP_SHM_SLOT_SIZE) == 0
                                and (offset // VOIP_SHM_SLOT_SIZE) in ul_slots_set
                            )
                            if slot_valid and ptr_seq > ul_consumed_seq:
                                ul_consumed_seq = ptr_seq
                                write_shm_consumed_seq(shm_mm, shm_ctrl_offset + 8, ul_consumed_seq)
                            if i420_bytes is not None:
                                await backend.write_uplink_video(p1, p2, rot, i420_bytes)
                        elif (
                            len(payload_mv) == VOIP_SHM_PTR_STRUCT.size
                            and call.media == "video"
                            and call.camera_enabled
                        ):
                            offset, frame_len = VOIP_SHM_PTR_STRUCT.unpack_from(payload_mv, 0)
                            expected_len = (p1 * p2 * 3) // 2
                            if (
                                expected_len > 0
                                and frame_len == expected_len
                                and frame_len <= VOIP_SHM_SLOT_SIZE
                                and offset + frame_len <= shm_ctrl_offset
                            ):
                                i420_bytes = bytes(shm_mm[offset : offset + frame_len])
                                await backend.write_uplink_video(p1, p2, rot, i420_bytes)
                elif msg.type == WSMsgType.TEXT:
                    with contextlib.suppress(Exception):
                        ctrl = json.loads(msg.data)
                        if isinstance(ctrl, dict) and ctrl.get("type") == "media.shm_ack" and shm_mm is not None:
                            try:
                                ack_ver = int(ctrl.get("version") or 1)
                            except (TypeError, ValueError):
                                ack_ver = 1
                            dl_shm_version = (
                                VOIP_SHM_PROTOCOL_VERSION if ack_ver >= VOIP_SHM_PROTOCOL_VERSION else 1
                            )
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
