"""Run packet public contract for worker launchers and mock harnesses."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import as_list, resolve_workspace_path
from orchx.execution.scope_hints import looks_like_test_command
from orchx.planning.task_cards import find_task_payload
from orchx.prompts.contracts import agent_request_example_line, progress_event_example_lines


def build_run_packet(root: Path, config: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Build the compact execution packet handed to a worker.

    The task card remains the audit truth. This packet is the minimal,
    structured contract used by launchers and mock harnesses.
    """

    task = find_task_payload(root, task_id)
    workspace = resolve_workspace_path(root, config, "workspace.target")
    write_scope = as_list(task.get("write_scope"))
    forbidden_scope = as_list(task.get("forbidden_scope"))
    acceptance_tests = sorted(set(as_list(task.get("affected_tests"))))
    if not acceptance_tests:
        acceptance_tests = [
            value for value in as_list(task.get("acceptance")) if looks_like_test_command(str(value))
        ]
    return {
        "version": "orchx.run_packet.v1",
        "task_id": task_id,
        "generated_at": datetime.now(UTC).isoformat(),
        "objective": str(task.get("goal") or task.get("title") or task_id),
        "scope": {
            "mode": "task_write_scope",
            "write_scope": write_scope,
            "forbidden_scope": forbidden_scope,
            "read_scope": as_list(task.get("read_scope")),
        },
        "workspace": str(workspace),
        "branch_policy": str(
            task.get("branch_policy")
            or "use configured OrchX worker branch; do not change unrelated branches"
        ),
        "acceptance_tests": acceptance_tests,
        "evidence_contract": [
            "Record commands run and their result.",
            "Record files changed and stay within write_scope.",
            "If blocked, submit a structured intervention instead of only writing prose in logs.",
            "For cross-module dependencies, emit one-line ORCHX_REQUEST JSON instead of changing another module's internals.",
            "For monitor live view, emit public progress markers as single-line ORCHX_EVENT JSON at analysis, implementation, verification, and completion phases.",
            "Progress markers are part of the evidence contract; keep them concise, public, and evidence-oriented.",
            *[f"Example progress marker: {line}." for line in progress_event_example_lines()],
            f"Example hand-raise marker: {agent_request_example_line()}.",
            "Do not expose hidden model reasoning; progress summaries must be concise, public, and evidence-oriented.",
        ],
        "escalation_policy": str(
            task.get("escalation_policy")
            or "stop and raise an intervention when requirements, permissions, or write_scope are ambiguous"
        ),
    }


__all__ = ["build_run_packet"]
