"""Prompt-facing structured marker contracts.

The prompt templates, run packets and log parsers import marker examples from
this module so a wording change cannot silently desync worker instructions from
the live stream parser.
"""

from __future__ import annotations

import json
from typing import Any


PROGRESS_EVENT_SCHEMA_VERSION = "orchx.progress_event.v1"
AGENT_REQUEST_SCHEMA_VERSION = "orchx.agent_request.v1"

PROGRESS_EVENT_EXAMPLES: tuple[dict[str, Any], ...] = (
    {"kind": "progress", "phase": "analysis", "summary": "checking contract boundaries"},
    {"kind": "progress", "phase": "analysis", "summary": "reading task card and scoped files"},
    {"kind": "progress", "phase": "implementation", "summary": "writing scoped artifact inside write_scope"},
    {"kind": "progress", "phase": "completion", "summary": "evidence ready and write_scope checked"},
    {"kind": "command", "cmd": "pytest -q", "status": "running"},
    {"kind": "command", "cmd": "npm run verify", "status": "passed", "exit": 0},
    {"kind": "blocked", "reason": "needs supervisor decision", "needs": "supervisor_decision"},
)

AGENT_REQUEST_EXAMPLE: dict[str, Any] = {
    "request_type": "import_request",
    "target_module": "runtime",
    "summary": "Need build(projectRoot) contract",
    "reason": "Preview gate needs runtime evidence",
    "requested_contract": {"input": "projectRoot", "output": "BuildResult"},
}


def marker_line(marker: str, payload: dict[str, Any]) -> str:
    """Render one structured marker example as a single log line."""

    return f"{marker} {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}"


def progress_event_example_lines() -> list[str]:
    """Return canonical ORCHX_EVENT examples for prompts and run packets."""

    return [marker_line("ORCHX_EVENT", payload) for payload in PROGRESS_EVENT_EXAMPLES]


def agent_request_example_line() -> str:
    """Return the canonical ORCHX_REQUEST example."""

    return marker_line("ORCHX_REQUEST", AGENT_REQUEST_EXAMPLE)


def progress_example_signature(payload: dict[str, Any]) -> tuple[str, str, str, str, str, str]:
    """Normalize a progress marker into the parser's example signature."""

    return (
        str(payload.get("kind") or ""),
        str(payload.get("phase") or ""),
        str(payload.get("summary") or ""),
        str(payload.get("cmd") or ""),
        str(payload.get("reason") or ""),
        str(payload.get("needs") or ""),
    )


PROMPT_PROGRESS_EXAMPLE_SIGNATURES = {
    progress_example_signature(payload) for payload in PROGRESS_EVENT_EXAMPLES
}
