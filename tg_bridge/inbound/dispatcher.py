"""Per-thread ordered concurrent SSE event dispatcher with priority lane & poison-pill guard."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING, Any

from ..formatting import escape_html
from ..utils.tg_helpers import is_topic_deleted_error, is_transient_error
from .watermark import CursorWatermark

if TYPE_CHECKING:
    from ..core import BridgeCore

log = logging.getLogger(__name__)

PRIORITY_EVENT_PREFIXES = ("call.", "auth.")


class SSEDispatcher:
    """Dispatches SSE events concurrently across threads while keeping strict per-thread FIFO.

    - `call.*` and `auth.*` events run on an immediate priority lane bypassing the global semaphore
      and per-thread queues so slow downloads or group creation sleeps never block VoIP call rings.
    - Regular events are routed to per-`thread_id` FIFO queues sharing a global concurrency cap
      (`asyncio.Semaphore(max_concurrency)`).
    - Persisted `wechatd_cursor` advances ONLY contiguously via `CursorWatermark` once events finish
      (or buffered albums flush/persist to `tg_outbox`).
    - Non-transient handler errors trigger a poison-pill guard (degraded fallback notice + dead-letter
      log + watermark completion) so one malformed payload can NEVER permanently wedge SSE.
    """

    def __init__(self, core: BridgeCore, *, max_concurrency: int = 4) -> None:
        self.core = core
        self.max_concurrency = max(1, int(max_concurrency))
        self.watermark = CursorWatermark(core.store.get_wechatd_cursor())
        self._sem = asyncio.Semaphore(self.max_concurrency)
        self._queues: dict[str, asyncio.Queue[dict[str, Any]]] = {}
        self._workers: dict[str, asyncio.Task[Any]] = {}
        self._priority_tasks: set[asyncio.Task[Any]] = set()
        self._deferred_ids: set[int] = set()

    def sync_cursor_from_store(self) -> int:
        cur = self.core.store.get_wechatd_cursor()
        self.watermark.reset(cur)
        return cur

    def defer_event(self, ev_id: int | None) -> None:
        """Mark `ev_id` as deferred (e.g. buffered in an incoming album) until explicitly completed."""
        if isinstance(ev_id, int) and ev_id > 0:
            self._deferred_ids.add(ev_id)

    def complete_deferred_events(self, ev_ids: list[int]) -> None:
        """Complete deferred album event IDs and persist contiguous cursor advancement."""
        valid = [eid for eid in ev_ids if isinstance(eid, int) and eid > 0]
        for eid in valid:
            self._deferred_ids.discard(eid)
        if not valid:
            return
        new_cursor = self.watermark.complete_many(valid)
        if new_cursor is not None:
            self.core.store.set_wechatd_cursor(new_cursor)

    def _complete_if_not_deferred(self, ev_id: int | None) -> None:
        if not isinstance(ev_id, int) or ev_id <= 0:
            return
        if ev_id in self._deferred_ids:
            return
        new_cursor = self.watermark.complete(ev_id)
        if new_cursor is not None:
            self.core.store.set_wechatd_cursor(new_cursor)

    @staticmethod
    def _priority_lane_key(ev_type: str) -> str | None:
        for prefix in PRIORITY_EVENT_PREFIXES:
            if ev_type.startswith(prefix):
                return f"prio:{prefix.rstrip('.')}"
        return None

    @staticmethod
    def _lane_key(event: dict[str, Any]) -> str:
        ev_type = str(event.get("type") or "")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        tid = str(data.get("thread_id") or "").strip()
        if tid:
            return f"thread:{tid}"
        mid = str(data.get("momentId") or data.get("moment_id") or "").strip()
        if mid:
            return f"moment:{mid}"
        return f"global:{ev_type or 'default'}"

    def has_queued_events_for_thread(self, thread_id: str) -> bool:
        """Return True if `thread:<thread_id>` currently has additional events waiting in its FIFO queue."""
        clean = (thread_id or "").strip()
        if not clean:
            return False
        q = self._queues.get(f"thread:{clean}")
        return bool(q is not None and not q.empty())

    async def submit(self, event: dict[str, Any]) -> None:
        """Register `event` in the watermark and schedule it onto the priority FIFO or per-thread lane."""
        event.setdefault("_submitted_mono", time.monotonic())
        ev_id = event.get("id")
        if isinstance(ev_id, int):
            self.watermark.register(ev_id)

        ev_type = str(event.get("type") or "")
        prio_lane = self._priority_lane_key(ev_type)
        use_sem = prio_lane is None
        lane = prio_lane if prio_lane is not None else self._lane_key(event)

        q = self._queues.get(lane)
        if q is None:
            q = asyncio.Queue()
            self._queues[lane] = q
        q.put_nowait(event)

        worker = self._workers.get(lane)
        if worker is None or worker.done():
            w = asyncio.create_task(
                self._lane_worker(lane, use_semaphore=use_sem),
                name=f"sse-lane-{lane[:48]}",
            )
            self._workers[lane] = w

    async def _lane_worker(self, lane: str, *, use_semaphore: bool = True) -> None:
        try:
            while True:
                q = self._queues.get(lane)
                if q is None or q.empty():
                    break
                ev = q.get_nowait()
                try:
                    await self._run_single(ev, use_semaphore=use_semaphore)
                finally:
                    q.task_done()
        except asyncio.CancelledError:
            raise
        finally:
            q = self._queues.get(lane)
            if q is not None and q.empty():
                self._queues.pop(lane, None)
                if self._workers.get(lane) is asyncio.current_task():
                    self._workers.pop(lane, None)
            elif q is not None and not q.empty() and not self.core._stop_event.is_set():
                # Guard against tiny race where an item arrived right before worker exited
                w = asyncio.create_task(
                    self._lane_worker(lane, use_semaphore=use_semaphore),
                    name=f"sse-lane-{lane[:48]}",
                )
                self._workers[lane] = w

    async def _run_single(self, event: dict[str, Any], *, use_semaphore: bool) -> None:
        ev_id = event.get("id") if isinstance(event.get("id"), int) else None
        allow_complete = True
        try:
            if use_semaphore:
                async with self._sem:
                    await self.core.handle_event(event)
            else:
                await self.core.handle_event(event)
        except asyncio.CancelledError:
            allow_complete = False
            raise
        except Exception as exc:
            if is_transient_error(exc) or is_topic_deleted_error(exc):
                try:
                    ev_type = str(event.get("type") or "message.created")
                    data = event.get("data") if isinstance(event.get("data"), dict) else {}
                    thread_id = str(data.get("thread_id") or data.get("momentId") or ev_type or "default")
                    msg_uid = str(data.get("msg_uid") or data.get("svr_id") or data.get("id") or "")
                    dedupe = f"{ev_type}:{thread_id}:{msg_uid}" if msg_uid else ""
                    flood_secs = getattr(exc, "seconds", None)
                    delay = float(flood_secs) if isinstance(flood_secs, (int, float)) and flood_secs > 0 else 5.0
                    self.core.store.enqueue_outbox(
                        session_key=thread_id,
                        kind=ev_type,
                        payload=event,
                        dedupe_key=dedupe,
                        next_retry_at=time.time() + max(1.0, delay),
                        last_error=str(exc),
                        max_items=self.core.config.outbox_max_items,
                    )
                    log.warning("Event %s raised retryable error; enqueued into tg_outbox: %s", ev_id, exc)
                except Exception:
                    allow_complete = False
                    raise
            else:
                await self._handle_poison_pill(event, exc)
        finally:
            if allow_complete:
                self._complete_if_not_deferred(ev_id)

    async def _handle_poison_pill(self, event: dict[str, Any], exc: BaseException) -> None:
        """Dead-letter guard: log error and attempt plain-text degraded fallback notice without wedging SSE."""
        ev_id = event.get("id")
        ev_type = str(event.get("type") or "unknown")
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        thread_id = str(data.get("thread_id") or "").strip()
        msg_uid = str(data.get("msg_uid") or data.get("svr_id") or "").strip()

        log.error(
            "Poison-pill SSE event quarantined (id=%s, type=%s, thread=%s, msg_uid=%s): %s",
            ev_id,
            ev_type,
            thread_id,
            msg_uid,
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )

        if not thread_id or ev_type != "message.created":
            return
        with contextlib.suppress(Exception):
            target = self.core.resolve_existing_target(
                thread_id,
                is_official_account=self.core.is_official_account_thread(thread_id, data),
            )
            if target is None and self.core.store.owner is not None:
                target = (int(self.core.store.owner), 0)
            if target is None:
                return
            tg_chat, tg_topic = target
            sender = str(data.get("sender_name") or "").strip()
            msg_type = str(data.get("msg_type") or "message").strip()
            snippet = str(data.get("text") or "").strip()[:300]
            lines = [f"⚠️ [消息投递降级: {escape_html(msg_type)}]"]
            if sender:
                lines[0] = f"⚠️ <b>{escape_html(sender)}</b> [消息投递降级: {escape_html(msg_type)}]"
            if snippet:
                lines.append(escape_html(snippet))
            kw: dict[str, Any] = {"parse_mode": "html", "silent": True}
            if tg_topic > 0:
                kw["reply_to"] = tg_topic
            await self.core.bot.send_message(tg_chat, "\n".join(lines), **kw)

    async def drain(self) -> None:
        """Wait for all currently queued/running lane workers and priority tasks to complete."""
        while self._workers or self._priority_tasks:
            tasks = list(self._workers.values()) + list(self._priority_tasks)
            if not tasks:
                break
            await asyncio.gather(*tasks, return_exceptions=True)

    async def cancel_all(self) -> None:
        tasks = list(self._workers.values()) + list(self._priority_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._workers.clear()
        self._priority_tasks.clear()
        self._queues.clear()
        self._deferred_ids.clear()
