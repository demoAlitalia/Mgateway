"""Client for the local Laya System-1 decision engine (port 9100).

Connection settings resolve DB-first (configurable in the console's
接口配置 page) with env-var fallback: LAYA_URL / LAYA_API_KEY.
"""
from __future__ import annotations

import httpx

from .config import get_settings
from .db import get_db


class LayaError(Exception):
    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def resolve_laya_cfg() -> tuple[str, str]:
    """(base_url, api_key) - DB settings win over env defaults."""
    db = get_db()
    url = db.get_setting("laya_url")
    key = db.get_setting("laya_api_key")
    env = get_settings()
    if not url:
        url = env.laya_url
    if key is None or key == "":
        key = env.laya_api_key
    return (url or "http://127.0.0.1:9100"), (key or "")


async def laya_request(path: str, payload: dict, timeout: float = 60.0) -> dict:
    """POST to the laya service with service auth; normalize errors."""
    url_base, api_key = resolve_laya_cfg()
    url = url_base.rstrip("/") + path
    headers = {}
    if api_key:
        headers["x-api-key"] = api_key
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=headers, json=payload)
    except httpx.HTTPError as exc:
        raise LayaError(502, f"决策引擎不可用: {type(exc).__name__}") from exc
    if resp.status_code == 401:
        raise LayaError(500, "网关到决策引擎的 API Key 配置错误")
    if resp.status_code != 200:
        try:
            detail = resp.json().get("detail") or resp.text[:200]
        except ValueError:
            detail = resp.text[:200]
        raise LayaError(resp.status_code, str(detail))
    try:
        return resp.json()
    except ValueError:
        raise LayaError(502, "决策引擎返回非 JSON")


async def laya_health(timeout: float = 10.0) -> dict:
    url_base, api_key = resolve_laya_cfg()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.get(url_base.rstrip("/") + "/health",
                                    headers={"x-api-key": api_key} if api_key else {})
        return resp.json()
    except Exception as exc:
        return {"status": "unreachable", "error": f"{type(exc).__name__}: {exc}"}
