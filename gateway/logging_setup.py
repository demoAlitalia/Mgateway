"""Request id propagation + structured JSON logging."""
from __future__ import annotations

import json
import logging
import logging.handlers
import time
import uuid
from contextvars import ContextVar
from pathlib import Path

request_id_var: ContextVar[str] = ContextVar("gateway_request_id", default="")

ACCESS_LOGGER = "gateway.access"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": round(time.time(), 3),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "request_id": getattr(record, "request_id", "") or request_id_var.get(),
        }
        for key in ("protocol", "model", "provider", "status", "status_code",
                    "latency_ms", "prompt_tokens", "completion_tokens", "cost",
                    "key_id", "error"):
            value = getattr(record, key, None)
            if value is not None:
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def setup_logging(log_dir: Path | None, level: str = "INFO") -> None:
    """Attach a rotating JSON handler for gateway logs (idempotent)."""
    logger = logging.getLogger("gateway")
    if any(getattr(h, "_yanmen", False) for h in logger.handlers):
        return
    logger.setLevel(level)
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        path = log_dir / "gateway.jsonl"
        handler = logging.handlers.RotatingFileHandler(
            path, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8")
        handler._yanmen = True  # type: ignore[attr-defined]
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.propagate = False


def new_request_id(inbound: str | None = None) -> str:
    """Accept a well-formed inbound id; otherwise mint a UUID4."""
    if inbound:
        cleaned = inbound.strip()
        if 8 <= len(cleaned) <= 128 and all(c.isalnum() or c in "-_." for c in cleaned):
            return cleaned
    return str(uuid.uuid4())


def log_access(**fields) -> None:
    record = logging.getLogger(ACCESS_LOGGER)
    record.info("access", extra={"request_id": request_id_var.get(), **fields})
