"""Balance / usage probes against provider consoles (CCR-style 用量读取).

Each enabled credential can be probed against its vendor's balance API and the
answer is normalized to:
    {ok, balance, currency, used, total, granted, latency_ms, raw}

Vendor coverage is host-matched from BUILTIN_PROBES; a per-provider custom
probe (same shape) can be stored in settings.probe_overrides. Vendors without
a public balance API (智谱/千问/阶跃/Anthropic, and OAuth coding plans) report
unsupported — their consoles are the only source.
"""
from __future__ import annotations

import json
import time
from urllib.parse import urlsplit

import httpx

from .db import get_db, now_iso

BUILTIN_PROBES: list[dict] = [
    # kind: "balance" = prepaid wallet, "plan" = subscription token quota
    {
        "kind": "balance",
        "hosts": ["api.deepseek.com"],
        "path": "/user/balance",
        "mapping": {
            "balance": "balance_infos.0.total_balance",
            "currency": "balance_infos.0.currency",
            "granted": "balance_infos.0.granted_balance",
            "topped_up": "balance_infos.0.topped_up_balance",
            "available": "is_available",
        },
    },
    {
        "kind": "balance",
        "hosts": ["api.moonshot.cn"],
        "path": "/v1/users/me/balance",
        "mapping": {
            "balance": "data.available_balance",
            "voucher": "data.voucher_balance",
            "cash": "data.cash_balance",
            "currency": "static:CNY",
        },
    },
    {
        "kind": "balance",
        "hosts": ["api.siliconflow.cn"],
        "path": "/v1/user/info",
        "mapping": {
            "balance": "data.balance",
            "total": "data.totalBalance",
            "currency": "static:CNY",
            "name": "data.name",
        },
    },
    {
        "kind": "balance",
        "hosts": ["openrouter.ai"],
        "path": "/api/v1/credits",
        "mapping": {
            "used": "data.total_usage",
            "total": "data.total_credits",
            "currency": "static:USD",
        },
    },
]

UNSUPPORTED_NOTES = {
    "plan": "订阅制 token 套餐:该厂商未公开用量查询 API。"
            "如已知用量接口,可在控制台配置自定义 probe(字段: used_tokens / quota_tokens / plan_name)",
    "balance": "该厂商未公开余额查询 API(仅控制台可见);"
               "可配置自定义 probe(路径+字段映射)",
}


def _dig(obj, path: str):
    cur = obj
    for part in path.split("."):
        try:
            if isinstance(cur, list):
                cur = cur[int(part)]
            elif isinstance(cur, dict):
                cur = cur.get(part)
            else:
                return None
        except (ValueError, KeyError, TypeError):
            return None
    return cur


def _as_num(v):
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def get_probe_overrides() -> dict:
    try:
        return get_db().get_setting("probe_overrides", {}) or {}
    except Exception:
        return {}


def probe_config_for(provider: dict) -> dict | None:
    ov = get_probe_overrides().get(provider["provider_id"])
    if ov and ov.get("path"):
        return ov
    base = provider["api_base"].lower()
    if "bigmodel.cn" in base:
        return {"kind": "zhipu_plan", "path": "/api/monitor/usage/quota/limit", "mapping": {}}
    if "xiaomimimo.com" in base:
        return {"kind": "xiaomi_plan", "auth": "cookie",
                "base": "https://platform.xiaomimimo.com", "path": "/api/v1/tokenPlan/usage",
                "mapping": {}}
    for cfg in BUILTIN_PROBES:
        if urlsplit(provider["api_base"]).netloc.lower() in cfg["hosts"]:
            return cfg
    return None


def _snapshot(provider: dict, cred: dict, result: dict) -> None:
    get_db().execute(
        "INSERT INTO usage_snapshots (credential_id, provider_id, ts, ok, kind, balance, currency, "
        "used, quota, usage_pct, plan_name, limits_json, raw, error) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cred["credential_id"], provider["provider_id"], now_iso(),
            1 if result.get("ok") else 0,
            result.get("kind"), result.get("balance"), result.get("currency"),
            result.get("used_tokens") if result.get("kind") == "plan" else result.get("used"),
            result.get("quota_tokens"),
            result.get("usage_pct"),
            result.get("plan_name"),
            result.get("limits_json"),
            str(result.get("raw"))[:2000] if result.get("raw") else None,
            result.get("error"),
        ),
    )


async def probe_credential(provider: dict, cred: dict) -> dict:
    started = time.monotonic()
    base = {
        "provider_id": provider["provider_id"],
        "credential_id": cred["credential_id"],
        "label": cred.get("label"),
        "key_preview": (cred.get("api_key") or "")[:8] + "…",
    }
    cfg = probe_config_for(provider)
    if not cfg:
        ident = (provider.get("name") or "") + " " + (provider.get("api_base") or "")
        kind_guess = "plan" if any(k in ident.lower()
                                    for k in ("智谱", "glm", "zhipu", "bigmodel")) else "balance"
        result = {**base, "ok": False, "unsupported": True,
                  "kind": kind_guess, "error": UNSUPPORTED_NOTES.get(kind_guess, UNSUPPORTED_NOTES["balance"])}
        _snapshot(provider, cred, result)
        return result

    if cfg.get("base"):
        url = cfg["base"].rstrip("/") + cfg["path"]
    else:
        parts = urlsplit(provider["api_base"])
        url = f"{parts.scheme}://{parts.netloc}{cfg['path']}"
    headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/126 Safari/537.36"}
    if cfg.get("auth") == "cookie":
        cookie = (cred.get("cookie") or "").strip()
        if not cookie:
            result = {**base, "ok": False, "kind": cfg.get("kind"),
                      "error": "该厂商套餐用量需平台 Cookie：编辑凭据，粘贴 platform.xiaomimimo.com 登录后的 Cookie"}
            _snapshot(provider, cred, result)
            return result
        headers["Cookie"] = cookie
    else:
        headers["Authorization"] = f"Bearer {cred['api_key']}"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        result = {**base, "ok": False, "error": f"network: {type(exc).__name__}: {exc}"}
        _snapshot(provider, cred, result)
        return result

    latency_ms = round((time.monotonic() - started) * 1000, 1)
    if resp.status_code != 200:
        result = {
            **base, "ok": False, "latency_ms": latency_ms,
            "error": f"HTTP {resp.status_code}: {resp.text[:160]}",
        }
        _snapshot(provider, cred, result)
        return result
    try:
        data = resp.json()
    except ValueError:
        result = {**base, "ok": False, "latency_ms": latency_ms, "error": "non-JSON response"}
        _snapshot(provider, cred, result)
        return result

    mapping = cfg.get("mapping") or {}

    def dig(key: str):
        v = mapping.get(key)
        if not v:
            return None
        if v.startswith("static:"):
            return v[7:]
        return _dig(data, v)

    kind = cfg.get("kind") or "balance"
    result = {
        **base,
        "ok": True,
        "kind": kind,
        "latency_ms": latency_ms,
        "currency": dig("currency") if kind != "zhipu_plan" else "CNY",
        "raw": data if len(str(data)) < 800 else str(data)[:800],
    }
    if kind == "zhipu_plan":
        # Zhipu GLM Coding Plan: parse nested limits array
        # TOKENS_LIMIT unit=3 number=5 -> 5H 额度; unit=6 number=1 -> 周额度;
        # TIME_LIMIT unit=5 -> 每日工具调用额度 (usage=上限, currentValue=已用)
        UNIT_LABEL = {3: "H", 5: "日", 6: "周"}
        parsed = []
        for l in (_dig(data, "data.limits") or []):
            if not isinstance(l, dict):
                continue
            pct = l.get("percentage")
            reset = int(l["nextResetTime"]) if l.get("nextResetTime") else None
            if l.get("type") == "TIME_LIMIT":
                label = "工具调用/日"
                detail = f"{l.get('currentValue', 0)}/{l.get('usage', 0)} 次"
            else:
                n, u = l.get("number", 1), UNIT_LABEL.get(l.get("unit"), "")
                label = ("周额度" if u == "周" else (f"{n}{u} 额度" if u == "H" else f"{n}{u}额度"))
                detail = None
            parsed.append({"label": label, "pct": int(pct or 0),
                           "detail": detail, "reset": reset})
        token_pcts = [p["pct"] for p in parsed if p["label"] != "工具调用/日"] or [p["pct"] for p in parsed]
        resets = [p["reset"] for p in parsed if p["reset"]]
        result.update({
            "plan_name": "GLM Coding Plan (" + (data.get("data", {}).get("level", "") or "max") + ")",
            "usage_pct": max(token_pcts, default=0),
            "limits": parsed,
            "next_reset": min(resets) if resets else None,
        })
        result["limits_json"] = json.dumps(parsed, ensure_ascii=False)
    elif kind == "xiaomi_plan":
        # Xiaomi MiMo Token Plan: data.monthUsage(月额度) + data.usage(套餐/补偿总额度)
        parsed = []
        for grp, glabel in (("monthUsage", "月额度"), ("usage", "")):
            for item in ((_dig(data, f"data.{grp}.items") or [])):
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or ""
                label = {"plan_total_token": "套餐总额度",
                         "compensation_total_token": "补偿额度"}.get(name, glabel)
                used = _as_num(item.get("used"))
                limit = _as_num(item.get("limit"))
                pct = round(min(100.0, float(item.get("percent") or 0)), 1)
                detail = None
                if used is not None and limit:
                    detail = (f"{used:,.0f} / {limit / 1e8:.1f} 亿 tokens" if limit >= 1e8
                              else f"{used:,.0f} / {limit:,.0f}")
                parsed.append({"label": label, "pct": pct,
                               "detail": detail, "used": used, "limit": limit, "reset": None})
        result.update({
            "plan_name": "Xiaomi MiMo Token Plan",
            "usage_pct": max((p["pct"] for p in parsed), default=0),
            "limits": parsed,
        })
        result["limits_json"] = json.dumps(parsed, ensure_ascii=False)
    elif kind == "plan":
        result.update({
            "used_tokens": _as_num(dig("used_tokens")),
            "quota_tokens": _as_num(dig("quota_tokens")),
            "plan_name": dig("plan_name"),
            "reset_at": dig("reset_at"),
        })
    else:
        result.update({
            "balance": _as_num(dig("balance")),
            "used": _as_num(dig("used")),
            "total": _as_num(dig("total")),
            "granted": _as_num(dig("granted")),
            "available": dig("available"),
        })
    _snapshot(provider, cred, result)
    return result
