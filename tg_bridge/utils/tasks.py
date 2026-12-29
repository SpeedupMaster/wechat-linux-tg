"""Supervised background asyncio task lifecycle manager."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from typing import Any

log = logging.getLogger(__name__)


class TaskSupervisor:
    """Tracks fire-and-forget asyncio tasks, logs uncaught errors, and supports clean shutdown/drain."""

    def __init__(self, *, name: str = "tg-bridge") -> None:
        self.name = name
        self.tasks: set[asyncio.Task[Any]] = set()

    def create_task(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        name: str | None = None,
    ) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self.track(task)
        return task

    def track(self, task: asyncio.Task[Any]) -> asyncio.Task[Any]:
        self.tasks.add(task)
        task.add_done_callback(self._on_done)
        return task

    def _on_done(self, task: asyncio.Task[Any]) -> None:
        self.tasks.discard(task)
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            log.error(
                "Supervised task %r failed with unhandled exception: %s",
                task.get_name(),
                exc,
                exc_info=(type(exc), exc, exc.__traceback__),
            )

    async def drain(self, *, timeout: float | None = None) -> None:
        """Await all currently tracked tasks (useful in tests and graceful shutdowns)."""
        while self.tasks:
            batch = list(self.tasks)
            if timeout is not None:
                await asyncio.wait_for(asyncio.gather(*batch, return_exceptions=True), timeout=timeout)
            else:
                await asyncio.gather(*batch, return_exceptions=True)

    async def cancel_all(self) -> None:
        """Cancel and await all tracked tasks."""
        batch = list(self.tasks)
        for task in batch:
            task.cancel()
        for task in batch:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self.tasks.clear()
