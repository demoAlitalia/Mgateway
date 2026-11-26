#!/bin/bash
# Stop the running gateway by port (works for launchd- and manual-started processes)
set -uo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
set -a; . "$APP_DIR/deploy/env.sh"; set +a
# launchd 管理时直接 bootout：先 SIGTERM 等优雅退出，超时才强杀，
# 且不会触发 KeepAlive 的自动重启。
if launchctl print "gui/$(id -u)/com.yanmen.gateway" >/dev/null 2>&1; then
  launchctl bootout "gui/$(id -u)/com.yanmen.gateway"
else
  PIDS=$(lsof -nP -iTCP:"$GATEWAY_PORT" -sTCP:LISTEN -t 2>/dev/null || true)
  [ -n "$PIDS" ] && kill $PIDS 2>/dev/null
fi
for i in $(seq 1 30); do
  lsof -nP -iTCP:"$GATEWAY_PORT" -sTCP:LISTEN -t >/dev/null 2>&1 || { echo "stopped"; exit 0; }
  sleep 1
done
echo "force killing after 30s grace"
lsof -nP -iTCP:"$GATEWAY_PORT" -sTCP:LISTEN -t | xargs -r kill -9
echo "stopped (forced)"
