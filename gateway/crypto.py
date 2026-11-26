"""Symmetric encryption for secrets at rest (upstream API keys, cookies).

Design notes
------------
* AES-256-GCM, random 96-bit nonce per value, versioned ``v1:`` prefix so the
  format can be rotated later.
* The master key comes from ``GATEWAY_MASTER_KEY`` (base64, 32 bytes) or, when
  unset, from ``<db_dir>/.master.key`` which is created on first use with 0600.
  Keeping it next to the database means "copy the db" no longer leaks secrets
  unless the key file is copied too - and that file is never written to git.
* ``decrypt`` transparently returns inputs that are not in the ``v1:`` format,
  which keeps pre-migration plaintext rows readable during the transition.
"""
from __future__ import annotations

import base64
import hashlib
import os
import secrets
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_PREFIX = "v1:"
_key_cache: bytes | None = None


def _db_dir() -> Path:
    from .config import get_settings

    return Path(get_settings().db_path).resolve().parent


def _load_master_key() -> bytes:
    global _key_cache
    if _key_cache is not None:
        return _key_cache

    raw = os.environ.get("GATEWAY_MASTER_KEY", "").strip()
    if raw:
        try:
            key = base64.b64decode(raw)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("GATEWAY_MASTER_KEY must be base64 encoded") from exc
        if len(key) != 32:
            raise RuntimeError("GATEWAY_MASTER_KEY must decode to 32 bytes")
        _key_cache = key
        return key

    path = _db_dir() / ".master.key"
    if path.exists():
        key = base64.b64decode(path.read_text().strip())
        if len(key) != 32:
            raise RuntimeError(f"invalid master key file: {path}")
        _key_cache = key
        return key

    path.parent.mkdir(parents=True, exist_ok=True)
    key = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(base64.b64encode(key).decode())
    _key_cache = key
    return key


def reset_cache() -> None:
    """Test helper: forget the cached master key."""
    global _key_cache
    _key_cache = None


def encrypt(plaintext: str | None) -> str | None:
    if plaintext is None:
        return None
    if plaintext == "":
        return ""
    nonce = secrets.token_bytes(12)
    ct = AESGCM(_load_master_key()).encrypt(nonce, plaintext.encode(), None)
    return _PREFIX + base64.b64encode(nonce + ct).decode()


def decrypt(blob: str | None) -> str | None:
    if blob is None:
        return None
    if not blob.startswith(_PREFIX):
        return blob  # legacy plaintext row
    raw = base64.b64decode(blob[len(_PREFIX):])
    nonce, ct = raw[:12], raw[12:]
    return AESGCM(_load_master_key()).decrypt(nonce, ct, None).decode()


def is_encrypted(blob: str | None) -> bool:
    return bool(blob) and blob.startswith(_PREFIX)


def api_key_pepper() -> bytes:
    """Server-side pepper for API-key hashing (kept separate from the AES key)."""
    raw = os.environ.get("GATEWAY_KEY_PEPPER", "").strip()
    if raw:
        return raw.encode()
    return hashlib.sha256(_load_master_key() + b"yanmen-api-key-pepper").digest()
