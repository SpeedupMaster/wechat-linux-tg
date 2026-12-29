"""Shared runtime protocols for wechat_box backends (AT-SPI2, X11, PulseAudio, VoIP)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from wechat_box.ui.models import AtspiNode


@runtime_checkable
class AtspiBackend(Protocol):
    """Interface for fetching and invoking actions on the WeChat AT-SPI2 tree."""

    def get_wechat_root(self) -> AtspiNode | None:
        """Return the root AtspiNode for the WeChat application, or None if unavailable."""
        ...

    def click_node(self, node: AtspiNode) -> bool:
        """Invoke a native AT-SPI click/press action if available; return True on success."""
        ...


@runtime_checkable
class X11Backend(Protocol):
    """Injectable X11 input, clipboard, and screen-capture interface."""

    async def set_clipboard_text(self, text: str) -> None: ...

    async def set_clipboard_png(self, png_bytes: bytes) -> None: ...

    async def set_clipboard_files(self, paths: Sequence[Path | str]) -> None: ...

    async def hotkey(self, *keys: str) -> None: ...

    async def key_press(self, key: str) -> None: ...

    async def type_text(self, text: str) -> None: ...

    async def click(self, x: int, y: int, *, button: int = 1, clicks: int = 1) -> None: ...

    async def mouse_down(self, x: int, y: int, *, button: int = 1) -> None: ...

    async def mouse_up(self, *, button: int = 1) -> None: ...

    async def key_down(self, key: str) -> None: ...

    async def key_up(self, key: str) -> None: ...

    async def capture_screen_png(self) -> bytes: ...


@runtime_checkable
class AudioPlayerBackend(Protocol):
    """Injectable real-time WAV playback interface feeding the PulseAudio virtual mic."""

    async def play_wav(self, wav_path: Path) -> None: ...


@runtime_checkable
class VoipMediaBackend(Protocol):
    """Injectable full-duplex audio & video I/O backend for active 1-on-1 VoIP calls."""

    def iter_downlink_audio(self) -> AsyncIterator[bytes]: ...

    async def write_uplink_audio(self, pcm_bytes: bytes) -> None: ...

    def iter_downlink_video(
        self,
        bounds_fn: Callable[[], tuple[int, int, int, int]],
    ) -> AsyncIterator[tuple[int, int, bytes]]: ...

    async def write_uplink_video(
        self,
        width: int,
        height: int,
        rotation: int,
        i420_bytes: bytes,
    ) -> None: ...

    async def close(self) -> None: ...
