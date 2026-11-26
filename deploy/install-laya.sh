#!/bin/bash
# 安装/刷新 Laya sidecar 的 LaunchAgent
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST="$HOME/Library/LaunchAgents/com.yanmen.laya.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cp "$APP_DIR/deploy/com.yanmen.laya.plist" "$DEST"
launchctl bootout "gui/$(id -u)/com.yanmen.laya" 2>/dev/null || true
ok=0
for i in 1 2 3 4 5; do
  if launchctl bootstrap "gui/$(id -u)" "$DEST" 2>/dev/null; then ok=1; break; fi
  sleep 1
done
[ "$ok" -eq 1 ] || { echo "bootstrap failed after 5 attempts" >&2; exit 1; }
echo "installed -> $DEST"
