"""Strata (local llama.cpp / inkling) model telemetry.

Two sources, both read-only against the local upstream:

* **per-request ``timings``** parsed from chat responses: decode speed
  (``predicted_per_second``), prefill speed (``prompt_per_second``), KV-cache
  hit tokens (``cache_n``), speculative-decode stats (``draft_*``).
* **window probe**: background poll of ``GET /v1/models`` for the local
  provider(s) to learn ``n_ctx`` / ``max_model_len``, load status and I/O
  modalities.

Everything is kept in-memory (a rolling window of recent samples + the latest
model snapshot); it never blocks a request and fails open when the upstream is
down. Exposed to the console via ``GET /admin/strata/status``.
"""
from __future__ import annotations

import time
from collections import deque
from threading import Lock

from . import categories

_LOCK = Lock()

# latest /v1/models snapshot per provider_id
_MODELS: dict[str, dict] = {}
_SAMPLES: "deque[dict]" = deque(maxlen=200)
_LAST_PROBE_AT: float | None = None
_LAST_PROBE_ERROR: str | None = None

_MAX_SAMPLES = 200


def _local_providers() -> list[dict]:
    from . import providers

    out = []
    for p in providers.list_providers():
        if not p.get("enabled"):
            continue
        if categories.effective_category(None, p) == categories.LOCAL:
            out.append(p)
    return out


async def probe_once() -> None:
    """Poll local upstreams for window/status. Safe to run every few seconds."""
    global _LAST_PROBE_AT, _LAST_PROBE_ERROR

    import httpx

    providers_list = _local_providers()
    _LAST_PROBE_AT = time.time()
    if not providers_list:
        _LAST_PROBE_ERROR = "no local provider (category=local)"
        return

    for provider in providers_list:
        base = (provider.get("api_base") or "").rstrip("/")
        # Strata exposes OpenAI-style /v1/models regardless of provider protocol;
        # an api_base that already ends in /v1 must not be doubled.
        models_url = f"{base}/models" if base.endswith("/v1") else f"{base}/v1/models"
        try:
            async with httpx.AsyncClient(timeout=3.0, follow_redirects=False) as client:
                resp = await client.get(models_url)
                if resp.status_code != 200:
                    _LAST_PROBE_ERROR = f"upstream {resp.status_code}"
                    continue
                data = resp.json().get("data", [])
        except Exception as exc:
            _LAST_PROBE_ERROR = f"{type(exc).__name__}"
            continue

        snapshot = {
            "provider_id": provider["provider_id"],
            "name": provider["name"],
            "api_base": base,
            "fetched_at": time.time(),
            "models": [],
            "n_ctx": None,
            "status": None,
        }
        max_ctx = 0
        for entry in data:
            ctx = (entry.get("max_model_len") or entry.get("context_length")
                   or entry.get("max_context_length") or entry.get("meta", {}).get("n_ctx"))
            if ctx:
                max_ctx = max(max_ctx, int(ctx))
            snapshot["models"].append({
                "id": entry.get("id"),
                "status": (entry.get("status") or {}).get("value"),
                "context_length": ctx,
                "modalities": (entry.get("architecture") or {}).get("input_modalities"),
            })
        snapshot["n_ctx"] = max_ctx or None
        statuses = {m["status"] for m in snapshot["models"] if m["status"]}
        snapshot["status"] = statuses.pop() if len(statuses) == 1 else (
            "loaded" if "loaded" in statuses else (",".join(sorted(statuses)) or None))
        with _LOCK:
            _MODELS[provider["provider_id"]] = snapshot
        _LAST_PROBE_ERROR = None


def n_ctx_for(provider_id: str) -> int | None:
    with _LOCK:
        snap = _MODELS.get(provider_id)
    return snap.get("n_ctx") if snap else None


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def record_sample(model: str, *, prompt_tokens: int, completion_tokens: int,
                  timings: dict | None, latency_ms: float, n_ctx: int | None) -> None:
    """Record one request's telemetry into the rolling window."""
    t = timings or {}
    decode_tps = _num(t.get("predicted_per_second"))
    prefill_tps = _num(t.get("prompt_per_second"))
    cache_hit = _num(t.get("cache_n"))
    predicted_ms = _num(t.get("predicted_ms"))
    # If the upstream did not report timings (e.g. Anthropic path), fall back to
    # completion_tokens / wall-clock decode time as a rough estimate.
    if decode_tps is None and completion_tokens and latency_ms > 0:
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
        "cache_hit_tokens": int(cache_hit) if cache_hit is not None else None,
        "predicted_ms": predicted_ms,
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
        models = [dict(v) for v in _MODELS.values()]

    recent = samples[-60:]
    return {
        "upstreams": models,
        "reachable": bool(models) and _LAST_PROBE_ERROR is None,
        "last_probe_at": _LAST_PROBE_AT,
        "last_probe_error": _LAST_PROBE_ERROR,
        "n_ctx": models[0]["n_ctx"] if models else None,
        "latest": samples[-1] if samples else None,
        "agg": {
            "decode_tps_last": _avg([s["decode_tps"] for s in samples[-5:]]),
            "decode_tps_avg": _avg([s["decode_tps"] for s in recent]),
            "prefill_tps_avg": _avg([s["prefill_tps"] for s in recent]),
            "cache_hit_avg": _avg([s["cache_hit_tokens"] for s in recent]),
            "context_pct_avg": _avg([s["context_pct"] for s in recent]),
            "requests": len(recent),
        },
        "recent": list(reversed(samples[-30:])),
    }


def reset() -> None:
    """Test helper."""
    with _LOCK:
        _MODELS.clear()
        _SAMPLES.clear()
        _LAST_PROBE_AT = None
        _LAST_PROBE_ERROR = None
