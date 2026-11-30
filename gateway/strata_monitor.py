"""Local-model telemetry derived purely from gateway traffic.

No direct calls to the model runtime: decode / prefill speed and context usage
are computed from the request/response stream the gateway already forwards.

Engine physical resources (KV-cache bytes, slot queue, VRAM/RAM watermark) are
deliberately **not** tracked - they are runtime-internal state that cannot be
derived from traffic, and would require probing the engine's own endpoints.
"""
from __future__ import annotations

import time
from collections import deque
from threading import Lock

_LOCK = Lock()
_SAMPLES: "deque[dict]" = deque(maxlen=200)


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def record_sample(model: str, *, prompt_tokens: int, completion_tokens: int,
                  timings: dict | None, latency_ms: float, n_ctx: int | None) -> None:
    """Record speed + context usage for one local-model request."""
    t = timings or {}
    decode_tps = _num(t.get("predicted_per_second"))
    prefill_tps = _num(t.get("prompt_per_second"))
    if decode_tps is None and completion_tokens and latency_ms > 0:
        # No upstream timing: rough decode estimate from wall-clock.
        decode_tps = round(completion_tokens / (latency_ms / 1000.0), 2)

    total = prompt_tokens + completion_tokens
    sample = {
        "ts": time.time(),
        "model": model,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "context_used": total,
        "context_pct": round(100.0 * total / n_ctx, 2) if n_ctx else None,
        "n_ctx": n_ctx,
        "decode_tps": round(decode_tps, 2) if decode_tps is not None else None,
        "prefill_tps": round(prefill_tps, 2) if prefill_tps is not None else None,
    }
    with _LOCK:
        _SAMPLES.append(sample)


def _avg(values: list) -> float | None:
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 2) if values else None


def snapshot() -> dict:
    """Console payload for GET /admin/strata/status."""
    with _LOCK:
        samples = list(_SAMPLES)

    recent = samples[-60:]
    return {
        "n_ctx": samples[-1]["n_ctx"] if samples else None,
        "latest": samples[-1] if samples else None,
        "agg": {
            "decode_tps_last": _avg([s["decode_tps"] for s in samples[-5:]]),
            "decode_tps_avg": _avg([s["decode_tps"] for s in recent]),
            "prefill_tps_avg": _avg([s["prefill_tps"] for s in recent]),
            "context_pct_avg": _avg([s["context_pct"] for s in recent]),
            "requests": len(recent),
        },
        "recent": list(reversed(samples[-30:])),
    }


def reset() -> None:
    """Test helper."""
    with _LOCK:
        _SAMPLES.clear()
