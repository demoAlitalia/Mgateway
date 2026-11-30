"""Admin console API (HTTP Basic auth, consumed by static/admin.html)."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from . import observability, providers
from .usage_probe import get_probe_overrides, probe_credential
from .config import get_settings
from .db import get_db, new_id, now_iso
from .routing import rule_engine
from .security import generate_key, hash_key, key_preview, require_admin

router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])


# ---------------------------------------------------------------------------
# overview / stats / settings
# ---------------------------------------------------------------------------

@router.get("/overview")
async def overview():
    return observability.overview()

@router.get("/settings")
async def get_settings_api():
    db = get_db()
    env = get_settings()
    laya_url = db.get_setting("laya_url")
    laya_key = db.get_setting("laya_api_key")
    return {
        "default_fallbacks": list(db.get_setting("default_fallbacks", [])),
        "balance_autorefresh": bool(db.get_setting("balance_autorefresh", False)),
        "balance_interval_min": int(db.get_setting("balance_interval_min", 30) or 30),
        "laya_url": laya_url if laya_url else env.laya_url,
        "laya_api_key_set": bool(laya_key if laya_key is not None else env.laya_api_key),
        "laya_api_key_hint": "已配置(不回显)" if (laya_key if laya_key is not None else env.laya_api_key) else "",
        "guard_prefilter": bool(db.get_setting("guard_prefilter", False)),
        "auto_fallback": bool(db.get_setting("auto_fallback", True)),
        "log_retention_days": int(db.get_setting("log_retention_days", 90) or 0),
        "guard_threshold": float(db.get_setting("guard_threshold", 0.85)),
    }


class SettingsPatch(BaseModel):
    default_fallbacks: list[str] | None = None
    balance_autorefresh: bool | None = None
    balance_interval_min: int | None = None
    laya_url: str | None = None
    laya_api_key: str | None = None
    guard_prefilter: bool | None = None
    guard_threshold: float | None = None
    auto_fallback: bool | None = None
    log_retention_days: int | None = None


@router.patch("/settings")
async def patch_settings(body: SettingsPatch):
    if body.laya_url:
        from .egress import validate_outbound_url

        problem = validate_outbound_url(body.laya_url)
        if problem:
            raise HTTPException(400, f"laya_url: {problem}")
    db = get_db()
    if body.default_fallbacks is not None:
        db.set_setting("default_fallbacks", body.default_fallbacks)
    if body.balance_autorefresh is not None:
        db.set_setting("balance_autorefresh", body.balance_autorefresh)
    if body.balance_interval_min is not None:
        db.set_setting("balance_interval_min", max(5, min(int(body.balance_interval_min), 1440)))
    if body.laya_url is not None:
        db.set_setting("laya_url", body.laya_url.strip())
    if body.laya_api_key is not None:
        db.set_setting("laya_api_key", body.laya_api_key.strip())
    if body.guard_prefilter is not None:
        db.set_setting("guard_prefilter", body.guard_prefilter)
    if body.guard_threshold is not None:
        db.set_setting("guard_threshold", max(0.05, min(float(body.guard_threshold), 0.999)))
    if body.auto_fallback is not None:
        db.set_setting("auto_fallback", body.auto_fallback)
    if body.log_retention_days is not None:
        db.set_setting("log_retention_days", max(0, min(int(body.log_retention_days), 3650)))
    return {"ok": True}


@router.get("/stats")
async def stats(days: int = 7):
    return observability.stats(days=max(1, min(days, 90)))


# ---------------------------------------------------------------------------
# api keys
# ---------------------------------------------------------------------------

def _legacy_preview(plain: str | None) -> str | None:
    return (plain[:12] + "…") if plain else None


def _key_view(row: dict) -> dict:
    return {
        "key_id": row["key_id"],
        "name": row.get("name"),
        "key_preview": row.get("key_preview") or _legacy_preview(row.get("api_key")),
        "reserved": row.get("reserved") or 0,
        "rate_limit_rpm": row.get("rate_limit_rpm"),
        "rate_limit_tpm": row.get("rate_limit_tpm"),
        "allowed_models": row.get("allowed_models"),
        "enabled": row.get("enabled"),
        "max_budget": row.get("max_budget"),
        "total_spend": row.get("total_spend"),
        "expires_at": row.get("expires_at"),
        "updated_at": row.get("updated_at"),
    }


@router.get("/keys")
async def list_keys():
    return [_key_view(r) for r in get_db().query("SELECT * FROM api_keys ORDER BY created_at ASC")]


class KeyCreate(BaseModel):
    name: str
    rate_limit_rpm: int | None = None
    rate_limit_tpm: int | None = None
    allowed_models: list[str] | None = None
    max_budget: float | None = None


@router.post("/keys")
async def create_key(body: KeyCreate):
    db = get_db()
    api_key = generate_key()
    key_id = new_id("key")
    # Only the keyed hash is persisted; the plaintext key is shown to the
    # caller once and never stored (api_key column stays NULL).
    db.execute(
        "INSERT INTO api_keys (key_id, name, api_key_hash, api_key, key_preview, "
        "rate_limit_rpm, rate_limit_tpm, allowed_models, enabled, max_budget, created_at, updated_at) "
        "VALUES (?, ?, ?, NULL, ?, ?, ?, ?, 1, ?, ?, ?)",
        (
            key_id, body.name, hash_key(api_key), key_preview(api_key),
            body.rate_limit_rpm, body.rate_limit_tpm,
            json.dumps(body.allowed_models or ["*"]), body.max_budget, now_iso(), now_iso(),
        ),
    )
    row = db.one("SELECT * FROM api_keys WHERE key_id = ?", (key_id,))
    return _key_view(row) | {"api_key": api_key}


class KeyPatch(BaseModel):
    name: str | None = None
    enabled: int | None = None
    rate_limit_rpm: int | None = None
    rate_limit_tpm: int | None = None
    max_budget: float | None = None
    allowed_models: list[str] | None = None


@router.patch("/keys/{key_id}")
async def patch_key(key_id: str, body: KeyPatch):
    db = get_db()
    if not db.one("SELECT 1 FROM api_keys WHERE key_id = ?", (key_id,)):
        raise HTTPException(404, "key not found")
    updates, params = [], []
    for field, value in body.model_dump(exclude_none=True).items():
        if field == "allowed_models":
            updates.append("allowed_models = ?")
            params.append(json.dumps(value))
        else:
            updates.append(f"{field} = ?")
            params.append(value)
    if updates:
        updates.append("updated_at = ?")
        params.append(now_iso())
        db.execute(f"UPDATE api_keys SET {', '.join(updates)} WHERE key_id = ?", tuple(params) + (key_id,))
    return _key_view(db.one("SELECT * FROM api_keys WHERE key_id = ?", (key_id,)))


@router.delete("/keys/{key_id}")
async def delete_key(key_id: str):
    n = get_db().execute("DELETE FROM api_keys WHERE key_id = ?", (key_id,))
    if not n:
        raise HTTPException(404, "key not found")
    return {"ok": True}


# ---------------------------------------------------------------------------
# providers & credentials
# ---------------------------------------------------------------------------

def _provider_view(p: dict) -> dict:
    creds = []
    for c in p.get("credentials", []):
        c = dict(c)
        c.pop("api_key_enc", None)
        c.pop("cookie_enc", None)
        key = c.pop("api_key", "") or ""
        c["key_preview"] = (key[:8] + "…") if key else None
        c["has_key"] = bool(key)
        cookie = c.pop("cookie", None)
        c["has_cookie"] = bool(cookie)
        creds.append(c)
    out = {k: v for k, v in p.items() if k != "credentials"}
    out["credentials"] = creds
    return out


@router.get("/providers")
async def list_providers():
    return [_provider_view(p) for p in providers.list_providers()]


@router.get("/presets")
async def list_presets():
    out = []
    for k, v in providers.PROVIDER_PRESETS.items():
        out.append({
            "key": k,
            "name": v["name"],
            "protocol": v["protocol"],
            "api_base": v["api_base"],
            "currency": v.get("currency", "-"),
            "models": [
                {kk: mv.get(kk) for kk in ("upstream_model", "max_tokens",
                                            "input_cost_per_token", "output_cost_per_token",
                                            "description", "embedding")}
                for mv in v.get("models", [])
            ],
        })
    return out


class PresetCreate(BaseModel):
    preset: str
    api_key: str | None = None
    credential_label: str | None = None


@router.post("/providers/from-preset")
async def create_from_preset(body: PresetCreate):
    from .egress import validate_outbound_url

    preset_base = providers.PROVIDER_PRESETS.get(body.preset, {}).get("api_base", "")
    if preset_base:
        problem = validate_outbound_url(preset_base)
        if problem:
            raise HTTPException(400, f"preset api_base: {problem}")
    if body.preset not in providers.PROVIDER_PRESETS:
        raise HTTPException(404, f"unknown preset '{body.preset}'")
    try:
        p = providers.create_provider_from_preset(body.preset, body.api_key, body.credential_label)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    creds = providers.get_credentials(p["provider_id"])
    return _provider_view({**p, "credentials": creds})


class ProviderCreate(BaseModel):
    name: str
    protocol: str = "openai"
    api_base: str
    api_key: str | None = None
    credential_label: str | None = None


@router.post("/providers")
async def create_provider(body: ProviderCreate):
    if body.protocol not in ("openai", "anthropic"):
        raise HTTPException(400, "protocol must be 'openai' or 'anthropic'")
    from .egress import validate_outbound_url

    problem = validate_outbound_url(body.api_base)
    if problem:
        raise HTTPException(400, problem)
    p = providers.create_provider(body.name, body.protocol, body.api_base)
    if body.api_key:
        providers.add_credential(p["provider_id"], body.credential_label or "default", body.api_key)
    creds = providers.get_credentials(p["provider_id"])
    return _provider_view({**p, "credentials": creds})


class ProviderPatch(BaseModel):
    name: str | None = None
    api_base: str | None = None
    enabled: int | None = None


@router.patch("/providers/{pid}")
async def patch_provider(pid: str, body: ProviderPatch):
    if body.api_base is not None:
        from .egress import validate_outbound_url

        problem = validate_outbound_url(body.api_base)
        if problem:
            raise HTTPException(400, problem)
    db = get_db()
    if not db.one("SELECT 1 FROM providers WHERE provider_id = ?", (pid,)):
        raise HTTPException(404, "provider not found")
    updates, params = [], []
    for field, value in body.model_dump(exclude_none=True).items():
        updates.append(f"{field} = ?")
        params.append(value)
    if updates:
        db.execute(f"UPDATE providers SET {', '.join(updates)} WHERE provider_id = ?", tuple(params) + (pid,))
    return {"ok": True}


@router.delete("/providers/{pid}")
async def delete_provider(pid: str):
    db = get_db()
    n = db.execute("DELETE FROM providers WHERE provider_id = ?", (pid,))
    db.execute("DELETE FROM credentials WHERE provider_id = ?", (pid,))
    db.execute("DELETE FROM models WHERE provider_id = ?", (pid,))
    if not n:
        raise HTTPException(404, "provider not found")
    return {"ok": True}


class CredentialCreate(BaseModel):
    label: str = "default"
    api_key: str
    priority: int = 0
    weight: int = 1
    cookie: str | None = None


class CredentialUpdate(BaseModel):
    label: str | None = None
    api_key: str | None = None
    priority: int | None = None
    weight: int | None = None
    enabled: bool | None = None
    cookie: str | None = None


@router.post("/providers/{pid}/credentials")
async def add_credential(pid: str, body: CredentialCreate):
    if not providers.get_provider(pid):
        raise HTTPException(404, "provider not found")
    cred = providers.add_credential(pid, body.label, body.api_key, body.priority, body.weight,
                                    body.cookie)
    return {"credential_id": cred["credential_id"]}


@router.patch("/credentials/{cid}")
async def update_credential(cid: str, body: CredentialUpdate):
    cred = providers.update_credential(
        cid, label=body.label, api_key=body.api_key, priority=body.priority,
        weight=body.weight, enabled=body.enabled, cookie=body.cookie)
    if cred is None:
        raise HTTPException(404, "credential not found")
    return {"ok": True}


@router.delete("/credentials/{cid}")
async def delete_credential(cid: str):
    n = get_db().execute("DELETE FROM credentials WHERE credential_id = ?", (cid,))
    if not n:
        raise HTTPException(404, "credential not found")
    return {"ok": True}


@router.post("/providers/{pid}/check")
async def check_provider(pid: str):
    return await providers.check_provider(pid)


@router.post("/providers/{pid}/usage")
async def provider_usage(pid: str):
    """Probe every enabled credential's balance/usage on its vendor console."""
    provider = providers.get_provider(pid)
    if provider is None:
        raise HTTPException(404, "provider not found")
    creds = [c for c in providers.get_credentials(pid) if c.get("enabled")]
    if not creds:
        raise HTTPException(400, "no enabled credentials to probe")
    results = [await probe_credential(provider, cred) for cred in creds]
    return {"provider_id": pid, "results": results}


class ProbeConfig(BaseModel):
    path: str
    kind: str = "balance"
    mapping: dict[str, str]


@router.get("/providers/{pid}/probe-config")
async def get_probe_config(pid: str):
    return {"override": get_probe_overrides().get(pid)}


@router.put("/providers/{pid}/probe-config")
async def set_probe_config(pid: str, body: ProbeConfig):
    if providers.get_provider(pid) is None:
        raise HTTPException(404, "provider not found")
    overrides = get_probe_overrides()
    overrides[pid] = {"path": body.path, "kind": body.kind, "mapping": body.mapping}
    get_db().set_setting("probe_overrides", overrides)
    return {"ok": True}


@router.delete("/providers/{pid}/probe-config")
async def delete_probe_config(pid: str):
    overrides = get_probe_overrides()
    if pid in overrides:
        overrides.pop(pid)
        get_db().set_setting("probe_overrides", overrides)
    return {"ok": True}


@router.get("/tasks")
async def background_tasks():
    """Supervised background job status (runs / failures / last error)."""
    from . import tasks

    return {"items": tasks.status()}


@router.get("/laya/health")
async def laya_health():
    from .laya_client import laya_health as _probe
    return await _probe()


@router.get("/providers/usage/local")
async def providers_usage_local(days: int = 7):
    return {"days": max(1, min(days, 90)),
            "items": observability.provider_local_usage(max(1, min(days, 90)))}


@router.get("/usage/snapshots")
async def usage_snapshots(limit: int = 50):
    items = get_db().query(
        "SELECT s.id, s.credential_id, s.provider_id, s.ts, s.ok, s.balance, s.currency, "
        "s.used, s.error, c.label, substr(c.api_key, 1, 8) AS key_preview "
        "FROM usage_snapshots s LEFT JOIN credentials c ON c.credential_id = s.credential_id "
        "ORDER BY s.id DESC LIMIT ?", (max(1, min(limit, 200)),))
    return {"items": items}

@router.get("/usage/latest")
async def usage_latest():
    """Latest balance snapshot per credential (for the overview panel)."""
    items = get_db().query(
        "SELECT s.id, s.credential_id, s.provider_id, s.ts, s.ok, s.kind, s.balance, s.currency, "
        "s.used, s.quota, s.usage_pct, s.plan_name, s.limits_json, s.error, c.label, "
        "substr(c.api_key, 1, 8) AS key_preview, p.name AS provider_name "
        "FROM usage_snapshots s "
        "JOIN credentials c ON c.credential_id = s.credential_id AND c.enabled = 1 "
        "LEFT JOIN providers p ON p.provider_id = s.provider_id "
        "WHERE s.id = (SELECT MAX(id) FROM usage_snapshots WHERE credential_id = s.credential_id) "
        "ORDER BY s.id DESC")
    for it in items:
        if it.get("limits_json"):
            try:
                it["limits"] = json.loads(it.pop("limits_json"))
            except ValueError:
                it["limits"] = []
        else:
            it.pop("limits_json", None)
    return {"items": items}


@router.post("/usage/refresh")
async def usage_refresh():
    """Probe every enabled credential across all providers right now."""
    out = []
    for p in providers.list_providers():
        if not p.get("enabled"):
            continue
        for cred in p.get("credentials", []):
            if not cred.get("enabled"):
                continue
            out.append(await probe_credential(p, cred))
    return {"probed": len(out), "results": out}


@router.post("/logs/purge")
async def purge_logs(request_body: dict):
    days = int(request_body.get("days") or 0)
    if days <= 0:
        raise HTTPException(400, "days must be > 0")
    from .observability import purge_old_logs

    deleted = purge_old_logs(days)
    return {"deleted": deleted, "days": days}


@router.get("/keys/{key_id}/usage")
async def key_usage(key_id: str, days: int = 7):
    db = get_db()
    key = db.one(
        "SELECT key_id, name, total_spend, max_budget, rate_limit_rpm, rate_limit_tpm "
        "FROM api_keys WHERE key_id = ?", (key_id,))
    if key is None:
        raise HTTPException(404, "key not found")
    window = f"-{max(1, min(days, 90))} day"
    totals = db.one(
        "SELECT COUNT(*) AS requests, COALESCE(SUM(total_tokens), 0) AS tokens, "
        "COALESCE(SUM(cost), 0) AS cost, "
        "COALESCE(SUM(CASE WHEN status != 'success' THEN 1 ELSE 0 END), 0) AS errors "
        "FROM request_logs WHERE key_id = ? AND ts >= datetime('now', ?)", (key_id, window))
    per_day = db.query(
        "SELECT date(ts) AS day, COUNT(*) AS requests, COALESCE(SUM(total_tokens), 0) AS tokens, "
        "COALESCE(SUM(cost), 0) AS cost FROM request_logs "
        "WHERE key_id = ? AND ts >= datetime('now', ?) GROUP BY date(ts) ORDER BY day", (key_id, window))
    per_model = db.query(
        "SELECT resolved_model AS model, COUNT(*) AS requests, COALESCE(SUM(total_tokens), 0) AS tokens, "
        "COALESCE(SUM(cost), 0) AS cost FROM request_logs "
        "WHERE key_id = ? AND ts >= datetime('now', ?) GROUP BY resolved_model ORDER BY cost DESC", (key_id, window))
    return {"key": key, "days": days, "totals": totals, "per_day": per_day, "per_model": per_model}


@router.get("/keys/{key_id}/records")
async def key_records(key_id: str, days: int = 7, offset: int = 0, limit: int = 50,
                      model: str | None = None, status: str | None = None):
    if not get_db().one("SELECT 1 FROM api_keys WHERE key_id = ?", (key_id,)):
        raise HTTPException(404, "key not found")
    return observability.key_records(
        key_id, days=days, offset=offset, limit=min(max(1, limit), 200),
        model=model, status=status)


@router.get("/keys/{key_id}/export.csv")
async def key_export_csv(key_id: str, days: int = 90):
    if not get_db().one("SELECT 1 FROM api_keys WHERE key_id = ?", (key_id,)):
        raise HTTPException(404, "key not found")
    rows = observability.key_export_rows(key_id, days=days)
    import csv as _csv
    import io as _io

    buf = _io.StringIO()
    if rows:
        writer = _csv.DictWriter(buf, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)
    data = "\ufeff" + buf.getvalue()
    return Response(content=data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="key-{key_id}.csv"'})


@router.post("/caches/clear")
async def clear_caches():
    from gateway.api import _get_embed_cache, _get_guard_cache

    _get_embed_cache().clear()
    _get_guard_cache().clear()
    return {"ok": True}


@router.get("/breaker/status")
async def breaker_status():
    from . import breaker

    return {"open": breaker.open_providers()}


@router.get("/strata/status")
async def strata_status():
    from . import strata_monitor

    return strata_monitor.snapshot()


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------

@router.get("/models")
async def list_models(category: str | None = None):
    if category:
        from .categories import effective_category

        rows = get_db().query("SELECT * FROM models ORDER BY model_id ASC")
        provs = {p["provider_id"]: p for p in get_db().query("SELECT * FROM providers")}
        return [m for m in rows if effective_category(m, provs.get(m["provider_id"])) == category]
    return get_db().query("SELECT * FROM models ORDER BY model_id ASC")


class ModelCreate(BaseModel):
    model_id: str
    provider_id: str
    upstream_model: str
    max_tokens: int | None = None
    input_cost_per_token: float | None = None
    output_cost_per_token: float | None = None
    cache_read_input_cost_per_token: float | None = None
    cache_write_input_cost_per_token: float | None = None
    description: str | None = None
    category: str | None = None
    context_length: int | None = None

    def validated_costs(self) -> dict:
        """Reject negative / absurd per-token prices (they would distort budgets)."""
        out = {}
        for field in ("input_cost_per_token", "output_cost_per_token",
                      "cache_read_input_cost_per_token", "cache_write_input_cost_per_token"):
            value = getattr(self, field)
            if value is None:
                out[field] = None
                continue
            if value < 0:
                raise HTTPException(400, f"{field} must be >= 0")
            if value > 0.01:
                raise HTTPException(400, f"{field} looks wrong (per-token price > 0.01)")
            out[field] = value
        return out


@router.post("/models")
async def create_model(body: ModelCreate):
    if not providers.get_provider(body.provider_id):
        raise HTTPException(404, "provider not found")
    costs = body.validated_costs()
    m = providers.create_model(
        body.model_id, body.provider_id, body.upstream_model,
        max_tokens=body.max_tokens,
        input_cost_per_token=costs["input_cost_per_token"],
        output_cost_per_token=costs["output_cost_per_token"],
        cache_read_input_cost_per_token=costs["cache_read_input_cost_per_token"],
        cache_write_input_cost_per_token=costs["cache_write_input_cost_per_token"],
        description=body.description,
        category=body.category,
        context_length=body.context_length,
    )
    return m


class ModelPatch(BaseModel):
    upstream_model: str | None = None
    max_tokens: int | None = None
    input_cost_per_token: float | None = None
    output_cost_per_token: float | None = None
    cache_read_input_cost_per_token: float | None = None
    cache_write_input_cost_per_token: float | None = None
    description: str | None = None
    category: str | None = None
    context_length: int | None = None
    enabled: int | None = None


@router.patch("/models")
async def patch_model_query(model_id: str, body: ModelPatch):
    return await _patch_model(model_id, body)


@router.patch("/models/{model_id:path}")
async def patch_model(model_id: str, body: ModelPatch):
    return await _patch_model(model_id, body)


async def _patch_model(model_id: str, body: ModelPatch):
    updates, params = [], []
    for field, value in body.model_dump(exclude_none=True).items():
        updates.append(f"{field} = ?")
        params.append(value)
    if updates:
        get_db().execute(f"UPDATE models SET {', '.join(updates)} WHERE model_id = ?", tuple(params) + (model_id,))
    row = get_db().one("SELECT * FROM models WHERE model_id = ?", (model_id,))
    if not row:
        raise HTTPException(404, "model not found")
    return row


@router.delete("/models")
async def delete_model_query(model_id: str):
    return await _delete_model(model_id)


@router.delete("/models/{model_id:path}")
async def delete_model(model_id: str):
    return await _delete_model(model_id)


async def _delete_model(model_id: str):
    n = get_db().execute("DELETE FROM models WHERE model_id = ?", (model_id,))
    if not n:
        raise HTTPException(404, "model not found")
    return {"ok": True}


# ---------------------------------------------------------------------------
# routing rules
# ---------------------------------------------------------------------------

def _rule_view(row: dict) -> dict:
    return {
        "rule_id": row["rule_id"],
        "name": row["name"],
        "priority": row["priority"],
        "enabled": row["enabled"],
        "hits": row["hits"],
        "conditions": json.loads(row["conditions_json"] or "[]"),
        "rewrites": json.loads(row["rewrites_json"] or "[]"),
        "fallback_models": json.loads(row["fallback_models_json"] or "[]"),
    }


@router.get("/rules")
async def list_rules():
    return [_rule_view(r) for r in get_db().query(
        "SELECT * FROM routing_rules ORDER BY priority ASC, created_at ASC")]


class RuleCreate(BaseModel):
    name: str
    conditions: list[dict]
    rewrites: list[dict] = []
    fallback_models: list[str] = []
    enabled: int = 1


@router.post("/rules")
async def create_rule(body: RuleCreate):
    db = get_db()
    min_priority = db.one("SELECT COALESCE(MIN(priority), 0) AS p FROM routing_rules")["p"]
    rid = new_id("rule")
    db.execute(
        "INSERT INTO routing_rules (rule_id, name, priority, enabled, conditions_json, rewrites_json, "
        "fallback_models_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (rid, body.name, min_priority - 1, body.enabled,
         json.dumps(body.conditions, ensure_ascii=False),
         json.dumps(body.rewrites, ensure_ascii=False),
         json.dumps(body.fallback_models, ensure_ascii=False), now_iso()),
    )
    rule_engine.invalidate()
    return _rule_view(db.one("SELECT * FROM routing_rules WHERE rule_id = ?", (rid,)))


class RulePatch(BaseModel):
    name: str | None = None
    enabled: int | None = None
    conditions: list[dict] | None = None
    rewrites: list[dict] | None = None
    fallback_models: list[str] | None = None


@router.patch("/rules/{rid}")
async def patch_rule(rid: str, body: RulePatch):
    db = get_db()
    if not db.one("SELECT 1 FROM routing_rules WHERE rule_id = ?", (rid,)):
        raise HTTPException(404, "rule not found")
    updates, params = [], []
    d = body.model_dump(exclude_none=True)
    for field in ("name", "enabled"):
        if field in d:
            updates.append(f"{field} = ?")
            params.append(d[field])
    for field, col in (("conditions", "conditions_json"), ("rewrites", "rewrites_json"),
                       ("fallback_models", "fallback_models_json")):
        if field in d:
            updates.append(f"{col} = ?")
            params.append(json.dumps(d[field], ensure_ascii=False))
    if updates:
        db.execute(f"UPDATE routing_rules SET {', '.join(updates)} WHERE rule_id = ?", tuple(params) + (rid,))
    rule_engine.invalidate()
    return _rule_view(db.one("SELECT * FROM routing_rules WHERE rule_id = ?", (rid,)))


@router.post("/rules/{rid}/move")
async def move_rule(rid: str, request: Request):
    body = await request.json()
    direction = body.get("direction")
    if direction not in ("up", "down"):
        raise HTTPException(400, "direction must be 'up' or 'down'")
    db = get_db()
    rules = db.query("SELECT rule_id, priority FROM routing_rules ORDER BY priority ASC, created_at ASC")
    idx = next((i for i, r in enumerate(rules) if r["rule_id"] == rid), None)
    if idx is None:
        raise HTTPException(404, "rule not found")
    swap_idx = idx - 1 if direction == "up" else idx + 1
    if 0 <= swap_idx < len(rules):
        a, b = rules[idx], rules[swap_idx]
        db.execute("UPDATE routing_rules SET priority = ? WHERE rule_id = ?", (b["priority"], a["rule_id"]))
        db.execute("UPDATE routing_rules SET priority = ? WHERE rule_id = ?", (a["priority"], b["rule_id"]))
    rule_engine.invalidate()
    return {"ok": True}


@router.delete("/rules/{rid}")
async def delete_rule(rid: str):
    n = get_db().execute("DELETE FROM routing_rules WHERE rule_id = ?", (rid,))
    rule_engine.invalidate()
    if not n:
        raise HTTPException(404, "rule not found")
    return {"ok": True}


# ---------------------------------------------------------------------------
# request logs
# ---------------------------------------------------------------------------

@router.get("/logs")
async def query_logs(limit: int = 50, offset: int = 0, status: str | None = None,
                     model: str | None = None, key_id: str | None = None):
    return observability.query_logs(
        limit=max(1, min(limit, 200)), offset=max(0, offset),
        status=status, model=model, key_id=key_id,
    )


@router.get("/logs/{request_id}")
async def get_log_detail(request_id: str):
    row = observability.get_log_by_request_id(request_id)
    if row is None:
        raise HTTPException(404, "log not found")
    for field in ("request_body", "response_body"):
        if isinstance(row.get(field), str):
            try:
                row[field] = json.loads(row[field])
            except json.JSONDecodeError:
                pass
    return row


# ---------------------------------------------------------------------------
# one-click import from legacy litellm_config.yaml
# ---------------------------------------------------------------------------

class LitellmImport(BaseModel):
    yaml_content: str


@router.post("/import/litellm")
async def import_litellm(body: LitellmImport):
    """Import model_list entries from a LiteLLM config into providers/models."""
    import yaml

    try:
        cfg = yaml.safe_load(body.yaml_content)
    except yaml.YAMLError as exc:
        raise HTTPException(400, f"invalid YAML: {exc}")
    imported, skipped = [], []
    env = (cfg.get("environment_variables") or {})
    for entry in cfg.get("model_list") or []:
        params = entry.get("litellm_params") or {}
        model_name = entry.get("model_name")
        upstream = params.get("model", "")
        if not model_name or not upstream:
            skipped.append(model_name or upstream)
            continue
        api_key = params.get("api_key") or ""
        if api_key.startswith("os.environ/"):
            api_key = env.get(api_key.split("/", 1)[1], "")
        api_base = params.get("api_base")
        if not api_base:
            # infer api_base from the upstream prefix (preset-style)
            prefix = upstream.split("/", 1)[0] if "/" in upstream else ""
            preset = providers.PROVIDER_PRESETS.get(prefix)
            if preset:
                api_base = preset["api_base"]
        # infer protocol
        if upstream.startswith("anthropic/") or "anthropic" in (api_base or ""):
            protocol = "anthropic"
        else:
            protocol = "openai"
        upstream_model = upstream.split("/", 1)[1] if "/" in upstream else upstream
        # provider identity: by api_base; always create so models have a home
        import hashlib as _hashlib
        pid = "prov_" + _hashlib.sha256((api_base or upstream_model).encode()).hexdigest()[:16]
        if not get_db().one("SELECT 1 FROM providers WHERE provider_id = ?", (pid,)):
            providers.create_provider(
                (api_base or upstream_model).split("//")[-1].split("/")[0] or upstream_model,
                protocol, api_base or "", provider_id=pid,
            )
        info = entry.get("model_info") or {}
        providers.create_model(
            model_id=model_name, provider_id=pid, upstream_model=upstream_model,
            max_tokens=info.get("max_tokens"),
            input_cost_per_token=info.get("input_cost_per_token"),
            output_cost_per_token=info.get("output_cost_per_token"),
        )
        if api_key:
            existing = get_db().one("SELECT credential_id FROM credentials WHERE provider_id = ?", (pid,))
            if not existing:
                providers.add_credential(pid, "imported", api_key)
        imported.append(model_name)
    return {"imported": imported, "skipped": skipped}
