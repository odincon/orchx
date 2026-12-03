"""Server-sent event loops for the OrchX monitor."""

from __future__ import annotations

import json
import time
from http import HTTPStatus
from typing import Any

from orchx.execution.worker_stream import build_worker_delta
from orchx.monitoring.projects import ProjectContext
from orchx.shared.common import config_get
from orchx.shared.redaction import mask_sensitive_value, normalize_sensitive_patterns


def send_sse_headers(handler: Any) -> None:
    handler.send_response(HTTPStatus.OK)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache")
    handler.send_header("Connection", "keep-alive")
    handler.end_headers()


def safe_stream_payload(context: ProjectContext, payload: Any) -> Any:
    patterns = normalize_sensitive_patterns(
        config_get(context.repository.config, "trace.redact_patterns", [])
    )
    return mask_sensitive_value(payload, patterns)


def serve_board_stream(handler: Any, context: ProjectContext) -> None:
    """Stream compact board snapshots via SSE."""

    send_sse_headers(handler)
    previous_revision: str | None = None
    try:
        while True:
            board = handler.board_snapshot(context)
            revision = str(board.get("revision") or "")
            wire_payload = json.dumps(
                safe_stream_payload(
                    context,
                    {
                        "ok": True,
                        "board": board,
                        "changed": revision != previous_revision,
                    },
                ),
                ensure_ascii=False,
            )
            message = f"event: board\ndata: {wire_payload}\n\n".encode("utf-8")
            handler.wfile.write(message)
            handler.wfile.flush()
            previous_revision = revision
            time.sleep(handler.refresh_seconds)
    except (BrokenPipeError, ConnectionResetError):
        return


def serve_worker_stream(handler: Any, context: ProjectContext, worker_id: str, *, include_hidden_thinking: bool = False) -> None:
    """Stream one worker's lifecycle, log, progress, write, and evidence events."""

    send_sse_headers(handler)
    stream_state: dict[str, Any] | None = None
    try:
        while True:
            delta, stream_state = build_worker_delta(
                context.repository,
                worker_id,
                stream_state,
                include_hidden_thinking=include_hidden_thinking,
            )
            if delta is None:
                message = json.dumps(
                    {"ok": False, "error": f"Worker '{worker_id}' not found"},
                    ensure_ascii=False,
                )
                handler.wfile.write(f"event: error\ndata: {message}\n\n".encode("utf-8"))
                handler.wfile.flush()
                return
            for event in delta.get("events", []):
                event_name = str(event.get("kind") or "worker")
                wire_payload = json.dumps(
                    safe_stream_payload(
                        context,
                        {"ok": True, "worker_id": worker_id, "event": event},
                    ),
                    ensure_ascii=False,
                )
                handler.wfile.write(f"event: {event_name}\ndata: {wire_payload}\n\n".encode("utf-8"))
                handler.wfile.flush()
            time.sleep(handler.refresh_seconds)
    except (BrokenPipeError, ConnectionResetError):
        return


def serve_snapshot_stream(handler: Any, context: ProjectContext) -> None:
    """Stream legacy full monitor snapshots to the browser via SSE."""

    send_sse_headers(handler)
    previous_payload: str | None = None
    try:
        while True:
            snapshot = context.repository.snapshot(include_logs=False)
            stable_payload = json.dumps(
                {
                    "project": snapshot["project"],
                    "manager": snapshot["manager"],
                    "summary": snapshot["summary"],
                    "tasks": snapshot["tasks"],
                    "workers": snapshot["workers"],
                    "alerts": snapshot["alerts"],
                    "events": snapshot["events"],
                    "logs": snapshot["logs"],
                    "state_revision": snapshot["state_revision"],
                    "ledger_integrity": snapshot["ledger_integrity"],
                    "scope": snapshot["scope"],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            if stable_payload != previous_payload:
                wire_payload = json.dumps(
                    safe_stream_payload(context, snapshot),
                    ensure_ascii=False,
                )
                message = f"event: snapshot\ndata: {wire_payload}\n\n".encode("utf-8")
                handler.wfile.write(message)
                handler.wfile.flush()
                previous_payload = stable_payload
            time.sleep(handler.refresh_seconds)
    except (BrokenPipeError, ConnectionResetError):
        return
