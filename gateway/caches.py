"""In-process TTL + LRU caches for deterministic lookups.

Ported from v3.1.0. Guard cache deliberately stores only the *answers*, never
the final allow/block decision, so a threshold change takes effect immediately.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict


class TTLLRUCache:
    def __init__(self, name: str, max_entries: int = 512, ttl: float = 60.0,
                 hit_counter=None):
        self.name = name
        self.max_entries = max(1, max_entries)
        self.ttl = ttl
        self._data: "OrderedDict[str, tuple[float, object]]" = OrderedDict()
        self._lock = threading.Lock()
        self._hit_counter = hit_counter

    def _enabled(self) -> bool:
        return self.ttl > 0 and self.max_entries > 0

    def get(self, key: str):
        if not self._enabled():
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            expiry, value = entry
            if now >= expiry:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return value

    def hit(self) -> None:
        if self._hit_counter is not None:
            self._hit_counter.inc()

    def set(self, key: str, value) -> None:
        if not self._enabled():
            return
        now = time.monotonic()
        with self._lock:
            self._data[key] = (now + self.ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
