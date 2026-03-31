#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
BRIDGE_PORT="${BRIDGE_PORT:-8787}"
exec uvicorn app.bridge.server:app --host 0.0.0.0 --port "$BRIDGE_PORT"
