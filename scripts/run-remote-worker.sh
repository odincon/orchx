#!/usr/bin/env bash
# OrchX remote-worker compatibility entry point.
#
# Remote execution must be implemented by a dispatcher/provider adapter that
# can preserve the same capsule, outcome, intervention, and isolation
# contracts as a local worker. The former script edited tasks.json directly
# and is intentionally fail-closed.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ORCHX_DIR="$(dirname "$SCRIPT_DIR")"
SPRINT="${1:-}"
MODULE="${2:-}"

if [[ -z "$SPRINT" || -z "$MODULE" || $# -ne 2 ]]; then
    echo "用法: $(basename "$0") <sprint> <module>" >&2
    exit 2
fi

PYTHONPATH="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}" \
    exec python3 -m orchx.execution.remote_gateway \
        --root "$ORCHX_DIR" \
        --sprint "$SPRINT" \
        --task-id "$MODULE"
