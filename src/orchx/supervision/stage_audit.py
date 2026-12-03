"""Stage-level audit helpers for OrchX task sets."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any


DONE_STATUSES = {"verified", "merged"}
DONE_VERIFY_STATUSES = {"verified", "pass"}
REVIEW_STATUSES = {"review", "verified", "merged"}
CLOSED_STATUSES = {"superseded"}
CLOSED_VERIFY_STATUSES = {"superseded"}
OPEN_CHANGE_REQUEST_STATUSES = {"open"}
ANSWERED_CHANGE_REQUEST_STATUSES = {"answered"}
OPEN_AGENT_REQUEST_STATUSES = {"open", "routed"}
ANSWERED_AGENT_REQUEST_STATUSES = {"answered"}
TEST_RE = re.compile(
    r"\b(pytest|npm\s+run|npx\s+tsc|pnpm\s+run|yarn|go\s+test|cargo\s+test|ruff|mypy)\b",
    re.I,
)
CONDITIONAL_COMPLEXITY_ADVISORY_RE = re.compile(
    r"(?:warning[s]?\s*[=:]\s*[1-9]\d*.*conditional_complexity|"
    r"conditional_complexity.*warning[s]?\s*[=:]\s*[1-9]\d*|"
    r"conditional_complexity\s*[=:]\s*(?:[1-9]\d*|true|yes))",
    re.I,
)


def build_stage_audit(
    snapshot: dict[str, Any],
    *,
    task_prefixes: list[str] | None = None,
    task_ids: list[str] | None = None,
    label: str = "",
) -> dict[str, Any]:
    """Build a read-only stage audit from the current task snapshot."""

    prefixes = [item for item in (task_prefixes or []) if item]
    explicit_ids = {item for item in (task_ids or []) if item}
    selected = [
        task
        for task in snapshot.get("tasks", [])
        if task_matches(task, prefixes=prefixes, explicit_ids=explicit_ids)
    ]

    status_counts = Counter(str(task.get("status") or "unknown") for task in selected)
    verify_counts = Counter(str(task.get("verify_status") or "unknown") for task in selected)
    evidence_gap_tasks = [
        task_id(task)
        for task in selected
        if str(task.get("status") or "") in REVIEW_STATUSES and not task.get("evidence")
    ]
    open_change_request_tasks = [
        task_id(task)
        for task in selected
        if has_open_change_request(task)
    ]
    open_intervention_tasks = [
        task_id(task)
        for task in selected
        if int(task.get("mailbox_count") or 0) > 0
    ]
    selected_by_id = {task_id(task): task for task in selected}
    selected_task_ids = set(selected_by_id)
    selected_agent_requests = [
        item
        for item in snapshot.get("agent_requests", [])
        if (
            isinstance(item, dict)
            and str(item.get("task_id") or "") in selected_task_ids
            and not is_closed_task_for_agent_requests(selected_by_id[str(item.get("task_id") or "")])
        )
    ]
    open_agent_request_tasks = sorted(
        {
            str(item.get("task_id") or "")
            for item in selected_agent_requests
            if str(item.get("status") or "") in OPEN_AGENT_REQUEST_STATUSES
        }
    )
    answered_agent_request_tasks = sorted(
        {
            str(item.get("task_id") or "")
            for item in selected_agent_requests
            if str(item.get("status") or "") in ANSWERED_AGENT_REQUEST_STATUSES
        }
    )
    closed_tasks = [
        task_id(task)
        for task in selected
        if is_closed_with_evidence(task)
    ]
    unverified_tasks = [
        task_id(task)
        for task in selected
        if not is_verified_with_evidence(task) and not is_closed_with_evidence(task)
    ]
    retry_tasks = [
        {
            "id": task_id(task),
            "attempt": int(task.get("attempt") or 0),
            "attempt_count": len(task.get("attempts") or []),
        }
        for task in selected
        if (
            int(task.get("attempt") or 0) > 1
            or len(task.get("attempts") or []) > 1
            or has_answered_change_request_waiting_for_review(task)
        )
    ]
    conditional_complexity_tasks = [
        task_id(task)
        for task in selected
        if any(has_conditional_complexity_advisory(item) for item in current_attempt_evidence(task))
    ]
    write_hotspots = write_scope_hotspots(selected)
    test_evidence = test_evidence_summary(selected)
    risk_flags = stage_risk_flags(
        selected,
        unverified_tasks=unverified_tasks,
        evidence_gap_tasks=evidence_gap_tasks,
        open_change_request_tasks=open_change_request_tasks,
        open_intervention_tasks=open_intervention_tasks,
        open_agent_request_tasks=open_agent_request_tasks,
        answered_agent_request_tasks=answered_agent_request_tasks,
        retry_tasks=retry_tasks,
        conditional_complexity_tasks=conditional_complexity_tasks,
        write_hotspots=write_hotspots,
    )
    recommendation = recommend_next_path(
        selected,
        risk_flags=risk_flags,
        unverified_tasks=unverified_tasks,
        evidence_gap_tasks=evidence_gap_tasks,
    )

    return {
        "label": label,
        "filters": {
            "task_prefixes": prefixes,
            "task_ids": sorted(explicit_ids),
        },
        "summary": {
            "task_count": len(selected),
            "verified_with_evidence": sum(1 for task in selected if is_verified_with_evidence(task)),
            "closed_with_evidence": len(closed_tasks),
            "status_counts": dict(sorted(status_counts.items())),
            "verify_counts": dict(sorted(verify_counts.items())),
            "evidence_gap_count": len(evidence_gap_tasks),
            "unverified_count": len(unverified_tasks),
            "retry_count": len(retry_tasks),
            "open_change_request_count": len(open_change_request_tasks),
            "open_intervention_count": len(open_intervention_tasks),
            "open_agent_request_count": len(open_agent_request_tasks),
            "answered_agent_request_count": len(answered_agent_request_tasks),
        },
        "risks": {
            "flags": risk_flags,
            "unverified_tasks": unverified_tasks,
            "evidence_gap_tasks": evidence_gap_tasks,
            "open_change_request_tasks": open_change_request_tasks,
            "open_intervention_tasks": open_intervention_tasks,
            "open_agent_request_tasks": open_agent_request_tasks,
            "answered_agent_request_tasks": answered_agent_request_tasks,
            "retry_tasks": retry_tasks,
            "conditional_complexity_tasks": conditional_complexity_tasks,
            "closed_tasks": closed_tasks,
        },
        "hotspots": write_hotspots,
        "test_evidence": test_evidence,
        "recommendation": recommendation,
    }


def task_matches(
    task: dict[str, Any],
    *,
    prefixes: list[str],
    explicit_ids: set[str],
) -> bool:
    task_identifier = task_id(task)
    if explicit_ids and task_identifier in explicit_ids:
        return True
    if prefixes and any(task_identifier.startswith(prefix) for prefix in prefixes):
        return True
    return not explicit_ids and not prefixes


def task_id(task: dict[str, Any]) -> str:
    return str(task.get("id") or task.get("task_id") or "")


def is_verified_with_evidence(task: dict[str, Any]) -> bool:
    return (
        str(task.get("status") or "") in DONE_STATUSES
        and str(task.get("verify_status") or "") in DONE_VERIFY_STATUSES
        and bool(task.get("evidence"))
    )


def is_closed_with_evidence(task: dict[str, Any]) -> bool:
    """Return true for supervisor-closed tasks that should not block a stage.

    A superseded task is not implementation-complete and must not satisfy
    downstream dependencies, but it is a valid terminal stage outcome when the
    supervisor records why it was replaced.
    """

    return (
        str(task.get("status") or "") in CLOSED_STATUSES
        and str(task.get("verify_status") or "") in CLOSED_VERIFY_STATUSES
        and bool(task.get("evidence"))
    )


def is_closed_task_for_agent_requests(task: dict[str, Any]) -> bool:
    """Return true when request/intervention read models should ignore a task.

    The task may still be shown as an unverified stage problem if it lacks
    supersede evidence.  Agent requests, however, are advisory hand-raises tied
    to active work; once the task itself is terminally superseded they should no
    longer pollute current open-risk counts.
    """

    return (
        str(task.get("status") or "") in CLOSED_STATUSES
        or str(task.get("verify_status") or "") in CLOSED_VERIFY_STATUSES
    )


def has_open_change_request(task: dict[str, Any]) -> bool:
    request = task.get("open_change_request")
    if isinstance(request, dict) and str(request.get("status") or "") in OPEN_CHANGE_REQUEST_STATUSES:
        return True
    for request in task.get("change_requests") or []:
        if isinstance(request, dict) and str(request.get("status") or "") in OPEN_CHANGE_REQUEST_STATUSES:
            return True
    return False


def has_answered_change_request_waiting_for_review(task: dict[str, Any]) -> bool:
    """Return true when a CR response still needs review, without counting it as open."""

    if str(task.get("status") or "") in REVIEW_STATUSES:
        return False
    requests = []
    current = task.get("open_change_request")
    if isinstance(current, dict):
        requests.append(current)
    requests.extend(request for request in task.get("change_requests") or [] if isinstance(request, dict))
    return any(str(request.get("status") or "") in ANSWERED_CHANGE_REQUEST_STATUSES for request in requests)


def has_conditional_complexity_advisory(evidence: Any) -> bool:
    return bool(CONDITIONAL_COMPLEXITY_ADVISORY_RE.search(str(evidence)))


def current_attempt_evidence(task: dict[str, Any]) -> list[Any]:
    attempts = task.get("attempts") or []
    if attempts and isinstance(attempts[-1], dict):
        evidence = attempts[-1].get("evidence")
        if evidence:
            return list(evidence) if isinstance(evidence, list) else [evidence]
    evidence = task.get("evidence") or []
    return list(evidence) if isinstance(evidence, list) else [evidence]


def write_scope_hotspots(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counter: Counter[str] = Counter()
    for task in tasks:
        for path in task.get("write_scope") or []:
            path_text = str(path)
            if path_text and not path_text.endswith("/**"):
                counter[path_text] += 1
    return [
        {"path": path, "count": count}
        for path, count in counter.most_common(12)
        if count > 1
    ]


def test_evidence_summary(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    commands: Counter[str] = Counter()
    tasks_with_test_evidence = 0
    for task in tasks:
        text = "\n".join(str(item) for item in (task.get("evidence") or []))
        if TEST_RE.search(text):
            tasks_with_test_evidence += 1
        for item in task.get("affected_tests") or []:
            commands[str(item)] += 1
    return {
        "tasks_with_test_evidence": tasks_with_test_evidence,
        "common_affected_tests": [
            {"command": command, "count": count}
            for command, count in commands.most_common(8)
        ],
    }


def stage_risk_flags(
    tasks: list[dict[str, Any]],
    *,
    unverified_tasks: list[str],
    evidence_gap_tasks: list[str],
    open_change_request_tasks: list[str],
    open_intervention_tasks: list[str],
    open_agent_request_tasks: list[str],
    answered_agent_request_tasks: list[str],
    retry_tasks: list[dict[str, Any]],
    conditional_complexity_tasks: list[str],
    write_hotspots: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    flags: list[dict[str, Any]] = []
    if not tasks:
        flags.append({"severity": "warning", "category": "empty_scope", "message": "No tasks matched the stage audit filters."})
    if unverified_tasks:
        flags.append({"severity": "critical", "category": "unverified_tasks", "message": "Some tasks are not verified with evidence.", "tasks": unverified_tasks})
    if evidence_gap_tasks:
        flags.append({"severity": "critical", "category": "evidence_gap", "message": "Some review/completed tasks have no evidence.", "tasks": evidence_gap_tasks})
    if open_change_request_tasks:
        flags.append({"severity": "warning", "category": "open_change_requests", "message": "Some tasks still have unresolved change requests.", "tasks": open_change_request_tasks})
    if open_intervention_tasks:
        flags.append({"severity": "warning", "category": "open_interventions", "message": "Some tasks still have unresolved supervisor/worker interventions.", "tasks": open_intervention_tasks})
    if open_agent_request_tasks:
        flags.append({"severity": "warning", "category": "open_agent_requests", "message": "Some tasks have unresolved import/export/contract hand-raise requests.", "tasks": open_agent_request_tasks})
    if answered_agent_request_tasks:
        flags.append({"severity": "warning", "category": "answered_agent_requests", "message": "Some provider responses still need consumer/supervisor confirmation.", "tasks": answered_agent_request_tasks})
    if retry_tasks:
        flags.append({"severity": "warning", "category": "retries", "message": "Some tasks required retries; review whether the task cards were ambiguous or implementation was risky.", "tasks": retry_tasks})
    if conditional_complexity_tasks:
        flags.append({"severity": "warning", "category": "conditional_complexity", "message": "Some tasks recorded conditional complexity advisories.", "tasks": conditional_complexity_tasks})
    repeated_hotspots = [item for item in write_hotspots if int(item.get("count") or 0) >= 3]
    if repeated_hotspots:
        flags.append({"severity": "warning", "category": "write_hotspots", "message": "Several tasks touched the same files; consider a consolidation/refactor gate before expanding scope.", "hotspots": repeated_hotspots})
    return flags


def recommend_next_path(
    tasks: list[dict[str, Any]],
    *,
    risk_flags: list[dict[str, Any]],
    unverified_tasks: list[str],
    evidence_gap_tasks: list[str],
) -> dict[str, Any]:
    critical = [flag for flag in risk_flags if flag.get("severity") == "critical"]
    warning_categories = {str(flag.get("category")) for flag in risk_flags if flag.get("severity") == "warning"}
    if not tasks:
        return {
            "path": "define_stage_scope",
            "rationale": ["No tasks matched; define a stage prefix or explicit task set first."],
        }
    if critical or unverified_tasks or evidence_gap_tasks:
        return {
            "path": "stabilize_current_stage",
            "rationale": ["Finish or repair unverified/evidence-gap tasks before starting new work."],
        }
    if {"conditional_complexity", "write_hotspots", "retries"} & warning_categories:
        return {
            "path": "consolidate_before_expansion",
            "rationale": [
                "The stage is verified, but risk signals point to growing matcher/control complexity or repeated hotspot edits.",
                "Prefer a narrow consolidation/refactor gate before broadening feature scope.",
            ],
        }
    return {
        "path": "advance_next_stage",
        "rationale": ["All selected tasks are verified with evidence and no stage-level risk flags were detected."],
    }
