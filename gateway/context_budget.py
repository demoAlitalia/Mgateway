"""Adaptive context budget for local models with a limited window.

Ported from v3.1.0 with three defects fixed:

* **async discovery** (httpx) instead of blocking ``urllib.urlopen`` on the
  event loop, and the window is discovered from the model's own provider
  rather than one hardcoded upstream.
* **broken max_tokens cap only when the request actually overflows** - a
  ``max_tokens=4`` classification request is no longer silently grown to 16k.
* **tool pairing** - dropping an assistant ``tool_calls`` message drops its
  matching ``tool`` result messages together, so no orphan ``tool_call_id``
  reaches the upstream.

Strategies: ``trim`` (default) and ``reject``. ``summarize`` is intentionally
not ported yet (it needs an authenticated, metered model call - see roadmap).
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass

from . import metrics, tokenizer
from .config import get_settings

_DISCOVERY: dict[str, tuple[float, int]] = {}
_DISCOVERY_TTL = 30.0


@dataclass
class TrimResult:
    used: int
    limit: int
    original: int
    trimmed: bool
    strategy: str
    min_output: int | None = None

    def headers(self) -> dict[str, str]:
        h = {
            "X-Context-Limit": str(self.limit),
            "X-Context-Used": str(self.used),
            "X-Context-Original": str(self.original),
        }
        if self.trimmed:
            h["X-Context-Trimmed"] = self.strategy
        if self.min_output is not None:
            h["X-Context-Min-Output"] = str(self.min_output)
        return h


async def discover_limit(model_id: str, provider: dict | None) -> int | None:
    """Window size from the provider's /v1/models, cached 30s. None = unknown."""
    if not provider or not provider.get("api_base"):
        return None
    key = provider["provider_id"]
    now = time.monotonic()
    cached = _DISCOVERY.get(key)
    if cached and now - cached[0] < _DISCOVERY_TTL:
        return cached[1] or None

    import httpx

    try:
        async with httpx.AsyncClient(timeout=3.0, follow_redirects=False) as client:
            resp = await client.get(provider["api_base"].rstrip("/") + "/v1/models")
            if resp.status_code != 200:
                return None
            data = resp.json().get("data", [])
    except Exception:
        return None

    limit = None
    for entry in data:
        eid = (entry.get("id") or "").split("/")[-1]
        if eid != model_id:
            continue
        limit = (entry.get("max_model_len") or entry.get("context_length")
                 or entry.get("max_context_length") or entry.get("context_window"))
        break
    if limit:
        _DISCOVERY[key] = (now, int(limit))
        return int(limit)
    return None


def _count(nreq, model_id: str) -> int:
    return tokenizer.count_request(nreq, model=model_id)[0]


def _trim_tool_results(nreq, keep_last: int) -> bool:
    """Replace old, long tool results with a placeholder (preserves pairing)."""
    tool_indices = [i for i, m in enumerate(nreq.messages) if m.role == "tool"]
    changed = False
    for idx in tool_indices[:-keep_last]:
        content = nreq.messages[idx].content or ""
        if len(content) > 200:
            nreq.messages[idx].content = f"[older tool result omitted by gateway: {len(content)} chars]"
            changed = True
    return changed


def _drop_oldest_units(nreq, keep_last: int) -> int:
    """Drop oldest message units; assistant tool_calls drops with its tool results."""
    removed = 0
    while len(nreq.messages) > keep_last + 2:  # keep system + newest units
        head = nreq.messages[0]
        if head.role == "system":
            if len(nreq.messages) <= 1:
                break
            # keep the system message; look at the next unit
            idx = 1
            head = nreq.messages[1]
        else:
            idx = 0

        to_drop: set[int] = {idx}
        if head.role == "assistant" and head.tool_calls:
            ids = {tc.id for tc in head.tool_calls}
            for j in range(idx + 1, len(nreq.messages)):
                m = nreq.messages[j]
                if m.role == "tool" and m.tool_call_id in ids:
                    to_drop.add(j)
                elif m.role == "tool":
                    continue
                else:
                    break
        for j in sorted(to_drop, reverse=True):
            del nreq.messages[j]
        removed += len(to_drop)
    return removed


def _clamp_output(nreq, room: int, settings) -> None:
    """Clamp max_tokens only when it would overflow the remaining room.

    A small-but-explicit max_tokens (e.g. 4) is the caller's choice and is NOT
    grown - that would multiply cost silently (the v3.1.0 defect).
    """
    if room <= 0:
        nreq.max_tokens = 256
        return
    current = nreq.max_tokens
    ceiling = min(int(settings.context_max_output), max(256, room))
    if current is None or current > ceiling:
        nreq.max_tokens = ceiling


async def enforce_budget(nreq, *, model_id: str, provider: dict | None) -> TrimResult | None:
    """Keep the request inside the model window. Returns None when not active."""
    settings = get_settings()
    if not settings.context_budget:
        return None
    limit = await discover_limit(model_id, provider)
    if not limit:
        return None  # window unknown: budget off (fail-open, never fabricate)

    original = _count(nreq, model_id)
    reserve = int(settings.context_reserve)
    room = max(0, limit - reserve)

    if original <= room:
        _clamp_output(nreq, limit - original, settings)
        return TrimResult(original, limit, original, False, "none")

    strategy = "none"
    if _trim_tool_results(nreq, max(1, settings.context_keep_last)):
        strategy = "tool-truncate"
        used = _count(nreq, model_id)
        if used <= room:
            _clamp_output(nreq, limit - used, settings)
            metrics.CONTEXT_TRIMS.inc({"strategy": strategy})
            return TrimResult(used, limit, original, True, strategy)

    _drop_oldest_units(nreq, max(1, settings.context_keep_last))
    strategy = "drop-oldest"
    used = _count(nreq, model_id)

    if used > room:
        if settings.context_mode == "reject":
            from fastapi import HTTPException

            raise HTTPException(
                400,
                f"context over budget after trimming: {used} > {room} "
                f"(limit {limit}, reserve {reserve}); raise keep_last or switch mode=trim",
            )
        # trim is best-effort: send anyway, but tell the caller the ceiling.
        metrics.CONTEXT_TRIMS.inc({"strategy": strategy})
        return TrimResult(used, limit, original, True, strategy, min_output=room)

    _clamp_output(nreq, limit - used, settings)
    metrics.CONTEXT_TRIMS.inc({"strategy": strategy})
    return TrimResult(used, limit, original, True, strategy)
