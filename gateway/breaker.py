"""Per-provider circuit breaker (closed -> open -> half-open).

Ported from v3.1.0 and rewritten to fix its three defects:

* **401/403/429 do not count toward the breaker** - those are credential /
  rate-limit problems already handled by the credential pool; counting them
  here trips a whole provider because one key was rate limited.
* **half-open single probe** - after the cooldown expires exactly one request
  is allowed through; it re-opens the circuit if it fails, closes it if OK.
* **success only matters for the probe** - an old in-flight request that
  succeeds while the circuit is open no longer slams it shut.
"""
from __future__ import annotations

import threading
import time

from . import metrics
from .config import get_settings

_LOCK = threading.Lock()
_FAILURES: dict[str, int] = {}
_OPEN_UNTIL: dict[str, float] = {}
_HALF_OPEN: set[str] = set()


def counts_toward_breaker(status: int | None) -> bool:
    """Only infra/timeout failures open the breaker; auth/rate-limit don't."""
    if status is None:
        return True
    return status >= 500 or status in (408, 425)


def allow(provider_id: str) -> bool:
    with _LOCK:
        now = time.monotonic()
        until = _OPEN_UNTIL.get(provider_id)
        if until is not None:
            if now < until:
                metrics.BREAKER_REJECTS.inc({"provider": provider_id})
                return False
            # cooldown elapsed: enter half-open and allow a single probe
            _OPEN_UNTIL.pop(provider_id, None)
            _HALF_OPEN.add(provider_id)
            return True
        if provider_id in _HALF_OPEN:
            metrics.BREAKER_REJECTS.inc({"provider": provider_id})
            return False
        return True


def record_success(provider_id: str) -> None:
    with _LOCK:
        _FAILURES.pop(provider_id, None)
        _OPEN_UNTIL.pop(provider_id, None)
        _HALF_OPEN.discard(provider_id)


def record_failure(provider_id: str, status: int | None) -> None:
    if not counts_toward_breaker(status):
        return
    s = get_settings()
    threshold = max(1, s.breaker_threshold)
    cooldown = max(1, s.breaker_cooldown)
    now = time.monotonic()
    with _LOCK:
        if provider_id in _HALF_OPEN:
            # the probe failed: re-open immediately
            _HALF_OPEN.discard(provider_id)
            _OPEN_UNTIL[provider_id] = now + cooldown
            metrics.BREAKER_OPENS.inc({"provider": provider_id})
            return
        count = _FAILURES.get(provider_id, 0) + 1
        _FAILURES[provider_id] = count
        if count >= threshold:
            _FAILURES.pop(provider_id, None)
            _OPEN_UNTIL[provider_id] = now + cooldown
            _HALF_OPEN.discard(provider_id)
            metrics.BREAKER_OPENS.inc({"provider": provider_id})


def open_providers() -> dict[str, float]:
    """provider_id -> seconds remaining (for the console)."""
    now = time.monotonic()
    with _LOCK:
        return {pid: round(max(0.0, until - now), 1)
                for pid, until in _OPEN_UNTIL.items()}


def reset() -> None:
    """Test helper."""
    with _LOCK:
        _FAILURES.clear()
        _OPEN_UNTIL.clear()
        _HALF_OPEN.clear()
