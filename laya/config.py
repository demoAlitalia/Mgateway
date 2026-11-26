"""Environment-driven configuration for the Laya sidecar.

The shape mirrors ``gateway/config.py``: plain dataclass + ``get_settings()``
cache, so the service can start with zero configuration and tests can reload
it after monkeypatching the environment.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

VALID_ENGINES = ("heuristic", "llm")
VALID_LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET")


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return value if value else default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 9100
    api_key: str = ""
    engine: str = "heuristic"
    model_base_url: str = "http://127.0.0.1:8080/v1"
    model: str = "inkling-2-mini-sq-10"
    model_api_key: str = ""
    log_level: str = "INFO"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            host=_env("LAYA_HOST", "127.0.0.1"),
            port=_env_int("LAYA_PORT", 9100),
            api_key=os.environ.get("LAYA_API_KEY", "") or "",
            engine=_env("LAYA_ENGINE", "heuristic").strip().lower(),
            model_base_url=_env("LAYA_MODEL_BASE_URL", "http://127.0.0.1:8080/v1"),
            model=_env("LAYA_MODEL", "inkling-2-mini-sq-10"),
            model_api_key=os.environ.get("LAYA_MODEL_API_KEY", "") or "",
            log_level=_env("LAYA_LOG_LEVEL", "INFO").strip().upper(),
        )

    @property
    def auth_enabled(self) -> bool:
        return bool(self.api_key)

    def validate(self) -> list[str]:
        """Return fatal configuration problems (empty list = ok)."""
        problems: list[str] = []
        if self.engine not in VALID_ENGINES:
            problems.append(
                f"LAYA_ENGINE must be one of {', '.join(VALID_ENGINES)}; got {self.engine!r}"
            )
        if not (1 <= self.port <= 65535):
            problems.append(f"LAYA_PORT out of range: {self.port}")
        if not self.host.strip():
            problems.append("LAYA_HOST must not be empty")
        if not self.model_base_url.startswith(("http://", "https://")):
            problems.append("LAYA_MODEL_BASE_URL must be an http(s) URL")
        if self.log_level not in VALID_LOG_LEVELS:
            problems.append(
                f"LAYA_LOG_LEVEL must be one of {', '.join(VALID_LOG_LEVELS)}; "
                f"got {self.log_level!r}"
            )
        return problems


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def reset_settings() -> None:
    """Used by tests to reload env-based settings."""
    global _settings
    _settings = None
