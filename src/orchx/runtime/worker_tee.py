"""Provider-neutral JSON stream tee for worker CLIs.

Codex keeps its dedicated tee for exact event compatibility.  This module is
used by non-Codex adapters such as Claude Code, where stream schemas may drift.
Unknown events are stored as raw trace events while readable text is still
forwarded to the worker log.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from orchx.runtime.trace_store import (
    TraceStore,
    TraceStoreConfig,
    mask_sensitive,
    resolve_state_dir,
    sensitive_patterns_from_env,
)

HIDDEN_THINKING_MODES = {"redact", "raw"}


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


def normalize_event(adapter: str, raw: dict[str, Any], *, hidden_thinking: str = "redact") -> tuple[str, dict[str, Any], str | None]:
    event_type = str(raw.get("type") or raw.get("event") or "")
    if adapter == "claude":
        return normalize_claude_event(raw, event_type, hidden_thinking=hidden_thinking)
    return "raw", {"adapter": adapter, "payload": raw}, None


def normalize_claude_event(
    raw: dict[str, Any],
    event_type: str,
    *,
    hidden_thinking: str = "redact",
) -> tuple[str, dict[str, Any], str | None]:
    hidden_mode = normalize_hidden_thinking_mode(hidden_thinking)
    sanitized = raw if hidden_mode == "raw" else sanitize_claude_payload(raw)
    if event_type == "assistant":
        text = claude_content_text(raw)
        return "agent_message", {"adapter": "claude", "hidden_thinking": hidden_mode, "text": text, "payload": sanitized}, text or None
    if event_type == "result":
        text = str(raw.get("result") or raw.get("message") or raw.get("text") or "")
        payload = {"adapter": "claude", "hidden_thinking": hidden_mode, "status": raw.get("subtype") or raw.get("status"), "payload": sanitized}
        return "turn_completed", payload, text or None
    if event_type in {"system", "user"}:
        return "raw", {"adapter": "claude", "hidden_thinking": hidden_mode, "claude_type": event_type, "payload": sanitized}, None
    if event_type in {"error", "api_error"} or "error" in event_type:
        return "error", {"adapter": "claude", "hidden_thinking": hidden_mode, "payload": sanitized}, json.dumps(sanitized, ensure_ascii=False)[:500]
    text = claude_content_text(raw)
    return "raw", {"adapter": "claude", "hidden_thinking": hidden_mode, "claude_type": event_type, "payload": sanitized}, text or None


def sanitize_claude_payload(value: Any) -> Any:
    """Remove hidden reasoning text from Claude stream payloads before trace write.

    The trace should keep a durable event trail, but hidden deliberation is not
    retained unless the operator explicitly enables raw mode. Redacted mode
    stores only reproducibility metadata.
    """

    if isinstance(value, list):
        return [sanitize_claude_payload(item) for item in value]
    if not isinstance(value, dict):
        return value

    item_type = str(value.get("type") or "").strip().lower()
    if item_type in {"thinking", "thinking_delta"}:
        return redact_thinking_item(value)

    sanitized: dict[str, Any] = {}
    for key, child in value.items():
        lowered = str(key).lower()
        if lowered in {"thinking", "signature"}:
            sanitized[key] = redact_text_value(child, redaction_reason=f"claude_{lowered}")
            continue
        sanitized[key] = sanitize_claude_payload(child)
    return sanitized


def redact_thinking_item(item: dict[str, Any]) -> dict[str, Any]:
    text_parts: list[str] = []
    for key in ("thinking", "text", "content"):
        value = item.get(key)
        if isinstance(value, str):
            text_parts.append(value)
    text = "\n".join(text_parts)
    redacted = {
        "type": str(item.get("type") or "thinking"),
        "redacted": True,
        "redaction_reason": "hidden_thinking",
        "char_count": len(text),
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else "",
    }
    if "id" in item:
        redacted["id"] = str(item.get("id") or "")
    return redacted


def redact_text_value(value: Any, *, redaction_reason: str) -> dict[str, Any]:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True)
    return {
        "redacted": True,
        "redaction_reason": redaction_reason,
        "char_count": len(text),
        "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest() if text else "",
    }


def claude_content_text(raw: dict[str, Any]) -> str:
    message = raw.get("message") if isinstance(raw.get("message"), dict) else raw
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(raw.get("text") or "")
    parts: list[str] = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
    return "\n".join(part for part in parts if part)


def normalize_hidden_thinking_mode(value: str | None) -> str:
    mode = str(value or "redact").strip().lower()
    if mode in HIDDEN_THINKING_MODES:
        return mode
    return "redact"


def main() -> int:
    parser = argparse.ArgumentParser(description="Tee provider JSON output into OrchX trace store.")
    parser.add_argument("--adapter", required=True, help="Provider adapter name, for example claude.")
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--turn-id", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--no-pii-mask", action="store_true")
    parser.add_argument(
        "--hidden-thinking",
        choices=sorted(HIDDEN_THINKING_MODES),
        default=None,
        help="Claude thinking trace retention. Default/env unset is redact; raw must be explicitly enabled.",
    )
    parser.add_argument(
        "--record-raw-events",
        choices=["0", "1", "false", "true", "off", "on"],
        default=None,
        help="Whether unknown/raw provider events are retained in trace jsonl. Default/env unset is on.",
    )
    args = parser.parse_args()

    state_dir = Path(args.state_dir) if args.state_dir else resolve_state_dir()
    sensitive_patterns = sensitive_patterns_from_env()
    config = TraceStoreConfig(
        state_dir=state_dir,
        pii_mask=not args.no_pii_mask,
        sensitive_patterns=sensitive_patterns,
    )
    adapter = str(args.adapter or "").strip().lower()
    hidden_thinking = normalize_hidden_thinking_mode(args.hidden_thinking or os.environ.get("ORCHX_TRACE_HIDDEN_THINKING"))
    record_raw_events = trace_bool(args.record_raw_events or os.environ.get("ORCHX_TRACE_RECORD_RAW_EVENTS"), default=True)

    with TraceStore(config, worker_id=args.worker_id, turn_id=args.turn_id) as store:
        for raw_line in sys.stdin:
            line = raw_line.rstrip("\n")
            if not line:
                continue
            try:
                event = json.loads(line)
                if not isinstance(event, dict):
                    raise ValueError("non-object event")
                if adapter == "claude" and event.get("session_id"):
                    store.update_provider_session_id(str(event.get("session_id") or ""))
                event_type, payload, human = normalize_event(adapter, event, hidden_thinking=hidden_thinking)
                if should_record_trace_event(event_type, record_raw_events=record_raw_events):
                    store.record_event(event_type, payload)
                if human:
                    sys.stdout.write(mask_sensitive(human, sensitive_patterns) + "\n")
                    sys.stdout.flush()
            except (json.JSONDecodeError, ValueError):
                if record_raw_events:
                    store.record_event("raw", {"adapter": adapter, "text": line})
                sys.stdout.write(mask_sensitive(line, sensitive_patterns) + "\n")
                sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
