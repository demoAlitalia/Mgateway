#!/bin/bash
# Laya 决策服务启动器(launchd / 手工通用)
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP_DIR"
set -a
. "$APP_DIR/deploy/laya.env.sh"
set +a
exec "$APP_DIR/.venv/bin/python" -m laya.main
