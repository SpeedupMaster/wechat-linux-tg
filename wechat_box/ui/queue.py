"""Single-lock serial UI send queue with anti-wrong-chat verification closed loop.

Invariants strictly enforced:
- Single asyncio.Lock serializes ALL UI interactions (send_text, send_media, login clicks,
  screenshots) so zero concurrent X11 focus contention can occur.
- Mandatory anti-wrong-chat double-check reads the right-hand main chat pane top-bar title
  AFTER switching chats (with configurable retries) and compares against expected_titles;
  on mismatch it sends Escape, NEVER pastes clipboard content, NEVER presses Return, and
  raises UIQueueError('target_mismatch').
- Every outbound send is verified against DBWatcher.wait_for_outbound_message() (is_sender=1).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import inspect
import io
import logging
import shutil
import struct
import tempfile
import time
import wave
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from wechat_box.mem import configure_pil_plugins
from wechat_box.protocols import AtspiBackend, AudioPlayerBackend, X11Backend
from wechat_box.ui.atspi_driver import (
    async_click_node,
    async_get_chat_workspace_root,
    async_get_wechat_root,
)
from wechat_box.ui.locators_chat import (
    _WINDOW_CONTROL_LABELS,
    _has_open_mention_popup,
    _resolve_main_workspace_frame,
    classify_ui_window_context,
    compute_row_bubble_anchor,
    detect_exit_confirm_dialog,
    detect_file_chooser_dialog,
    detect_login_state,
    detect_logout_reason,
    detect_messages_viewport_bounds,
    detect_wechat_ui_english,
    find_chat_input_box,
    find_chat_message_bubble,
    find_contacts_nav_button,
    find_context_menu_item,
    find_context_menu_revoke_item,
    find_friend_request_accept_button,
    find_logout_notice_dismiss_button,
    find_matching_message_row,
    find_media_preview_original_button,
    find_media_preview_window,
    find_mention_popup_candidates,
    find_message_avatar_coords,
    find_new_friends_entry,
    find_outgoing_message_bubble,
    find_payment_bubble,
    find_relogin_or_qr_target,
    find_search_candidates,
    find_search_input,
    find_send_button,
    find_visible_chat_row_for_targets,
    find_visible_session_item,
    find_voice_button,
    find_voice_message_bubble,
    find_voice_recording_cancel_button,
    find_voice_recording_finish_button,
    has_non_contact_search_only,
    inspect_forward_picker_dialog,
    inspect_friend_accept_dialog,
    inspect_media_preview_controls,
    inspect_multiselect_toolbar,
    inspect_payment_modal,
    is_context_menu_open,
    is_node_checked,
    is_non_contact_search_item,
    is_search_overlay_active,
    list_chat_message_rows,
    list_multiselect_message_checkboxes,
    match_multiselect_checkboxes,
    read_active_chat_title,
    read_selected_session_title,
    read_sibling_header_member_count,
)
from wechat_box.ui.locators_moments import (
    find_chats_nav_button,
    find_moment_channels_card,
    find_moment_post_item,
    find_moments_action_popup,
    find_moments_camera_button,
    find_moments_clickable_by_labels,
    find_moments_composer_input,
    find_moments_feed_list,
    find_moments_nav_button,
    find_moments_refresh_button,
    find_moments_submit_button,
    find_moments_window,
)
from wechat_box.ui.models import AtspiNode, titles_match
from wechat_box.ui.pillow_fallback import (
    find_chat_bubble_pillow,
    find_login_window_pillow,
    find_media_bubble_pillow,
    find_moments_comment_box_pillow,
    find_moments_comment_send_button_pillow,
    find_moments_more_button_pillow,
    find_orange_payment_bubble_pillow,
    find_outgoing_bubble_pillow,
    find_payment_modal_button_pillow,
    find_voice_button_pillow,
    find_voice_recording_bar_pillow,
    has_composer_recording_bar_changed_pillow,
    is_valid_login_card_crop,
    match_template_pillow,
    refine_bubble_point_in_rows_pillow,
)
from wechat_box.x11_input import JitterConfig, micro_jitter

if TYPE_CHECKING:  # pragma: no cover
    from PIL import Image, ImageOps, UnidentifiedImageError
else:
    Image = ImageOps = UnidentifiedImageError = None


def _ensure_pil() -> None:
    """Lazily import Pillow on first image operation and restrict plugin scanning."""
    global Image, ImageOps, UnidentifiedImageError
    if Image is None:
        from PIL import Image as _Image
        from PIL import ImageOps as _ImageOps
        from PIL import UnidentifiedImageError as _UnidentifiedImageError

        configure_pil_plugins()
        Image, ImageOps, UnidentifiedImageError = _Image, _ImageOps, _UnidentifiedImageError

logger = logging.getLogger(__name__)

ERROR_STATUS_MAP: dict[str, int] = {
    "bad_request": 400,
    "invalid_moment_post": 400,
    "group_payment_unsupported": 400,
    "recall_window_expired": 400,
    "not_eligible": 400,
    "replace_not_text": 400,
    "unauthorized": 401,
    "not_found": 404,
    "target_not_found": 404,
    "media_not_found": 404,
    "moment_not_found": 404,
    "friend_request_not_found": 404,
    "target_mismatch": 409,
    "wechat_exit_prompt": 409,
    "needs_review": 409,
    "revoke_ui_failed": 422,
    "forward_out_of_view": 422,
    "forward_ui_failed": 422,
    "media_out_of_view": 422,
    "media_download_ui_failed": 422,
    "pat_out_of_view": 422,
    "pat_ui_failed": 422,
    "friend_accept_ui_failed": 422,
    "moments_privacy_unsupported": 422,
    "moment_out_of_view": 422,
    "moment_ambiguous": 409,
    "moment_interact_ui_failed": 422,
    "voice_unavailable": 501,
    "moments_unsupported": 501,
    "wechat_offline": 503,
    "db_not_ready": 503,
    "moments_ui_unavailable": 503,
    "ui_timeout": 504,
    "db_confirm_timeout": 504,
    "media_download_timeout": 504,
    "internal_error": 500,
}


class UIQueueError(RuntimeError):
    """Typed error raised by UIQueue and mapped directly to wechatd HTTP status codes."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code if status_code is not None else ERROR_STATUS_MAP.get(code, 500)
        self.details = details or {}


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def _probe_static_png_bytes(raw: bytes) -> bool | None:
    """Fast O(chunks) PNG header check: returns True if static PNG, False if animated APNG, None if malformed."""
    if len(raw) < 33 or raw[:8] != _PNG_MAGIC:
        return None
    offset = 8
    saw_ihdr = False
    total = len(raw)
    while offset + 8 <= total:
        length = struct.unpack_from(">I", raw, offset)[0]
        ctype = raw[offset + 4 : offset + 8]
        chunk_end = offset + 12 + length
        if chunk_end > total:
            return None
        if ctype == b"IHDR":
            if length != 13:
                return None
            w, h = struct.unpack_from(">II", raw, offset + 8)
            if w <= 0 or h <= 0:
                return None
            saw_ihdr = True
        elif ctype == b"acTL":
            return False
        elif ctype == b"IDAT":
            return True if saw_ihdr else None
        elif ctype == b"IEND":
            return saw_ihdr
        offset = chunk_end
    return None


def _is_gif_file(file_path: Path) -> bool:
    """Return True if file_path is a GIF file (by extension or GIF87a/GIF89a header)."""
    if file_path.suffix.lower() == ".gif":
        return True
    try:
        with file_path.open("rb") as fh:
            head = fh.read(6)
        return head in (b"GIF87a", b"GIF89a")
    except OSError:
        return False


def _is_static_image_to_png(file_path: Path) -> bytes | None:
    """If file_path is a static image readable by Pillow, return PNG bytes (zero-copy for static PNG); else None."""
    try:
        raw = file_path.read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    if raw[:8] == _PNG_MAGIC:
        png_state = _probe_static_png_bytes(raw)
        if png_state is True:
            return raw
        if png_state is False:
            return None
    _ensure_pil()
    try:
        with Image.open(io.BytesIO(raw)) as img:
            is_animated = (
                (bool(getattr(img, "is_animated", False)) or int(getattr(img, "n_frames", 1)) > 1)
                and (img.format or "").upper() != "MPO"
            )
            if is_animated:
                return None
            transposed = ImageOps.exif_transpose(img)
            out = io.BytesIO()
            transposed.save(out, format="PNG", compress_level=1)
            return out.getvalue()
    except (UnidentifiedImageError, OSError):
        return None


def _crop_png_region(png_bytes: bytes, bounds: tuple[int, int, int, int], *, padding: int = 40) -> bytes:
    """Crop a PNG around bounds with generous padding if valid; otherwise return original PNG."""
    x, y, w, h = bounds
    if w <= 0 or h <= 0:
        return png_bytes
    _ensure_pil()
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            iw, ih = img.size
            left = max(0, x - padding)
            top = max(0, y - padding)
            right = min(iw, x + w + padding)
            bottom = min(ih, y + h + padding)
            if right - left < 64 or bottom - top < 64:
                return png_bytes
            cropped = img.crop((left, top, right, bottom))
            out = io.BytesIO()
            cropped.save(out, format="PNG")
            return out.getvalue()
    except Exception:
        return png_bytes


def _select_login_qr_png(screen_png: bytes, target: dict[str, Any]) -> tuple[bytes, bool]:
    """Select the cleanest validated login card / QR PNG crop, never returning a black or garbled crop.

    Returns `(png_bytes, validated)` where `validated=True` means a clean login card/QR crop passed pixel checks.
    """
    candidates: list[tuple[tuple[int, int, int, int], int]] = []
    win_bounds = target.get("window_bounds")
    if isinstance(win_bounds, tuple) and len(win_bounds) == 4 and win_bounds[2] >= 160 and win_bounds[3] >= 180:
        candidates.append((win_bounds, 16))
    if target.get("kind") == "qr_region":
        qr_bounds = target.get("bounds")
        if isinstance(qr_bounds, tuple) and len(qr_bounds) == 4 and qr_bounds[2] >= 80 and qr_bounds[3] >= 80:
            candidates.append((qr_bounds, 40))

    for bounds, pad in candidates:
        cropped = _crop_png_region(screen_png, bounds, padding=pad)
        if is_valid_login_card_crop(cropped):
            return cropped, True

    # AT-SPI bounds were missing, stale, or pointed to black/garbled pixels -> locate the bright login card directly.
    pillow_bounds = find_login_window_pillow(screen_png)
    if pillow_bounds is not None:
        cropped = _crop_png_region(screen_png, pillow_bounds, padding=16)
        if is_valid_login_card_crop(cropped):
            return cropped, True

    return screen_png, is_valid_login_card_crop(screen_png)


def _read_wav_duration_checked(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate()
        frames = wf.getnframes()
        if rate <= 0 or frames <= 0:
            raise UIQueueError("bad_request", "Voice WAV file has zero frames")
        return frames / float(rate)


def _stage_moment_batch_files(files: Sequence[Path]) -> Path:
    batch_dir = Path(tempfile.mkdtemp(prefix="wx_pyq_batch_", dir=str(files[0].parent.parent)))
    for idx, src in enumerate(files, start=1):
        ext = src.suffix or ".jpg"
        shutil.copyfile(src, batch_dir / f"{idx:02d}_media{ext}")
    return batch_dir


def serialized_ui_op[T](
    fn: Callable[..., Coroutine[Any, Any, T]] | None = None,
    *,
    urgent: bool = False,
) -> Any:
    """Serialize a UIQueue method under `self._lock`, enforcing `queue_wait_timeout_s` and post-op clipboard scrubbing."""

    def _decorate(func: Callable[..., Coroutine[Any, Any, T]]) -> Callable[..., Coroutine[Any, Any, T]]:
        @functools.wraps(func)
        async def _wrapper(self: UIQueue, *args: Any, **kwargs: Any) -> T:
            self._queued_count += 1
            urgent_waiting = False
            if urgent:
                self._urgent_waiters += 1
                urgent_waiting = True
            locked = False
            wait_budget = max(0.01, float(getattr(self, "_queue_wait_timeout_s", 150.0)))
            try:
                try:
                    async with asyncio.timeout(wait_budget):
                        await self._lock.acquire()
                        locked = True
                except TimeoutError:
                    raise UIQueueError(
                        "ui_timeout",
                        f"{func.__name__} expired while queued after {wait_budget:.1f}s",
                    ) from None

                if urgent_waiting:
                    self._urgent_waiters = max(0, self._urgent_waiters - 1)
                    urgent_waiting = False
                self._active_op_started_at = time.monotonic()
                op_ok = False
                try:
                    res = await func(self, *args, **kwargs)
                    op_ok = True
                    return res
                finally:
                    try:
                        if getattr(self, "_clipboard_pasted_at", None) is not None:
                            await self._scrub_clipboard(confirmed=op_ok)
                    finally:
                        self._active_op_started_at = None
            finally:
                if locked:
                    self._lock.release()
                if urgent_waiting:
                    self._urgent_waiters = max(0, self._urgent_waiters - 1)
                self._queued_count -= 1

        return _wrapper

    if fn is not None:
        return _decorate(fn)
    return _decorate


MAX_FILES_PER_PASTE = 9
MAX_BATCH_MEDIA_FILES = 99


@dataclass
class _HistoricalScrollState:
    """Mutable scroll tracker so `finally:` restores the Messages pane even on mid-scroll errors."""

    viewport: tuple[int, int, int, int]
    scrolled_up_clicks: int = 0
    scroll_steps: int = 0


@dataclass
class _HistoricalLocateResult:
    """Result of Pass-0 + bounded upward-scroll bubble location."""

    root: AtspiNode
    bubble: AtspiNode | None
    coords: tuple[int, int] | None
    click_candidates: list[tuple[int, int]]
    locator_kind: str
    viewport: tuple[int, int, int, int]


def _clamp_point_to_viewport(
    pt: tuple[int, int],
    viewport: tuple[int, int, int, int],
) -> tuple[int, int]:
    vp_l, vp_t, vp_r, vp_b = viewport
    lo_x, hi_x = vp_l + 6, vp_r - 6
    lo_y, hi_y = vp_t + 10, vp_b - 10
    cx = max(lo_x, min(hi_x, int(pt[0]))) if hi_x >= lo_x else (vp_l + vp_r) // 2
    cy = max(lo_y, min(hi_y, int(pt[1]))) if hi_y >= lo_y else (vp_t + vp_b) // 2
    return (cx, cy)


def _visible_row_bounds_in_viewport(
    row_bounds: tuple[int, int, int, int],
    viewport: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    rx, ry, rw, rh = row_bounds
    vis_t = max(ry, viewport[1])
    vis_b = min(ry + rh, viewport[3])
    if vis_b - vis_t >= 16:
        return (rx, vis_t, rw, vis_b - vis_t)
    return row_bounds


class UIQueue:
    """Global single-lock serial UI controller for WeChat 4.x."""

    def __init__(
        self,
        atspi: AtspiBackend,
        x11: X11Backend,
        watcher: Any,
        *,
        audio_player: AudioPlayerBackend | None = None,
        jitter: JitterConfig | None = None,
        db_confirm_timeout: float = 8.0,
        switch_settle_sec: float = 0.25,
        mention_settle_sec: float = 0.20,
        strict_title_verify: bool = True,
        title_verify_retries: int = 3,
        title_verify_interval_ms: float = 200.0,
        send_timeout_s: float = 30.0,
        queue_wait_timeout_s: float = 150.0,
        history_max_offset: int = 80,
        history_max_scroll_steps: int = 8,
        voice_pre_roll_sec: float = 0.15,
        voice_post_roll_sec: float = 0.15,
        voice_hold_mode: str = "button",
        moments_long_press_sec: float = 0.85,
        moments_refresh_settle_sec: float = 0.60,
        wechat_running_fn: Callable[[], bool] | None = None,
    ) -> None:
        self._atspi = atspi
        self._x11 = x11
        self._watcher = watcher
        self._audio_player = audio_player
        self._jitter = jitter or JitterConfig()
        self._db_confirm_timeout = db_confirm_timeout
        self._switch_settle_sec = switch_settle_sec
        self._mention_settle_sec = mention_settle_sec
        self._strict_title_verify = bool(strict_title_verify)
        self._title_verify_retries = max(1, int(title_verify_retries))
        self._title_verify_interval_ms = max(0.0, float(title_verify_interval_ms))
        self._send_timeout_s = max(0.05, float(send_timeout_s))
        self._queue_wait_timeout_s = max(0.05, float(queue_wait_timeout_s))
        self._history_max_offset = max(0, int(history_max_offset))
        self._history_max_scroll_steps = max(0, int(history_max_scroll_steps))
        self._voice_pre_roll_sec = max(0.0, float(voice_pre_roll_sec))
        self._voice_post_roll_sec = max(0.0, float(voice_post_roll_sec))
        self._voice_hold_mode = voice_hold_mode
        self._moments_long_press_sec = max(0.0, float(moments_long_press_sec))
        self._moments_refresh_settle_sec = max(0.0, float(moments_refresh_settle_sec))
        self._last_moments_refresh_at: float = 0.0
        self._wechat_running_fn = wechat_running_fn or (lambda: True)

        self._lock = asyncio.Lock()
        self._queued_count = 0
        self._urgent_waiters = 0
        self._active_op_started_at: float | None = None
        self._last_root: AtspiNode | None = None
        self._last_root_at: float = 0.0
        self._last_locate_screen: bytes | None = None
        self._voice_click_to_record_learned: bool = False
        self._clipboard_pasted_at: float | None = None

        set_ch_hooks = getattr(self._watcher, "set_channels_recovery_hooks", None)
        if callable(set_ch_hooks) and getattr(self._watcher, "_channels_ui_key_recover_fn", None) is None:
            set_ch_hooks(ui_recover_fn=self.recover_channels_decode_key)

    @property
    def queue_depth(self) -> int:
        return self._queued_count

    @property
    def last_root(self) -> AtspiNode | None:
        return self._last_root

    async def _set_clipboard_text(self, text: str) -> None:
        await self._x11.set_clipboard_text(text)
        self._clipboard_pasted_at = time.monotonic()

    async def _set_clipboard_png(self, png_bytes: bytes) -> None:
        await self._x11.set_clipboard_png(png_bytes)
        self._clipboard_pasted_at = time.monotonic()

    async def _set_clipboard_files(self, paths: Sequence[Path | str]) -> None:
        await self._x11.set_clipboard_files(paths)
        self._clipboard_pasted_at = time.monotonic()

    async def _scrub_clipboard(self, *, confirmed: bool) -> None:
        pasted_at = self._clipboard_pasted_at
        self._clipboard_pasted_at = None
        clear_fn = getattr(self._x11, "clear_clipboard", None)
        if not callable(clear_fn):
            return
        if not confirmed and pasted_at is not None and self._switch_settle_sec > 0:
            rem = 0.35 - (time.monotonic() - pasted_at)
            if rem > 0:
                await asyncio.sleep(rem)
        with contextlib.suppress(Exception):
            await clear_fn()

    def is_wedged(self, max_age_sec: float | None = None) -> bool:
        """Return True when the active serialized UI operation has held the lock too long."""
        started = self._active_op_started_at
        if started is None:
            return False
        threshold = max(30.0, self._send_timeout_s * 2.0) if max_age_sec is None else max(0.0, float(max_age_sec))
        return (time.monotonic() - started) >= threshold

    async def _jitter_sleep(self) -> None:
        await micro_jitter(self._jitter.min_ms, self._jitter.max_ms, enabled=self._jitter.enabled)

    async def _settle(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds)

    def _guard_no_exit_confirm(self, root: AtspiNode | None) -> None:
        """Halt all automated keyboard/mouse operations if WeChat's '是否退出微信' dialog is open."""
        if detect_exit_confirm_dialog(root):
            logger.warning("Halting UIQueue operation: WeChat exit confirmation dialog is active")
            raise UIQueueError(
                "wechat_exit_prompt",
                "检测到微信「是否退出微信」确认框，已暂停自动化键鼠操作防止误退出",
            )

    async def _press_key_audited(
        self,
        key: str,
        *,
        reason: str,
        root: AtspiNode | None = None,
    ) -> None:
        effective_root = root if root is not None else self._last_root
        self._guard_no_exit_confirm(effective_root)
        win_type = classify_ui_window_context(effective_root)
        if key in {"Escape", "Return"}:
            logger.info("UI key action: key=%s reason=%s window_type=%s", key, reason, win_type)
        await self._x11.key_press(key)

    async def _hotkey_audited(
        self,
        *keys: str,
        reason: str,
        root: AtspiNode | None = None,
    ) -> None:
        effective_root = root if root is not None else self._last_root
        self._guard_no_exit_confirm(effective_root)
        combo = "+".join(k.strip().lower() for k in keys if k.strip())
        if combo == "ctrl+f":
            win_type = classify_ui_window_context(effective_root)
            logger.info("UI key action: key=%s reason=%s window_type=%s", combo, reason, win_type)
        await self._x11.hotkey(*keys)

    async def _dismiss_overlay_escape(
        self,
        *,
        reason: str,
        allowed_contexts: frozenset[str],
        root: AtspiNode | None = None,
        refresh_root: bool = False,
    ) -> bool:
        """Send Escape ONLY when an allowed overlay/menu/preview is confirmed open; never hit main_window."""
        effective_root = await self._get_root() if (refresh_root or root is None) else root
        self._guard_no_exit_confirm(effective_root)
        win_type = classify_ui_window_context(effective_root)
        if win_type in allowed_contexts:
            if win_type == "media_preview_window":
                x11_wins = await self._list_visible_x11_windows()
                if x11_wins and len(x11_wins) <= 1:
                    logger.info(
                        "UI key skipped: key=Escape reason=%s window_type=%s (sole_x11_window)",
                        reason,
                        win_type,
                    )
                    return False
            logger.info("UI key action: key=Escape reason=%s window_type=%s", reason, win_type)
            await self._x11.key_press("Escape")
            return True
        logger.info("UI key skipped: key=Escape reason=%s window_type=%s", reason, win_type)
        return False

    async def _get_root(self) -> AtspiNode | None:
        root = await async_get_wechat_root(self._atspi)
        if root is not None:
            self._last_root = root
            self._last_root_at = time.monotonic()
        return root

    async def _get_workspace_root(
        self,
        *,
        include_messages: bool = False,
        include_chats_list: bool = True,
        max_depth: int = 32,
    ) -> AtspiNode | None:
        root = await async_get_chat_workspace_root(
            self._atspi,
            include_messages=include_messages,
            include_chats_list=include_chats_list,
            max_depth=max_depth,
        )
        if root is not None:
            self._last_root = root
            self._last_root_at = time.monotonic()
        return root

    async def _require_root(self) -> AtspiNode:
        if not self._wechat_running_fn():
            raise UIQueueError("wechat_offline", "WeChat process is not running")
        root = await self._get_root()
        if root is None:
            raise UIQueueError("wechat_offline", "WeChat AT-SPI2 accessibility tree is unavailable")
        self._guard_no_exit_confirm(root)
        return root

    async def _require_workspace_root(
        self,
        *,
        include_messages: bool = False,
        include_chats_list: bool = True,
        max_depth: int = 32,
    ) -> AtspiNode:
        if not self._wechat_running_fn():
            raise UIQueueError("wechat_offline", "WeChat process is not running")
        root = await self._get_workspace_root(
            include_messages=include_messages,
            include_chats_list=include_chats_list,
            max_depth=max_depth,
        )
        if root is None:
            raise UIQueueError("wechat_offline", "WeChat AT-SPI2 accessibility tree is unavailable")
        self._guard_no_exit_confirm(root)
        return root

    @staticmethod
    def _is_forbidden_window_control(node: AtspiNode, *, allow_top_band: bool = False) -> bool:
        first_line = node.display_text.splitlines()[0].strip().lower() if node.display_text else ""
        if first_line in _WINDOW_CONTROL_LABELS:
            return True
        if not allow_top_band and node.has_bounds and node.center[1] < 36:
            return True
        return False

    async def _click_node_or_coords(self, node: AtspiNode) -> bool:
        first_line = node.display_text.splitlines()[0].strip() if node.display_text else ""
        if self._is_forbidden_window_control(node):
            logger.warning(
                "Blocked UI click in top window-control exclusion zone: role=%s label=%r bounds=%s",
                node.role,
                first_line,
                node.bounds,
            )
            return False
        if await async_click_node(self._atspi, node):
            logger.info(
                "UI click via AT-SPI action: role=%s label=%r bounds=%s",
                node.role,
                first_line,
                node.bounds,
            )
            return True
        if node.has_bounds:
            cx, cy = node.center
            logger.info(
                "UI click via X11 coords: role=%s label=%r coords=(%d, %d)",
                node.role,
                first_line,
                cx,
                cy,
            )
            await self._x11.click(cx, cy)
            return True
        return False

    def _pick_search_candidate(
        self,
        candidates: list[AtspiNode],
        expected_titles: list[str],
        search_term: str,
        *,
        exact_unique_only: bool = False,
    ) -> AtspiNode | None:
        if not candidates:
            return None

        filtered = [
            cand
            for cand in candidates
            if cand.display_text and not is_non_contact_search_item(cand.display_text, search_term)
        ]
        if not filtered:
            return None

        def _cand_title(node: AtspiNode) -> str:
            raw = node.display_text
            return raw.splitlines()[0].strip() if raw else ""

        if exact_unique_only:
            exact_hits = [
                cand
                for cand in filtered
                if (t := _cand_title(cand))
                and any(t == exp.strip() for exp in expected_titles if exp and exp.strip())
            ]
            return exact_hits[0] if len(exact_hits) == 1 else None

        for cand in filtered:
            title = _cand_title(cand)
            if title and titles_match(title, expected_titles):
                return cand
        for cand in filtered:
            title = _cand_title(cand)
            if title.endswith(("...", "…")):
                prefix = title.rstrip(".…").strip().lower()
                if len(prefix) >= 2 and any(
                    exp.strip().lower().startswith(prefix) for exp in expected_titles if exp.strip()
                ):
                    return cand
        term_l = search_term.strip().lower()
        for cand in filtered:
            title_l = _cand_title(cand).lower()
            if not title_l:
                continue
            if term_l and term_l in title_l:
                return cand
            if any(exp.strip().lower() in title_l for exp in expected_titles if exp.strip()):
                return cand
        return None

    def _target_matches_workspace(
        self,
        root: AtspiNode,
        actual_title: str | None,
        expected_titles: Sequence[str],
        *,
        target: dict[str, Any] | None = None,
        check_selected_row: bool = True,
    ) -> bool:
        is_temp = bool(target and target.get("is_temporary_title"))
        if not is_temp:
            return titles_match(actual_title, expected_titles)

        assert target is not None
        exp_count_raw = target.get("expected_member_count")
        exp_count = int(exp_count_raw) if isinstance(exp_count_raw, (int, float)) and int(exp_count_raw) > 0 else None
        req_count = bool(target.get("require_member_count"))
        sibling_count = read_sibling_header_member_count(root)
        if not titles_match(
            actual_title,
            expected_titles,
            expected_member_count=exp_count,
            require_member_count=req_count,
            actual_member_count=sibling_count,
        ):
            return False

        if check_selected_row:
            selected_row = read_selected_session_title(root)
            if selected_row:
                clean_exps = [exp.strip() for exp in expected_titles if exp and exp.strip()]
                exact_sel = any(selected_row == exp for exp in clean_exps)
                elided_sel = False
                if not exact_sel and selected_row.endswith(("...", "…")):
                    prefix = selected_row.rstrip(".…").strip()
                    if len(prefix) >= 2:
                        elided_sel = any(exp.startswith(prefix) for exp in clean_exps)
                if not exact_sel and not elided_sel:
                    return False
        return True

    def _try_reresolve_temporary_target(self, target: dict[str, Any]) -> bool:
        """Force-refresh contacts once when an unnamed group was just renamed or changed membership."""
        thread_id = str(target.get("thread_id") or "").strip()
        if not thread_id:
            return False
        resolve_fn = getattr(self._watcher, "resolve_contact_target", None)
        if not callable(resolve_fn):
            return False
        refresh_fn = getattr(self._watcher, "_refresh_contacts_if_needed", None)
        try:
            refreshed = resolve_fn(thread_id, force_refresh=True)
        except TypeError:
            if callable(refresh_fn):
                refresh_fn(force=True)
            refreshed = resolve_fn(thread_id)
        if not isinstance(refreshed, dict) or refreshed.get("ambiguous_reason"):
            return False
        changed = (
            refreshed.get("expected_titles") != target.get("expected_titles")
            or refreshed.get("expected_member_count") != target.get("expected_member_count")
            or bool(refreshed.get("is_temporary_title")) != bool(target.get("is_temporary_title"))
        )
        if not changed:
            return False
        target.clear()
        target.update(refreshed)
        return True

    async def _read_workspace_with_deep_title_fallback(
        self,
        *,
        include_messages: bool = False,
        include_chats_list: bool = False,
    ) -> tuple[AtspiNode, str | None]:
        """Read workspace snapshot (`max_depth=32`), escalating to `max_depth=48` if top-bar title is None."""
        root = await self._require_workspace_root(
            include_messages=include_messages,
            include_chats_list=include_chats_list,
            max_depth=32,
        )
        actual = read_active_chat_title(root)
        if actual is None:
            deeper = await self._get_workspace_root(
                include_messages=include_messages,
                include_chats_list=include_chats_list,
                max_depth=48,
            )
            if deeper is not None:
                self._guard_no_exit_confirm(deeper)
                root = deeper
                actual = read_active_chat_title(deeper)
        return root, actual

    async def _poll_header_match(
        self,
        expected_titles: Sequence[str],
        *,
        max_wait_sec: float,
        poll_step_sec: float = 0.035,
        target: dict[str, Any] | None = None,
    ) -> tuple[AtspiNode, str | None, bool]:
        need_chats = bool(target and target.get("is_temporary_title"))
        deadline = time.monotonic() + max(0.0, max_wait_sec)
        while True:
            root = await self._require_workspace_root(include_messages=False, include_chats_list=need_chats)
            actual = read_active_chat_title(root)
            if self._target_matches_workspace(root, actual, expected_titles, target=target):
                return root, actual, True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if actual is None:
                    root, actual = await self._read_workspace_with_deep_title_fallback(
                        include_messages=False,
                        include_chats_list=need_chats,
                    )
                    if self._target_matches_workspace(root, actual, expected_titles, target=target):
                        return root, actual, True
                return root, actual, False
            await asyncio.sleep(min(poll_step_sec, remaining))

    async def _ensure_active_chat(
        self,
        target: dict[str, Any],
        *,
        include_messages: bool = False,
        _allow_reresolve: bool = True,
    ) -> AtspiNode:
        """Switch to the target chat if needed and enforce mandatory top-bar verification with retries."""
        was_temp = bool(target.get("is_temporary_title"))
        try:
            return await self._ensure_active_chat_once(target, include_messages=include_messages)
        except UIQueueError as exc:
            if was_temp and _allow_reresolve and exc.code == "target_mismatch":
                if self._try_reresolve_temporary_target(target):
                    return await self._ensure_active_chat(
                        target,
                        include_messages=include_messages,
                        _allow_reresolve=False,
                    )
            raise

    async def _ensure_active_chat_once(
        self,
        target: dict[str, Any],
        *,
        include_messages: bool = False,
    ) -> AtspiNode:
        is_temp = bool(target.get("is_temporary_title"))
        ambiguous_reason = str(target.get("ambiguous_reason") or "").strip()
        if is_temp and ambiguous_reason and self._strict_title_verify:
            raise UIQueueError(
                "target_mismatch",
                f"Unnamed group target {target.get('thread_id')!r} cannot be safely verified ({ambiguous_reason})",
                details={
                    "thread_id": target.get("thread_id"),
                    "ambiguous_reason": ambiguous_reason,
                },
            )

        expected_titles = [str(t) for t in target.get("expected_titles", []) if str(t).strip()]
        search_term = str(target.get("search_term") or "").strip()
        if not expected_titles and search_term:
            expected_titles = [search_term]
        if not search_term and expected_titles:
            search_term = expected_titles[0]

        root = await self._require_workspace_root(
            include_messages=include_messages,
            include_chats_list=True,
        )
        current_title = read_active_chat_title(root)
        if current_title is None:
            root, current_title = await self._read_workspace_with_deep_title_fallback(
                include_messages=include_messages,
                include_chats_list=True,
            )

        if self._target_matches_workspace(root, current_title, expected_titles, target=target):
            return root

        retries = self._title_verify_retries if self._strict_title_verify else 1
        interval_sec = self._title_verify_interval_ms / 1000.0
        switched_via_session = False
        ui_is_english = detect_wechat_ui_english(root)

        raw_unique = target.get("unique_display_titles")
        if isinstance(raw_unique, (list, tuple)) and raw_unique:
            unique_titles = [str(t).strip() for t in raw_unique if str(t).strip()]
        else:
            single_unique = str(target.get("unique_display_title") or "").strip()
            unique_titles = [single_unique] if single_unique else []
        if ui_is_english and len(unique_titles) > 1 and not is_temp:
            unique_titles = sorted(unique_titles, key=lambda s: (0 if s.isascii() else 1))

        sess_item: AtspiNode | None = None
        for ut in unique_titles:
            sess_item = find_visible_session_item(root, ut, allow_normalized=not is_temp)
            if sess_item is not None:
                break

        if sess_item is not None and await self._click_node_or_coords(sess_item):
            root, actual_after_click, matched = await self._poll_header_match(
                expected_titles,
                max_wait_sec=self._switch_settle_sec,
                target=target,
            )
            if matched:
                switched_via_session = True
            else:
                # Wait & deepen re-read if header is temporarily None; only fall back to Ctrl+F
                # when header explicitly shows ANOTHER session's non-empty title!
                for _attempt in range(retries):
                    if actual_after_click is not None:
                        break
                    if interval_sec > 0:
                        await asyncio.sleep(interval_sec)
                    root, actual_after_click = await self._read_workspace_with_deep_title_fallback(
                        include_messages=include_messages,
                        include_chats_list=is_temp,
                    )
                    if self._target_matches_workspace(root, actual_after_click, expected_titles, target=target):
                        switched_via_session = True
                        break

                if not switched_via_session and actual_after_click is None:
                    if not self._strict_title_verify:
                        logger.warning(
                            "strict_title_verify=False: header remained None after clicking session; proceeding"
                        )
                        return (
                            await self._require_workspace_root(
                                include_messages=include_messages,
                                include_chats_list=False,
                            )
                            if include_messages
                            else root
                        )
                    raise UIQueueError(
                        "target_mismatch",
                        f"Active chat title {actual_after_click!r} unreadable after session click for {expected_titles!r}",
                        details={"actual_title": actual_after_click, "expected_titles": expected_titles},
                    )

        if not switched_via_session:
            raw_terms = target.get("search_terms")
            if not is_temp and isinstance(raw_terms, (list, tuple)) and raw_terms:
                search_terms = [str(t).strip() for t in raw_terms if str(t).strip()]
            else:
                search_terms = [search_term] if search_term else []
            if not search_terms and expected_titles:
                search_terms = [expected_titles[0]]
            if ui_is_english and len(search_terms) > 1 and not is_temp:
                tid_clean = str(target.get("thread_id") or "").strip().lower()
                search_terms = sorted(
                    search_terms,
                    key=lambda s: (
                        0 if (s.isascii() and s.lower() != tid_clean) else (1 if s.isascii() else 2)
                    ),
                )

            cand_wait_sec = max(0.45, self._switch_settle_sec) if self._switch_settle_sec > 0 else 0.0
            before_search_wins = await self._list_visible_x11_windows()
            for term_idx, cur_term in enumerate(search_terms):
                await self._hotkey_audited("ctrl", "f", reason="search_contact_fallback", root=root)

                root = await self._require_workspace_root(include_messages=False, include_chats_list=False)
                search_box = find_search_input(root)
                if search_box is not None and search_box.has_bounds:
                    sx, sy = search_box.center
                    await self._x11.click(sx, sy)

                await self._set_clipboard_text(cur_term)
                await self._x11.hotkey("ctrl", "a")
                await self._x11.hotkey("ctrl", "v")

                cand_deadline = time.monotonic() + cand_wait_sec
                candidates: list[AtspiNode] = []
                chosen: AtspiNode | None = None
                while True:
                    root = await self._require_workspace_root(include_messages=False, include_chats_list=True)
                    candidates = find_search_candidates(root, search_term=cur_term)
                    chosen = self._pick_search_candidate(
                        candidates,
                        expected_titles,
                        cur_term,
                        exact_unique_only=is_temp,
                    )
                    if chosen is not None:
                        break
                    rem = cand_deadline - time.monotonic()
                    if rem <= 0:
                        break
                    await asyncio.sleep(min(0.035, rem))

                clicked = False
                if chosen is not None:
                    clicked = await self._click_node_or_coords(chosen)
                    if not clicked:
                        if is_temp:
                            with contextlib.suppress(UIQueueError):
                                await self._dismiss_overlay_escape(
                                    reason="abort_unverified_search_overlay",
                                    allowed_contexts=frozenset({"search_overlay", "context_menu"}),
                                    root=root,
                                )
                            raise UIQueueError(
                                "target_mismatch",
                                f"Failed to click exact search candidate for unnamed group {expected_titles!r}",
                                details={"expected_titles": expected_titles},
                            )
                        await self._press_key_audited("Return", reason="confirm_search_candidate", root=root)
                elif is_temp:
                    with contextlib.suppress(UIQueueError):
                        await self._dismiss_overlay_escape(
                            reason="abort_unverified_search_overlay",
                            allowed_contexts=frozenset({"search_overlay", "context_menu"}),
                            root=root,
                        )
                    raise UIQueueError(
                        "target_mismatch",
                        f"No unique exact search candidate matched unnamed group {expected_titles!r}",
                        details={"expected_titles": expected_titles},
                    )
                elif has_non_contact_search_only(root, search_term=cur_term):
                    # Dropdown explicitly showed only Web Search / Chat History rows: never press Return
                    # (which would launch WeChat's 搜一搜 browser popup!).
                    if term_idx + 1 < len(search_terms):
                        continue
                    break
                elif len(search_terms) > 1 and term_idx > 0:
                    # Only fall back to blind Return on term_idx == 0 (locale-preferred term) when AT-SPI
                    # sees zero dropdown items; avoid pressing Return on trailing mismatched-locale fallbacks.
                    if term_idx + 1 < len(search_terms):
                        continue
                    break
                else:
                    await self._press_key_audited("Return", reason="confirm_search_query", root=root)

                matched_search = False
                if self._switch_settle_sec > 0:
                    root, _, matched_search = await self._poll_header_match(
                        expected_titles,
                        max_wait_sec=self._switch_settle_sec,
                        target=target,
                    )
                else:
                    root = await self._require_workspace_root(
                        include_messages=False,
                        include_chats_list=is_temp,
                    )
                    matched_search = self._target_matches_workspace(
                        root,
                        read_active_chat_title(root),
                        expected_titles,
                        target=target,
                    )

                if not matched_search and chosen is not None and clicked and not is_temp and is_search_overlay_active(root):
                    still_cand = self._pick_search_candidate(
                        find_search_candidates(root, search_term=cur_term),
                        expected_titles,
                        cur_term,
                        exact_unique_only=False,
                    )
                    if still_cand is not None and still_cand.has_bounds:
                        cx2, cy2 = still_cand.center
                        await self._x11.click(cx2, cy2, clicks=2)
                        if self._switch_settle_sec > 0:
                            root, _, matched_search = await self._poll_header_match(
                                expected_titles,
                                max_wait_sec=self._switch_settle_sec,
                                target=target,
                            )
                        else:
                            root = await self._require_workspace_root(
                                include_messages=False,
                                include_chats_list=False,
                            )
                            matched_search = self._target_matches_workspace(
                                root,
                                read_active_chat_title(root),
                                expected_titles,
                                target=target,
                            )

                if matched_search:
                    break
                await self._close_search_browser_windows(before_search_wins)

        # MANDATORY ANTI-WRONG-CHAT DOUBLE CHECK with retry loop for Qt header repaint lag:
        actual_title: str | None = None
        for attempt in range(retries):
            root, actual_title = await self._read_workspace_with_deep_title_fallback(
                include_messages=include_messages,
                include_chats_list=is_temp,
            )
            if self._target_matches_workspace(root, actual_title, expected_titles, target=target):
                return root
            if attempt + 1 < retries and interval_sec > 0:
                await asyncio.sleep(interval_sec)

        if not self._strict_title_verify:
            logger.warning(
                "strict_title_verify=False: active chat title %r did not match expected %r; proceeding",
                actual_title,
                expected_titles,
            )
            return root

        with contextlib.suppress(UIQueueError):
            await self._dismiss_overlay_escape(
                reason="abort_unverified_search_overlay",
                allowed_contexts=frozenset({"search_overlay", "context_menu"}),
                root=root,
            )
        raise UIQueueError(
            "target_mismatch",
            f"Active chat title {actual_title!r} does not match expected {expected_titles!r}",
            details={"actual_title": actual_title, "expected_titles": expected_titles},
        )

    async def _focus_chat_input(
        self,
        root: AtspiNode,
        *,
        expected_titles: Sequence[str] | None = None,
        target: dict[str, Any] | None = None,
    ) -> None:
        self._guard_no_exit_confirm(root)
        eff_expected = (
            list(expected_titles)
            if expected_titles is not None
            else [str(t) for t in (target.get("expected_titles", []) if target else ()) if str(t).strip()]
        )
        if eff_expected and self._strict_title_verify:
            actual_title = read_active_chat_title(root)
            if not self._target_matches_workspace(
                root,
                actual_title,
                eff_expected,
                target=target,
            ):
                raise UIQueueError(
                    "target_mismatch",
                    f"Pre-paste chat title {actual_title!r} does not match expected {eff_expected!r}",
                    details={"actual_title": actual_title, "expected_titles": eff_expected},
                )

        input_box = find_chat_input_box(root)
        if input_box is None or not input_box.has_bounds:
            raise UIQueueError(
                "target_mismatch",
                "Active chat composer input box is unavailable or has zero bounds; aborting paste",
            )
        ix, iy = input_box.center
        await self._x11.click(ix, iy)

    async def _trigger_send_key(self, root: AtspiNode) -> None:
        _ = find_send_button(root)
        await self._press_key_audited("Return", reason="submit_chat_composer", root=root)

    async def _type_single_group_mention(self, mention: Mapping[str, Any]) -> None:
        display_name = str(mention.get("display_name") or "").strip()
        if not display_name:
            return
        raw_token = str(mention.get("matched_token") or display_name).strip() or display_name
        wxid = str(mention.get("wxid") or "").strip()
        is_all = wxid == "notify@all" or display_name in {"所有人", "全体成员"} or raw_token.lower() == "all"

        if display_name.isascii() and not is_all:
            await self._x11.type_text(f"@{display_name}")
            await self._settle(self._mention_settle_sec)
            popup_root = await self._get_root()
            candidate = (
                find_mention_popup_candidates(popup_root, display_name) if popup_root is not None else None
            )
            if candidate is not None:
                clicked = await self._click_node_or_coords(candidate)
                if not clicked:
                    await self._x11.key_press("Return")
            elif raw_token != display_name:
                for _ in range(self._count_backspace_graphemes(display_name)):
                    await self._x11.key_press("BackSpace")
                await self._set_clipboard_text(f"{raw_token} ")
                await self._x11.hotkey("ctrl", "v")
            else:
                await self._x11.type_text(" ")
            return

        # CJK / Emoji / @all: type pure ASCII '@' via XTEST (avoiding fragile `xdotool type "@中文"`),
        # optionally filter via clipboard paste if popup is open, and fall back losslessly if absent.
        await self._x11.type_text("@")
        await self._settle(self._mention_settle_sec)
        popup_root = await self._get_root()
        candidate = (
            find_mention_popup_candidates(popup_root, display_name) if popup_root is not None else None
        )
        pasted_filter = False
        if candidate is None and not is_all and _has_open_mention_popup(popup_root):
            await self._set_clipboard_text(display_name)
            await self._x11.hotkey("ctrl", "v")
            pasted_filter = True
            await self._settle(self._mention_settle_sec)
            popup_root = await self._get_root()
            candidate = (
                find_mention_popup_candidates(popup_root, display_name) if popup_root is not None else None
            )

        if candidate is not None:
            clicked = await self._click_node_or_coords(candidate)
            if not clicked:
                await self._x11.key_press("Return")
            return

        # Lossless fallback (e.g. non-admin @all or member absent from popup): leave exact `@{raw_token} `
        if not pasted_filter:
            await self._set_clipboard_text(f"{raw_token} ")
            await self._x11.hotkey("ctrl", "v")
        elif raw_token == display_name:
            await self._x11.type_text(" ")
        else:
            for _ in range(self._count_backspace_graphemes(display_name)):
                await self._x11.key_press("BackSpace")
            await self._set_clipboard_text(f"{raw_token} ")
            await self._x11.hotkey("ctrl", "v")

    @staticmethod
    def _count_backspace_graphemes(text: str) -> int:
        """Count extended grapheme clusters deleted per Qt QTextCursor BackSpace press."""
        import unicodedata

        if not text:
            return 0
        clusters = 0
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            clusters += 1
            i += 1
            if ch == "\r" and i < n and text[i] == "\n":
                i += 1
                continue
            if 0x1F1E6 <= ord(ch) <= 0x1F1FF and i < n and 0x1F1E6 <= ord(text[i]) <= 0x1F1FF:
                i += 1
            while i < n:
                nxt = text[i]
                cp = ord(nxt)
                cat = unicodedata.category(nxt)
                if (
                    cat in {"Mn", "Mc", "Me"}
                    or 0xFE00 <= cp <= 0xFE0F
                    or 0xE0100 <= cp <= 0xE01EF
                    or 0x1F3FB <= cp <= 0x1F3FF
                    or cp == 0x200C
                ):
                    i += 1
                    continue
                if cp == 0x200D:
                    i += 1
                    if i < n:
                        i += 1
                    continue
                break
        return clusters

    async def _type_group_mentions(self, mentions: Sequence[dict[str, str]]) -> None:
        """Select each group mention from WeChat's '@' popup without losing characters on fallback."""
        for mention in mentions:
            await self._type_single_group_mention(mention)

    async def _locate_chat_bubble_with_diag(
        self,
        root: AtspiNode,
        *,
        is_outbound: bool,
        side_offset: int,
        total_offset: int = 0,
        hint_text: str = "",
        msg_type: str = "",
        is_group: bool = False,
    ) -> tuple[AtspiNode | None, tuple[int, int] | None, str, tuple[int, int, int, int]]:
        self._last_locate_screen = None
        norm_mtype = (msg_type or "").strip().lower()
        viewport = detect_messages_viewport_bounds(root)
        rows = list_chat_message_rows(root)
        if norm_mtype == "voice" and not hint_text:
            bubble = find_voice_message_bubble(
                root,
                is_outbound=is_outbound,
                side_offset=side_offset,
            )
        else:
            bubble = find_chat_message_bubble(
                root,
                is_outbound=is_outbound,
                side_offset=side_offset,
                hint_text=hint_text,
            )
        if bubble is not None and bubble.has_bounds and rows:
            newer_full_rows = sum(1 for r in rows if r.y >= bubble.bottom - 4)
            if newer_full_rows > max(0, int(total_offset)):
                # Narrow AT-SPI text node belongs to an older row above a delegate-painted media row
                bubble = None

        if bubble is not None and bubble.has_bounds:
            return bubble, bubble.center, "atspi_bubble", viewport

        screen: bytes | None = None
        capture_fn = getattr(self._x11, "capture_screen_png", None)
        if rows:
            screen = await capture_fn() if callable(capture_fn) else None
            self._last_locate_screen = screen
            if screen:
                refined = await asyncio.to_thread(
                    refine_bubble_point_in_rows_pillow,
                    screen,
                    [r.bounds for r in rows],
                    is_outbound=is_outbound,
                    side_offset=side_offset,
                    total_offset=total_offset,
                    pane_bounds=viewport,
                )
                if refined is not None:
                    row_idx, pt = refined
                    return rows[row_idx], pt, "atspi_row_pillow", viewport

            pos = len(rows) - 1 - max(0, int(total_offset))
            if 0 <= pos < len(rows):
                target_row = rows[pos]
                anchor_pt = compute_row_bubble_anchor(
                    target_row.bounds,
                    is_outbound=is_outbound,
                    is_group=is_group,
                    pane_bounds=viewport,
                )
                return target_row, anchor_pt, "atspi_row_anchor", viewport

        if screen is None and callable(capture_fn):
            screen = await capture_fn()
            self._last_locate_screen = screen
        if screen:
            # When `side_offset > 0` for voice/text, newer messages on the same side may be non-green photos/cards;
            # `find_media_bubble_pillow` counts ALL visual bubbles 1:1 with WCDB `side_offset`.
            prefer_all_bubble_diff = norm_mtype in {
                "image",
                "video",
                "file",
                "sticker",
                "channels",
                "channels_live",
                "chat_history",
            } or (norm_mtype == "voice" and side_offset > 0)
            if prefer_all_bubble_diff:
                media_pt = await asyncio.to_thread(
                    find_media_bubble_pillow,
                    screen,
                    is_outbound=is_outbound,
                    side_offset=side_offset,
                    viewport=viewport,
                )
                if media_pt is not None:
                    return None, media_pt, "pillow_media", viewport

            coords = await asyncio.to_thread(
                find_chat_bubble_pillow,
                screen,
                is_outbound=is_outbound,
                side_offset=side_offset,
                viewport=viewport,
            )
            if coords is not None:
                return None, coords, "pillow_bubble", viewport

            if not prefer_all_bubble_diff:
                media_pt = await asyncio.to_thread(
                    find_media_bubble_pillow,
                    screen,
                    is_outbound=is_outbound,
                    side_offset=side_offset,
                    viewport=viewport,
                )
                if media_pt is not None:
                    return None, media_pt, "pillow_media", viewport

        return None, None, "none", viewport

    async def _locate_chat_bubble_coords(
        self,
        root: AtspiNode,
        *,
        is_outbound: bool,
        side_offset: int,
        total_offset: int = 0,
        hint_text: str = "",
        msg_type: str = "",
        is_group: bool = False,
    ) -> tuple[AtspiNode | None, tuple[int, int] | None]:
        bubble, coords, _kind, _vp = await self._locate_chat_bubble_with_diag(
            root,
            is_outbound=is_outbound,
            side_offset=side_offset,
            total_offset=total_offset,
            hint_text=hint_text,
            msg_type=msg_type,
            is_group=is_group,
        )
        return bubble, coords

    def _call_inspect_with_max_offset(
        self,
        inspect_fn: Callable[..., dict[str, Any] | None],
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any] | None:
        eff_limit = max(25, self._history_max_offset + 5)
        try:
            return inspect_fn(thread_id, msg_uid=msg_uid, svr_id=svr_id, max_offset=eff_limit)
        except TypeError:
            return inspect_fn(thread_id, msg_uid=msg_uid, svr_id=svr_id)

    async def _extract_row_click_candidates(
        self,
        target_row: AtspiNode,
        *,
        is_outbound: bool,
        is_group: bool,
        viewport: tuple[int, int, int, int],
        kind_prefix: str,
    ) -> tuple[list[tuple[int, int]], str]:
        candidates: list[tuple[int, int]] = []
        loc_kind = "none"
        vis_bounds = _visible_row_bounds_in_viewport(target_row.bounds, viewport)
        capture_fn = getattr(self._x11, "capture_screen_png", None)
        if callable(capture_fn):
            screen = await capture_fn()
            if screen:
                refined = await asyncio.to_thread(
                    refine_bubble_point_in_rows_pillow,
                    screen,
                    [vis_bounds],
                    is_outbound=is_outbound,
                    side_offset=0,
                    total_offset=0,
                    pane_bounds=viewport,
                )
                if refined is not None:
                    candidates.append(_clamp_point_to_viewport(refined[1], viewport))
                    loc_kind = f"{kind_prefix}_pillow"
        anchor_pt = _clamp_point_to_viewport(
            compute_row_bubble_anchor(
                vis_bounds,
                is_outbound=is_outbound,
                is_group=is_group,
                pane_bounds=viewport,
            ),
            viewport,
        )
        if anchor_pt not in candidates:
            candidates.append(anchor_pt)
            if loc_kind == "none":
                loc_kind = f"{kind_prefix}_anchor"
        return candidates, loc_kind

    async def _locate_historical_chat_bubble(
        self,
        root: AtspiNode,
        *,
        thread_id: str,
        meta: dict[str, Any],
        is_group: bool,
        scroll_state: _HistoricalScrollState,
        require_unambiguous: bool = False,
        require_top_visible: bool = False,
        pass0_fallback: Callable[
            [AtspiNode, tuple[int, int, int, int]],
            Awaitable[tuple[AtspiNode | None, list[tuple[int, int]], str, tuple[int, int, int, int]]],
        ]
        | None = None,
    ) -> _HistoricalLocateResult:
        """Locate a chat bubble via Pass-0 fast path or bounded upward scrolling + contiguous WCDB window DP."""
        is_outbound = bool(meta.get("is_outbound"))
        side_offset = int(meta.get("side_offset") or 0)
        total_offset = max(int(meta.get("total_offset") or 0), side_offset)
        viewport = detect_messages_viewport_bounds(root)
        scroll_state.viewport = viewport

        self_nick = str(getattr(self._watcher, "self_nickname", "") or "")
        window_messages: list[dict[str, Any]] | None = None
        target_lid = int(meta.get("local_id") or 0)
        list_win_fn = getattr(self._watcher, "list_recent_messages_window", None)
        if callable(list_win_fn) and target_lid > 0:
            with contextlib.suppress(Exception):
                win_res = list_win_fn(
                    thread_id,
                    min_local_id=target_lid,
                    context_before=6,
                    limit=max(80, total_offset + 25),
                )
                if isinstance(win_res, list) and win_res:
                    window_messages = win_res

        async def _maybe_nudge_top_clipped_row(
            cur_root: AtspiNode,
            cur_row: AtspiNode,
            cur_vp: tuple[int, int, int, int],
            *,
            at_bottom: bool,
        ) -> tuple[AtspiNode, AtspiNode, tuple[int, int, int, int]]:
            for _nudge_try in range(2 if require_top_visible else 1):
                if not cur_row.has_bounds:
                    return cur_root, cur_row, cur_vp
                vis_top = max(cur_row.y, cur_vp[1])
                vis_bot = min(cur_row.bottom, cur_vp[3])
                vis_h = vis_bot - vis_top
                min_vis_h = min(44, max(24, cur_row.height // 2))
                if cur_row.y >= cur_vp[1] + 4:
                    return cur_root, cur_row, cur_vp
                if not require_top_visible and vis_h >= min_vis_h:
                    return cur_root, cur_row, cur_vp
                vp_cx = (cur_vp[0] + cur_vp[2]) // 2
                vp_cy = (cur_vp[1] + cur_vp[3]) // 2
                await self._x11.click(vp_cx, vp_cy, button=4, clicks=2)
                scroll_state.scrolled_up_clicks += 2
                scroll_state.scroll_steps += 1
                if self._switch_settle_sec > 0:
                    await self._settle(min(self._switch_settle_sec, 0.10))
                nudged_root = await self._get_workspace_root(include_messages=True, include_chats_list=False)
                if nudged_root is None:
                    nudged_root = await self._get_root()
                if nudged_root is None:
                    return cur_root, cur_row, cur_vp
                nudged_vp = detect_messages_viewport_bounds(nudged_root)
                scroll_state.viewport = nudged_vp
                nudged_rows = list_chat_message_rows(nudged_root)
                nudged_hit = find_visible_chat_row_for_targets(
                    nudged_rows,
                    [meta],
                    self_nickname=self_nick,
                    at_bottom=at_bottom and scroll_state.scrolled_up_clicks == 0,
                    window_messages=window_messages,
                    require_unambiguous=require_unambiguous,
                )
                if nudged_hit is None:
                    return nudged_root, cur_row, nudged_vp
                cur_root, cur_row, cur_vp = nudged_root, nudged_hit[0], nudged_vp
            return cur_root, cur_row, cur_vp

        # 1. Pass 0 (`at_bottom=True`, 0 wheel clicks)
        visible_rows = list_chat_message_rows(root)
        if visible_rows:
            direct_hit = find_visible_chat_row_for_targets(
                visible_rows,
                [meta],
                self_nickname=self_nick,
                at_bottom=True,
                window_messages=window_messages,
                require_unambiguous=require_unambiguous,
            )
            if direct_hit is not None:
                target_row = direct_hit[0]
                root, target_row, viewport = await _maybe_nudge_top_clipped_row(
                    root,
                    target_row,
                    viewport,
                    at_bottom=True,
                )
                cands, loc_kind = await self._extract_row_click_candidates(
                    target_row,
                    is_outbound=is_outbound,
                    is_group=is_group,
                    viewport=viewport,
                    kind_prefix="row_direct",
                )
                if cands:
                    return _HistoricalLocateResult(
                        root=root,
                        bubble=target_row,
                        coords=cands[0],
                        click_candidates=cands,
                        locator_kind=loc_kind,
                        viewport=viewport,
                    )

        if pass0_fallback is not None and total_offset <= 15 and side_offset <= 12:
            fb_bubble, fb_cands, fb_kind, fb_vp = await pass0_fallback(root, viewport)
            viewport = fb_vp
            scroll_state.viewport = fb_vp
            if fb_cands:
                return _HistoricalLocateResult(
                    root=root,
                    bubble=fb_bubble,
                    coords=fb_cands[0],
                    click_candidates=fb_cands,
                    locator_kind=fb_kind,
                    viewport=fb_vp,
                )

        # 2. Bounded upward wheel-scroll search (`step = 1 .. history_max_scroll_steps`)
        if (
            not visible_rows
            or self._history_max_scroll_steps <= 0
            or self._history_max_offset <= 15
            or total_offset > self._history_max_offset
        ):
            return _HistoricalLocateResult(
                root=root,
                bubble=None,
                coords=None,
                click_candidates=[],
                locator_kind="none",
                viewport=viewport,
            )

        last_sig: tuple[Any, ...] = (
            visible_rows[0].display_text or visible_rows[0].name,
            visible_rows[-1].display_text or visible_rows[-1].name,
            len(visible_rows),
            visible_rows[0].bounds,
            visible_rows[-1].bounds,
        )
        stagnant_scrolls = 0

        for _step in range(self._history_max_scroll_steps):
            vp_cx = (viewport[0] + viewport[2]) // 2
            vp_cy = (viewport[1] + viewport[3]) // 2
            await self._x11.click(vp_cx, vp_cy, button=4, clicks=5)
            scroll_state.scrolled_up_clicks += 5
            scroll_state.scroll_steps += 1
            if self._switch_settle_sec > 0:
                await self._settle(min(self._switch_settle_sec, 0.15))

            scrolled_root = await self._get_workspace_root(include_messages=True, include_chats_list=False)
            if scrolled_root is None:
                scrolled_root = await self._get_root()
            if scrolled_root is None:
                break
            root = scrolled_root
            viewport = detect_messages_viewport_bounds(root)
            scroll_state.viewport = viewport
            scrolled_rows = list_chat_message_rows(root)
            if not scrolled_rows:
                break

            hit = find_visible_chat_row_for_targets(
                scrolled_rows,
                [meta],
                self_nickname=self_nick,
                at_bottom=False,
                window_messages=window_messages,
                require_unambiguous=require_unambiguous,
            )
            if hit is not None:
                target_row = hit[0]
                root, target_row, viewport = await _maybe_nudge_top_clipped_row(
                    root,
                    target_row,
                    viewport,
                    at_bottom=False,
                )
                cands, loc_kind = await self._extract_row_click_candidates(
                    target_row,
                    is_outbound=is_outbound,
                    is_group=is_group,
                    viewport=viewport,
                    kind_prefix="scrolled_row",
                )
                if cands:
                    return _HistoricalLocateResult(
                        root=root,
                        bubble=target_row,
                        coords=cands[0],
                        click_candidates=cands,
                        locator_kind=loc_kind,
                        viewport=viewport,
                    )

            sig = (
                scrolled_rows[0].display_text or scrolled_rows[0].name,
                scrolled_rows[-1].display_text or scrolled_rows[-1].name,
                len(scrolled_rows),
                scrolled_rows[0].bounds,
                scrolled_rows[-1].bounds,
            )
            if sig == last_sig:
                stagnant_scrolls += 1
                if stagnant_scrolls >= 2:
                    break
            else:
                last_sig = sig
                stagnant_scrolls = 0

        return _HistoricalLocateResult(
            root=root,
            bubble=None,
            coords=None,
            click_candidates=[],
            locator_kind="none",
            viewport=viewport,
        )

    async def _restore_messages_scroll_bottom(
        self,
        scroll_state: _HistoricalScrollState,
    ) -> None:
        """Deterministically scroll the Messages pane back to the bottom after upward scroll search.

        Never sends bare `Escape` when no context menu or media preview overlay is active so an
        attached native `49/57` quote chip on the composer is preserved intact.
        """
        if scroll_state.scrolled_up_clicks <= 0:
            return
        with contextlib.suppress(Exception):
            cur_root = await self._get_root()
            viewport = scroll_state.viewport
            if cur_root is not None:
                viewport = detect_messages_viewport_bounds(cur_root)
                if is_context_menu_open(cur_root) or find_media_preview_window(cur_root) is not None:
                    await self._dismiss_overlay_escape(
                        reason="restore_scroll_bottom_overlay",
                        allowed_contexts=frozenset({"context_menu", "media_preview_window"}),
                        root=cur_root,
                    )
                    if self._switch_settle_sec > 0:
                        await self._settle(min(0.10, self._switch_settle_sec))

            vp_l, vp_t, vp_r, vp_b = viewport
            cx = (vp_l + vp_r) // 2
            cy = (vp_t + vp_b) // 2
            target_down_clicks = scroll_state.scrolled_up_clicks + 12
            max_batches = max(2, scroll_state.scroll_steps + 3)
            batch_clicks = max(8, (target_down_clicks + max_batches - 1) // max_batches)
            sent_down = 0
            prev_bot_sig: tuple[Any, ...] | None = None

            for _ in range(max_batches):
                await self._x11.click(cx, cy, button=5, clicks=batch_clicks)
                sent_down += batch_clicks
                if self._switch_settle_sec > 0:
                    await self._settle(min(0.14, max(0.05, self._switch_settle_sec)))
                if sent_down < scroll_state.scrolled_up_clicks:
                    continue
                chk_root = await self._get_workspace_root(include_messages=True, include_chats_list=False)
                if chk_root is None:
                    chk_root = await self._get_root()
                chk_rows = list_chat_message_rows(chk_root) if chk_root is not None else []
                if chk_rows:
                    bot_sig = (
                        chk_rows[-1].display_text or chk_rows[-1].name,
                        chk_rows[-1].bounds,
                        len(chk_rows),
                    )
                    if prev_bot_sig is not None and bot_sig == prev_bot_sig and sent_down >= target_down_clicks:
                        break
                    prev_bot_sig = bot_sig
                elif sent_down >= target_down_clicks:
                    break

    async def _revoke_in_active_chat(
        self,
        clean_tid: str,
        *,
        clean_uid: str,
        clean_svr: str,
        require_text: bool = False,
    ) -> tuple[dict[str, Any], int, str, int]:
        """Validate revocability, switch chat, scroll up if needed, right-click '撤回', and confirm in WCDB."""
        target = self._watcher.resolve_contact_target(clean_tid)
        if target is None:
            raise UIQueueError("target_not_found", f"Unknown contact or chatroom: {clean_tid}")

        inspect_fn = getattr(self._watcher, "inspect_revocable_message", None)
        meta: dict[str, Any] | None = None
        if callable(inspect_fn):
            meta = self._call_inspect_with_max_offset(
                inspect_fn,
                clean_tid,
                msg_uid=clean_uid,
                svr_id=clean_svr,
            )
            if meta is None:
                raise UIQueueError("not_found", f"Message not found in WCDB: {clean_uid or clean_svr}")
            if require_text and str(meta.get("msg_type") or "text") != "text":
                raise UIQueueError("replace_not_text", "仅纯文本消息支持编辑撤回重发")
            if not meta.get("eligible"):
                reason = str(meta.get("reason") or "")
                if reason == "expired":
                    raise UIQueueError("recall_window_expired", "Message has exceeded WeChat recall time limit")
                raise UIQueueError("not_eligible", f"Message is not eligible for WeChat recall ({reason})")

        target_local_id = int(meta["local_id"]) if meta and meta.get("local_id") else 0
        resolved_svr = str((meta or {}).get("svr_id") or clean_svr)
        hint_text = str((meta or {}).get("text") or "")
        outbound_offset = int((meta or {}).get("outbound_offset") or 0)
        total_offset = max(int((meta or {}).get("total_offset") or 0), outbound_offset)
        if total_offset > self._history_max_offset:
            raise UIQueueError(
                "revoke_ui_failed",
                "目标消息已被过多新消息滚出当前可回溯可视区，请在手机微信撤回",
            )

        before_local_id = int(self._watcher.get_max_local_id(clean_tid))
        root = await self._ensure_active_chat(target, include_messages=True)
        is_group = bool(target.get("is_group")) or clean_tid.endswith("@chatroom")

        loc_meta: dict[str, Any] = dict(meta or {})
        loc_meta.setdefault("local_id", target_local_id)
        loc_meta.setdefault("is_outbound", True)
        loc_meta.setdefault("side_offset", outbound_offset)
        loc_meta["total_offset"] = total_offset
        if target_local_id > 0:
            loc_meta.setdefault("msg_uid", f"{clean_tid}:{target_local_id}")

        async def _revoke_pass0_fallback(
            cur_root: AtspiNode,
            cur_vp: tuple[int, int, int, int],
        ) -> tuple[AtspiNode | None, list[tuple[int, int]], str, tuple[int, int, int, int]]:
            bubble_node = find_outgoing_message_bubble(
                cur_root,
                hint_text=hint_text,
                outbound_offset=outbound_offset,
            )
            if bubble_node is not None and bubble_node.has_bounds:
                return bubble_node, [bubble_node.center], "atspi_outgoing", cur_vp
            screen = await self._x11.capture_screen_png()
            pt = await asyncio.to_thread(find_outgoing_bubble_pillow, screen, outbound_offset=outbound_offset)
            if pt is not None:
                return None, [pt], "pillow_outgoing", cur_vp
            return None, [], "none", cur_vp

        scroll_state = _HistoricalScrollState(viewport=detect_messages_viewport_bounds(root))
        try:
            loc = await self._locate_historical_chat_bubble(
                root,
                thread_id=clean_tid,
                meta=loc_meta,
                is_group=is_group,
                scroll_state=scroll_state,
                require_unambiguous=True,
                pass0_fallback=_revoke_pass0_fallback,
            )
            if not loc.click_candidates:
                raise UIQueueError(
                    "revoke_ui_failed",
                    "未能在当前聊天可视区定位到目标自发消息气泡，请在手机微信撤回",
                )

            revoke_item: AtspiNode | None = None
            menu_root: AtspiNode | None = None
            settle_sec = max(self._switch_settle_sec, 0.05) if self._switch_settle_sec > 0 else 0.0
            for idx, cand_pt in enumerate(loc.click_candidates):
                await self._x11.click(cand_pt[0], cand_pt[1], button=3)
                await self._settle(settle_sec)
                menu_root = await self._get_root()
                revoke_item = find_context_menu_revoke_item(menu_root)
                if revoke_item is not None:
                    break
                if idx + 1 < len(loc.click_candidates):
                    if is_context_menu_open(menu_root):
                        with contextlib.suppress(Exception):
                            await self._dismiss_overlay_escape(
                                reason="retry_revoke_context_menu",
                                allowed_contexts=frozenset({"context_menu"}),
                                root=menu_root,
                            )
                        if self._switch_settle_sec > 0:
                            await self._settle(min(self._switch_settle_sec, 0.08))

            if revoke_item is None:
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="close_revoke_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                raise UIQueueError(
                    "recall_window_expired",
                    "右键菜单无「撤回」选项（可能已超过微信撤回时限）",
                )

            if not await self._click_node_or_coords(revoke_item):
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="close_revoke_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                raise UIQueueError("revoke_ui_failed", "未能点击右键菜单「撤回」项")

            await self._settle(self._switch_settle_sec)
        finally:
            await self._restore_messages_scroll_bottom(scroll_state)

        wait_fn = getattr(self._watcher, "wait_for_revoke_confirm", None)
        if callable(wait_fn):
            confirmed = await wait_fn(
                clean_tid,
                target_local_id,
                before_local_id,
                svr_id=resolved_svr,
                timeout=min(self._db_confirm_timeout, 5.0),
            )
            if confirmed is None:
                raise UIQueueError(
                    "db_confirm_timeout",
                    f"Timed out waiting for WCDB recall confirmation on {clean_tid}",
                )

        return target, target_local_id, resolved_svr, before_local_id

    @serialized_ui_op
    async def capture_screen(self) -> bytes:
        """Capture the current :1 X11 root window PNG under the global UI lock."""
        return await self._x11.capture_screen_png()

    async def _click_login_target_and_wait(
        self,
        *,
        node: AtspiNode | None,
        center: tuple[int, int] | None,
        is_done: Callable[[str, dict[str, Any]], bool],
        label: str = "",
    ) -> tuple[AtspiNode | None, str, dict[str, Any]]:
        """Click a login control and wait for state transition, retrying with direct X11 click if AT-SPI was a no-op."""
        x11_clicked = False
        fallback_xy: tuple[int, int] | None = (
            node.center if (isinstance(node, AtspiNode) and node.has_bounds) else center
        )

        if isinstance(node, AtspiNode):
            if not self._is_forbidden_window_control(node):
                if await async_click_node(self._atspi, node):
                    logger.info("Login UI click via AT-SPI action: label=%r bounds=%s", label or node.display_text, node.bounds)
                elif fallback_xy is not None:
                    logger.info("Login UI click via X11 coords: label=%r coords=%s", label or node.display_text, fallback_xy)
                    await self._x11.click(fallback_xy[0], fallback_xy[1])
                    x11_clicked = True
        elif fallback_xy is not None:
            logger.info("Login UI click via X11 coords: label=%r coords=%s", label, fallback_xy)
            await self._x11.click(fallback_xy[0], fallback_xy[1])
            x11_clicked = True

        async def _sample() -> tuple[AtspiNode | None, str, dict[str, Any]]:
            r = await self._get_root()
            st = detect_login_state(r, self._wechat_running_fn())
            tgt = find_relogin_or_qr_target(r) if r is not None else {"kind": "none"}
            return r, st, tgt

        if self._switch_settle_sec <= 0:
            return await _sample()

        total_wait = min(2.5, max(self._switch_settle_sec * 10.0, self._switch_settle_sec))
        poll_step = max(0.01, min(self._switch_settle_sec, 0.30))
        retry_at = min(total_wait * 0.35, 0.65)
        elapsed = 0.0
        new_root: AtspiNode | None = None
        new_state = "offline"
        new_target: dict[str, Any] = {"kind": "none"}

        while elapsed < total_wait:
            sleep_for = min(poll_step, max(0.0, total_wait - elapsed))
            if sleep_for > 0:
                await self._settle(sleep_for)
            elapsed += sleep_for
            new_root, new_state, new_target = await _sample()
            if is_done(new_state, new_target):
                break
            if not x11_clicked and fallback_xy is not None and elapsed >= retry_at:
                logger.info(
                    "Login control %r did not transition after AT-SPI click; retrying via X11 coords %s",
                    label,
                    fallback_xy,
                )
                await self._x11.click(fallback_xy[0], fallback_xy[1])
                x11_clicked = True

        return new_root, new_state, new_target

    @serialized_ui_op
    async def trigger_login_action(
        self,
        *,
        template_png: bytes | None = None,
        allow_qr: bool = True,
        force_qr: bool = False,
    ) -> dict[str, Any]:
        """Trigger one-click relogin if available, switch to QR when `force_qr=True`, or capture QR when `allow_qr=True`."""
        running = self._wechat_running_fn()
        root = await self._get_root() if running else None
        state = detect_login_state(root, running)
        logout_reason = detect_logout_reason(root)

        if state == "offline":
            return {
                "ok": True,
                "action": "offline",
                "login_state": "offline",
                "login_ui_kind": "offline",
                "can_switch_account": False,
                "logout_reason": logout_reason,
                "image_png_b64": "",
                "message": "WeChat is currently offline or starting up.",
            }

        if state == "online":
            img_b64 = ""
            if allow_qr:
                screen = await self._x11.capture_screen_png()
                img_b64 = base64.b64encode(screen).decode("ascii")
            return {
                "ok": True,
                "action": "already_online",
                "login_state": "online",
                "login_ui_kind": "online",
                "can_switch_account": False,
                "logout_reason": "",
                "image_png_b64": img_b64,
                "message": "WeChat is already logged in.",
            }

        if not allow_qr and logout_reason == "kicked":
            return {
                "ok": True,
                "action": "kicked",
                "login_state": state,
                "login_ui_kind": state,
                "can_switch_account": False,
                "logout_reason": "kicked",
                "image_png_b64": "",
                "message": "检测到微信已在另一台设备登录，跳过自动重新登录。",
            }

        # When force_qr is requested during phone confirmation, back out via Switch Account / Cancel first.
        if force_qr and allow_qr and state == "confirm_wait" and root is not None:
            confirm_target = find_relogin_or_qr_target(root)
            back_node = confirm_target.get("switch_button") or confirm_target.get("cancel_button")
            back_center = confirm_target.get("switch_account_center")
            if isinstance(back_node, AtspiNode) or back_center is not None:
                root, state, _ = await self._click_login_target_and_wait(
                    node=back_node if isinstance(back_node, AtspiNode) else None,
                    center=back_center,
                    is_done=lambda st, _tgt: st != "confirm_wait",
                    label=back_node.display_text if isinstance(back_node, AtspiNode) else "switch_or_cancel",
                )
                logout_reason = detect_logout_reason(root)

        if state == "qr_ready" and root is not None:
            target = find_relogin_or_qr_target(root)
            if target["kind"] != "relogin_button" and logout_reason:
                dismiss_btn = find_logout_notice_dismiss_button(root)
                if dismiss_btn is not None:
                    await self._click_node_or_coords(dismiss_btn)
                    await self._settle(self._switch_settle_sec)
                    root = await self._get_root()
                    state = detect_login_state(root, self._wechat_running_fn())
                    target = find_relogin_or_qr_target(root) if root is not None else target

            if force_qr and allow_qr and target["kind"] == "relogin_button":
                sw_node = target.get("switch_button")
                sw_center = target.get("switch_account_center")
                if isinstance(sw_node, AtspiNode) or sw_center is not None:
                    root, state, target = await self._click_login_target_and_wait(
                        node=sw_node if isinstance(sw_node, AtspiNode) else None,
                        center=sw_center,
                        is_done=lambda st, tgt: st != "qr_ready" or tgt.get("kind") != "relogin_button",
                        label=sw_node.display_text if isinstance(sw_node, AtspiNode) else "Switch Account",
                    )
                if target.get("qr_expired") and target.get("refresh_button") is not None:
                    ref_btn = target["refresh_button"]
                    if isinstance(ref_btn, AtspiNode):
                        await self._click_node_or_coords(ref_btn)
                        await self._settle(max(self._switch_settle_sec, 0.35) if self._switch_settle_sec > 0 else 0.0)
                        refreshed_root = await self._get_root()
                        if refreshed_root is not None:
                            root = refreshed_root
                            state = detect_login_state(root, self._wechat_running_fn())
                            target = find_relogin_or_qr_target(root)
                still_relogin = state == "qr_ready" and target.get("kind") == "relogin_button"
                img_b64 = ""
                if state == "qr_ready" and not still_relogin:
                    screen = await self._x11.capture_screen_png()
                    img_bytes, crop_valid = await asyncio.to_thread(_select_login_qr_png, screen, target)
                    if not crop_valid and self._switch_settle_sec > 0:
                        await self._settle(max(self._switch_settle_sec, 0.35))
                        retry_screen = await self._x11.capture_screen_png()
                        retry_img, retry_valid = await asyncio.to_thread(_select_login_qr_png, retry_screen, target)
                        if retry_valid:
                            img_bytes = retry_img
                    img_b64 = base64.b64encode(img_bytes).decode("ascii")
                can_switch = bool(
                    target.get("switch_button") is not None or target.get("switch_account_center") is not None
                )
                return {
                    "ok": True,
                    "action": "relogin_prompt" if still_relogin else "switched_to_qr",
                    "login_state": state,
                    "login_ui_kind": "relogin_prompt" if still_relogin else ("qr_code" if state == "qr_ready" else state),
                    "can_switch_account": can_switch,
                    "logout_reason": detect_logout_reason(root),
                    "image_png_b64": img_b64,
                    "message": (
                        "Still on quick-login prompt; inspect desktop or retry Switch Account."
                        if still_relogin
                        else "Switched to QR login; scan the QR code with WeChat on your phone."
                    ),
                }

            if target["kind"] == "relogin_button":
                node = target.get("node")
                new_root, new_state, new_target = await self._click_login_target_and_wait(
                    node=node if isinstance(node, AtspiNode) else None,
                    center=target.get("center"),
                    is_done=lambda st, tgt: st != "qr_ready" or tgt.get("kind") != "relogin_button",
                    label=str(target.get("label") or "Log In"),
                )
                still_relogin = new_state == "qr_ready" and new_target.get("kind") == "relogin_button"
                img_b64 = ""
                if allow_qr and new_state == "qr_ready" and not still_relogin:
                    screen = await self._x11.capture_screen_png()
                    if new_root is not None:
                        img_bytes, _ = await asyncio.to_thread(_select_login_qr_png, screen, new_target)
                    else:
                        img_bytes = screen
                    img_b64 = base64.b64encode(img_bytes).decode("ascii")
                can_switch = bool(
                    new_target.get("switch_button") is not None
                    or new_target.get("switch_account_center") is not None
                    or new_target.get("cancel_button") is not None
                )
                return {
                    "ok": True,
                    "action": "clicked_relogin",
                    "login_state": new_state,
                    "login_ui_kind": (
                        "relogin_prompt" if still_relogin else ("qr_code" if new_state == "qr_ready" else new_state)
                    ),
                    "can_switch_account": can_switch,
                    "logout_reason": detect_logout_reason(new_root),
                    "image_png_b64": img_b64,
                    "message": f"Clicked {target['label']!r}; current state is {new_state}.",
                }

            if not allow_qr:
                return {
                    "ok": True,
                    "action": "qr_required",
                    "login_state": state,
                    "login_ui_kind": "qr_code",
                    "can_switch_account": False,
                    "logout_reason": logout_reason,
                    "image_png_b64": "",
                    "message": "当前需要扫码登录，无法自动完成",
                }

            if target.get("qr_expired") and target.get("refresh_button") is not None:
                ref_btn = target["refresh_button"]
                if isinstance(ref_btn, AtspiNode):
                    await self._click_node_or_coords(ref_btn)
                    await self._settle(max(self._switch_settle_sec, 0.35) if self._switch_settle_sec > 0 else 0.0)
                    refreshed_root = await self._get_root()
                    if refreshed_root is not None:
                        root = refreshed_root
                        state = detect_login_state(root, self._wechat_running_fn())
                        target = find_relogin_or_qr_target(root)

            screen = await self._x11.capture_screen_png()
            if template_png is not None:
                match_pt = await asyncio.to_thread(match_template_pillow, screen, template_png)
                if match_pt is not None:
                    await self._x11.click(match_pt[0], match_pt[1])
                    await self._settle(self._switch_settle_sec)
                    new_root = await self._get_root()
                    new_state = detect_login_state(new_root, self._wechat_running_fn())
                    screen = await self._x11.capture_screen_png()
                    return {
                        "ok": True,
                        "action": "clicked_template_fallback",
                        "login_state": new_state,
                        "login_ui_kind": new_state,
                        "can_switch_account": False,
                        "image_png_b64": base64.b64encode(screen).decode("ascii"),
                        "message": f"Clicked modal button via Pillow fallback; state is {new_state}.",
                    }

            img_bytes, crop_valid = await asyncio.to_thread(_select_login_qr_png, screen, target)
            if not crop_valid and self._switch_settle_sec > 0:
                await self._settle(max(self._switch_settle_sec, 0.35))
                retry_screen = await self._x11.capture_screen_png()
                retry_img, retry_valid = await asyncio.to_thread(_select_login_qr_png, retry_screen, target)
                if retry_valid:
                    img_bytes = retry_img
            return {
                "ok": True,
                "action": "qr_captured",
                "login_state": "qr_ready",
                "login_ui_kind": "qr_code",
                "can_switch_account": bool(
                    target.get("switch_button") is not None or target.get("switch_account_center") is not None
                ),
                "image_png_b64": base64.b64encode(img_bytes).decode("ascii"),
                "message": "Scan the QR code with WeChat on your phone to log in.",
            }

        return {
            "ok": True,
            "action": state,
            "login_state": state,
            "login_ui_kind": state,
            "can_switch_account": state == "confirm_wait",
            "logout_reason": logout_reason,
            "image_png_b64": "",
            "message": (
                "Please confirm login on your phone."
                if state == "confirm_wait"
                else "Security verification required; inspect via /screen or /vnc."
            ),
        }

    async def _try_activate_native_quote(
        self,
        root: AtspiNode,
        thread_id: str,
        *,
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
    ) -> bool:
        """Attempt right-click '引用' on a visible chat bubble; returns False cleanly on out-of-view/miss."""
        clean_uid = (reply_msg_uid or "").strip()
        clean_svr = (reply_svr_id or "").strip()
        if not clean_uid and not clean_svr:
            return False

        inspect_fn = getattr(self._watcher, "inspect_target_message", None)
        if not callable(inspect_fn):
            return False
        meta = self._call_inspect_with_max_offset(
            inspect_fn,
            thread_id,
            msg_uid=clean_uid,
            svr_id=clean_svr,
        )
        if not isinstance(meta, dict):
            logger.debug(
                "Native quote skipped (meta not found): thread=%s uid=%s svr=%s",
                thread_id,
                clean_uid,
                clean_svr,
            )
            return False
        if str(meta.get("msg_type") or "") in {"system", "pat", "transfer", "red_packet"}:
            logger.debug(
                "Native quote skipped (unsupported msg_type=%s): thread=%s uid=%s",
                meta.get("msg_type"),
                thread_id,
                clean_uid,
            )
            return False

        side_offset = int(meta.get("side_offset") or 0)
        total_offset = max(int(meta.get("total_offset") or 0), side_offset)
        if total_offset > self._history_max_offset:
            logger.debug(
                "Native quote skipped (exceeds history_max_offset=%d): thread=%s uid=%s total_offset=%d side_offset=%d",
                self._history_max_offset,
                thread_id,
                clean_uid,
                total_offset,
                side_offset,
            )
            return False

        is_outbound = bool(meta.get("is_outbound"))
        is_group = thread_id.endswith("@chatroom")
        hint = str(meta.get("text") or meta.get("channels_title") or meta.get("filename") or "").strip()

        async def _quote_pass0_fallback(
            cur_root: AtspiNode,
            _cur_vp: tuple[int, int, int, int],
        ) -> tuple[AtspiNode | None, list[tuple[int, int]], str, tuple[int, int, int, int]]:
            fb_cands: list[tuple[int, int]] = []
            _bubble, coords, fb_kind, fb_vp = await self._locate_chat_bubble_with_diag(
                cur_root,
                is_outbound=is_outbound,
                side_offset=side_offset,
                total_offset=total_offset,
                hint_text=hint,
                msg_type=str(meta.get("msg_type") or ""),
                is_group=is_group,
            )
            if coords is not None:
                fb_cands.append(coords)
                if _bubble is not None and _bubble.has_bounds and _bubble.role in {"list item", "table cell", "tree item"}:
                    alt_pt = compute_row_bubble_anchor(
                        _bubble.bounds,
                        is_outbound=is_outbound,
                        is_group=is_group,
                        pane_bounds=fb_vp,
                    )
                    if alt_pt not in fb_cands:
                        fb_cands.append(alt_pt)
            return _bubble, fb_cands, fb_kind, fb_vp

        scroll_state = _HistoricalScrollState(viewport=detect_messages_viewport_bounds(root))
        try:
            loc = await self._locate_historical_chat_bubble(
                root,
                thread_id=thread_id,
                meta=meta,
                is_group=is_group,
                scroll_state=scroll_state,
                pass0_fallback=_quote_pass0_fallback,
            )
            click_candidates = loc.click_candidates
            loc_kind = loc.locator_kind
            if not click_candidates:
                logger.info(
                    "Native quote fallback (bubble not located): thread=%s uid=%s svr=%s total_offset=%d side_offset=%d",
                    thread_id,
                    clean_uid,
                    clean_svr,
                    total_offset,
                    side_offset,
                )
                return False

            quote_labels = ("引用", "quote", "reply")
            quote_item: AtspiNode | None = None
            menu_root: AtspiNode | None = None
            settle_sec = max(self._switch_settle_sec, 0.08) if self._switch_settle_sec > 0 else 0.0

            for idx, cand_pt in enumerate(click_candidates):
                await self._x11.click(cand_pt[0], cand_pt[1], button=3)
                await self._settle(settle_sec)

                menu_root = await self._get_root()
                quote_item = find_context_menu_item(menu_root, quote_labels)
                if quote_item is None and self._switch_settle_sec > 0 and not is_context_menu_open(menu_root):
                    await self._settle(0.08)
                    menu_root = await self._get_root()
                    quote_item = find_context_menu_item(menu_root, quote_labels)
                if quote_item is not None:
                    break
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="close_quote_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                if idx + 1 < len(click_candidates) and self._switch_settle_sec > 0:
                    await self._settle(min(self._switch_settle_sec, 0.08))

            if quote_item is None:
                logger.info(
                    "Native quote fallback (context menu item not found): thread=%s uid=%s loc=%s pts=%s menu_open=%s",
                    thread_id,
                    clean_uid,
                    loc_kind,
                    click_candidates,
                    is_context_menu_open(menu_root),
                )
                return False

            if not await self._click_node_or_coords(quote_item):
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="close_quote_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                logger.info(
                    "Native quote fallback (failed clicking quote item): thread=%s uid=%s loc=%s",
                    thread_id,
                    clean_uid,
                    loc_kind,
                )
                return False

            await self._settle(min(self._switch_settle_sec, 0.15))
            logger.debug("Native quote activated: thread=%s uid=%s loc=%s", thread_id, clean_uid, loc_kind)
            return True
        finally:
            await self._restore_messages_scroll_bottom(scroll_state)

    async def send_text(
        self,
        thread_id: str,
        text: str,
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
        *,
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
    ) -> dict[str, Any]:
        """Serialize and send a text message (with native 49/57 quote reply, fallback quote prefix & @ mentions)."""
        if not thread_id or not thread_id.strip():
            raise UIQueueError("bad_request", "thread_id is required")
        if not text and not quote_prefix and not mentions:
            raise UIQueueError("bad_request", "text or mentions is required")
        return await self._send_text_locked(
            thread_id,
            text,
            enqueued_at=time.monotonic(),
            quote_prefix=quote_prefix,
            mentions=mentions,
            reply_msg_uid=reply_msg_uid,
            reply_svr_id=reply_svr_id,
        )

    @serialized_ui_op(urgent=True)
    async def _send_text_locked(
        self,
        thread_id: str,
        text: str,
        *,
        enqueued_at: float | None = None,
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
    ) -> dict[str, Any]:
        _ = enqueued_at
        try:
            return await asyncio.wait_for(
                self._do_send_text(
                    thread_id,
                    text,
                    quote_prefix=quote_prefix,
                    mentions=mentions,
                    reply_msg_uid=reply_msg_uid,
                    reply_svr_id=reply_svr_id,
                ),
                timeout=self._send_timeout_s,
            )
        except TimeoutError:
            raise UIQueueError(
                "ui_timeout",
                f"send_text timed out after {self._send_timeout_s:.1f}s on {thread_id}",
            ) from None

    async def _do_send_text(
        self,
        thread_id: str,
        text: str,
        *,
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
    ) -> dict[str, Any]:
        target = self._watcher.resolve_contact_target(thread_id)
        if target is None:
            raise UIQueueError("target_not_found", f"Unknown contact or chatroom: {thread_id}")

        before_local_id = int(self._watcher.get_max_local_id(thread_id))
        need_messages = bool(reply_msg_uid or reply_svr_id)
        root = await self._ensure_active_chat(target, include_messages=need_messages)

        native_quoted = False
        if need_messages:
            native_quoted = await self._try_activate_native_quote(
                root,
                thread_id,
                reply_msg_uid=reply_msg_uid,
                reply_svr_id=reply_svr_id,
            )
            root = await self._require_workspace_root(
                include_messages=False,
                include_chats_list=bool(target.get("is_temporary_title")),
            )

        await self._focus_chat_input(root, expected_titles=target.get("expected_titles"), target=target)

        is_group = bool(target.get("is_group")) or thread_id.endswith("@chatroom")
        confirmed = await self._paste_and_send_text_in_active_chat(
            root,
            thread_id=thread_id,
            is_group=is_group,
            before_local_id=before_local_id,
            text=text,
            quote_prefix="" if native_quoted else quote_prefix,
            mentions=mentions,
        )
        if confirmed is None:
            raise UIQueueError(
                "db_confirm_timeout",
                f"Timed out waiting for outbound DB confirmation on {thread_id} after local_id={before_local_id}",
            )

        local_id = int(confirmed["local_id"])
        svr_id = str(confirmed["svr_id"])
        msg_uid = str(confirmed.get("msg_uid") or f"{thread_id}:{local_id}")
        out: dict[str, Any] = {
            "ok": True,
            "thread_id": thread_id,
            "local_id": local_id,
            "svr_id": svr_id,
            "msg_uid": msg_uid,
        }
        if reply_msg_uid or reply_svr_id:
            out["native_quote"] = native_quoted
        return out

    async def _wait_outbound_n(
        self,
        thread_id: str,
        after_local_id: int,
        expected_count: int,
        *,
        timeout: float,
    ) -> list[dict[str, Any]]:
        batch_fn = getattr(self._watcher, "wait_for_outbound_messages", None)
        if callable(batch_fn):
            res = await batch_fn(
                thread_id,
                after_local_id,
                expected_count=expected_count,
                timeout=timeout,
            )
            return list(res or [])

        confirmed: list[dict[str, Any]] = []
        cursor_id = int(after_local_id)
        per_item_timeout = max(0.5, timeout / max(1, expected_count))
        for _ in range(expected_count):
            one = await self._watcher.wait_for_outbound_message(
                thread_id,
                cursor_id,
                timeout=per_item_timeout,
            )
            if one is None:
                break
            confirmed.append(one)
            cursor_id = max(cursor_id, int(one["local_id"]))
        return confirmed

    @staticmethod
    def _plan_group_mention_segments(
        text: str,
        mentions: Sequence[dict[str, str]] | None,
    ) -> tuple[list[dict[str, str]], list[tuple[str, Any]]]:
        """Split `text` around matched `@token` occurrences so mentions are never pasted twice.

        Returns `(unmatched_leading_mentions, ordered_segments)` where each segment is
        `("text", str)` or `("mention", dict)`.
        """
        if not mentions:
            return [], [("text", text)] if text else []
        if not text:
            return list(mentions), []

        unmatched: list[dict[str, str]] = []
        spans: list[tuple[int, int, dict[str, str]]] = []
        occupied: list[tuple[int, int]] = []

        for m in mentions:
            disp = str(m.get("display_name") or "").strip()
            raw_tok = str(m.get("matched_token") or "").strip()
            wxid = str(m.get("wxid") or "").strip()
            cand_tokens: list[str] = []
            for t in (raw_tok, disp):
                if t and t not in cand_tokens:
                    cand_tokens.append(t)
            if wxid == "notify@all" or disp in {"所有人", "全体成员"}:
                for extra in ("所有人", "全体成员", "all"):
                    if extra not in cand_tokens:
                        cand_tokens.append(extra)

            hit_span: tuple[int, int] | None = None
            for tok in cand_tokens:
                case_insens = tok.lower() == "all"
                hay = text.lower() if case_insens else text
                needle = f"@{tok.lower()}" if case_insens else f"@{tok}"
                start = 0
                while True:
                    idx = hay.find(needle, start)
                    if idx < 0:
                        break
                    end = idx + len(needle)
                    start = idx + 1
                    if idx > 0 and text[idx - 1].isascii() and (
                        text[idx - 1].isalnum() or text[idx - 1] in "._%+-"
                    ):
                        continue
                    if tok.isascii() and tok[-1].isalnum() and end < len(text):
                        nxt = text[end]
                        if nxt.isascii() and (nxt.isalnum() or nxt == "_"):
                            continue
                    if any(idx < oe and end > os for os, oe in occupied):
                        continue
                    # Consume at most one trailing space since WeChat's popup selection appends `\u2005`
                    if end < len(text) and text[end] in (" ", "\u2005", "\u00a0"):
                        end += 1
                    hit_span = (idx, end)
                    break
                if hit_span is not None:
                    break

            if hit_span is not None:
                occupied.append(hit_span)
                spans.append((hit_span[0], hit_span[1], m))
            else:
                unmatched.append(m)

        if not spans:
            return unmatched, [("text", text)] if text else []

        spans.sort(key=lambda item: item[0])
        segments: list[tuple[str, Any]] = []
        cursor = 0
        for s_start, s_end, m_obj in spans:
            if s_start > cursor:
                segments.append(("text", text[cursor:s_start]))
            segments.append(("mention", m_obj))
            cursor = s_end
        if cursor < len(text):
            segments.append(("text", text[cursor:]))
        return unmatched, segments

    async def _paste_and_send_text_in_active_chat(
        self,
        root: AtspiNode,
        *,
        thread_id: str,
        is_group: bool,
        before_local_id: int,
        text: str,
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any] | None:
        confirmed: dict[str, Any] | None = None
        try:
            if is_group and mentions:
                leading_unmatched, segments = self._plan_group_mention_segments(text, mentions)
                if leading_unmatched:
                    await self._type_group_mentions(leading_unmatched)

                lead_idx = 0
                while lead_idx < len(segments) and segments[lead_idx][0] == "mention":
                    await self._type_single_group_mention(segments[lead_idx][1])
                    lead_idx += 1

                tail_segments = segments[lead_idx:]
                if not tail_segments:
                    if quote_prefix:
                        await self._set_clipboard_text(quote_prefix)
                        await self._x11.hotkey("ctrl", "v")
                elif len(tail_segments) == 1 and tail_segments[0][0] == "text":
                    rem_body = str(tail_segments[0][1])
                    if quote_prefix:
                        rem_body = (
                            f"{quote_prefix}{rem_body}"
                            if (quote_prefix.endswith("\n") or not rem_body)
                            else f"{quote_prefix}\n{rem_body}"
                        )
                    if rem_body:
                        await self._set_clipboard_text(rem_body)
                        await self._x11.hotkey("ctrl", "v")
                else:
                    if quote_prefix:
                        if tail_segments[0][0] == "text":
                            first_txt = str(tail_segments[0][1])
                            merged_first = (
                                f"{quote_prefix}{first_txt}"
                                if (quote_prefix.endswith("\n") or not first_txt)
                                else f"{quote_prefix}\n{first_txt}"
                            )
                            tail_segments = [("text", merged_first), *tail_segments[1:]]
                        else:
                            q_prefix = quote_prefix if quote_prefix.endswith("\n") else f"{quote_prefix}\n"
                            await self._set_clipboard_text(q_prefix)
                            await self._x11.hotkey("ctrl", "v")
                    for seg_kind, seg_val in tail_segments:
                        if seg_kind == "text":
                            if seg_val:
                                await self._set_clipboard_text(str(seg_val))
                                await self._x11.hotkey("ctrl", "v")
                        else:
                            await self._type_single_group_mention(seg_val)
            else:
                body = text
                if quote_prefix:
                    if quote_prefix.endswith("\n") or not body:
                        body = f"{quote_prefix}{body}"
                    else:
                        body = f"{quote_prefix}\n{body}"
                if body:
                    await self._set_clipboard_text(body)
                    await self._x11.hotkey("ctrl", "v")

            await self._trigger_send_key(root)
            confirmed = await self._watcher.wait_for_outbound_message(
                thread_id,
                before_local_id,
                timeout=self._db_confirm_timeout,
            )
            return confirmed
        finally:
            if self._clipboard_pasted_at is not None:
                await self._scrub_clipboard(confirmed=confirmed is not None)

    async def send_media_batch(
        self,
        thread_id: str,
        file_paths: Sequence[Path | str],
        *,
        caption: str = "",
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Paste and send a batch of media files (chunked at <=9 per paste) under one UI lock + title check."""
        if not thread_id or not thread_id.strip():
            raise UIQueueError("bad_request", "thread_id is required")
        if not file_paths:
            raise UIQueueError("bad_request", "file_paths must contain at least one file")
        if len(file_paths) > MAX_BATCH_MEDIA_FILES:
            raise UIQueueError("bad_request", f"Batch size {len(file_paths)} exceeds maximum {MAX_BATCH_MEDIA_FILES}")

        resolved_paths: list[Path] = []
        for raw_p in file_paths:
            p = Path(raw_p)
            if not p.is_file():
                raise UIQueueError("media_not_found", f"Media file does not exist: {p}")
            resolved_paths.append(p.resolve())

        return await self._send_media_batch_locked(
            thread_id,
            resolved_paths,
            caption=caption,
            quote_prefix=quote_prefix,
            mentions=mentions,
        )

    @serialized_ui_op(urgent=True)
    async def _send_media_batch_locked(
        self,
        thread_id: str,
        resolved_paths: list[Path],
        *,
        caption: str = "",
        quote_prefix: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        target = self._watcher.resolve_contact_target(thread_id)
        if target is None:
            raise UIQueueError("target_not_found", f"Unknown contact or chatroom: {thread_id}")

        cursor_local_id = int(self._watcher.get_max_local_id(thread_id))
        root = await self._ensure_active_chat(target, include_messages=False)
        await self._focus_chat_input(root, expected_titles=target.get("expected_titles"), target=target)

        confirmed_items: list[dict[str, Any]] = []
        partial = False

        for start in range(0, len(resolved_paths), MAX_FILES_PER_PASTE):
            chunk = resolved_paths[start : start + MAX_FILES_PER_PASTE]
            await self._set_clipboard_files(chunk)
            await self._x11.hotkey("ctrl", "v")
            await self._trigger_send_key(root)

            chunk_timeout = max(self._db_confirm_timeout, 4.0 + 1.5 * len(chunk))
            chunk_hits = await self._wait_outbound_n(
                thread_id,
                cursor_local_id,
                len(chunk),
                timeout=chunk_timeout,
            )
            await self._scrub_clipboard(confirmed=len(chunk_hits) == len(chunk))
            for hit in chunk_hits:
                lid = int(hit["local_id"])
                sid = str(hit["svr_id"])
                uid = str(hit.get("msg_uid") or f"{thread_id}:{lid}")
                item_rec: dict[str, Any] = {"local_id": lid, "svr_id": sid, "msg_uid": uid}
                mtype = str(hit.get("msg_type") or hit.get("type") or "").strip()
                if mtype:
                    item_rec["msg_type"] = mtype
                confirmed_items.append(item_rec)
                cursor_local_id = max(cursor_local_id, lid)

            if len(chunk_hits) < len(chunk):
                if not confirmed_items:
                    raise UIQueueError(
                        "db_confirm_timeout",
                        f"Timed out waiting for outbound batch media DB confirmation on {thread_id}",
                    )
                partial = True
                break

        caption_result: dict[str, Any] | None = None
        caption_clean = caption.strip()
        has_trailing_text = bool(caption_clean or quote_prefix.strip() or mentions)
        caption_status = "unconfirmed" if has_trailing_text else "not_requested"
        if confirmed_items and not partial and has_trailing_text:
            is_group = bool(target.get("is_group")) or thread_id.endswith("@chatroom")
            try:
                fresh_root = await self._require_workspace_root(
                    include_messages=False,
                    include_chats_list=bool(target.get("is_temporary_title")),
                )
                await self._focus_chat_input(
                    fresh_root,
                    expected_titles=target.get("expected_titles"),
                    target=target,
                )
                cap_hit = await self._paste_and_send_text_in_active_chat(
                    fresh_root,
                    thread_id=thread_id,
                    is_group=is_group,
                    before_local_id=cursor_local_id,
                    text=caption_clean,
                    quote_prefix=quote_prefix,
                    mentions=mentions,
                )
                if cap_hit is not None:
                    c_lid = int(cap_hit["local_id"])
                    c_sid = str(cap_hit["svr_id"])
                    c_uid = str(cap_hit.get("msg_uid") or f"{thread_id}:{c_lid}")
                    caption_result = {"local_id": c_lid, "svr_id": c_sid, "msg_uid": c_uid}
                    caption_status = "confirmed"
            except UIQueueError:
                logger.warning(
                    "Outbound media batch succeeded on %s (%d items), but trailing caption focus/send failed",
                    thread_id,
                    len(confirmed_items),
                    exc_info=True,
                )

        return {
            "ok": True,
            "thread_id": thread_id,
            "total": len(resolved_paths),
            "confirmed_count": len(confirmed_items),
            "partial": partial,
            "items": confirmed_items,
            "caption_status": caption_status,
            "caption_result": caption_result,
        }

    async def send_media(
        self,
        thread_id: str,
        kind: str,
        file_path: Path | str,
        caption: str = "",
    ) -> dict[str, Any]:
        """Serialize and send an image, sticker, video, or arbitrary file (+ optional caption)."""
        if not thread_id or not thread_id.strip():
            raise UIQueueError("bad_request", "thread_id is required")

        path = Path(file_path)
        if not path.is_file():
            raise UIQueueError("media_not_found", f"Media file does not exist: {path}")

        norm_kind = (kind or "file").strip().lower()
        return await self._send_media_locked(
            thread_id,
            norm_kind,
            path,
            enqueued_at=time.monotonic(),
            caption=caption,
        )

    @serialized_ui_op(urgent=True)
    async def _send_media_locked(
        self,
        thread_id: str,
        norm_kind: str,
        path: Path,
        *,
        enqueued_at: float | None = None,
        caption: str = "",
    ) -> dict[str, Any]:
        _ = enqueued_at
        return await self._do_send_media(thread_id, norm_kind, path, caption=caption)

    async def _do_send_media(
        self,
        thread_id: str,
        norm_kind: str,
        path: Path,
        *,
        caption: str = "",
    ) -> dict[str, Any]:
        confirmed: dict[str, Any] | None = None
        try:
            async with asyncio.timeout(self._send_timeout_s):
                target = self._watcher.resolve_contact_target(thread_id)
                if target is None:
                    raise UIQueueError("target_not_found", f"Unknown contact or chatroom: {thread_id}")

                before_local_id = int(self._watcher.get_max_local_id(thread_id))
                root = await self._ensure_active_chat(target, include_messages=False)
                await self._focus_chat_input(root, expected_titles=target.get("expected_titles"), target=target)

                png_bytes: bytes | None = None
                if norm_kind == "sticker" and not await asyncio.to_thread(_is_gif_file, path):
                    png_bytes = await asyncio.to_thread(_is_static_image_to_png, path)

                try:
                    if png_bytes is not None:
                        await self._set_clipboard_png(png_bytes)
                    else:
                        await self._set_clipboard_files([path.resolve()])

                    await self._x11.hotkey("ctrl", "v")
                    await self._trigger_send_key(root)

                    confirmed = await self._watcher.wait_for_outbound_message(
                        thread_id,
                        before_local_id,
                        timeout=self._db_confirm_timeout,
                    )
                    if confirmed is None:
                        raise UIQueueError(
                            "db_confirm_timeout",
                            f"Timed out waiting for outbound media DB confirmation on {thread_id}",
                        )
                finally:
                    if self._clipboard_pasted_at is not None:
                        await self._scrub_clipboard(confirmed=confirmed is not None)
        except TimeoutError:
            raise UIQueueError(
                "ui_timeout",
                f"send_media timed out after {self._send_timeout_s:.1f}s on {thread_id}",
            ) from None

        local_id = int(confirmed["local_id"])
        svr_id = str(confirmed["svr_id"])
        msg_uid = str(confirmed.get("msg_uid") or f"{thread_id}:{local_id}")

        caption_clean = caption.strip()
        caption_status = "not_requested"
        caption_result: dict[str, Any] | None = None
        if caption_clean:
            caption_status = "unconfirmed"
            after_media_local_id = max(before_local_id, local_id)
            is_group = bool(target.get("is_group")) or thread_id.endswith("@chatroom")
            try:
                async with asyncio.timeout(self._send_timeout_s):
                    fresh_root = await self._require_workspace_root(
                        include_messages=False,
                        include_chats_list=bool(target.get("is_temporary_title")),
                    )
                    await self._focus_chat_input(
                        fresh_root,
                        expected_titles=target.get("expected_titles"),
                        target=target,
                    )
                    cap_hit = await self._paste_and_send_text_in_active_chat(
                        fresh_root,
                        thread_id=thread_id,
                        is_group=is_group,
                        before_local_id=after_media_local_id,
                        text=caption_clean,
                    )
                    if cap_hit is not None:
                        c_lid = int(cap_hit["local_id"])
                        c_sid = str(cap_hit["svr_id"])
                        c_uid = str(cap_hit.get("msg_uid") or f"{thread_id}:{c_lid}")
                        caption_result = {"local_id": c_lid, "svr_id": c_sid, "msg_uid": c_uid}
                        caption_status = "confirmed"
            except (UIQueueError, TimeoutError):
                logger.warning(
                    "Outbound media succeeded on %s (local_id=%d), but caption focus/send failed",
                    thread_id,
                    local_id,
                    exc_info=True,
                )

        return {
            "ok": True,
            "thread_id": thread_id,
            "local_id": local_id,
            "svr_id": svr_id,
            "msg_uid": msg_uid,
            "caption_status": caption_status,
            "caption_result": caption_result,
        }

    async def send_voice(
        self,
        thread_id: str,
        wav_path: Path | str,
        *,
        hold_mode: str | None = None,
        template_png: bytes | None = None,
    ) -> dict[str, Any]:
        """Record and send a native WeChat 4.1.13+ voice message bar via virtual microphone."""
        if not thread_id or not thread_id.strip():
            raise UIQueueError("bad_request", "thread_id is required")

        path = Path(wav_path)
        if not path.is_file():
            raise UIQueueError("media_not_found", f"Voice WAV file does not exist: {path}")

        try:
            wav_duration = await asyncio.to_thread(_read_wav_duration_checked, path)
        except UIQueueError:
            raise
        except (wave.Error, EOFError, OSError) as exc:
            raise UIQueueError("bad_request", f"Invalid PCM WAV file: {exc}") from exc

        if wav_duration > 60.5:
            raise UIQueueError(
                "bad_request",
                f"Single voice segment ({wav_duration:.1f}s) exceeds WeChat 60s limit; slice first",
            )

        mode = (hold_mode or self._voice_hold_mode or "button").strip().lower()
        return await self._send_voice_locked(thread_id, path, mode=mode, template_png=template_png)

    @serialized_ui_op(urgent=True)
    async def _send_voice_locked(
        self,
        thread_id: str,
        path: Path,
        *,
        mode: str,
        template_png: bytes | None = None,
    ) -> dict[str, Any]:
        target = self._watcher.resolve_contact_target(thread_id)
        if target is None:
            raise UIQueueError("target_not_found", f"Unknown contact or chatroom: {thread_id}")

        before_local_id = int(self._watcher.get_max_local_id(thread_id))
        root = await self._ensure_active_chat(target)

        if self._audio_player is None:
            raise UIQueueError(
                "voice_unavailable",
                "PulseAudio virtual microphone player is not configured in wechatd",
            )
        avail_fn = getattr(self._audio_player, "is_available", None)
        if callable(avail_fn) and not avail_fn():
            raise UIQueueError(
                "voice_unavailable",
                "paplay / PulseAudio virtual microphone is not available in container",
            )

        use_alt_key = mode == "alt_key"
        capture_fn = getattr(self._x11, "capture_screen_png", None)
        btn_coords: tuple[int, int] | None = None
        pre_screen: bytes | None = None
        voice_btn: AtspiNode | None = None

        async def _detect_open_recording_bar(
            cur_root: AtspiNode | None,
            screen_png: bytes | None,
        ) -> tuple[AtspiNode | None, AtspiNode | None, dict[str, tuple[int, int]] | None]:
            fin_node = find_voice_recording_finish_button(cur_root)
            can_node = find_voice_recording_cancel_button(cur_root)
            if fin_node is not None and can_node is not None:
                return fin_node, can_node, None
            bar_pts: dict[str, tuple[int, int]] | None = None
            if screen_png:
                m_win = _resolve_main_workspace_frame(cur_root) if cur_root is not None else None
                in_box = find_chat_input_box(m_win) if m_win is not None else None
                bar_pts = await asyncio.to_thread(
                    find_voice_recording_bar_pillow,
                    screen_png,
                    input_bounds=in_box.bounds if (in_box and in_box.has_bounds) else None,
                    window_bounds=m_win.bounds if (m_win and m_win.has_bounds) else None,
                )
            return fin_node, can_node, bar_pts

        async def _cancel_recording_bar_if_open(
            cur_root: AtspiNode | None,
            screen_png: bytes | None,
        ) -> bool:
            _fin_node, can_node, bar_pts = await _detect_open_recording_bar(cur_root, screen_png)
            if can_node is not None and await self._click_node_or_coords(can_node):
                return True
            if bar_pts is not None:
                safe_cancel = bar_pts["cancel"]
                if safe_cancel is not None:
                    await self._x11.click(safe_cancel[0], safe_cancel[1])
                    return True
            return False

        if not use_alt_key:
            # Fast path: check AT-SPI for active `[🎙️]` button first (when a stale `60"` recording bar
            # is open, `[🎙️]` and `[Send(S)]` are hidden so `find_voice_button` returns `None`).
            if await _cancel_recording_bar_if_open(root, None):
                if self._switch_settle_sec > 0:
                    await self._settle(min(max(self._switch_settle_sec, 0.08), 0.20))
                refreshed = await self._get_workspace_root(
                    include_messages=False,
                    include_chats_list=False,
                    max_depth=48,
                )
                if refreshed is not None:
                    self._guard_no_exit_confirm(refreshed)
                    root = refreshed

            voice_btn = find_voice_button(root)
            if voice_btn is None:
                deeper_root = await self._get_workspace_root(
                    include_messages=False,
                    include_chats_list=False,
                    max_depth=48,
                )
                if deeper_root is not None:
                    self._guard_no_exit_confirm(deeper_root)
                    root = deeper_root
                    voice_btn = find_voice_button(deeper_root)

            if voice_btn is None and callable(capture_fn):
                pre_screen = await capture_fn()
                # Clean up any stale icon-only `60"` recording bar left over from an earlier attempt
                if await _cancel_recording_bar_if_open(root, pre_screen):
                    if self._switch_settle_sec > 0:
                        await self._settle(min(max(self._switch_settle_sec, 0.08), 0.20))
                    refreshed = await self._get_workspace_root(
                        include_messages=False,
                        include_chats_list=False,
                        max_depth=48,
                    )
                    if refreshed is not None:
                        self._guard_no_exit_confirm(refreshed)
                        root = refreshed
                        voice_btn = find_voice_button(refreshed)
                    pre_screen = await capture_fn() if voice_btn is None else None

            if voice_btn is not None and voice_btn.has_bounds:
                btn_coords = voice_btn.center
            elif template_png is not None:
                if pre_screen is None and callable(capture_fn):
                    pre_screen = await capture_fn()
                if pre_screen:
                    btn_coords = await asyncio.to_thread(match_template_pillow, pre_screen, template_png)
            else:
                if pre_screen is None and callable(capture_fn):
                    pre_screen = await capture_fn()
                if pre_screen:
                    main_win = _resolve_main_workspace_frame(root)
                    send_btn = find_send_button(main_win)
                    input_box = find_chat_input_box(main_win)
                    raw_pt = await asyncio.to_thread(
                        find_voice_button_pillow,
                        pre_screen,
                        send_bounds=send_btn.bounds if (send_btn and send_btn.has_bounds) else None,
                        input_bounds=input_box.bounds if (input_box and input_box.has_bounds) else None,
                        window_bounds=main_win.bounds if main_win.has_bounds else None,
                    )
                    if raw_pt is not None:
                        btn_coords = raw_pt

            if btn_coords is None:
                raise UIQueueError(
                    "voice_unavailable",
                    "Hold-to-talk voice button not found in WeChat UI (requires WeChat >= 4.1.13)",
                )

        async def _play_wav_with_rolls() -> None:
            assert self._audio_player is not None
            if self._voice_pre_roll_sec > 0:
                await asyncio.sleep(self._voice_pre_roll_sec)
            await self._audio_player.play_wav(path)
            if self._voice_post_roll_sec > 0:
                await asyncio.sleep(self._voice_post_roll_sec)

        async def _record_and_send_on_open_bar() -> bool:
            max_detect_attempts = 3 if self._switch_settle_sec > 0 else 1
            rec_root: AtspiNode | None = None
            post_screen: bytes | None = None
            finish_btn: AtspiNode | None = None
            bar_pts: dict[str, tuple[int, int]] | None = None
            for attempt in range(max_detect_attempts):
                if attempt > 0:
                    await self._settle(min(max(self._switch_settle_sec, 0.05), 0.10))
                rec_root = await self._get_workspace_root(
                    include_messages=False,
                    include_chats_list=False,
                    max_depth=48,
                )
                post_screen = await capture_fn() if callable(capture_fn) else None
                finish_btn, _cancel_btn, bar_pts = await _detect_open_recording_bar(rec_root, post_screen)
                if finish_btn is not None or bar_pts is not None:
                    break
            if finish_btn is not None:
                self._voice_click_to_record_learned = True
                await _play_wav_with_rolls()
                return await self._click_node_or_coords(finish_btn)
            if bar_pts is not None:
                self._voice_click_to_record_learned = True
                await _play_wav_with_rolls()
                safe_send = bar_pts["send"]
                if safe_send is not None:
                    await self._x11.click(safe_send[0], safe_send[1])
                    return True
            if pre_screen is not None and post_screen is not None and btn_coords is not None:
                bar_changed = await asyncio.to_thread(
                    has_composer_recording_bar_changed_pillow,
                    pre_screen,
                    post_screen,
                    btn_coords,
                )
                if bar_changed:
                    self._voice_click_to_record_learned = True
                    await _play_wav_with_rolls()
                    # Re-detect the open recording bar after playback so a delayed QML render
                    # still clicks the green `(↑)` send button instead of the pill body (`btn_coords`).
                    end_root = await self._get_workspace_root(
                        include_messages=False,
                        include_chats_list=False,
                        max_depth=48,
                    )
                    end_screen = await capture_fn() if callable(capture_fn) else None
                    end_fin, _end_can, end_bar_pts = await _detect_open_recording_bar(end_root, end_screen)
                    if end_fin is not None and await self._click_node_or_coords(end_fin):
                        return True
                    if end_bar_pts is not None:
                        safe_send = end_bar_pts["send"]
                        if safe_send is not None:
                            await self._x11.click(safe_send[0], safe_send[1])
                            return True
                    await self._x11.click(btn_coords[0], btn_coords[1])
                    return True
            return False

        voice_lbl_l = (
            f"{voice_btn.name} {voice_btn.text} {voice_btn.display_text}".strip().lower()
            if voice_btn is not None
            else ""
        )
        use_click_to_record_first = (not use_alt_key) and (
            mode in {"click", "click_to_record"}
            or self._voice_click_to_record_learned
            or not voice_lbl_l
        )

        confirmed: dict[str, Any] | None = None
        clicked_finish = False
        may_have_open_recording_bar = False
        confirm_wait = (
            self._db_confirm_timeout
            if self._db_confirm_timeout < 1.0
            else max(self._db_confirm_timeout, 5.0)
        )
        try:
            if use_click_to_record_first:
                assert btn_coords is not None
                pressed = False
                try:
                    await self._x11.mouse_down(btn_coords[0], btn_coords[1], button=1)
                    pressed = True
                finally:
                    if pressed:
                        with contextlib.suppress(Exception):
                            await self._x11.mouse_up(button=1)
                may_have_open_recording_bar = True
                if self._switch_settle_sec > 0:
                    await self._settle(min(max(self._switch_settle_sec, 0.05), 0.12))
                clicked_finish = await _record_and_send_on_open_bar()
                if not clicked_finish:
                    confirmed = await self._watcher.wait_for_outbound_message(
                        thread_id,
                        before_local_id,
                        timeout=0.05,
                    )
                    if confirmed is None:
                        # Fallback to hold-to-talk if clicking did not open a QML recording bar
                        pressed = False
                        try:
                            await self._x11.mouse_down(btn_coords[0], btn_coords[1], button=1)
                            pressed = True
                            await _play_wav_with_rolls()
                        finally:
                            if pressed:
                                with contextlib.suppress(Exception):
                                    await self._x11.mouse_up(button=1)
            else:
                pressed = False
                try:
                    if use_alt_key:
                        await self._focus_chat_input(
                            root,
                            expected_titles=target.get("expected_titles"),
                            target=target,
                        )
                        await self._x11.key_down("alt")
                    else:
                        assert btn_coords is not None
                        await self._x11.mouse_down(btn_coords[0], btn_coords[1], button=1)
                    pressed = True
                    await _play_wav_with_rolls()
                finally:
                    if pressed:
                        with contextlib.suppress(Exception):
                            if use_alt_key:
                                await self._x11.key_up("alt")
                            else:
                                await self._x11.mouse_up(button=1)

                if not use_alt_key:
                    may_have_open_recording_bar = True
                    quick_probe = min(confirm_wait, 0.06)
                    confirmed = await self._watcher.wait_for_outbound_message(
                        thread_id,
                        before_local_id,
                        timeout=quick_probe,
                    )
                    if confirmed is None:
                        clicked_finish = await _record_and_send_on_open_bar()

            if confirmed is None:
                confirmed = await self._watcher.wait_for_outbound_message(
                    thread_id,
                    before_local_id,
                    timeout=max(0.5 if clicked_finish else 0.05, confirm_wait),
                )
            if confirmed is None:
                raise UIQueueError(
                    "db_confirm_timeout",
                    f"Timed out waiting for outbound voice DB confirmation on {thread_id}",
                )
        finally:
            if not use_alt_key and may_have_open_recording_bar and confirmed is None:
                with contextlib.suppress(Exception):
                    cleanup_root = await self._get_workspace_root(
                        include_messages=False,
                        include_chats_list=False,
                        max_depth=48,
                    )
                    cleanup_screen = await capture_fn() if callable(capture_fn) else None
                    await _cancel_recording_bar_if_open(cleanup_root, cleanup_screen)

        local_id = int(confirmed["local_id"])
        svr_id = str(confirmed["svr_id"])
        msg_uid = str(confirmed.get("msg_uid") or f"{thread_id}:{local_id}")
        return {
            "ok": True,
            "thread_id": thread_id,
            "local_id": local_id,
            "svr_id": svr_id,
            "msg_uid": msg_uid,
        }

    async def claim_payment(
        self,
        thread_id: str,
        kind: str,
        *,
        svr_id: str = "",
        hint_texts: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Manually open a 1v1 red packet or confirm a 1v1 transfer, prompting mobile view if restricted."""
        clean_tid = (thread_id or "").strip()
        if not clean_tid:
            raise UIQueueError("bad_request", "thread_id is required")
        norm_kind = (kind or "").strip().lower()
        if norm_kind not in {"transfer", "red_packet"}:
            raise UIQueueError("bad_request", f"Unsupported payment kind: {kind!r}")
        if clean_tid.endswith("@chatroom"):
            raise UIQueueError(
                "group_payment_unsupported",
                "官方桌面端微信不支持拆群聊红包，请在手机上查看",
            )
        return await self._claim_payment_locked(
            clean_tid,
            norm_kind,
            svr_id=svr_id,
            hint_texts=hint_texts,
        )

    @serialized_ui_op
    async def _claim_payment_locked(
        self,
        clean_tid: str,
        norm_kind: str,
        *,
        svr_id: str = "",
        hint_texts: Sequence[str] = (),
    ) -> dict[str, Any]:
        target = self._watcher.resolve_contact_target(clean_tid)
        if target is None:
            raise UIQueueError("target_not_found", f"Unknown contact: {clean_tid}")
        if target.get("is_group"):
            raise UIQueueError(
                "group_payment_unsupported",
                "官方桌面端微信不支持拆群聊红包，请在手机上查看",
            )

        before_local_id = int(self._watcher.get_max_local_id(clean_tid))
        root = await self._ensure_active_chat(target, include_messages=True)

        bubble_node = find_payment_bubble(root, kind=norm_kind, hint_texts=hint_texts)
        bubble_coords: tuple[int, int] | None = (
            bubble_node.center if (bubble_node is not None and bubble_node.has_bounds) else None
        )
        if bubble_coords is None and bubble_node is None:
            pre_screen = await self._x11.capture_screen_png()
            bubble_coords = await asyncio.to_thread(find_orange_payment_bubble_pillow, pre_screen)
            if bubble_coords is None:
                return {
                    "ok": True,
                    "status": "manual_check_required",
                    "confirmed": False,
                    "svr_id": svr_id,
                    "message": "请在手机上查看",
                }

        try:
            if bubble_node is not None:
                clicked = await self._click_node_or_coords(bubble_node)
                if not clicked and bubble_coords is not None:
                    safe_bc = bubble_coords
                    assert safe_bc is not None
                    await self._x11.click(safe_bc[0], safe_bc[1])
            elif bubble_coords is not None:
                safe_bc = bubble_coords
                assert safe_bc is not None
                await self._x11.click(safe_bc[0], safe_bc[1])

            await self._settle(max(self._switch_settle_sec, 0.05) if self._switch_settle_sec > 0 else 0.0)

            modal_root = await self._get_root()
            modal_info = inspect_payment_modal(modal_root, kind=norm_kind)
            m_state = modal_info["state"]

            if m_state == "unsupported_on_desktop":
                return {
                    "ok": True,
                    "status": "unsupported_on_desktop",
                    "confirmed": False,
                    "svr_id": svr_id,
                    "message": "请在手机上查看",
                }

            if m_state == "already_processed":
                return {
                    "ok": True,
                    "status": "already_processed",
                    "confirmed": False,
                    "svr_id": svr_id,
                    "message": modal_info["message"],
                }

            action_btn: AtspiNode | None = modal_info.get("button")
            action_coords: tuple[int, int] | None = None
            if action_btn is None:
                modal_png_before_click = await self._x11.capture_screen_png()
                action_coords = await asyncio.to_thread(
                    find_payment_modal_button_pillow,
                    modal_png_before_click,
                    kind=norm_kind,
                )

            if action_btn is None and action_coords is None:
                return {
                    "ok": True,
                    "status": "manual_check_required",
                    "confirmed": False,
                    "svr_id": svr_id,
                    "message": "请在手机上查看",
                }

            if action_btn is not None:
                await self._click_node_or_coords(action_btn)
            elif action_coords is not None:
                safe_ac = action_coords
                assert safe_ac is not None
                await self._x11.click(safe_ac[0], safe_ac[1])

            await self._settle(self._switch_settle_sec)

            wait_claim_fn = getattr(self._watcher, "wait_for_payment_claim", None)
            confirmed_hit: dict[str, Any] | None = None
            if callable(wait_claim_fn):
                confirmed_hit = await wait_claim_fn(
                    clean_tid,
                    before_local_id,
                    kind=norm_kind,
                    timeout=min(self._db_confirm_timeout, 4.0),
                )

            if confirmed_hit and confirmed_hit.get("confirmed"):
                return {
                    "ok": True,
                    "status": "claimed",
                    "confirmed": True,
                    "local_id": int(confirmed_hit.get("local_id", 0)),
                    "svr_id": str(confirmed_hit.get("svr_id") or svr_id),
                    "summary": str(confirmed_hit.get("summary") or "已成功领取"),
                    "message": str(confirmed_hit.get("summary") or "已成功领取"),
                }

            return {
                "ok": True,
                "status": "clicked_pending_verify",
                "confirmed": False,
                "svr_id": svr_id,
                "message": "请在手机上查看",
            }
        finally:
            with contextlib.suppress(Exception):
                await self._dismiss_overlay_escape(
                    reason="close_payment_modal",
                    allowed_contexts=frozenset({"modal_dialog", "media_preview_window"}),
                    refresh_root=True,
                )

    async def revoke_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any]:
        """Revoke a self-sent WeChat message via right-click context menu ('撤回') + WCDB confirmation."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid:
            raise UIQueueError("bad_request", "thread_id is required")
        if not clean_uid and not clean_svr:
            raise UIQueueError("bad_request", "msg_uid or svr_id is required")
        return await self._revoke_message_locked(clean_tid, clean_uid=clean_uid, clean_svr=clean_svr)

    @serialized_ui_op(urgent=True)
    async def _revoke_message_locked(
        self,
        clean_tid: str,
        *,
        clean_uid: str,
        clean_svr: str,
    ) -> dict[str, Any]:
        _, target_local_id, resolved_svr, _ = await self._revoke_in_active_chat(
            clean_tid,
            clean_uid=clean_uid,
            clean_svr=clean_svr,
            require_text=False,
        )
        return {
            "ok": True,
            "revoked": True,
            "thread_id": clean_tid,
            "local_id": target_local_id,
            "svr_id": resolved_svr,
        }

    # ------------------------------------------------------------------
    # WeChat Moments (朋友圈) refresh & publishing
    # ------------------------------------------------------------------

    async def _open_moments_window(self) -> AtspiNode:
        """Ensure the WeChat Moments ('朋友圈') window is open and return latest AT-SPI root."""
        root = await self._require_root()
        mwin = find_moments_window(root)
        if mwin is not None:
            return root

        nav_btn = find_moments_nav_button(root)
        if nav_btn is None:
            raise UIQueueError(
                "moments_ui_unavailable",
                "未能在桌面端微信侧边栏定位到「朋友圈」入口（请确认微信已登录）",
            )
        clicked = await self._click_node_or_coords(nav_btn)
        if not clicked:
            raise UIQueueError("moments_ui_unavailable", "未能点击微信侧边栏「朋友圈」按钮")
        await self._settle(self._switch_settle_sec)
        return await self._require_root()

    async def _restore_chats_tab(self) -> None:
        """Best-effort return to main '微信' / '聊天' tab so active chat state remains tidy."""
        with contextlib.suppress(Exception):
            root = await self._get_root()
            if root is None:
                return
            chats_btn = find_chats_nav_button(root)
            if chats_btn is not None:
                await self._click_node_or_coords(chats_btn)

    async def refresh_moments(
        self,
        *,
        force: bool = False,
        min_interval_sec: float = 10.0,
    ) -> dict[str, Any]:
        """Open/focus WeChat Moments window and trigger a timeline sync into `sns/sns.db`."""
        now = time.monotonic()
        if not force and self._last_moments_refresh_at > 0 and (now - self._last_moments_refresh_at) < min_interval_sec:
            return {"ok": True, "refreshed": False, "cached": True}
        return await self._refresh_moments_locked(force=force, min_interval_sec=min_interval_sec)

    @serialized_ui_op
    async def _refresh_moments_locked(
        self,
        *,
        force: bool = False,
        min_interval_sec: float = 10.0,
    ) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force
            and self._last_moments_refresh_at > 0
            and (now - self._last_moments_refresh_at) < min_interval_sec
        ):
            return {"ok": True, "refreshed": False, "cached": True}

        if not self._wechat_running_fn():
            return {"ok": False, "refreshed": False, "reason": "wechat_offline"}
        root = await self._get_root()
        if root is None or detect_login_state(root, True) != "online":
            return {"ok": False, "refreshed": False, "reason": "not_online"}

        try:
            root = await self._open_moments_window()
        except UIQueueError as exc:
            return {"ok": False, "refreshed": False, "reason": exc.code}

        ref_btn = find_moments_refresh_button(root)
        if ref_btn is not None:
            await self._click_node_or_coords(ref_btn)
        else:
            mwin = find_moments_window(root)
            if mwin is not None and mwin.has_bounds:
                raw_pt = (mwin.center[0], max(mwin.y + 80, mwin.center[1] - 120))
                safe_pt = raw_pt
                assert safe_pt is not None
                await self._x11.click(safe_pt[0], safe_pt[1])
            await self._x11.key_press("Home")

        await self._settle(self._moments_refresh_settle_sec)
        self._last_moments_refresh_at = time.monotonic()

        poll_fn = getattr(self._watcher, "poll_once", None)
        if callable(poll_fn):
            with contextlib.suppress(Exception):
                await poll_fn()

        await self._restore_chats_tab()
        return {"ok": True, "refreshed": True, "cached": False}

    async def _verify_file_chooser_safe(self) -> None:
        """Poll AT-SPI briefly to confirm a file-chooser dialog opened and main chat does NOT hold focus."""
        max_polls = 4 if self._switch_settle_sec > 0 else 1
        poll_interval = min(0.15, max(0.05, self._switch_settle_sec / 2.0))
        root: AtspiNode | None = None
        for attempt in range(max_polls):
            root = await self._get_root()
            if detect_file_chooser_dialog(root):
                return
            if attempt + 1 < max_polls:
                await asyncio.sleep(poll_interval)

        if root is None:
            return

        mwin = find_moments_window(root)
        # If Moments window is absent and the main chat window clearly still holds focus, abort
        # before blindly injecting Ctrl+L + local filesystem path + Return!
        if mwin is None:
            chat_input = find_chat_input_box(root)
            chat_title = read_active_chat_title(root)
            if chat_input is not None or chat_title is not None:
                raise UIQueueError(
                    "moments_ui_unavailable",
                    "未检测到文件选择对话框，当前焦点仍在聊天窗口，已中止操作以防误发本地路径",
                )
            return

        # Even if Moments window exists in the tree, abort if a main-chat input outside Moments is actively focused.
        mwin_ids = {id(n) for n in mwin.iter_descendants()}
        for node in root.iter_descendants():
            if id(node) in mwin_ids or not node.is_visible:
                continue
            if "focused" in node.states and "editable" in node.states:
                label_l = f"{node.name} {node.text}".lower()
                if "搜索" not in label_l and "search" not in label_l:
                    raise UIQueueError(
                        "moments_ui_unavailable",
                        "未检测到文件选择对话框，聊天输入框仍持有焦点，已中止操作以防误发本地路径",
                    )

    async def _supply_files_to_dialog(self, files: Sequence[Path]) -> Path | None:
        """Feed `1..9` local file paths into the active Linux file chooser dialog."""
        await self._verify_file_chooser_safe()

        if len(files) == 1:
            await self._x11.hotkey("ctrl", "l")
            await self._set_clipboard_text(str(files[0].resolve()))
            await self._jitter_sleep()
            await self._x11.hotkey("ctrl", "v")
            await self._x11.key_press("Return")
            return None

        batch_dir = await asyncio.to_thread(_stage_moment_batch_files, files)

        await self._x11.hotkey("ctrl", "l")
        await self._set_clipboard_text(str(batch_dir.resolve()))
        await self._jitter_sleep()
        await self._x11.hotkey("ctrl", "v")
        await self._x11.key_press("Return")
        await self._settle(self._switch_settle_sec)
        await self._x11.hotkey("ctrl", "a")
        await self._x11.key_press("Return")
        return batch_dir

    async def publish_moment(
        self,
        content: dict[str, Any],
        *,
        visibility: dict[str, Any] | None = None,
        mentions: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Publish a WeChat Moment (pure text, 1..9 images, video, or link/article) under the serial UI lock."""
        if not isinstance(content, dict):
            raise UIQueueError("invalid_moment_post", "朋友圈动态内容参数无效")

        ckind = str(content.get("kind") or "").strip().lower()
        raw_text = str(content.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")

        vis_kind = "everyone"
        if isinstance(visibility, dict):
            vis_kind = str(visibility.get("kind") or "everyone").strip().lower()
        if vis_kind not in ("everyone", "only_me"):
            raise UIQueueError(
                "moments_privacy_unsupported",
                "当前 Linux 桌面零注入模式暂仅支持「公开」或「私密（仅自己可见）」，为保护可见范围已取消发表",
            )
        if mentions:
            raise UIQueueError(
                "moments_privacy_unsupported",
                "当前 Linux 桌面零注入模式暂不支持「提醒谁看」，已取消发表",
            )

        sns = getattr(self._watcher, "sns", None)
        files: list[Path] = []
        consumed_upload_ids: list[str] = []

        def _resolve_upload(uid: str) -> Path:
            if sns is None:
                raise UIQueueError("invalid_moment_post", "朋友圈上传服务未就绪")
            rec = sns.get_upload(uid)
            if rec is None:
                raise UIQueueError("invalid_moment_post", f"上传的媒体文件已过期或不存在: {uid}")
            return Path(rec["path"])

        if ckind == "text":
            body_text = raw_text.strip()
            if not body_text:
                raise UIQueueError("invalid_moment_post", "发表文字内容不能为空")
        elif ckind == "images":
            srcs = content.get("sources")
            if not isinstance(srcs, list) or not (1 <= len(srcs) <= 9):
                raise UIQueueError("invalid_moment_post", "请选择 1 至 9 张图片")
            for s in srcs:
                sid = str(s or "").strip()
                files.append(_resolve_upload(sid))
                consumed_upload_ids.append(sid)
            body_text = raw_text.strip()
        elif ckind == "video":
            sid = str(content.get("source") or "").strip()
            if not sid:
                raise UIQueueError("invalid_moment_post", "缺少上传视频 ID")
            files.append(_resolve_upload(sid))
            consumed_upload_ids.append(sid)
            body_text = raw_text.strip()
        elif ckind in ("link", "article"):
            share_url = str(content.get("url") or "").strip()
            share_title = str(content.get("title") or "").strip()
            if not share_url.startswith(("http://", "https://")) or not share_title:
                raise UIQueueError("invalid_moment_post", "分享链接或标题无效")
            cover = content.get("cover")
            if isinstance(cover, dict) and cover.get("source"):
                csid = str(cover["source"]).strip()
                files.append(_resolve_upload(csid))
                consumed_upload_ids.append(csid)
            parts: list[str] = []
            if raw_text.strip():
                parts.append(raw_text.strip())
            if share_title and share_title not in raw_text:
                parts.append(share_title)
            if share_url not in raw_text:
                parts.append(share_url)
            body_text = "\n".join(parts)
        else:
            raise UIQueueError("invalid_moment_post", f"不支持的朋友圈内容类型: {ckind!r}")

        return await self._publish_moment_locked(
            sns=sns,
            files=files,
            consumed_upload_ids=consumed_upload_ids,
            body_text=body_text,
            vis_kind=vis_kind,
        )

    @serialized_ui_op
    async def _publish_moment_locked(
        self,
        *,
        sns: Any,
        files: list[Path],
        consumed_upload_ids: list[str],
        body_text: str,
        vis_kind: str,
    ) -> dict[str, Any]:
        batch_dir: Path | None = None
        submitted = False
        try:
            before_tid = int(sns.get_max_self_tid()) if sns is not None else 0
            m_root = await self._open_moments_window()
            cam_node, cam_coords = find_moments_camera_button(m_root)
            if cam_coords is None and cam_node is not None and cam_node.has_bounds:
                cam_coords = cam_node.center

            if not files:
                cam_coords = cam_node.center if (cam_node is not None and cam_node.has_bounds) else cam_coords
                if cam_coords is None:
                    raise UIQueueError(
                        "moments_ui_unavailable",
                        "未能在朋友圈窗口定位到右上角「发表/相机」按钮坐标，无法长按发表纯文字",
                    )
                await self._x11.mouse_down(cam_coords[0], cam_coords[1], button=1)
                try:
                    if self._moments_long_press_sec > 0:
                        await asyncio.sleep(self._moments_long_press_sec)
                finally:
                    await self._x11.mouse_up(button=1)
                await self._settle(self._switch_settle_sec)
            else:
                clicked = False
                if cam_node is not None:
                    clicked = await self._click_node_or_coords(cam_node)
                if not clicked:
                    cam_coords = cam_node.center if (cam_node is not None and cam_node.has_bounds) else cam_coords
                    if cam_coords is None:
                        raise UIQueueError(
                            "moments_ui_unavailable",
                            "未能在朋友圈窗口定位到「发表/相机」按钮",
                        )
                    await self._x11.click(cam_coords[0], cam_coords[1])
                await self._settle(self._switch_settle_sec)
                batch_dir = await self._supply_files_to_dialog(files)
                await self._settle(self._switch_settle_sec)

            comp_root = await self._require_root()

            if vis_kind == "only_me":
                who_row = find_moments_clickable_by_labels(comp_root, ("谁可以看", "公开", "privacy", "who can see"))
                if who_row is None or not await self._click_node_or_coords(who_row):
                    with contextlib.suppress(Exception):
                        await self._dismiss_overlay_escape(
                            reason="abort_moments_privacy_picker",
                            allowed_contexts=frozenset({"moments_window", "modal_dialog"}),
                            root=comp_root,
                        )
                    raise UIQueueError(
                        "moments_privacy_unsupported",
                        "未能在朋友圈发布页定位到「谁可以看」选项，为保护隐私已取消发表",
                    )
                await self._settle(self._switch_settle_sec)
                priv_root = await self._require_root()
                priv_opt = find_moments_clickable_by_labels(priv_root, ("私密", "仅自己可见", "private", "only me"))
                if priv_opt is None or not await self._click_node_or_coords(priv_opt):
                    with contextlib.suppress(Exception):
                        await self._dismiss_overlay_escape(
                            reason="abort_moments_privacy_option",
                            allowed_contexts=frozenset({"moments_window", "modal_dialog"}),
                            root=priv_root,
                        )
                    raise UIQueueError(
                        "moments_privacy_unsupported",
                        "未能选中「私密（仅自己可见）」，为保护隐私已取消发表",
                    )
                await self._settle(self._switch_settle_sec)
                done_root = await self._require_root()
                done_btn = find_moments_clickable_by_labels(done_root, ("完成", "确定", "done", "ok"))
                if done_btn is not None:
                    await self._click_node_or_coords(done_btn)
                    await self._settle(self._switch_settle_sec)
                comp_root = await self._require_root()

            if body_text:
                input_node = find_moments_composer_input(comp_root)
                if input_node is not None and input_node.has_bounds:
                    mx, my = input_node.center
                    await self._x11.click(mx, my)
                await self._set_clipboard_text(body_text)
                await self._jitter_sleep()
                await self._x11.hotkey("ctrl", "v")
                comp_root = await self._require_root()

            submit_btn = find_moments_submit_button(comp_root)
            if submit_btn is None:
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="abort_moments_composer_missing_submit",
                        allowed_contexts=frozenset({"moments_window", "modal_dialog"}),
                        root=comp_root,
                    )
                raise UIQueueError(
                    "moments_ui_unavailable",
                    "未能在朋友圈编辑页定位到「发表」提交按钮",
                )

            if not await self._click_node_or_coords(submit_btn):
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="abort_moments_composer_click_failed",
                        allowed_contexts=frozenset({"moments_window", "modal_dialog"}),
                        root=comp_root,
                    )
                raise UIQueueError("moments_ui_unavailable", "未能点击朋友圈「发表」提交按钮")

            submitted = True
            await self._settle(self._switch_settle_sec)

            wait_fn = getattr(self._watcher, "wait_for_outbound_moment", None)
            confirmed: dict[str, Any] | None = None
            if callable(wait_fn):
                confirmed = await wait_fn(before_tid, timeout=self._db_confirm_timeout)

            self._last_moments_refresh_at = time.monotonic()
            await self._restore_chats_tab()

            if confirmed is not None and confirmed.get("id"):
                return {
                    "ok": True,
                    "state": "succeeded",
                    "result": {"momentId": str(confirmed["id"])},
                }

            return {
                "ok": True,
                "state": "needs_review",
                "result": {},
            }
        finally:
            if batch_dir is not None:
                shutil.rmtree(batch_dir, ignore_errors=True)
            if submitted and sns is not None:
                for sid in consumed_upload_ids:
                    sns.consume_upload(sid, delete_file=True)

    # ------------------------------------------------------------------
    # WeChat Moments (朋友圈) like / unlike & top-level comment
    # ------------------------------------------------------------------

    def _collect_moment_match_hints(self, post: dict[str, Any]) -> dict[str, Any]:
        """Build AT-SPI matching hints (all candidate author display names, text, media, share, location)."""
        author_wxid = str(post.get("author") or "").strip()
        names: list[str] = []

        def _add_name(val: Any) -> None:
            s = str(val or "").strip()
            if s and s not in names:
                names.append(s)

        _add_name(post.get("authorName"))
        if author_wxid:
            resolve_fn = getattr(self._watcher, "resolve_contact_target", None)
            if callable(resolve_fn):
                with contextlib.suppress(Exception):
                    target = resolve_fn(author_wxid)
                    if isinstance(target, dict):
                        for exp in target.get("expected_titles") or ():
                            _add_name(exp)
            get_contact = getattr(self._watcher, "get_contact", None)
            if callable(get_contact):
                with contextlib.suppress(Exception):
                    ct = get_contact(author_wxid)
                    if isinstance(ct, dict):
                        _add_name(ct.get("remark"))
                        _add_name(ct.get("display_name"))
                        _add_name(ct.get("nickname"))

        media_list = [m for m in (post.get("media") or []) if isinstance(m, dict)]
        media_kind = ""
        if any(m.get("kind") == "video" for m in media_list):
            media_kind = "video"
        elif media_list:
            media_kind = "image"

        share = post.get("share") if isinstance(post.get("share"), dict) else {}
        loc = post.get("location") if isinstance(post.get("location"), dict) else {}
        loc_parts = [str(loc.get(k) or "").strip() for k in ("city", "name", "poiName") if str(loc.get(k) or "").strip()]
        location_str = " ".join(dict.fromkeys(loc_parts))

        return {
            "author_names": tuple(names),
            "post_text": str(post.get("text") or ""),
            "media_kind": media_kind,
            "media_count": len(media_list),
            "share_title": str(share.get("title") or share.get("subtitle") or ""),
            "location": location_str,
        }

    async def _locate_moment_row_in_feed(
        self,
        hints: dict[str, Any],
        *,
        max_scroll_steps: int = 10,
    ) -> tuple[AtspiNode, AtspiNode, AtspiNode | None]:
        """Locate the target Moment post row in the open Moments window, scrolling down with urgent-waiter yield."""
        root = await self._require_root()

        def _search(cur_root: AtspiNode) -> tuple[AtspiNode | None, AtspiNode | None, str]:
            return find_moment_post_item(
                cur_root,
                author_names=hints["author_names"],
                post_text=hints["post_text"],
                media_kind=hints["media_kind"],
                media_count=hints["media_count"],
                share_title=hints["share_title"],
                location=hints["location"],
            )

        async def _scroll_feed(cur_root: AtspiNode, *, ticks: int = 5) -> AtspiNode:
            feed = find_moments_feed_list(cur_root) or find_moments_window(cur_root)
            if feed is None or not feed.has_bounds:
                return cur_root
            cx, cy = feed.center
            await self._x11.click(cx, cy, button=5, clicks=ticks)
            await self._settle(min(0.22, max(0.0, self._switch_settle_sec)))
            return await self._require_root()

        post_item, comments_item, status = _search(root)
        if status == "ambiguous":
            raise UIQueueError(
                "moment_ambiguous",
                "当前时间线存在多条高度相似的朋友圈动态，为避免误操作已中止",
            )

        steps = 0
        while post_item is None and steps < max_scroll_steps:
            if self._urgent_waiters > 0:
                raise UIQueueError("moment_out_of_view", "聊天发送任务优先，已暂缓滚动查找朋友圈动态")
            root = await _scroll_feed(root, ticks=6)
            steps += 1
            post_item, comments_item, status = _search(root)
            if status == "ambiguous":
                raise UIQueueError(
                    "moment_ambiguous",
                    "当前时间线存在多条高度相似的朋友圈动态，为避免误操作已中止",
                )

        # If not found (e.g. Moments window had been scrolled down earlier), jump to Home once and re-scan
        if post_item is None and self._urgent_waiters == 0:
            await self._press_key_audited("Home", reason="moments_interact_home_rescan", root=root)
            await self._settle(min(0.25, max(0.0, self._switch_settle_sec)))
            root = await self._require_root()
            post_item, comments_item, status = _search(root)
            home_steps = 0
            while post_item is None and home_steps < max(3, max_scroll_steps // 2):
                if self._urgent_waiters > 0:
                    break
                root = await _scroll_feed(root, ticks=6)
                home_steps += 1
                post_item, comments_item, status = _search(root)
                if status == "ambiguous":
                    raise UIQueueError(
                        "moment_ambiguous",
                        "当前时间线存在多条高度相似的朋友圈动态，为避免误操作已中止",
                    )

        if post_item is None or not post_item.has_bounds:
            raise UIQueueError(
                "moment_out_of_view",
                "未能在朋友圈近期时间线中定位到该动态（可能较早或已被折叠），请刷新后重试",
            )

        # Ensure the post's footer (`..` button at post bottom-right) is fully inside the feed viewport
        feed = find_moments_feed_list(root)
        if feed is not None and feed.has_bounds:
            nudge = 0
            while post_item.bottom > feed.bottom - 20 and nudge < 4:
                root = await _scroll_feed(root, ticks=3)
                nudge += 1
                nxt_post, nxt_cm, nxt_st = _search(root)
                if nxt_st == "ok" and nxt_post is not None and nxt_post.has_bounds:
                    post_item, comments_item = nxt_post, nxt_cm
                    feed = find_moments_feed_list(root) or feed
                else:
                    break

        return root, post_item, comments_item

    async def _open_moment_action_popup(
        self,
        root: AtspiNode,
        post_item: AtspiNode,
    ) -> tuple[AtspiNode, dict[str, AtspiNode | None]]:
        """Click the post's bottom-right `..` pill and verify via AT-SPI that the Like/Comment bar opened."""
        existing = find_moments_action_popup(root, post_bounds=post_item.bounds)
        if existing["comment"] is not None:
            return root, existing

        click_pt: tuple[int, int] | None = None
        with contextlib.suppress(Exception):
            screen_png = await self._x11.capture_screen_png()
            if screen_png:
                click_pt = find_moments_more_button_pillow(screen_png, post_item.bounds)

        if click_pt is None:
            click_pt = (max(post_item.x + 16, post_item.right - 40), max(post_item.y + 12, post_item.bottom - 14))

        await self._x11.click(click_pt[0], click_pt[1], button=1)
        await self._settle(min(0.22, max(0.0, self._switch_settle_sec)))
        after_root = await self._require_root()
        popup = find_moments_action_popup(after_root, post_bounds=post_item.bounds)
        if popup["comment"] is not None:
            return after_root, popup

        # One fallback retry with geometric anchor if Pillow matched a nearby pixel
        geo_pt = (max(post_item.x + 16, post_item.right - 40), max(post_item.y + 12, post_item.bottom - 14))
        if abs(geo_pt[0] - click_pt[0]) > 6 or abs(geo_pt[1] - click_pt[1]) > 6:
            await self._x11.click(geo_pt[0], geo_pt[1], button=1)
            await self._settle(min(0.22, max(0.0, self._switch_settle_sec)))
            after_root = await self._require_root()
            popup = find_moments_action_popup(after_root, post_bounds=post_item.bounds)
            if popup["comment"] is not None:
                return after_root, popup

        raise UIQueueError(
            "moment_interact_ui_failed",
            "未能展开该朋友圈动态的点赞/评论菜单，请确认窗口未被遮挡后重试",
        )

    async def like_moment(self, moment_id: str, *, unlike: bool = False) -> dict[str, Any]:
        """Like or unlike a Moment post via AT-SPI + X11 with `sns.db` closed-loop confirmation."""
        mid = str(moment_id or "").strip()
        if not mid.isdigit():
            raise UIQueueError("bad_request", f"无效的朋友圈动态 ID: {moment_id!r}")
        return await self._like_moment_locked(mid, unlike=unlike)

    @serialized_ui_op
    async def _like_moment_locked(self, moment_id: str, *, unlike: bool = False) -> dict[str, Any]:
        sns = getattr(self._watcher, "sns", None)
        if sns is None:
            raise UIQueueError("db_not_ready", "朋友圈数据库服务未就绪")
        post = await asyncio.to_thread(sns.get_moment, moment_id)
        if post is None:
            raise UIQueueError("moment_not_found", f"找不到朋友圈动态: {moment_id}")

        hints = self._collect_moment_match_hints(post)
        expected_liked = not unlike

        try:
            await self._open_moments_window()
            root, post_item, _comments_item = await self._locate_moment_row_in_feed(hints)
            popup_root, popup = await self._open_moment_action_popup(root, post_item)

            target_btn = popup["unlike"] if unlike else popup["like"]
            if target_btn is None:
                # Popup already shows the opposite label -> desired state is already reflected in live UI!
                with contextlib.suppress(Exception):
                    await self._press_key_audited("Escape", reason="dismiss_moments_popup_already_state", root=popup_root)
                latest = await asyncio.to_thread(sns.get_moment, moment_id) or post
                return {"ok": True, "state": "succeeded", "already": True, "post": latest}

            if not await self._click_node_or_coords(target_btn):
                raise UIQueueError("moment_interact_ui_failed", "未能点击朋友圈点赞/取消点赞按钮")

            await self._settle(self._switch_settle_sec)
            wait_fn = getattr(self._watcher, "wait_for_moment_like_state", None)
            confirmed: dict[str, Any] | None = None
            if callable(wait_fn):
                confirmed = await wait_fn(
                    moment_id,
                    expected_liked=expected_liked,
                    timeout=self._db_confirm_timeout,
                )

            if confirmed is not None:
                return {"ok": True, "state": "succeeded", "post": confirmed}

            latest = await asyncio.to_thread(sns.get_moment, moment_id) or post
            return {"ok": True, "state": "needs_review", "post": latest}
        finally:
            await self._restore_chats_tab()

    async def comment_moment(self, moment_id: str, text: str) -> dict[str, Any]:
        """Post a top-level comment on a Moment post via AT-SPI + Pillow Send-button verification + `sns.db`."""
        mid = str(moment_id or "").strip()
        if not mid.isdigit():
            raise UIQueueError("bad_request", f"无效的朋友圈动态 ID: {moment_id!r}")
        clean_text = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if not clean_text:
            raise UIQueueError("bad_request", "评论内容不能为空")
        if len(clean_text) > 2000:
            raise UIQueueError("bad_request", "评论内容过长（最多 2000 字）")
        return await self._comment_moment_locked(mid, clean_text)

    @serialized_ui_op
    async def _comment_moment_locked(self, moment_id: str, clean_text: str) -> dict[str, Any]:
        sns = getattr(self._watcher, "sns", None)
        if sns is None:
            raise UIQueueError("db_not_ready", "朋友圈数据库服务未就绪")
        post = await asyncio.to_thread(sns.get_moment, moment_id)
        if post is None:
            raise UIQueueError("moment_not_found", f"找不到朋友圈动态: {moment_id}")

        me = str(getattr(sns, "self_wxid", "") or "").strip()
        want_norm = " ".join(clean_text.split()).strip()
        before_self_count = sum(
            1
            for c in (post.get("comments") or [])
            if isinstance(c, dict)
            and (not me or str(c.get("user") or "").strip() == me)
            and " ".join(str(c.get("text") or "").split()).strip() == want_norm
        )
        hints = self._collect_moment_match_hints(post)

        try:
            await self._open_moments_window()
            root, post_item, before_cm = await self._locate_moment_row_in_feed(hints)
            before_cm_h = before_cm.height if (before_cm is not None and before_cm.has_bounds) else 0

            _popup_root, popup = await self._open_moment_action_popup(root, post_item)
            cm_btn = popup["comment"]
            if cm_btn is None or not await self._click_node_or_coords(cm_btn):
                raise UIQueueError("moment_interact_ui_failed", "未能点击朋友圈「评论」按钮")

            await self._settle(max(0.20, self._switch_settle_sec) if self._switch_settle_sec > 0 else 0.0)
            after_root = await self._require_root()
            new_post, new_cm, new_st = find_moment_post_item(
                after_root,
                author_names=hints["author_names"],
                post_text=hints["post_text"],
                media_kind=hints["media_kind"],
                media_count=hints["media_count"],
                share_title=hints["share_title"],
                location=hints["location"],
            )
            if new_st != "ok" or new_post is None or new_cm is None or not new_cm.has_bounds:
                with contextlib.suppress(Exception):
                    await self._press_key_audited("Escape", reason="abort_moment_comment_missing_box", root=after_root)
                raise UIQueueError("moment_interact_ui_failed", "未能检测到展开的评论输入框，已安全中止")

            if new_cm.height < max(80, before_cm_h + 40):
                with contextlib.suppress(Exception):
                    await self._press_key_audited("Escape", reason="abort_moment_comment_not_expanded", root=after_root)
                raise UIQueueError("moment_interact_ui_failed", "评论输入框未正常展开，已安全中止")

            # Clamp search region to visible Moments feed viewport
            feed = find_moments_feed_list(after_root)
            cm_x, cm_y, cm_w, cm_h = new_cm.bounds
            if feed is not None and feed.has_bounds:
                vis_top = max(cm_y, feed.y)
                vis_bot = min(cm_y + cm_h, feed.bottom)
                cm_bounds = (cm_x, vis_top, cm_w, max(1, vis_bot - vis_top))
            else:
                cm_bounds = new_cm.bounds

            box_rect: tuple[int, int, int, int] | None = None
            with contextlib.suppress(Exception):
                pre_png = await self._x11.capture_screen_png()
                if pre_png:
                    box_rect = find_moments_comment_box_pillow(pre_png, cm_bounds)

            if box_rect is not None:
                input_click_pt = (box_rect[0] + min(64, max(24, box_rect[2] // 4)), box_rect[1] + min(26, max(14, box_rect[3] // 4)))
            else:
                input_click_pt = (cm_bounds[0] + int(cm_bounds[2] * 0.45), cm_bounds[1] + max(24, cm_bounds[3] - 68))

            await self._x11.click(input_click_pt[0], input_click_pt[1], button=1)
            await self._set_clipboard_text(clean_text)
            await self._jitter_sleep()
            await self._hotkey_audited("ctrl", "v", reason="paste_moment_comment", root=after_root)
            await self._settle(min(0.22, max(0.0, self._switch_settle_sec)))

            # Safety gate: confirm the solid WeChat-green (#07C160) Send button actually lit up before clicking!
            send_pt: tuple[int, int] | None = None
            post_png = await self._x11.capture_screen_png()
            if post_png:
                search_rect = box_rect if box_rect is not None else cm_bounds
                send_pt = find_moments_comment_send_button_pillow(post_png, search_rect)
                if send_pt is None and box_rect is not None:
                    send_pt = find_moments_comment_send_button_pillow(post_png, cm_bounds)

            if send_pt is None:
                with contextlib.suppress(Exception):
                    await self._press_key_audited("Escape", reason="abort_moment_comment_send_disabled", root=after_root)
                raise UIQueueError(
                    "moment_interact_ui_failed",
                    "粘贴评论后未检测到亮起的绿色「发送」按钮，为防止误操作已取消发送",
                )

            await self._x11.click(send_pt[0], send_pt[1], button=1)
            await self._settle(self._switch_settle_sec)

            wait_fn = getattr(self._watcher, "wait_for_moment_comment", None)
            confirmed: dict[str, Any] | None = None
            if callable(wait_fn):
                confirmed = await wait_fn(
                    moment_id,
                    expected_text=clean_text,
                    before_self_count=before_self_count,
                    timeout=self._db_confirm_timeout,
                )

            if confirmed is not None:
                return {"ok": True, "state": "succeeded", "post": confirmed}

            latest = await asyncio.to_thread(sns.get_moment, moment_id) or post
            return {"ok": True, "state": "needs_review", "post": latest}
        finally:
            await self._restore_chats_tab()

    # ------------------------------------------------------------------
    # Friend Verification Approval, On-Demand Media Download, Pat & Replace
    # ------------------------------------------------------------------

    async def accept_friend_request(
        self,
        *,
        request_id: str = "",
        wxid: str = "",
        nickname: str = "",
        greeting: str = "",
        remark: str = "",
    ) -> dict[str, Any]:
        """Accept an incoming WeChat friend request via '通讯录 -> 新的朋友' with strict nickname matching."""
        clean_req_id = (request_id or "").strip()
        clean_wxid = (wxid or "").strip()
        clean_nick = (nickname or "").strip()
        clean_greet = (greeting or "").strip()
        clean_remark = (remark or "").strip()

        get_req_fn = getattr(self._watcher, "get_friend_request", None)
        if clean_req_id and callable(get_req_fn):
            stored = get_req_fn(clean_req_id)
            if stored is None and not clean_wxid and not clean_nick:
                raise UIQueueError("friend_request_not_found", f"未找到对应的好友验证记录: {clean_req_id}")
            if isinstance(stored, dict):
                clean_wxid = clean_wxid or str(stored.get("wxid") or "").strip()
                clean_nick = clean_nick or str(stored.get("nickname") or "").strip()
                clean_greet = clean_greet or str(stored.get("greeting") or "").strip()

        if not clean_nick and not clean_wxid:
            raise UIQueueError("bad_request", "request_id, nickname, or wxid is required")

        find_friend_fn = getattr(self._watcher, "find_friend_contact", None)
        if callable(find_friend_fn) and not clean_remark:
            already = find_friend_fn(clean_wxid, nickname=clean_nick)
            if isinstance(already, dict):
                return {
                    "ok": True,
                    "status": "already_accepted",
                    "confirmed": True,
                    "wxid": str(already.get("wxid") or clean_wxid),
                    "nickname": str(already.get("nickname") or clean_nick),
                    "remark": str(already.get("remark") or ""),
                }

        return await self._accept_friend_request_locked(
            clean_wxid=clean_wxid,
            clean_nick=clean_nick,
            clean_greet=clean_greet,
            clean_remark=clean_remark,
            find_friend_fn=find_friend_fn,
        )

    @serialized_ui_op
    async def _accept_friend_request_locked(
        self,
        *,
        clean_wxid: str,
        clean_nick: str,
        clean_greet: str,
        clean_remark: str,
        find_friend_fn: Any,
    ) -> dict[str, Any]:
        if callable(find_friend_fn) and not clean_remark:
            already = find_friend_fn(clean_wxid, nickname=clean_nick)
            if isinstance(already, dict):
                return {
                    "ok": True,
                    "status": "already_accepted",
                    "confirmed": True,
                    "wxid": str(already.get("wxid") or clean_wxid),
                    "nickname": str(already.get("nickname") or clean_nick),
                    "remark": str(already.get("remark") or ""),
                }

        root = await self._require_root()
        try:
            contacts_btn = find_contacts_nav_button(root)
            if contacts_btn is None or not await self._click_node_or_coords(contacts_btn):
                raise UIQueueError("friend_accept_ui_failed", "未能在微信左侧栏找到「通讯录」入口")
            await self._settle(self._switch_settle_sec)

            c_root = await self._require_root()
            nf_entry = find_new_friends_entry(c_root)
            if nf_entry is not None:
                await self._click_node_or_coords(nf_entry)
                await self._settle(self._switch_settle_sec)

            nf_root = await self._require_root()
            accept_btn = find_friend_request_accept_button(
                nf_root,
                nickname=clean_nick,
                greeting=clean_greet,
            )
            if accept_btn is None:
                if callable(find_friend_fn):
                    already = find_friend_fn(clean_wxid, nickname=clean_nick)
                    if isinstance(already, dict):
                        return {
                            "ok": True,
                            "status": "already_accepted",
                            "confirmed": True,
                            "wxid": str(already.get("wxid") or clean_wxid),
                            "nickname": str(already.get("nickname") or clean_nick),
                            "remark": str(already.get("remark") or ""),
                        }
                raise UIQueueError(
                    "friend_accept_ui_failed",
                    f"未在「新的朋友」列表找到 {clean_nick or clean_wxid} 的待通过申请（可能已过期或已在手机处理）",
                )

            if not await self._click_node_or_coords(accept_btn):
                raise UIQueueError("friend_accept_ui_failed", "未能点击好友申请「接受」按钮")
            await self._settle(self._switch_settle_sec)

            modal_root = await self._get_root()
            dlg = inspect_friend_accept_dialog(modal_root)
            remark_box = dlg.get("remark_input")
            if clean_remark and remark_box is not None:
                if remark_box.has_bounds:
                    rx, ry = remark_box.center
                    await self._x11.click(rx, ry)
                await self._set_clipboard_text(clean_remark)
                await self._jitter_sleep()
                await self._x11.hotkey("ctrl", "a")
                await self._x11.hotkey("ctrl", "v")

            confirm_btn = dlg.get("confirm_button")
            if confirm_btn is not None:
                await self._click_node_or_coords(confirm_btn)
                await self._settle(self._switch_settle_sec)
        finally:
            await self._restore_chats_tab()

        wait_fn = getattr(self._watcher, "wait_for_new_contact", None)
        confirmed: dict[str, Any] | None = None
        if callable(wait_fn):
            confirmed = await wait_fn(
                clean_wxid,
                nickname=clean_nick,
                timeout=min(self._db_confirm_timeout, 6.0),
            )

        resolved_wxid = str((confirmed or {}).get("wxid") or clean_wxid)
        return {
            "ok": True,
            "status": "accepted" if confirmed is not None else "clicked_pending_verify",
            "confirmed": confirmed is not None,
            "wxid": resolved_wxid,
            "nickname": str((confirmed or {}).get("nickname") or clean_nick),
            "remark": clean_remark or str((confirmed or {}).get("remark") or ""),
        }

    async def trigger_media_download(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any]:
        """Click an unlanded file/video/image bubble to trigger WeChat's native CDN download, then release UI lock."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid and clean_uid and ":" in clean_uid:
            clean_tid = clean_uid.rpartition(":")[0]
        if not clean_tid or (not clean_uid and not clean_svr):
            raise UIQueueError("bad_request", "thread_id and (msg_uid or svr_id) are required")

        wait_land_fn = getattr(self._watcher, "wait_for_media_landing", None)
        if callable(wait_land_fn):
            existing = await wait_land_fn(clean_tid, msg_uid=clean_uid, svr_id=clean_svr, timeout=0.0)
            if existing is not None and bool(existing.get("is_original", True)):
                return {
                    "ok": True,
                    "triggered": False,
                    "already_ready": True,
                    "button_clicked": False,
                    "preview_opened": False,
                    "trigger_method": "already_ready",
                    "msg_uid": str(existing.get("msg_uid") or clean_uid),
                    "baseline_size": int(existing.get("size") or 0),
                    "baseline_quality": str(existing.get("quality") or "original"),
                }

        inspect_fn = getattr(self._watcher, "inspect_target_message", None)
        if not callable(inspect_fn):
            raise UIQueueError("db_not_ready", "DBWatcher does not support target message inspection")

        return await self._trigger_media_download_locked(
            clean_tid,
            clean_uid=clean_uid,
            clean_svr=clean_svr,
            wait_land_fn=wait_land_fn,
            inspect_fn=inspect_fn,
        )

    @serialized_ui_op
    async def _trigger_media_download_locked(
        self,
        clean_tid: str,
        *,
        clean_uid: str,
        clean_svr: str,
        wait_land_fn: Any,
        inspect_fn: Any,
    ) -> dict[str, Any]:
        baseline_size = 0
        baseline_quality = "none"
        if callable(wait_land_fn):
            existing = await wait_land_fn(clean_tid, msg_uid=clean_uid, svr_id=clean_svr, timeout=0.0)
            if existing is not None:
                if bool(existing.get("is_original", True)):
                    return {
                        "ok": True,
                        "triggered": False,
                        "already_ready": True,
                        "button_clicked": False,
                        "preview_opened": False,
                        "trigger_method": "already_ready",
                        "msg_uid": str(existing.get("msg_uid") or clean_uid),
                        "baseline_size": int(existing.get("size") or 0),
                        "baseline_quality": str(existing.get("quality") or "original"),
                    }
                baseline_size = int(existing.get("size") or 0)
                baseline_quality = str(existing.get("quality") or "unknown")

        meta = self._call_inspect_with_max_offset(
            inspect_fn,
            clean_tid,
            msg_uid=clean_uid,
            svr_id=clean_svr,
        )
        if meta is None:
            raise UIQueueError("not_found", f"Message not found in WCDB: {clean_uid or clean_svr}")

        side_offset = int(meta.get("side_offset") or 0)
        total_offset = max(int(meta.get("total_offset") or 0), side_offset)
        if total_offset > self._history_max_offset:
            raise UIQueueError(
                "media_out_of_view",
                "该文件/媒体已被过多新消息滚出当前可回溯聊天可视区，请在手机微信查看",
            )

        target = self._watcher.resolve_contact_target(clean_tid)
        if target is None:
            raise UIQueueError("target_not_found", f"Unknown contact or chatroom: {clean_tid}")

        msg_type = str(meta.get("msg_type") or "").strip().lower()
        local_id = int(meta.get("local_id") or 0)
        is_group = bool(target.get("is_group")) or clean_tid.endswith("@chatroom")

        root = await self._ensure_active_chat(target, include_messages=True)
        is_outbound = bool(meta.get("is_outbound"))
        hint = str(meta.get("filename") or meta.get("text") or "").strip()

        async def _media_pass0_fallback(
            cur_root: AtspiNode,
            _cur_vp: tuple[int, int, int, int],
        ) -> tuple[AtspiNode | None, list[tuple[int, int]], str, tuple[int, int, int, int]]:
            fb_b, fb_pt, fb_k, fb_vp = await self._locate_chat_bubble_with_diag(
                cur_root,
                is_outbound=is_outbound,
                side_offset=side_offset,
                total_offset=total_offset,
                hint_text=hint,
                msg_type=msg_type,
                is_group=is_group,
            )
            return fb_b, ([fb_pt] if fb_pt is not None else []), fb_k, fb_vp

        scroll_state = _HistoricalScrollState(viewport=detect_messages_viewport_bounds(root))
        try:
            loc = await self._locate_historical_chat_bubble(
                root,
                thread_id=clean_tid,
                meta=meta,
                is_group=is_group,
                scroll_state=scroll_state,
                pass0_fallback=_media_pass0_fallback,
            )
            _bubble = loc.bubble
            coords = loc.coords
            locator_kind = loc.locator_kind
            viewport = loc.viewport
            if coords is None:
                logger.warning(
                    "Media download locate failed: local_id=%d msg_type=%s viewport=%s side_offset=%d total_offset=%d scrolled_clicks=%d",
                    local_id,
                    msg_type or "unknown",
                    viewport,
                    side_offset,
                    total_offset,
                    scroll_state.scrolled_up_clicks,
                )
                if total_offset > 15 or side_offset > 12 or scroll_state.scrolled_up_clicks > 0:
                    raise UIQueueError(
                        "media_out_of_view",
                        "该文件/媒体已超出桌面端当前已同步的聊天可视区，请在手机微信查看",
                    )
                raise UIQueueError(
                    "media_download_ui_failed",
                    "未能在当前聊天可视区定位到该媒体消息气泡",
                )

            pane_w = max(200, viewport[2] - viewport[0])
            narrow_bubble = (
                _bubble
                if (_bubble is not None and _bubble.has_bounds and _bubble.width < int(pane_w * 0.72))
                else None
            )
            coords = (
                _clamp_point_to_viewport(narrow_bubble.center, viewport)
                if (narrow_bubble is not None and narrow_bubble.has_bounds)
                else coords
            )
            assert coords is not None
            logger.info(
                "Media download target located: local_id=%d msg_type=%s locator=%s viewport=%s bubble_bounds=%s click_coords=%s side_offset=%d total_offset=%d baseline_size=%d baseline_quality=%s",
                local_id,
                msg_type or "unknown",
                locator_kind,
                viewport,
                _bubble.bounds if (_bubble is not None and _bubble.has_bounds) else None,
                coords,
                side_offset,
                total_offset,
                baseline_size,
                baseline_quality,
            )

            button_clicked = False
            preview_opened = False
            trigger_method = "bubble_click_only"
            matched_control = ""
            preview_controls: list[str] = []

            async def _probe_media_landed(*, force_original: bool = True) -> dict[str, Any] | None:
                if not callable(wait_land_fn):
                    return None
                if force_original:
                    try:
                        return await wait_land_fn(
                            clean_tid,
                            msg_uid=clean_uid,
                            svr_id=clean_svr,
                            timeout=0.0,
                            require_original=True,
                            min_better_than_size=baseline_size,
                        )
                    except TypeError:
                        pass
                return await wait_land_fn(clean_tid, msg_uid=clean_uid, svr_id=clean_svr, timeout=0.0)

            async def _open_preview_and_click_original() -> None:
                nonlocal button_clicked, preview_opened, trigger_method, matched_control, preview_controls
                await self._x11.click(coords[0], coords[1], button=1)
                open_wait_budget = min(2.4, max(0.60, self._switch_settle_sec * 6.0)) if self._switch_settle_sec > 0 else 0.0
                post_open_budget = min(1.20, max(0.25, self._switch_settle_sec * 5.0)) if self._switch_settle_sec > 0 else 0.0
                poll_step = min(0.08, max(0.01, self._switch_settle_sec)) if self._switch_settle_sec > 0 else 0.0
                deadline = time.monotonic() + open_wait_budget

                if poll_step > 0:
                    await self._settle(min(open_wait_budget, max(0.12, min(self._switch_settle_sec, 0.22))))

                preview_root: AtspiNode | None = None
                orig_btn: AtspiNode | None = None
                hovered_preview = False
                preview_opened_at: float | None = None
                while True:
                    preview_root = await self._get_root()
                    self._guard_no_exit_confirm(preview_root)
                    preview_win = find_media_preview_window(preview_root)
                    if preview_win is not None:
                        preview_opened = True
                        if preview_opened_at is None:
                            preview_opened_at = time.monotonic()
                            deadline = min(deadline, preview_opened_at + post_open_budget)
                        orig_btn = find_media_preview_original_button(preview_root)
                        if orig_btn is not None:
                            break
                        landed_now = await _probe_media_landed(force_original=(msg_type == "image"))
                        if landed_now is not None and (
                            msg_type != "image" or bool(landed_now.get("is_original", False))
                        ):
                            break
                        if not hovered_preview and preview_win.has_bounds:
                            hovered_preview = True
                            move_fn = getattr(self._x11, "move_mouse", None)
                            if callable(move_fn):
                                hx = preview_win.x + (preview_win.width // 2)
                                hy = preview_win.y + int(preview_win.height * 0.82)
                                with contextlib.suppress(Exception):
                                    await move_fn(hx, hy)
                    elif msg_type in {"video", "file"}:
                        landed_in_bubble = await _probe_media_landed(force_original=False)
                        if landed_in_bubble is not None and int(landed_in_bubble.get("size") or 0) > baseline_size:
                            break
                    rem = deadline - time.monotonic()
                    if rem <= 0 or poll_step <= 0:
                        break
                    await asyncio.sleep(min(poll_step, rem))

                if preview_opened:
                    preview_controls = inspect_media_preview_controls(preview_root)
                    if orig_btn is None:
                        orig_btn = find_media_preview_original_button(preview_root)
                    if orig_btn is not None and await self._click_node_or_coords(orig_btn):
                        button_clicked = True
                        trigger_method = "preview_original_button"
                        raw_matched = (orig_btn.display_text or orig_btn.name).strip()
                        if not raw_matched:
                            for desc in orig_btn.iter_descendants(include_self=False):
                                if desc.is_visible and (desc.display_text or desc.name).strip():
                                    raw_matched = (desc.display_text or desc.name).strip()
                                    break
                        matched_control = (
                            raw_matched.splitlines()[0].strip() if raw_matched else orig_btn.role
                        )[:32]
                        await self._settle(
                            min(max(self._switch_settle_sec, 0.30), 0.45) if self._switch_settle_sec > 0 else 0.0
                        )
                    else:
                        trigger_method = "preview_opened_no_button"

                    should_close_preview = msg_type in {"image", "file"}
                    if msg_type == "video":
                        vid_hit = await _probe_media_landed(force_original=False)
                        should_close_preview = bool(vid_hit and int(vid_hit.get("size") or 0) > 0)
                    if should_close_preview:
                        with contextlib.suppress(Exception):
                            await self._dismiss_overlay_escape(
                                reason="close_media_preview_window",
                                allowed_contexts=frozenset({"media_preview_window"}),
                                refresh_root=True,
                            )

            async def _try_context_menu_download(labels: tuple[str, ...], *, settle_after_dismiss: bool) -> bool:
                nonlocal button_clicked, trigger_method, matched_control
                await self._x11.click(coords[0], coords[1], button=3)
                await self._settle(max(self._switch_settle_sec, 0.05) if self._switch_settle_sec > 0 else 0.0)
                menu_root = await self._get_root()
                self._guard_no_exit_confirm(menu_root)
                dl_item = find_context_menu_item(menu_root, labels) if is_context_menu_open(menu_root) else None
                if dl_item is not None and await self._click_node_or_coords(dl_item):
                    button_clicked = True
                    trigger_method = "context_menu_button"
                    matched_control = (
                        dl_item.display_text.splitlines()[0].strip()
                        if dl_item.display_text
                        else dl_item.role
                    )[:32]
                    await self._settle(min(self._switch_settle_sec, 0.15))
                    return True
                dismissed = False
                with contextlib.suppress(Exception):
                    dismissed = await self._dismiss_overlay_escape(
                        reason="close_media_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                if dismissed and settle_after_dismiss and self._switch_settle_sec > 0:
                    await self._settle(min(max(self._switch_settle_sec, 0.10), 0.16))
                return False

            if msg_type == "image":
                # Open Image Viewer directly via left-click first to avoid QMenu X11 pointer-grab eating Button1
                await _open_preview_and_click_original()
                if not button_clicked:
                    post_preview_hit = await _probe_media_landed(force_original=True)
                    orig_already_landed = bool(post_preview_hit and post_preview_hit.get("is_original", False))
                    if not orig_already_landed:
                        if preview_opened and self._switch_settle_sec > 0:
                            await self._settle(min(max(self._switch_settle_sec, 0.08), 0.16))
                        await _try_context_menu_download(
                            (
                                "查看原图",
                                "查看原圖",
                                "原图",
                                "下载",
                                "view full image",
                                "full image",
                                "view original image",
                                "view original",
                                "original image",
                                "download",
                            ),
                            settle_after_dismiss=False,
                        )
            elif msg_type == "video":
                # Left-click the center play/download icon FIRST (never open right-click QMenu on video bubbles,
                # because WeChat 4.x QMenu has no video download item and its X11 pointer grab swallows Button1).
                await _open_preview_and_click_original()
            else:
                # For `file` cards, left-click FIRST so Qt6 QMenu X11 pointer grab never swallows Button1
                # (in WeChat 4.x, left-clicking an unlanded file card starts silent in-card download);
                # only fall back to right-click menu ("下载"/"接收文件") if no preview opened and file hasn't landed yet.
                await _open_preview_and_click_original()
                if not button_clicked and not preview_opened:
                    post_file_hit = await _probe_media_landed(force_original=False)
                    if not (post_file_hit and int(post_file_hit.get("size") or 0) > baseline_size):
                        await _try_context_menu_download(
                            ("下载", "接收文件", "接收", "查看原图", "download", "receive", "view full image"),
                            settle_after_dismiss=False,
                        )
        finally:
            await self._restore_messages_scroll_bottom(scroll_state)

        after_size = baseline_size
        immediate_file_changed = False
        after_hit = await _probe_media_landed(force_original=True)
        if after_hit is not None:
            after_size = int(after_hit.get("size") or 0)
            if after_size > baseline_size or (
                bool(after_hit.get("is_original", False)) and baseline_quality != "original"
            ):
                immediate_file_changed = True

        logger.info(
            "Media download UI action complete: local_id=%d msg_type=%s method=%s preview_opened=%s preview_controls=%s button_clicked=%s matched=%r baseline_size=%d immediate_after_size=%d",
            local_id,
            msg_type or "unknown",
            trigger_method,
            preview_opened,
            preview_controls,
            button_clicked,
            matched_control,
            baseline_size,
            after_size,
        )

        return {
            "ok": True,
            "triggered": True,
            "already_ready": False,
            "msg_type": msg_type,
            "button_clicked": button_clicked,
            "preview_opened": preview_opened,
            "trigger_method": trigger_method,
            "matched_control": matched_control,
            "immediate_file_changed": immediate_file_changed,
            "immediate_after_size": after_size,
            "click_coords": list(coords),
            "locator": locator_kind,
            "msg_uid": str(meta.get("msg_uid") or clean_uid),
            "baseline_size": baseline_size,
            "baseline_quality": baseline_quality,
        }

    @serialized_ui_op
    async def dismiss_media_preview_window(self) -> bool:
        """Close an open standalone Media Preview / Video Player window without touching main WeChat."""
        with contextlib.suppress(Exception):
            return await self._dismiss_overlay_escape(
                reason="close_media_preview_window",
                allowed_contexts=frozenset({"media_preview_window"}),
                refresh_root=True,
            )
        return False

    async def _list_visible_x11_windows(self) -> dict[str, tuple[str, tuple[int, int, int, int]]]:
        list_fn = getattr(self._x11, "list_visible_windows", None)
        if not callable(list_fn):
            return {}
        with contextlib.suppress(Exception):
            wins = await list_fn()
            if isinstance(wins, dict):
                return wins
        return {}

    async def _close_search_browser_windows(
        self,
        before_wins: dict[str, tuple[str, tuple[int, int, int, int]]],
    ) -> None:
        """Close any stray WeChat Search (`搜一搜` / `- Search`) browser window opened during contact search."""
        close_fn = getattr(self._x11, "close_window", None)
        if not callable(close_fn):
            return
        after_wins = await self._list_visible_x11_windows()
        for wid, meta in after_wins.items():
            title = str(meta[0] if isinstance(meta, tuple) and meta else "").strip()
            title_low = title.lower()
            is_protected_win = any(
                tok in title_low
                for tok in ("朋友圈", "moments", "语音通话", "视频通话", "通话中", "voice call", "video call")
            )
            is_main_chat_win = title_low in {"微信", "wechat", "weixin"} and (
                not before_wins or wid in before_wins
            )
            if is_protected_win or is_main_chat_win:
                continue
            is_search_win = (
                "搜一搜" in title_low
                or " - search" in title_low
                or title_low.endswith("- search")
                or "wechatappex" in title_low
            )
            if is_search_win and (not before_wins or wid not in before_wins):
                with contextlib.suppress(Exception):
                    closed = await close_fn(wid)
                    logger.info(
                        "Closed stray WeChat Search X11 window: wid=%s title=%r closed=%s",
                        wid,
                        title,
                        closed,
                    )

    async def _close_extra_x11_viewer_windows(
        self,
        before_wins: dict[str, tuple[str, tuple[int, int, int, int]]],
        *,
        explicit_tokens: tuple[str, ...],
        log_label: str,
        escape_reason: str,
    ) -> None:
        """Close standalone popup viewer X11 windows opened by card clicks without leaking Escape to main WeChat."""
        protected_tokens = ("朋友圈", "moments", "语音通话", "视频通话", "通话中", "voice call", "video call")
        main_titles = {"微信", "wechat", "weixin"}

        def _is_target_viewer(wid: str, title_low: str) -> bool:
            if any(tok in title_low for tok in protected_tokens):
                return False
            if title_low in main_titles and (not before_wins or wid in before_wins):
                return False
            return any(tok in title_low for tok in explicit_tokens) or (bool(before_wins) and wid not in before_wins)

        close_fn = getattr(self._x11, "close_window", None)
        x11_wins_checked = False
        extra_still_open = False
        closed_any = False
        if callable(close_fn):
            after_wins = await self._list_visible_x11_windows()
            if after_wins:
                x11_wins_checked = True
            for wid, meta in after_wins.items():
                title = str(meta[0] if isinstance(meta, tuple) and meta else "").strip()
                if _is_target_viewer(wid, title.lower()):
                    with contextlib.suppress(Exception):
                        closed = await close_fn(wid)
                        if closed:
                            closed_any = True
                        logger.info(
                            "Closed %s X11 window: wid=%s title=%r closed=%s",
                            log_label,
                            wid,
                            title,
                            closed,
                        )
            if closed_any and x11_wins_checked:
                poll_step = min(0.15, self._switch_settle_sec) if self._switch_settle_sec > 0 else 0.0
                retried_wids: set[str] = set()
                for poll_idx in range(8):
                    if poll_step > 0:
                        await self._settle(poll_step)
                    rem_wins = await self._list_visible_x11_windows()
                    remaining_targets = [
                        (wid, str(meta[0] if isinstance(meta, tuple) and meta else "").strip())
                        for wid, meta in rem_wins.items()
                        if _is_target_viewer(
                            wid,
                            str(meta[0] if isinstance(meta, tuple) and meta else "").strip().lower(),
                        )
                    ]
                    if not remaining_targets:
                        extra_still_open = False
                        break
                    extra_still_open = True
                    if poll_idx == 3:
                        for wid, title in remaining_targets:
                            if wid in retried_wids:
                                continue
                            retried_wids.add(wid)
                            with contextlib.suppress(Exception):
                                closed = await close_fn(wid)
                                logger.info(
                                    "Retried closing %s X11 window: wid=%s title=%r closed=%s",
                                    log_label,
                                    wid,
                                    title,
                                    closed,
                                )
            elif x11_wins_checked:
                rem_wins = await self._list_visible_x11_windows()
                for wid, meta in rem_wins.items():
                    title_low = str(meta[0] if isinstance(meta, tuple) and meta else "").strip().lower()
                    if _is_target_viewer(wid, title_low):
                        extra_still_open = True
                        break

        # Never send untargeted global Escape once X11 windowclose was delivered or no extra viewer remains mapped:
        # a slow-unmapping WeChatAppEx window or stale AT-SPI node delivers Escape straight to main Weixin ("Log out?").
        if not x11_wins_checked or (extra_still_open and not closed_any):
            with contextlib.suppress(Exception):
                await self._dismiss_overlay_escape(
                    reason=escape_reason,
                    allowed_contexts=frozenset({"media_preview_window"}),
                    refresh_root=True,
                )

    async def _close_channels_viewer_windows(
        self,
        before_wins: dict[str, tuple[str, tuple[int, int, int, int]]],
    ) -> None:
        """Close any standalone `视频号` / `WeChatAppEx` viewer window opened by card click, preserving main WeChat."""
        await self._close_extra_x11_viewer_windows(
            before_wins,
            explicit_tokens=("视频号", "channels"),
            log_label="Channels viewer",
            escape_reason="close_channels_viewer_window",
        )
        # Reap background WeChatAppEx renderers immediately after closing the viewer so hidden
        # auto-looping Channels HTML5 videos do not keep burning CPU or leaking RAM in 2 GiB containers.
        display = getattr(self._x11, "display", None)
        if isinstance(display, str) and display:
            with contextlib.suppress(Exception):
                from wechat_box.process import (
                    query_visible_x11_windows_with_pids,
                    reap_idle_wechat_appex_renderers,
                )

                vis = await asyncio.to_thread(query_visible_x11_windows_with_pids, display)
                if vis is not None:
                    vis_pids, vis_titles = vis
                    await asyncio.to_thread(
                        reap_idle_wechat_appex_renderers,
                        visible_window_pids=vis_pids,
                        visible_window_titles=vis_titles,
                        force_reap_all=True,
                        include_browser=False,
                        min_age_sec=0.0,
                    )

    async def _scroll_messages_to_bottom(
        self,
        viewport: tuple[int, int, int, int],
    ) -> None:
        """Scroll the right-hand WeChat Messages pane to the bottom via X11 wheel-down (button=5)."""
        vp_l, vp_t, vp_r, vp_b = viewport
        cx = (vp_l + vp_r) // 2
        cy = (vp_t + vp_b) // 2
        pt = (cx, cy)
        if pt is None:
            return
        with contextlib.suppress(Exception):
            await self._x11.click(pt[0], pt[1], button=5, clicks=8)
        if self._switch_settle_sec > 0:
            await self._settle(min(0.22, max(0.08, self._switch_settle_sec)))

    async def _locate_channels_card(
        self,
        root: AtspiNode,
        *,
        meta: dict[str, Any],
        is_outbound: bool,
        side_offset: int,
        total_offset: int,
        is_group: bool,
    ) -> tuple[AtspiNode | None, tuple[int, int] | None, str, tuple[int, int, int, int], list[AtspiNode]]:
        """Locate a Channels card via narrow AT-SPI bubble, full-width AT-SPI row text, or Pillow row offset."""
        viewport = detect_messages_viewport_bounds(root)
        rows = list_chat_message_rows(root)
        channels_hints = tuple(
            h
            for h in (
                str(meta.get("channels_title") or "").strip(),
                str(meta.get("channels_author") or "").strip(),
                "视频号",
                "Channels",
            )
            if h
        )
        non_channels_excludes = ("聊天记录", "chat history")

        def _bias_card_cover_point(
            pt: tuple[int, int] | None,
            row_bounds: tuple[int, int, int, int] | None,
        ) -> tuple[int, int] | None:
            """Aim tall Channels card clicks into the upper-middle video cover (~38% height), above the footer bar."""
            if pt is None or row_bounds is None:
                return pt
            _rx, ry, _rw, rh = row_bounds
            if rh < 140:
                return pt
            vis_top = max(ry, viewport[1])
            vis_bot = min(ry + rh, viewport[3])
            vis_h = vis_bot - vis_top
            if vis_h < 110:
                return pt
            cover_y = vis_top + max(28, int(vis_h * 0.38))
            return (pt[0], min(pt[1], cover_y))

        # 1. Direct narrow AT-SPI bubble match across text hints
        for raw_h in channels_hints:
            cand_b = find_chat_message_bubble(
                root,
                is_outbound=is_outbound,
                side_offset=side_offset,
                hint_text=raw_h,
            )
            if cand_b is not None and cand_b.has_bounds:
                if rows:
                    newer_rows = sum(1 for r in rows if r.y >= cand_b.bottom - 4)
                    if newer_rows > max(0, total_offset):
                        cand_b = None
                if cand_b is not None and cand_b.height < 84 and raw_h in {"视频号", "Channels"}:
                    cand_b = None
                if cand_b is not None:
                    return (
                        cand_b,
                        _bias_card_cover_point(cand_b.center, cand_b.bounds),
                        "atspi_bubble",
                        viewport,
                        rows,
                    )

        # 2. Full-width QListView `list item` text match (WeChat 4.1.13 puts card labels on full-width rows).
        # Filter out short (<88px) plain-text bubbles that merely mention "视频号" or the author's name!
        if rows and channels_hints:
            card_height_rows = [r for r in rows if r.has_bounds and r.height >= 88]
            near_card_rows = [
                r
                for r in card_height_rows
                if sum(1 for other in rows if other.y >= r.bottom - 4) <= max(2, total_offset + 2)
            ]
            matched_row = find_matching_message_row(
                near_card_rows if near_card_rows else card_height_rows,
                hint_texts=channels_hints,
                exclude_hints=non_channels_excludes,
            )
            if matched_row is not None and matched_row.has_bounds:
                capture_fn = getattr(self._x11, "capture_screen_png", None)
                screen = await capture_fn() if callable(capture_fn) else None
                if screen:
                    refined = await asyncio.to_thread(
                        refine_bubble_point_in_rows_pillow,
                        screen,
                        [matched_row.bounds],
                        is_outbound=is_outbound,
                        side_offset=0,
                        total_offset=0,
                        pane_bounds=viewport,
                    )
                    if refined is not None:
                        return (
                            matched_row,
                            _bias_card_cover_point(refined[1], matched_row.bounds),
                            "atspi_row_text_pillow",
                            viewport,
                            rows,
                        )
                anchor_pt = compute_row_bubble_anchor(
                    matched_row.bounds,
                    is_outbound=is_outbound,
                    is_group=is_group,
                    pane_bounds=viewport,
                )
                return (
                    matched_row,
                    _bias_card_cover_point(anchor_pt, matched_row.bounds),
                    "atspi_row_text_anchor",
                    viewport,
                    rows,
                )

        # 3. Fallback to row/Pillow visual offset locator
        bubble, coords, locator_kind, viewport = await self._locate_chat_bubble_with_diag(
            root,
            is_outbound=is_outbound,
            side_offset=side_offset,
            total_offset=total_offset,
            hint_text="",
            msg_type="channels",
            is_group=is_group,
        )
        fb_bounds = bubble.bounds if (bubble is not None and bubble.has_bounds) else None
        if fb_bounds is None and rows and 0 <= (len(rows) - 1 - max(0, total_offset)) < len(rows):
            cand_r = rows[len(rows) - 1 - max(0, total_offset)]
            if cand_r.has_bounds:
                fb_bounds = cand_r.bounds
        return bubble, _bias_card_cover_point(coords, fb_bounds), locator_kind, viewport, rows

    async def recover_channels_decode_key(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        scan_fn: Callable[..., str | bytes | None],
        timeout_sec: float = 22.0,
        poll_interval_sec: float = 0.35,
        skip_initial_scan: bool = False,
    ) -> str | bytes | None:
        """Zero-injection UI fallback: click a visible Channels card to populate WeChatAppEx memory, scan `/proc`, and close viewer."""

        def _invoke_scan(
            include_primary: bool,
            *,
            max_duration_sec: float | None = None,
            abort_on_urgent: bool = False,
            post_click: bool = False,
        ) -> Any:
            abort_fn = (lambda: self._urgent_waiters > 0) if abort_on_urgent else None
            try:
                return scan_fn(
                    include_primary_wechat=include_primary,
                    max_duration_sec=max_duration_sec,
                    should_abort=abort_fn,
                    post_click=post_click,
                )
            except TypeError:
                try:
                    return scan_fn(
                        include_primary_wechat=include_primary,
                        max_duration_sec=max_duration_sec,
                        should_abort=abort_fn,
                    )
                except TypeError:
                    try:
                        return scan_fn(
                            include_primary_wechat=include_primary,
                            max_duration_sec=max_duration_sec,
                        )
                    except TypeError:
                        try:
                            return scan_fn(include_primary_wechat=include_primary)
                        except TypeError:
                            return scan_fn()

        if not skip_initial_scan:
            found = await asyncio.to_thread(_invoke_scan, False, max_duration_sec=2.5)
            if found:
                return found

        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid and clean_uid and ":" in clean_uid:
            clean_tid = clean_uid.rpartition(":")[0]
        if not clean_tid or (not clean_uid and not clean_svr):
            return await asyncio.to_thread(_invoke_scan, True, max_duration_sec=5.0)

        if not self._wechat_running_fn():
            logger.info(
                "Skipping Channels UI decode_key recovery for %s: wechat_running=%s",
                clean_uid or clean_svr,
                self._wechat_running_fn(),
            )
            return await asyncio.to_thread(_invoke_scan, True, max_duration_sec=5.0)

        inspect_fn = getattr(self._watcher, "inspect_target_message", None)
        if not callable(inspect_fn):
            return await asyncio.to_thread(_invoke_scan, True, max_duration_sec=5.0)
        meta = inspect_fn(clean_tid, msg_uid=clean_uid, svr_id=clean_svr)
        if not isinstance(meta, dict):
            return await asyncio.to_thread(_invoke_scan, True, max_duration_sec=5.0)

        side_offset = int(meta.get("side_offset") or 0)
        total_offset = int(meta.get("total_offset") or 0)
        if total_offset > 15 or side_offset > 12:
            logger.info(
                "Skipping Channels UI decode_key recovery for %s: bubble out of viewport (total_offset=%d, side_offset=%d)",
                clean_uid or clean_svr,
                total_offset,
                side_offset,
            )
            return await asyncio.to_thread(_invoke_scan, True, max_duration_sec=5.0)

        enqueued_at = time.monotonic()
        found = await self._recover_channels_decode_key_locked(
            clean_tid,
            clean_uid=clean_uid,
            clean_svr=clean_svr,
            inspect_fn=inspect_fn,
            scan_fn=scan_fn,
            timeout_sec=max(0.2, float(timeout_sec)),
            poll_interval_sec=max(0.05, float(poll_interval_sec)),
            enqueued_at=enqueued_at,
        )
        if found:
            return found
        # Run the slower primary-wechat process scan AFTER releasing UIQueue._lock so outbound
        # user messages (`send_text`/`send_media`/`send_voice`) are never starved behind a 10s scan.
        found = await asyncio.to_thread(_invoke_scan, True, max_duration_sec=6.0, post_click=True)
        if found:
            logger.info(
                "Channels post-unlock primary scan recovered key for %s (stats=%s)",
                clean_uid or clean_svr,
                getattr(scan_fn, "last_stats", None),
            )
        else:
            logger.warning(
                "Channels post-unlock primary scan finished without decode_key for %s (stats=%s)",
                clean_uid or clean_svr,
                getattr(scan_fn, "last_stats", None),
            )
        return found

    @serialized_ui_op
    async def _recover_channels_decode_key_locked(
        self,
        clean_tid: str,
        *,
        clean_uid: str,
        clean_svr: str,
        inspect_fn: Callable[..., dict[str, Any] | None],
        scan_fn: Callable[..., str | bytes | None],
        timeout_sec: float,
        poll_interval_sec: float,
        enqueued_at: float,
    ) -> str | bytes | None:
        def _invoke_scan(
            include_primary: bool,
            *,
            max_duration_sec: float | None = None,
            abort_on_urgent: bool = False,
            post_click: bool = False,
        ) -> Any:
            abort_fn = (lambda: self._urgent_waiters > 0) if abort_on_urgent else None
            try:
                return scan_fn(
                    include_primary_wechat=include_primary,
                    max_duration_sec=max_duration_sec,
                    should_abort=abort_fn,
                    post_click=post_click,
                )
            except TypeError:
                try:
                    return scan_fn(
                        include_primary_wechat=include_primary,
                        max_duration_sec=max_duration_sec,
                        should_abort=abort_fn,
                    )
                except TypeError:
                    try:
                        return scan_fn(
                            include_primary_wechat=include_primary,
                            max_duration_sec=max_duration_sec,
                        )
                    except TypeError:
                        try:
                            return scan_fn(include_primary_wechat=include_primary)
                        except TypeError:
                            return scan_fn()

        # Only re-run fast helper passive scan before clicking if another UI op held the lock for >= 0.25s
        if (time.monotonic() - enqueued_at) >= 0.25:
            found = await asyncio.to_thread(_invoke_scan, False, max_duration_sec=1.5)
            if found:
                return found

        if not self._wechat_running_fn():
            return None

        root_check = await self._get_root()
        if root_check is None:
            return None
        self._guard_no_exit_confirm(root_check)
        if detect_login_state(root_check, self._wechat_running_fn()) != "online":
            return None

        meta = inspect_fn(clean_tid, msg_uid=clean_uid, svr_id=clean_svr)
        if not isinstance(meta, dict):
            return None
        side_offset = int(meta.get("side_offset") or 0)
        total_offset = int(meta.get("total_offset") or 0)
        if total_offset > 15 or side_offset > 12:
            return None

        target = self._watcher.resolve_contact_target(clean_tid)
        if target is None:
            return None

        is_outbound = bool(meta.get("is_outbound"))
        suppress_fn = getattr(self._watcher, "suppress_session_read", None) if not is_outbound else None
        if callable(suppress_fn):
            suppress_fn(clean_tid, duration_sec=max(12.0, timeout_sec + 4.0))

        def _is_wrong_channels_popup_title(title: str) -> bool:
            tl = (title or "").strip().lower()
            if not tl or "视频号" in tl or "channels" in tl:
                return False
            return any(
                tok in tl
                for tok in (
                    "聊天记录",
                    "chat history",
                    "图片查看",
                    "image viewer",
                    "photo viewer",
                    "图片预览",
                )
            )

        before_wins = await self._list_visible_x11_windows()
        initial_helper_pids = set((getattr(scan_fn, "last_stats", None) or {}).get("pids") or ())
        clicked_card = False
        wrong_wins_seen: list[str] = []
        try:
            root = await self._ensure_active_chat(target, include_messages=True)
            is_group = bool(target.get("is_group")) or clean_tid.endswith("@chatroom")

            _bubble, coords, locator_kind, viewport, rows = await self._locate_channels_card(
                root,
                meta=meta,
                is_outbound=is_outbound,
                side_offset=side_offset,
                total_offset=total_offset,
                is_group=is_group,
            )

            # Offset-based row locators assume Messages is scrolled to the bottom; also Qt6 QListView
            # clamps bottom-clipped delegate bounds right to `viewport[3]` (`bottom >= viewport[3] - 4`).
            bottom_row_clipped = bool(rows and rows[-1].bottom >= viewport[3] - 4)
            if (
                self._switch_settle_sec > 0
                and total_offset <= 6
                and (
                    locator_kind not in {"atspi_bubble", "atspi_row_text_pillow", "atspi_row_text_anchor"}
                    or bottom_row_clipped
                )
            ):
                await self._scroll_messages_to_bottom(viewport)
                refreshed_root = await self._get_workspace_root(
                    include_messages=True,
                    include_chats_list=False,
                )
                if refreshed_root is not None:
                    self._guard_no_exit_confirm(refreshed_root)
                    root = refreshed_root
                    _bubble, coords, locator_kind, viewport, rows = await self._locate_channels_card(
                        root,
                        meta=meta,
                        is_outbound=is_outbound,
                        side_offset=side_offset,
                        total_offset=total_offset,
                        is_group=is_group,
                    )

            if coords is None:
                logger.warning(
                    "Channels UI decode_key locate failed: msg=%s side_offset=%d total_offset=%d viewport=%s",
                    clean_uid or clean_svr,
                    side_offset,
                    total_offset,
                    viewport,
                )
                return None

            pane_w = max(200, viewport[2] - viewport[0])
            narrow_bubble = (
                _bubble
                if (_bubble is not None and _bubble.has_bounds and _bubble.width < int(pane_w * 0.72))
                else None
            )
            coords = narrow_bubble.center if (narrow_bubble is not None and narrow_bubble.has_bounds) else coords
            if coords is None:
                return None

            clicked_card = True
            await self._x11.click(coords[0], coords[1], button=1)
            click_t0 = time.monotonic()
            deadline = click_t0 + timeout_sec
            max_deadline = click_t0 + max(timeout_sec, 24.0 if timeout_sec >= 12.0 else 11.5)
            no_viewer_cutoff = 3.0 if (timeout_sec >= 4.0 and self._switch_settle_sec > 0) else None
            if self._switch_settle_sec > 0:
                await self._settle(min(0.45, max(0.18, self._switch_settle_sec * 2.0)))

            tried_upper_click = False
            upper_clicked_at: float | None = None
            tried_wrong_window_retry = False
            viewer_opened_at: float | None = None
            yielded_to_urgent = False
            close_fn = getattr(self._x11, "close_window", None)
            while True:
                cur_wins = await self._list_visible_x11_windows()
                new_wids = [wid for wid in cur_wins if wid not in before_wins]
                if new_wids:
                    new_titles = [
                        str(cur_wins[wid][0] if isinstance(cur_wins[wid], tuple) and cur_wins[wid] else "").strip()
                        for wid in new_wids
                    ]
                    if all(_is_wrong_channels_popup_title(t) for t in new_titles):
                        wrong_wins_seen.extend(t for t in new_titles if t and t not in wrong_wins_seen)
                        logger.warning(
                            "Channels UI click opened non-Channels window %s for %s (coords=%s, locator=%s); "
                            "closing wrong window%s",
                            new_titles,
                            clean_uid or clean_svr,
                            coords,
                            locator_kind,
                            " and retrying after scroll" if not tried_wrong_window_retry else "",
                        )
                        if callable(close_fn):
                            for wid in new_wids:
                                with contextlib.suppress(Exception):
                                    await close_fn(wid)
                            if self._switch_settle_sec > 0:
                                await self._settle(min(0.20, self._switch_settle_sec))
                        if tried_wrong_window_retry:
                            break
                        tried_wrong_window_retry = True
                        await self._scroll_messages_to_bottom(viewport)
                        retry_root = await self._get_workspace_root(
                            include_messages=True,
                            include_chats_list=False,
                        )
                        if retry_root is None:
                            break
                        self._guard_no_exit_confirm(retry_root)
                        root = retry_root
                        prev_coords = coords
                        _bubble, retry_coords, retry_loc, viewport, rows = await self._locate_channels_card(
                            root,
                            meta=meta,
                            is_outbound=is_outbound,
                            side_offset=side_offset,
                            total_offset=total_offset,
                            is_group=is_group,
                        )
                        # If scrolling didn't move the mis-clicked bottom row, step up one row on the same side
                        if retry_coords is not None and abs(retry_coords[1] - prev_coords[1]) <= 16:
                            _bubble, retry_coords, retry_loc, viewport, rows = await self._locate_channels_card(
                                root,
                                meta=meta,
                                is_outbound=is_outbound,
                                side_offset=side_offset + 1,
                                total_offset=total_offset + 1,
                                is_group=is_group,
                            )
                        if retry_coords is None:
                            break
                        pane_w = max(200, viewport[2] - viewport[0])
                        narrow_bubble = (
                            _bubble
                            if (_bubble is not None and _bubble.has_bounds and _bubble.width < int(pane_w * 0.72))
                            else None
                        )
                        resolved_retry = (
                            narrow_bubble.center
                            if (narrow_bubble is not None and narrow_bubble.has_bounds)
                            else retry_coords
                        )
                        if resolved_retry is None:
                            break
                        coords = resolved_retry
                        locator_kind = f"{retry_loc}_retry"
                        await self._x11.click(coords[0], coords[1], button=1)
                        if self._switch_settle_sec > 0:
                            await self._settle(min(0.45, max(0.18, self._switch_settle_sec * 2.0)))
                        continue

                    if viewer_opened_at is None:
                        viewer_opened_at = time.monotonic()
                        if timeout_sec >= 4.0:
                            deadline = min(max_deadline, max(deadline, viewer_opened_at + 5.0))

                rem_before_scan = deadline - time.monotonic()
                per_scan_cap = 2.2 if viewer_opened_at is not None else 0.85
                scan_rem = max(0.25, min(per_scan_cap, rem_before_scan))
                found = await asyncio.to_thread(
                    _invoke_scan,
                    False,
                    max_duration_sec=scan_rem,
                    abort_on_urgent=True,
                    post_click=True,
                )
                if found:
                    logger.info(
                        "Channels UI open-scan-close recovered key for %s (locator=%s, coords=%s, stats=%s)",
                        clean_uid or clean_svr,
                        locator_kind,
                        coords,
                        getattr(scan_fn, "last_stats", None),
                    )
                    return found

                cur_helper_pids = set((getattr(scan_fn, "last_stats", None) or {}).get("pids") or ())
                if viewer_opened_at is None and bool(cur_helper_pids - initial_helper_pids):
                    viewer_opened_at = time.monotonic()
                    if timeout_sec >= 4.0:
                        deadline = min(max_deadline, max(deadline, viewer_opened_at + 5.0))

                if self._urgent_waiters > 0:
                    yielded_to_urgent = True
                    logger.info(
                        "Channels UI recovery yielding lock after %.1fs for %d queued user UI op(s) on %s",
                        time.monotonic() - click_t0,
                        self._urgent_waiters,
                        clean_uid or clean_svr,
                    )
                    break

                now = time.monotonic()
                if (
                    viewer_opened_at is None
                    and not tried_upper_click
                    and self._switch_settle_sec > 0
                    and (now - click_t0) >= 0.9
                    and (coords[1] - 42) >= max(40, viewport[1] + 20)
                ):
                    tried_upper_click = True
                    upper_pt = (coords[0], coords[1] - 42)
                    if upper_pt is not None:
                        await self._x11.click(upper_pt[0], upper_pt[1], button=1)
                        upper_clicked_at = time.monotonic()
                        if self._switch_settle_sec > 0:
                            await self._settle(min(0.25, max(0.12, self._switch_settle_sec)))
                        continue

                if (
                    viewer_opened_at is None
                    and tried_upper_click
                    and no_viewer_cutoff is not None
                    and (now - click_t0) >= no_viewer_cutoff
                    and (upper_clicked_at is None or (now - upper_clicked_at) >= 0.75)
                ):
                    break

                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                await asyncio.sleep(min(poll_interval_sec, rem))

            after_wins = await self._list_visible_x11_windows()
            x11_vp = getattr(self._x11, "viewport", None)
            logger.warning(
                "Channels UI open-scan-close %s after %.1fs without decode_key for %s "
                "(locator=%s, coords=%s, side_offset=%d, total_offset=%d, row_count=%d, wrong_wins=%s, "
                "x11_viewport=%s, pane_viewport=%s, before_wins=%s, after_wins=%s, scan_stats=%s)",
                "yielded to user send" if yielded_to_urgent else "timed out",
                time.monotonic() - click_t0,
                clean_uid or clean_svr,
                locator_kind,
                coords,
                side_offset,
                total_offset,
                len(rows),
                wrong_wins_seen,
                x11_vp,
                viewport,
                {k: v[0] for k, v in before_wins.items()},
                {k: v[0] for k, v in after_wins.items()},
                getattr(scan_fn, "last_stats", None),
            )
            return None
        except UIQueueError as exc:
            logger.warning("Channels UI decode_key recovery aborted for %s: %s", clean_uid or clean_svr, exc)
            return None
        finally:
            if clicked_card:
                await self._close_channels_viewer_windows(before_wins)
            if callable(suppress_fn):
                suppress_fn(clean_tid, duration_sec=8.0)

    async def recover_moment_channels_decode_key(
        self,
        moment_id: str,
        *,
        meta: dict[str, Any] | None = None,
        scan_fn: Callable[..., Any],
        timeout_sec: float = 22.0,
        poll_interval_sec: float = 0.35,
        skip_initial_scan: bool = False,
    ) -> Any:
        """Zero-injection UI fallback: open Moments, click the target Channels card, scan `/proc`, and close viewer."""

        def _invoke_scan(
            include_primary: bool,
            *,
            max_duration_sec: float | None = None,
            abort_on_urgent: bool = False,
            post_click: bool = False,
        ) -> Any:
            abort_fn = (lambda: self._urgent_waiters > 0) if abort_on_urgent else None
            try:
                return scan_fn(
                    include_primary_wechat=include_primary,
                    max_duration_sec=max_duration_sec,
                    should_abort=abort_fn,
                    post_click=post_click,
                )
            except TypeError:
                try:
                    return scan_fn(
                        include_primary_wechat=include_primary,
                        max_duration_sec=max_duration_sec,
                        should_abort=abort_fn,
                    )
                except TypeError:
                    return scan_fn()

        if not skip_initial_scan:
            found = await asyncio.to_thread(_invoke_scan, False, max_duration_sec=2.5)
            if found:
                return found

        clean_mid = str(moment_id or "").strip()
        if not self._wechat_running_fn():
            logger.info(
                "Skipping Moments Channels UI decode_key recovery for %s: wechat_running=%s",
                clean_mid,
                self._wechat_running_fn(),
            )
            return await asyncio.to_thread(_invoke_scan, True, max_duration_sec=5.0)

        enqueued_at = time.monotonic()
        found = await self._recover_moment_channels_decode_key_locked(
            clean_mid,
            meta=meta or {},
            scan_fn=scan_fn,
            timeout_sec=max(0.2, float(timeout_sec)),
            poll_interval_sec=max(0.05, float(poll_interval_sec)),
            enqueued_at=enqueued_at,
        )
        if found:
            return found

        found = await asyncio.to_thread(_invoke_scan, True, max_duration_sec=6.0, post_click=True)
        if found:
            logger.info(
                "Moments Channels post-unlock primary scan recovered key for %s (stats=%s)",
                clean_mid,
                getattr(scan_fn, "last_stats", None),
            )
        else:
            logger.warning(
                "Moments Channels post-unlock primary scan finished without decode_key for %s (stats=%s)",
                clean_mid,
                getattr(scan_fn, "last_stats", None),
            )
        return found

    @serialized_ui_op
    async def _recover_moment_channels_decode_key_locked(
        self,
        clean_mid: str,
        *,
        meta: dict[str, Any],
        scan_fn: Callable[..., Any],
        timeout_sec: float,
        poll_interval_sec: float,
        enqueued_at: float,
    ) -> Any:
        def _invoke_scan(
            include_primary: bool,
            *,
            max_duration_sec: float | None = None,
            abort_on_urgent: bool = False,
            post_click: bool = False,
        ) -> Any:
            abort_fn = (lambda: self._urgent_waiters > 0) if abort_on_urgent else None
            try:
                return scan_fn(
                    include_primary_wechat=include_primary,
                    max_duration_sec=max_duration_sec,
                    should_abort=abort_fn,
                    post_click=post_click,
                )
            except TypeError:
                try:
                    return scan_fn(
                        include_primary_wechat=include_primary,
                        max_duration_sec=max_duration_sec,
                        should_abort=abort_fn,
                    )
                except TypeError:
                    return scan_fn()

        if (time.monotonic() - enqueued_at) >= 0.25:
            found = await asyncio.to_thread(_invoke_scan, False, max_duration_sec=1.5)
            if found:
                return found

        if not self._wechat_running_fn():
            return None

        root_check = await self._get_root()
        if root_check is None:
            return None
        self._guard_no_exit_confirm(root_check)
        if detect_login_state(root_check, self._wechat_running_fn()) != "online":
            return None

        author_name = str(meta.get("author_name") or "").strip()
        post_text = str(meta.get("post_text") or "").strip()
        channels_author = str(meta.get("channels_author") or "").strip()
        channels_title = str(meta.get("title") or "").strip()

        def _is_wrong_popup(title: str) -> bool:
            tl = (title or "").strip().lower()
            if not tl or "视频号" in tl or "channels" in tl or "朋友圈" in tl or "moments" in tl:
                return False
            return any(
                tok in tl
                for tok in (
                    "聊天记录",
                    "chat history",
                    "图片查看",
                    "image viewer",
                    "photo viewer",
                    "图片预览",
                )
            )

        before_wins = await self._list_visible_x11_windows()
        initial_helper_pids = set((getattr(scan_fn, "last_stats", None) or {}).get("pids") or ())
        clicked_card = False
        opened_moments = False
        try:
            root = await self._open_moments_window()
            opened_moments = True
            self._guard_no_exit_confirm(root)
            after_open_wins = await self._list_visible_x11_windows()
            # Keep Moments window in `before_wins` so `_close_channels_viewer_windows` only closes Channels popups
            for wid, win_info in after_open_wins.items():
                title_l = str(win_info[0] if isinstance(win_info, tuple) and win_info else "").strip().lower()
                if "朋友圈" in title_l or "moments" in title_l:
                    before_wins[wid] = win_info

            card_node, coords, mwin_vp = find_moment_channels_card(
                root,
                author_name=author_name,
                post_text=post_text,
                channels_author=channels_author,
                channels_title=channels_title,
            )

            # Scroll down through the Moments feed if the target Channels post isn't in the initial viewport
            scroll_steps = 0
            while coords is None and scroll_steps < 6:
                if self._urgent_waiters > 0:
                    return None
                mwin = find_moments_window(root)
                if mwin is None or not mwin.has_bounds:
                    break
                scroll_pt = mwin.center
                if scroll_pt is None:
                    break
                await self._x11.click(scroll_pt[0], scroll_pt[1], button=5, clicks=6)
                scroll_steps += 1
                if self._switch_settle_sec > 0:
                    await self._settle(min(0.22, max(0.08, self._switch_settle_sec)))
                next_root = await self._get_root()
                if next_root is None:
                    break
                self._guard_no_exit_confirm(next_root)
                root = next_root
                card_node, coords, mwin_vp = find_moment_channels_card(
                    root,
                    author_name=author_name,
                    post_text=post_text,
                    channels_author=channels_author,
                    channels_title=channels_title,
                )

            # If still not found (e.g. Moments was previously scrolled far down), jump to Home and scan from top
            if coords is None and self._urgent_waiters == 0:
                await self._x11.key_press("Home")
                if self._switch_settle_sec > 0:
                    await self._settle(min(0.25, max(0.08, self._switch_settle_sec)))
                home_root = await self._get_root()
                if home_root is not None:
                    self._guard_no_exit_confirm(home_root)
                    root = home_root
                    card_node, coords, mwin_vp = find_moment_channels_card(
                        root,
                        author_name=author_name,
                        post_text=post_text,
                        channels_author=channels_author,
                        channels_title=channels_title,
                    )
                    top_scrolls = 0
                    while coords is None and top_scrolls < 3 and self._urgent_waiters == 0:
                        mwin = find_moments_window(root)
                        if mwin is None or not mwin.has_bounds:
                            break
                        scroll_pt = mwin.center
                        if scroll_pt is None:
                            break
                        await self._x11.click(scroll_pt[0], scroll_pt[1], button=5, clicks=6)
                        top_scrolls += 1
                        if self._switch_settle_sec > 0:
                            await self._settle(min(0.22, max(0.08, self._switch_settle_sec)))
                        next_root = await self._get_root()
                        if next_root is None:
                            break
                        self._guard_no_exit_confirm(next_root)
                        root = next_root
                        card_node, coords, mwin_vp = find_moment_channels_card(
                            root,
                            author_name=author_name,
                            post_text=post_text,
                            channels_author=channels_author,
                            channels_title=channels_title,
                        )

            if coords is None:
                logger.warning(
                    "Moments Channels UI decode_key locate failed for %s (author=%r, ch_author=%r, title=%r)",
                    clean_mid,
                    author_name,
                    channels_author,
                    channels_title[:40],
                )
                return None

            narrow_node = (
                card_node
                if (card_node is not None and card_node.has_bounds and card_node.width < 320)
                else None
            )
            coords = narrow_node.center if (narrow_node is not None and narrow_node.has_bounds) else coords
            if coords is None:
                return None

            clicked_card = True
            await self._x11.click(coords[0], coords[1], button=1)
            click_t0 = time.monotonic()
            deadline = click_t0 + timeout_sec
            max_deadline = click_t0 + max(timeout_sec, 24.0 if timeout_sec >= 12.0 else 11.5)
            no_viewer_cutoff = 3.0 if (timeout_sec >= 4.0 and self._switch_settle_sec > 0) else None
            if self._switch_settle_sec > 0:
                await self._settle(min(0.45, max(0.18, self._switch_settle_sec * 2.0)))

            tried_offset_click = False
            offset_clicked_at: float | None = None
            viewer_opened_at: float | None = None
            close_fn = getattr(self._x11, "close_window", None)
            vp_top = mwin_vp[1] if mwin_vp else 64

            while True:
                cur_wins = await self._list_visible_x11_windows()
                new_wids = [wid for wid in cur_wins if wid not in before_wins]
                if new_wids:
                    new_titles = [
                        str(cur_wins[wid][0] if isinstance(cur_wins[wid], tuple) and cur_wins[wid] else "").strip()
                        for wid in new_wids
                    ]
                    if all(_is_wrong_popup(t) for t in new_titles):
                        if callable(close_fn):
                            for wid in new_wids:
                                with contextlib.suppress(Exception):
                                    await close_fn(wid)
                        break
                    if viewer_opened_at is None:
                        viewer_opened_at = time.monotonic()
                        if timeout_sec >= 4.0:
                            deadline = min(max_deadline, max(deadline, viewer_opened_at + 5.0))

                rem_before_scan = deadline - time.monotonic()
                per_scan_cap = 2.2 if viewer_opened_at is not None else 0.85
                scan_rem = max(0.25, min(per_scan_cap, rem_before_scan))
                found = await asyncio.to_thread(
                    _invoke_scan,
                    False,
                    max_duration_sec=scan_rem,
                    abort_on_urgent=True,
                    post_click=True,
                )
                if found:
                    logger.info(
                        "Moments Channels UI open-scan-close recovered key for %s (coords=%s, stats=%s)",
                        clean_mid,
                        coords,
                        getattr(scan_fn, "last_stats", None),
                    )
                    return found

                cur_helper_pids = set((getattr(scan_fn, "last_stats", None) or {}).get("pids") or ())
                if viewer_opened_at is None and bool(cur_helper_pids - initial_helper_pids):
                    viewer_opened_at = time.monotonic()
                    if timeout_sec >= 4.0:
                        deadline = min(max_deadline, max(deadline, viewer_opened_at + 5.0))

                if self._urgent_waiters > 0:
                    logger.info(
                        "Moments Channels UI recovery yielding lock after %.1fs for %d queued user UI op(s) on %s",
                        time.monotonic() - click_t0,
                        self._urgent_waiters,
                        clean_mid,
                    )
                    break

                now = time.monotonic()
                if (
                    viewer_opened_at is None
                    and not tried_offset_click
                    and self._switch_settle_sec > 0
                    and (now - click_t0) >= 0.9
                    and (coords[1] - 40) >= max(40, vp_top + 20)
                ):
                    tried_offset_click = True
                    alt_pt = (coords[0], coords[1] - 40)
                    if alt_pt is not None:
                        await self._x11.click(alt_pt[0], alt_pt[1], button=1)
                        offset_clicked_at = time.monotonic()
                        if self._switch_settle_sec > 0:
                            await self._settle(min(0.25, max(0.12, self._switch_settle_sec)))
                        continue

                if (
                    viewer_opened_at is None
                    and tried_offset_click
                    and no_viewer_cutoff is not None
                    and (now - click_t0) >= no_viewer_cutoff
                    and (offset_clicked_at is None or (now - offset_clicked_at) >= 0.75)
                ):
                    break

                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                await asyncio.sleep(min(poll_interval_sec, rem))

            return None
        except UIQueueError as exc:
            logger.warning("Moments Channels UI decode_key recovery aborted for %s: %s", clean_mid, exc)
            return None
        finally:
            if clicked_card:
                await self._close_channels_viewer_windows(before_wins)
            if opened_moments:
                await self._restore_chats_tab()

    async def _close_chat_history_viewer_windows(
        self,
        before_wins: dict[str, tuple[str, tuple[int, int, int, int]]],
    ) -> None:
        """Close any standalone `聊天记录` / `Chat History` popup window opened by bubble click, preserving main WeChat."""
        await self._close_extra_x11_viewer_windows(
            before_wins,
            explicit_tokens=("聊天记录", "chat history"),
            log_label="Chat History viewer",
            escape_reason="close_chat_history_viewer_window",
        )

    async def hydrate_chat_history_media(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        probe_fn: Callable[[], Any],
        timeout_sec: float = 4.5,
        poll_interval_sec: float = 0.18,
    ) -> Any:
        """Zero-injection UI fallback: click a visible `49/19` Chat History bubble once so WeChat populates `Rec/`."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid and clean_uid and ":" in clean_uid:
            clean_tid = clean_uid.rpartition(":")[0]
        if not clean_tid or (not clean_uid and not clean_svr):
            return None

        if not self._wechat_running_fn():
            return None

        inspect_fn = getattr(self._watcher, "inspect_target_message", None)
        if not callable(inspect_fn):
            return None
        meta = inspect_fn(clean_tid, msg_uid=clean_uid, svr_id=clean_svr)
        if not isinstance(meta, dict):
            return None
        if int(meta.get("total_offset") or 0) > 15 or int(meta.get("side_offset") or 0) > 12:
            return None

        return await self._hydrate_chat_history_media_locked(
            clean_tid,
            clean_uid=clean_uid,
            clean_svr=clean_svr,
            inspect_fn=inspect_fn,
            probe_fn=probe_fn,
            timeout_sec=max(0.2, float(timeout_sec)),
            poll_interval_sec=max(0.04, float(poll_interval_sec)),
        )

    @serialized_ui_op
    async def _hydrate_chat_history_media_locked(
        self,
        clean_tid: str,
        *,
        clean_uid: str,
        clean_svr: str,
        inspect_fn: Callable[..., dict[str, Any] | None],
        probe_fn: Callable[[], Any],
        timeout_sec: float,
        poll_interval_sec: float,
    ) -> Any:
        already = await asyncio.to_thread(probe_fn)
        if already is not None:
            return already

        if not self._wechat_running_fn():
            return None

        root_check = await self._get_root()
        if root_check is None:
            return None
        self._guard_no_exit_confirm(root_check)
        if detect_login_state(root_check, self._wechat_running_fn()) != "online":
            return None

        meta = inspect_fn(clean_tid, msg_uid=clean_uid, svr_id=clean_svr)
        if not isinstance(meta, dict):
            return None
        side_offset = int(meta.get("side_offset") or 0)
        total_offset = int(meta.get("total_offset") or 0)
        if total_offset > 15 or side_offset > 12:
            return None

        target = self._watcher.resolve_contact_target(clean_tid)
        if target is None:
            return None

        is_outbound = bool(meta.get("is_outbound"))
        suppress_fn = getattr(self._watcher, "suppress_session_read", None) if not is_outbound else None
        if callable(suppress_fn):
            suppress_fn(clean_tid, duration_sec=10.0)

        before_wins = await self._list_visible_x11_windows()
        clicked_bubble = False
        try:
            root = await self._ensure_active_chat(target, include_messages=True)
            is_group = bool(target.get("is_group")) or clean_tid.endswith("@chatroom")
            viewport = detect_messages_viewport_bounds(root)
            rows = list_chat_message_rows(root)

            _bubble: AtspiNode | None = None
            coords: tuple[int, int] | None = None
            locator_kind = "none"

            for raw_h in (
                str(meta.get("text") or "").strip(),
                "聊天记录",
                "Chat History",
            ):
                if not raw_h:
                    continue
                cand_b = find_chat_message_bubble(
                    root,
                    is_outbound=is_outbound,
                    side_offset=side_offset,
                    hint_text=raw_h,
                )
                if cand_b is not None and cand_b.has_bounds:
                    if rows:
                        newer_rows = sum(1 for r in rows if r.y >= cand_b.bottom - 4)
                        if newer_rows > max(0, total_offset):
                            cand_b = None
                    if cand_b is not None:
                        _bubble = cand_b
                        coords = cand_b.center
                        locator_kind = "atspi_bubble"
                        break

            if coords is None:
                _bubble, coords, locator_kind, viewport = await self._locate_chat_bubble_with_diag(
                    root,
                    is_outbound=is_outbound,
                    side_offset=side_offset,
                    total_offset=total_offset,
                    hint_text="",
                    msg_type="chat_history",
                    is_group=is_group,
                )
            if coords is None:
                return None

            pane_w = max(200, viewport[2] - viewport[0])
            narrow_bubble = (
                _bubble
                if (_bubble is not None and _bubble.has_bounds and _bubble.width < int(pane_w * 0.72))
                else None
            )
            coords = (
                _clamp_point_to_viewport(narrow_bubble.center, viewport)
                if (narrow_bubble is not None and narrow_bubble.has_bounds)
                else coords
            )
            if coords is None:
                return None

            clicked_bubble = True
            await self._x11.click(coords[0], coords[1], button=1)
            deadline = time.monotonic() + timeout_sec
            if self._switch_settle_sec > 0:
                await self._settle(min(0.35, max(0.05, self._switch_settle_sec * 1.5)))

            while True:
                hit = await asyncio.to_thread(probe_fn)
                if hit is not None:
                    if self._switch_settle_sec > 0:
                        await asyncio.sleep(min(0.12, self._switch_settle_sec))
                    logger.info(
                        "Hydrated Chat History Rec media for %s via UI click (locator=%s, coords=%s)",
                        clean_uid or clean_svr,
                        locator_kind,
                        coords,
                    )
                    return hit
                rem = deadline - time.monotonic()
                if rem <= 0:
                    break
                await asyncio.sleep(min(poll_interval_sec, rem))

            return await asyncio.to_thread(probe_fn)
        except UIQueueError as exc:
            logger.debug("Chat History UI media hydration skipped for %s: %s", clean_uid or clean_svr, exc)
            return None
        finally:
            if clicked_bubble:
                await self._close_chat_history_viewer_windows(before_wins)
            if callable(suppress_fn):
                suppress_fn(clean_tid, duration_sec=6.0)

    async def pat_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
    ) -> dict[str, Any]:
        """Right-click the target message sender's avatar and trigger WeChat native '拍一拍'."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid:
            raise UIQueueError("bad_request", "thread_id is required")
        return await self._pat_message_locked(clean_tid, clean_uid=clean_uid, clean_svr=clean_svr)

    @serialized_ui_op
    async def _pat_message_locked(
        self,
        clean_tid: str,
        *,
        clean_uid: str,
        clean_svr: str,
    ) -> dict[str, Any]:
        target = self._watcher.resolve_contact_target(clean_tid)
        if target is None:
            raise UIQueueError("target_not_found", f"Unknown contact or chatroom: {clean_tid}")

        meta: dict[str, Any] | None = None
        if clean_uid or clean_svr:
            inspect_fn = getattr(self._watcher, "inspect_target_message", None)
            if callable(inspect_fn):
                meta = self._call_inspect_with_max_offset(
                    inspect_fn,
                    clean_tid,
                    msg_uid=clean_uid,
                    svr_id=clean_svr,
                )
        else:
            latest_fn = getattr(self._watcher, "inspect_latest_incoming_message", None)
            if callable(latest_fn):
                meta = latest_fn(clean_tid)

        if meta is None:
            raise UIQueueError("not_found", "未找到可拍一拍的目标消息（请先回复对方的一条消息）")

        side_offset = int(meta.get("side_offset") or 0)
        total_offset = max(int(meta.get("total_offset") or 0), side_offset)
        if total_offset > self._history_max_offset:
            raise UIQueueError(
                "pat_out_of_view",
                "目标消息已被过多新消息滚出当前可回溯可视区，请回复较新的消息再拍一拍",
            )

        before_local_id = int(self._watcher.get_max_local_id(clean_tid))
        root = await self._ensure_active_chat(target, include_messages=True)
        is_group = bool(target.get("is_group")) or clean_tid.endswith("@chatroom")
        is_outbound = bool(meta.get("is_outbound"))
        hint = str(meta.get("text") or meta.get("filename") or "").strip()

        async def _pat_pass0_fallback(
            cur_root: AtspiNode,
            _cur_vp: tuple[int, int, int, int],
        ) -> tuple[AtspiNode | None, list[tuple[int, int]], str, tuple[int, int, int, int]]:
            fb_b, fb_pt, fb_k, fb_vp = await self._locate_chat_bubble_with_diag(
                cur_root,
                is_outbound=is_outbound,
                side_offset=side_offset,
                total_offset=total_offset,
                hint_text=hint,
                msg_type=str(meta.get("msg_type") or ""),
                is_group=is_group,
            )
            return fb_b, ([fb_pt] if fb_pt is not None else []), fb_k, fb_vp

        scroll_state = _HistoricalScrollState(viewport=detect_messages_viewport_bounds(root))
        try:
            loc = await self._locate_historical_chat_bubble(
                root,
                thread_id=clean_tid,
                meta=meta,
                is_group=is_group,
                scroll_state=scroll_state,
                require_top_visible=True,
                pass0_fallback=_pat_pass0_fallback,
            )
            root = loc.root
            bubble = loc.bubble
            b_coords = loc.coords
            vp = loc.viewport
            if b_coords is None and (total_offset > 15 or side_offset > 12 or scroll_state.scrolled_up_clicks > 0):
                raise UIQueueError(
                    "pat_out_of_view",
                    "目标消息已超出桌面端当前已同步的聊天可视区，请回复较新的消息再拍一拍",
                )

            pane_w = max(200, vp[2] - vp[0])
            narrow_bubble = (
                bubble
                if (bubble is not None and bubble.has_bounds and bubble.width < int(pane_w * 0.72))
                else None
            )
            avatar_ref_coords = b_coords
            if narrow_bubble is None and bubble is not None and bubble.has_bounds:
                top_av_y = max(vp[1] + 14, min(vp[3] - 14, bubble.y + (24 if is_group else 18)))
                ref_x = b_coords[0] if b_coords is not None else bubble.center[0]
                avatar_ref_coords = (ref_x, top_av_y)

            _av_node, av_coords = find_message_avatar_coords(
                root,
                bubble_node=narrow_bubble,
                bubble_coords=avatar_ref_coords,
                is_outbound=is_outbound,
                sender_name=str(meta.get("sender_name") or ""),
            )
            if av_coords is None:
                raise UIQueueError("pat_ui_failed", "未能在当前可视区定位到该消息对应的头像位置")

            av_coords = _av_node.center if (_av_node is not None and _av_node.has_bounds) else av_coords
            assert av_coords is not None
            av_coords = _clamp_point_to_viewport(av_coords, vp)
            await self._x11.click(av_coords[0], av_coords[1], button=3)
            await self._settle(max(self._switch_settle_sec, 0.05) if self._switch_settle_sec > 0 else 0.0)

            menu_root = await self._get_root()
            pat_item = find_context_menu_item(menu_root, ("拍一拍", "tickle", "pat", "nudge"))
            if pat_item is None:
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="close_pat_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                raise UIQueueError("pat_ui_failed", "右键头像菜单未找到「拍一拍」选项")

            if not await self._click_node_or_coords(pat_item):
                with contextlib.suppress(Exception):
                    await self._dismiss_overlay_escape(
                        reason="close_pat_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                raise UIQueueError("pat_ui_failed", "未能点击右键菜单「拍一拍」项")

            await self._settle(self._switch_settle_sec)
        finally:
            await self._restore_messages_scroll_bottom(scroll_state)

        wait_pat_fn = getattr(self._watcher, "wait_for_pat_confirm", None)
        confirmed: dict[str, Any] | None = None
        if callable(wait_pat_fn):
            confirmed = await wait_pat_fn(
                clean_tid,
                before_local_id,
                timeout=min(self._db_confirm_timeout, 4.0),
            )

        return {
            "ok": True,
            "patted": True,
            "confirmed": confirmed is not None,
            "thread_id": clean_tid,
            "local_id": int((confirmed or {}).get("local_id") or 0),
            "svr_id": str((confirmed or {}).get("svr_id") or ""),
            "text": str((confirmed or {}).get("text") or ""),
        }

    async def replace_text_message(
        self,
        thread_id: str,
        *,
        msg_uid: str = "",
        svr_id: str = "",
        new_text: str,
        quote_prefix: str = "",
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Atomically recall an eligible self-sent text bubble and send `new_text` under one UI lock."""
        clean_tid = (thread_id or "").strip()
        clean_uid = (msg_uid or "").strip()
        clean_svr = (svr_id or "").strip()
        if not clean_tid or (not clean_uid and not clean_svr):
            raise UIQueueError("bad_request", "thread_id and (msg_uid or svr_id) are required")
        if not (new_text or "").strip() and not mentions:
            raise UIQueueError("bad_request", "new_text is required")
        return await self._replace_text_message_locked(
            clean_tid,
            clean_uid=clean_uid,
            clean_svr=clean_svr,
            new_text=new_text,
            quote_prefix=quote_prefix,
            reply_msg_uid=reply_msg_uid,
            reply_svr_id=reply_svr_id,
            mentions=mentions,
        )

    @serialized_ui_op(urgent=True)
    async def _replace_text_message_locked(
        self,
        clean_tid: str,
        *,
        clean_uid: str,
        clean_svr: str,
        new_text: str,
        quote_prefix: str = "",
        reply_msg_uid: str = "",
        reply_svr_id: str = "",
        mentions: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        target, target_local_id, resolved_svr, before_revoke_id = await self._revoke_in_active_chat(
            clean_tid,
            clean_uid=clean_uid,
            clean_svr=clean_svr,
            require_text=True,
        )

        before_send_id = max(before_revoke_id, int(self._watcher.get_max_local_id(clean_tid)))
        root = await self._require_root()
        native_quoted = False
        if reply_msg_uid or reply_svr_id:
            native_quoted = await self._try_activate_native_quote(
                root,
                clean_tid,
                reply_msg_uid=reply_msg_uid,
                reply_svr_id=reply_svr_id,
            )
            root = await self._require_root()

        await self._focus_chat_input(root, expected_titles=target.get("expected_titles"), target=target)
        is_group = bool(target.get("is_group")) or clean_tid.endswith("@chatroom")
        confirmed = await self._paste_and_send_text_in_active_chat(
            root,
            thread_id=clean_tid,
            is_group=is_group,
            before_local_id=before_send_id,
            text=new_text,
            quote_prefix="" if native_quoted else quote_prefix,
            mentions=mentions,
        )
        if confirmed is None:
            raise UIQueueError(
                "db_confirm_timeout",
                f"原消息已撤回，但等待新文本落库确认超时 ({clean_tid})",
            )

        new_lid = int(confirmed["local_id"])
        new_svr = str(confirmed["svr_id"])
        new_uid = str(confirmed.get("msg_uid") or f"{clean_tid}:{new_lid}")
        return {
            "ok": True,
            "replaced": True,
            "thread_id": clean_tid,
            "revoked_local_id": target_local_id,
            "revoked_svr_id": resolved_svr,
            "local_id": new_lid,
            "svr_id": new_svr,
            "msg_uid": new_uid,
            "native_quote": native_quoted,
        }

    # ------------------------------------------------------------------
    # Native WeChat 4.x Forward (`Forward...` / `Select...` -> `Combine and Forward`)
    # ------------------------------------------------------------------

    _NATIVE_FWD_MAX_COMBINE_ITEMS = 30
    _NATIVE_FWD_MAX_COMBINE_OFFSET = 60
    _NATIVE_FWD_MAX_SINGLE_OFFSET = 25
    _NATIVE_FWD_UNFORWARDABLE_TYPES = frozenset({"voice", "system", "pat", "transfer", "red_packet", "call"})
    _NATIVE_FWD_MENU_SINGLE_LABELS = ("转发...", "转发", "forward...", "forward")
    _NATIVE_FWD_MENU_SELECT_LABELS = ("多选...", "多选", "select...", "select", "multi-select", "multi select")

    async def forward_native(
        self,
        src_thread_id: str,
        dest_thread_id: str,
        messages: Sequence[dict[str, Any]],
        *,
        mode: str = "combine",
    ) -> dict[str, Any]:
        """Execute native WeChat UI forward (`Forward...` or `Select...` -> `Combine and Forward`)."""
        clean_src = (src_thread_id or "").strip()
        clean_dest = (dest_thread_id or "").strip()
        clean_mode = (mode or "combine").strip().lower()
        if not clean_src or not clean_dest:
            raise UIQueueError("bad_request", "src_thread_id and dest_thread_id are required")
        if clean_mode not in {"single", "combine"}:
            raise UIQueueError("bad_request", f"Unsupported forward mode: {mode!r}")

        norm_refs: list[tuple[str, str]] = []
        for entry in messages or ():
            if not isinstance(entry, dict):
                continue
            uid = str(entry.get("msg_uid") or "").strip()
            svr = str(entry.get("svr_id") or "").strip()
            if uid or svr:
                norm_refs.append((uid, svr))
        if not norm_refs:
            raise UIQueueError("bad_request", "messages must contain at least one msg_uid or svr_id")
        if clean_mode == "single" and len(norm_refs) != 1:
            raise UIQueueError("bad_request", "mode='single' requires exactly 1 message")
        if clean_mode == "combine" and not (2 <= len(norm_refs) <= self._NATIVE_FWD_MAX_COMBINE_ITEMS):
            raise UIQueueError(
                "bad_request",
                f"mode='combine' requires 2..{self._NATIVE_FWD_MAX_COMBINE_ITEMS} messages (got {len(norm_refs)})",
            )

        return await self._forward_native_locked(
            clean_src,
            clean_dest,
            norm_refs,
            mode=clean_mode,
        )

    def _inspect_forward_target_meta(
        self,
        src_thread_id: str,
        msg_uid: str,
        svr_id: str,
        *,
        max_offset: int,
    ) -> dict[str, Any] | None:
        inspect_fn = getattr(self._watcher, "inspect_target_message", None)
        if not callable(inspect_fn):
            return None
        kwargs: dict[str, Any] = {"msg_uid": msg_uid, "svr_id": svr_id}
        try:
            sig = inspect.signature(inspect_fn)
            if "max_offset" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs["max_offset"] = max_offset
        except (TypeError, ValueError):
            pass
        meta = inspect_fn(src_thread_id, **kwargs)
        return meta if isinstance(meta, dict) else None

    async def _cleanup_forward_ui_state(self) -> None:
        """Close any open context menu, forward contact picker modal, or multi-select mode cleanly."""
        with contextlib.suppress(Exception):
            root = await self._get_root()
            if root is None:
                return
            if is_context_menu_open(root):
                await self._dismiss_overlay_escape(
                    reason="cleanup_forward_context_menu",
                    allowed_contexts=frozenset({"context_menu"}),
                    root=root,
                )
                await self._settle(min(self._switch_settle_sec, 0.1))
                root = await self._get_root()
                if root is None:
                    return

            picker = inspect_forward_picker_dialog(root)
            if picker["dialog"] is not None:
                cancel_btn = picker["cancel_button"]
                if cancel_btn is not None and cancel_btn.has_bounds:
                    cx, cy = cancel_btn.center
                    await self._x11.click(cx, cy)
                elif cancel_btn is not None:
                    await self._click_node_or_coords(cancel_btn)
                else:
                    await self._dismiss_overlay_escape(
                        reason="cleanup_forward_picker",
                        allowed_contexts=frozenset({"modal_dialog"}),
                        root=root,
                    )
                await self._settle(min(self._switch_settle_sec, 0.15))
                root = await self._get_root()
                if root is None:
                    return

            toolbar = inspect_multiselect_toolbar(root)
            if toolbar["active"] and toolbar["cancel"] is not None:
                await self._click_node_or_coords(toolbar["cancel"])
                await self._settle(min(self._switch_settle_sec, 0.15))

    async def _pick_and_confirm_forward_recipient(
        self,
        dest_target: dict[str, Any],
        *,
        dest_thread_id: str,
    ) -> None:
        """Search, strictly verify, select, and click `Send` inside WeChat's `WeixinSend To` modal."""
        picker: dict[str, Any] = {"dialog": None}
        deadline = time.monotonic() + max(1.2, self._switch_settle_sec * 4.0)
        while True:
            root = await self._get_root()
            picker = inspect_forward_picker_dialog(root)
            if picker["dialog"] is not None and picker["search_input"] is not None:
                break
            if time.monotonic() >= deadline:
                raise UIQueueError(
                    "forward_ui_failed",
                    f"Forward contact picker modal did not appear for destination {dest_thread_id}",
                )
            await asyncio.sleep(0.05)

        expected_titles = [str(t).strip() for t in (dest_target.get("expected_titles") or []) if str(t).strip()]
        raw_terms = [str(t).strip() for t in (dest_target.get("search_terms") or []) if str(t).strip()]
        search_terms: list[str] = []
        for term in [*raw_terms, *expected_titles]:
            if term and term not in search_terms:
                search_terms.append(term)
        if not search_terms:
            raise UIQueueError("target_mismatch", f"No searchable title available for destination {dest_thread_id}")

        exp_member_count = dest_target.get("expected_member_count")
        req_member_count = bool(dest_target.get("is_unnamed_group"))
        matched_cand: AtspiNode | None = None
        matched_name = ""

        for term in search_terms[:3]:
            root = await self._get_root()
            picker = inspect_forward_picker_dialog(root)
            if picker["dialog"] is None or picker["search_input"] is None:
                raise UIQueueError("forward_ui_failed", "Forward contact picker closed unexpectedly")

            if picker["clear_button"] is not None:
                await self._click_node_or_coords(picker["clear_button"])
                await self._settle(min(self._switch_settle_sec, 0.08))
            await self._click_node_or_coords(picker["search_input"])
            await self._x11.hotkey("ctrl", "a")
            await self._x11.key_press("BackSpace")
            await self._set_clipboard_text(term)
            await self._x11.hotkey("ctrl", "v")
            await self._settle(max(self._switch_settle_sec, 0.12) if self._switch_settle_sec > 0 else 0.0)

            cand_deadline = time.monotonic() + (0.8 if self._switch_settle_sec > 0 else 0.05)
            while True:
                root = await self._get_root()
                picker = inspect_forward_picker_dialog(root)
                cands = [
                    c
                    for c in picker["candidates"]
                    if not is_non_contact_search_item(c.display_text, term)
                ]
                exact_hits = [
                    c
                    for c in cands
                    if titles_match(
                        c.display_text,
                        expected_titles,
                        expected_member_count=exp_member_count if isinstance(exp_member_count, int) else None,
                        require_member_count=req_member_count,
                    )
                ]
                if len(exact_hits) == 1:
                    matched_cand = exact_hits[0]
                    matched_name = matched_cand.display_text.strip()
                    break
                if len(exact_hits) > 1:
                    # Prefer strict case-insensitive equality over fuzzy group-count match
                    strict_hits = [
                        c
                        for c in exact_hits
                        if any(c.display_text.strip().lower() == exp.lower() for exp in expected_titles)
                    ]
                    if len(strict_hits) == 1:
                        matched_cand = strict_hits[0]
                        matched_name = matched_cand.display_text.strip()
                        break
                    raise UIQueueError(
                        "target_mismatch",
                        f"Ambiguous forward picker candidates ({len(exact_hits)}) for {dest_thread_id}",
                    )
                if time.monotonic() >= cand_deadline:
                    break
                await asyncio.sleep(0.05)
            if matched_cand is not None:
                break

        if matched_cand is None:
            raise UIQueueError(
                "target_mismatch",
                f"Forward picker could not safely match destination {dest_thread_id} ({expected_titles[:2]})",
            )

        # Click candidate check box and verify BOTH candidate `checked` AND `Send` button `enabled`.
        verified = False
        for _attempt in range(2):
            await self._click_node_or_coords(matched_cand)
            await self._settle(min(self._switch_settle_sec, 0.12))
            root = await self._get_root()
            picker = inspect_forward_picker_dialog(root)
            if picker["dialog"] is None:
                raise UIQueueError("forward_ui_failed", "Forward picker disappeared before Send confirmation")
            cand_checked = any(
                c.display_text.strip() == matched_name and is_node_checked(c)
                for c in picker["candidates"]
            )
            if cand_checked and picker["send_enabled"] and picker["send_button"] is not None:
                verified = True
                break
            # Rebind candidate node for retry if still unchecked
            for c in picker["candidates"]:
                if c.display_text.strip() == matched_name:
                    matched_cand = c
                    break

        send_btn = picker["send_button"]
        if not verified or send_btn is None:
            raise UIQueueError(
                "target_mismatch",
                f"Forward picker failed post-selection verification for {dest_thread_id}",
            )

        # Qt6 WeChat 4.1.13 `Send` buttons expose `actions=(SetFocus)` only; click via X11 coords
        # directly and confirm the picker dialog closes (retrying once if still open).
        picker_closed = False
        for _send_try in range(2):
            if send_btn.has_bounds:
                cx, cy = send_btn.center
                await self._x11.click(cx, cy)
            else:
                await self._click_node_or_coords(send_btn)

            close_deadline = time.monotonic() + (0.6 if self._switch_settle_sec > 0 else 0.05)
            while True:
                root = await self._get_root()
                after_picker = inspect_forward_picker_dialog(root)
                if after_picker["dialog"] is None:
                    picker_closed = True
                    break
                if after_picker["send_button"] is not None:
                    send_btn = after_picker["send_button"]
                if time.monotonic() >= close_deadline:
                    break
                await asyncio.sleep(0.05)
            if picker_closed:
                break

        if not picker_closed:
            raise UIQueueError(
                "forward_ui_failed",
                f"Forward picker did not close after clicking Send for {dest_thread_id}",
            )

    @serialized_ui_op(urgent=True)
    async def _forward_native_locked(
        self,
        src_thread_id: str,
        dest_thread_id: str,
        refs: list[tuple[str, str]],
        *,
        mode: str,
    ) -> dict[str, Any]:
        src_target = self._watcher.resolve_contact_target(src_thread_id)
        if src_target is None:
            raise UIQueueError("target_not_found", f"Unknown source chat: {src_thread_id}")
        dest_target = self._watcher.resolve_contact_target(dest_thread_id)
        if dest_target is None:
            raise UIQueueError("target_not_found", f"Unknown destination chat: {dest_thread_id}")

        max_offset = self._NATIVE_FWD_MAX_COMBINE_OFFSET if mode == "combine" else self._NATIVE_FWD_MAX_SINGLE_OFFSET
        by_local_id: dict[int, dict[str, Any]] = {}
        for uid, svr in refs:
            meta = self._inspect_forward_target_meta(src_thread_id, uid, svr, max_offset=max_offset + 5)
            if meta is None:
                raise UIQueueError("not_found", f"Source message not found in {src_thread_id}: {uid or svr}")
            mtype = str(meta.get("msg_type") or "").strip().lower()
            if mtype in self._NATIVE_FWD_UNFORWARDABLE_TYPES:
                raise UIQueueError(
                    "not_eligible",
                    f"Message type {mtype!r} cannot be natively forwarded via WeChat UI",
                )
            if int(meta.get("total_offset") or 0) > max_offset:
                raise UIQueueError(
                    "forward_out_of_view",
                    f"Source message local_id={meta.get('local_id')} offset={meta.get('total_offset')} exceeds {max_offset}",
                )
            by_local_id[int(meta["local_id"])] = meta

        targets = [by_local_id[lid] for lid in sorted(by_local_id)]
        if mode == "combine" and len(targets) < 2:
            raise UIQueueError("bad_request", "Combine forward requires at least 2 distinct source messages")

        before_dest_local_id = int(self._watcher.get_max_local_id(dest_thread_id))
        try:
            root = await self._ensure_active_chat(src_target, include_messages=True)
        except UIQueueError as exc:
            if exc.code == "target_mismatch":
                raise UIQueueError(
                    "forward_out_of_view",
                    f"Could not open source chat {src_thread_id} for native forward: {exc.message}",
                ) from exc
            raise
        src_is_group = bool(src_target.get("is_group")) or src_thread_id.endswith(("@chatroom", "@im.chatroom"))
        self_nick = str(getattr(self._watcher, "self_nickname", "") or "").strip()
        window_messages: list[dict[str, Any]] | None = None
        list_win_fn = getattr(self._watcher, "list_recent_messages_window", None)
        if callable(list_win_fn) and targets:
            with contextlib.suppress(Exception):
                win_res = list_win_fn(
                    src_thread_id,
                    min_local_id=int(targets[0]["local_id"]),
                    context_before=4,
                    limit=max(80, max_offset + 25),
                )
                if isinstance(win_res, list) and win_res:
                    window_messages = win_res

        sent_ok = False
        try:
            # 1. Locate an anchor message bubble in the source chat.
            # Prefer directly matching any currently visible target row (works reliably for text,
            # stickers, and media regardless of bottom-anchored `total_offset`). For `mode='combine'`,
            # if all targets are scrolled above the current viewport, bootstrap multi-select mode from
            # the bottom-most visible message row and immediately uncheck it after entering multi-select.
            anchor = targets[-1]
            anchor_hint = str(anchor.get("text") or anchor.get("channels_title") or anchor.get("filename") or "").strip()
            coords: tuple[int, int] | None = None
            anchor_row: AtspiNode | None = None
            anchor_is_outbound = bool(anchor.get("is_outbound"))
            bootstrap_non_target_anchor = False
            viewport = detect_messages_viewport_bounds(root)

            visible_rows = list_chat_message_rows(root)
            direct_hit = find_visible_chat_row_for_targets(
                visible_rows,
                targets,
                self_nickname=self_nick,
                window_messages=window_messages,
            )
            if direct_hit is not None:
                anchor_row, matched_tgt = direct_hit
                anchor_is_outbound = bool(matched_tgt.get("is_outbound"))
                coords = compute_row_bubble_anchor(
                    anchor_row.bounds,
                    is_outbound=anchor_is_outbound,
                    is_group=src_is_group,
                    pane_bounds=viewport,
                )

            if coords is None:
                _bubble, coords, _kind, viewport = await self._locate_chat_bubble_with_diag(
                    root,
                    is_outbound=bool(anchor.get("is_outbound")),
                    side_offset=int(anchor.get("side_offset") or 0),
                    total_offset=int(anchor.get("total_offset") or 0),
                    hint_text=anchor_hint,
                    msg_type=str(anchor.get("msg_type") or ""),
                    is_group=src_is_group,
                )

            if coords is None and mode == "combine" and visible_rows:
                anchor_row = visible_rows[-1]
                bootstrap_non_target_anchor = True
                row_lbl_l = (anchor_row.display_text or anchor_row.name).strip().lower()
                anchor_is_outbound = bool(self_nick and row_lbl_l.startswith(self_nick.lower()))
                coords = compute_row_bubble_anchor(
                    anchor_row.bounds,
                    is_outbound=anchor_is_outbound,
                    is_group=src_is_group,
                    pane_bounds=viewport,
                )

            if coords is None:
                for scroll_try in range(6):
                    vp_cx = (viewport[0] + viewport[2]) // 2
                    vp_cy = (viewport[1] + viewport[3]) // 2
                    await self._x11.click(vp_cx, vp_cy, button=4, clicks=5)
                    await self._settle(min(self._switch_settle_sec, 0.15))
                    root = await self._require_root()
                    viewport = detect_messages_viewport_bounds(root)
                    scrolled_rows = list_chat_message_rows(root)
                    hit = find_visible_chat_row_for_targets(
                        scrolled_rows,
                        targets,
                        self_nickname=self_nick,
                        at_bottom=False,
                        window_messages=window_messages,
                    )
                    if hit is not None:
                        anchor_row, matched_tgt = hit
                        anchor_is_outbound = bool(matched_tgt.get("is_outbound"))
                        coords = compute_row_bubble_anchor(
                            anchor_row.bounds,
                            is_outbound=anchor_is_outbound,
                            is_group=src_is_group,
                            pane_bounds=viewport,
                        )
                        break
                    if scroll_try >= 5:
                        break

            if coords is None:
                raise UIQueueError("forward_out_of_view", f"Could not locate anchor message in {src_thread_id}")

            # 2. Right-click anchor -> open context menu (for row-based anchors, retry opposite horizontal side once)
            click_candidates: list[tuple[int, int]] = [coords]
            if anchor_row is not None and anchor_row.has_bounds:
                alt_pt = compute_row_bubble_anchor(
                    anchor_row.bounds,
                    is_outbound=not anchor_is_outbound,
                    is_group=src_is_group,
                    pane_bounds=viewport,
                )
                if alt_pt != coords:
                    click_candidates.append(alt_pt)

            want_labels = self._NATIVE_FWD_MENU_SINGLE_LABELS if mode == "single" else self._NATIVE_FWD_MENU_SELECT_LABELS
            menu_item: AtspiNode | None = None
            for cand_idx, cand_pt in enumerate(click_candidates):
                await self._x11.click(cand_pt[0], cand_pt[1], button=3)
                await self._settle(max(self._switch_settle_sec, 0.08) if self._switch_settle_sec > 0 else 0.0)
                menu_root = await self._require_root()
                menu_item = find_context_menu_item(menu_root, want_labels)
                if menu_item is not None:
                    break
                if cand_idx + 1 < len(click_candidates) and is_context_menu_open(menu_root):
                    await self._dismiss_overlay_escape(
                        reason="retry_forward_context_menu",
                        allowed_contexts=frozenset({"context_menu"}),
                        root=menu_root,
                    )
                    await self._settle(min(self._switch_settle_sec, 0.08))

            if mode == "single":
                if menu_item is None:
                    raise UIQueueError("forward_ui_failed", "Context menu does not contain 'Forward...' / '转发'")
                if not await self._click_node_or_coords(menu_item):
                    raise UIQueueError("forward_ui_failed", "Failed clicking context menu 'Forward...'")
                await self._settle(min(self._switch_settle_sec, 0.15))
            else:
                if menu_item is None:
                    raise UIQueueError("forward_ui_failed", "Context menu does not contain 'Select...' / '多选'")
                if not await self._click_node_or_coords(menu_item):
                    raise UIQueueError("forward_ui_failed", "Failed clicking context menu 'Select...'")
                await self._settle(min(self._switch_settle_sec, 0.15))

                ms_root = await self._require_root()
                toolbar = inspect_multiselect_toolbar(ms_root)
                if not toolbar["active"] or toolbar["combine"] is None:
                    raise UIQueueError("forward_ui_failed", "Multi-select toolbar did not activate")

                # If we entered multi-select by right-clicking a non-target bottom bootstrap row,
                # uncheck that pre-selected row immediately before scanning for the real targets.
                if bootstrap_non_target_anchor:
                    pre_rows = list_multiselect_message_checkboxes(ms_root)
                    for pre_node in pre_rows:
                        if not is_node_checked(pre_node):
                            continue
                        un_pt = (min(pre_node.right - 10, pre_node.x + 24), pre_node.center[1])
                        await self._x11.click(un_pt[0], un_pt[1], button=1)
                        await self._settle(min(self._switch_settle_sec, 0.08))

                # 3. Check all requested target messages (scrolling upward if older rows are above viewport)
                target_lids = {int(t["local_id"]) for t in targets}
                text_target_lids = {
                    int(t["local_id"])
                    for t in targets
                    if any(
                        str(t.get(k) or "").strip() not in {"", "[图片]", "[动画表情]", "[视频]", "[文件]", "[语音]", "[链接]", "[聊天记录]"}
                        for k in ("text", "channels_title", "filename")
                    )
                }
                min_target_offset = min(int(t.get("total_offset") or 0) for t in targets)
                checked_lids: set[int] = set()
                last_sig: tuple[str, str, int] | None = None
                stagnant_scrolls = 0

                for pass_idx in range(14):
                    ms_root = await self._require_root()
                    rows = list_multiselect_message_checkboxes(ms_root)
                    if not rows:
                        raise UIQueueError("forward_ui_failed", "No multi-select message checkboxes visible")

                    matched = match_multiselect_checkboxes(
                        rows,
                        targets,
                        self_nickname=self_nick,
                        checked_lids=checked_lids,
                        window_messages=window_messages,
                    )
                    # On the initial bottom viewport (pass 0), if every target is scrolled strictly above
                    # the visible bottom rows (`min_target_offset >= len(rows)`) and no distinctive text
                    # target is visible here, skip generic media-only matches so newer stickers/images
                    # at the bottom are not mistaken for older scrolled-out targets.
                    if (
                        pass_idx == 0
                        and min_target_offset >= len(rows)
                        and not (set(matched.keys()) & text_target_lids)
                    ):
                        matched = {}
                    for lid, row_node in matched.items():
                        if is_node_checked(row_node):
                            checked_lids.add(lid)

                    unchecked_here = [
                        (lid, row_node)
                        for lid, row_node in matched.items()
                        if lid not in checked_lids
                    ]
                    for lid, row_node in unchecked_here:
                        # Click left checkbox area inside row
                        click_pt = (min(row_node.right - 10, row_node.x + 24), row_node.center[1])

                        row_verified = False
                        for _chk_try in range(2):
                            await self._x11.click(click_pt[0], click_pt[1], button=1)
                            await self._settle(min(self._switch_settle_sec, 0.08))
                            verify_root = await self._require_root()
                            verify_rows = list_multiselect_message_checkboxes(verify_root)
                            verify_matched = match_multiselect_checkboxes(
                                verify_rows,
                                targets,
                                self_nickname=self_nick,
                                checked_lids=checked_lids | {lid},
                                window_messages=window_messages,
                            )
                            v_node = verify_matched.get(lid)
                            if v_node is not None and is_node_checked(v_node):
                                checked_lids.add(lid)
                                row_verified = True
                                break
                        if not row_verified:
                            raise UIQueueError(
                                "forward_ui_failed",
                                f"Failed verifying checked state for message local_id={lid}",
                            )

                    if checked_lids >= target_lids:
                        break

                    sig = (rows[0].name, rows[-1].name, len(rows))
                    if sig == last_sig:
                        stagnant_scrolls += 1
                        if stagnant_scrolls >= 2:
                            break
                    else:
                        last_sig = sig
                        stagnant_scrolls = 0

                    vp = detect_messages_viewport_bounds(ms_root)
                    await self._x11.click((vp[0] + vp[2]) // 2, (vp[1] + vp[3]) // 2, button=4, clicks=4)
                    await self._settle(min(self._switch_settle_sec, 0.15))

                if checked_lids < target_lids:
                    missing = sorted(target_lids - checked_lids)
                    raise UIQueueError(
                        "forward_out_of_view",
                        f"Could not select all messages for Combine and Forward (missing local_ids={missing})",
                    )

                ms_root = await self._require_root()
                toolbar = inspect_multiselect_toolbar(ms_root)
                if not toolbar["active"] or toolbar["combine"] is None:
                    raise UIQueueError("forward_ui_failed", "Combine and Forward button disappeared")
                if not await self._click_node_or_coords(toolbar["combine"]):
                    raise UIQueueError("forward_ui_failed", "Failed clicking Combine and Forward")
                await self._settle(min(self._switch_settle_sec, 0.15))

            # 4. Select & verify destination inside `WeixinSend To` modal and click Send
            await self._pick_and_confirm_forward_recipient(dest_target, dest_thread_id=dest_thread_id)
            sent_ok = True
        finally:
            if not sent_ok:
                await self._cleanup_forward_ui_state()

        confirmed = await self._watcher.wait_for_outbound_message(
            dest_thread_id,
            before_dest_local_id,
            timeout=self._db_confirm_timeout,
        )
        if confirmed is None:
            await self._cleanup_forward_ui_state()
            raise UIQueueError(
                "db_confirm_timeout",
                f"Timed out waiting for native forward DB confirmation on {dest_thread_id}",
            )

        out_lid = int(confirmed["local_id"])
        out_svr = str(confirmed["svr_id"])
        out_uid = str(confirmed.get("msg_uid") or f"{dest_thread_id}:{out_lid}")
        return {
            "ok": True,
            "native": True,
            "mode": mode,
            "src_thread_id": src_thread_id,
            "thread_id": dest_thread_id,
            "local_id": out_lid,
            "svr_id": out_svr,
            "msg_uid": out_uid,
            "forwarded_count": len(targets),
        }


__all__ = [
    "ERROR_STATUS_MAP",
    "MAX_BATCH_MEDIA_FILES",
    "MAX_FILES_PER_PASTE",
    "UIQueue",
    "UIQueueError",
    "_crop_png_region",
    "_is_static_image_to_png",
    "serialized_ui_op",
]
