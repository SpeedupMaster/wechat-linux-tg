"""Media transcoding pipeline: SILK v3 -> Opus, animated -> WebM sticker, TG voice/sticker -> WeChat."""
from __future__ import annotations

import asyncio
import io
import shutil
import tempfile
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from PIL import Image

SILK_MAGIC = b"#!SILK_V3"
WECHAT_SILK_PREFIX = b"\x02#!SILK_V3"
SILK_SAMPLE_RATE = 24000
WEBM_MAX_BYTES = 256 * 1024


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
        with tempfile.TemporaryDirectory(prefix="wxbridge_silk_cli_") as tmp:
            tmp_dir = Path(tmp)
            in_path = tmp_dir / "in.silk"
            out_path = tmp_dir / "out.pcm"
            in_path.write_bytes(clean_silk)
            await _run_subprocess([decoder_path, str(in_path), str(out_path), "-Fs_API", str(SILK_SAMPLE_RATE)])
            if not out_path.is_file():
                raise MediaConversionError("silk_decoder did not produce PCM output")
            return out_path.read_bytes()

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


async def animated_to_webm_sticker(
    data: bytes,
    *,
    ffmpeg_bin: str = "ffmpeg",
    max_bytes: int = WEBM_MAX_BYTES,
) -> tuple[bytes, str]:
    """Convert animated GIF/WebP sticker to Telegram VP9 WebM sticker (`<=512px`, `<=3s`, `<=256KiB`).

    Falls back to `(data, "image/gif")` if transcoding fails or exceeds size constraints.
    """
    if not data:
        raise MediaConversionError("Empty animated sticker bytes")
    if data[:4] == b"\x1a\x45\xdf\xa3" and len(data) <= max_bytes:
        return data, "video/webm"

    with tempfile.TemporaryDirectory(prefix="wxbridge_sticker_") as tmp:
        tmp_dir = Path(tmp)
        in_path = tmp_dir / "in.gif"
        out_path = tmp_dir / "out.webm"
        in_path.write_bytes(data)

        vf = (
            "scale=w='if(gte(iw,ih),min(512,iw),-2)':"
            "h='if(gte(iw,ih),-2,min(512,ih))':flags=lanczos,"
            "fps=min(30\\,source_fps)"
        )
        for bitrate in ("260k", "140k"):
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
                vf,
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
                str(out_path),
            ]
            try:
                await _run_subprocess(cmd, timeout=25.0)
            except MediaConversionError:
                return data, "image/gif"
            if out_path.is_file():
                webm = out_path.read_bytes()
                if webm and len(webm) <= max_bytes:
                    return webm, "video/webm"

    return data, "image/gif"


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

    with tempfile.TemporaryDirectory(prefix="wxbridge_voice_") as tmp:
        tmp_dir = Path(tmp)
        in_path = tmp_dir / "voice.ogg"
        out_path = tmp_dir / f"voice.{fmt_clean}"
        in_path.write_bytes(ogg_bytes)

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
        if not out_path.is_file():
            raise MediaConversionError(f"ffmpeg did not write {out_path.name}")
        return out_path.read_bytes(), f"voice.{fmt_clean}"


async def tg_sticker_to_png_or_gif(
    data: bytes,
    mime: str = "image/webp",
    *,
    ffmpeg_bin: str = "ffmpeg",
) -> tuple[bytes, str, str]:
    """Convert Telegram sticker to WeChat-compatible `(bytes, filename, kind)`.

    - Static WebP/PNG/JPEG -> `(png_bytes, "sticker.png", "image")`
    - Animated WebM/GIF/WebP -> `(gif_bytes, "sticker.gif", "sticker")`
    """
    if not data:
        raise MediaConversionError("Empty sticker payload")
    mime_l = (mime or "").lower()

    if mime_l == "image/gif" or data[:6] in (b"GIF87a", b"GIF89a"):
        return data, "sticker.gif", "sticker"

    if "webm" in mime_l or data[:4] == b"\x1a\x45\xdf\xa3":
        with tempfile.TemporaryDirectory(prefix="wxbridge_webm2gif_") as tmp:
            tmp_dir = Path(tmp)
            in_path = tmp_dir / "in.webm"
            out_path = tmp_dir / "out.gif"
            in_path.write_bytes(data)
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
            if not out_path.is_file():
                raise MediaConversionError("ffmpeg failed to convert WebM sticker to GIF")
            return out_path.read_bytes(), "sticker.gif", "sticker"

    # Static or animated WebP / PNG / JPEG via Pillow
    def _convert_image() -> tuple[bytes, str, str]:
        with Image.open(io.BytesIO(data)) as img:
            is_animated = bool(getattr(img, "is_animated", False) and getattr(img, "n_frames", 1) > 1)
            buf = io.BytesIO()
            if is_animated:
                frames: list[Image.Image] = []
                durations: list[int] = []
                for idx in range(getattr(img, "n_frames", 1)):
                    img.seek(idx)
                    frames.append(img.convert("RGBA"))
                    durations.append(int(img.info.get("duration", 66)))
                frames[0].save(
                    buf,
                    format="GIF",
                    save_all=True,
                    append_images=frames[1:],
                    duration=durations,
                    loop=0,
                    disposal=2,
                )
                return buf.getvalue(), "sticker.gif", "sticker"
            img.convert("RGBA").save(buf, format="PNG")
            return buf.getvalue(), "sticker.png", "image"

    try:
        return await asyncio.to_thread(_convert_image)
    except Exception as exc:
        raise MediaConversionError(f"Sticker image conversion failed: {exc}") from exc


def normalize_avatar_jpeg(data: bytes) -> bytes:
    """Re-encode arbitrary avatar bytes into a clean RGB JPEG suitable for Telegram chat photos."""
    with Image.open(io.BytesIO(data)) as img:
        buf = io.BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=90)
        return buf.getvalue()
