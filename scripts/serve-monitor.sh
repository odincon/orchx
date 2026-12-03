#!/usr/bin/env bash
# OrchX — 本地实时监控服务

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ORCHX_DIR="$(dirname "$SCRIPT_DIR")"

. "$SCRIPT_DIR/lib.sh"

export PYTHONPATH="$ORCHX_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

HOST="$(orchx_monitor_host)"
PORT="$(orchx_monitor_port)"
REFRESH_SECONDS="$(orchx_monitor_refresh_seconds)"

exec python3 -m orchx.monitor_server \
    --root "$ORCHX_DIR" \
    --host "$HOST" \
    --port "$PORT" \
    --refresh-seconds "$REFRESH_SECONDS" \
    "$@"
