# syntax=docker/dockerfile:1
#
# YanMen Unified Model Gateway - production image.
#
# UI_USERNAME and UI_PASSWORD MUST be supplied at runtime (for example via
# `docker run -e ...` or docker-compose interpolation).  The application
# deliberately refuses to boot when they are missing, when they are still
# admin/admin, or when UI_PASSWORD is shorter than 12 characters.
#
# NOTE: Docker is not installed in the current build environment, so this
# image has NOT been built locally.  CI's `docker` job performs the build;
# treat the Dockerfile as syntactically reviewed but smoke-test it in CI.
FROM python:3.12-slim

# Keep Python output unbuffered for container logs.  GATEWAY_DB points at the
# mounted /data volume so the SQLite database survives container replacement.
ENV GATEWAY_HOST=0.0.0.0 \
    GATEWAY_PORT=9000 \
    PYTHONUNBUFFERED=1 \
    GATEWAY_DB=/data/gateway.db \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Dependencies first: this layer is reused as long as requirements.txt is
# unchanged, even when application code changes.
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt

# Non-root runtime user with a fixed uid/gid.  The data directory is created
# before VOLUME is declared so a fresh named/anonymous volume inherits its
# ownership.
RUN groupadd --gid 10001 gateway \
    && useradd --uid 10001 --gid 10001 --no-create-home \
       --shell /usr/sbin/nologin gateway \
    && mkdir -p /data \
    && chown 10001:10001 /data

# Only the application payload is copied; tests, docs, deploy secrets and
# local virtualenvs are excluded by .dockerignore.
COPY --chown=10001:10001 gateway/ ./gateway/
COPY --chown=10001:10001 static/ ./static/
COPY --chown=10001:10001 main.py pyproject.toml ./

USER 10001:10001

# SQLite database + WAL files live here.  Mount a host directory or a named
# volume to persist them.
VOLUME ["/data"]

EXPOSE 9000

# uvicorn handles SIGTERM and gives in-flight (possibly streaming) requests up
# to 30 seconds to finish.
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:9000/healthz',timeout=2).status==200 else 1)"

CMD ["python", "-m", "uvicorn", "gateway.server:app", "--host", "0.0.0.0", "--port", "9000", "--timeout-graceful-shutdown", "30"]
