"""FastAPI application assembly."""
from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse

from . import admin_api, log_writer, metrics, strata_monitor, tasks
from .api import router as api_router
from .config import get_settings
from .db import get_db, init_db, now_iso
from .logging_setup import log_access, new_request_id, request_id_var, setup_logging
from .upstream import close_client, init_client

_HERE = Path(__file__).resolve().parent
STATIC_DIR = next(
    (p for p in (_HERE / "static", _HERE.parent / "static") if (p / "admin.html").exists()),
    _HERE.parent / "static",
)
LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
ADMIN_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "connect-src 'self'; frame-ancestors 'none'"
)


# ---------------------------------------------------------------------------
# background jobs (supervised, single-shot bodies)
# ---------------------------------------------------------------------------

async def _log_retention_once() -> None:
    from .observability import purge_old_logs

    days = int(get_db().get_setting("log_retention_days", 90) or 0)
    if days > 0:
        purge_old_logs(days)


async def _usage_refresh_once() -> None:
    db = get_db()
    if not bool(db.get_setting("balance_autorefresh", False)):
        return
    from . import providers, usage_probe

    for provider in providers.list_providers():
        if not provider.get("enabled"):
            continue
        for cred in provider.get("credentials", []):
            if not cred.get("enabled"):
                continue
            try:
                await usage_probe.probe_credential(provider, cred)
            except Exception:
                continue


def _usage_interval() -> float:
    db = get_db()
    if not bool(db.get_setting("balance_autorefresh", False)):
        return 300.0
    return max(60.0, float(db.get_setting("balance_interval_min", 30) or 30) * 60)


async def _daily_backup_once() -> None:
    """Rolling VACUUM INTO snapshot next to the live database."""
    from datetime import datetime, timezone

    settings = get_settings()
    db_path = Path(settings.db_path)
    backup_dir = db_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"gateway-{stamp}.db"
    get_db().execute(f"VACUUM INTO '{target.as_posix()}'")
    keep = 7
    backups = sorted(backup_dir.glob("gateway-*.db"))
    for old in backups[:-keep]:
        with contextlib.suppress(OSError):
            old.unlink()


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(LOG_DIR)
    db = get_db()
    if not db.quick_check():
        raise RuntimeError(
            f"database failed PRAGMA quick_check: {settings.db_path} "
            "(refusing to start on a possibly corrupt database)"
        )
    init_client()
    log_writer.start()
    tasks.start_all()
    try:
        yield
    finally:
        await tasks.stop_all()
        log_writer.stop()
        await close_client()
        db.checkpoint("TRUNCATE")
        db.close()


def create_app() -> FastAPI:
    settings = get_settings()
    problems = settings.validate()
    if problems:
        raise RuntimeError(
            "refusing to start: " + "; ".join(problems)
            + " (see deploy/README.md for the required environment variables)"
        )
    init_db(settings.db_path)

    app = FastAPI(
        title="YanMen Unified Model Gateway",
        description="One endpoint for every model: OpenAI & Anthropic protocols, "
                    "credential pools, routing rules, fallbacks, observability.",
        version="4.2.0",
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url="/redoc" if settings.enable_docs else None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
        lifespan=lifespan,
        redirect_slashes=False,
    )
    app.include_router(api_router)
    app.include_router(admin_api.router)

    # Registered at import time so /admin/tasks can report them even before
    # (or without) the lifespan actually starting the loops.
    tasks.register("log-retention", _log_retention_once, 6 * 3600)
    tasks.register("usage-refresh", _usage_refresh_once, _usage_interval)
    tasks.register("daily-backup", _daily_backup_once, 24 * 3600)
    tasks.register("strata-probe", strata_monitor.probe_once, 10)

    @app.middleware("http")
    async def gateway_middleware(request: Request, call_next):
        rid = new_request_id(request.headers.get("x-request-id"))
        token = request_id_var.set(rid)
        request.state.request_id = rid
        path = request.url.path
        method = request.method.upper()
        mutating = method in ("POST", "PUT", "PATCH", "DELETE")

        try:
            # --- CSRF / Origin guard for the admin surface -------------------
            if path.startswith("/admin") and mutating:
                origin = request.headers.get("origin")
                if origin and urlparse(origin).netloc != request.headers.get("host"):
                    return JSONResponse({"detail": "cross-origin admin request rejected"},
                                        status_code=403)
                cookie = request.cookies.get("gw_csrf")
                if cookie:
                    sent = request.headers.get("x-csrf-token", "")
                    if not secrets.compare_digest(cookie, sent):
                        return JSONResponse(
                            {"detail": "CSRF token missing or invalid"}, status_code=403)

            # --- request body size guard ------------------------------------
            if mutating:
                raw_len = request.headers.get("content-length")
                try:
                    too_big = raw_len is not None and int(raw_len) > settings.max_body_bytes
                except ValueError:
                    too_big = False
                if too_big:
                    return JSONResponse(
                        {"error": {"message": "request body too large",
                                   "type": "invalid_request_error"}},
                        status_code=413)

            metrics.INFLIGHT.inc()
            started = time.monotonic()
            try:
                response = await call_next(request)
            finally:
                metrics.INFLIGHT.dec()
            latency_ms = (time.monotonic() - started) * 1000

            for header, value in SECURITY_HEADERS.items():
                response.headers.setdefault(header, value)
            response.headers.setdefault("X-Request-Id", rid)
            if path.startswith("/admin") or path.rstrip("/") == settings.console_path:
                response.headers.setdefault("Cache-Control", "no-store")
                if path.rstrip("/") == settings.console_path:
                    response.headers.setdefault("Content-Security-Policy", ADMIN_CSP)

            if path.startswith("/admin") and mutating:
                try:
                    get_db().execute(
                        "INSERT INTO admin_audit (ts, actor, method, path, status_code, ip, "
                        "request_id, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (now_iso(), "admin", method, path, response.status_code,
                         request.client.host if request.client else "",
                         rid, request.headers.get("content-type", "")[:120]),
                    )
                except Exception:
                    pass

            log_access(method=method, path=path, status_code=response.status_code,
                       latency_ms=round(latency_ms, 1))
            return response
        finally:
            request_id_var.reset(token)

    @app.get("/healthz")
    async def healthz():
        """Liveness: process is up. Never touches the database."""
        return {"status": "ok", "service": "YanMen", "version": "4.2.0"}

    @app.get("/readyz")
    async def readyz():
        """Readiness: the database is reachable."""
        try:
            get_db().one("SELECT 1 AS ok")
        except Exception as exc:
            return JSONResponse(
                {"status": "unavailable", "error": type(exc).__name__}, status_code=503)
        return {"status": "ready", "db": "ok"}

    @app.get("/health")
    async def health():
        return {"status": "ok", "service": "YanMen", "version": "4.2.0"}

    @app.get("/metrics")
    async def metrics_endpoint(request: Request):
        """Prometheus scrape endpoint (loopback or admin Basic only)."""
        host = request.client.host if request.client else ""
        if host not in ("127.0.0.1", "::1"):
            auth = request.headers.get("authorization", "")
            if not auth.lower().startswith("basic "):
                return PlainTextResponse("forbidden\n", status_code=403)
            import base64

            try:
                user, _, pwd = base64.b64decode(auth[6:]).decode().partition(":")
            except Exception:
                return PlainTextResponse("forbidden\n", status_code=403)
            if not (secrets.compare_digest(user, settings.admin_user)
                    and secrets.compare_digest(pwd, settings.admin_password)):
                return PlainTextResponse("forbidden\n", status_code=403)
        return PlainTextResponse(metrics.render(), media_type="text/plain; version=0.0.4")

    async def admin_console(request: Request):
        p = STATIC_DIR / "admin.html"
        if p.exists():
            response = FileResponse(p, headers={
                "Cache-Control": "no-store",
                "Pragma": "no-cache",
                "Content-Security-Policy": ADMIN_CSP,
            })
            # Double-submit CSRF token: readable by the console JS, compared
            # against the X-CSRF-Token header on every mutating admin call.
            if not request.cookies.get("gw_csrf"):
                response.set_cookie("gw_csrf", secrets.token_urlsafe(32),
                                    path="/", samesite="strict", httponly=False)
            return response
        return JSONResponse({"error": "admin console not built"}, status_code=404)

    # Console page at the configured path (default /ymconsole), exact match only.
    app.add_api_route(settings.console_path, admin_console, methods=["GET"])

    return app


app = create_app()
