"""Per-key rate limiting (RPM / TPM) with an in-memory sliding window.

Single-process by design: run one uvicorn worker so limits stay exact.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque

from fastapi import HTTPException

_WINDOWS: dict[str, deque[float]] = defaultdict(deque)
_LOCK = threading.Lock()

WINDOW_SECONDS = 60.0


def _prune(dq: deque, now: float) -> None:
    """Drop window entries older than 60s (entries are floats or (ts, tokens) tuples)."""
    while dq:
        item = dq[0]
        ts = item[0] if isinstance(item, tuple) else item
        if now - ts > WINDOW_SECONDS:
            dq.popleft()
        else:
            break


def check_rate_limit(key_id: str, rpm: int | None, tpm: int | None) -> None:
    """Raise 429 when the sliding-window limits are exceeded."""
    if not rpm and not tpm:
        return
    now = time.monotonic()
    with _LOCK:
        dq = _WINDOWS[key_id]
        _prune(dq, now)
        if rpm and len(dq) >= rpm:
            raise HTTPException(429, detail=f"Rate limit exceeded: {rpm} requests/minute")
        dq.append(now)


def record_tokens(key_id: str, tokens: int, tpm: int | None) -> None:
    """Record token usage; raise nothing - called post-response.
    """
    if not tokens:
        return
    now = time.monotonic()
    with _LOCK:
        toks = _TOKENS[key_id]
        _prune(toks, now)
        toks.append((now, tokens))


_TOKENS: dict[str, deque[tuple[float, int]]] = defaultdict(deque)


def check_tpm(key_id: str, tpm: int | None) -> None:
    if not tpm:
        return
    now = time.monotonic()
    with _LOCK:
        toks = _TOKENS[key_id]
        _prune(toks, now)
        used = sum(t for _, t in toks)
    if used >= tpm:
        raise HTTPException(429, detail=f"Token rate limit exceeded: {tpm} tokens/minute")


def reset() -> None:
    """Test helper."""
    with _LOCK:
        _WINDOWS.clear()
        _TOKENS.clear()
