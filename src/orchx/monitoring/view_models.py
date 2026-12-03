"""Compact read models for OrchX monitor surfaces."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from orchx.shared.common import config_get, resolve_workspace_path
from orchx.shared.common import safe_name
from orchx.execution.worker_provider import BUILTIN_PROVIDER_ALIASES, config_bool, materialize_provider, provider_available, provider_public
from orchx.state.models import TaskRecord
from orchx.state import StateRepository, file_mtime_iso, parse_iso_datetime
from orchx.state.statuses import (
    BLOCKED_TASK_STATUSES,
    READY_TASK_STATUSES,
    REVIEW_TASK_STATUSES,
    RUNNING_TASK_STATUSES,
    VERIFIED_TASK_STATUSES,
)
from orchx.execution.worker_stream import build_evidence_snapshot
from orchx.supervision.requirement_alignment import build_requirement_alignment_advisory


READY_STATUSES = READY_TASK_STATUSES
RUNNING_STATUSES = RUNNING_TASK_STATUSES
REVIEW_STATUSES = REVIEW_TASK_STATUSES
BLOCKED_STATUSES = BLOCKED_TASK_STATUSES
VERIFIED_STATUSES = VERIFIED_TASK_STATUSES
ACTIVE_WORKER_STATUSES = RUNNING_STATUSES | {"spawning", "prompt_sent", "prompt_accepted"}
SPRINT_PREFIX_RE = re.compile(r"^(.+?-s\d+)(?:-|$)")
RISK_CLOSED_STATUSES = {"accepted", "cancelled", "closed", "rejected", "resolved", "superseded"}


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def build_board_snapshot(
    repository: StateRepository,
    *,
    autopilot: dict[str, Any] | None = None,
    supervisor: dict[str, Any] | None = None,
    include_historical: bool = False,
) -> dict[str, Any]:
    """Build the LAN board's compact supervisor view.

    The full monitor snapshot can be hundreds of kilobytes because it carries
    debug details and log tails.  The board model keeps only the fields needed
    for a real-time supervisor screen.
    """

    snapshot = repository.snapshot(include_logs=False)
    brief = repository.load_brief()
    typed_tasks = repository.load_tasks(brief)
    tasks_by_id = {task.id: task for task in typed_tasks}
    workspace = resolve_workspace_path(repository.root_dir, repository.config, "workspace.target")

    all_active_workers = sorted(
        [
            compact_worker(repository, worker, tasks_by_id, workspace)
            for worker in snapshot.get("workers", [])
            if worker_is_active(worker)
        ],
        key=worker_recency_key,
        reverse=True,
    )
    focus = build_risk_focus(snapshot, autopilot or {}, all_active_workers, supervisor or {}, typed_tasks)
    visible_tasks, hidden_tasks = split_tasks_by_focus(typed_tasks, focus)

    task_columns = build_task_columns(repository, visible_tasks)
    historical_task_columns = build_task_columns(repository, hidden_tasks) if include_historical else empty_task_columns()
    active_workers = [worker for worker in all_active_workers if worker_in_focus(worker, focus)]

    raw_interventions = [
        compact_intervention(item)
        for item in repository.list_interventions(status="open", limit=20)
    ]
    raw_agent_requests = [
        compact_agent_request(item)
        for item in repository.list_agent_requests(status="", limit=30)
        if (
            str(item.get("status") or "") in {"open", "routed", "answered"}
            and not agent_request_task_is_closed(tasks_by_id, item)
        )
    ]

    raw_change_requests = [
        compact_change_request(task)
        for task in snapshot.get("tasks", [])
        if isinstance(task.get("open_change_request"), dict)
    ]
    raw_alerts = [
        *compact_alerts(snapshot.get("alerts", [])),
        *compact_failure_packet_alerts(repository, typed_tasks),
    ]
    alerts, hidden_alerts = split_risk_items(raw_alerts, focus)
    open_interventions, hidden_interventions = split_risk_items(raw_interventions, focus)
    agent_requests, hidden_agent_requests = split_risk_items(raw_agent_requests, focus)
    change_requests, hidden_change_requests = split_risk_items(raw_change_requests, focus)
    hidden_signal_count = hidden_alerts + hidden_interventions + hidden_agent_requests + hidden_change_requests

    autopilot_compact = compact_autopilot(autopilot or {})
    supervisor_compact = compact_supervisor(supervisor or {})
    board = {
        "generated_at": snapshot.get("generated_at", ""),
        "project": compact_project(snapshot.get("project", {})),
        "summary": compact_summary(
            snapshot.get("summary", {}),
            task_columns,
            active_workers,
            open_interventions,
            agent_requests,
            alerts=alerts,
            change_requests=change_requests,
            total_task_count=len(typed_tasks),
            hidden_task_count=len(hidden_tasks),
        ),
        "autopilot": autopilot_compact,
        "supervisor": supervisor_compact,
        "runtime": compact_runtime(autopilot_compact, supervisor_compact),
        "requirement_alignment_advisory": (
            supervisor_compact.get("requirement_alignment_advisory")
            or build_requirement_alignment_advisory(repository.config)
        ),
        "task_columns": task_columns,
        "historical_task_columns": historical_task_columns,
        "active_workers": active_workers,
        "alerts": alerts,
        "interventions": open_interventions,
        "change_requests": change_requests,
        "agent_requests": agent_requests,
        "risk_scope": {
            **focus,
            "visible_signal_count": len(alerts) + len(open_interventions) + len(agent_requests) + len(change_requests),
            "hidden_signal_count": hidden_signal_count,
            "visible_task_count": len(visible_tasks),
            "hidden_task_count": len(hidden_tasks),
            "hidden": {
                "alerts": hidden_alerts,
                "interventions": hidden_interventions,
                "agent_requests": hidden_agent_requests,
                "change_requests": hidden_change_requests,
                "tasks": len(hidden_tasks),
            },
        },
        "recent_events": compact_recent_events(snapshot.get("events", []), active_workers, focus),
        "recent_logs": compact_logs(repository, snapshot.get("logs", [])),
    }
    board["summary"]["parallel"] = compact_parallel_bottleneck(
        task_columns,
        active_workers,
        autopilot_compact,
        supervisor_compact,
    )
    board["revision"] = board_revision(board)
    return board


def empty_task_columns() -> dict[str, list[dict[str, Any]]]:
    return {key: [] for key in ("ready", "running", "review", "blocked", "verified", "other")}


def compact_project(project: dict[str, Any]) -> dict[str, Any]:
    profile = project.get("profile") if isinstance(project.get("profile"), dict) else {}
    return {
        "name": str(project.get("name") or "OrchX"),
        "workspace_name": str(project.get("workspace_name") or ""),
        "workspace_target": str(project.get("workspace_target") or ""),
        "workspace_root": str(project.get("workspace_root") or ""),
        "profile_id": str(profile.get("id") or ""),
        "profile_name": str(profile.get("name") or ""),
        "active_sprint": profile.get("active_sprint"),
        "monitor_port": project.get("monitor_port"),
    }


def compact_summary(
    summary: dict[str, Any],
    columns: dict[str, list[dict[str, Any]]],
    active_workers: list[dict[str, Any]],
    interventions: list[dict[str, Any]],
    agent_requests: list[dict[str, Any]] | None = None,
    alerts: list[dict[str, Any]] | None = None,
    change_requests: list[dict[str, Any]] | None = None,
    total_task_count: int | None = None,
    hidden_task_count: int = 0,
) -> dict[str, Any]:
    agent_requests = agent_requests or []
    alerts = alerts or []
    change_requests = change_requests or []
    column_counts = {key: len(value) for key, value in columns.items()}
    visible_task_count = sum(column_counts.values())
    visible_pressure = (
        len(alerts)
        + len(interventions)
        + len(change_requests)
        + sum(1 for item in agent_requests if item.get("status") in {"open", "routed"})
    )
    return {
        "healthy": visible_pressure == 0,
        "task_count": visible_task_count,
        "total_task_count": int(total_task_count if total_task_count is not None else summary.get("task_count") or visible_task_count),
        "hidden_task_count": max(0, int(hidden_task_count or 0)),
        "active_workers": len(active_workers),
        "total_workers": int(summary.get("total_workers") or len(active_workers)),
        "alert_count": len(alerts),
        "open_intervention_count": len(interventions),
        "open_change_request_count": len(change_requests),
        "open_agent_request_count": sum(1 for item in agent_requests if item.get("status") in {"open", "routed"}),
        "answered_agent_request_count": sum(1 for item in agent_requests if item.get("status") == "answered"),
        "columns": column_counts,
        "status_counts": {
            "ready": column_counts.get("ready", 0),
            "in_progress": column_counts.get("running", 0),
            "running": column_counts.get("running", 0),
            "review": column_counts.get("review", 0),
            "blocked": column_counts.get("blocked", 0),
            "verified": column_counts.get("verified", 0),
            "other": column_counts.get("other", 0),
        },
        "verify_counts": summary.get("verify_counts", {}),
    }


def compact_parallel_bottleneck(
    columns: dict[str, list[dict[str, Any]]],
    active_workers: list[dict[str, Any]],
    autopilot: dict[str, Any],
    supervisor: dict[str, Any],
) -> dict[str, Any]:
    cli = autopilot.get("cli_run") if isinstance(autopilot.get("cli_run"), dict) else {}
    wave = autopilot.get("latest_wave") if isinstance(autopilot.get("latest_wave"), dict) else {}
    requested_parallel = int_or_zero(
        (supervisor.get("policy") or {}).get("parallel")
        if isinstance(supervisor.get("policy"), dict)
        else None
    ) or int_or_zero(cli.get("parallel")) or 1
    ready_count = len(columns.get("ready") or [])
    running_count = max(len(active_workers), len(columns.get("running") or []))
    dependency_blocked_count = int_or_zero(wave.get("dependency_blocked_count"))
    conflict_blocked_count = int_or_zero(wave.get("conflict_blocked_count"))
    preflight_blocked_count = int_or_zero(wave.get("preflight_blocked_count"))
    effective_parallel = int_or_zero(wave.get("effective_parallel")) or requested_parallel
    review_held_count = len(columns.get("review") or [])
    capacity_unused = max(0, requested_parallel - running_count)
    cli_status = str(cli.get("raw_status") or cli.get("status") or "")
    supervisor_status = str(supervisor.get("raw_status") or supervisor.get("status") or "")
    run_active = (
        cli_status in {"starting", "running"} and not str(cli.get("stale_reason") or "")
    ) or (
        supervisor_status in {"starting", "running"} and not str(supervisor.get("stale_reason") or "")
    )
    reason = ""
    if not run_active:
        reason = "run_not_active"
    elif running_count >= effective_parallel:
        reason = "parallel_full"
    elif wave.get("unused_capacity_reason"):
        reason = str(wave.get("unused_capacity_reason") or "")
    elif preflight_blocked_count:
        reason = "preflight_blocked"
    elif conflict_blocked_count:
        reason = "conflict_scope_blocked"
    elif dependency_blocked_count and ready_count + running_count < requested_parallel:
        reason = "dependencies_not_satisfied"
    elif ready_count == 0:
        reason = "no_ready_tasks"
    elif capacity_unused:
        reason = "awaiting_next_wave_or_worker_start"
    return {
        "parallel": requested_parallel,
        "requested_parallel": requested_parallel,
        "effective_parallel": effective_parallel,
        "ready_count": ready_count,
        "running_count": running_count,
        "review_held_count": review_held_count,
        "dependency_blocked_count": dependency_blocked_count,
        "conflict_blocked_count": conflict_blocked_count,
        "preflight_blocked_count": preflight_blocked_count,
        "capacity_unused": capacity_unused,
        "parallel_capacity_unused_reason": reason,
        "unused_capacity_reason": reason,
        "dispatch_status": str(wave.get("dispatch_status") or ""),
        "dispatch_reason": str(wave.get("dispatch_reason") or ""),
        "planning_only_count": int_or_zero(wave.get("planning_only_count")),
    }


def int_or_zero(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def task_prefix(task_id: str) -> str:
    match = SPRINT_PREFIX_RE.match(str(task_id or ""))
    return match.group(1) if match else str(task_id or "")


def build_task_columns(repository: StateRepository, tasks: list[TaskRecord]) -> dict[str, list[dict[str, Any]]]:
    columns = {
        "ready": [],
        "running": [],
        "review": [],
        "blocked": [],
        "verified": [],
        "other": [],
    }
    for task in tasks:
        columns[column_for_task(task)].append(compact_task(repository, task))
    for column in columns.values():
        column.sort(key=task_recency_key, reverse=True)
    return columns


def build_risk_focus(
    snapshot: dict[str, Any],
    autopilot: dict[str, Any],
    active_workers: list[dict[str, Any]] | None = None,
    supervisor: dict[str, Any] | None = None,
    tasks: list[TaskRecord] | None = None,
) -> dict[str, Any]:
    """Return the current run focus used to keep stale risks out of the main lane."""

    tasks = tasks or []
    supervisor = supervisor or {}
    task_ids: set[str] = set()
    supervisor_task_ids = set(string_list(supervisor.get("task_ids")))
    if supervisor_task_ids:
        prefixes = {task_prefix(task_id) for task_id in supervisor_task_ids if task_prefix(task_id)}
        return {
            "enabled": True,
            "mode": "current-supervisor",
            "sprint": sprint_from_values(supervisor.get("sprint"), supervisor_task_ids, prefixes),
            "task_ids": sorted(supervisor_task_ids),
            "prefixes": sorted(prefixes),
        }

    for key in ("task_ids", "modules"):
        task_ids.update(string_list(autopilot.get(key)))
    cli_run = autopilot.get("cli_run") if isinstance(autopilot.get("cli_run"), dict) else {}
    for key in ("task_ids", "modules"):
        task_ids.update(string_list(cli_run.get(key)))
    explicit_prefixes = set(string_list(autopilot.get("task_prefixes"))) | set(string_list(cli_run.get("task_prefixes")))
    prefixes = {task_prefix(task_id) for task_id in task_ids if task_prefix(task_id)}
    prefixes.update(prefix for prefix in explicit_prefixes if prefix)
    sprint = str(autopilot.get("sprint") or cli_run.get("sprint") or "").strip()
    if task_ids or prefixes:
        return {
            "enabled": True,
            "mode": "current-run",
            "sprint": sprint or sprint_from_values("", task_ids, prefixes),
            "task_ids": sorted(task_ids),
            "prefixes": sorted(prefixes),
        }

    project = snapshot.get("project") if isinstance(snapshot.get("project"), dict) else {}
    profile = project.get("profile") if isinstance(project.get("profile"), dict) else {}
    active_sprint = str(profile.get("active_sprint") or "").strip()
    active_prefixes = prefixes_for_sprint(tasks, active_sprint)
    if active_sprint and active_prefixes:
        return {
            "enabled": True,
            "mode": "active-sprint",
            "sprint": active_sprint,
            "task_ids": [],
            "prefixes": active_prefixes,
        }

    fallback = latest_open_sprint_focus(snapshot.get("tasks", []))
    if fallback:
        return fallback
    return {
        "enabled": False,
        "mode": "all",
        "sprint": active_sprint,
        "task_ids": [],
        "prefixes": [],
    }


def string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item or "").strip()]


def sprint_from_values(value: Any, task_ids: set[str] | list[str], prefixes: set[str] | list[str]) -> str:
    explicit = str(value or "").strip()
    if explicit:
        return explicit
    for candidate in list(prefixes) + [task_prefix(task_id) for task_id in task_ids]:
        number = sprint_number_from_prefix(candidate)
        if number is not None:
            return str(number)
    return ""


def prefixes_for_sprint(tasks: list[TaskRecord], sprint: str) -> list[str]:
    try:
        sprint_number = int(str(sprint or "").strip())
    except ValueError:
        return []
    prefixes = {
        task_prefix(task.id)
        for task in tasks
        if sprint_number_from_prefix(task_prefix(task.id)) == sprint_number
    }
    return sorted(prefix for prefix in prefixes if prefix)


def split_tasks_by_focus(tasks: list[TaskRecord], focus: dict[str, Any]) -> tuple[list[TaskRecord], list[TaskRecord]]:
    if not focus.get("enabled"):
        return list(tasks), []
    visible: list[TaskRecord] = []
    hidden: list[TaskRecord] = []
    for task in tasks:
        if task_id_in_focus(task.id, focus):
            visible.append(task)
        else:
            hidden.append(task)
    return visible, hidden


def latest_open_sprint_focus(tasks: Any) -> dict[str, Any] | None:
    """Focus idle boards on the newest unfinished sprint-like task prefix."""

    if not isinstance(tasks, list):
        return None
    rows: list[tuple[int, str, str]] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        task_id = str(task.get("id") or "").strip()
        prefix = task_prefix(task_id)
        sprint_number = sprint_number_from_prefix(prefix)
        if not task_id or not prefix or sprint_number is None:
            continue
        status = str(task.get("status") or "").strip().lower()
        verify_status = str(task.get("verify_status") or "").strip().lower()
        if status in {"verified", "merged", "superseded"} or verify_status == "superseded":
            continue
        rows.append((sprint_number, prefix, task_id))
    if not rows:
        return None
    latest_sprint = max(number for number, _, _ in rows)
    task_ids = sorted(task_id for number, _, task_id in rows if number == latest_sprint)
    prefixes = sorted({prefix for number, prefix, _ in rows if number == latest_sprint})
    return {
        "enabled": True,
        "mode": "latest-open-sprint",
        "sprint": str(latest_sprint),
        "task_ids": task_ids,
        "prefixes": prefixes,
    }


def sprint_number_from_prefix(prefix: str) -> int | None:
    match = re.search(r"-s(\d+)$", str(prefix or ""))
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def risk_item_in_focus(item: dict[str, Any], focus: dict[str, Any]) -> bool:
    if not focus.get("enabled"):
        return True
    task_id = str(item.get("task_id") or "").strip()
    if not task_id:
        return True
    return task_id_in_focus(task_id, focus)


def task_id_in_focus(task_id: str, focus: dict[str, Any]) -> bool:
    if not focus.get("enabled"):
        return True
    text = str(task_id or "").strip()
    if not text:
        return False
    if text in set(focus.get("task_ids") or []):
        return True
    return any(text.startswith(str(prefix)) for prefix in focus.get("prefixes") or [])


def worker_in_focus(worker: dict[str, Any], focus: dict[str, Any]) -> bool:
    if not focus.get("enabled"):
        return True
    task_id = str(worker.get("task_id") or "").strip()
    if not task_id:
        return True
    return task_id_in_focus(task_id, focus)


def risk_item_is_closed(item: dict[str, Any]) -> bool:
    status = str(item.get("status") or "").strip().lower()
    return bool(status and status in RISK_CLOSED_STATUSES)


def split_risk_items(items: list[dict[str, Any]], focus: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    visible: list[dict[str, Any]] = []
    hidden = 0
    for item in items:
        if risk_item_is_closed(item) or not risk_item_in_focus(item, focus):
            hidden += 1
            continue
        visible.append(item)
    return visible, hidden


def agent_request_task_is_closed(tasks_by_id: dict[str, TaskRecord], request: dict[str, Any]) -> bool:
    task = tasks_by_id.get(str(request.get("task_id") or ""))
    if task is None:
        return False
    return task.status == "superseded" or task.verify_status == "superseded"


def compact_autopilot(autopilot: dict[str, Any]) -> dict[str, Any]:
    policy = autopilot.get("policy") if isinstance(autopilot.get("policy"), dict) else {}
    cli_run = autopilot.get("cli_run") if isinstance(autopilot.get("cli_run"), dict) else {}
    latest_wave = latest_autopilot_wave(cli_run)
    cli_status = str(cli_run.get("status") or "")
    cli_pid_running = bool(cli_run.get("pid_running"))
    cli_running = cli_pid_running and cli_status in {"starting", "running"}
    cli_stale_reason = "pid_not_running" if cli_status in {"starting", "running"} and not cli_pid_running else ""
    cli_effective_status = "stale" if cli_stale_reason else cli_status
    return {
        "running": bool(autopilot.get("running")) or cli_running,
        "last_tick": str(autopilot.get("last_tick") or cli_run.get("updated_at") or ""),
        "last_error": str(autopilot.get("last_error") or ""),
        "enabled": bool(policy.get("enabled", autopilot.get("running", False))),
        "interval_seconds": policy.get("interval_seconds"),
        "longrun": cli_run.get("longrun") if isinstance(cli_run.get("longrun"), dict) else {},
        "cli_run": {
            "run_id": str(cli_run.get("run_id") or ""),
            "status": cli_effective_status,
            "raw_status": cli_status,
            "pid_running": cli_pid_running,
            "stale_reason": cli_stale_reason,
            "sprint": str(cli_run.get("sprint") or ""),
            "task_ids": string_list(cli_run.get("task_ids")),
            "modules": string_list(cli_run.get("modules")),
            "task_prefixes": string_list(cli_run.get("task_prefixes")),
            "started_at": str(cli_run.get("started_at") or ""),
            "updated_at": str(cli_run.get("updated_at") or ""),
            "stop_reason": str(cli_run.get("stop_reason") or ""),
            "longrun": cli_run.get("longrun") if isinstance(cli_run.get("longrun"), dict) else {},
            "parallel": cli_run.get("parallel"),
        },
        "latest_wave": compact_autopilot_wave(latest_wave),
    }


def latest_autopilot_wave(cli_run: dict[str, Any]) -> dict[str, Any]:
    waves = cli_run.get("waves") if isinstance(cli_run.get("waves"), list) else []
    for item in reversed(waves):
        if isinstance(item, dict):
            return item
    return {}


def compact_autopilot_wave(wave: dict[str, Any]) -> dict[str, Any]:
    dependency_gate = wave.get("dependency_gate") if isinstance(wave.get("dependency_gate"), dict) else {}
    dispatch = wave.get("dispatch") if isinstance(wave.get("dispatch"), dict) else {}
    wave_plan = dispatch.get("wave_plan") if isinstance(dispatch.get("wave_plan"), dict) else {}
    deferred = wave_plan.get("deferred") if isinstance(wave_plan.get("deferred"), list) else []
    if not deferred:
        raw_deferred = dispatch.get("deferred_task_ids") if isinstance(dispatch.get("deferred_task_ids"), list) else []
        deferred = [
            item if isinstance(item, dict) else {"task_id": str(item), "reason": "deferred"}
            for item in raw_deferred
        ]
    preflight_blocked = dispatch.get("preflight_blocked_task_ids")
    if not isinstance(preflight_blocked, list):
        preflight = dispatch.get("preflight") if isinstance(dispatch.get("preflight"), dict) else {}
        preflight_blocked = preflight.get("blocked_task_ids") if isinstance(preflight.get("blocked_task_ids"), list) else []
    conflict_blocked = [
        item
        for item in deferred
        if isinstance(item, dict) and "conflict" in str(item.get("reason") or "")
    ]
    if not conflict_blocked:
        # Older dispatch payloads stored deferred items as task ids only.  Keep
        # the field stable and let newer lane plans provide exact reasons.
        conflict_blocked = []
    return {
        "wave": wave.get("wave"),
        "ready_count": len(dependency_gate.get("ready_task_ids") or []),
        "dependency_blocked_count": int_or_zero(dependency_gate.get("blocked_count")),
        "planning_only_count": int_or_zero(dependency_gate.get("planning_only_count")),
        "preflight_blocked_count": len(preflight_blocked),
        "conflict_blocked_count": len(conflict_blocked),
        "requested_parallel": int_or_zero(wave_plan.get("parallel") or dispatch.get("parallel")),
        "effective_parallel": int_or_zero(wave_plan.get("effective_parallel")),
        "deferred_reasons": count_deferred_reasons(deferred),
        "unused_capacity_reason": str(wave_plan.get("unused_capacity_reason") or ""),
        "dispatch_status": str(dispatch.get("status") or ""),
        "dispatch_reason": str(dispatch.get("reason") or ""),
    }


def count_deferred_reasons(items: list[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        reason = str(item.get("reason") or "unknown")
        counts[reason] = counts.get(reason, 0) + 1
    return counts


def compact_supervisor(supervisor: dict[str, Any]) -> dict[str, Any]:
    policy = supervisor.get("policy") if isinstance(supervisor.get("policy"), dict) else {}
    digest = supervisor.get("evidence_digest") if isinstance(supervisor.get("evidence_digest"), dict) else {}
    digest_summary = digest.get("summary") if isinstance(digest.get("summary"), dict) else {}
    checkpoint = supervisor.get("checkpoint") if isinstance(supervisor.get("checkpoint"), dict) else {}
    backup = supervisor.get("backup") if isinstance(supervisor.get("backup"), dict) else {}
    raw_status = str(supervisor.get("status") or "none")
    pid_running = bool(supervisor.get("pid_running"))
    stale_reason = "pid_not_running" if raw_status in {"starting", "running"} and not pid_running else ""
    advisory = (
        supervisor.get("requirement_alignment_advisory")
        if isinstance(supervisor.get("requirement_alignment_advisory"), dict)
        else {}
    )
    return {
        "running": bool(supervisor.get("running")),
        "status": "stale" if stale_reason else raw_status,
        "raw_status": raw_status,
        "pid_running": pid_running,
        "stale_reason": stale_reason,
        "phase": str(supervisor.get("phase") or ""),
        "run_id": str(supervisor.get("run_id") or ""),
        "started_at": str(supervisor.get("started_at") or ""),
        "updated_at": str(supervisor.get("updated_at") or ""),
        "stop_reason": str(supervisor.get("stop_reason") or ""),
        "report_path": str(supervisor.get("report_path") or ""),
        "longrun": supervisor.get("longrun") if isinstance(supervisor.get("longrun"), dict) else {},
        "requirement_alignment_advisory": advisory,
        "policy": {
            "name": str(policy.get("name") or ""),
            "parallel": policy.get("parallel"),
            "stop_on": str(policy.get("stop_on") or ""),
            "main_worktree_verification": bool(policy.get("main_worktree_verification")),
            "auto_checkpoint": bool(policy.get("auto_checkpoint")),
            "auto_backup": bool(policy.get("auto_backup")),
        },
        "evidence": {
            "task_count": int(digest_summary.get("task_count") or 0),
            "artifact_count": int(digest_summary.get("artifact_count") or 0),
            "screenshot_count": int(digest_summary.get("screenshot_count") or 0),
            "report_count": int(digest_summary.get("report_count") or 0),
            "changed_path_count": int(digest_summary.get("changed_path_count") or 0),
        },
        "checkpoint": {
            "status": str(checkpoint.get("status") or ""),
            "reason": str(checkpoint.get("reason") or ""),
        },
        "backup": {
            "status": str(backup.get("status") or ""),
            "path": str(backup.get("path") or ""),
        },
    }


def compact_runtime(autopilot: dict[str, Any], supervisor: dict[str, Any]) -> dict[str, Any]:
    """Summarize the active long-run clock for the board header."""

    supervisor_runningish = supervisor.get("running") or supervisor.get("raw_status") in {"starting", "running"}
    cli = autopilot.get("cli_run") if isinstance(autopilot.get("cli_run"), dict) else {}
    autopilot_runningish = autopilot.get("running") or cli.get("raw_status") in {"starting", "running"}
    if supervisor.get("run_id") and (supervisor_runningish or not cli.get("run_id")):
        started_at = str(supervisor.get("started_at") or "")
        updated_at = str(supervisor.get("updated_at") or "")
        return {
            "mode": "supervisor",
            "run_id": str(supervisor.get("run_id") or ""),
            "started_at": started_at,
            "updated_at": updated_at,
            "elapsed_seconds": elapsed_seconds(started_at),
            "running": bool(supervisor.get("running")),
            "stale_reason": str(supervisor.get("stale_reason") or ""),
        }
    if cli.get("run_id"):
        started_at = str(cli.get("started_at") or "")
        updated_at = str(cli.get("updated_at") or "")
        return {
            "mode": "autopilot" if autopilot_runningish else "last-autopilot",
            "run_id": str(cli.get("run_id") or ""),
            "started_at": started_at,
            "updated_at": updated_at,
            "elapsed_seconds": elapsed_seconds(started_at),
            "running": bool(autopilot.get("running")),
            "stale_reason": str(cli.get("stale_reason") or ""),
        }
    return {"mode": "idle", "run_id": "", "started_at": "", "updated_at": "", "elapsed_seconds": 0, "running": False, "stale_reason": ""}


def elapsed_seconds(started_at: str) -> int:
    started = parse_iso_datetime(started_at)
    if not started:
        return 0
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    return max(0, int((datetime.now(tz=UTC) - started).total_seconds()))


def compact_task(repository: StateRepository, task: TaskRecord) -> dict[str, Any]:
    latest_write = task_write_scope_change_at(repository, task)
    patch_shape = task_patch_shape_summary(repository, task)
    raw = repository.get_task(task.id) or {}
    latest_failure_packet = (
        raw.get("latest_failure_packet")
        if isinstance(raw.get("latest_failure_packet"), dict)
        else {}
    )
    return {
        "id": task.id,
        "title": task.title,
        "owner": task.owner,
        "status": task.status,
        "verify_status": task.verify_status,
        "priority": task.priority,
        "updated_at": task.updated_at,
        "heartbeat_at": task.heartbeat_at,
        "blocked_reason": task.blocked_reason or "",
        "conflict_scope": list(task.conflict_scope),
        "pending_scope_expansion_count": task.pending_scope_expansion_count,
        "latest_failure_packet": compact_failure_packet(latest_failure_packet),
        "failure_packet_count": len([item for item in raw.get("failure_packets") or [] if isinstance(item, dict)]),
        "mailbox_count": task.mailbox_count,
        "open_change_request": task.open_change_request,
        "evidence_count": len(task.evidence),
        "latest_evidence": [compact_evidence_item(item) for item in task.evidence[-2:]],
        "patch_shape": patch_shape,
        "last_write_scope_change_at": latest_write.isoformat() if latest_write else "",
    }


def compact_failure_packet(packet: dict[str, Any]) -> dict[str, Any]:
    if not packet:
        return {}
    return {
        "attempt": packet.get("attempt"),
        "failure_class": str(packet.get("failure_class") or ""),
        "reason": str(packet.get("reason") or ""),
        "recoverable": bool(packet.get("recoverable", True)),
        "recovery_action": packet.get("recovery_action") if isinstance(packet.get("recovery_action"), dict) else {},
        "path": str(packet.get("path") or ""),
        "created_at": str(packet.get("created_at") or packet.get("recorded_at") or ""),
    }


def task_patch_shape_summary(repository: StateRepository, task: TaskRecord) -> dict[str, Any]:
    try:
        attempt = max(1, int(task.attempt or 1))
    except (TypeError, ValueError):
        attempt = 1
    path = repository.root_dir / "state" / "runs" / safe_name(task.id) / str(attempt) / "patch_shape_report.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "missing", "critical_count": 0, "warning_count": 0, "top_findings": []}
    if not isinstance(payload, dict):
        return {"status": "invalid", "critical_count": 0, "warning_count": 0, "top_findings": []}
    findings = payload.get("findings") if isinstance(payload.get("findings"), list) else []
    return {
        "status": str(payload.get("status") or ""),
        "critical_count": int(payload.get("critical_count") or 0),
        "warning_count": int(payload.get("warning_count") or 0),
        "top_findings": findings[:3],
    }


def compact_evidence_item(item: Any) -> str:
    """Return a React-safe one-line evidence preview."""

    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        parts: list[str] = []
        for key in ("kind", "status", "summary", "message", "path", "blocked_reason", "blocked_reason_before"):
            value = item.get(key)
            if value is None or value == "":
                continue
            text = str(value)
            if len(text) > 220:
                text = text[:217] + "..."
            parts.append(f"{key}={text}")
        artifact_refs = item.get("artifact_refs")
        if isinstance(artifact_refs, list) and artifact_refs:
            refs = ", ".join(str(value) for value in artifact_refs[:3])
            parts.append(f"artifacts={refs}")
        if parts:
            return " | ".join(parts)
    try:
        text = json.dumps(item, ensure_ascii=False, sort_keys=True)
    except TypeError:
        text = str(item)
    return text if len(text) <= 500 else text[:497] + "..."


def compact_worker(
    repository: StateRepository,
    worker: dict[str, Any],
    tasks_by_id: dict[str, TaskRecord],
    workspace: Any,
) -> dict[str, Any]:
    task_id = str(worker.get("task_id") or "")
    task = tasks_by_id.get(task_id)
    worker_id = safe_name(str(worker.get("name") or ""))
    log_name = f"{worker_id}.log" if worker_id else ""
    live = compact_worker_live_summary(repository, worker, worker_id, task)
    task_write = task_write_scope_change_at(repository, task) if task else None
    return {
        "name": worker_id,
        "worker_id": worker_id,
        "role": str(worker.get("role") or ""),
        "status": str(worker.get("status") or ""),
        "task_id": task_id,
        "log_name": log_name,
        "stream_available": bool(worker_id),
        "verify_status": str(worker.get("verify_status") or ""),
        "heartbeat_at": str(worker.get("heartbeat_at") or ""),
        "updated_at": str(worker.get("updated_at") or ""),
        "worker_host": str(worker.get("worker_host") or ""),
        "branch": str(worker.get("branch") or ""),
        "provider_id": str(worker.get("provider_id") or ""),
        "adapter": str(worker.get("adapter") or ""),
        "model": str(worker.get("model") or ""),
        "local_provider": str(worker.get("local_provider") or ""),
        "provider_role": str(worker.get("provider_role") or ""),
        "command": str(worker.get("command") or ""),
        "boundary_grade": str(worker.get("boundary_grade") or ""),
        "jail_enabled": str(worker.get("jail_enabled") or ""),
        "run_receipt": str(worker.get("run_receipt") or ""),
        "artifact_manifest": str(worker.get("artifact_manifest") or ""),
        "mailbox_count": int(worker.get("mailbox_count") or 0),
        "task_title": task.title if task else "",
        "latest_evidence": [compact_evidence_item(item) for item in task.evidence[-2:]] if task else [],
        "latest_progress": live["latest_progress"],
        "latest_log_line": live["latest_log_line"],
        "log_updated_at": live["log_updated_at"],
        "diagnostic_logs_only": bool(live.get("diagnostic_logs_only")),
        "write_scope_artifacts": compact_write_scope_artifacts(task, workspace) if task else [],
        "last_write_scope_change_at": task_write.isoformat() if task_write else "",
    }


def build_provider_catalog(repository: StateRepository) -> dict[str, Any]:
    """Return monitor-safe provider summaries."""

    configured = repository.config.get("worker", {}).get("providers", {})
    provider_ids = ["codex", *BUILTIN_PROVIDER_ALIASES.keys()]
    if isinstance(configured, dict):
        provider_ids.extend(str(key) for key in configured.keys())
    unique_ids: list[str] = []
    for provider_id in provider_ids:
        if provider_id and provider_id not in unique_ids:
            unique_ids.append(provider_id)

    providers: list[dict[str, Any]] = []
    for provider_id in unique_ids:
        try:
            provider = materialize_provider(repository.config, provider_id, {})
            public = provider_public(provider)
            public["available"] = provider_available(provider)
            public["last_preflight"] = latest_provider_preflight(repository, provider_id)
        except (TypeError, ValueError) as exc:
            public = {
                "provider_id": provider_id,
                "adapter": "",
                "model": "",
                "oss": False,
                "local_provider": "",
                "role": "",
                "available": {
                    "available": False,
                    "classification": "provider_config_invalid",
                    "detail": f"{exc.__class__.__name__}: {exc}",
                },
                "last_preflight": {},
            }
        providers.append(public)
    return {
        "generated_at": now_iso(),
        "worker": {
            "default_provider": str(config_get(repository.config, "worker.default_provider", "") or ""),
            "router": {
                "enabled": config_bool(config_get(repository.config, "worker.router.enabled", False), default=False),
                "implementation_provider": str(config_get(repository.config, "worker.router.implementation_provider", "") or ""),
                "high_risk_provider": str(config_get(repository.config, "worker.router.high_risk_provider", "") or ""),
                "review_provider": str(config_get(repository.config, "worker.router.review_provider", "") or ""),
                "concurrent_provider": str(config_get(repository.config, "worker.router.concurrent_provider", "") or ""),
            },
        },
        "local_models": {
            "enabled": config_bool(config_get(repository.config, "worker.local_models.enabled", False), default=False),
        },
        "trace": {
            "record_raw_events": config_bool(config_get(repository.config, "trace.record_raw_events", True), default=True),
            "allow_hidden_payload_preview": config_bool(config_get(repository.config, "trace.allow_hidden_payload_preview", False), default=False),
            "hidden_thinking": str(config_get(repository.config, "trace.hidden_thinking", "redact") or "redact"),
        },
        "providers": providers,
    }


def latest_provider_preflight(repository: StateRepository, provider_id: str) -> dict[str, Any]:
    root = repository.state_dir / "preflight"
    if not root.exists():
        return {}
    candidates = sorted(root.glob(f"*{safe_name(provider_id)}*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        return {}
    try:
        payload = json.loads(candidates[0].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "error", "path": str(candidates[0])}
    decision = payload.get("decision") if isinstance(payload, dict) and isinstance(payload.get("decision"), dict) else {}
    return {
        "path": str(candidates[0]),
        "status": str(decision.get("status") or ""),
        "reason": str(decision.get("reason") or ""),
    }


def build_worker_audit_snapshot(repository: StateRepository) -> dict[str, Any]:
    """Aggregate worker run evidence for the audit route."""

    snapshot = repository.snapshot(include_logs=False)
    brief = repository.load_brief()
    tasks = repository.load_tasks(brief)
    tasks_by_id = {task.id: task for task in tasks}
    workspace = resolve_workspace_path(repository.root_dir, repository.config, "workspace.target")
    rows: list[dict[str, Any]] = []
    for worker in snapshot.get("workers", []):
        if not isinstance(worker, dict):
            continue
        task_id = str(worker.get("task_id") or "")
        task = tasks_by_id.get(task_id)
        compact = compact_worker(repository, worker, tasks_by_id, workspace)
        evidence = build_evidence_snapshot(repository, task) if task else {}
        blockers = worker_audit_blockers(task, evidence)
        context = context_request_summary(repository, task) if task else {"count": 0, "denied_count": 0, "latest": {}}
        rows.append(
            {
                **compact,
                "task_status": task.status if task else str(worker.get("status") or ""),
                "task_verify_status": task.verify_status if task else str(worker.get("verify_status") or ""),
                "supervisor_accepted": bool(task and task.status in VERIFIED_STATUSES and task.verify_status in VERIFIED_STATUSES),
                "blocked_reason": task.blocked_reason if task else "",
                "receipt_status": receipt_status_summary(evidence),
                "blockers": blockers,
                "context_requests": context,
                "evidence": evidence,
            }
        )
    rows.sort(key=lambda item: str(item.get("updated_at") or item.get("heartbeat_at") or ""), reverse=True)
    return {
        "generated_at": now_iso(),
        "workers": rows,
        "summary": {
            "total": len(rows),
            "blocked": sum(1 for item in rows if item.get("blockers")),
            "advisory": sum(1 for item in rows if item.get("provider_role") == "advisory" or item.get("receipt_status", {}).get("provider_role") == "advisory"),
            "critical_patch_shape": sum(
                1 for item in rows if int(item.get("evidence", {}).get("patch_shape_report", {}).get("critical_count") or 0) > 0
            ),
        },
    }


def receipt_status_summary(evidence: dict[str, Any]) -> dict[str, Any]:
    run_receipt = evidence.get("run_receipt") if isinstance(evidence.get("run_receipt"), dict) else {}
    sync_receipt = evidence.get("sync_back_receipt") if isinstance(evidence.get("sync_back_receipt"), dict) else {}
    artifact_manifest = evidence.get("artifact_manifest") if isinstance(evidence.get("artifact_manifest"), dict) else {}
    patch_shape = evidence.get("patch_shape_report") if isinstance(evidence.get("patch_shape_report"), dict) else {}
    return {
        "run_receipt": str(run_receipt.get("status") or "missing"),
        "sync_back": str(sync_receipt.get("status") or "missing"),
        "artifact_manifest": str(artifact_manifest.get("status") or "missing"),
        "patch_shape": str(patch_shape.get("status") or "missing"),
        "provider_id": str(run_receipt.get("provider_id") or ""),
        "adapter": str(run_receipt.get("adapter") or ""),
        "model": str(run_receipt.get("model") or ""),
        "local_provider": str(run_receipt.get("local_provider") or ""),
        "provider_role": str(run_receipt.get("provider_role") or ""),
        "boundary_grade": str(run_receipt.get("boundary_grade") or ""),
        "can_sync_back": run_receipt.get("can_sync_back"),
    }


def worker_audit_blockers(task: TaskRecord | None, evidence: dict[str, Any]) -> list[dict[str, str]]:
    blockers: list[dict[str, str]] = []
    if task and task.blocked_reason:
        blockers.append({"kind": "task_blocked", "reason": task.blocked_reason})
    for key in ("run_receipt", "sync_back_receipt", "artifact_manifest"):
        item = evidence.get(key) if isinstance(evidence.get(key), dict) else {}
        status = str(item.get("status") or "")
        reason = str(item.get("blocked_reason") or "")
        if status in {"blocked", "failed", "error"} or reason:
            blockers.append({"kind": key, "reason": reason or status})
    patch_shape = evidence.get("patch_shape_report") if isinstance(evidence.get("patch_shape_report"), dict) else {}
    if int(patch_shape.get("critical_count") or 0) > 0:
        blockers.append({"kind": "patch_shape", "reason": f"critical={patch_shape.get('critical_count')}"})
    return blockers


def context_request_summary(repository: StateRepository, task: TaskRecord) -> dict[str, Any]:
    try:
        attempt = max(1, int(task.attempt or 1))
    except (TypeError, ValueError):
        attempt = 1
    root = repository.state_dir / "context-requests" / safe_name(task.id) / str(attempt)
    if not root.exists():
        return {"count": 0, "denied_count": 0, "latest": {}}
    rows: list[dict[str, Any]] = []
    for path in sorted(root.glob("*.json"), key=lambda item: item.stat().st_mtime, reverse=True):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            rows.append(payload)
    denied_count = sum(len(item.get("denied_paths") or []) for item in rows if isinstance(item.get("denied_paths"), list))
    return {"count": len(rows), "denied_count": denied_count, "latest": rows[0] if rows else {}}


def compact_worker_live_summary(
    repository: StateRepository,
    worker: dict[str, Any],
    worker_id: str,
    task: TaskRecord | None,
) -> dict[str, Any]:
    if not worker_id:
        return {"latest_progress": {}, "latest_log_line": "", "log_updated_at": "", "diagnostic_logs_only": True}
    return {
        "latest_progress": {},
        "latest_log_line": "",
        "log_updated_at": str(worker.get("updated_at") or worker.get("heartbeat_at") or ""),
        "diagnostic_logs_only": True,
    }


def compact_write_scope_artifacts(task: TaskRecord, workspace: Any) -> list[dict[str, Any]]:
    out = []
    started_at = task_started_at(task)
    for rel_path in task.write_scope[:8]:
        path = (workspace / rel_path).resolve() if not str(rel_path).startswith("/") else None
        if path is None:
            exists = False
            updated_at = ""
        else:
            exists = path.exists()
            updated_at = (file_mtime_iso(path) or "") if exists else ""
        changed_in_task = bool(started_at and updated_at and parse_iso_datetime(updated_at) and parse_iso_datetime(updated_at) >= started_at)
        out.append({"path": rel_path, "exists": exists, "updated_at": updated_at, "changed_in_task": changed_in_task})
    return out


def compact_intervention(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or ""),
        "task_id": str(item.get("task_id") or ""),
        "target": str(item.get("target") or item.get("worker_id") or ""),
        "kind": str(item.get("kind") or ""),
        "actor": str(item.get("actor") or ""),
        "message": str(item.get("message") or ""),
        "risk": str(item.get("risk") or "low"),
        "created_at": str(item.get("created_at") or ""),
        "response_required": bool(item.get("response_required")),
    }


def compact_change_request(task: dict[str, Any]) -> dict[str, Any]:
    request = task.get("open_change_request") if isinstance(task.get("open_change_request"), dict) else {}
    last_gate = request.get("last_gate") if isinstance(request.get("last_gate"), dict) else {}
    return {
        "task_id": str(task.get("id") or ""),
        "title": str(task.get("title") or ""),
        "owner": str(task.get("owner") or ""),
        "request_id": str(request.get("id") or ""),
        "reason": str(request.get("reason") or task.get("changes_requested_reason") or ""),
        "status": str(request.get("status") or ""),
        "requested_at": str(request.get("requested_at") or ""),
        "repair_mode": str(request.get("status") or "") in {"open", "gate_failed"},
        "last_gate": last_gate,
        "failure_count": int(request.get("failure_count") or 0),
        "target_worktree": str(request.get("target_worktree") or ""),
        "verification_command_ids": [str(value) for value in (request.get("verification_command_ids") or [])],
    }


def compact_agent_request(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item.get("id") or item.get("request_id") or ""),
        "request_id": str(item.get("request_id") or item.get("id") or ""),
        "task_id": str(item.get("task_id") or ""),
        "worker_id": str(item.get("worker_id") or ""),
        "request_type": str(item.get("request_type") or ""),
        "target_module": str(item.get("target_module") or ""),
        "summary": str(item.get("summary") or ""),
        "reason": str(item.get("reason") or ""),
        "risk": str(item.get("risk") or "medium"),
        "status": str(item.get("status") or ""),
        "owner": str(item.get("owner") or ""),
        "owner_response": str(item.get("owner_response") or ""),
        "supervisor_decision": item.get("supervisor_decision") or "",
        "affected_interfaces": [str(value) for value in (item.get("affected_interfaces") or [])],
        "created_at": str(item.get("created_at") or ""),
        "updated_at": str(item.get("updated_at") or item.get("created_at") or ""),
    }


def compact_alerts(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "level": str(item.get("level") or "notice"),
            "category": str(item.get("category") or ""),
            "task_id": str(item.get("task_id") or ""),
            "title": str(item.get("title") or ""),
            "message": str(item.get("message") or item.get("text") or ""),
        }
        for item in alerts
        if isinstance(item, dict)
    ]


def compact_failure_packet_alerts(repository: StateRepository, tasks: list[TaskRecord]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for task in tasks:
        raw = repository.get_task(task.id) or {}
        packet = raw.get("latest_failure_packet") if isinstance(raw.get("latest_failure_packet"), dict) else {}
        if not packet:
            continue
        failure_class = str(packet.get("failure_class") or "failure")
        reason = str(packet.get("reason") or "")
        rows.append(
            {
                "level": "warning",
                "category": "failure_packet",
                "task_id": task.id,
                "title": task.title,
                "message": f"{failure_class}: {reason}".strip(": "),
                "failure_packet": {
                    "attempt": packet.get("attempt"),
                    "failure_class": failure_class,
                    "reason": reason,
                    "recoverable": bool(packet.get("recoverable", True)),
                    "recovery_action": packet.get("recovery_action") if isinstance(packet.get("recovery_action"), dict) else {},
                    "path": str(packet.get("path") or ""),
                    "created_at": str(packet.get("created_at") or packet.get("recorded_at") or ""),
                },
            }
        )
    return rows


def compact_recent_events(
    events: list[dict[str, Any]],
    active_workers: list[dict[str, Any]],
    focus: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Merge durable events with public worker progress for the board event dock."""

    focus = focus or {}
    rows = [event for event in compact_events(events) if risk_item_in_focus(event, focus)]
    for worker in active_workers:
        progress = worker.get("latest_progress") if isinstance(worker.get("latest_progress"), dict) else {}
        summary = str(progress.get("summary") or "")
        if not summary:
            continue
        phase = str(progress.get("phase") or progress.get("event_kind") or "progress")
        rows.append(
            {
                "kind": "worker_progress",
                "source": str(worker.get("name") or ""),
                "level": "info",
                "task_id": str(worker.get("task_id") or ""),
                "message": f"{phase}: {summary}",
                "timestamp": str(progress.get("timestamp") or worker.get("log_updated_at") or worker.get("heartbeat_at") or worker.get("updated_at") or ""),
            }
        )
    rows.sort(key=lambda item: str(item.get("timestamp") or ""), reverse=True)
    return rows[:24]


def compact_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "kind": str(item.get("kind") or item.get("type") or "event"),
            "source": str(item.get("source") or ""),
            "level": str(item.get("level") or "info"),
            "task_id": str(item.get("task_id") or ""),
            "message": str(item.get("message") or item.get("text") or ""),
            "timestamp": str(item.get("timestamp") or item.get("at") or ""),
        }
        for item in events
        if isinstance(item, dict)
    ]


def compact_logs(repository: StateRepository, logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    ordered = sorted(
        [item for item in logs if isinstance(item, dict)],
        key=lambda item: str(item.get("updated_at") or item.get("mtime") or ""),
        reverse=True,
    )
    for item in ordered[:8]:
        file_summary = compact_log_file_summary(repository, str(item.get("name") or ""))
        out.append(
            {
                "name": str(item.get("name") or ""),
                "updated_at": str(file_summary.get("updated_at") or item.get("updated_at") or ""),
                "last_line": "",
                "line_count": int(file_summary.get("total_lines") or item.get("total_lines") or item.get("line_count") or 0),
                "size_bytes": int(file_summary.get("size_bytes") or item.get("size_bytes") or 0),
                "diagnostic_only": True,
            }
        )
    return out


def compact_log_file_summary(repository: StateRepository, log_name: str) -> dict[str, Any]:
    safe = safe_name(log_name)
    if not safe:
        return {}
    if not safe.endswith(".log"):
        safe = f"{safe}.log"
    path = repository.log_dir / safe
    if not path.exists() or not path.is_file():
        return {}
    try:
        stat = path.stat()
    except OSError:
        return {}
    return {
        "updated_at": file_mtime_iso(path),
        "total_lines": 0,
        "size_bytes": int(stat.st_size),
        "diagnostic_only": True,
    }


def latest_non_empty_log_line(tail: list[Any]) -> str:
    for raw in reversed(tail):
        line = str(raw).strip()
        if line:
            return line
    return ""


def task_recency_key(task: dict[str, Any]) -> str:
    return str(
        task.get("last_write_scope_change_at")
        or task.get("heartbeat_at")
        or task.get("updated_at")
        or ""
    )


def worker_recency_key(worker: dict[str, Any]) -> str:
    return str(
        worker.get("last_write_scope_change_at")
        or worker.get("heartbeat_at")
        or worker.get("updated_at")
        or ""
    )


def column_for_task(task: TaskRecord) -> str:
    if task.is_locked and task.worker_pid and task.status not in VERIFIED_STATUSES:
        return "running"
    if task.status in READY_STATUSES:
        return "ready"
    if task.status in RUNNING_STATUSES:
        return "running"
    if task.status in REVIEW_STATUSES:
        return "review"
    if task.status in BLOCKED_STATUSES or task.verify_status in {"fail", "failing"}:
        return "blocked"
    if task.status in VERIFIED_STATUSES or task.verify_status in {"verified", "pass"}:
        return "verified"
    return "other"


def worker_is_active(worker: dict[str, Any]) -> bool:
    status = str(worker.get("status") or "")
    return status in ACTIVE_WORKER_STATUSES


def task_started_at(task: TaskRecord) -> datetime | None:
    """Return the time after which write_scope mtimes count as task output."""

    return (
        parse_iso_datetime(task.claimed_at)
        or parse_iso_datetime(task.heartbeat_at)
        or (parse_iso_datetime(task.updated_at) if task.status in RUNNING_STATUSES | REVIEW_STATUSES | VERIFIED_STATUSES else None)
    )


def task_write_scope_change_at(repository: StateRepository, task: TaskRecord) -> datetime | None:
    """Return the newest write_scope mtime that belongs to the current task run."""

    latest = repository.latest_write_scope_mtime(task)
    if latest is None:
        return None
    started_at = task_started_at(task)
    if started_at is None:
        return None
    latest = latest.astimezone(UTC)
    return latest if latest >= started_at else None


def board_revision(board: dict[str, Any]) -> str:
    stable = {key: value for key, value in board.items() if key not in {"generated_at", "revision"}}
    payload = json.dumps(stable, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
