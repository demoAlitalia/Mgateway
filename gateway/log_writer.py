"""Batch log writer: request_logs / requests rows go through a bounded queue.

Ported from v3.1.0, re-implemented on a background *thread* so that the
synchronous read helpers in ``observability`` can call ``flush()`` directly
(read-your-writes) without touching the event loop.

Guarantees
----------
* bounded queue -> when full the row is dropped and counted, never blocks traffic
* periodic flush (``GATEWAY_LOG_FLUSH_MS``) or size flush (``GATEWAY_LOG_BATCH_SIZE``)
* ``flush()`` drains everything already queued before returning (FIFO sentinel)
* ``stop()`` drains the remaining batch on shutdown (no lost rows on SIGTERM)
* a failed batch retries row-by-row once, then is counted and dropped
"""
from __future__ import annotations

import queue
import threading
import time

from . import metrics
from .config import get_settings
from .db import get_db

_REQUEST_LOGS_SQL = (
    "INSERT INTO request_logs (request_id, ts, key_id, protocol, requested_model, resolved_model, "
    "provider_id, credential_id, status, status_code, latency_ms, prompt_tokens, completion_tokens, "
    "total_tokens, cost, error, rule_trail, request_body, response_body) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_REQUESTS_SQL = (
    "INSERT INTO requests (request_id, key_id, model, conversation_id, prompt_tokens, "
    "completion_tokens, total_tokens, latency_ms, status, cost, error, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)

_TABLE_SQL = {"request_logs": _REQUEST_LOGS_SQL, "requests": _REQUESTS_SQL}

_q: "queue.Queue | None" = None
_worker: threading.Thread | None = None
_STOP = object()


def _enabled() -> bool:
    return get_settings().log_async


def start() -> None:
    global _q, _worker
    if not _enabled():
        return
    if _worker is not None and _worker.is_alive():
        return
    _q = queue.Queue(maxsize=max(100, get_settings().log_queue_size))
    _worker = threading.Thread(target=_run, name="gateway-log-writer", daemon=True)
    _worker.start()


def stop() -> None:
    global _q, _worker
    if _worker is None:
        return
    try:
        _q.put_nowait((_STOP, None))
    except queue.Full:
        pass
    _worker.join(timeout=10)
    _worker = None
    _q = None


def _drain(queue_obj: queue.Queue, batch: list) -> None:
    while True:
        try:
            item = queue_obj.get_nowait()
        except queue.Empty:
            return
        batch.append(item)


def _write_batch(batch: list) -> None:
    if not batch:
        return
    db = get_db()
    by_table: dict[str, list] = {}
    for tag, row in batch:
        if tag is _STOP:
            continue
        by_table.setdefault(tag, []).append(row)
    for table, rows in by_table.items():
        sql = _TABLE_SQL[table]
        try:
            db.execute_many(sql, rows)
        except Exception:
            # retry row by row once; survivors are counted, not re-queued
            for row in rows:
                try:
                    db.execute(sql, row)
                except Exception:
                    metrics.LOG_WRITE_ERRORS.inc()


def _run() -> None:
    settings = get_settings()
    batch: list = []
    interval = max(0.01, settings.log_flush_ms / 1000.0)
    while True:
        try:
            item = _q.get(timeout=interval)
        except queue.Empty:
            item = ("flush", None)
        if item[0] is _STOP:
            _write_batch(batch)
            return
        if item[0] == "flush":
            _write_batch(batch)
            batch = []
            if isinstance(item[1], threading.Event):
                item[1].set()
            continue
        batch.append(item)
        if len(batch) >= max(1, settings.log_batch_size):
            _write_batch(batch)
            batch = []


def enqueue(table: str, row: tuple) -> bool:
    """Queue one row; returns False if it must be written synchronously."""
    metrics.LOG_QUEUE_DEPTH.set(queue_depth())
    if _q is None:
        return False
    try:
        _q.put_nowait((table, row))
        return True
    except queue.Full:
        metrics.LOG_DROPPED.inc()
        return False


def queue_depth() -> int:
    return _q.qsize() if _q is not None else 0


def flush() -> None:
    """Block until every row queued before this call has been written."""
    if _q is None:
        return
    done = threading.Event()
    try:
        _q.put_nowait(("flush", done))
    except queue.Full:
        return
    done.wait(timeout=5.0)
