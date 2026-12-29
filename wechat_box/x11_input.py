"""X11 XTEST input, root-window PNG capture, and multi-target clipboard helpers."""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import io
import logging
import os
import random
import shutil
import threading
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

from PIL import Image

from wechat_box.protocols import AudioPlayerBackend, X11Backend

logger = logging.getLogger(__name__)

_KEY_ALIASES: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "alt": "alt",
    "shift": "shift",
    "super": "super",
    "meta": "super",
    "return": "Return",
    "enter": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "space",
    "backspace": "BackSpace",
    "delete": "Delete",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
}


class _XWindowAttributes(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_int),
        ("y", ctypes.c_int),
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("border_width", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("visual", ctypes.c_void_p),
        ("root", ctypes.c_ulong),
        ("c_class", ctypes.c_int),
        ("bit_gravity", ctypes.c_int),
        ("win_gravity", ctypes.c_int),
        ("backing_store", ctypes.c_int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", ctypes.c_int),
        ("colormap", ctypes.c_ulong),
        ("map_installed", ctypes.c_int),
        ("map_state", ctypes.c_int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", ctypes.c_int),
        ("screen", ctypes.c_void_p),
    ]


class _XImage(ctypes.Structure):
    _fields_ = [
        ("width", ctypes.c_int),
        ("height", ctypes.c_int),
        ("xoffset", ctypes.c_int),
        ("format", ctypes.c_int),
        ("data", ctypes.c_char_p),
        ("byte_order", ctypes.c_int),
        ("bitmap_unit", ctypes.c_int),
        ("bitmap_bit_order", ctypes.c_int),
        ("bitmap_pad", ctypes.c_int),
        ("depth", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("bits_per_pixel", ctypes.c_int),
        ("red_mask", ctypes.c_ulong),
        ("green_mask", ctypes.c_ulong),
        ("blue_mask", ctypes.c_ulong),
        ("obdata", ctypes.c_void_p),
    ]


_LIBX11_LOCK = threading.Lock()
_LIBX11_CACHE: Any = None


def _get_libx11() -> Any:
    """Lazily load and cache libX11.so.6 with configured ctypes function signatures."""
    global _LIBX11_CACHE
    if _LIBX11_CACHE is not None:
        return _LIBX11_CACHE
    with _LIBX11_LOCK:
        if _LIBX11_CACHE is not None:
            return _LIBX11_CACHE
        libx11 = ctypes.CDLL("libX11.so.6")
        libx11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        libx11.XOpenDisplay.restype = ctypes.c_void_p
        libx11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
        libx11.XDefaultRootWindow.restype = ctypes.c_ulong
        libx11.XGetWindowAttributes.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(_XWindowAttributes),
        ]
        libx11.XGetWindowAttributes.restype = ctypes.c_int
        libx11.XGetImage.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint,
            ctypes.c_uint,
            ctypes.c_ulong,
            ctypes.c_int,
        ]
        libx11.XGetImage.restype = ctypes.POINTER(_XImage)
        libx11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        libx11.XCloseDisplay.restype = ctypes.c_int
        libx11.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
        libx11.XDestroyImage.restype = ctypes.c_int
        _LIBX11_CACHE = libx11
        return libx11


@dataclass(frozen=True)
class JitterConfig:
    """Human-like micro-jitter delay parameters in milliseconds."""

    min_ms: float = 35.0
    max_ms: float = 110.0
    enabled: bool = True


async def micro_jitter(
    min_ms: float = 35.0,
    max_ms: float = 110.0,
    *,
    enabled: bool = True,
) -> float:
    """Sleep for a small randomized duration to mimic natural user input cadence."""
    if not enabled or max_ms <= 0:
        return 0.0
    low = max(0.0, min(min_ms, max_ms))
    high = max(low, max_ms)
    delay_sec = random.uniform(low, high) / 1000.0
    if delay_sec > 0:
        await asyncio.sleep(delay_sec)
    return delay_sec


def normalize_key_name(key: str) -> str:
    clean = key.strip()
    return _KEY_ALIASES.get(clean.lower(), clean)


def path_to_file_uri(path: Path | str) -> str:
    """Convert a local filesystem path into a standards-compliant file:// URI."""
    raw = str(path)
    if raw.startswith("file://"):
        return raw
    p = Path(raw).resolve()
    posix = p.as_posix()
    if not posix.startswith("/"):
        posix = "/" + posix
    return "file://" + quote(posix, safe="/:@")


def format_uri_list(paths: Sequence[Path | str]) -> bytes:
    """Format RFC 2483 text/uri-list clipboard payload."""
    uris = [path_to_file_uri(p) for p in paths]
    return ("\r\n".join(uris) + "\r\n").encode("utf-8")


def format_gnome_copied_files(paths: Sequence[Path | str]) -> bytes:
    """Format x-special/gnome-copied-files clipboard payload ('copy\\nfile:///...')."""
    uris = [path_to_file_uri(p) for p in paths]
    return ("copy\n" + "\n".join(uris)).encode("utf-8")


def build_file_clipboard_payloads(paths: Sequence[Path | str]) -> dict[str, bytes]:
    """Build both text/uri-list and x-special/gnome-copied-files targets for Qt/WeChat 4.x."""
    if not paths:
        raise ValueError("paths must contain at least one file")
    return {
        "text/uri-list": format_uri_list(paths),
        "x-special/gnome-copied-files": format_gnome_copied_files(paths),
    }


def _capture_x11_root_png_ctypes(display: str) -> bytes:
    """Capture the X11 root window directly via cached libX11 + Pillow (no ImageMagick/xwd needed)."""
    libx11 = _get_libx11()
    dpy = libx11.XOpenDisplay(display.encode("utf-8"))
    if not dpy:
        raise RuntimeError(f"Failed to open X11 display {display!r}")
    ximg_ptr = None
    try:
        root = libx11.XDefaultRootWindow(dpy)
        attrs = _XWindowAttributes()
        if not libx11.XGetWindowAttributes(dpy, root, ctypes.byref(attrs)):
            raise RuntimeError(f"XGetWindowAttributes failed on display {display!r}")
        width, height = attrs.width, attrs.height
        all_planes = 0xFFFFFFFF
        z_pixmap = 2
        ximg_ptr = libx11.XGetImage(dpy, root, 0, 0, width, height, all_planes, z_pixmap)
        if not ximg_ptr:
            raise RuntimeError(f"XGetImage failed on display {display!r} ({width}x{height})")
        ximg = ximg_ptr.contents
        raw_size = ximg.bytes_per_line * height
        raw_bytes = ctypes.string_at(ximg.data, raw_size)
        raw_mode = "BGRX" if ximg.bits_per_pixel == 32 else "BGR"
        image = Image.frombuffer("RGB", (width, height), raw_bytes, "raw", raw_mode, ximg.bytes_per_line, 1)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return buf.getvalue()
    finally:
        if ximg_ptr:
            libx11.XDestroyImage(ximg_ptr)
        libx11.XCloseDisplay(dpy)


async def _kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()


class LinuxX11Backend:
    """Linux X11 backend using xdotool, xclip, and libX11/Pillow screenshot capture."""

    def __init__(
        self,
        *,
        display: str = ":1",
        jitter: JitterConfig | None = None,
        type_delay_ms: int = 18,
        cmd_timeout: float = 5.0,
    ) -> None:
        self.display = display
        self.jitter = jitter or JitterConfig()
        self.type_delay_ms = type_delay_ms
        self.cmd_timeout = max(0.05, float(cmd_timeout))

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["DISPLAY"] = self.display
        return env

    async def _run_cmd(
        self,
        cmd: list[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float | None = None,
    ) -> bytes:
        effective_timeout = self.cmd_timeout if timeout is None else max(0.05, float(timeout))
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            env=self._env(),
            stdin=asyncio.subprocess.PIPE if input_bytes is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=input_bytes),
                timeout=effective_timeout,
            )
        except TimeoutError:
            await _kill_and_reap(proc)
            raise TimeoutError(
                f"X11 command {' '.join(cmd)} timed out after {effective_timeout:.2f}s"
            ) from None
        if proc.returncode != 0:
            raise RuntimeError(
                f"Command {' '.join(cmd)} failed (rc={proc.returncode}): {stderr.decode(errors='replace').strip()}"
            )
        return stdout

    async def _set_xclip(
        self,
        target: str,
        payload: bytes,
        *,
        selection: str = "clipboard",
        timeout: float | None = None,
    ) -> None:
        # Redirect stdout/stderr to DEVNULL because xclip forks a background selection owner
        # that inherits open pipes and would otherwise block communicate().
        effective_timeout = self.cmd_timeout if timeout is None else max(0.05, float(timeout))
        proc = await asyncio.create_subprocess_exec(
            "xclip",
            "-selection",
            selection,
            "-target",
            target,
            "-in",
            env=self._env(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async def _feed_and_wait() -> int:
                assert proc.stdin is not None
                proc.stdin.write(payload)
                await proc.stdin.drain()
                proc.stdin.close()
                return await proc.wait()

            rc = await asyncio.wait_for(_feed_and_wait(), timeout=effective_timeout)
        except TimeoutError:
            await _kill_and_reap(proc)
            raise TimeoutError(
                f"xclip -target {target} timed out after {effective_timeout:.2f}s"
            ) from None
        if rc != 0:
            raise RuntimeError(f"xclip -target {target} failed with rc={rc}")

    async def set_clipboard_text(self, text: str) -> None:
        await self._set_xclip("UTF8_STRING", text.encode("utf-8"))

    async def set_clipboard_png(self, png_bytes: bytes) -> None:
        await self._set_xclip("image/png", png_bytes)

    async def set_clipboard_files(self, paths: Sequence[Path | str]) -> None:
        payloads = build_file_clipboard_payloads(paths)
        # Qt6 / WeChat 4.x resolves pasted file lists from text/uri-list (and x-special/gnome-copied-files).
        # Populate primary with gnome-copied-files and clipboard with text/uri-list, or gnome-copied-files
        # when specifically needed; both formats are standard across Qt/GTK file paste handlers.
        await self._set_xclip("x-special/gnome-copied-files", payloads["x-special/gnome-copied-files"], selection="primary")
        await self._set_xclip("text/uri-list", payloads["text/uri-list"], selection="clipboard")

    async def hotkey(self, *keys: str) -> None:
        combo = "+".join(normalize_key_name(k) for k in keys if k.strip())
        if not combo:
            return
        await self._run_cmd(["xdotool", "key", "--clearmodifiers", combo])
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def key_press(self, key: str) -> None:
        mapped = normalize_key_name(key)
        await self._run_cmd(["xdotool", "key", "--clearmodifiers", mapped])
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def type_text(self, text: str) -> None:
        if not text:
            return
        await self._run_cmd(
            ["xdotool", "type", "--clearmodifiers", "--delay", str(self.type_delay_ms), "--", text]
        )
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        await self._run_cmd(
            [
                "xdotool",
                "mousemove",
                "--sync",
                str(int(x)),
                str(int(y)),
                "click",
                "--repeat",
                str(max(1, int(clicks))),
                str(int(button)),
            ]
        )
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        await self._run_cmd(
            [
                "xdotool",
                "mousemove",
                "--sync",
                str(int(x)),
                str(int(y)),
                "mousedown",
                str(int(button)),
            ]
        )

    async def mouse_up(self, *, button: int = 1) -> None:
        await self._run_cmd(["xdotool", "mouseup", str(int(button))])

    async def key_down(self, key: str) -> None:
        mapped = normalize_key_name(key)
        await self._run_cmd(["xdotool", "keydown", mapped])

    async def key_up(self, key: str) -> None:
        mapped = normalize_key_name(key)
        await self._run_cmd(["xdotool", "keyup", mapped])

    async def capture_screen_png(self) -> bytes:
        if shutil.which("import"):
            return await self._run_cmd(["import", "-window", "root", "png:-"])
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, _capture_x11_root_png_ctypes, self.display)


def _wav_duration_seconds(wav_path: Path) -> float:
    with contextlib.suppress(wave.Error, EOFError, OSError):
        with wave.open(str(wav_path), "rb") as wf:
            rate = wf.getframerate()
            frames = wf.getnframes()
            if rate > 0 and frames > 0:
                return frames / float(rate)
    return 0.0


class PulseAudioPlayer:
    """Streams a 16kHz PCM WAV file into the PulseAudio virtual null-sink at 1:1 cadence."""

    def __init__(
        self,
        *,
        sink_name: str = "wx_spk",
        paplay_bin: str = "paplay",
        cmd_timeout: float | None = None,
    ) -> None:
        self.sink_name = sink_name
        self.paplay_bin = paplay_bin
        self.cmd_timeout = cmd_timeout

    def is_available(self) -> bool:
        return shutil.which(self.paplay_bin) is not None

    async def play_wav(self, wav_path: Path, *, timeout: float | None = None) -> None:
        exe = shutil.which(self.paplay_bin)
        if exe is None:
            raise RuntimeError(f"PulseAudio player binary {self.paplay_bin!r} is not installed")
        if timeout is not None:
            effective_timeout = max(0.05, float(timeout))
        elif self.cmd_timeout is not None:
            effective_timeout = max(0.05, float(self.cmd_timeout))
        else:
            duration = await asyncio.to_thread(_wav_duration_seconds, Path(wav_path))
            effective_timeout = max(15.0, duration + 10.0)

        proc = await asyncio.create_subprocess_exec(
            exe,
            f"--device={self.sink_name}",
            str(wav_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=effective_timeout)
        except TimeoutError:
            await _kill_and_reap(proc)
            raise TimeoutError(
                f"paplay timed out after {effective_timeout:.2f}s playing {wav_path.name}"
            ) from None
        if proc.returncode != 0:
            raise RuntimeError(
                f"paplay failed (rc={proc.returncode}): {stderr.decode(errors='replace').strip()}"
            )


__all__ = [
    "AudioPlayerBackend",
    "JitterConfig",
    "LinuxX11Backend",
    "PulseAudioPlayer",
    "X11Backend",
    "build_file_clipboard_payloads",
    "format_gnome_copied_files",
    "format_uri_list",
    "micro_jitter",
    "normalize_key_name",
    "path_to_file_uri",
]
