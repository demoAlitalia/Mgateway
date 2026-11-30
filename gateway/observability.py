"""Observability: rich request logs + usage accounting + stats (CCR-style)."""
from __future__ import annotations

import json

from . import log_writer, providers
from .db import get_db, new_id, now_iso

_INSERT_REQUEST_LOGS = (
    "INSERT INTO request_logs (request_id, ts, key_id, protocol, requested_model, resolved_model, "
    "provider_id, credential_id, status, status_code, latency_ms, prompt_tokens, completion_tokens, "
    "total_tokens, cost, error, rule_trail, request_body, response_body) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)
_INSERT_REQUESTS = (
    "INSERT INTO requests (request_id, key_id, model, conversation_id, prompt_tokens, "
    "completion_tokens, total_tokens, latency_ms, status, cost, error, created_at) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


def flush_logs() -> None:
    """Ensure queued log rows are visible to a subsequent read (read-your-writes)."""
    log_writer.flush()


REDACT_KEYS = {
    "api_key", "apikey", "authorization", "x-api-key", "cookie", "set-cookie",
    "password", "passwd", "secret", "client_secret", "refresh_token",
    "access_token", "id_token", "key", "token",
}


def redact_secrets(value, depth: int = 0):
    """Recursively mask credential-looking fields before anything is persisted."""
    if depth > 6:
        return "…"
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in REDACT_KEYS:
                out[k] = "***redacted***"
            else:
                out[k] = redact_secrets(v, depth + 1)
        return out
    if isinstance(value, list):
        return [redact_secrets(v, depth + 1) for v in value[:50]]
    if isinstance(value, str):
        # data: URLs can be megabytes of image payload
        if value.startswith("data:") and len(value) > 128:
            return value[:64] + "…(base64 elided)"
        return value
    return value


def _truncate(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    return text[:limit]


def _body_to_store(body, limit: int) -> str | None:
    """Serialize a request/response body for the log, honouring the privacy switch."""
    from .config import get_settings

    if body is None or not get_settings().log_bodies:
        return None
    return _truncate(json.dumps(redact_secrets(body), ensure_ascii=False), limit)


def write_request_log(
    *,
    request_id: str,
    key_id: str,
    protocol: str,
    requested_model: str,
    resolved_model: str,
    provider_id: str | None,
    credential_id: str | None,
    status: str,
    status_code: int | None,
    latency_ms: float,
    prompt_tokens: int,
    completion_tokens: int,
    cost: float,
    error: str | None,
    rule_trail: list[str],
    request_body: dict | None,
    response_body: dict | None,
    body_limit: int,
) -> None:
    row = (
        request_id, now_iso(), key_id, protocol, requested_model, resolved_model,
        provider_id, credential_id, status, status_code, latency_ms,
        prompt_tokens, completion_tokens, prompt_tokens + completion_tokens,
        cost, error, json.dumps(rule_trail, ensure_ascii=False),
        _body_to_store(request_body, body_limit),
        _body_to_store(response_body, body_limit),
    )
    if not log_writer.enqueue("request_logs", row):
        get_db().execute(_INSERT_REQUEST_LOGS, row)


def write_usage_row(
    *, request_id: str, key_id: str, model: str, conversation_id: str | None,
    prompt_tokens: int, completion_tokens: int, latency_ms: float,
    status: str, cost: float, error: str | None,
) -> None:
    """Legacy `requests` table (kept so historical tooling keeps working)."""
    row = (
        request_id, key_id, model, conversation_id, prompt_tokens, completion_tokens,
        prompt_tokens + completion_tokens, latency_ms, status, cost, error, now_iso(),
    )
    if not log_writer.enqueue("requests", row):
        get_db().execute(_INSERT_REQUESTS, row)


def charge_key(key_id: str, cost: float, reserved: float = 0.0) -> None:
    """Settle a request: add the real cost and release the reservation."""
    if not cost and not reserved:
        return
    get_db().execute(
        "UPDATE api_keys SET total_spend = COALESCE(total_spend, 0) + ?, "
        "reserved = MAX(0, COALESCE(reserved, 0) - ?) WHERE key_id = ?",
        (cost, reserved, key_id),
    )




def provider_local_usage(days: int = 7) -> list[dict]:
    """Gateway-side consumption aggregated per provider (from request logs)."""
    flush_logs()
    db = get_db()
    window = f"-{max(1, min(int(days), 90))} day"
    rows = db.query(
        "SELECT COALESCE(mp.provider_id, 'unknown') AS provider_id, COUNT(*) AS requests, "
        "COALESCE(SUM(l.total_tokens),0) AS tokens, COALESCE(SUM(l.cost),0) AS cost, "
        "COALESCE(SUM(CASE WHEN l.status != 'success' THEN 1 ELSE 0 END),0) AS errors "
        "FROM request_logs l LEFT JOIN models mp ON mp.model_id = l.resolved_model "
        "WHERE l.ts >= datetime('now', ?) GROUP BY mp.provider_id ORDER BY cost DESC", (window,))
    for r in rows:
        pid = r.get("provider_id")
        if pid and pid != "unknown":
            prow = db.one("SELECT name FROM providers WHERE provider_id = ?", (pid,))
            r["provider_name"] = prow["name"] if prow else pid
        else:
            r["provider_name"] = "未归类"
    return rows


def purge_old_logs(days: int) -> int:
    """Delete request logs / messages / conversations older than `days`.

    Returns the number of rows removed. days <= 0 disables retention.
    """
    if not days or int(days) <= 0:
        return 0
    from datetime import datetime, timedelta, timezone

    db = get_db()
    # now_iso() writes "2026-11-26T15:00:00+00:00"; SQLite datetime('now') writes
    # "2026-11-26 15:00:00". Comparing those strings puts 'T' > ' ', so the old
    # code silently kept an extra day. Compute the cutoff in Python instead.
    cutoff = (datetime.now(timezone.utc) - timedelta(days=int(days))).isoformat()
    total = 0
    for sql in (
        "DELETE FROM request_logs WHERE ts < ?",
        "DELETE FROM requests WHERE created_at < ?",
        "DELETE FROM messages WHERE created_at < ?",
        "DELETE FROM conversations WHERE created_at < ?",
        "DELETE FROM usage_snapshots WHERE created_at < ?",
    ):
        try:
            total += db.execute(sql, (cutoff,))
        except Exception:
            continue
    return total

def query_logs(limit: int = 50, offset: int = 0, status: str | None = None,
               model: str | None = None, key_id: str | None = None) -> dict:
    flush_logs()
    db = get_db()
    where, params = [], []
    if status:
        where.append("status = ?")
        params.append(status)
    if model:
        where.append("resolved_model = ?")
        params.append(model)
    if key_id:
        where.append("key_id = ?")
        params.append(key_id)
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    total = db.one(f"SELECT COUNT(*) AS n FROM request_logs {clause}", tuple(params))["n"]
    rows = db.query(
        f"SELECT log_id, request_id, ts, key_id, protocol, requested_model, resolved_model, provider_id, "
        f"credential_id, status, status_code, latency_ms, prompt_tokens, completion_tokens, total_tokens, "
        f"cost, error, rule_trail FROM request_logs {clause} "
        f"ORDER BY log_id DESC LIMIT ? OFFSET ?",
        tuple(params) + (limit, offset),
    )
    for r in rows:
        try:
            r["rule_trail"] = json.loads(r.get("rule_trail") or "[]")
        except json.JSONDecodeError:
            r["rule_trail"] = []
    return {"total": total, "items": rows}


def get_log(log_id: int) -> dict | None:
    flush_logs()
    row = get_db().one("SELECT * FROM request_logs WHERE log_id = ?", (log_id,))
    if row and row.get("rule_trail"):
        try:
            row["rule_trail"] = json.loads(row["rule_trail"])
        except json.JSONDecodeError:
            pass
    return row


def get_log_by_request_id(request_id: str) -> dict | None:
    flush_logs()
    row = get_db().one("SELECT * FROM request_logs WHERE request_id = ? ORDER BY log_id DESC", (request_id,))
    if row and row.get("rule_trail"):
        try:
            row["rule_trail"] = json.loads(row["rule_trail"])
        except json.JSONDecodeError:
            pass
    return row


def overview() -> dict:
    flush_logs()
    db = get_db()
    local = db.one("SELECT COUNT(*) AS n FROM providers WHERE COALESCE(category,'') != 'cloud'")["n"]
    cloud = db.one("SELECT COUNT(*) AS n FROM providers WHERE category = 'cloud'")["n"]
    return {
        "keys": db.one("SELECT COUNT(*) AS n FROM api_keys")["n"],
        "providers": db.one("SELECT COUNT(*) AS n FROM providers")["n"],
        "models": db.one("SELECT COUNT(*) AS n FROM models WHERE enabled = 1")["n"],
        "rules": db.one("SELECT COUNT(*) AS n FROM routing_rules")["n"],
        "requests_24h": db.one(
            "SELECT COUNT(*) AS n FROM request_logs WHERE ts >= datetime('now', '-1 day')"
        )["n"],
        "tokens_24h": db.one(
            "SELECT COALESCE(SUM(total_tokens), 0) AS n FROM request_logs WHERE ts >= datetime('now', '-1 day')"
        )["n"],
        "cost_24h": db.one(
            "SELECT COALESCE(SUM(cost), 0) AS n FROM request_logs WHERE ts >= datetime('now', '-1 day')"
        )["n"],
        "errors_24h": db.one(
            "SELECT COUNT(*) AS n FROM request_logs WHERE status != 'success' AND ts >= datetime('now', '-1 day')"
        )["n"],
        "models_local": local,
        "models_cloud": cloud,
    }


def stats(days: int = 7) -> dict:
    flush_logs()
    db = get_db()
    per_day = db.query(
        "SELECT date(ts) AS day, COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost),0) AS cost, "
        "SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END) AS errors "
        "FROM request_logs WHERE ts >= datetime('now', ?) "
        "GROUP BY date(ts) ORDER BY day ASC",
        (f"-{days} day",),
    )
    per_model = db.query(
        "SELECT resolved_model AS model, "
        "CASE WHEN protocol LIKE 'laya-%' THEN 'decision' ELSE 'generative' END AS kind, "
        "COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost),0) AS cost FROM request_logs "
        "WHERE ts >= datetime('now', ?) "
        "GROUP BY resolved_model, kind "
        "ORDER BY CASE WHEN protocol LIKE 'laya-%' THEN 1 ELSE 0 END, cost DESC",
        (f"-{days} day",),
    )
    per_key = db.query(
        "SELECT key_id, "
        "CASE WHEN protocol LIKE 'laya-%' THEN 'decision' ELSE 'generative' END AS kind, "
        "COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens, "
        "COALESCE(SUM(cost),0) AS cost FROM request_logs "
        "WHERE ts >= datetime('now', ?) "
        "GROUP BY key_id, kind "
        "ORDER BY CASE WHEN protocol LIKE 'laya-%' THEN 1 ELSE 0 END, cost DESC",
        (f"-{days} day",),
    )
    per_category = db.query(
        "SELECT COALESCE(p.category, mp.category, 'unknown') AS category, COUNT(*) AS requests, "
        "COALESCE(SUM(l.total_tokens),0) AS tokens, COALESCE(SUM(l.cost),0) AS cost "
        "FROM request_logs l "
        "LEFT JOIN models mp ON mp.model_id = l.resolved_model "
        "LEFT JOIN providers p ON p.provider_id = mp.provider_id "
        "WHERE l.ts >= datetime('now', ?) GROUP BY 1 ORDER BY 3 DESC",
        (f"-{days} day",),
    )
    return {"per_day": per_day, "per_model": per_model, "per_key": per_key,
            "per_category": per_category}


def key_records(key_id: str, *, days: int = 7, offset: int = 0, limit: int = 50,
                model: str | None = None, status: str | None = None) -> dict:
    """Per-key consumption ledger (paged, filterable) for billing."""
    flush_logs()
    db = get_db()
    window = f"-{max(1, min(days, 90))} day"
    where = ["key_id = ?"]
    params: list = [key_id]
    if model:
        where.append("resolved_model = ?")
        params.append(model)
    if status:
        where.append("status = ?")
        params.append(status)
    clause = f"WHERE {' AND '.join(where)} AND ts >= datetime('now', ?)"
    params.append(window)
    total = db.one(f"SELECT COUNT(*) AS n FROM request_logs {clause}", tuple(params))["n"]
    rows = db.query(
        f"SELECT request_id, ts, protocol, requested_model, resolved_model, status, status_code, "
        f"prompt_tokens, completion_tokens, total_tokens, cost, latency_ms, error "
        f"FROM request_logs {clause} ORDER BY log_id DESC LIMIT ? OFFSET ?",
        tuple(params) + (limit, offset),
    )
    summary = db.one(
        f"SELECT COUNT(*) AS requests, COALESCE(SUM(total_tokens),0) AS tokens, "
        f"COALESCE(SUM(cost),0) AS cost FROM request_logs {clause}",
        tuple(params),
    )
    return {"total": total, "offset": offset, "limit": limit,
            "items": rows, "summary": summary}


def key_export_rows(key_id: str, *, days: int = 90) -> list[dict]:
    """Flat rows for CSV export (billing)."""
    flush_logs()
    db = get_db()
    window = f"-{max(1, min(days, 365))} day"
    return db.query(
        "SELECT request_id, ts, protocol, requested_model, resolved_model, status, status_code, "
        "prompt_tokens, completion_tokens, total_tokens, cost, latency_ms, error "
        "FROM request_logs WHERE key_id = ? AND ts >= datetime('now', ?) "
        "ORDER BY log_id ASC",
        (key_id, window),
    )
