"""SQLite storage layer.

Design notes
------------
* Single-file SQLite database (WAL mode) - no external services required.
* Legacy tables (api_keys, conversations, messages, requests, system_prompts)
  keep their historical schema so an existing gateway.db from the previous
  deployment migrates transparently.
* New tables (providers, credentials, models, routing_rules, settings,
  request_logs) implement the CCR-inspired capabilities: provider registry,
  credential pool, model registry, routing rules and rich observability.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

_LOCAL = threading.local()

SCHEMA = [
    # ---- legacy (kept for compatibility with the previous deployment) ----
    """CREATE TABLE IF NOT EXISTS api_keys (
        key_id TEXT PRIMARY KEY,
        name TEXT,
        api_key_hash TEXT,
        api_key TEXT,
        key_preview TEXT,
        reserved REAL DEFAULT 0,
        rate_limit_rpm INTEGER,
        rate_limit_tpm INTEGER,
        allowed_models TEXT DEFAULT '[\"*\"]',
        enabled INTEGER DEFAULT 1,
        max_budget REAL,
        budget_duration TEXT,
        budget_action TEXT DEFAULT 'block',
        expires_at TEXT,
        metadata TEXT DEFAULT '{}',
        total_spend REAL DEFAULT 0,
        created_at TEXT,
        updated_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS conversations (
        conversation_id TEXT PRIMARY KEY,
        created_at TEXT,
        last_accessed TEXT,
        message_count INTEGER DEFAULT 0,
        total_tokens INTEGER DEFAULT 0,
        is_archived INTEGER DEFAULT 0,
        key_id TEXT,
        model TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT,
        seq INTEGER,
        role TEXT,
        content TEXT,
        tokens INTEGER DEFAULT 0,
        cost REAL DEFAULT 0,
        model TEXT,
        key_id TEXT,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id TEXT,
        key_id TEXT,
        model TEXT,
        conversation_id TEXT,
        prompt_tokens INTEGER DEFAULT 0,
        completion_tokens INTEGER DEFAULT 0,
        total_tokens INTEGER,
        latency_ms REAL,
        status TEXT,
        cost REAL,
        error TEXT,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS system_prompts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        content TEXT,
        model TEXT,
        key_id TEXT,
        priority INTEGER DEFAULT 0,
        enabled INTEGER DEFAULT 1,
        created_at TEXT
    )""",
    # ---- new: provider registry / credential pool / model registry ----
    """CREATE TABLE IF NOT EXISTS providers (
        provider_id TEXT PRIMARY KEY,
        name TEXT,
        protocol TEXT NOT NULL DEFAULT 'openai',
        api_base TEXT NOT NULL,
        category TEXT,
        enabled INTEGER DEFAULT 1,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS credentials (
        credential_id TEXT PRIMARY KEY,
        provider_id TEXT NOT NULL,
        label TEXT,
        api_key TEXT NOT NULL,
        api_key_enc TEXT,
        cookie_enc TEXT,
        priority INTEGER DEFAULT 0,
        weight INTEGER DEFAULT 1,
        enabled INTEGER DEFAULT 1,
        cookie TEXT,
        cooldown_until TEXT,
        total_requests INTEGER DEFAULT 0,
        total_tokens INTEGER DEFAULT 0,
        total_spend REAL DEFAULT 0,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS models (
        model_id TEXT PRIMARY KEY,
        provider_id TEXT NOT NULL,
        upstream_model TEXT NOT NULL,
        display_name TEXT,
        max_tokens INTEGER,
        input_cost_per_token REAL,
        output_cost_per_token REAL,
        cache_read_input_cost_per_token REAL,
        cache_write_input_cost_per_token REAL,
        description TEXT,
        category TEXT,
        context_length INTEGER,
        enabled INTEGER DEFAULT 1,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS usage_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        credential_id TEXT,
        provider_id TEXT,
        ts TEXT,
        ok INTEGER,
        balance REAL,
        currency TEXT,
        used REAL,
        kind TEXT,
        usage_pct REAL,
        plan_name TEXT,
        limits_json TEXT,
        raw TEXT,
        error TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS idx_usage_snap_cred ON usage_snapshots (credential_id, id DESC)""",
    """CREATE TABLE IF NOT EXISTS admin_audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts TEXT,
        actor TEXT,
        method TEXT,
        path TEXT,
        status_code INTEGER,
        ip TEXT,
        request_id TEXT,
        detail TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT)""",
    # ---- new: routing rules & settings ----
    """CREATE TABLE IF NOT EXISTS routing_rules (
        rule_id TEXT PRIMARY KEY,
        name TEXT,
        priority INTEGER DEFAULT 0,
        enabled INTEGER DEFAULT 1,
        conditions_json TEXT DEFAULT '[]',
        rewrites_json TEXT DEFAULT '[]',
        fallback_models_json TEXT DEFAULT '[]',
        hits INTEGER DEFAULT 0,
        created_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT
    )""",
    # ---- new: rich request logs (CCR-style observability) ----
    """CREATE TABLE IF NOT EXISTS request_logs (
        log_id INTEGER PRIMARY KEY AUTOINCREMENT,
        request_id TEXT,
        ts TEXT,
        key_id TEXT,
        protocol TEXT,
        requested_model TEXT,
        resolved_model TEXT,
        provider_id TEXT,
        credential_id TEXT,
        status TEXT,
        status_code INTEGER,
        latency_ms REAL,
        prompt_tokens INTEGER,
        completion_tokens INTEGER,
        total_tokens INTEGER,
        cost REAL,
        error TEXT,
        rule_trail TEXT,
        request_body TEXT,
        response_body TEXT
    )""",
    """CREATE INDEX IF NOT EXISTS idx_request_logs_ts ON request_logs (ts)""",
    """CREATE INDEX IF NOT EXISTS idx_request_logs_key ON request_logs (key_id)""",
    """CREATE INDEX IF NOT EXISTS idx_request_logs_model ON request_logs (resolved_model)""",
    """CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages (conversation_id)""",
    """CREATE INDEX IF NOT EXISTS idx_request_logs_key_ts ON request_logs (key_id, ts)""",
    """CREATE INDEX IF NOT EXISTS idx_messages_created ON messages (created_at)""",
    """CREATE INDEX IF NOT EXISTS idx_conversations_created ON conversations (created_at)""",
]

DEFAULT_SETTINGS = {
    "default_fallbacks": json.dumps([]),
    "stream_usage": json.dumps(True),
    "guard_prefilter": json.dumps(False),
    "guard_threshold": json.dumps(0.85),
    "auto_fallback": json.dumps(False),
    "log_retention_days": json.dumps(90),
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _connect(db_path: str) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return conn


class Database:
    """Thread-local connections against one SQLite file."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._lock = threading.Lock()

    def conn(self) -> sqlite3.Connection:
        c = getattr(_LOCAL, "conn", None)
        if c is None:
            c = _connect(self.db_path)
            _LOCAL.conn = c
        return c

    @contextmanager
    def tx(self):
        c = self.conn()
        with self._lock:
            try:
                yield c
                c.commit()
            except Exception:
                c.rollback()
                raise

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        cur = self.conn().execute(sql, params)
        return [dict(r) for r in cur.fetchall()]

    def one(self, sql: str, params: tuple = ()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self.tx() as c:
            cur = c.execute(sql, params)
            return cur.rowcount

    def execute_many(self, sql: str, seq) -> int:
        """Insert many rows in a single transaction (batch log writer)."""
        rows = list(seq)
        if not rows:
            return 0
        with self.tx() as c:
            c.executemany(sql, rows)
            return len(rows)

    def checkpoint(self, mode: str = "TRUNCATE") -> None:
        try:
            self.conn().execute(f"PRAGMA wal_checkpoint({mode})")
        except sqlite3.Error:
            pass

    def quick_check(self) -> bool:
        try:
            row = self.conn().execute("PRAGMA quick_check").fetchone()
            return bool(row) and row[0] == "ok"
        except sqlite3.Error:
            return False

    def close(self) -> None:
        c = getattr(_LOCAL, "conn", None)
        if c is not None:
            try:
                c.close()
            except sqlite3.Error:
                pass
            _LOCAL.conn = None

    def init_schema(self) -> None:
        with self.tx() as c:
            for stmt in SCHEMA:
                c.execute(stmt)
            # lightweight migrations for pre-existing databases
            for alter in ("ALTER TABLE api_keys ADD COLUMN key_preview TEXT",
                          "ALTER TABLE api_keys ADD COLUMN reserved REAL DEFAULT 0",
                          "ALTER TABLE credentials ADD COLUMN api_key_enc TEXT",
                          "ALTER TABLE credentials ADD COLUMN cookie_enc TEXT",
                          "ALTER TABLE models ADD COLUMN cache_read_input_cost_per_token REAL",
                          "ALTER TABLE models ADD COLUMN cache_write_input_cost_per_token REAL",
                          "ALTER TABLE providers ADD COLUMN category TEXT",
                          "ALTER TABLE models ADD COLUMN category TEXT",
                          "ALTER TABLE models ADD COLUMN context_length INTEGER",
                          "ALTER TABLE usage_snapshots ADD COLUMN quota REAL",
                          "ALTER TABLE usage_snapshots ADD COLUMN kind TEXT",
                          "ALTER TABLE usage_snapshots ADD COLUMN usage_pct REAL",
                          "ALTER TABLE usage_snapshots ADD COLUMN plan_name TEXT",
                          "ALTER TABLE usage_snapshots ADD COLUMN limits_json TEXT",
                          "ALTER TABLE credentials ADD COLUMN cookie TEXT"):
                try:
                    c.execute(alter)
                except sqlite3.OperationalError:
                    pass  # column already exists
            for k, v in DEFAULT_SETTINGS.items():
                c.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
            c.execute("INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('version', '3')")
        # data migrations run outside the schema transaction (they use execute())
        self._migrate_secrets()

    def _migrate_secrets(self) -> None:
        """Encrypt upstream credentials and strip plaintext API keys in place."""
        from .crypto import encrypt, is_encrypted

        for row in self.query(
                "SELECT credential_id, api_key, cookie, api_key_enc, cookie_enc FROM credentials"):
            already = is_encrypted(row.get("api_key_enc"))
            has_plain = bool(row.get("api_key")) or bool(row.get("cookie"))
            if already or not has_plain:
                continue
            self.execute(
                "UPDATE credentials SET api_key_enc = ?, cookie_enc = ?, api_key = '', cookie = NULL "
                "WHERE credential_id = ?",
                (encrypt(row.get("api_key") or ""), encrypt(row.get("cookie")),
                 row["credential_id"]),
            )

        from .security import hash_key, key_preview

        for row in self.query(
                "SELECT key_id, api_key, key_preview FROM api_keys "
                "WHERE api_key IS NOT NULL AND api_key != ''"):
            self.execute(
                "UPDATE api_keys SET api_key_hash = ?, api_key = NULL, key_preview = ? WHERE key_id = ?",
                (hash_key(row["api_key"]), key_preview(row["api_key"]), row["key_id"]),
            )

    # -- settings helpers -------------------------------------------------
    def get_setting(self, key: str, default=None):
        row = self.one("SELECT value FROM settings WHERE key = ?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):
            return row["value"]

    def set_setting(self, key: str, value) -> None:
        self.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )


_db: Database | None = None


def init_db(db_path: str) -> Database:
    global _db
    _db = Database(db_path)
    _db.init_schema()
    return _db


def get_db() -> Database:
    if _db is None:
        raise RuntimeError("database not initialised; call init_db() first")
    return _db
