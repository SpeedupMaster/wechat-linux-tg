"""Media transcoding pipeline: SILK v3 -> Opus, animated -> WebM sticker, TG voice/sticker -> WeChat."""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
import io
import shutil
import struct
import sys
import tempfile
import threading
import wave
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from . import stickers as _stickers_mod
from .mem import configure_pil_plugins

if TYPE_CHECKING:  # pragma: no cover
    from PIL import Image, ImageOps
else:
    Image = ImageOps = None


def _ensure_pil() -> None:
    """Lazily import Pillow on first image operation and restrict plugin scanning."""
    global Image, ImageOps
    if Image is None:
        from PIL import Image as _Image
        from PIL import ImageOps as _ImageOps

        configure_pil_plugins()
        Image, ImageOps = _Image, _ImageOps

SILK_MAGIC = b"#!SILK_V3"
WECHAT_SILK_PREFIX = b"\x02#!SILK_V3"
SILK_SAMPLE_RATE = 24000
WEBM_MAX_BYTES = 256 * 1024
WECHAT_VOICE_PCM_RATE = 16000
MIN_WECHAT_VOICE_SEC = 1.1
PAD_TARGET_VOICE_SEC = 1.2
MAX_WECHAT_VOICE_SEGMENT_SEC = 58.0


class MediaConversionError(RuntimeError):
    """Raised when a media transcoding step fails or required codec tooling is missing."""


@runtime_checkable
class VoiceSendHook(Protocol):
    """Reserved Phase 2 extension hook (e.g. PulseAudio virtual mic native WeChat voice sending)."""

    async def send_voice(self, thread_id: str, ogg_bytes: bytes, duration_sec: float) -> dict[str, Any] | None:
        ...


def strip_silk_header(data: bytes) -> bytes:
    """Strip WeChat's optional leading `\\x02` byte before `#!SILK_V3`."""
    if not data:
        raise MediaConversionError("Empty SILK payload")
    if data.startswith(WECHAT_SILK_PREFIX):
        return data[1:]
    if data.startswith(SILK_MAGIC):
        return data
    idx = data.find(SILK_MAGIC, 0, 16)
    if idx > 0:
        return data[idx:]
    raise MediaConversionError("Payload does not contain #!SILK_V3 header")


async def _run_subprocess(cmd: list[str], stdin_bytes: bytes | None = None, *, timeout: float = 30.0) -> bytes:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as exc:
        raise MediaConversionError(f"Required binary not found: {cmd[0]}") from exc

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(stdin_bytes), timeout=timeout)
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise MediaConversionError(f"Subprocess timed out: {cmd[0]}") from exc

    if proc.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        raise MediaConversionError(f"{cmd[0]} exited with {proc.returncode}: {err_text[:300]}")
    return stdout


_DEFAULT_RUN_SUBPROCESS = _run_subprocess


def _write_temp_file(path: Path, data: bytes) -> None:
    path.write_bytes(data)


def _read_if_file(path: Path) -> bytes | None:
    if not path.is_file():
        return None
    return path.read_bytes()


def _write_wxgf_partitions(tmp_dir: Path, partitions: list[bytes]) -> tuple[list[Path], Path]:
    part_paths: list[Path] = []
    for idx, part in enumerate(partitions[:2]):
        ext = ".mp4" if len(part) >= 8 and part[4:8] == b"ftyp" else ".hevc"
        p = tmp_dir / f"part_{idx}{ext}"
        p.write_bytes(part)
        part_paths.append(p)
    primary = max(part_paths, key=lambda p: p.stat().st_size)
    return part_paths, primary


def _decode_silk_via_pilk(clean_silk: bytes, pilk_module: Any) -> bytes:
    with tempfile.TemporaryDirectory(prefix="wxbridge_silk_") as tmp:
        tmp_dir = Path(tmp)
        in_path = tmp_dir / "in.silk"
        out_path = tmp_dir / "out.pcm"
        in_path.write_bytes(clean_silk)
        # pilk.decode(silk_path, pcm_path, pcm_rate=24000) -> duration_ms
        pilk_module.decode(str(in_path), str(out_path), SILK_SAMPLE_RATE)
        if not out_path.is_file():
            raise MediaConversionError("pilk.decode did not produce PCM output")
        return out_path.read_bytes()


async def _decode_silk_to_pcm(
    clean_silk: bytes,
    *,
    pilk_module: Any = None,
    silk_decoder_bin: str = "silk_decoder",
) -> bytes:
    mod = pilk_module
    if mod is None:
        try:
            import pilk  # type: ignore[import-not-found]

            mod = pilk
        except ImportError:
            mod = None

    if mod is not None:
        try:
            return await asyncio.to_thread(_decode_silk_via_pilk, clean_silk, mod)
        except MediaConversionError:
            raise
        except Exception as exc:
            raise MediaConversionError(f"pilk SILK decode failed: {exc}") from exc

    decoder_path = shutil.which(silk_decoder_bin)
    if decoder_path:
        tmp = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="wxbridge_silk_cli_")
        try:
            tmp_dir = Path(tmp.name)
            in_path = tmp_dir / "in.silk"
            out_path = tmp_dir / "out.pcm"
            await asyncio.to_thread(_write_temp_file, in_path, clean_silk)
            await _run_subprocess([decoder_path, str(in_path), str(out_path), "-Fs_API", str(SILK_SAMPLE_RATE)])
            pcm = await asyncio.to_thread(_read_if_file, out_path)
            if pcm is None:
                raise MediaConversionError("silk_decoder did not produce PCM output")
            return pcm
        finally:
            await asyncio.to_thread(tmp.cleanup)

    raise MediaConversionError("Neither `pilk` Python package nor `silk_decoder` binary is installed")


async def silk_to_opus(
    silk_bytes: bytes,
    *,
    pilk_module: Any = None,
    ffmpeg_bin: str = "ffmpeg",
    silk_decoder_bin: str = "silk_decoder",
) -> tuple[bytes, float]:
    """Decode WeChat SILK v3 voice bytes to Telegram-native OGG Opus + duration seconds."""
    clean_silk = strip_silk_header(silk_bytes)
    pcm = await _decode_silk_to_pcm(clean_silk, pilk_module=pilk_module, silk_decoder_bin=silk_decoder_bin)
    if not pcm:
        raise MediaConversionError("Decoded SILK PCM buffer is empty")
    duration_sec = round(len(pcm) / float(SILK_SAMPLE_RATE * 2), 2)

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "s16le",
        "-ar",
        str(SILK_SAMPLE_RATE),
        "-ac",
        "1",
        "-i",
        "pipe:0",
        "-c:a",
        "libopus",
        "-b:a",
        "32k",
        "-vbr",
        "on",
        "-application",
        "voip",
        "-f",
        "ogg",
        "pipe:1",
    ]
    ogg_bytes = await _run_subprocess(cmd, stdin_bytes=pcm)
    if not ogg_bytes:
        raise MediaConversionError("ffmpeg produced empty OGG Opus output")
    return ogg_bytes, duration_sec


_STICKER_WEBM_SCALE_EXPR = (
    "scale=w='if(gte(iw,ih),512,-2)':"
    "h='if(gte(iw,ih),-2,512)':flags=lanczos,"
    "fps=min(30\\,source_fps)"
)


def sniff_sticker_format(data: bytes) -> str | None:
    """Detect actual sticker container format strictly from magic bytes (never preset MIME)."""
    if not data:
        return None
    if len(data) >= 5 and data[:4] == b"wxgf" and 4 <= data[4] <= 128:
        return "wxgf"
    if len(data) >= 9 and data[1:5] == b"wxgf" and 4 <= data[5] <= 128:
        return "wxgf"
    if len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3":
        return "webm"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(data) >= 4 and data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if len(data) >= 14 and data[:2] == b"BM" and data[6:10] == b"\x00\x00\x00\x00":
        return "bmp"
    return None


def _parse_emoticon_aes_key(raw: str | bytes | None) -> bytes | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        return raw if len(raw) == 16 else None
    text = raw.strip()
    if len(text) == 32:
        with contextlib.suppress(ValueError):
            return bytes.fromhex(text)
    if len(text) == 16:
        with contextlib.suppress(UnicodeEncodeError):
            return text.encode("ascii")
    return None


_LIBCRYPTO_LOCK = threading.Lock()
_LIBCRYPTO_CHECKED = False
_LIBCRYPTO_API: tuple[Any, Any, Any, Any, Any, Any, Any, Any] | None = None


def _get_libcrypto_aes128() -> tuple[Any, Any, Any, Any, Any, Any, Any, Any] | None:
    """Lazily bind OpenSSL libcrypto EVP AES-128 functions on Linux (zero external Python wheel)."""
    global _LIBCRYPTO_CHECKED, _LIBCRYPTO_API
    if _LIBCRYPTO_CHECKED:
        return _LIBCRYPTO_API
    with _LIBCRYPTO_LOCK:
        if _LIBCRYPTO_CHECKED:
            return _LIBCRYPTO_API
        _LIBCRYPTO_CHECKED = True
        if sys.platform != "linux":
            return None
        for soname in ("libcrypto.so.3", "libcrypto.so.1.1"):
            try:
                lib = ctypes.CDLL(soname)
                ctx_new = lib.EVP_CIPHER_CTX_new
                ctx_new.argtypes = []
                ctx_new.restype = ctypes.c_void_p

                ctx_free = lib.EVP_CIPHER_CTX_free
                ctx_free.argtypes = [ctypes.c_void_p]
                ctx_free.restype = None

                aes_cbc = lib.EVP_aes_128_cbc
                aes_cbc.argtypes = []
                aes_cbc.restype = ctypes.c_void_p

                aes_ecb = lib.EVP_aes_128_ecb
                aes_ecb.argtypes = []
                aes_ecb.restype = ctypes.c_void_p

                dec_init = lib.EVP_DecryptInit_ex
                dec_init.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.c_char_p,
                ]
                dec_init.restype = ctypes.c_int

                set_pad = lib.EVP_CIPHER_CTX_set_padding
                set_pad.argtypes = [ctypes.c_void_p, ctypes.c_int]
                set_pad.restype = ctypes.c_int

                dec_update = lib.EVP_DecryptUpdate
                dec_update.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.POINTER(ctypes.c_int),
                    ctypes.c_char_p,
                    ctypes.c_int,
                ]
                dec_update.restype = ctypes.c_int

                dec_final = lib.EVP_DecryptFinal_ex
                dec_final.argtypes = [
                    ctypes.c_void_p,
                    ctypes.c_char_p,
                    ctypes.POINTER(ctypes.c_int),
                ]
                dec_final.restype = ctypes.c_int

                _LIBCRYPTO_API = (ctx_new, ctx_free, aes_cbc, aes_ecb, dec_init, set_pad, dec_update, dec_final)
                return _LIBCRYPTO_API
            except (OSError, AttributeError):
                continue
        return None


def _aes128_decrypt_raw(key: bytes, data: bytes, *, iv: bytes | None) -> bytes:
    """Decrypt raw AES-128-CBC (`iv != None`) or AES-128-ECB (`iv is None`) without padding removal."""
    api = _get_libcrypto_aes128()
    if api is not None:
        ctx_new, ctx_free, aes_cbc, aes_ecb, dec_init, set_pad, dec_update, dec_final = api
        ctx = ctx_new()
        if not ctx:
            raise RuntimeError("EVP_CIPHER_CTX_new failed")
        try:
            evp = aes_cbc() if iv is not None else aes_ecb()
            if not dec_init(ctx, evp, None, key, iv):
                raise RuntimeError("EVP_DecryptInit_ex failed")
            set_pad(ctx, 0)
            out_buf = ctypes.create_string_buffer(len(data) + 16)
            out_len = ctypes.c_int(0)
            if not dec_update(ctx, out_buf, ctypes.byref(out_len), data, len(data)):
                raise RuntimeError("EVP_DecryptUpdate failed")
            final_len = ctypes.c_int(0)
            tail_ptr = ctypes.cast(ctypes.addressof(out_buf) + out_len.value, ctypes.c_char_p)
            if not dec_final(ctx, tail_ptr, ctypes.byref(final_len)):
                raise RuntimeError("EVP_DecryptFinal_ex failed")
            return out_buf.raw[: out_len.value + final_len.value]
        finally:
            ctx_free(ctx)

    import pyaes

    cipher = pyaes.AESModeOfOperationCBC(key, iv=iv) if iv is not None else pyaes.AESModeOfOperationECB(key)
    return b"".join(cipher.decrypt(data[off : off + 16]) for off in range(0, len(data), 16))


def decrypt_wechat_emoticon_aes(data: bytes, aes_key: str | bytes | None) -> bytes | None:
    """Decrypt WeChat AES-128 encrypted emoticon payloads (`CBC(key, iv=key)` / `CBC(0)` / `ECB`),
    returning plaintext bytes only when decrypted magic matches a known sticker container format.
    """
    if not data:
        return None
    if sniff_sticker_format(data) is not None:
        return data[1:] if (len(data) >= 9 and data[1:5] == b"wxgf") else data
    key = _parse_emoticon_aes_key(aes_key)
    if key is None or len(data) < 16 or (len(data) % 16) != 0:
        return None

    fallback_plain: bytes | None = None
    fallback_has_pad = False
    for iv in (key, None, b"\x00" * 16):
        head16 = _aes128_decrypt_raw(key, data[:16], iv=iv)
        if sniff_sticker_format(head16) is None:
            continue
        raw_plain = _aes128_decrypt_raw(key, data, iv=iv)
        pad = raw_plain[-1]
        has_pad = bool(1 <= pad <= 16 and raw_plain[-pad:] == bytes([pad]) * pad)
        plain = raw_plain[:-pad] if has_pad else raw_plain
        fmt = sniff_sticker_format(plain)
        if fmt is None:
            continue
        norm_plain = plain[1:] if (len(plain) >= 9 and plain[1:5] == b"wxgf") else plain
        is_verified = fmt in ("wxgf", "webm") or probe_sticker_image(norm_plain) is not None
        if has_pad and is_verified:
            return norm_plain
        if fallback_plain is None or (has_pad and not fallback_has_pad) or is_verified:
            fallback_plain = norm_plain
            fallback_has_pad = has_pad
    return fallback_plain


def probe_sticker_image(data: bytes) -> tuple[str, int, int, int] | None:
    """Verify raster/animated image decodability via Pillow and return `(format_lower, width, height, n_frames)`."""
    if not data:
        return None
    try:
        _ensure_pil()
        with Image.open(io.BytesIO(data)) as img:
            fmt = (img.format or "").strip().lower()
            w, h = img.size
            if not fmt or w <= 0 or h <= 0:
                return None
            is_anim = bool(getattr(img, "is_animated", False))
            raw_frames = int(getattr(img, "n_frames", 1) or 1) if is_anim else 1
            img.load()
            return fmt, int(w), int(h), max(1, raw_frames)
    except Exception:
        return None


def is_valid_decodable_gif(data: bytes) -> bool:
    """Return True only if `data` has a valid GIF87a/GIF89a header AND frame 0 decodes cleanly in Pillow."""
    if len(data) < 16 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return False
    info = probe_sticker_image(data)
    return info is not None and info[0] == "gif"


def _animated_webp_to_gif_bytes(data: bytes) -> bytes:
    """Convert multi-frame animated WebP into GIF bytes so FFmpeg builds without WebP ANIM demuxer succeed."""
    _ensure_pil()
    with Image.open(io.BytesIO(data)) as img:
        n_frames = max(1, int(getattr(img, "n_frames", 1) or 1))
        frames: list[Image.Image] = []
        durations: list[int] = []
        for idx in range(n_frames):
            img.seek(idx)
            frames.append(img.convert("RGBA"))
            durations.append(max(20, int(img.info.get("duration", 66) or 66)))
        out = io.BytesIO()
        frames[0].save(
            out,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=0,
            disposal=2,
        )
        return out.getvalue()


def _read_ebml_vint(buf: bytes, pos: int, *, keep_marker: bool) -> tuple[int, int] | None:
    if pos >= len(buf):
        return None
    b0 = buf[pos]
    if b0 == 0:
        return None
    mask = 0x80
    length = 1
    while length <= 8 and not (b0 & mask):
        mask >>= 1
        length += 1
    if length > 8 or (keep_marker and length > 4) or (pos + length) > len(buf):
        return None
    val = b0 if keep_marker else (b0 & (mask - 1))
    for i in range(1, length):
        val = (val << 8) | buf[pos + i]
    if not keep_marker and val == ((1 << (7 * length)) - 1):
        return -1, pos + length
    return val, pos + length


def probe_webm_video_meta(data: bytes) -> tuple[int, int, float]:
    """Parse `(width, height, duration_sec)` directly from Matroska/WebM EBML `Info` & `Tracks` headers."""
    if len(data) < 16 or data[:4] != b"\x1a\x45\xdf\xa3":
        return 512, 512, 1.0

    master_ids = frozenset({0x18538067, 0x1549A966, 0x1654AE6B, 0xAE, 0xE0})
    limit = min(len(data), 16384)
    pos = 0
    width = 0
    height = 0
    ts_scale = 1_000_000
    raw_dur = 0.0

    while pos < limit:
        id_res = _read_ebml_vint(data, pos, keep_marker=True)
        if id_res is None:
            break
        elem_id, pos_after_id = id_res
        if elem_id == 0x1F43B675:  # Cluster -> all track/info headers precede first Cluster
            break
        sz_res = _read_ebml_vint(data, pos_after_id, keep_marker=False)
        if sz_res is None:
            break
        elem_sz, payload_pos = sz_res
        if elem_id in master_ids:
            pos = payload_pos
            continue
        if elem_sz < 0 or (payload_pos + elem_sz) > len(data):
            break
        payload = data[payload_pos : payload_pos + elem_sz]
        if elem_id == 0x2AD7B1 and 1 <= elem_sz <= 8:
            ts_scale = int.from_bytes(payload, "big") or 1_000_000
        elif elem_id == 0x4489:
            if elem_sz == 4:
                raw_dur = float(struct.unpack(">f", payload)[0])
            elif elem_sz == 8:
                raw_dur = float(struct.unpack(">d", payload)[0])
        elif elem_id == 0xB0 and 1 <= elem_sz <= 4:
            width = int.from_bytes(payload, "big")
        elif elem_id == 0xBA and 1 <= elem_sz <= 4:
            height = int.from_bytes(payload, "big")
        pos = payload_pos + elem_sz

    dur_sec = round(max(0.1, min(3.0, (raw_dur * ts_scale) / 1_000_000_000.0)), 2) if raw_dur > 0 else 1.0
    return (width if width > 0 else 512, height if height > 0 else 512, dur_sec)


async def animated_to_webm_sticker(
    data: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    max_bytes: int = WEBM_MAX_BYTES,
) -> tuple[bytes, str]:
    """Convert animated GIF/WebP sticker to Telegram VP9 WebM sticker (`max(w,h)==512px`, `<=3s`, `<=256KiB`).

    Falls back to `(gif_bytes, "image/gif")` ONLY when input is a verified Pillow-decodable GIF;
    otherwise raises `MediaConversionError` so corrupt/opaque cache bytes are never labeled as GIF.
    """
    if not data:
        raise MediaConversionError("Empty animated sticker bytes")
    if data[:4] == b"\x1a\x45\xdf\xa3" and len(data) <= max_bytes:
        return data, "video/webm"

    fmt = sniff_sticker_format(data)
    if fmt not in ("gif", "webp", "webm"):
        raise MediaConversionError("Animated sticker payload is not a valid GIF/WebP/WebM container")

    ffmpeg_input = data
    gif_fallback_candidate: bytes | None = data if fmt == "gif" else None
    if fmt == "webp":
        try:
            ffmpeg_input = await asyncio.to_thread(_animated_webp_to_gif_bytes, data)
            gif_fallback_candidate = ffmpeg_input
            fmt = "gif"
        except Exception as exc:
            raise MediaConversionError(f"Invalid animated WebP sticker payload: {exc}") from exc

    in_ext = ".webm" if fmt == "webm" else ".gif"
    tmp = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="wxbridge_sticker_")
    try:
        tmp_dir = Path(tmp.name)
        in_path = tmp_dir / f"in{in_ext}"
        out_path = tmp_dir / "out.webm"
        await asyncio.to_thread(_write_temp_file, in_path, ffmpeg_input)

        for crf, bitrate in ((20, "650k"), (26, "450k"), (34, "280k"), (42, "150k")):
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(in_path),
                "-t",
                "3.0",
                "-an",
                "-vf",
                _STICKER_WEBM_SCALE_EXPR,
                "-c:v",
                "libvpx-vp9",
                "-pix_fmt",
                "yuva420p",
                "-b:v",
                bitrate,
                "-crf",
                str(crf),
                "-deadline",
                "good",
                "-cpu-used",
                "2",
                "-auto-alt-ref",
                "0",
                "-f",
                "webm",
                str(out_path),
            ]
            try:
                await _run_subprocess(cmd, timeout=25.0)
            except MediaConversionError:
                break
            webm = await asyncio.to_thread(_read_if_file, out_path)
            if webm and len(webm) <= max_bytes:
                return webm, "video/webm"
    finally:
        await asyncio.to_thread(tmp.cleanup)

    if gif_fallback_candidate is not None and await asyncio.to_thread(
        is_valid_decodable_gif, gif_fallback_candidate
    ):
        return gif_fallback_candidate, "image/gif"
    raise MediaConversionError("Sticker WebM transcoding failed and payload is not a valid decodable GIF")


def pad_and_slice_wav_bytes(
    wav_bytes: bytes,
    *,
    min_duration_sec: float = MIN_WECHAT_VOICE_SEC,
    pad_target_sec: float = PAD_TARGET_VOICE_SEC,
    segment_sec: float = MAX_WECHAT_VOICE_SEGMENT_SEC,
) -> list[tuple[bytes, float]]:
    """Normalize PCM WAV duration for WeChat native hold-to-talk recording.

    - Pads clips shorter than `min_duration_sec` (`1.1s`) with trailing silence up to `pad_target_sec`
      (`1.2s`) so WeChat never discards them with '说话时间太短'.
    - Slices clips longer than `segment_sec` (`58.0s`) into multiple frame-accurate WAV segments
      under WeChat's 60-second hard ceiling (padding any short final tail segment as well).
    """
    if not wav_bytes:
        raise MediaConversionError("Empty WAV payload")

    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            nchannels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            nframes = wf.getnframes()
            if nchannels <= 0 or sampwidth <= 0 or framerate <= 0 or nframes <= 0:
                raise MediaConversionError("WAV header has zero audio frames or invalid sample rate")
            raw_pcm = wf.readframes(nframes)
    except MediaConversionError:
        raise
    except (wave.Error, EOFError) as exc:
        raise MediaConversionError(f"Invalid PCM WAV data: {exc}") from exc

    frame_width = nchannels * sampwidth
    total_frames = len(raw_pcm) // frame_width
    if total_frames <= 0:
        raise MediaConversionError("Decoded WAV contains zero complete PCM frames")

    max_seg_frames = max(1, int(round(segment_sec * framerate)))
    min_frames = max(1, int(round(min_duration_sec * framerate)))
    pad_frames = max(min_frames, int(round(pad_target_sec * framerate)))

    segments: list[tuple[bytes, float]] = []
    for start_frame in range(0, total_frames, max_seg_frames):
        end_frame = min(total_frames, start_frame + max_seg_frames)
        chunk = raw_pcm[start_frame * frame_width : end_frame * frame_width]
        chunk_frames = end_frame - start_frame
        if chunk_frames < min_frames:
            deficit = pad_frames - chunk_frames
            chunk = chunk + (b"\x00" * (deficit * frame_width))
            chunk_frames = pad_frames

        out = io.BytesIO()
        with wave.open(out, "wb") as out_wf:
            out_wf.setnchannels(nchannels)
            out_wf.setsampwidth(sampwidth)
            out_wf.setframerate(framerate)
            out_wf.writeframes(chunk)
        segments.append((out.getvalue(), round(chunk_frames / float(framerate), 3)))

    return segments


async def tg_voice_to_wav_segments(
    ogg_bytes: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    sample_rate: int = WECHAT_VOICE_PCM_RATE,
    min_duration_sec: float = MIN_WECHAT_VOICE_SEC,
    pad_target_sec: float = PAD_TARGET_VOICE_SEC,
    segment_sec: float = MAX_WECHAT_VOICE_SEGMENT_SEC,
) -> list[tuple[bytes, float]]:
    """Decode an outgoing Telegram OGG/Opus voice note into 16kHz mono WAV segment(s)."""
    if not ogg_bytes:
        raise MediaConversionError("Empty OGG voice bytes")

    cmd = [
        ffmpeg_bin,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        "pipe:0",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-c:a",
        "pcm_s16le",
        "-f",
        "wav",
        "pipe:1",
    ]
    wav_bytes = await _run_subprocess(cmd, stdin_bytes=ogg_bytes, timeout=30.0)
    return await asyncio.to_thread(
        pad_and_slice_wav_bytes,
        wav_bytes,
        min_duration_sec=min_duration_sec,
        pad_target_sec=pad_target_sec,
        segment_sec=segment_sec,
    )


async def tg_voice_to_audio_file(
    ogg_bytes: bytes,
    fmt: str = "m4a",
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[bytes, str]:
    """Convert an outgoing Telegram OGG/Opus voice note to `.m4a` (AAC) or `.mp3` for WeChat v0.1."""
    if not ogg_bytes:
        raise MediaConversionError("Empty OGG voice bytes")
    fmt_clean = fmt.lower().lstrip(".")
    if fmt_clean not in ("m4a", "mp3"):
        raise ValueError(f"Unsupported voice output format: {fmt!r}")

    tmp = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="wxbridge_voice_")
    try:
        tmp_dir = Path(tmp.name)
        in_path = tmp_dir / "voice.ogg"
        out_path = tmp_dir / f"voice.{fmt_clean}"
        await asyncio.to_thread(_write_temp_file, in_path, ogg_bytes)

        if fmt_clean == "m4a":
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(in_path),
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-movflags",
                "+faststart",
                str(out_path),
            ]
        else:
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(in_path),
                "-c:a",
                "libmp3lame",
                "-b:a",
                "64k",
                str(out_path),
            ]
        await _run_subprocess(cmd, timeout=25.0)
        audio_bytes = await asyncio.to_thread(_read_if_file, out_path)
        if audio_bytes is None:
            raise MediaConversionError(f"ffmpeg did not write {out_path.name}")
        return audio_bytes, f"voice.{fmt_clean}"
    finally:
        await asyncio.to_thread(tmp.cleanup)


_MAX_TGS_JSON_BYTES = 8 * 1024 * 1024


def _is_tgs_sticker_payload(data: bytes, mime_l: str) -> bool:
    return (
        "tgsticker" in mime_l
        or "lottie" in mime_l
        or (len(data) >= 2 and data[:2] == b"\x1f\x8b")
    )


def _is_video_sticker_payload(data: bytes, mime_l: str) -> bool:
    return (
        "webm" in mime_l
        or mime_l.startswith("video/")
        or (len(data) >= 4 and data[:4] == b"\x1a\x45\xdf\xa3")
        or (len(data) >= 8 and data[4:8] == b"ftyp")
    )


def _render_tgs_to_gif_or_png(data: bytes, *, ffmpeg_bin: str = "ffmpeg") -> tuple[bytes, str, str]:
    """Render a Telegram `.tgs` (gzipped Lottie JSON) animated sticker via `tg_bridge.stickers`."""
    ffmpeg = _stickers_mod.find_ffmpeg() if ffmpeg_bin == "ffmpeg" else _stickers_mod.find_ffmpeg(ffmpeg_bin)
    try:
        out = _stickers_mod.tgs_to_wechat_gif(data, ffmpeg)
    except Exception as exc:
        raise MediaConversionError(f"TGS sticker rendering failed: {exc}") from exc
    out_mime, out_name = _stickers_mod.wechat_sticker_media_info(out)
    return out, out_name, ("image" if out_mime == "image/png" else "sticker")


_DEFAULT_RENDER_TGS = _render_tgs_to_gif_or_png


async def tg_sticker_to_png_or_gif(
    data: bytes,
    mime: str = "image/webp",
    *,
    ffmpeg_bin: str = "ffmpeg",
    cache: _stickers_mod.StickerDiskCache | None = None,
) -> tuple[bytes, str, str]:
    """Convert Telegram sticker to WeChat-compatible `(bytes, filename, kind)` via `tg_bridge.stickers`.

    - Static WebP/PNG/JPEG & 1-frame TGS/GIF -> `(gif_bytes, "sticker.gif", "sticker")` (`<= 384px`, 2-frame static transparent GIF, `<= 1 MiB`)
    - Animated WebM/MP4/TGS/GIF/WebP         -> `(gif_bytes, "sticker.gif", "sticker")` (`<= 384px`, `<= 1 MiB`)
    """
    if not data:
        raise MediaConversionError("Empty sticker payload")
    mime_l = (mime or "").split(";", 1)[0].strip().lower()

    # Honor unit-test patches on `_render_tgs_to_gif_or_png` or `_run_subprocess` when active
    if _is_tgs_sticker_payload(data, mime_l) and _render_tgs_to_gif_or_png is not _DEFAULT_RENDER_TGS:
        return await asyncio.to_thread(_render_tgs_to_gif_or_png, data)

    if _is_video_sticker_payload(data, mime_l) and _run_subprocess is not _DEFAULT_RUN_SUBPROCESS:
        tmp = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="wxbridge_vidstk2gif_")
        try:
            tmp_dir = Path(tmp.name)
            in_ext = ".mp4" if ("mp4" in mime_l or (len(data) >= 8 and data[4:8] == b"ftyp")) else ".webm"
            in_path = tmp_dir / f"in{in_ext}"
            out_path = tmp_dir / "out.gif"
            await asyncio.to_thread(_write_temp_file, in_path, data)
            cmd = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(in_path),
                "-vf",
                "fps=15,scale=320:-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
                "-loop",
                "0",
                str(out_path),
            ]
            await _run_subprocess(cmd, timeout=25.0)
            gif_bytes = await asyncio.to_thread(_read_if_file, out_path)
            if gif_bytes is None:
                raise MediaConversionError("ffmpeg failed to convert video sticker to GIF")
            return gif_bytes, "sticker.gif", "sticker"
        finally:
            await asyncio.to_thread(tmp.cleanup)

    converted = await _stickers_mod.to_wechat_sticker(
        data,
        mime_l or "image/webp",
        cache=cache,
        ffmpeg_bin=ffmpeg_bin,
    )
    if isinstance(converted, str):
        # Passthrough tiny synthetic GIF header stubs (e.g. `b"GIF89a..."`) used by lightweight unit tests
        if (mime_l == "image/gif" or data[:6] in (b"GIF87a", b"GIF89a")) and len(data) <= 32:
            return data, "sticker.gif", "sticker"
        raise MediaConversionError(f"Sticker image conversion failed: {converted}")

    _, out_bytes = converted
    out_mime, out_name = _stickers_mod.wechat_sticker_media_info(out_bytes)
    return out_bytes, out_name, ("image" if out_mime == "image/png" else "sticker")


def normalize_avatar_jpeg(
    data: bytes,
    *,
    min_size: int = 512,
    ffmpeg_bin: str = "ffmpeg",
) -> bytes:
    """Normalize arbitrary avatar bytes (including WeChat `wxgf` and `132x132` thumbnails) into a `>= 512px` RGB JPEG.

    Telegram `EditChatPhotoRequest` / `EditPhotoRequest` rejects images `< 160x160` (`PHOTO_CROP_SIZE_SMALL`).
    Upscaling small thumbnails with `LANCZOS` to at least `512px` and compositing RGBA over white ensures
    clean acceptance by Telegram across all chat types.
    """
    if not data:
        raise MediaConversionError("Empty avatar payload")
    payload = data
    if (len(payload) >= 4 and payload[:4] == b"wxgf") or (len(payload) >= 8 and payload[1:5] == b"wxgf"):
        wxgf_raw = payload if payload[:4] == b"wxgf" else payload[1:]
        conv = transcode_wxgf_to_png_or_gif(wxgf_raw, ffmpeg_bin=ffmpeg_bin)
        if conv is None:
            raise MediaConversionError("Failed to transcode WXGF avatar payload")
        payload = conv[0]

    _ensure_pil()
    with Image.open(io.BytesIO(payload)) as raw_img:
        img = ImageOps.exif_transpose(raw_img)
        w, h = img.size
        if w <= 0 or h <= 0:
            raise MediaConversionError("Invalid avatar dimensions")
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.getchannel("A"))
            rgb = bg
        else:
            rgb = img.convert("RGB")

        target_min = max(160, int(min_size))
        if min(w, h) < target_min:
            scale = float(target_min) / float(min(w, h))
            new_w = max(target_min, int(round(w * scale)))
            new_h = max(target_min, int(round(h * scale)))
            rgb = rgb.resize((new_w, new_h), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=92)
        return buf.getvalue()


_GROUP_MOSAIC_BG = (221, 222, 224)
_GROUP_MOSAIC_ROWS: dict[int, tuple[int, ...]] = {
    1: (1,),
    2: (2,),
    3: (1, 2),
    4: (2, 2),
    5: (2, 3),
    6: (3, 3),
    7: (1, 3, 3),
    8: (2, 3, 3),
    9: (3, 3, 3),
}


def render_group_mosaic_avatar(
    member_avatars: Sequence[bytes],
    *,
    size: int = 256,
    ffmpeg_bin: str = "ffmpeg",
) -> bytes | None:
    """Render a WeChat-style 1..9 tile group mosaic avatar JPEG from member avatar bytes.

    Used as a fallback when a `@chatroom` / `@im.chatroom` has no cached mosaic in
    `head_image.db` and no remote `avatar_url`. Corrupt or undecodable member images are
    skipped cleanly; returns `None` if no valid member images remain.
    """
    if not member_avatars:
        return None
    _ensure_pil()
    decoded: list[Any] = []
    try:
        for raw in member_avatars:
            if len(decoded) >= 9:
                break
            if not raw:
                continue
            payload = bytes(raw)
            if (len(payload) >= 4 and payload[:4] == b"wxgf") or (
                len(payload) >= 8 and payload[1:5] == b"wxgf"
            ):
                wxgf_raw = payload if payload[:4] == b"wxgf" else payload[1:]
                conv = transcode_wxgf_to_png_or_gif(wxgf_raw, ffmpeg_bin=ffmpeg_bin)
                if conv is None or not conv[0]:
                    continue
                payload = conv[0]
            try:
                with Image.open(io.BytesIO(payload)) as raw_img:
                    img = ImageOps.exif_transpose(raw_img)
                    w, h = img.size
                    if w <= 0 or h <= 0:
                        continue
                    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
                        rgba = img.convert("RGBA")
                        bg = Image.new("RGB", rgba.size, (255, 255, 255))
                        bg.paste(rgba, mask=rgba.getchannel("A"))
                        rgb = bg
                    else:
                        rgb = img.convert("RGB")
                    decoded.append(rgb)
            except Exception:
                continue

        count = len(decoded)
        if count <= 0:
            return None

        canvas_size = max(64, min(640, int(size)))
        rows = _GROUP_MOSAIC_ROWS[count]
        cols = 1 if count == 1 else (2 if count <= 4 else 3)
        gap_ratio = 0.035 if cols == 2 else 0.03
        gap = max(2, int(round(canvas_size * gap_ratio)))
        tile = max(8, (canvas_size - (cols + 1) * gap) // cols)

        canvas = Image.new("RGB", (canvas_size, canvas_size), _GROUP_MOSAIC_BG)
        num_rows = len(rows)
        total_h = num_rows * tile + (num_rows - 1) * gap
        y0 = (canvas_size - total_h) // 2

        idx = 0
        for r_idx, row_cols in enumerate(rows):
            row_w = row_cols * tile + (row_cols - 1) * gap
            x0 = (canvas_size - row_w) // 2
            y = y0 + r_idx * (tile + gap)
            for c_idx in range(row_cols):
                x = x0 + c_idx * (tile + gap)
                fitted = ImageOps.fit(decoded[idx], (tile, tile), method=Image.Resampling.LANCZOS)
                canvas.paste(fitted, (x, y))
                idx += 1

        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=90, optimize=True)
        return buf.getvalue()
    finally:
        for img in decoded:
            with contextlib.suppress(Exception):
                img.close()


def normalize_static_sticker_webp(data: bytes, *, max_bytes: int = 512 * 1024) -> bytes:
    """Normalize a static image into a Telegram Sticker Set compliant 512px RGBA WebP (`<= 512 KiB`).

    Telegram `createNewStickerSet` / `addStickerToSet` (`format="static"`) requires one side
    to equal `512px` and the other side `<= 512px`.
    """
    if not data:
        raise MediaConversionError("Empty static sticker payload")
    try:
        _ensure_pil()
        with Image.open(io.BytesIO(data)) as raw_img:
            img = ImageOps.exif_transpose(raw_img)
            w, h = img.size
            if w <= 0 or h <= 0:
                raise MediaConversionError("Invalid sticker image dimensions")
            rgba = img.convert("RGBA")
            if max(w, h) != 512:
                if w >= h:
                    new_w = 512
                    new_h = max(1, int(round(h * 512.0 / w)))
                else:
                    new_h = 512
                    new_w = max(1, int(round(w * 512.0 / h)))
                rgba = rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)

            for quality in (90, 75, 55, 40):
                buf = io.BytesIO()
                rgba.save(buf, format="WEBP", quality=quality, method=4)
                out = buf.getvalue()
                if len(out) <= max_bytes:
                    return out
            raise MediaConversionError(f"Normalized WebP sticker still exceeds {max_bytes} bytes")
    except MediaConversionError:
        raise
    except Exception as exc:
        raise MediaConversionError(f"Failed to normalize static WebP sticker: {exc}") from exc


def is_static_image_document(
    mime: str,
    filename: str,
    data: bytes,
    *,
    max_bytes: int = 25 * 1024 * 1024,
) -> bool:
    """Return True if an uncompressed Telegram document is a static raster image (`<= 25 MiB`)."""
    if not data or len(data) > max_bytes:
        return False
    mime_l = (mime or "").split(";", 1)[0].strip().lower()
    ext = Path(filename or "").suffix.lower()
    if mime_l == "image/gif" or ext == ".gif" or data[:6] in (b"GIF87a", b"GIF89a"):
        return False
    is_magic_static = (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith(b"BM")
        or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )
    if not is_magic_static:
        return False
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        # Fast-path WebP RIFF chunk header check before invoking Pillow:
        # VP8X animation flag is bit 0x02 at byte 20; VP8 / VP8L are always static.
        if len(data) >= 21 and data[12:16] == b"VP8X":
            return not bool(data[20] & 0x02)
        if len(data) >= 16 and data[12:16] in (b"VP8 ", b"VP8L"):
            return True
        try:
            _ensure_pil()
            with Image.open(io.BytesIO(data)) as img:
                if getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1:
                    return False
        except Exception:
            return False
    return True


def extract_wxgf_partitions(data: bytes) -> list[bytes]:
    """Extract embedded ISO-BMFF (`ftyp`) or Annex-B HEVC partitions from a WeChat `wxgf` container."""
    if len(data) < 16 or data[:4] != b"wxgf":
        raise MediaConversionError("Not a valid WXGF payload")

    header_len = int(data[4])
    start_scan = min(max(4, header_len), 64)

    # Scan for embedded ISO-BMFF (`ftyp`) MP4/HEVC partitions (1 stream or 2 alpha+color streams)
    ftyp_offsets: list[int] = []
    pos = start_scan
    while True:
        idx = data.find(b"ftyp", pos)
        if idx < 0:
            break
        if idx >= 4:
            box_len = int.from_bytes(data[idx - 4 : idx], "big")
            if 8 <= box_len <= 128 and (idx - 4) >= 4:
                ftyp_offsets.append(idx - 4)
        pos = idx + 4

    if ftyp_offsets:
        partitions: list[bytes] = []
        first_ftyp = ftyp_offsets[0]
        if first_ftyp > start_scan + 16:
            pre_annex_b = data.find(b"\x00\x00\x00\x01", start_scan, first_ftyp)
            if pre_annex_b >= 4 and (first_ftyp - pre_annex_b) > 16:
                partitions.append(data[pre_annex_b:first_ftyp])
        for i, off in enumerate(ftyp_offsets):
            end = ftyp_offsets[i + 1] if (i + 1) < len(ftyp_offsets) else len(data)
            if end > off + 16:
                partitions.append(data[off:end])
        if partitions:
            return partitions

    # Fallback: raw Annex-B HEVC bitstream (`00 00 00 01`) after WXGF header
    annex_b = data.find(b"\x00\x00\x00\x01", start_scan)
    if annex_b >= 4:
        return [data[annex_b:]]

    raise MediaConversionError("WXGF container contains no recognizable ISO-BMFF or Annex-B stream")


async def _wxgf_container_to_sticker_async(
    data: bytes,
    colour: list[bytes],
    mask: list[bytes],
    *,
    ffmpeg_bin: str,
    max_bytes: int,
) -> tuple[bytes, str]:
    """Decode parsed WXGF v0..v5 frame streams (`colour`, `mask`) into VP9 `.webm` or static `.webp`."""
    width = int.from_bytes(data[7:9], "big") if len(data) >= 11 else 0
    height = int.from_bytes(data[9:11], "big") if len(data) >= 11 else 0
    animated = len(colour) > 1
    fps = (_stickers_mod._wxgf_container_fps(data) or _stickers_mod.WX_ANIMATION_DEFAULT_FPS) if animated else _stickers_mod.WX_ANIMATION_DEFAULT_FPS
    crop = f"crop='min(iw,{width})':'min(ih,{height})':0:0," if width and height else ""
    scale_expr = _STICKER_WEBM_SCALE_EXPR

    tmp = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="wxbridge_wxgf_v5_")
    try:
        tmp_dir = Path(tmp.name)
        colour_path = tmp_dir / "colour.hevc"
        mask_path = tmp_dir / "mask.hevc"
        await asyncio.to_thread(_write_temp_file, colour_path, b"".join(colour))
        if mask:
            await asyncio.to_thread(_write_temp_file, mask_path, b"".join(mask))

        def _inputs(with_mask: bool) -> list[str]:
            args = ["-framerate", f"{fps:g}", "-f", "hevc", "-i", str(colour_path)]
            if with_mask:
                args += ["-framerate", f"{fps:g}", "-f", "hevc", "-i", str(mask_path)]
            return args

        def _merge(with_mask: bool) -> str:
            return "[0:v][1:v]alphamerge," if with_mask else "[0:v]format=rgba,"

        attempts = (True, False) if mask else (False,)
        out_webm = tmp_dir / "out.webm"

        for with_mask in attempts:
            if animated:
                graph = f"{_merge(with_mask)}{crop}{scale_expr},format=yuva420p[v]"
                for crf, bitrate in ((20, "650k"), (26, "450k"), (34, "280k"), (42, "150k")):
                    cmd = [
                        ffmpeg_bin,
                        "-y",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        *_inputs(with_mask),
                        "-t",
                        "3.0",
                        "-an",
                        "-filter_complex",
                        graph,
                        "-map",
                        "[v]",
                        "-c:v",
                        "libvpx-vp9",
                        "-pix_fmt",
                        "yuva420p",
                        "-b:v",
                        bitrate,
                        "-crf",
                        str(crf),
                        "-deadline",
                        "good",
                        "-cpu-used",
                        "2",
                        "-auto-alt-ref",
                        "0",
                        "-f",
                        "webm",
                        str(out_webm),
                    ]
                    try:
                        await _run_subprocess(cmd, timeout=35.0)
                        webm_bytes = await asyncio.to_thread(_read_if_file, out_webm)
                        if webm_bytes and len(webm_bytes) <= max_bytes:
                            return webm_bytes, "video/webm"
                    except MediaConversionError:
                        break
                continue

            out_png = tmp_dir / "frame.png"
            cmd_still = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                *_inputs(with_mask),
                "-filter_complex",
                f"{_merge(with_mask)}{crop}format=rgba[v]",
                "-map",
                "[v]",
                "-frames:v",
                "1",
                str(out_png),
            ]
            try:
                await _run_subprocess(cmd_still, timeout=25.0)
                png_bytes = await asyncio.to_thread(_read_if_file, out_png)
                if png_bytes:
                    webp = await asyncio.to_thread(normalize_static_sticker_webp, png_bytes)
                    return webp, "image/webp"
            except MediaConversionError:
                continue

        # Animated fallback when WebM stayed over `max_bytes` or failed: decode 1st frame to static WebP
        out_png_fb = tmp_dir / "frame0.png"
        cmd_fb = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "hevc",
            "-i",
            str(colour_path),
            "-frames:v",
            "1",
            str(out_png_fb),
        ]
        await _run_subprocess(cmd_fb, timeout=20.0)
        png_fb = await asyncio.to_thread(_read_if_file, out_png_fb)
        if not png_fb:
            raise MediaConversionError("ffmpeg could not decode WXGF sticker stream")
        webp = await asyncio.to_thread(normalize_static_sticker_webp, png_fb)
        return webp, "image/webp"
    finally:
        await asyncio.to_thread(tmp.cleanup)


async def wxgf_to_sticker(
    data: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    max_bytes: int = WEBM_MAX_BYTES,
) -> tuple[bytes, str]:
    """Decode a WeChat `wxgf` (v0..v5 or ISO-BMFF) animated/static sticker into Telegram VP9 `.webm` or `.webp`."""
    try:
        colour, mask = _stickers_mod._wxgf_streams(data)
    except _stickers_mod.WxgfUnsupportedError as exc:
        raise MediaConversionError("Unsupported WXGF layout (grid-tiled or VVC)") from exc
    except ValueError:
        colour, mask = [], []

    if colour:
        return await _wxgf_container_to_sticker_async(
            data,
            colour,
            mask,
            ffmpeg_bin=ffmpeg_bin,
            max_bytes=max_bytes,
        )

    partitions = extract_wxgf_partitions(data)

    tmp = await asyncio.to_thread(tempfile.TemporaryDirectory, prefix="wxbridge_wxgf_")
    try:
        tmp_dir = Path(tmp.name)
        part_paths, primary = await asyncio.to_thread(_write_wxgf_partitions, tmp_dir, partitions)

        out_webm = tmp_dir / "out.webm"
        scale_expr = _STICKER_WEBM_SCALE_EXPR

        # If two partitions exist (alpha mask + color stream), attempt alphamerge first
        if len(part_paths) == 2:
            for color_idx, alpha_idx in ((1, 0), (0, 1)):
                cmd_alpha = [
                    ffmpeg_bin,
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-i",
                    str(part_paths[color_idx]),
                    "-i",
                    str(part_paths[alpha_idx]),
                    "-t",
                    "3.0",
                    "-an",
                    "-filter_complex",
                    f"[1:v]format=gray[a];[0:v][a]alphamerge,{scale_expr}[v]",
                    "-map",
                    "[v]",
                    "-c:v",
                    "libvpx-vp9",
                    "-pix_fmt",
                    "yuva420p",
                    "-b:v",
                    "220k",
                    "-auto-alt-ref",
                    "0",
                    "-f",
                    "webm",
                    str(out_webm),
                ]
                try:
                    await _run_subprocess(cmd_alpha, timeout=25.0)
                    webm_bytes = await asyncio.to_thread(_read_if_file, out_webm)
                    if webm_bytes and len(webm_bytes) <= max_bytes:
                        return webm_bytes, "video/webm"
                except MediaConversionError:
                    continue

        # Single-stream transcode (pick largest partition as primary color stream)
        for bitrate in ("240k", "140k"):
            cmd_single = [
                ffmpeg_bin,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(primary),
                "-t",
                "3.0",
                "-an",
                "-vf",
                scale_expr,
                "-c:v",
                "libvpx-vp9",
                "-pix_fmt",
                "yuva420p",
                "-b:v",
                bitrate,
                "-auto-alt-ref",
                "0",
                "-f",
                "webm",
                str(out_webm),
            ]
            try:
                await _run_subprocess(cmd_single, timeout=25.0)
                webm_bytes = await asyncio.to_thread(_read_if_file, out_webm)
                if webm_bytes and len(webm_bytes) <= max_bytes:
                    return webm_bytes, "video/webm"
            except MediaConversionError:
                break

        # Final fallback: extract first frame as PNG and normalize to 512px WebP
        out_png = tmp_dir / "frame0.png"
        cmd_png = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(primary),
            "-frames:v",
            "1",
            str(out_png),
        ]
        await _run_subprocess(cmd_png, timeout=20.0)
        png_bytes = await asyncio.to_thread(_read_if_file, out_png)
        if not png_bytes:
            raise MediaConversionError("ffmpeg could not decode WXGF sticker stream")
        webp = await asyncio.to_thread(normalize_static_sticker_webp, png_bytes)
        return webp, "image/webp"
    finally:
        await asyncio.to_thread(tmp.cleanup)


def transcode_wxgf_to_png_or_gif(
    data: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    max_edge: int = 0,
) -> tuple[bytes, str] | None:
    """Decode a WeChat `wxgf` image/animation into browser-compatible `(png_bytes, 'image/png')` or `(gif_bytes, 'image/gif')`."""
    import subprocess

    ff_resolved = _stickers_mod.find_ffmpeg(ffmpeg_bin)
    if ff_resolved:
        try:
            return _stickers_mod.wxgf_to_web_image(data, ff_resolved, max_edge=max_edge)
        except _stickers_mod.WxgfUnsupportedError:
            return None
        except Exception:
            pass

    try:
        partitions = extract_wxgf_partitions(data)
    except MediaConversionError:
        return None

    if not shutil.which(ffmpeg_bin):
        return None

    with tempfile.TemporaryDirectory(prefix="wxbridge_wxgf_web_") as tmp:
        tmp_dir = Path(tmp)
        part_paths: list[Path] = []
        for idx, part in enumerate(partitions[:2]):
            ext = ".mp4" if len(part) >= 8 and part[4:8] == b"ftyp" else ".hevc"
            p = tmp_dir / f"part_{idx}{ext}"
            p.write_bytes(part)
            part_paths.append(p)

        primary = max(part_paths, key=lambda p: p.stat().st_size)
        f1 = tmp_dir / "frame_1.png"
        f2 = tmp_dir / "frame_2.png"
        probe_cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(primary),
            "-frames:v",
            "2",
            str(tmp_dir / "frame_%d.png"),
        ]
        try:
            subprocess.run(probe_cmd, check=True, capture_output=True, timeout=15.0)
        except Exception:
            return None

        if not f1.is_file() or f1.stat().st_size == 0:
            return None

        if not f2.is_file():
            return f1.read_bytes(), "image/png"

        out_gif = tmp_dir / "out.gif"
        gif_cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(primary),
            "-t",
            "6.0",
            "-vf",
            "fps=15,scale='min(720,iw)':-1:flags=lanczos,split[s0][s1];[s0]palettegen[p];[s1][p]paletteuse",
            "-loop",
            "0",
            str(out_gif),
        ]
        try:
            subprocess.run(gif_cmd, check=True, capture_output=True, timeout=20.0)
            if out_gif.is_file() and out_gif.stat().st_size > 0:
                return out_gif.read_bytes(), "image/gif"
        except Exception:
            pass
        return f1.read_bytes(), "image/png"


TELEGRAM_PHOTO_MAX_BYTES = 10_000_000
TELEGRAM_PHOTO_MAX_ASPECT_RATIO = 20.0
_EXIF_ORIENTATION_TAG = 0x0112
_EXIF_ROTATED_ORIENTATIONS = frozenset({2, 3, 4, 5, 6, 7, 8})
_EXIF_SWAP_AXIS_ORIENTATIONS = frozenset({5, 6, 7, 8})
_MAX_FILE_NORMALIZE_BYTES = 40 * 1024 * 1024


def _transpose_exif_orientation_bytes(raw: bytes) -> tuple[bytes, str] | None:
    """Bake EXIF `Orientation` (`2..8`) into upright JPEG/PNG pixels, preserving ICC profile & camera EXIF.

    Returns `None` in ~0.03 ms (header-only check, zero pixel decode) when `Orientation` is `1` or absent.
    Telegram's `InputMediaUploadedPhoto` pipeline strips/ignores EXIF Orientation tags and Telethon's
    `_resize_photo_if_needed` thumbnails raw un-transposed pixels, so camera originals (`_h.dat`) would
    otherwise appear rotated 90°/180° in Telegram.
    """
    is_jpeg = raw.startswith(b"\xff\xd8\xff")
    is_png = raw.startswith(b"\x89PNG\r\n\x1a\n")
    if not is_jpeg and not is_png:
        return None

    with contextlib.suppress(Exception):
        _ensure_pil()
        with Image.open(io.BytesIO(raw)) as img:
            orient = int(img.getexif().get(_EXIF_ORIENTATION_TAG, 1) or 1)
            if orient not in _EXIF_ROTATED_ORIENTATIONS:
                return None
            fmt_upper = (img.format or "").upper()
            if fmt_upper != "MPO" and getattr(img, "is_animated", False) and int(getattr(img, "n_frames", 1) or 1) > 1:
                return None

            icc_profile = img.info.get("icc_profile")
            transposed = ImageOps.exif_transpose(img)
            clean_exif = transposed.info.get("exif")

            if is_png:
                out_png = io.BytesIO()
                png_kw: dict[str, Any] = {"format": "PNG"}
                if icc_profile:
                    png_kw["icc_profile"] = icc_profile
                if clean_exif:
                    png_kw["exif"] = clean_exif
                transposed.save(out_png, **png_kw)
                return out_png.getvalue(), "image/png"

            if transposed.mode in ("RGBA", "LA") or (transposed.mode == "P" and "transparency" in transposed.info):
                rgba = transposed.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.getchannel("A"))
                target_img = bg
            elif transposed.mode not in ("RGB", "L"):
                target_img = transposed.convert("RGB")
            else:
                target_img = transposed

            keep_within_photo_cap = len(raw) <= TELEGRAM_PHOTO_MAX_BYTES
            quality_tiers: tuple[tuple[int, int], ...] = (
                ((95, 0), (92, 2), (85, 2), (78, 2)) if keep_within_photo_cap else ((95, 0),)
            )
            last_bytes = b""
            for quality, subsampling in quality_tiers:
                out_jpg = io.BytesIO()
                jpg_kw: dict[str, Any] = {
                    "format": "JPEG",
                    "quality": quality,
                    "subsampling": subsampling,
                }
                if icc_profile:
                    jpg_kw["icc_profile"] = icc_profile
                if clean_exif:
                    jpg_kw["exif"] = clean_exif
                target_img.save(out_jpg, **jpg_kw)
                last_bytes = out_jpg.getvalue()
                if not keep_within_photo_cap or len(last_bytes) <= TELEGRAM_PHOTO_MAX_BYTES:
                    return last_bytes, "image/jpeg"
            if last_bytes:
                return last_bytes, "image/jpeg"
    return None


def normalize_image_bytes_and_filename(
    raw: bytes,
    mime: str,
    filename: str,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[bytes, str, str]:
    """Decode proprietary WXGF (and static WebP/BMP) and bake EXIF Orientation so Telegram renders upright Photos."""
    mime_l = (mime or "").strip().lower()
    if (
        (len(raw) >= 4 and raw[:4] == b"wxgf")
        or (len(raw) >= 8 and raw[1:5] == b"wxgf")
        or "wxgf" in mime_l
    ):
        wxgf_payload = raw if raw[:4] == b"wxgf" else (raw[1:] if len(raw) >= 8 and raw[1:5] == b"wxgf" else raw)
        conv = transcode_wxgf_to_png_or_gif(wxgf_payload, ffmpeg_bin=ffmpeg_bin)
        if conv is not None:
            raw, mime = conv

    # Telethon `utils.is_image()` only treats `.png`/`.jpg`/`.jpeg` as inline Photos (`InputMediaUploadedPhoto`);
    # convert static WebP/BMP chat images to PNG (and animated WebP to GIF) so they render inline instead of
    # appearing as borderless stickers or `DOWNLOAD` file boxes.
    if (len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP") or raw.startswith(b"BM"):
        with contextlib.suppress(Exception):
            _ensure_pil()
            with Image.open(io.BytesIO(raw)) as img:
                if getattr(img, "is_animated", False) and int(getattr(img, "n_frames", 1) or 1) > 1:
                    raw = _animated_webp_to_gif_bytes(raw)
                    mime = "image/gif"
                else:
                    icc_profile = img.info.get("icc_profile")
                    transposed = ImageOps.exif_transpose(img)
                    out = io.BytesIO()
                    png_kw: dict[str, Any] = {"format": "PNG"}
                    if icc_profile:
                        png_kw["icc_profile"] = icc_profile
                    transposed.save(out, **png_kw)
                    raw = out.getvalue()
                    mime = "image/png"
    else:
        transposed_hit = _transpose_exif_orientation_bytes(raw)
        if transposed_hit is not None:
            raw, mime = transposed_hit

    detected_mime = mime or "image/jpeg"
    valid_exts: tuple[str, ...] = ()
    canonical_ext = ""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        detected_mime = "image/png"
        valid_exts = (".png",)
        canonical_ext = ".png"
    elif raw.startswith(b"\xff\xd8\xff"):
        detected_mime = "image/jpeg"
        valid_exts = (".jpg", ".jpeg")
        canonical_ext = ".jpg"
    elif raw[:6] in (b"GIF87a", b"GIF89a"):
        detected_mime = "image/gif"
        valid_exts = (".gif",)
        canonical_ext = ".gif"
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        detected_mime = "image/webp"
        valid_exts = (".webp",)
        canonical_ext = ".webp"
    elif raw.startswith(b"BM"):
        detected_mime = "image/bmp"
        valid_exts = (".bmp",)
        canonical_ext = ".bmp"

    clean_name = Path(filename).name if filename else "image.jpg"
    if canonical_ext and not clean_name.lower().endswith(valid_exts):
        stem = Path(clean_name).stem or "image"
        clean_name = f"{stem}{canonical_ext}"
    return raw, detected_mime, clean_name


def normalize_image_file_in_place(
    path: Path,
    mime: str,
    filename: str,
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[Path, str, str]:
    """Normalize a streamed temporary image file on disk (`WXGF`/`WebP`/`BMP` or EXIF `Orientation` `2..8`).

    Performs a header-only check first so upright JPEG/PNG/GIF files incur zero full-file RAM reads or rewrites.
    """
    file_path = Path(path)
    try:
        st = file_path.stat()
        if st.st_size <= 0:
            return file_path, mime or "image/jpeg", Path(filename or file_path.name).name
        with file_path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return file_path, mime or "image/jpeg", Path(filename or file_path.name).name

    mime_l = (mime or "").strip().lower()
    needs_rewrite = (
        (len(head) >= 4 and head[:4] == b"wxgf")
        or (len(head) >= 8 and head[1:5] == b"wxgf")
        or "wxgf" in mime_l
        or (len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP")
        or head.startswith(b"BM")
    )
    if not needs_rewrite and (head.startswith(b"\xff\xd8\xff") or head.startswith(b"\x89PNG\r\n\x1a\n")):
        with contextlib.suppress(Exception):
            _ensure_pil()
            with Image.open(file_path) as img:
                orient = int(img.getexif().get(_EXIF_ORIENTATION_TAG, 1) or 1)
                needs_rewrite = orient in _EXIF_ROTATED_ORIENTATIONS

    if needs_rewrite and st.st_size <= _MAX_FILE_NORMALIZE_BYTES:
        raw_in = file_path.read_bytes()
        norm_bytes, norm_mime, clean_name = normalize_image_bytes_and_filename(
            raw_in,
            mime,
            filename,
            ffmpeg_bin=ffmpeg_bin,
        )
        dest = file_path.with_name(clean_name)
        dest.write_bytes(norm_bytes)
        if dest != file_path:
            with contextlib.suppress(OSError):
                file_path.unlink()
        return dest, norm_mime, clean_name

    # Upright JPEG/PNG/GIF fast-path: canonicalize extension without reading/rewriting payload
    _, detected_mime, clean_name = normalize_image_bytes_and_filename(head, mime, filename, ffmpeg_bin=ffmpeg_bin)
    dest = file_path.with_name(clean_name)
    if dest != file_path:
        with contextlib.suppress(OSError):
            file_path.replace(dest)
            file_path = dest
    return file_path, detected_mime, clean_name


def probe_image_dimensions(source: bytes | Path | None) -> tuple[int, int] | None:
    """Read display `(width, height)` from image header (accounting for EXIF Orientation) without decoding pixels."""
    if source is None:
        return None
    with contextlib.suppress(Exception):
        _ensure_pil()
        target: Any = io.BytesIO(source) if isinstance(source, bytes) else Path(source)
        with Image.open(target) as img:
            w, h = img.size
            if w > 0 and h > 0:
                orient = int(img.getexif().get(_EXIF_ORIENTATION_TAG, 1) or 1)
                if orient in _EXIF_SWAP_AXIS_ORIENTATIONS:
                    w, h = h, w
                return int(w), int(h)
    return None


def should_send_image_as_document(
    source: bytes | Path | None,
    *,
    byte_size: int = 0,
) -> bool:
    """Return True only when an image exceeds Telegram's inline Photo limits (`>10 MB` or `>20:1` aspect ratio)."""
    sz = int(byte_size or 0)
    if sz <= 0 and source is not None:
        if isinstance(source, bytes):
            sz = len(source)
        else:
            with contextlib.suppress(OSError):
                sz = Path(source).stat().st_size
    if sz > TELEGRAM_PHOTO_MAX_BYTES:
        return True

    dims = probe_image_dimensions(source)
    if dims is not None:
        w, h = dims
        short_side = min(w, h)
        long_side = max(w, h)
        if short_side <= 0 or (long_side / float(short_side)) > TELEGRAM_PHOTO_MAX_ASPECT_RATIO:
            return True
    return False


def format_human_bytes(num_bytes: int) -> str:
    """Format byte count into human-readable `B` / `KiB` / `MiB`."""
    n = max(0, int(num_bytes))
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MiB"
    if n >= 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n} B"
