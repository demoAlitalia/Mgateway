#!/bin/bash
# YanMen Gateway launcher (used by both launchd and manual start)
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
set -a
. "$APP_DIR/deploy/env.sh"
set +a
mkdir -p "$APP_DIR/logs" "$(dirname "$GATEWAY_DB")"
exec "$APP_DIR/.venv/bin/python" -m uvicorn gateway.server:app \
  --host "$GATEWAY_HOST" --port "$GATEWAY_PORT" --log-level info \
  --timeout-graceful-shutdown 30 --limit-concurrency 200
