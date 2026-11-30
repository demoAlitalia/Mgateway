"""Gateway configuration.

All settings come from environment variables with sensible defaults,
so the gateway can run with zero configuration for local development.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return v if v else default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Settings:
    host: str = field(default_factory=lambda: _env("GATEWAY_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _env_int("GATEWAY_PORT", 9000))
    db_path: str = field(
        default_factory=lambda: _env("GATEWAY_DB", str(Path(__file__).resolve().parent.parent / "data" / "gateway.db"))
    )
    # Admin console credentials (HTTP Basic)
    admin_user: str = field(default_factory=lambda: _env("UI_USERNAME", "admin"))
    admin_password: str = field(default_factory=lambda: _env("UI_PASSWORD", "admin"))
    # Client-facing defaults
    default_max_tokens: int = field(default_factory=lambda: _env_int("GATEWAY_DEFAULT_MAX_TOKENS", 4096))
    # Truncation for stored request/response bodies in request_logs (bytes)
    log_body_limit: int = field(default_factory=lambda: _env_int("GATEWAY_LOG_BODY_LIMIT", 16384))
    # Off by default: prompts may contain PII/secrets. Enable explicitly when
    # debugging; values are redacted before storage.
    log_bodies: bool = field(
        default_factory=lambda: _env("GATEWAY_LOG_BODIES", "0").lower() in ("1", "true", "yes", "on"))
    # Upstream behaviour
    upstream_connect_timeout: float = field(default_factory=lambda: float(_env("GATEWAY_CONNECT_TIMEOUT", "10")))
    upstream_read_timeout: float = field(default_factory=lambda: float(_env("GATEWAY_READ_TIMEOUT", "300")))
    max_fallback_hops: int = field(default_factory=lambda: _env_int("GATEWAY_MAX_FALLBACK_HOPS", 3))
    # Credential pool cooldowns (seconds)
    cooldown_429: int = field(default_factory=lambda: _env_int("GATEWAY_COOLDOWN_429", 60))
    cooldown_5xx: int = field(default_factory=lambda: _env_int("GATEWAY_COOLDOWN_5XX", 30))
    cooldown_auth: int = field(default_factory=lambda: _env_int("GATEWAY_COOLDOWN_AUTH", 1800))
    # Request-level guard rails
    request_deadline: int = field(default_factory=lambda: _env_int("GATEWAY_REQUEST_DEADLINE", 120))
    max_body_bytes: int = field(default_factory=lambda: _env_int("GATEWAY_MAX_BODY_BYTES", 10 * 1024 * 1024))
    max_credential_attempts: int = field(default_factory=lambda: _env_int("GATEWAY_MAX_CREDENTIAL_ATTEMPTS", 2))
    # Local deployments legitimately point at 127.0.0.1 upstreams; set to 0 when
    # the gateway can reach a broader network.
    allow_private_upstreams: bool = field(
        default_factory=lambda: _env("GATEWAY_ALLOW_PRIVATE_UPSTREAMS", "1").lower()
        in ("1", "true", "yes", "on"))
    enable_docs: bool = field(
        default_factory=lambda: _env("GATEWAY_ENABLE_DOCS", "0").lower() in ("1", "true", "yes", "on"))
    # --- retry / circuit breaker (ported from v3.1.0) ---
    retry_base_ms: int = field(default_factory=lambda: _env_int("GATEWAY_RETRY_BASE_MS", 120))
    retry_max_ms: int = field(default_factory=lambda: _env_int("GATEWAY_RETRY_MAX_MS", 1000))
    breaker_threshold: int = field(default_factory=lambda: _env_int("GATEWAY_BREAKER_THRESHOLD", 5))
    breaker_cooldown: int = field(default_factory=lambda: _env_int("GATEWAY_BREAKER_COOLDOWN", 30))
    cooldown_probe: bool = field(
        default_factory=lambda: _env("GATEWAY_COOLDOWN_PROBE", "1").lower() in ("1", "true", "yes", "on"))
    max_attempts: int = field(default_factory=lambda: _env_int("GATEWAY_MAX_ATTEMPTS", 6))
    auto_fallback_max: int = field(default_factory=lambda: _env_int("GATEWAY_AUTO_FALLBACK_MAX", 4))
    # --- caches (ported from v3.1.0) ---
    embed_cache_ttl: int = field(default_factory=lambda: _env_int("GATEWAY_EMBED_CACHE_TTL", 300))
    embed_cache_size: int = field(default_factory=lambda: _env_int("GATEWAY_EMBED_CACHE_SIZE", 256))
    guard_cache_ttl: int = field(default_factory=lambda: _env_int("GATEWAY_GUARD_CACHE_TTL", 60))
    guard_cache_size: int = field(default_factory=lambda: _env_int("GATEWAY_GUARD_CACHE_SIZE", 512))
    # --- tokenizer (ported from v3.1.0) ---
    tokenizer_enabled: bool = field(
        default_factory=lambda: _env("GATEWAY_TOKENIZER", "1").lower() not in ("0", "false", "off"))
    tokenizer_encoding: str = field(default_factory=lambda: _env("GATEWAY_TOKENIZER_ENCODING", "cl100k_base"))
    # --- async batch log writer (ported from v3.1.0, with shutdown flush) ---
    log_async: bool = field(
        default_factory=lambda: _env("GATEWAY_LOG_ASYNC", "1").lower() not in ("0", "false", "off"))
    log_batch_size: int = field(default_factory=lambda: _env_int("GATEWAY_LOG_BATCH_SIZE", 50))
    log_flush_ms: int = field(default_factory=lambda: _env_int("GATEWAY_LOG_FLUSH_MS", 100))
    log_queue_size: int = field(default_factory=lambda: _env_int("GATEWAY_LOG_QUEUE_SIZE", 5000))
    # --- context budget (ported from v3.1.0, fixes baked in; off by default) ---
    context_budget: bool = field(
        default_factory=lambda: _env("GATEWAY_CONTEXT_BUDGET", "0").lower() in ("1", "true", "yes", "on"))
    context_upstream: str = field(default_factory=lambda: _env("GATEWAY_CONTEXT_UPSTREAM", ""))
    context_mode: str = field(default_factory=lambda: _env("GATEWAY_CONTEXT_MODE", "trim"))
    context_reserve: int = field(default_factory=lambda: _env_int("GATEWAY_CONTEXT_RESERVE", 2048))
    context_keep_last: int = field(default_factory=lambda: _env_int("GATEWAY_CONTEXT_KEEP_LAST", 2))
    context_max_output: int = field(default_factory=lambda: _env_int("GATEWAY_CONTEXT_MAX_OUTPUT", 16384))
    context_summary_max: int = field(default_factory=lambda: _env_int("GATEWAY_CONTEXT_SUMMARY_MAX", 1024))
    # Console page path (REST API stays at /admin/*; the page itself is served
    # at this exact path, no trailing-slash redirect).
    console_path: str = field(default_factory=lambda: _env("GATEWAY_CONSOLE_PATH", "/ymconsole"))
    # Laya decision engine sidecar
    laya_url: str = field(default_factory=lambda: _env("LAYA_URL", "http://127.0.0.1:9100"))
    laya_api_key: str = field(default_factory=lambda: _env("LAYA_API_KEY", ""))

    @property
    def admin_credentials_valid(self) -> bool:
        return bool(self.admin_user) and bool(self.admin_password)

    def validate(self) -> list[str]:
        """Return fatal configuration problems (empty list = ok).

        Refusing to boot on a default/weak admin password is deliberate:
        the console exposes every credential and request body in the system.
        """
        problems: list[str] = []
        if not self.admin_user or not self.admin_password:
            problems.append("UI_USERNAME / UI_PASSWORD must both be set")
        else:
            if self.admin_user.lower() == "admin" and self.admin_password == "admin":
                problems.append("the default admin/admin console password is not allowed")
            if len(self.admin_password) < 12:
                problems.append("UI_PASSWORD must be at least 12 characters")
        if not (1 <= self.port <= 65535):
            problems.append(f"GATEWAY_PORT out of range: {self.port}")
        if self.upstream_connect_timeout <= 0 or self.upstream_read_timeout <= 0:
            problems.append("upstream timeouts must be positive")
        if self.request_deadline <= 0:
            problems.append("GATEWAY_REQUEST_DEADLINE must be positive")
        if self.max_body_bytes <= 0:
            problems.append("GATEWAY_MAX_BODY_BYTES must be positive")
        if self.max_fallback_hops < 0:
            problems.append("GATEWAY_MAX_FALLBACK_HOPS must be >= 0")
        if not self.console_path.startswith("/") or self.console_path.rstrip("/") == "":
            problems.append("GATEWAY_CONSOLE_PATH must be a non-empty absolute path")
        return problems


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def reset_settings() -> None:
    """Used by tests to reload env-based settings."""
    global _settings
    _settings = None
