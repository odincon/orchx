#!/usr/bin/env bash
# OrchX — 后台启动监控面板（UI + API）

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ORCHX_DIR="$(dirname "$SCRIPT_DIR")"

. "$SCRIPT_DIR/lib.sh"

HOST="${1:-$(orchx_monitor_host)}"
PORT="${2:-$(orchx_monitor_port)}"
REFRESH_SECONDS="$(orchx_monitor_refresh_seconds)"
STATE_DIR="$(orchx_state_dir)"
RUN_DIR="$STATE_DIR/run"
LOG_DIR="$(orchx_logging_dir)"
PID_FILE="$RUN_DIR/dashboard.pid"
META_FILE="$RUN_DIR/dashboard.meta"
LOG_FILE="$LOG_DIR/dashboard.log"

mkdir -p "$RUN_DIR" "$LOG_DIR"

if [[ -f "$PID_FILE" ]]; then
    EXISTING_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
    if [[ -n "$EXISTING_PID" ]] && kill -0 "$EXISTING_PID" 2>/dev/null; then
        echo "OrchX dashboard is already running."
        echo "PID: $EXISTING_PID"
        echo "URL: http://$HOST:$PORT"
        exit 0
    fi
    rm -f "$PID_FILE" "$META_FILE"
fi

if command -v ss &>/dev/null; then
    if ss -ltn "( sport = :$PORT )" | grep -q ":$PORT"; then
        echo "Port $PORT is already in use."
        exit 1
    fi
fi

export PYTHONPATH="$ORCHX_DIR/src${PYTHONPATH:+:$PYTHONPATH}"

if command -v setsid &>/dev/null; then
    setsid python3 -m orchx.monitor_server \
        --root "$ORCHX_DIR" \
        --host "$HOST" \
        --port "$PORT" \
        --refresh-seconds "$REFRESH_SECONDS" \
        </dev/null >>"$LOG_FILE" 2>&1 &
else
    nohup python3 -m orchx.monitor_server \
        --root "$ORCHX_DIR" \
        --host "$HOST" \
        --port "$PORT" \
        --refresh-seconds "$REFRESH_SECONDS" \
        </dev/null >>"$LOG_FILE" 2>&1 &
fi

PID=$!
echo "$PID" > "$PID_FILE"
cat > "$META_FILE" <<EOF
host=$HOST
port=$PORT
log_file=$LOG_FILE
started_at=$(date -Iseconds)
EOF

sleep 1
if ! kill -0 "$PID" 2>/dev/null; then
    echo "Failed to start OrchX dashboard. Check $LOG_FILE"
    rm -f "$PID_FILE" "$META_FILE"
    exit 1
fi

echo "OrchX dashboard started."
echo "PID: $PID"
echo "URL: http://$HOST:$PORT"
echo "Log: $LOG_FILE"
