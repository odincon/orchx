#!/usr/bin/env bash
# OrchX — 停止监控面板（UI + API）

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ORCHX_DIR="$(dirname "$SCRIPT_DIR")"
. "$SCRIPT_DIR/lib.sh"

STATE_DIR="$(orchx_state_dir)"
PID_FILE="$STATE_DIR/run/dashboard.pid"
META_FILE="$STATE_DIR/run/dashboard.meta"

if [[ ! -f "$PID_FILE" ]]; then
    echo "OrchX dashboard is not running."
    exit 0
fi

PID="$(cat "$PID_FILE" 2>/dev/null || true)"
if [[ -z "$PID" ]]; then
    rm -f "$PID_FILE" "$META_FILE"
    echo "Stale dashboard pid file removed."
    exit 0
fi

if kill -0 "$PID" 2>/dev/null; then
    kill "$PID"
    sleep 1
    if kill -0 "$PID" 2>/dev/null; then
        kill -9 "$PID"
    fi
    echo "OrchX dashboard stopped. PID: $PID"
else
    echo "Dashboard process $PID was not running."
fi

rm -f "$PID_FILE" "$META_FILE"
