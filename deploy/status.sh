#!/bin/bash
set -uo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
set -a; . "$APP_DIR/deploy/env.sh"; set +a
echo "== liveness (/healthz) =="
curl -fsS -m 3 "http://$GATEWAY_HOST:$GATEWAY_PORT/healthz" || echo "unreachable"
echo
echo "== readiness (/readyz) =="
curl -fsS -m 3 "http://$GATEWAY_HOST:$GATEWAY_PORT/readyz" || echo "NOT READY"
echo
echo "== listener =="
lsof -nP -iTCP:"$GATEWAY_PORT" -sTCP:LISTEN | tail -n +1 || true
echo "== launchd =="
launchctl print "gui/$(id -u)/com.yanmen.gateway" 2>/dev/null | grep -E "state|pid" || echo "not loaded"
