"""Minimal Prometheus-compatible metrics (no third-party dependency).

Only what the gateway actually needs: request RED metrics, upstream latency /
errors, in-flight gauge, token + cost counters, background task failures.
Instrumentation lives at the request pipeline boundaries so the numbers stay
explainable.
"""
from __future__ import annotations

import threading
from collections import defaultdict

_LOCK = threading.Lock()

DEFAULT_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300)


class _Metric:
    def __init__(self, name: str, help_text: str, labels: tuple[str, ...] = ()):
        self.name = name
        self.help = help_text
        self.labels = labels
        self.values: dict[tuple, float] = defaultdict(float)

    def _key(self, labels: dict) -> tuple:
        return tuple(str(labels.get(name, "")) for name in self.labels)

    @staticmethod
    def _fmt(labels: tuple[str, ...], key: tuple) -> str:
        if not labels:
            return ""
        pairs = ",".join(f'{name}="{value}"' for name, value in zip(labels, key))
        return "{" + pairs + "}"


class Counter(_Metric):
    type_ = "counter"

    def inc(self, labels: dict | None = None, value: float = 1.0) -> None:
        key = self._key(labels or {})
        with _LOCK:
            self.values[key] += value


class Gauge(_Metric):
    type_ = "gauge"

    def set(self, value: float, labels: dict | None = None) -> None:
        key = self._key(labels or {})
        with _LOCK:
            self.values[key] = value

    def inc(self, value: float = 1.0, labels: dict | None = None) -> None:
        key = self._key(labels or {})
        with _LOCK:
            self.values[key] += value

    def dec(self, value: float = 1.0, labels: dict | None = None) -> None:
        self.inc(-value, labels or {})


class Histogram(_Metric):
    type_ = "histogram"

    def __init__(self, name: str, help_text: str, labels: tuple[str, ...] = (),
                 buckets: tuple[float, ...] = DEFAULT_BUCKETS):
        super().__init__(name, help_text, labels)
        self.buckets = buckets
        self.counts: dict[tuple, list[int]] = defaultdict(lambda: [0] * (len(buckets) + 1))
        self.totals: dict[tuple, float] = defaultdict(float)
        self.observations: dict[tuple, int] = defaultdict(int)

    def observe(self, value: float, labels: dict | None = None) -> None:
        key = self._key(labels or {})
        with _LOCK:
            for i, bound in enumerate(self.buckets):
                if value <= bound:
                    self.counts[key][i] += 1
            self.counts[key][-1] += 1
            self.totals[key] += value
            self.observations[key] += 1


_ALL: list[_Metric] = []


def _register(metric: _Metric) -> _Metric:
    _ALL.append(metric)
    return metric


# --- request pipeline -------------------------------------------------------
REQUESTS = _register(Counter(
    "gateway_requests_total", "Requests handled by protocol/model/status",
    ("protocol", "model", "provider", "status")))
REQUEST_DURATION = _register(Histogram(
    "gateway_request_duration_seconds", "End-to-end request latency",
    ("protocol", "status")))
UPSTREAM_DURATION = _register(Histogram(
    "gateway_upstream_duration_seconds", "Upstream call latency",
    ("provider", "protocol")))
UPSTREAM_ERRORS = _register(Counter(
    "gateway_upstream_errors_total", "Upstream failures by status",
    ("provider", "status")))
INFLIGHT = _register(Gauge(
    "gateway_inflight_requests", "Requests currently being processed"))
TOKENS = _register(Counter(
    "gateway_tokens_total", "Tokens accounted by direction", ("direction",)))
COST = _register(Counter(
    "gateway_cost_usd_total", "Accounted cost in USD", ("model",)))
STREAM_ABORTS = _register(Counter(
    "gateway_stream_aborted_total", "Streams aborted before completion", ("reason",)))
TASK_FAILURES = _register(Counter(
    "gateway_background_task_failures_total", "Background task failures", ("task",)))
BREAKER_OPENS = _register(Counter(
    "gateway_breaker_opens_total", "Circuit breaker opens", ("provider",)))
BREAKER_REJECTS = _register(Counter(
    "gateway_breaker_rejects_total", "Requests skipped because circuit open", ("provider",)))
EMBED_CACHE_HITS = _register(Counter(
    "gateway_embeddings_cache_hits_total", "Embeddings cache hits"))
GUARD_CACHE_HITS = _register(Counter(
    "gateway_guard_cache_hits_total", "Guard cache hits"))
AUTH_CACHE_HITS = _register(Counter(
    "gateway_auth_cache_hits_total", "Auth positive-lookup cache hits"))
LOG_DROPPED = _register(Counter(
    "gateway_logs_dropped_total", "Log rows dropped (queue full)"))
LOG_WRITE_ERRORS = _register(Counter(
    "gateway_log_write_errors_total", "Log batch write failures"))
LOG_QUEUE_DEPTH = _register(Gauge(
    "gateway_log_queue_depth", "Current async log queue depth"))
FALLBACK_HOPS = _register(Counter(
    "gateway_fallback_hops_total", "Fallback hops taken (0 = first attempt succeeded)", ("protocol",)))
CONTEXT_TRIMS = _register(Counter(
    "gateway_context_budget_trims_total", "Context budget trims", ("strategy",)))
CATEGORY_REQUESTS = _register(Counter(
    "gateway_requests_by_category_total", "Requests by provider category", ("category",)))


def record_request(protocol: str, model: str, provider: str | None,
                   status: str, latency_s: float) -> None:
    REQUESTS.inc({"protocol": protocol, "model": model or "",
                  "provider": provider or "", "status": status})
    REQUEST_DURATION.observe(latency_s, {"protocol": protocol, "status": status})


def record_upstream(provider: str | None, protocol: str, latency_s: float,
                    status: str | None = None) -> None:
    UPSTREAM_DURATION.observe(latency_s, {"provider": provider or "", "protocol": protocol})
    if status is not None and str(status) != "200":
        UPSTREAM_ERRORS.inc({"provider": provider or "", "status": str(status)})


def render() -> str:
    """Prometheus text exposition format."""
    lines: list[str] = []
    with _LOCK:
        for metric in _ALL:
            lines.append(f"# HELP {metric.name} {metric.help}")
            lines.append(f"# TYPE {metric.name} {metric.type_}")
            if isinstance(metric, Histogram):
                for key, counts in metric.counts.items():
                    base = metric._fmt(metric.labels, key)
                    cumulative = 0
                    for i, bound in enumerate(metric.buckets):
                        cumulative += counts[i]
                        labels = base[:-1] + ("," if base else "{") + f'le="{bound}"' + "}"
                        lines.append(f"{metric.name}_bucket{labels} {cumulative}")
                    labels = base[:-1] + ("," if base else "{") + 'le="+Inf"' + "}"
                    lines.append(f"{metric.name}_bucket{labels} {counts[-1]}")
                    lines.append(f"{metric.name}_sum{base} {metric.totals[key]:.6f}")
                    lines.append(f"{metric.name}_count{base} {metric.observations[key]}")
            else:
                for key, value in metric.values.items():
                    lines.append(f"{metric.name}{metric._fmt(metric.labels, key)} {value}")
    return "\n".join(lines) + "\n"


def reset() -> None:
    """Test helper."""
    with _LOCK:
        for metric in _ALL:
            metric.values.clear()
            if isinstance(metric, Histogram):
                metric.counts.clear()
                metric.totals.clear()
                metric.observations.clear()
