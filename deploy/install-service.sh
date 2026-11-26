#!/bin/bash
# Install/refresh the LaunchAgent (auto-start at login, auto-restart on crash)
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLIST="com.yanmen.gateway.plist"
DEST="$HOME/Library/LaunchAgents/$PLIST"
mkdir -p "$HOME/Library/LaunchAgents"
cp "$APP_DIR/deploy/$PLIST" "$DEST"
launchctl bootout "gui/$(id -u)/com.yanmen.gateway" 2>/dev/null || true
# launchd occasionally reports "Input/output error" right after a bootout;
# retry a few times before giving up.
ok=0
for i in 1 2 3 4 5; do
  if launchctl bootstrap "gui/$(id -u)" "$DEST" 2>/dev/null; then ok=1; break; fi
  sleep 1
done
if [ "$ok" -ne 1 ]; then
  echo "bootstrap failed after 5 attempts" >&2
  exit 1
fi
echo "installed -> $DEST"
