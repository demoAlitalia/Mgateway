"""Provider registry, model registry and the credential pool.

Inspired by CCR: each provider has a protocol (openai | anthropic) and an
api_base; each provider owns a pool of credentials with priority/weight,
rotated per request and put into cooldown on failures (429 / 5xx / 401).
"""
from __future__ import annotations

import random
import time
from datetime import datetime, timedelta, timezone

from .config import get_settings
from .db import get_db, new_id, now_iso

# CCR-style provider presets: one-command provider onboarding
PROVIDER_PRESETS: dict[str, dict] = {
    # Prices are USD per token (public list prices, CNY converted at ~7.2).
    # All values are editable later in the console (供应商与模型 → 编辑模型).
    "deepseek": {
        "name": "DeepSeek",
        "protocol": "openai",
        "api_base": "https://api.deepseek.com/v1",
        "currency": "USD",
        "models": [
            {"upstream_model": "deepseek-chat", "max_tokens": 8192,
             "input_cost_per_token": 2.7e-07, "output_cost_per_token": 1.1e-06,
             "description": "V3.x 通用对话 $0.27/M in · $1.10/M out"},
            {"upstream_model": "deepseek-reasoner", "max_tokens": 8192,
             "input_cost_per_token": 5.5e-07, "output_cost_per_token": 2.19e-06,
             "description": "R1 推理模型 $0.55/M in · $2.19/M out"},
        ],
    },
    "zhipu": {
        "name": "智谱 GLM",
        "protocol": "openai",
        "api_base": "https://open.bigmodel.cn/api/paas/v4",
        "currency": "CNY",
        "models": [
            {"upstream_model": "glm-4-flash", "max_tokens": 4096,
             "input_cost_per_token": 0.0, "output_cost_per_token": 0.0,
             "description": "免费档"},
            {"upstream_model": "glm-4-plus", "max_tokens": 8192,
             "input_cost_per_token": 6.94e-06, "output_cost_per_token": 6.94e-06,
             "description": "旗舰 ¥50/M"},
            {"upstream_model": "glm-4-air", "max_tokens": 8192,
             "input_cost_per_token": 1.39e-07, "output_cost_per_token": 1.39e-07,
             "description": "高性价比 ¥1/M"},
            {"upstream_model": "embedding-3", "input_cost_per_token": 6.9e-08,
             "description": "向量模型(仅 /v1/embeddings)¥0.5/M", "embedding": True},
            {"upstream_model": "glm-5.2", "max_tokens": 4096,
             "description": "价格以官方页面为准,请在控制台录入"},
        ],
    },
    "moonshot": {
        "name": "Moonshot Kimi",
        "protocol": "openai",
        "api_base": "https://api.moonshot.cn/v1",
        "currency": "CNY",
        "models": [
            {"upstream_model": "moonshot-v1-8k", "max_tokens": 8192,
             "input_cost_per_token": 1.67e-06, "output_cost_per_token": 1.67e-06,
             "description": "¥12/M"},
            {"upstream_model": "moonshot-v1-32k", "max_tokens": 32768,
             "input_cost_per_token": 3.33e-06, "output_cost_per_token": 3.33e-06,
             "description": "¥24/M"},
            {"upstream_model": "moonshot-v1-128k", "max_tokens": 131072,
             "input_cost_per_token": 8.33e-06, "output_cost_per_token": 8.33e-06,
             "description": "¥60/M"},
            {"upstream_model": "kimi-k2-0905-preview", "max_tokens": 8192,
             "input_cost_per_token": 5.6e-07, "output_cost_per_token": 2.22e-06,
             "description": "K2 ≈¥4/M in · ¥16/M out"},
        ],
    },
    "qwen": {
        "name": "通义千问 Qwen (DashScope)",
        "protocol": "openai",
        "api_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "currency": "CNY",
        "models": [
            {"upstream_model": "qwen-turbo", "max_tokens": 8192,
             "input_cost_per_token": 4.17e-08, "output_cost_per_token": 8.33e-08,
             "description": "¥0.3/M in · ¥0.6/M out"},
            {"upstream_model": "qwen-plus", "max_tokens": 131072,
             "input_cost_per_token": 1.11e-07, "output_cost_per_token": 2.78e-07,
             "description": "¥0.8/M in · ¥2/M out"},
            {"upstream_model": "qwen-max", "max_tokens": 32768,
             "input_cost_per_token": 3.33e-07, "output_cost_per_token": 1.33e-06,
             "description": "¥2.4/M in · ¥9.6/M out"},
            {"upstream_model": "text-embedding-v4", "input_cost_per_token": 6.9e-08,
             "description": "向量模型(仅 /v1/embeddings)¥0.5/M", "embedding": True},
        ],
    },
    "stepfun": {
        "name": "阶跃星辰 Step",
        "protocol": "openai",
        "api_base": "https://api.stepfun.com/v1",
        "currency": "CNY",
        "models": [
            {"upstream_model": "step-1-8k", "max_tokens": 8192,
             "input_cost_per_token": 1.53e-06, "output_cost_per_token": 1.53e-06,
             "description": "¥11/M"},
            {"upstream_model": "step-1-32k", "max_tokens": 32768,
             "input_cost_per_token": 3.33e-06, "output_cost_per_token": 3.33e-06,
             "description": "¥24/M"},
            {"upstream_model": "step-2-16k", "max_tokens": 16384,
             "input_cost_per_token": 5.28e-06, "output_cost_per_token": 5.28e-06,
             "description": "¥38/M"},
            {"upstream_model": "step-1v-8k", "max_tokens": 8192,
             "input_cost_per_token": 1.53e-06, "output_cost_per_token": 1.53e-06,
             "description": "多模态视觉 ¥11/M"},
        ],
    },
    "siliconflow": {
        "name": "硅基流动 SiliconFlow(含小米 MiMo)",
        "protocol": "openai",
        "api_base": "https://api.siliconflow.cn/v1",
        "currency": "CNY",
        "models": [
            {"upstream_model": "XiaomiMiMo/MiMo-7B-RL", "max_tokens": 8192,
             "description": "小米 MiMo 推理模型,价格以平台为准"},
            {"upstream_model": "deepseek-ai/DeepSeek-V3", "max_tokens": 8192,
             "description": "价格以平台为准"},
            {"upstream_model": "Qwen/Qwen2.5-72B-Instruct", "max_tokens": 32768,
             "description": "价格以平台为准"},
            {"upstream_model": "BAAI/bge-m3", "input_cost_per_token": 0.0,
             "description": "向量模型(仅 /v1/embeddings)", "embedding": True},
        ],
    },
    "openrouter": {
        "name": "OpenRouter",
        "protocol": "openai",
        "api_base": "https://openrouter.ai/api/v1",
        "currency": "USD",
        "models": [],
    },
    "anthropic": {
        "name": "Anthropic",
        "protocol": "anthropic",
        "api_base": "https://api.anthropic.com",
        "currency": "USD",
        "models": [
            {"upstream_model": "claude-sonnet-4-20250514", "max_tokens": 8192},
        ],
    },
    "ollama": {
        "name": "Ollama (local)",
        "protocol": "openai",
        "api_base": "http://127.0.0.1:11434/v1",
        "currency": "-",
        "models": [],
    },
}


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------

def _decrypt_credential(row: dict) -> dict:
    """Fill api_key/cookie from the encrypted columns (plaintext columns are legacy)."""
    from .crypto import decrypt

    enc_key = row.get("api_key_enc")
    if enc_key:
        row["api_key"] = decrypt(enc_key) or ""
    enc_cookie = row.get("cookie_enc")
    if enc_cookie:
        row["cookie"] = decrypt(enc_cookie)
    return row


def get_credentials(provider_id: str) -> list[dict]:
    rows = get_db().query(
        "SELECT credential_id, provider_id, label, api_key, api_key_enc, cookie, cookie_enc, "
        "priority, weight, enabled, cooldown_until, total_requests, total_tokens, total_spend, created_at "
        "FROM credentials WHERE provider_id = ? ORDER BY priority ASC, created_at ASC",
        (provider_id,),
    )
    return [_decrypt_credential(r) for r in rows]


def list_providers() -> list[dict]:
    db = get_db()
    out = []
    for p in db.query("SELECT * FROM providers ORDER BY created_at ASC"):
        p["credentials"] = get_credentials(p["provider_id"])
        out.append(p)
    return out


def create_provider(name: str, protocol: str, api_base: str, *,
                     provider_id: str | None = None, category: str | None = None) -> dict:
    from .categories import infer_category

    db = get_db()
    pid = provider_id or new_id("prov")
    category = category or infer_category(api_base)
    db.execute(
        "INSERT INTO providers (provider_id, name, protocol, api_base, category, enabled, created_at) "
        "VALUES (?, ?, ?, ?, ?, 1, ?)",
        (pid, name, protocol, api_base, category, now_iso()),
    )
    return db.one("SELECT * FROM providers WHERE provider_id = ?", (pid,))


def create_provider_from_preset(preset_key: str, api_key: str | None, credential_label: str | None = None) -> dict:
    preset = PROVIDER_PRESETS[preset_key]
    pid = f"prov_{preset_key}"
    if get_db().one("SELECT 1 FROM providers WHERE provider_id = ?", (pid,)):
        raise ValueError(f"provider '{preset_key}' already exists")
    provider = create_provider(preset["name"], preset["protocol"], preset["api_base"], provider_id=pid)
    if api_key:
        add_credential(pid, credential_label or "default", api_key)
    for m in preset.get("models", []):
        create_model(
            model_id=m["upstream_model"],
            provider_id=pid,
            upstream_model=m["upstream_model"],
            max_tokens=m.get("max_tokens"),
            input_cost_per_token=m.get("input_cost_per_token"),
            output_cost_per_token=m.get("output_cost_per_token"),
        )
    return provider


def get_provider(pid: str) -> dict | None:
    return get_db().one("SELECT * FROM providers WHERE provider_id = ?", (pid,))


# ---------------------------------------------------------------------------
# credentials (the pool)
# ---------------------------------------------------------------------------

def add_credential(provider_id: str, label: str, api_key: str, priority: int = 0, weight: int = 1,
                   cookie: str | None = None) -> dict:
    from .crypto import encrypt

    db = get_db()
    cid = new_id("cred")
    # The real secret only lives in the encrypted column; `api_key` stays '' so
    # the NOT NULL constraint holds without storing plaintext.
    db.execute(
        "INSERT INTO credentials (credential_id, provider_id, label, api_key, api_key_enc, "
        "cookie, cookie_enc, priority, weight, enabled, created_at) "
        "VALUES (?, ?, ?, '', ?, NULL, ?, ?, ?, 1, ?)",
        (cid, provider_id, label, encrypt(api_key), encrypt(cookie), priority, weight, now_iso()),
    )
    return _decrypt_credential(db.one("SELECT * FROM credentials WHERE credential_id = ?", (cid,)))


def update_credential(cid: str, **fields) -> dict | None:
    """Partial update of a credential (label / api_key / cookie / priority / weight / enabled)."""
    from .crypto import encrypt

    allowed = {"label", "api_key", "cookie", "priority", "weight", "enabled"}
    sets = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not sets:
        return _decrypt_credential(
            get_db().one("SELECT * FROM credentials WHERE credential_id = ?", (cid,)))
    columns: dict[str, object] = {}
    if "api_key" in sets:
        columns["api_key"] = ""
        columns["api_key_enc"] = encrypt(sets.pop("api_key"))
    if "cookie" in sets:
        columns["cookie"] = None
        columns["cookie_enc"] = encrypt(sets.pop("cookie"))
    columns.update(sets)
    assign = ", ".join(f"{k} = ?" for k in columns)
    get_db().execute(
        f"UPDATE credentials SET {assign} WHERE credential_id = ?",
        (*columns.values(), cid))
    return _decrypt_credential(
        get_db().one("SELECT * FROM credentials WHERE credential_id = ?", (cid,)))


def _in_cooldown(cred: dict) -> bool:
    until = cred.get("cooldown_until")
    if not until:
        return False
    try:
        return datetime.fromisoformat(until) > datetime.now(timezone.utc)
    except ValueError:
        return False


def pick_credential(provider_id: str) -> dict | None:
    """Weighted pick among same-priority, non-cooldown credentials (CCR-style)."""
    db = get_db()
    creds = [
        _decrypt_credential(c)
        for c in db.query(
            "SELECT * FROM credentials WHERE provider_id = ? AND enabled = 1 ORDER BY priority ASC",
            (provider_id,),
        )
        if not _in_cooldown(c)
    ]
    if not creds:
        return None
    highest_priority = creds[0]["priority"]
    pool = [c for c in creds if c["priority"] == highest_priority]
    weights = [max(1, c.get("weight") or 1) for c in pool]
    return random.choices(pool, weights=weights, k=1)[0]


def _cooldown_remaining(cred: dict) -> float:
    until = cred.get("cooldown_until")
    if not until:
        return 0.0
    try:
        return max(0.0, (datetime.fromisoformat(until) - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, TypeError):
        return 0.0


def ordered_credentials(provider_id: str, exclude: set[str] | None = None,
                        limit: int | None = None, probe: bool = False) -> list[dict]:
    """Credentials to try for one request, priority then weight order.

    ``probe=True`` (used only when nothing else is available) lets through a
    credential whose cooldown is the *transient* 5xx kind, so a single-key
    provider is not hard-down for the whole window; 401/429 cooldowns (auth /
    rate-limit) are never probed.
    """
    from .config import get_settings

    exclude = exclude or set()
    rows = [_decrypt_credential(c) for c in get_db().query(
        "SELECT * FROM credentials WHERE provider_id = ? AND enabled = 1 "
        "ORDER BY priority ASC, created_at ASC",
        (provider_id,),
    )]
    creds = [c for c in rows if not _in_cooldown(c) and c["credential_id"] not in exclude]
    if not creds and probe and get_settings().cooldown_probe:
        probe_window = get_settings().cooldown_5xx + 2.0
        creds = [c for c in rows if c["credential_id"] not in exclude
                 and 0 < _cooldown_remaining(c) <= probe_window]
    if limit is not None:
        creds = creds[:limit]
    return creds


def report_credential_result(credential_id: str, *, success: bool, status_code: int | None = None) -> None:
    """Update pool counters and apply cooldowns on failures (CCR-style)."""
    db = get_db()
    s = get_settings()
    if success:
        db.execute(
            "UPDATE credentials SET total_requests = total_requests + 1 "
            "WHERE credential_id = ?",
            (credential_id,),
        )
        return
    if status_code in (401, 403):
        seconds = s.cooldown_auth
    elif status_code == 429:
        seconds = s.cooldown_429
    elif status_code is None or status_code >= 500:
        seconds = s.cooldown_5xx
    else:
        # other 4xx (bad request, unknown model...) is OUR side's fault,
        # not the credential's - count it but never cool the pool down
        db.execute(
            "UPDATE credentials SET total_requests = total_requests + 1 WHERE credential_id = ?",
            (credential_id,),
        )
        return
    until = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    db.execute(
        "UPDATE credentials SET total_requests = total_requests + 1, cooldown_until = ? "
        "WHERE credential_id = ?",
        (until, credential_id),
    )


def credit_credential_usage(credential_id: str, tokens: int, cost: float) -> None:
    if not credential_id:
        return
    get_db().execute(
        "UPDATE credentials SET total_tokens = total_tokens + ?, total_spend = total_spend + ? "
        "WHERE credential_id = ?",
        (tokens, cost, credential_id),
    )


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------

def list_models(enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM models"
    if enabled_only:
        sql += " WHERE enabled = 1"
    return get_db().query(sql + " ORDER BY model_id ASC")


def get_model(model_id: str) -> dict | None:
    return get_db().one("SELECT * FROM models WHERE model_id = ? AND enabled = 1", (model_id,))


def create_model(
    model_id: str,
    provider_id: str,
    upstream_model: str,
    *,
    max_tokens: int | None = None,
    input_cost_per_token: float | None = None,
    output_cost_per_token: float | None = None,
    cache_read_input_cost_per_token: float | None = None,
    cache_write_input_cost_per_token: float | None = None,
    description: str | None = None,
    display_name: str | None = None,
    category: str | None = None,
    context_length: int | None = None,
) -> dict:
    db = get_db()
    # category=None means "inherit provider"; never clobber an explicit value.
    db.execute(
        "INSERT OR REPLACE INTO models (model_id, provider_id, upstream_model, display_name, max_tokens, "
        "input_cost_per_token, output_cost_per_token, cache_read_input_cost_per_token, "
        "cache_write_input_cost_per_token, description, category, context_length, enabled, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
        (model_id, provider_id, upstream_model, display_name, max_tokens,
         input_cost_per_token, output_cost_per_token, cache_read_input_cost_per_token,
         cache_write_input_cost_per_token, description, category, context_length, now_iso()),
    )
    return db.one("SELECT * FROM models WHERE model_id = ?", (model_id,))


def compute_cost(model: dict, usage, completion_tokens: int | None = None) -> float:
    """Cost for one request, cache-aware and rounded to 1e-8 USD.

    Accepts either an ``NUsage``-like object or ``(prompt, completion)`` ints.
    Cache-hit tokens are priced with the model's cache rate when configured,
    otherwise they fall back to the normal input rate.
    """
    if completion_tokens is None:
        prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        cache_read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cache_write = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
    else:
        prompt_tokens = int(usage or 0)
        completion = int(completion_tokens or 0)
        cache_read = 0
        cache_write = 0

    in_rate = model.get("input_cost_per_token") or 0.0
    out_rate = model.get("output_cost_per_token") or 0.0
    cr_rate = model.get("cache_read_input_cost_per_token")
    cw_rate = model.get("cache_write_input_cost_per_token")
    cr_rate = in_rate if cr_rate is None else cr_rate
    cw_rate = in_rate if cw_rate is None else cw_rate

    cache_read = min(cache_read, prompt_tokens)
    normal_input = max(0, prompt_tokens - cache_read - cache_write)
    total = (normal_input * in_rate + cache_read * cr_rate + cache_write * cw_rate
             + completion * out_rate)
    return round(max(0.0, total), 8)


# ---------------------------------------------------------------------------
# connectivity check / model discovery (CCR-style)
# ---------------------------------------------------------------------------

def _auto_register_models(provider_id: str, ids: list[str]) -> list[str]:
    """Register discovered upstream models as mappings (model_id = upstream id).

    Existing mappings (this or other providers) are never overwritten.
    Returns the ids that were newly created.
    """
    imported = []
    for mid in ids:
        if not mid:
            continue
        created = get_db().execute(
            "INSERT OR IGNORE INTO models (model_id, provider_id, upstream_model, enabled, created_at) "
            "VALUES (?, ?, ?, 1, ?)", (mid, provider_id, mid, now_iso()))
        if created:
            imported.append(mid)
    return imported


async def check_provider(provider_id: str, timeout: float = 15.0) -> dict:
    """Probe the provider endpoint; discover models when possible.

    Strategy per protocol:
      1. list models (GET)          - zero-cost discovery when supported
      2. minimal chat request       - uses the provider's first mapped upstream
                                      model so third-party endpoints (Xiaomi MiMo,
                                      GLM, ...) are probed with a model they know.
    """
    import httpx

    provider = get_provider(provider_id)
    if provider is None:
        return {"ok": False, "error": "provider not found"}
    cred = pick_credential(provider_id)
    if cred is None:
        return {"ok": False, "error": "no available credential (pool empty or all cooling down)"}

    mapped = [m["upstream_model"] for m in get_db().query(
        "SELECT upstream_model FROM models WHERE provider_id = ? AND enabled = 1 ORDER BY model_id",
        (provider_id,))]
    is_anthropic = provider["protocol"] == "anthropic"
    base = provider["api_base"].rstrip("/")
    started = time.monotonic()
    fallback_model = "claude-3-5-haiku-20241022" if is_anthropic else "gpt-4o-mini"
    probe_model = mapped[0] if mapped else fallback_model

    def _finish(ok: bool, status_code: int | None, resp_text: str = "",
                models: list[str] | None = None) -> dict:
        latency_ms = round((time.monotonic() - started) * 1000, 1)
        report_credential_result(cred["credential_id"], success=ok,
                                 status_code=None if ok else status_code)
        out: dict = {"ok": ok, "latency_ms": latency_ms, "probed_model": probe_model}
        if models is not None:
            out["models"] = models
        if not ok:
            hint = "" if mapped else "（该供应商未映射任何模型，探测使用默认模型）"
            out["error"] = f"HTTP {status_code}: {resp_text[:200]}{hint}"
        return out

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            if is_anthropic:
                headers = {
                    "x-api-key": cred["api_key"],
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                }
                # 1) zero-cost model listing (Anthropic & compatible gateways)
                resp = await client.get(f"{base}/v1/models", headers=headers)
                if resp.status_code == 200:
                    ids: list[str] = []
                    try:
                        data = resp.json()
                        ids = [m.get("id", "") for m in (data.get("data") or []) if m.get("id")]
                    except ValueError:
                        pass
                    imported = _auto_register_models(provider_id, ids)
                    out = _finish(True, 200, models=ids)
                    out["imported"] = imported
                    return out
                # 2) minimal message with the provider's own mapped model
                payload = {
                    "model": probe_model,
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": [{"type": "text", "text": "ping"}]}],
                }
                resp = await client.post(f"{base}/v1/messages", headers=headers, json=payload)
                return _finish(resp.status_code == 200, resp.status_code, resp.text[:200])
            # ---- openai protocol ----
            headers = {"Authorization": f"Bearer {cred['api_key']}"}
            resp = await client.get(f"{base}/models", headers=headers)
            if resp.status_code == 200:
                ids: list[str] = []
                try:
                    data = resp.json()
                    ids = [m.get("id", "") for m in (data.get("data") or []) if m.get("id")]
                except ValueError:
                    pass
                imported = _auto_register_models(provider_id, ids)
                out = _finish(True, 200, models=ids)
                out["imported"] = imported
                return out
            # 2) fallback: minimal chat with a mapped model
            resp = await client.post(
                f"{base}/chat/completions",
                headers={**headers, "content-type": "application/json"},
                json={"model": probe_model, "max_tokens": 1,
                      "messages": [{"role": "user", "content": "ping"}]},
            )
            return _finish(resp.status_code == 200, resp.status_code, resp.text[:200])
    except Exception as exc:  # network errors
        report_credential_result(cred["credential_id"], success=False, status_code=None)
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
