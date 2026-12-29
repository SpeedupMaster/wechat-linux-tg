"""Bounded LRU cache supporting max item count, optional max total bytes, and optional TTL eviction."""
from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, MutableMapping
from typing import Any

_MISSING = object()


class BoundedLRUCache[K, V](MutableMapping[K, V]):
    """Dict-compatible LRU cache with count, byte-budget, and monotonic TTL eviction."""

    def __init__(
        self,
        max_items: int = 1000,
        *,
        max_bytes: int | None = None,
        ttl_sec: float | None = None,
        size_fn: Callable[[V], int] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_items = max(1, int(max_items))
        self.max_bytes = None if max_bytes is None else max(1, int(max_bytes))
        self.ttl_sec = None if ttl_sec is None else max(0.0, float(ttl_sec))
        self._size_fn = size_fn
        self._clock = clock
        # key -> (value, expires_at_or_none, size_bytes)
        self._entries: OrderedDict[K, tuple[V, float | None, int]] = OrderedDict()
        self._total_bytes: int = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def _calc_size(self, value: V) -> int:
        if self._size_fn is not None:
            return max(0, int(self._size_fn(value)))
        if isinstance(value, (bytes, bytearray, memoryview)):
            return len(value)
        return 0

    def _is_expired(self, expires_at: float | None, now: float) -> bool:
        return expires_at is not None and now >= expires_at

    def prune_expired(self, *, now: float | None = None) -> int:
        """Evict all expired entries and return the number removed."""
        if self.ttl_sec is None:
            return 0
        ts = self._clock() if now is None else float(now)
        removed = 0
        for key in list(self._entries.keys()):
            entry = self._entries.get(key)
            if entry is not None and self._is_expired(entry[1], ts):
                self._remove_key(key)
                removed += 1
        return removed

    def _remove_key(self, key: K) -> tuple[V, float | None, int] | None:
        old = self._entries.pop(key, None)
        if old is not None:
            self._total_bytes = max(0, self._total_bytes - old[2])
        return old

    def _evict_if_needed(self, now: float) -> None:
        if self.ttl_sec is not None and (
            len(self._entries) > self.max_items
            or (self.max_bytes is not None and self._total_bytes > self.max_bytes)
        ):
            self.prune_expired(now=now)
        while len(self._entries) > self.max_items:
            _k, (_v, _exp, sz) = self._entries.popitem(last=False)
            self._total_bytes = max(0, self._total_bytes - sz)
        if self.max_bytes is not None:
            while self._total_bytes > self.max_bytes and len(self._entries) > 1:
                _k, (_v, _exp, sz) = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - sz)
            # If even a single entry exceeds max_bytes, evict it to honor hard memory ceiling
            if self._total_bytes > self.max_bytes and self._entries:
                _k, (_v, _exp, sz) = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - sz)

    def __getitem__(self, key: K) -> V:
        entry = self._entries.get(key)
        if entry is None:
            raise KeyError(key)
        val, exp, _sz = entry
        if self._is_expired(exp, self._clock()):
            self._remove_key(key)
            raise KeyError(key)
        self._entries.move_to_end(key)
        return val

    def get(self, key: K, default: Any = None) -> Any:  # type: ignore[override]
        try:
            return self[key]
        except KeyError:
            return default

    def __setitem__(self, key: K, value: V) -> None:
        self.set(key, value)

    def set(self, key: K, value: V, *, ttl_sec: float | None = None) -> None:
        now = self._clock()
        self._remove_key(key)
        eff_ttl = self.ttl_sec if ttl_sec is None else max(0.0, float(ttl_sec))
        exp = (now + eff_ttl) if eff_ttl is not None else None
        sz = self._calc_size(value)
        self._entries[key] = (value, exp, sz)
        self._total_bytes += sz
        self._evict_if_needed(now)

    def __delitem__(self, key: K) -> None:
        if self._remove_key(key) is None:
            raise KeyError(key)

    def pop(self, key: K, default: Any = _MISSING) -> Any:  # type: ignore[override]
        old = self._remove_key(key)
        if old is None:
            if default is _MISSING:
                raise KeyError(key)
            return default
        if self._is_expired(old[1], self._clock()):
            if default is _MISSING:
                raise KeyError(key)
            return default
        return old[0]

    def popitem(self, last: bool = True) -> tuple[K, V]:
        if not self._entries:
            raise KeyError("popitem(): cache is empty")
        k, (v, _exp, sz) = self._entries.popitem(last=last)
        self._total_bytes = max(0, self._total_bytes - sz)
        return k, v

    def move_to_end(self, key: K, last: bool = True) -> None:
        self._entries.move_to_end(key, last=last)

    def __contains__(self, key: object) -> bool:
        entry = self._entries.get(key)  # type: ignore[arg-type]
        if entry is None:
            return False
        if self._is_expired(entry[1], self._clock()):
            self._remove_key(key)  # type: ignore[arg-type]
            return False
        return True

    def __len__(self) -> int:
        if self.ttl_sec is not None:
            self.prune_expired()
        return len(self._entries)

    def __iter__(self) -> Iterator[K]:
        if self.ttl_sec is not None:
            self.prune_expired()
        return iter(list(self._entries.keys()))

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0
