"""Read-only multi-lane planning helpers for OrchX task cards."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import as_list, autonomous_governance, config_get
from orchx.planning.mission_bundle import ensure_sprint_mission
from orchx.planning.task_contract import (
    DISPATCH_TASK_CONTRACT_FIELDS,
    field_has_value,
    missing_task_contract_fields,
)
from orchx.execution.packets import sprint_modules
from orchx.supervision.parallel_safety import effective_worker_parallel, parallel_safety_record
from orchx.state import (
    CLAIMABLE_TASK_STATUSES,
    DONE_DEPENDENCY_STATUSES,
    DONE_VERIFY_STATUSES,
    StateRepository,
    first_scope_conflict,
    has_evidence,
    is_active_task_record,
    normalize_status,
    normalize_conflict_scope,
    normalize_write_scope,
)


REQUIRED_TASK_FIELDS = DISPATCH_TASK_CONTRACT_FIELDS


@dataclass(frozen=True)
class LanePlanFilters:
    sprint: str = ""
    modules: tuple[str, ...] = ()
    task_ids: tuple[str, ...] = ()
    task_prefixes: tuple[str, ...] = ()
    include_all: bool = False


def build_multilane_plan(
    root: Path,
    config: dict[str, Any],
    filters: LanePlanFilters,
    *,
    parallel: int,
) -> dict[str, Any]:
    """Return a read-only multi-lane readiness report.

    The report intentionally does not mutate task status and does not launch
    workers. It lets the supervisor see contract gaps and wave conflicts before
    spending heavy model time.
    """

    repository = StateRepository(root)
    tasks = repository.task_map()
    task_ids = select_task_ids(config, tasks, filters)
    sprint = str(filters.sprint or config_get(config, "profile.default_sprint", "") or "").strip()
    task_reports = [task_readiness(task_id, tasks.get(task_id)) for task_id in task_ids]
    lanes = summarize_lanes(task_reports)
    dispatch_config = config.get("dispatch") if isinstance(config.get("dispatch"), dict) else {}
    wave_config = {**config, "dispatch": {**dispatch_config}}
    if not autonomous_governance(config):
        wave_config["dispatch"]["require_task_contract"] = True
    wave = select_safe_wave(tasks, task_ids, wave_config, parallel=max(1, int(parallel or 1)))
    conflicts = pairwise_write_scope_conflicts(tasks, task_ids, config)
    scope_contract_conflicts = [conflict for item in task_reports for conflict in item.get("scope_contract_conflicts", [])]
    mission = (
        ensure_sprint_mission(root, config, sprint, tasks, task_ids, create=False, source="lanes")
        if sprint
        else {"status": "unknown", "sprint": "", "blocked": False}
    )

    missing_total = sum(len(item["missing_fields"]) for item in task_reports)
    return {
        "status": "ok",
        "filters": {
            "sprint": filters.sprint,
            "modules": list(filters.modules),
            "task_ids": list(filters.task_ids),
            "task_prefixes": list(filters.task_prefixes),
            "include_all": filters.include_all,
        },
        "task_count": len(task_reports),
        "lane_count": len(lanes),
        "missing_field_count": missing_total,
        "lanes": lanes,
        "tasks": task_reports,
        "mission": mission,
        "wave": wave,
        "write_scope_conflicts": conflicts,
        "scope_contract_conflicts": scope_contract_conflicts,
    }


def select_task_ids(config: dict[str, Any], tasks: dict[str, dict[str, Any]], filters: LanePlanFilters) -> list[str]:
    explicit = [*filters.modules, *filters.task_ids]
    selected: list[str] = []
    for task_id in explicit:
        text = str(task_id or "").strip()
        if text and text not in selected:
            selected.append(text)

    for prefix in filters.task_prefixes:
        text = str(prefix or "").strip()
        if not text:
            continue
        for task_id in sorted(tasks):
            if task_id.startswith(text) and task_id not in selected:
                selected.append(task_id)

    if selected:
        return selected

    if filters.include_all:
        return sorted(tasks)

    sprint = str(filters.sprint or config_get(config, "profile.default_sprint", "") or "").strip()
    modules = sprint_modules(config, sprint) if sprint else []
    if modules:
        return list(dict.fromkeys(modules))

    return sorted(task_id for task_id, task in tasks.items() if normalize_status(str(task.get("status", "draft"))) in CLAIMABLE_TASK_STATUSES)


def task_readiness(task_id: str, task: dict[str, Any] | None) -> dict[str, Any]:
    if not task:
        return {
            "id": task_id,
            "exists": False,
            "lane": "untracked",
            "status": "missing",
            "verify_status": "unknown",
            "missing_fields": REQUIRED_TASK_FIELDS.copy(),
            "write_scope": [],
            "depends_on": [],
        }

    missing = missing_task_contract_fields(task)
    status = normalize_status(str(task.get("status", "draft")))
    scope_contract_conflicts = self_scope_contract_conflicts(task_id, task)
    return {
        "id": task_id,
        "exists": True,
        "lane": task_lane(task),
        "status": status,
        "verify_status": str(task.get("verify_status") or "unknown"),
        "priority": str(task.get("priority") or ""),
        "missing_fields": missing,
        "write_scope": normalize_write_scope(task.get("write_scope")),
        "depends_on": as_list(task.get("depends_on")),
        "has_evidence": has_evidence(task.get("evidence")),
        "claimable": status in CLAIMABLE_TASK_STATUSES,
        "scope_contract_conflicts": scope_contract_conflicts,
    }


def summarize_lanes(task_reports: list[dict[str, Any]]) -> list[dict[str, Any]]:
    lanes: dict[str, dict[str, Any]] = {}
    for item in task_reports:
        lane = str(item.get("lane") or "default")
        record = lanes.setdefault(
            lane,
            {
                "lane": lane,
                "task_count": 0,
                "claimable_count": 0,
                "missing_field_count": 0,
                "statuses": {},
                "tasks": [],
            },
        )
        record["task_count"] += 1
        if item.get("claimable"):
            record["claimable_count"] += 1
        record["missing_field_count"] += len(item.get("missing_fields") or [])
        status = str(item.get("status") or "unknown")
        statuses = record["statuses"]
        statuses[status] = statuses.get(status, 0) + 1
        record["tasks"].append(item["id"])
    return sorted(lanes.values(), key=lambda item: item["lane"])


def select_safe_wave(
    tasks: dict[str, dict[str, Any]],
    requested: list[str],
    config: dict[str, Any],
    *,
    parallel: int,
) -> dict[str, Any]:
    requested_parallel = max(1, int(parallel or 1))
    effective_parallel = effective_worker_parallel(config, requested_parallel)
    parallel_safety = parallel_safety_record(config, requested_parallel)
    selected: list[str] = []
    deferred: list[dict[str, Any]] = []
    selected_scopes: dict[str, list[str]] = {}
    lane_counts: dict[str, int] = {}
    lane_limits = dispatch_lane_limits(config)
    default_lane_limit = int(config_get(config, "dispatch.default_lane_limit", effective_parallel) or effective_parallel)
    require_contract = True
    now = datetime.now(tz=UTC)

    for task_id in requested:
        task = tasks.get(task_id)
        lane = task_lane(task)
        lane_limit = max(1, int(lane_limits.get(lane, default_lane_limit)))
        if not task:
            if len(selected) >= effective_parallel:
                reason = parallel_safety.get("reason") or "parallel_limit"
                deferred.append(
                    {
                        "task_id": task_id,
                        "reason": reason,
                        "lane": lane,
                        "requested_parallel": requested_parallel,
                        "effective_parallel": effective_parallel,
                    }
                )
                continue
            deferred.append({"task_id": task_id, "reason": "missing_task_card", "lane": lane})
            continue

        missing = missing_task_contract_fields(task)
        if missing and require_contract:
            deferred.append({"task_id": task_id, "reason": "contract_fields_missing", "lane": lane, "missing_fields": missing})
            continue

        self_conflict = first_self_scope_contract_conflict(task)
        if self_conflict is not None:
            deferred.append({"task_id": task_id, "reason": "write_scope_forbidden_scope_conflict", "lane": lane, **self_conflict})
            continue

        status = normalize_status(str(task.get("status", "draft")))
        if status not in CLAIMABLE_TASK_STATUSES:
            deferred.append({"task_id": task_id, "reason": "status_not_claimable", "lane": lane, "status": status})
            continue

        dependency_block = first_dependency_block(task, tasks)
        if dependency_block is not None:
            deferred.append({"task_id": task_id, "reason": "dependency_blocked", "lane": lane, **dependency_block})
            continue

        conflict_scope = runtime_conflict_scope(task, config)
        active_conflict = first_active_write_scope_conflict(task_id, conflict_scope, tasks, now, config)
        if active_conflict is not None:
            deferred.append({"task_id": task_id, "reason": "active_write_scope_conflict", "lane": lane, **active_conflict})
            continue

        if len(selected) >= effective_parallel:
            reason = parallel_safety.get("reason") or "parallel_limit"
            deferred.append(
                {
                    "task_id": task_id,
                    "reason": reason,
                    "lane": lane,
                    "requested_parallel": requested_parallel,
                    "effective_parallel": effective_parallel,
                }
            )
            continue
        if lane_counts.get(lane, 0) >= lane_limit:
            deferred.append({"task_id": task_id, "reason": "lane_limit", "lane": lane, "limit": lane_limit})
            continue

        selected_conflict = first_selected_write_scope_conflict(conflict_scope, selected_scopes)
        if selected_conflict is not None:
            deferred.append({"task_id": task_id, "reason": "wave_write_scope_conflict", "lane": lane, **selected_conflict})
            continue

        selected.append(task_id)
        selected_scopes[task_id] = conflict_scope
        lane_counts[lane] = lane_counts.get(lane, 0) + 1

    return {
        "selected_task_ids": selected,
        "deferred": deferred,
        "parallel": requested_parallel,
        "effective_parallel": effective_parallel,
        "parallel_safety": parallel_safety,
        "lane_counts": lane_counts,
        "lane_limits": lane_limits,
        "default_lane_limit": default_lane_limit,
        "governance_mode": "autonomous" if autonomous_governance(config) else "legacy",
        "unused_capacity_reason": unused_capacity_reason(
            selected_count=len(selected),
            effective_parallel=effective_parallel,
            deferred=deferred,
        ),
    }


def unused_capacity_reason(*, selected_count: int, effective_parallel: int, deferred: list[dict[str, Any]]) -> str:
    if selected_count >= effective_parallel:
        return ""
    if not deferred:
        return "no_more_ready_candidates"
    reasons = [str(item.get("reason") or "") for item in deferred if isinstance(item, dict)]
    if any(reason == "dependency_blocked" for reason in reasons):
        return "dependency_blocked"
    if any("conflict" in reason for reason in reasons):
        return "conflict_blocked"
    if any(reason in {"lane_limit", "parallel_limit"} for reason in reasons):
        return "capacity_policy"
    if any(reason == "contract_fields_missing" for reason in reasons):
        return "legacy_contract_gate"
    return reasons[0] if reasons else "unknown"


def runtime_conflict_scope(task: dict[str, Any], config: dict[str, Any]) -> list[str]:
    """Return the runtime mutex scope for wave planning.

    In autonomous mode, isolated workers may implement broadly and final review
    decides merge scope. `write_scope` is therefore a merge envelope, not a
    pre-dispatch mutex. `conflict_scope` is the only explicit runtime lock.
    Legacy mode keeps the historical conservative union.
    """

    if autonomous_governance(config):
        return normalize_write_scope(task.get("conflict_scope"))
    return list(dict.fromkeys([*normalize_write_scope(task.get("write_scope")), *normalize_write_scope(task.get("conflict_scope"))]))


def dispatch_lane_limits(config: dict[str, Any]) -> dict[str, int]:
    raw = config_get(config, "dispatch.lane_limits", {})
    if not isinstance(raw, dict):
        return {}
    limits: dict[str, int] = {}
    for key, value in raw.items():
        try:
            limits[str(key)] = max(1, int(value))
        except (TypeError, ValueError):
            continue
    return limits


def task_lane(task: dict[str, Any] | None) -> str:
    if not task:
        return "untracked"
    return str(task.get("lane") or "default").strip() or "default"


def self_scope_contract_conflicts(task_id: str, task: dict[str, Any]) -> list[dict[str, str]]:
    conflict = first_self_scope_contract_conflict(task)
    if conflict is None:
        return []
    return [{"task_id": task_id, "reason": "write_scope_forbidden_scope_conflict", **conflict}]


def first_self_scope_contract_conflict(task: dict[str, Any]) -> dict[str, str] | None:
    write_scope = normalize_write_scope(task.get("write_scope"))
    forbidden_scope = normalize_write_scope(task.get("forbidden_scope"))
    conflict = first_scope_conflict(write_scope, forbidden_scope)
    if conflict is None:
        return None
    write_path, forbidden_path = conflict
    return {"write_scope": write_path, "forbidden_scope": forbidden_path}


def first_dependency_block(task: dict[str, Any], tasks: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    for raw_dependency in as_list(task.get("depends_on")):
        dependency = str(raw_dependency or "").strip()
        if not dependency:
            continue
        upstream = tasks.get(dependency)
        if not upstream:
            return {"dependency": dependency, "dependency_status": "missing"}
        upstream_status = normalize_status(str(upstream.get("status", "draft")))
        upstream_verify = str(upstream.get("verify_status") or "unknown")
        if upstream_status not in DONE_DEPENDENCY_STATUSES:
            return {"dependency": dependency, "dependency_status": upstream_status, "dependency_verify_status": upstream_verify}
        if upstream_verify not in DONE_VERIFY_STATUSES:
            return {"dependency": dependency, "dependency_status": upstream_status, "dependency_verify_status": upstream_verify}
        if not has_evidence(upstream.get("evidence")):
            return {
                "dependency": dependency,
                "dependency_status": upstream_status,
                "dependency_verify_status": upstream_verify,
                "dependency_evidence": "missing",
            }
    return None


def first_active_write_scope_conflict(
    task_id: str,
    write_scope: list[str],
    tasks: dict[str, dict[str, Any]],
    now: datetime,
    config: dict[str, Any],
) -> dict[str, Any] | None:
    if not write_scope:
        return None
    for other_id, other in tasks.items():
        if other_id == task_id or not is_active_task_record(other, now):
            continue
        conflict = first_scope_conflict(write_scope, runtime_conflict_scope(other, config))
        if conflict is not None:
            current_scope, active_scope = conflict
            return {"conflict_task": other_id, "write_scope": current_scope, "conflict_scope": active_scope}
    return None


def first_selected_write_scope_conflict(
    write_scope: list[str],
    selected_scopes: dict[str, list[str]],
) -> dict[str, Any] | None:
    if not write_scope:
        return None
    for other_id, other_scope in selected_scopes.items():
        conflict = first_scope_conflict(write_scope, other_scope)
        if conflict is not None:
            current_scope, active_scope = conflict
            return {"conflict_task": other_id, "write_scope": current_scope, "conflict_scope": active_scope}
    return None


def pairwise_write_scope_conflicts(
    tasks: dict[str, dict[str, Any]],
    task_ids: list[str],
    config: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    conflicts: list[dict[str, str]] = []
    effective_config = config or {}
    for index, left_id in enumerate(task_ids):
        left = tasks.get(left_id)
        if not left:
            continue
        left_scope = runtime_conflict_scope(left, effective_config)
        for right_id in task_ids[index + 1:]:
            right = tasks.get(right_id)
            if not right:
                continue
            conflict = first_scope_conflict(left_scope, runtime_conflict_scope(right, effective_config))
            if conflict is None:
                continue
            left_path, right_path = conflict
            conflicts.append({
                "left_task": left_id,
                "right_task": right_id,
                "left_scope": left_path,
                "right_scope": right_path,
            })
    return conflicts


def format_multilane_plan(report: dict[str, Any]) -> str:
    wave = report.get("wave") or {}
    lines = [
        "multi-lane plan: tasks={tasks} lanes={lanes} selected={selected} deferred={deferred} missing_fields={missing}".format(
            tasks=report.get("task_count", 0),
            lanes=report.get("lane_count", 0),
            selected=",".join(wave.get("selected_task_ids") or []) or "-",
            deferred=len(wave.get("deferred") or []),
            missing=report.get("missing_field_count", 0),
        )
    ]

    lanes = report.get("lanes") or []
    if lanes:
        lines.append("lanes:")
        for lane in lanes:
            status_summary = ", ".join(f"{key}={value}" for key, value in sorted((lane.get("statuses") or {}).items()))
            lines.append(
                "  - {lane}: tasks={tasks} claimable={claimable} missing_fields={missing} {statuses}".format(
                    lane=lane.get("lane", ""),
                    tasks=lane.get("task_count", 0),
                    claimable=lane.get("claimable_count", 0),
                    missing=lane.get("missing_field_count", 0),
                    statuses=status_summary,
                ).rstrip()
            )

    mission = report.get("mission") if isinstance(report.get("mission"), dict) else {}
    if mission and mission.get("status") not in {"exists", "unknown"}:
        lines.append(
            "mission: {status} sprint={sprint} dir={directory}".format(
                status=mission.get("status", ""),
                sprint=mission.get("sprint", ""),
                directory=mission.get("missions_dir", ""),
            )
        )

    missing_tasks = [item for item in report.get("tasks") or [] if item.get("missing_fields")]
    if missing_tasks:
        lines.append("contract gaps:")
        for item in missing_tasks[:20]:
            lines.append(f"  - {item.get('id')}: {', '.join(item.get('missing_fields') or [])}")
        if len(missing_tasks) > 20:
            lines.append(f"  - ... {len(missing_tasks) - 20} more")

    deferred = wave.get("deferred") or []
    if deferred:
        lines.append("deferred:")
        for item in deferred:
            detail = ", ".join(
                f"{key}={value}"
                for key, value in item.items()
                if key not in {"task_id", "reason"} and value is not None and value != ""
            )
            lines.append(f"  - {item.get('task_id')}: {item.get('reason')}{(' ' + detail) if detail else ''}")

    conflicts = report.get("write_scope_conflicts") or []
    if conflicts:
        lines.append("write_scope conflicts:")
        for item in conflicts[:20]:
            lines.append(
                "  - {left} <-> {right}: {left_scope} / {right_scope}".format(
                    left=item.get("left_task", ""),
                    right=item.get("right_task", ""),
                    left_scope=item.get("left_scope", ""),
                    right_scope=item.get("right_scope", ""),
                )
            )
        if len(conflicts) > 20:
            lines.append(f"  - ... {len(conflicts) - 20} more")

    scope_contract_conflicts = report.get("scope_contract_conflicts") or []
    if scope_contract_conflicts:
        lines.append("scope contract conflicts:")
        for item in scope_contract_conflicts[:20]:
            lines.append(
                "  - {task}: write_scope={write_scope} forbidden_scope={forbidden_scope}".format(
                    task=item.get("task_id", ""),
                    write_scope=item.get("write_scope", ""),
                    forbidden_scope=item.get("forbidden_scope", ""),
                )
            )
        if len(scope_contract_conflicts) > 20:
            lines.append(f"  - ... {len(scope_contract_conflicts) - 20} more")

    return "\n".join(lines)
