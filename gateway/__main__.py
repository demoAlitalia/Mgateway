"""``python -m gateway`` / ``mgateway`` entry point."""
from __future__ import annotations

import uvicorn

from .config import get_settings


def main() -> None:
    settings = get_settings()
    uvicorn.run(
        "gateway.server:app",
        host=settings.host,
        port=settings.port,
        log_level="info",
        timeout_graceful_shutdown=30,
        workers=1,  # rate limits / credential cooldowns are per-process
    )


if __name__ == "__main__":
    main()
