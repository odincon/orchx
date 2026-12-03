"""Autopilot stop-summary and next-action helpers.

These functions are pure read-model logic.  Keeping them outside the runner
prevents the long-running control loop from accumulating report formatting and
post-mortem heuristics inline.
"""

from __future__ import annotations

from typing import Any


def stop_summary_command_outcomes(waves: list[Any]) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    for wave in waves:
        if not isinstance(wave, dict):
            continue
        for review in wave.get("reviews") or []:
            if not isinstance(review, dict):
                continue
            task_id = str(review.get("task_id") or "")
            progress_gate = review.get("progress_gate") if isinstance(review.get("progress_gate"), dict) else {}
            for command in progress_gate.get("commands") or []:
                if isinstance(command, dict):
                    outcomes.append(
                        {
                            "wave": wave.get("wave"),
                            "task_id": task_id,
                            "source": "worker_progress",
                            "command": command.get("cmd", ""),
                            "statuses": command.get("statuses", []),
                            "last_status": command.get("last_status", ""),
                            "exit": command.get("exit", ""),
                        }
                    )
            for verification in review.get("verification") or []:
                if isinstance(verification, dict):
                    outcomes.append(
                        {
                            "wave": wave.get("wave"),
                            "task_id": task_id,
                            "source": "supervisor_verification",
                            "command": verification.get("command", ""),
                            "exit_code": verification.get("exit_code", ""),
                        }
                    )
    return outcomes[-80:]


def stop_summary_write_attribution(waves: list[Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for wave in waves:
        if not isinstance(wave, dict):
            continue
        delta = wave.get("write_scope_delta") if isinstance(wave.get("write_scope_delta"), dict) else {}
        tasks = delta.get("tasks") if isinstance(delta.get("tasks"), dict) else {}
        for task_id, payload in tasks.items():
            if not isinstance(payload, dict):
                continue
            changes = [item for item in (payload.get("changes") or []) if isinstance(item, dict)]
            if not changes:
                continue
            rows.append(
                {
                    "wave": wave.get("wave"),
                    "task_id": task_id,
                    "changed_count": len(changes),
                    "changes": [
                        {"status": item.get("status", ""), "path": item.get("path", ""), "size": item.get("size", 0)}
                        for item in changes[:12]
                    ],
                }
            )
    return rows[-80:]


def stop_summary_outcome_gates(waves: list[Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    warning_task_ids: list[str] = []
    for wave in waves:
        if not isinstance(wave, dict):
            continue
        for review in wave.get("reviews") or []:
            if not isinstance(review, dict):
                continue
            gate = review.get("outcome_gate") if isinstance(review.get("outcome_gate"), dict) else {}
            if not gate or gate.get("status") == "skipped":
                continue
            task_id = str(review.get("task_id") or gate.get("task_id") or "")
            if gate.get("status") == "warning":
                warning_task_ids.append(task_id)
            rows.append(
                {
                    "wave": wave.get("wave"),
                    "task_id": task_id,
                    "status": gate.get("status", ""),
                    "changed_count": gate.get("changed_count", 0),
                    "artifact_kinds": gate.get("artifact_kinds", {}),
                    "primary_hits": gate.get("primary_hits", []),
                    "findings": [
                        item.get("code", "")
                        for item in (gate.get("findings") or [])
                        if isinstance(item, dict) and item.get("code")
                    ],
                }
            )
    return {
        "task_count": len(rows),
        "warning_count": len(warning_task_ids),
        "warning_task_ids": warning_task_ids[-40:],
        "items": rows[-80:],
    }


def render_stop_summary_markdown(summary: dict[str, Any]) -> str:
    longrun = summary.get("longrun") if isinstance(summary.get("longrun"), dict) else {}
    lines = [
        "# OrchX Autopilot Stop Summary",
        "",
        f"- reason: `{summary.get('reason', '')}`",
        f"- generated_at: `{summary.get('generated_at', '')}`",
        f"- next_action: {summary.get('next_action', '')}",
        "- longrun: git_cadence=`{}` completion_policy=`{}`".format(
            longrun.get("git_cadence", "off"),
            longrun.get("completion_policy", "stop"),
        ),
        f"- tasks: `{summary.get('task_count', 0)}` verified=`{summary.get('verified_count', 0)}`",
        f"- active_workers: `{len(summary.get('active_workers') or [])}`",
        f"- unresolved_interventions: `{len(summary.get('unresolved_interventions') or [])}`",
        f"- unresolved_agent_requests: `{len(summary.get('unresolved_agent_requests') or [])}`",
        "",
        "## Blocked Or Pending",
        "",
    ]
    blocked = summary.get("blocked_or_pending") if isinstance(summary.get("blocked_or_pending"), list) else []
    if not blocked:
        lines.append("- none")
    for item in blocked:
        if isinstance(item, dict):
            lines.append(
                "- `{task}` status=`{status}` verify=`{verify}` reason={reason}".format(
                    task=item.get("task_id", ""),
                    status=item.get("status", ""),
                    verify=item.get("verify_status", ""),
                    reason=item.get("blocked_reason", ""),
                )
            )
    lines.extend(["", "## Command Outcomes", ""])
    commands = summary.get("command_outcomes") if isinstance(summary.get("command_outcomes"), list) else []
    if not commands:
        lines.append("- none")
    for item in commands[-20:]:
        if not isinstance(item, dict):
            continue
        rendered_status = item.get("last_status", "")
        if "exit_code" in item:
            rendered_status = f"exit {item.get('exit_code')}"
        lines.append(
            "- wave `{wave}` task `{task}` {source}: `{command}` {status}".format(
                wave=item.get("wave", ""),
                task=item.get("task_id", ""),
                source=item.get("source", ""),
                command=item.get("command", ""),
                status=rendered_status,
            )
        )
    lines.extend(["", "## Changed File Attribution", ""])
    changes = summary.get("changed_file_attribution") if isinstance(summary.get("changed_file_attribution"), list) else []
    if not changes:
        lines.append("- none")
    for row in changes[-20:]:
        if not isinstance(row, dict):
            continue
        lines.append(
            "- wave `{wave}` task `{task}` changed=`{count}`".format(
                wave=row.get("wave", ""),
                task=row.get("task_id", ""),
                count=row.get("changed_count", 0),
            )
        )
        for item in (row.get("changes") or [])[:6]:
            if isinstance(item, dict):
                lines.append(f"  - `{item.get('status', '')}` {item.get('path', '')}")
    outcome = summary.get("outcome_gate_summary") if isinstance(summary.get("outcome_gate_summary"), dict) else {}
    lines.extend(["", "## Outcome Gate", ""])
    if not outcome:
        lines.append("- unavailable")
    else:
        lines.append(
            "- tasks=`{tasks}` warnings=`{warnings}`".format(
                tasks=outcome.get("task_count", 0),
                warnings=outcome.get("warning_count", 0),
            )
        )
        for item in (outcome.get("items") or [])[-20:]:
            if not isinstance(item, dict):
                continue
            kinds = item.get("artifact_kinds") if isinstance(item.get("artifact_kinds"), dict) else {}
            kind_text = ", ".join(f"{key}={value}" for key, value in sorted(kinds.items())) or "none"
            findings = ", ".join(item.get("findings") or []) or "none"
            lines.append(
                "- wave `{wave}` task `{task}` status=`{status}` changed=`{changed}` kinds=`{kinds}` findings=`{findings}`".format(
                    wave=item.get("wave", ""),
                    task=item.get("task_id", ""),
                    status=item.get("status", ""),
                    changed=item.get("changed_count", 0),
                    kinds=kind_text,
                    findings=findings,
                )
            )
    stage = summary.get("stage_audit_summary") if isinstance(summary.get("stage_audit_summary"), dict) else {}
    lines.extend(
        [
            "",
            "## Stage Audit",
            "",
            "- recommendation: `{}`".format(summary.get("stage_audit_recommendation", "")),
            "- tasks=`{}` verified_with_evidence=`{}` evidence_gaps=`{}` unverified=`{}`".format(
                stage.get("task_count", ""),
                stage.get("verified_with_evidence", ""),
                stage.get("evidence_gap_count", ""),
                stage.get("unverified_count", ""),
            ),
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def stop_next_action(
    reason: str,
    blocked: list[dict[str, Any]],
    dependency_gate: dict[str, Any],
    outcome_gate_summary: dict[str, Any] | None = None,
) -> str:
    outcome_gate_summary = outcome_gate_summary or {}
    if int(outcome_gate_summary.get("warning_count") or 0) > 0:
        return "resolve mission outcome drift before treating verified tasks as product progress"
    if reason == "all_tasks_verified":
        return "stage can advance; checkpoint and archive evidence"
    if reason == "dependencies_not_satisfied" or dependency_gate.get("blocked"):
        return "finish dependency blockers or widen sprint candidate pool before resuming longrun"
    if reason == "budget_exhausted":
        return "resume the same run label with remaining ready tasks after reviewing the report"
    if reason == "max_waves_reached":
        return "increase max_waves only if recent waves show write deltas or verified progress"
    if blocked:
        return "resolve blocked/pending task decisions before starting unrelated work"
    return "inspect latest wave report and stage audit before resuming"
