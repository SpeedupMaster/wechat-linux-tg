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
import time
import wave
from collections.abc import Callable, Mapping, Sequence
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
        ("data", ctypes.c_void_p),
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
        libx11.XDefaultScreen.argtypes = [ctypes.c_void_p]
        libx11.XDefaultScreen.restype = ctypes.c_int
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
        libx11.XStringToKeysym.argtypes = [ctypes.c_char_p]
        libx11.XStringToKeysym.restype = ctypes.c_ulong
        libx11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        libx11.XKeysymToKeycode.restype = ctypes.c_ubyte
        libx11.XFlush.argtypes = [ctypes.c_void_p]
        libx11.XFlush.restype = ctypes.c_int
        libx11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        libx11.XSync.restype = ctypes.c_int
        libx11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        libx11.XCloseDisplay.restype = ctypes.c_int
        libx11.XDestroyImage.argtypes = [ctypes.POINTER(_XImage)]
        libx11.XDestroyImage.restype = ctypes.c_int
        _LIBX11_CACHE = libx11
        return libx11


_LIBXTST_LOCK = threading.Lock()
_LIBXTST_CACHE: Any = None
_LIBXTST_UNAVAILABLE = False

_KEYSYM_NAMES: dict[str, str] = {
    "ctrl": "Control_L",
    "alt": "Alt_L",
    "shift": "Shift_L",
    "super": "Super_L",
    "Return": "Return",
    "Escape": "Escape",
    "Tab": "Tab",
    "space": "space",
    "BackSpace": "BackSpace",
    "Delete": "Delete",
    "Home": "Home",
    "End": "End",
    "Up": "Up",
    "Down": "Down",
    "Left": "Left",
    "Right": "Right",
}

_ASCII_CHAR_KEYSYMS: dict[str, tuple[str, bool]] = {
    " ": ("space", False),
    "@": ("at", False),
    ".": ("period", False),
    ",": ("comma", False),
    "-": ("minus", False),
    "_": ("underscore", False),
    "/": ("slash", False),
    "\\": ("backslash", False),
    ":": ("colon", False),
    ";": ("semicolon", False),
    "'": ("apostrophe", False),
    '"': ("quotedbl", False),
    "+": ("plus", False),
    "=": ("equal", False),
    "(": ("parenleft", False),
    ")": ("parenright", False),
    "[": ("bracketleft", False),
    "]": ("bracketright", False),
}


def _get_libxtst() -> Any | None:
    """Lazily load and cache libXtst.so.6 for XTestFake* input events, or None if unavailable."""
    global _LIBXTST_CACHE, _LIBXTST_UNAVAILABLE
    if _LIBXTST_UNAVAILABLE:
        return None
    if _LIBXTST_CACHE is not None:
        return _LIBXTST_CACHE
    with _LIBXTST_LOCK:
        if _LIBXTST_UNAVAILABLE:
            return None
        if _LIBXTST_CACHE is not None:
            return _LIBXTST_CACHE
        try:
            libxtst = ctypes.CDLL("libXtst.so.6")
            libxtst.XTestFakeMotionEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_ulong,
            ]
            libxtst.XTestFakeMotionEvent.restype = ctypes.c_int
            libxtst.XTestFakeButtonEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_ulong,
            ]
            libxtst.XTestFakeButtonEvent.restype = ctypes.c_int
            libxtst.XTestFakeKeyEvent.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_ulong,
            ]
            libxtst.XTestFakeKeyEvent.restype = ctypes.c_int
            _LIBXTST_CACHE = libxtst
            return libxtst
        except OSError:
            _LIBXTST_UNAVAILABLE = True
            return None


def parse_geometry_viewport(geometry: str, *, default: tuple[int, int] = (1280, 800)) -> tuple[int, int]:
    """Parse an `'WxH'` geometry string (e.g. `'1280x800'`) into `(width, height)`."""
    raw = (geometry or "").strip().lower()
    if "x" not in raw:
        return default
    w_s, _, h_s = raw.partition("x")
    h_s = h_s.split("+", 1)[0].split("-", 1)[0]
    try:
        w = int(w_s.strip())
        h = int(h_s.strip())
        if w > 0 and h > 0:
            return (w, h)
    except ValueError:
        pass
    return default


def clamp_viewport_coords(x: int, y: int, viewport: tuple[int, int]) -> tuple[int, int]:
    """Clamp `(x, y)` strictly within `[0..width-1, 0..height-1]` to prevent X11 sync deadlocks."""
    max_x = max(1, int(viewport[0])) - 1
    max_y = max(1, int(viewport[1])) - 1
    return (max(0, min(int(x), max_x)), max(0, min(int(y), max_y)))


class _XTestDriver:
    """Thread-safe in-process X11 XTEST driver eliminating `xdotool` subprocess forks & `--sync` hangs."""

    def __init__(self, display: str, *, fallback_viewport: tuple[int, int] = (1280, 800)) -> None:
        self._display = display
        self._fallback_viewport = fallback_viewport
        self._lock = threading.Lock()
        self._dpy: int | None = None
        self._screen: int = 0
        self._viewport: tuple[int, int] = fallback_viewport

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def _close_locked(self) -> None:
        if self._dpy:
            with contextlib.suppress(Exception):
                _get_libx11().XCloseDisplay(self._dpy)
            self._dpy = None

    def _ensure_open_locked(self) -> tuple[Any, Any, int] | None:
        libxtst = _get_libxtst()
        if libxtst is None:
            return None
        try:
            libx11 = _get_libx11()
        except OSError:
            return None
        if not self._dpy:
            dpy = libx11.XOpenDisplay(self._display.encode("utf-8"))
            if not dpy:
                return None
            self._dpy = int(dpy)
            self._screen = int(libx11.XDefaultScreen(self._dpy))
            self._refresh_viewport_locked(libx11, self._dpy)
        return libx11, libxtst, self._dpy

    def _refresh_viewport_locked(self, libx11: Any, dpy: int) -> tuple[int, int]:
        """Query the live X11 root window dimensions so RandR / noVNC resizes never leave stale clamping bounds."""
        root = libx11.XDefaultRootWindow(dpy)
        attrs = _XWindowAttributes()
        if libx11.XGetWindowAttributes(dpy, root, ctypes.byref(attrs)):
            if attrs.width > 0 and attrs.height > 0:
                self._viewport = (int(attrs.width), int(attrs.height))
        return self._viewport

    def get_viewport(self) -> tuple[int, int]:
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is not None:
                libx11, _libxtst, dpy = handles
                return self._refresh_viewport_locked(libx11, dpy)
            return self._fallback_viewport

    def _resolve_keycode_locked(self, libx11: Any, dpy: int, key: str) -> tuple[int, bool]:
        mapped = normalize_key_name(key)
        sym_name = _KEYSYM_NAMES.get(mapped)
        need_shift = False
        if sym_name is None:
            if len(mapped) == 1 and mapped.isascii():
                if mapped.isupper():
                    sym_name = mapped.lower()
                    need_shift = True
                elif mapped.isalnum():
                    sym_name = mapped
                elif mapped in _ASCII_CHAR_KEYSYMS:
                    sym_name, need_shift = _ASCII_CHAR_KEYSYMS[mapped]
                else:
                    sym_name = mapped
            else:
                sym_name = mapped
        keysym = int(libx11.XStringToKeysym(sym_name.encode("ascii", errors="ignore")))
        if keysym == 0:
            return 0, False
        keycode = int(libx11.XKeysymToKeycode(dpy, keysym))
        if keycode == 0 and mapped in _ASCII_CHAR_KEYSYMS and len(mapped) == 1:
            # Some X keymaps bind '@'/'_' as Shifted digit/minus; let caller fallback cleanly if needed
            return 0, False
        return keycode, need_shift

    def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> bool:
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            vp = self._refresh_viewport_locked(libx11, dpy)
            cx, cy = clamp_viewport_coords(x, y, vp)
            btn = max(1, int(button))
            reps = max(1, int(clicks))
            try:
                if not libxtst.XTestFakeMotionEvent(dpy, self._screen, cx, cy, 0):
                    return False
                libx11.XFlush(dpy)
                time.sleep(0.008)
                for idx in range(reps):
                    if not libxtst.XTestFakeButtonEvent(dpy, btn, 1, 0):
                        return False
                    libx11.XFlush(dpy)
                    time.sleep(0.012)
                    if not libxtst.XTestFakeButtonEvent(dpy, btn, 0, 0):
                        return False
                    if idx + 1 < reps:
                        libx11.XFlush(dpy)
                        time.sleep(0.015)
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False

    def move_mouse(self, x: int, y: int) -> bool:
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            vp = self._refresh_viewport_locked(libx11, dpy)
            cx, cy = clamp_viewport_coords(x, y, vp)
            try:
                if not libxtst.XTestFakeMotionEvent(dpy, self._screen, cx, cy, 0):
                    return False
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False

    def mouse_down(self, x: int, y: int, *, button: int = 1) -> bool:
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            vp = self._refresh_viewport_locked(libx11, dpy)
            cx, cy = clamp_viewport_coords(x, y, vp)
            try:
                if not libxtst.XTestFakeMotionEvent(dpy, self._screen, cx, cy, 0):
                    return False
                libx11.XFlush(dpy)
                time.sleep(0.008)
                if not libxtst.XTestFakeButtonEvent(dpy, max(1, int(button)), 1, 0):
                    return False
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False

    def mouse_up(self, *, button: int = 1) -> bool:
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            try:
                if not libxtst.XTestFakeButtonEvent(dpy, max(1, int(button)), 0, 0):
                    return False
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False

    def key_press(self, key: str) -> bool:
        return self.hotkey([key])

    def key_down(self, key: str) -> bool:
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            kc, _ = self._resolve_keycode_locked(libx11, dpy, key)
            if kc == 0:
                return False
            try:
                if not libxtst.XTestFakeKeyEvent(dpy, kc, 1, 0):
                    return False
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False

    def key_up(self, key: str) -> bool:
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            kc, _ = self._resolve_keycode_locked(libx11, dpy, key)
            if kc == 0:
                return False
            try:
                if not libxtst.XTestFakeKeyEvent(dpy, kc, 0, 0):
                    return False
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False

    def hotkey(self, keys: Sequence[str]) -> bool:
        clean_keys = [normalize_key_name(k) for k in keys if k.strip()]
        if not clean_keys:
            return True
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            keycodes: list[int] = []
            shift_kc, _ = self._resolve_keycode_locked(libx11, dpy, "shift")
            for k in clean_keys:
                kc, need_shift = self._resolve_keycode_locked(libx11, dpy, k)
                if kc == 0:
                    return False
                if need_shift and shift_kc and shift_kc not in keycodes:
                    keycodes.append(shift_kc)
                keycodes.append(kc)
            try:
                for kc in keycodes:
                    if not libxtst.XTestFakeKeyEvent(dpy, kc, 1, 0):
                        return False
                for kc in reversed(keycodes):
                    if not libxtst.XTestFakeKeyEvent(dpy, kc, 0, 0):
                        return False
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False

    def type_text(self, text: str, *, delay_ms: int = 18) -> bool:
        if not text or not text.isascii():
            return False
        with self._lock:
            handles = self._ensure_open_locked()
            if handles is None:
                return False
            libx11, libxtst, dpy = handles
            shift_kc, _ = self._resolve_keycode_locked(libx11, dpy, "shift")
            plan: list[tuple[int, bool]] = []
            for ch in text:
                kc, need_shift = self._resolve_keycode_locked(libx11, dpy, ch)
                if kc == 0 or (need_shift and shift_kc == 0):
                    return False
                plan.append((kc, need_shift))
            step_delay = max(0.0, float(delay_ms) / 1000.0)
            try:
                for idx, (kc, need_shift) in enumerate(plan):
                    if need_shift:
                        libxtst.XTestFakeKeyEvent(dpy, shift_kc, 1, 0)
                    libxtst.XTestFakeKeyEvent(dpy, kc, 1, 0)
                    libxtst.XTestFakeKeyEvent(dpy, kc, 0, 0)
                    if need_shift:
                        libxtst.XTestFakeKeyEvent(dpy, shift_kc, 0, 0)
                    libx11.XFlush(dpy)
                    if idx + 1 < len(plan) and step_delay > 0:
                        time.sleep(step_delay)
                libx11.XSync(dpy, 0)
                return True
            except Exception:
                self._close_locked()
                return False


@dataclass(frozen=True)
class JitterConfig:
    """Human-like single-layer micro-jitter delay parameters in milliseconds."""

    min_ms: float = 25.0
    max_ms: float = 55.0
    enabled: bool = True


async def micro_jitter(
    min_ms: float = 25.0,
    max_ms: float = 55.0,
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


def _resolve_ximage_raw_mode(
    bits_per_pixel: int,
    *,
    byte_order: int = 0,
    red_mask: int = 0xFF0000,
    blue_mask: int = 0x0000FF,
) -> str:
    """Resolve Pillow raw pixel decoder mode from XImage bpp, endianness, and channel masks."""
    if bits_per_pixel == 32:
        if byte_order == 1:  # MSBFirst
            if red_mask == 0xFF0000 and blue_mask == 0x0000FF:
                return "XRGB"
            if red_mask == 0x0000FF and blue_mask == 0xFF0000:
                return "XBGR"
            return "XRGB"
        if red_mask == 0x0000FF and blue_mask == 0xFF0000:
            return "RGBX"
        return "BGRX"
    if red_mask == 0x0000FF and blue_mask == 0xFF0000:
        return "RGB"
    return "BGR"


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
        width, height = int(attrs.width), int(attrs.height)
        if width <= 0 or height <= 0:
            raise RuntimeError(f"Invalid X11 root dimensions {width}x{height} on display {display!r}")
        with contextlib.suppress(Exception):
            libx11.XSync(dpy, 0)
        all_planes = 0xFFFFFFFF
        z_pixmap = 2
        ximg_ptr = libx11.XGetImage(dpy, root, 0, 0, width, height, all_planes, z_pixmap)
        if not ximg_ptr:
            raise RuntimeError(f"XGetImage failed on display {display!r} ({width}x{height})")
        ximg = ximg_ptr.contents
        if not ximg.data or ximg.bytes_per_line <= 0:
            raise RuntimeError(f"XGetImage returned empty pixel buffer on display {display!r}")
        raw_size = int(ximg.bytes_per_line) * height
        raw_bytes = ctypes.string_at(int(ximg.data), raw_size)
        raw_mode = _resolve_ximage_raw_mode(
            int(ximg.bits_per_pixel),
            byte_order=int(ximg.byte_order),
            red_mask=int(ximg.red_mask),
            blue_mask=int(ximg.blue_mask),
        )
        image = Image.frombuffer("RGB", (width, height), raw_bytes, "raw", raw_mode, int(ximg.bytes_per_line), 1)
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
    """Linux X11 backend using in-process `libXtst` (with `xdotool` fallback), `xclip`, and `libX11` screenshots."""

    def __init__(
        self,
        *,
        display: str = ":1",
        jitter: JitterConfig | None = None,
        type_delay_ms: int = 18,
        cmd_timeout: float = 5.0,
        viewport: tuple[int, int] = (1280, 800),
        use_xtest: bool = True,
        xtest_driver: Any | None = None,
    ) -> None:
        self.display = display
        self.jitter = jitter or JitterConfig()
        self.type_delay_ms = type_delay_ms
        self.cmd_timeout = max(0.05, float(cmd_timeout))
        self._viewport = (max(1, int(viewport[0])), max(1, int(viewport[1])))
        if xtest_driver is not None:
            self._xtest: Any | None = xtest_driver
        elif use_xtest:
            self._xtest = _XTestDriver(display, fallback_viewport=self._viewport)
        else:
            self._xtest = None

    @property
    def viewport(self) -> tuple[int, int]:
        return self._effective_viewport()

    @viewport.setter
    def viewport(self, value: tuple[int, int]) -> None:
        self._viewport = (max(1, int(value[0])), max(1, int(value[1])))

    def close(self) -> None:
        if self._xtest is not None and hasattr(self._xtest, "close"):
            with contextlib.suppress(Exception):
                self._xtest.close()

    def _effective_viewport(self) -> tuple[int, int]:
        if self._xtest is not None and hasattr(self._xtest, "get_viewport"):
            with contextlib.suppress(Exception):
                vp = self._xtest.get_viewport()
                if isinstance(vp, tuple) and len(vp) == 2 and vp[0] > 0 and vp[1] > 0:
                    live = (int(vp[0]), int(vp[1]))
                    self._viewport = live
                    return live
        return self._viewport

    def _clamp_coords(self, x: int, y: int) -> tuple[int, int]:
        vp = self._effective_viewport()
        cx, cy = clamp_viewport_coords(x, y, vp)
        if (cx, cy) != (int(x), int(y)):
            logger.warning("Clamped X11 target coords (%d, %d) -> (%d, %d) within viewport %s", x, y, cx, cy, vp)
        return cx, cy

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
        clean = [normalize_key_name(k) for k in keys if k.strip()]
        if not clean:
            return
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(await asyncio.to_thread(self._xtest.hotkey, clean))
        if not used_xtest:
            combo = "+".join(clean)
            await self._run_cmd(["xdotool", "key", "--clearmodifiers", combo])
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def key_press(self, key: str) -> None:
        mapped = normalize_key_name(key)
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(await asyncio.to_thread(self._xtest.key_press, mapped))
        if not used_xtest:
            await self._run_cmd(["xdotool", "key", "--clearmodifiers", mapped])
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def type_text(self, text: str) -> None:
        if not text:
            return
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(
                await asyncio.to_thread(self._xtest.type_text, text, delay_ms=self.type_delay_ms)
            )
        if not used_xtest:
            await self._run_cmd(
                ["xdotool", "type", "--clearmodifiers", "--delay", str(self.type_delay_ms), "--", text]
            )
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None:
        cx, cy = self._clamp_coords(x, y)
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(
                await asyncio.to_thread(
                    self._xtest.click,
                    cx,
                    cy,
                    button=int(button),
                    clicks=max(1, int(clicks)),
                )
            )
        if not used_xtest:
            await self._run_cmd(
                [
                    "xdotool",
                    "mousemove",
                    "--sync",
                    str(cx),
                    str(cy),
                    "click",
                    "--repeat",
                    str(max(1, int(clicks))),
                    str(int(button)),
                ]
            )
        await micro_jitter(self.jitter.min_ms, self.jitter.max_ms, enabled=self.jitter.enabled)

    async def move_mouse(self, x: int, y: int) -> None:
        """Park the X11 mouse pointer without clicking (e.g. so Qt auto-hides VoIP hover HUD)."""
        cx, cy = self._clamp_coords(x, y)
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(await asyncio.to_thread(self._xtest.move_mouse, cx, cy))
        if not used_xtest:
            await self._run_cmd(["xdotool", "mousemove", "--sync", str(cx), str(cy)])

    async def list_visible_windows(self) -> dict[str, tuple[str, tuple[int, int, int, int]]]:
        """Return `{wid: (window_title, (x, y, w, h))}` for currently visible X11 windows via `xdotool`."""
        if not shutil.which("xdotool"):
            return {}
        wids: list[str] = []
        seen_wids: set[str] = set()
        for search_flag in ("--class", "--name"):
            with contextlib.suppress(Exception):
                raw_ids = await self._run_cmd(["xdotool", "search", "--onlyvisible", search_flag, "."])
                for line in raw_ids.decode(errors="ignore").splitlines():
                    wid = line.strip()
                    if wid.isdigit() and wid not in seen_wids:
                        seen_wids.add(wid)
                        wids.append(wid)
        if not wids:
            return {}
        out: dict[str, tuple[str, tuple[int, int, int, int]]] = {}
        for wid in wids:
            title = ""
            with contextlib.suppress(Exception):
                t_raw = await self._run_cmd(["xdotool", "getwindowname", wid])
                title = t_raw.decode("utf-8", errors="replace").strip()
            geom = (0, 0, 0, 0)
            with contextlib.suppress(Exception):
                g_out = await self._run_cmd(["xdotool", "getwindowgeometry", "--shell", wid])
                kv: dict[str, int] = {}
                for row in g_out.decode(errors="ignore").splitlines():
                    if "=" in row:
                        k, _, v = row.partition("=")
                        with contextlib.suppress(ValueError):
                            kv[k.strip().upper()] = int(v.strip())
                geom = (
                    kv.get("X", 0),
                    kv.get("Y", 0),
                    kv.get("WIDTH", 0),
                    kv.get("HEIGHT", 0),
                )
            out[wid] = (title, geom)
        return out

    async def close_window(self, wid: str) -> bool:
        """Send ICCCM `WM_DELETE_WINDOW` to a specific X11 window ID via `xdotool windowclose`."""
        clean_wid = (wid or "").strip()
        if not clean_wid.isdigit() or not shutil.which("xdotool"):
            return False
        try:
            await self._run_cmd(["xdotool", "windowclose", clean_wid])
            return True
        except Exception:
            return False

    async def _find_voip_x11_window(
        self,
        bounds: tuple[int, int, int, int],
    ) -> tuple[str, tuple[int, int, int, int]] | None:
        """Locate the standalone X11 VoIP window ID matching `bounds` (never returning the sole main window)."""
        if not shutil.which("xdotool"):
            return None
        try:
            raw_ids = await self._run_cmd(["xdotool", "search", "--onlyvisible", "--class", "wechat"])
        except Exception:
            return None
        wids = [line.strip() for line in raw_ids.decode(errors="ignore").splitlines() if line.strip().isdigit()]
        if len(wids) < 2:
            # Never resize or move when only the single main WeChat chat window is mapped!
            return None

        vp_w, vp_h = self._effective_viewport()
        bx, by, bw, bh = bounds
        has_specific_bounds = (
            bw >= 64
            and bh >= 64
            and not (bx <= 8 and by <= 8 and bw >= (vp_w - 24) and bh >= (vp_h - 24))
        )

        win_entries: list[tuple[str, tuple[int, int, int, int], bool]] = []
        for wid in wids:
            try:
                g_out = await self._run_cmd(["xdotool", "getwindowgeometry", "--shell", wid])
            except Exception:
                continue
            kv: dict[str, int] = {}
            for row in g_out.decode(errors="ignore").splitlines():
                if "=" in row:
                    k, _, v = row.partition("=")
                    with contextlib.suppress(ValueError):
                        kv[k.strip().upper()] = int(v.strip())
            wx, wy = kv.get("X", -1), kv.get("Y", -1)
            ww, wh = kv.get("WIDTH", 0), kv.get("HEIGHT", 0)
            if ww < 64 or wh < 64:
                continue
            win_is_fullscreen = wx <= 8 and wy <= 8 and ww >= (vp_w - 24) and wh >= (vp_h - 24)
            win_entries.append((wid, (wx, wy, ww, wh), win_is_fullscreen))

        if not win_entries:
            return None

        non_fullscreen = [(wid, geom) for wid, geom, is_fs in win_entries if not is_fs]
        if non_fullscreen:
            if not has_specific_bounds:
                return non_fullscreen[-1]
            best_wid, best_geom = min(
                non_fullscreen,
                key=lambda item: (
                    abs(item[1][0] - bx)
                    + abs(item[1][1] - by)
                    + abs(item[1][2] - bw)
                    + abs(item[1][3] - bh)
                ),
            )
            return best_wid, best_geom

        # All visible windows are fullscreen (e.g. Openbox accidentally maximized a secondary VoIP window):
        # prefer a window whose X11 title matches VoIP hints, otherwise pick the secondary (`wids[-1]`) window.
        voip_title_hints = ("voip", "通话", "通話", "来电", "來電", "call", "语音聊天", "视频聊天")
        for wid, geom, _ in reversed(win_entries):
            with contextlib.suppress(Exception):
                t_raw = await self._run_cmd(["xdotool", "getwindowname", wid])
                title_l = t_raw.decode("utf-8", errors="replace").strip().lower()
                if any(h in title_l for h in voip_title_hints):
                    return wid, geom
        if len(win_entries) >= 2:
            return win_entries[-1][0], win_entries[-1][1]
        return None

    async def raise_voip_window(
        self,
        bounds: tuple[int, int, int, int] = (0, 0, 0, 0),
    ) -> tuple[int, int, int, int] | None:
        """Pin a standalone WeChat VoIP window/banner `ABOVE`, raise & activate it without resizing."""
        found = await self._find_voip_x11_window(bounds)
        if found is None:
            return None
        best_wid, best_geom = found
        try:
            await self._run_cmd(
                [
                    "xdotool",
                    "windowstate",
                    "--add",
                    "ABOVE",
                    best_wid,
                    "windowraise",
                    best_wid,
                    "windowactivate",
                    best_wid,
                ]
            )
            return best_geom
        except Exception:
            with contextlib.suppress(Exception):
                await self._run_cmd(
                    [
                        "xdotool",
                        "windowstate",
                        "--add",
                        "ABOVE",
                        best_wid,
                        "windowraise",
                        best_wid,
                    ]
                )
                return best_geom
            return None

    async def configure_voip_window(
        self,
        bounds: tuple[int, int, int, int],
        target_width: int,
        target_height: int,
    ) -> tuple[int, int, int, int] | None:
        """Unmaximize, pin ABOVE, and dock a standalone WeChat VoIP window to top-right via `xdotool`."""
        found = await self._find_voip_x11_window(bounds)
        if found is None:
            return None
        best_wid, _ = found
        vp_w, vp_h = self._effective_viewport()
        tw = max(128, min(vp_w, int(target_width) - (int(target_width) % 2)))
        th = max(128, min(vp_h, int(target_height) - (int(target_height) % 2)))
        margin_x = 8 if (vp_w - tw) >= 16 else 0
        margin_y = 8 if (vp_h - th) >= 16 else 0
        tx = max(0, vp_w - tw - margin_x)
        ty = max(0, min(margin_y, vp_h - th))
        try:
            await self._run_cmd(
                [
                    "xdotool",
                    "windowstate",
                    "--remove",
                    "MAXIMIZED_VERT",
                    "--remove",
                    "MAXIMIZED_HORZ",
                    "--add",
                    "ABOVE",
                    best_wid,
                    "windowsize",
                    best_wid,
                    str(tw),
                    str(th),
                    "windowmove",
                    best_wid,
                    str(tx),
                    str(ty),
                    "windowraise",
                    best_wid,
                ]
            )
            return (tx, ty, tw, th)
        except Exception:
            return None

    async def relocate_voip_window(
        self,
        bounds: tuple[int, int, int, int],
        avoid_bounds: tuple[int, int, int, int],
    ) -> tuple[int, int, int, int] | None:
        """Slide an active standalone VoIP window to an alternative corner away from `avoid_bounds` while keeping ABOVE."""
        found = await self._find_voip_x11_window(bounds)
        if found is None:
            return None
        best_wid, (_wx, _wy, ww, wh) = found
        vp_w, vp_h = self._effective_viewport()
        eff_w = ww if ww >= 64 else max(128, int(bounds[2]))
        eff_h = wh if wh >= 64 else max(128, int(bounds[3]))
        margin_x = 8 if (vp_w - eff_w) >= 16 else 0
        margin_y = 8 if (vp_h - eff_h) >= 16 else 0
        left_x = margin_x
        right_x = max(0, vp_w - eff_w - margin_x)
        top_y = margin_y
        bot_y = max(0, vp_h - eff_h - margin_y)

        ax, ay, aw, ah = avoid_bounds
        avoid_cx = ax + (aw // 2)
        if avoid_cx >= (vp_w // 2):
            corners = [(left_x, top_y), (left_x, bot_y), (right_x, bot_y), (right_x, top_y)]
        else:
            corners = [(right_x, top_y), (right_x, bot_y), (left_x, bot_y), (left_x, top_y)]

        pad = 6
        al, at, ar, ab = ax - pad, ay - pad, ax + aw + pad, ay + ah + pad
        chosen_xy = corners[0]
        best_overlap = 10**12
        for cx, cy in corners:
            ov_w = max(0, min(cx + eff_w, ar) - max(cx, al))
            ov_h = max(0, min(cy + eff_h, ab) - max(cy, at))
            overlap = ov_w * ov_h
            if overlap == 0:
                chosen_xy = (cx, cy)
                break
            if overlap < best_overlap:
                best_overlap = overlap
                chosen_xy = (cx, cy)

        nx, ny = chosen_xy
        try:
            await self._run_cmd(
                [
                    "xdotool",
                    "windowstate",
                    "--add",
                    "ABOVE",
                    best_wid,
                    "windowmove",
                    best_wid,
                    str(nx),
                    str(ny),
                    "windowraise",
                    best_wid,
                ]
            )
            return (nx, ny, eff_w, eff_h)
        except Exception:
            return None

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None:
        cx, cy = self._clamp_coords(x, y)
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(await asyncio.to_thread(self._xtest.mouse_down, cx, cy, button=int(button)))
        if not used_xtest:
            await self._run_cmd(
                [
                    "xdotool",
                    "mousemove",
                    "--sync",
                    str(cx),
                    str(cy),
                    "mousedown",
                    str(int(button)),
                ]
            )

    async def mouse_up(self, *, button: int = 1) -> None:
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(await asyncio.to_thread(self._xtest.mouse_up, button=int(button)))
        if not used_xtest:
            await self._run_cmd(["xdotool", "mouseup", str(int(button))])

    async def key_down(self, key: str) -> None:
        mapped = normalize_key_name(key)
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(await asyncio.to_thread(self._xtest.key_down, mapped))
        if not used_xtest:
            await self._run_cmd(["xdotool", "keydown", mapped])

    async def key_up(self, key: str) -> None:
        mapped = normalize_key_name(key)
        used_xtest = False
        if self._xtest is not None:
            used_xtest = bool(await asyncio.to_thread(self._xtest.key_up, mapped))
        if not used_xtest:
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
        ready_fn: Callable[[], bool] | None = None,
        env_fn: Callable[[], Mapping[str, str] | None] | None = None,
    ) -> None:
        self.sink_name = sink_name
        self.paplay_bin = paplay_bin
        self.cmd_timeout = cmd_timeout
        self._ready_fn = ready_fn
        self._env_fn = env_fn

    def is_available(self) -> bool:
        if shutil.which(self.paplay_bin) is None:
            return False
        if self._ready_fn is not None and not self._ready_fn():
            return False
        return True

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

        run_env: dict[str, str] | None = None
        if self._env_fn is not None:
            extra_env = self._env_fn()
            if extra_env:
                run_env = {**os.environ, **extra_env}

        proc = await asyncio.create_subprocess_exec(
            exe,
            f"--device={self.sink_name}",
            str(wav_path),
            env=run_env,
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
    "clamp_viewport_coords",
    "format_gnome_copied_files",
    "format_uri_list",
    "micro_jitter",
    "normalize_key_name",
    "parse_geometry_viewport",
    "path_to_file_uri",
]
