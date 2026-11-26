#!/bin/bash
# Restart the launchd-managed gateway
set -uo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if launchctl print "gui/$(id -u)/com.yanmen.gateway" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$(id -u)/com.yanmen.gateway"
  echo "restarted via launchd"
else
  echo "service not installed; start manually with deploy/start.sh"
fi
