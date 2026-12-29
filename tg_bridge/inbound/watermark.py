"""Contiguous SSE cursor watermark tracker for concurrent per-thread dispatch & buffered albums."""
from __future__ import annotations

from collections import OrderedDict


class CursorWatermark:
    """Tracks in-flight and deferred event IDs so persisted cursor advances only contiguously."""

    def __init__(self, initial_cursor: int = 0) -> None:
        self._committed: int = max(0, int(initial_cursor))
        # Ascending ev_id -> completed (True once finished / persisted to outbox)
        self._pending: OrderedDict[int, bool] = OrderedDict()

    @property
    def committed(self) -> int:
        return self._committed

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def reset(self, cursor: int) -> None:
        self._committed = max(0, int(cursor))
        self._pending.clear()

    def register(self, ev_id: int | None) -> None:
        """Register an incoming SSE event ID before dispatch."""
        if not isinstance(ev_id, int) or ev_id <= self._committed:
            return
        if ev_id not in self._pending:
            self._pending[ev_id] = False
            # Keep insertion order strictly ascending even if an out-of-order ID ever appeared
            if len(self._pending) > 1:
                keys = list(self._pending.keys())
                if keys[-2] > ev_id:
                    reordered = OrderedDict(sorted(self._pending.items(), key=lambda kv: kv[0]))
                    self._pending = reordered

    def complete(self, ev_id: int | None) -> int | None:
        """Mark `ev_id` finished. Returns the new contiguous cursor if advanced, else `None`."""
        if not isinstance(ev_id, int) or ev_id <= self._committed:
            return None
        if ev_id not in self._pending:
            self.register(ev_id)
        self._pending[ev_id] = True
        return self._advance()

    def complete_many(self, ev_ids: list[int]) -> int | None:
        """Mark multiple event IDs complete (e.g. flushed album) and return new cursor if advanced."""
        for eid in ev_ids:
            if isinstance(eid, int) and eid > self._committed:
                if eid not in self._pending:
                    self.register(eid)
                self._pending[eid] = True
        return self._advance()

    def _advance(self) -> int | None:
        advanced: int | None = None
        while self._pending:
            first_id, is_done = next(iter(self._pending.items()))
            if not is_done:
                break
            self._pending.popitem(last=False)
            self._committed = first_id
            advanced = first_id
        return advanced
