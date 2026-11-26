#!/usr/bin/env bash
# Start Laya with the MGateway virtualenv.
# Host/port come from LAYA_HOST / LAYA_PORT (defaults 127.0.0.1:9100).
set -euo pipefail

HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd -- "$HERE/.." && pwd)"
PY="${PYTHON:-$ROOT/.venv/bin/python}"

if [[ ! -x "$PY" ]]; then
  echo "error: python interpreter not found/executable: $PY" >&2
  echo "       expected the MGateway virtualenv at $ROOT/.venv" >&2
  exit 1
fi

cd "$ROOT"
exec "$PY" -m laya.main \
  --host "${LAYA_HOST:-127.0.0.1}" \
  --port "${LAYA_PORT:-9100}"
