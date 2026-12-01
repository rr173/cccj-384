#!/usr/bin/env bash
# Start the mirror-sign planner HTTP service.
# Usage: ./start.sh [port]   (default port: $PORT or 8080)
set -euo pipefail
cd "$(dirname "$0")"
PORT="${1:-${PORT:-8080}}"
export MIRROR_SIGN_DATA="${MIRROR_SIGN_DATA:-/workspace/runtime_data}"
exec python3 server.py --port "$PORT"
