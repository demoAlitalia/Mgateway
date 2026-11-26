"""Authentication & key management.

* Client keys look like ``sk-gateway-...`` and are hashed with
  ``sha256(key)[:16]`` - identical to the legacy deployment so existing
  keys keep working after migration.
* Admin endpoints use HTTP Basic auth (UI_USERNAME / UI_PASSWORD).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .config import get_settings
from .db import get_db, now_iso

_basic = HTTPBasic(auto_error=False)


def hash_key(api_key: str) -> str:
    """Full-length keyed hash (HMAC-SHA256 + server pepper).

    64 hex chars, so a leaked database alone cannot be brute-forced offline
    without also stealing the pepper/master key.
    """
    from .crypto import api_key_pepper

    return hmac.new(api_key_pepper(), api_key.encode(), hashlib.sha256).hexdigest()


def legacy_hash_key(api_key: str) -> str:
    """v1 format: sha256(key)[:16] - only used to migrate old rows."""
    return hashlib.sha256(api_key.encode()).hexdigest()[:16]


def key_preview(api_key: str) -> str:
    """Display form: first 12 + last 4 chars, never the full key."""
    if len(api_key) <= 20:
        return api_key[:4] + "****"
    return f"{api_key[:12]}…{api_key[-4:]}"


def generate_key() -> str:
    return f"sk-gateway-{secrets.token_hex(16)}"


# --------------------------------------------------------------------------
# client (model API) authentication
# --------------------------------------------------------------------------

def extract_client_key(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    xkey = request.headers.get("x-api-key")
    if xkey:
        return xkey.strip()
    return None


def lookup_key_record(api_key: str) -> dict | None:
    """Resolve a gateway key, transparently upgrading legacy hash formats."""
    db = get_db()
    row = db.one("SELECT * FROM api_keys WHERE api_key_hash = ? AND enabled = 1",
                 (hash_key(api_key),))
    if row is not None:
        return row

    # v1 rows used sha256(key)[:16]; upgrade in place on first successful use.
    row = db.one("SELECT * FROM api_keys WHERE api_key_hash = ? AND enabled = 1",
                 (legacy_hash_key(api_key),))
    if row is not None:
        db.execute(
            "UPDATE api_keys SET api_key_hash = ?, api_key = NULL, "
            "key_preview = COALESCE(key_preview, ?) WHERE key_id = ?",
            (hash_key(api_key), key_preview(api_key), row["key_id"]),
        )
        row["api_key_hash"] = hash_key(api_key)
        return row

    # very old rows may only have the plaintext column
    row = db.one("SELECT * FROM api_keys WHERE api_key = ? AND enabled = 1", (api_key,))
    if row is not None:
        db.execute(
            "UPDATE api_keys SET api_key_hash = ?, api_key = NULL, key_preview = ? "
            "WHERE key_id = ?",
            (hash_key(api_key), key_preview(api_key), row["key_id"]),
        )
        row["api_key_hash"] = hash_key(api_key)
        return row
    return None


def authenticate(request: Request) -> dict:
    """FastAPI dependency: resolve and validate the caller's gateway key."""
    api_key = extract_client_key(request)
    if not api_key:
        raise HTTPException(401, detail="Missing API key (Authorization: Bearer or x-api-key)")
    rec = lookup_key_record(api_key)
    if rec is None:
        raise HTTPException(401, detail="Invalid API key")
    expires = rec.get("expires_at")
    if expires:
        try:
            if datetime.fromisoformat(expires) < datetime.now(timezone.utc):
                raise HTTPException(401, detail="API key expired")
        except ValueError:
            pass
    return rec


def model_allowed(key_rec: dict, model_id: str) -> bool:
    raw = key_rec.get("allowed_models") or '["*"]'
    try:
        allowed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return False  # malformed policy fails closed
    if not isinstance(allowed, list):
        return False
    return "*" in allowed or model_id in allowed


def check_model_allowed(key_rec: dict, model_id: str) -> None:
    if not model_allowed(key_rec, model_id):
        raise HTTPException(403, detail=f"Model '{model_id}' is not allowed for this key")


def check_budget(key_rec: dict) -> None:
    """Cheap pre-check; the authoritative check is the atomic reservation."""
    max_budget = key_rec.get("max_budget")
    if max_budget is not None:
        committed = (key_rec.get("total_spend") or 0) + (key_rec.get("reserved") or 0)
        if committed >= max_budget:
            raise HTTPException(429, detail="Budget exhausted for this API key")


def reserve_budget(key_id: str, amount: float) -> bool:
    """Atomically reserve headroom for one request.

    Concurrent requests can no longer all pass the check and then overspend:
    the UPDATE only succeeds while ``spent + reserved + amount <= max_budget``.
    """
    if amount <= 0:
        return True
    db = get_db()
    changed = db.execute(
        "UPDATE api_keys SET reserved = COALESCE(reserved, 0) + ? "
        "WHERE key_id = ? AND (max_budget IS NULL OR "
        "  COALESCE(total_spend, 0) + COALESCE(reserved, 0) + ? <= max_budget)",
        (amount, key_id, amount),
    )
    return bool(changed)


def release_budget(key_id: str, amount: float) -> None:
    if amount <= 0:
        return
    get_db().execute(
        "UPDATE api_keys SET reserved = MAX(0, COALESCE(reserved, 0) - ?) WHERE key_id = ?",
        (amount, key_id),
    )


def estimate_cost(model: dict | None, prompt_tokens: int, max_tokens: int) -> float:
    """Upper bound used for the reservation (actual cost is settled later)."""
    if not model:
        return 0.0
    in_rate = model.get("input_cost_per_token") or 0.0
    out_rate = model.get("output_cost_per_token") or 0.0
    return max(0.0, prompt_tokens * in_rate + max_tokens * out_rate)


# --------------------------------------------------------------------------
# admin (console) authentication
# --------------------------------------------------------------------------

async def require_admin(
    credentials: HTTPBasicCredentials | None = Depends(_basic),
) -> str:
    s = get_settings()
    ok = False
    if credentials is not None:
        user_ok = secrets.compare_digest(credentials.username.encode(), s.admin_user.encode())
        pass_ok = secrets.compare_digest(credentials.password.encode(), s.admin_password.encode())
        ok = user_ok and pass_ok
    if not ok:
        raise HTTPException(
            401,
            detail="Admin authentication required",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


def touch_key_updated(key_id: str) -> None:
    get_db().execute("UPDATE api_keys SET updated_at = ? WHERE key_id = ?", (now_iso(), key_id))
