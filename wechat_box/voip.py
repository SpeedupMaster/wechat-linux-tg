"""Read-only 1-on-1 incoming WeChat call monitor (AT-SPI2 polling -> SSE notifications).

Zero-injection & notification-only invariants:
- Never captures or injects call audio/video, never uses ffmpeg/v4l2/SHM/WebSocket,
  and never clicks WeChat call buttons.
- Only watches WeChat's AT-SPI2 window tree for 1-on-1 incoming call banners/windows
  (`ringing_in`) and emits `call.offered` / `call.updated` / `call.ended` SSE events so
  Telegram can notify the user to answer on their official WeChat mobile client and
  update the call card once ringing finishes.
- Strictly ignores group/conference calls.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from wechat_box.atspi_tree import (
    AtspiBackend,
    VoipWindowSnapshot,
    async_get_voip_window_root,
    inspect_voip_window,
)

logger = logging.getLogger(__name__)


@dataclass
class IncomingCall:
    """Live state for a single ringing 1-on-1 incoming WeChat call."""

    call_id: str
    thread_id: str
    peer_name: str
    media: str = "voice"  # voice | video
    state: str = "ringing_in"
    started_at: float = field(default_factory=time.monotonic)
    idle_misses: int = 0
    revision: int = 1

    def to_event_payload(self, *, state: str | None = None, reason: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "call_id": self.call_id,
            "thread_id": self.thread_id,
            "peer_name": self.peer_name,
            "media": self.media,
            "direction": "inbound",
            "state": state or self.state,
            "revision": self.revision,
        }
        if reason:
            payload["reason"] = reason
        return payload


class VoipManager:
    """Lightweight read-only monitor for 1-on-1 incoming WeChat voice/video calls."""

    def __init__(
        self,
        *,
        atspi: AtspiBackend,
        watcher: Any,
        supervisor: Any | None = None,
        poll_interval: float = 0.4,
        idle_miss_threshold: int = 2,
        online: bool = True,
        visible_windows_fn: Any | None = None,
    ) -> None:
        self._atspi = atspi
        self._watcher = watcher
        self._supervisor = supervisor
        self._poll_interval = max(0.05, float(poll_interval))
        self._idle_miss_threshold = max(1, int(idle_miss_threshold))
        self._online = bool(online)
        self._visible_windows_fn = visible_windows_fn
        self._last_single_main_window = False
        self._current: IncomingCall | None = None
        self._op_lock = asyncio.Lock()
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._poll_task: asyncio.Task[None] | None = None

    def set_online(self, online: bool) -> None:
        prev = self._online
        self._online = bool(online)
        if not prev and self._online:
            self._wake_event.set()

    @property
    def current_call(self) -> IncomingCall | None:
        return self._current

    @property
    def has_active_call(self) -> bool:
        return self._current is not None

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        emit_fn = getattr(self._watcher, "emit_event", None)
        if callable(emit_fn):
            emit_fn(event_type, payload)

    def _resolve_peer_thread_id(self, peer_name: str) -> tuple[str, bool]:
        """Resolve `(thread_id, is_group_only)` for a display name shown in WeChat's incoming call window."""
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

    def _finish_call(self, reason: str) -> dict[str, Any] | None:
        call = self._current
        if call is None:
            return None
        self._current = None
        call.revision += 1
        payload = call.to_event_payload(state="ended", reason=reason)
        self._emit("call.ended", payload)
        logger.info(
            "Inbound 1v1 call ringing ended: call_id=%s thread=%s peer=%s reason=%s",
            call.call_id,
            call.thread_id or "<unknown>",
            call.peer_name or "<unknown>",
            reason,
        )
        return payload

    async def poll_once(self) -> None:
        """Inspect the AT-SPI2 tree once and emit incoming 1-on-1 call notification events."""
        async with self._op_lock:
            running = (
                bool(getattr(self._supervisor, "is_wechat_running", True))
                if self._supervisor is not None
                else True
            )
            if not running:
                if self._current is not None:
                    self._finish_call("wechat_offline")
                return

            if not self._online:
                self._last_single_main_window = False
                if self._current is not None:
                    self._finish_call("wechat_logged_out")
                return

            if self._current is None and callable(self._visible_windows_fn):
                try:
                    vis = await asyncio.to_thread(self._visible_windows_fn)
                except Exception:
                    vis = None
                if vis is not None:
                    _pids, titles = vis
                    if len(titles) == 0 or (
                        len(titles) == 1 and (titles[0] or "").strip().lower() in {"微信", "wechat", "weixin"}
                    ):
                        self._last_single_main_window = True
                        return
                self._last_single_main_window = False
            else:
                self._last_single_main_window = False

            root = await async_get_voip_window_root(self._atspi)
            snap: VoipWindowSnapshot = inspect_voip_window(root)

            if snap.state != "ringing_in" or snap.is_group_call:
                if self._current is None:
                    return
                self._current.idle_misses += 1
                if self._current.idle_misses >= self._idle_miss_threshold:
                    self._finish_call("ringing_ended")
                return

            if self._current is None:
                thread_id, is_group_only = self._resolve_peer_thread_id(snap.peer_name)
                if is_group_only:
                    return
                call = IncomingCall(
                    call_id=f"wxcall_{secrets.token_hex(6)}",
                    thread_id=thread_id,
                    peer_name=snap.peer_name or thread_id or "微信好友",
                    media=snap.media,
                )
                self._current = call
                payload = call.to_event_payload()
                self._emit("call.offered", payload)
                logger.info(
                    "Inbound 1v1 call offered: call_id=%s thread=%s peer=%s media=%s",
                    call.call_id,
                    call.thread_id or "<unmatched>",
                    call.peer_name,
                    call.media,
                )
                return

            # Update existing ringing call if peer_name/thread_id/media resolved on a subsequent frame
            call = self._current
            call.idle_misses = 0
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
                    self._finish_call("group_ignored")
                    return
                if resolved_tid:
                    call.thread_id = resolved_tid
                    changed = True
            if snap.media in ("voice", "video") and snap.media != call.media:
                call.media = snap.media
                changed = True

            if changed:
                call.revision += 1
                self._emit("call.updated", call.to_event_payload())

    def _next_poll_interval(self) -> float:
        if not self._online:
            return max(self._poll_interval, 1.5)
        if self._current is not None and self._current.idle_misses > 0:
            return min(self._poll_interval, 0.18)
        if self._current is None and self._last_single_main_window:
            return max(self._poll_interval, 1.0)
        return self._poll_interval

    async def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Incoming call poll iteration failed")
            stop_wait = asyncio.create_task(self._stop_event.wait())
            wake_wait = asyncio.create_task(self._wake_event.wait())
            try:
                await asyncio.wait(
                    {stop_wait, wake_wait},
                    timeout=self._next_poll_interval(),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (stop_wait, wake_wait):
                    if not t.done():
                        t.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await t

    async def start(self) -> None:
        self._stop_event.clear()
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll_loop(), name="call-monitor")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._poll_task is not None:
            self._poll_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._poll_task
            self._poll_task = None
        self._current = None


__all__ = [
    "IncomingCall",
    "VoipManager",
]
