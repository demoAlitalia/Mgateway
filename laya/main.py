"""Entry point for the Laya sidecar: ``python -m laya.main``.

Host/port/log level default to the ``LAYA_*`` environment variables; explicit
CLI flags win.  ``run.sh`` simply forwards the environment to this module.
"""
from __future__ import annotations

import argparse
import logging

import uvicorn

from . import __version__
from .config import VALID_LOG_LEVELS, get_settings
from .server import create_app


def main(argv: list[str] | None = None) -> int:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        prog="python -m laya.main",
        description="Laya System-1 decision service (YanMen gateway sidecar).",
    )
    parser.add_argument("--host", default=settings.host, help="bind host (env LAYA_HOST)")
    parser.add_argument("--port", type=int, default=settings.port, help="bind port (env LAYA_PORT)")
    parser.add_argument(
        "--log-level",
        default=settings.log_level,
        help="CRITICAL/ERROR/WARNING/INFO/DEBUG (env LAYA_LOG_LEVEL)",
    )
    parser.add_argument("--version", action="version", version=f"laya {__version__}")
    args = parser.parse_args(argv)

    log_level = str(args.log_level).strip().upper()
    if log_level not in VALID_LOG_LEVELS:
        parser.error(f"--log-level must be one of {', '.join(VALID_LOG_LEVELS)}")
    if not (1 <= args.port <= 65535):
        parser.error(f"--port out of range: {args.port}")

    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logger = logging.getLogger("laya")
    try:
        app = create_app(settings)
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 2

    logger.info(
        "laya %s listening on http://%s:%d (engine=%s, auth=%s)",
        __version__,
        args.host,
        args.port,
        settings.engine,
        "on" if settings.auth_enabled else "off",
    )
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level=log_level.lower(),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
