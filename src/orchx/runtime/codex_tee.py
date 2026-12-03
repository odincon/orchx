"""orchx.runtime.codex_tee — split codex --json stdout into trace + human stream.

Pipeline (in run-worker.sh):

    codex --json [args] - < prompt_file
        │
        ▼
    python3 -m orchx.runtime.codex_tee --worker-id <id> [--turn-id <id>]
        │
        ├─→ structured events ──→ TraceStore jsonl
        └─→ human-readable text ──→ stdout  (which then tee'd to worker log)

The wrapper never blocks the codex stream: each line is parsed, a trace event
is appended, and a human-readable line is printed. Parse errors or trace
failures are logged to stderr but the original line is forwarded so the
worker log never loses content.

Exit code: matches `codex`'s exit code (read from the wrapping shell since
the pipe truncates it; we just exit 0 and let the shell pipefail capture
codex's actual exit).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Optional

from orchx.runtime.trace_store import (
    TraceStore,
    TraceStoreConfig,
    mask_sensitive,
    resolve_state_dir,
    sensitive_patterns_from_env,
)


def trace_bool(value: str | None, *, default: bool) -> bool:
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


def should_record_trace_event(event_type: str, *, record_raw_events: bool) -> bool:
    return record_raw_events or str(event_type or "") != "raw"


# ───────────────────────────────────────────────────────────────────
# Event normalization
# ───────────────────────────────────────────────────────────────────
#
# codex --json emits a known set of event kinds. We normalize each into one
# of our schema's event_type values so downstream consumers see a stable
# vocabulary regardless of codex CLI minor-version drift.


def normalize_event(raw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return (orchx_event_type, payload) for a codex --json event line.

    Unknown event shapes are bucketed into "raw" so they're still preserved.
    """
    codex_type = raw.get("type", "")

    if codex_type == "thread.started":
        return "thread_started", {"thread_id": raw.get("thread_id", "")}

    if codex_type == "turn.started":
        return "turn_started", {}

    if codex_type == "turn.completed":
        return "turn_completed", {"usage": raw.get("usage", {})}

    if codex_type == "item.completed":
        item = raw.get("item", {}) or {}
        item_type = item.get("type", "")
        # Codex item types observed: agent_message, agent_reasoning,
        # tool_call, command_executed, file_read, file_change. Map them.
        if item_type == "agent_message":
            return "agent_message", {
                "id": item.get("id"),
                "text": item.get("text", ""),
            }
        if item_type in {"agent_reasoning", "reasoning"}:
            text = str(item.get("text", "") or item.get("content", ""))
            return "reasoning", {
                "id": item.get("id"),
                "redacted": True,
                "redaction_reason": "hidden_reasoning",
                "char_count": len(text),
                "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else "",
            }
        if item_type in {"tool_call", "command_executed"}:
            return "tool_call", {
                "id": item.get("id"),
                "tool": item.get("tool") or item.get("command"),
                "args": item.get("args") or item.get("input"),
                "result_preview": item.get("result_preview"),
                "status": item.get("status"),
            }
        if item_type in {"file_read", "file_change"}:
            return "tool_call", {
                "id": item.get("id"),
                "tool": item_type,
                "args": {
                    "path": item.get("path"),
                    "lines": item.get("lines"),
                },
                "status": item.get("status"),
            }
        # Unknown item shape — preserve fully for future analysis.
        return "raw", {"codex_type": codex_type, "item": item}

    if codex_type.startswith("error") or "error" in codex_type:
        return "error", {"codex_type": codex_type, "payload": raw}

    return "raw", {"codex_type": codex_type, "payload": raw}


# ───────────────────────────────────────────────────────────────────
# Human-readable rendering
# ───────────────────────────────────────────────────────────────────


def render_human(event_type: str, payload: dict[str, Any]) -> Optional[str]:
    """Format a normalized event for the worker log.

    Returns None to suppress this event from stdout (e.g. heartbeat-ish).
    Otherwise returns a single line of text (no trailing newline).
    """
    if event_type == "thread_started":
        return f"[codex] thread started: {payload.get('thread_id', '')}"
    if event_type == "turn_started":
        return "[codex] turn started"
    if event_type == "turn_completed":
        usage = payload.get("usage", {}) or {}
        in_tok = usage.get("input_tokens", "?")
        out_tok = usage.get("output_tokens", "?")
        reason_tok = usage.get("reasoning_output_tokens", "?")
        return f"[codex] turn completed | in={in_tok} out={out_tok} reasoning={reason_tok}"
    if event_type == "agent_message":
        return payload.get("text", "") or ""
    if event_type == "reasoning":
        return (
            "[codex] reasoning redacted "
            f"chars={int(payload.get('char_count') or 0)} sha256={str(payload.get('sha256') or '')[:12]}"
        )
    if event_type == "tool_call":
        tool = payload.get("tool", "?")
        args = payload.get("args", {})
        status = payload.get("status")
        suffix = f" → {status}" if status else ""
        # Values may contain file contents or deleted sensitive evidence.
        # Human logs retain the tool shape, never the argument payload.
        if isinstance(args, dict):
            args_preview = "keys=" + ",".join(sorted(str(key) for key in args))
        else:
            args_preview = f"type={type(args).__name__}"
        return f"[codex] tool {tool}({args_preview}){suffix}"
    if event_type == "error":
        return f"[codex] ERROR {payload.get('codex_type', '')}"
    if event_type == "raw":
        # Suppress unknown raw events from the worker log to avoid spam.
        # They are still in the trace file for later analysis.
        return None
    return None


def _short_repr(value: Any, max_len: int = 80) -> str:
    text = repr(value) if not isinstance(value, str) else value
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


# ───────────────────────────────────────────────────────────────────
# Main loop
# ───────────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Tee codex --json output into orchx trace store + human stream.",
    )
    parser.add_argument(
        "--worker-id",
        required=True,
        help="Worker id (matches SAFE_MODULE in run-worker.sh).",
    )
    parser.add_argument(
        "--turn-id",
        default=None,
        help="Optional explicit turn id. If omitted, a UUID is generated.",
    )
    parser.add_argument(
        "--state-dir",
        default=None,
        help="State directory override (defaults to ORCHX_STATE_DIR / orchx/state).",
    )
    parser.add_argument(
        "--no-pii-mask",
        action="store_true",
        help="Disable PII masking (debugging only).",
    )
    parser.add_argument(
        "--record-raw-events",
        choices=["0", "1", "false", "true", "off", "on"],
        default=None,
        help="Whether unknown/raw codex events are retained in trace jsonl. Default/env unset is on.",
    )
    args = parser.parse_args()

    state_dir = (
        Path(args.state_dir) if args.state_dir else resolve_state_dir()  # type: ignore[name-defined]
    )
    sensitive_patterns = sensitive_patterns_from_env()
    config = TraceStoreConfig(
        state_dir=state_dir,
        pii_mask=not args.no_pii_mask,
        sensitive_patterns=sensitive_patterns,
    )
    record_raw_events = trace_bool(args.record_raw_events or os.environ.get("ORCHX_TRACE_RECORD_RAW_EVENTS"), default=True)

    with TraceStore(config, worker_id=args.worker_id, turn_id=args.turn_id) as store:
        for raw_line in sys.stdin:
            line = raw_line.rstrip("\n")
            if not line:
                continue
            # Try to parse as JSON; on parse failure, treat the line as
            # plain text (codex may emit "Reading prompt from stdin..."
            # and similar non-JSON banners before the stream starts).
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("non-object event")
                event_type, payload = normalize_event(event)
                if should_record_trace_event(event_type, record_raw_events=record_raw_events):
                    store.record_event(event_type, payload)
                if event_type == "thread_started":
                    store.update_thread_id(payload.get("thread_id", ""))
                human = render_human(event_type, payload)
                if human is not None:
                    sys.stdout.write(mask_sensitive(human, sensitive_patterns) + "\n")
                    sys.stdout.flush()
            except (json.JSONDecodeError, ValueError):
                # Non-JSON line — pass through unchanged and record as raw.
                if record_raw_events:
                    store.record_event("raw", {"text": line})
                sys.stdout.write(mask_sensitive(line, sensitive_patterns) + "\n")
                sys.stdout.flush()

    return 0


if __name__ == "__main__":
    sys.exit(main())
