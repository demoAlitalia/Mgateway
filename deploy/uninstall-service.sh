#!/bin/bash
# Remove the LaunchAgent (keeps code and database)
set -uo pipefail
launchctl bootout "gui/$(id -u)/com.yanmen.gateway" 2>/dev/null || true
rm -f "$HOME/Library/LaunchAgents/com.yanmen.gateway.plist"
echo "uninstalled com.yanmen.gateway"
