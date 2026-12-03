#!/usr/bin/env bash
# Compatibility entry point; verification policy lives in the repository layer.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ORCHX_DIR="$(dirname "$SCRIPT_DIR")"
SPRINT="${1:-1}"

PYTHONPATH="${ORCHX_PYTHONPATH:-$ORCHX_DIR/src}" \
    exec python3 -m orchx.supervision.verification_loop \
        --root "$ORCHX_DIR" \
        --sprint "$SPRINT"
