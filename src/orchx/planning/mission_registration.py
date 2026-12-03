"""Controlled materialization of mission task cards into tasks.json."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from orchx.execution.packets import sprint_modules
from orchx.planning.scope_preflight import (
    has_glob_pattern,
    is_placeholder_scope,
    normalize_scope_text,
    resolve_declared_scope_path,
)
from orchx.planning.task_contract import CORE_TASK_CONTRACT_FIELDS, missing_task_contract_fields
from orchx.shared.common import config_get
from orchx.state import StateRepository
from orchx.state.helpers import now_iso


TASK_HEADING_RE = re.compile(r"(?m)^###\s+`([^`]+)`\s*$")
SPRINT_FROM_MISSION_RE = re.compile(r"(?:^|[-_])sprint[-_](\d+)(?:[-_.]|$)")
FIELD_RE = re.compile(
    r"^(Task kind|Owner domain|Module owner|Lane|Depends on|Write scope|Conflict scope|New write scope|Allow missing write scope|Read scope|Forbidden scope|Goal|Acceptance):\s*(.*)$",
    re.IGNORECASE,
)

FIELD_MAP = {
    "task kind": "task_kind",
    "owner domain": "owner_domain",
    "module owner": "module_owner",
    "lane": "lane",
    "depends on": "depends_on",
    "write scope": "write_scope",
    "conflict scope": "conflict_scope",
    "new write scope": "new_write_scope",
    "allow missing write scope": "allow_missing_write_scope",
    "read scope": "read_scope",
    "forbidden scope": "forbidden_scope",
    "goal": "goal",
    "acceptance": "acceptance",
}


def preview_mission_registration(
    root: Path,
    config: dict[str, Any],
    *,
    sprint: str,
    task_prefix: str = "",
    mission_path: str | Path | None = None,
) -> dict[str, Any]:
    """Return a dry-run registration plan for a sprint mission."""

    sprint = str(sprint or "").strip()
    if not sprint:
        raise ValueError("sprint is required")
    task_prefix = str(task_prefix or "").strip()
    configured = sprint_modules(config, sprint)
    if task_prefix:
        configured = [task_id for task_id in configured if task_id.startswith(task_prefix)]

    parsed = parse_sprint_mission_tasks(root, config, sprint, mission_path=mission_path)
    if mission_path:
        parsed_ids = set(parsed)
        configured = [task_id for task_id in configured if task_id in parsed_ids]
    mission_sources = sorted({str(task.get("mission_source") or "") for task in parsed.values() if task.get("mission_source")})
    tasks = StateRepository(root).task_map()
    existing = [task_id for task_id in configured if task_id in tasks]
    missing = [task_id for task_id in configured if task_id not in tasks]
    missing_from_mission = [task_id for task_id in configured if task_id not in parsed]
    unconfigured_mission_tasks = [
        task_id
        for task_id in sorted(parsed)
        if task_id not in set(sprint_modules(config, sprint))
        and (not task_prefix or task_id.startswith(task_prefix))
    ]
    registerable = [task_id for task_id in missing if task_id in parsed]
    round_trip = [mission_contract_round_trip(parsed[task_id], config=config) for task_id in registerable]

    return {
        "status": "blocked" if any(item["status"] != "ok" for item in round_trip) else "ok" if registerable or existing else "empty",
        "dry_run": True,
        "sprint": sprint,
        "task_prefix": task_prefix,
        "mission_source": mission_sources[0] if len(mission_sources) == 1 else "",
        "mission_sources": mission_sources,
        "configured_task_ids": configured,
        "existing_task_ids": existing,
        "missing_task_ids": missing,
        "registerable_task_ids": registerable,
        "missing_from_mission": missing_from_mission,
        "unconfigured_mission_task_ids": unconfigured_mission_tasks,
        "tasks": [parsed[task_id] for task_id in registerable],
        "round_trip": round_trip,
        "counts": {
            "configured": len(configured),
            "existing": len(existing),
            "missing": len(missing),
            "registerable": len(registerable),
            "missing_from_mission": len(missing_from_mission),
            "unconfigured_mission_tasks": len(unconfigured_mission_tasks),
        },
    }


def apply_mission_registration(
    root: Path,
    config: dict[str, Any],
    *,
    sprint: str,
    task_prefix: str = "",
    mission_path: str | Path | None = None,
    configured_added_task_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Insert missing mission tasks into tasks.json without overwriting records."""

    plan = preview_mission_registration(
        root,
        config,
        sprint=sprint,
        task_prefix=task_prefix,
        mission_path=mission_path,
    )
    validate_mission_registration_plan(plan)

    repository = StateRepository(root)
    applied: list[str] = []
    timestamp = now_iso()
    with repository._tasks_lock():  # package-internal state mutation
        raw = repository._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("tasks.json uses an unsupported shape (expected dict)")
        for task in plan["tasks"]:
            task_id = str(task["id"])
            if task_id in tasks:
                continue
            record = dict(task)
            record.pop("id", None)
            record.setdefault("created_at", timestamp)
            record["updated_at"] = timestamp
            tasks[task_id] = record
            applied.append(task_id)
        raw["tasks"] = tasks
        raw["updated_at"] = timestamp
        repository._write_raw_tasks(raw)

    if applied:
        configured_added = list(configured_added_task_ids or [])
        mission_source = str(plan.get("mission_source") or "")
        details = [
            f"sprint {plan['sprint']}",
            f"applied={len(applied)}",
        ]
        if mission_source:
            details.append(f"mission_file={mission_source}")
        if configured_added:
            details.append(f"configured_added={','.join(configured_added)}")
        repository.append_event(
            kind="task",
            source="mission-registration",
            level="info",
            message=f"registered task(s) from {' '.join(details)}: {', '.join(applied)}",
        )

    plan = dict(plan)
    plan["dry_run"] = False
    plan["applied_task_ids"] = applied
    plan["configured_added_task_ids"] = list(configured_added_task_ids or [])
    plan["status"] = "applied" if applied else "noop"
    return plan


def validate_mission_registration_plan(plan: dict[str, Any]) -> None:
    """Fail closed before mutating config or tasks for an invalid registration."""

    if plan["missing_from_mission"]:
        raise ValueError(
            "configured task id(s) are missing from mission card: "
            + ", ".join(plan["missing_from_mission"])
        )
    round_trip_failures = [item for item in plan.get("round_trip") or [] if item.get("status") != "ok"]
    if round_trip_failures:
        raise ValueError(
            "mission task contract round-trip failed: "
            + "; ".join(f"{item.get('task_id')}: {','.join(item.get('mismatches') or [])}" for item in round_trip_failures)
        )
    invalid_tasks = [
        {"id": task["id"], "missing_fields": missing_task_contract_fields(task)}
        for task in plan["tasks"]
        if missing_task_contract_fields(task)
    ]
    if invalid_tasks:
        details = "; ".join(
            f"{item['id']}: {', '.join(item['missing_fields'])}"
            for item in invalid_tasks
        )
        raise ValueError(f"mission task contract is incomplete: {details}")


def parse_sprint_mission_tasks(
    root: Path,
    config: dict[str, Any],
    sprint: str,
    *,
    mission_path: str | Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Parse task sections from all sprint mission files."""

    out: dict[str, dict[str, Any]] = {}
    for path in sprint_mission_paths(root, config, sprint, mission_path=mission_path):
        text = path.read_text(encoding="utf-8", errors="replace")
        for task_id, body in split_task_sections(text):
            task = parse_task_section(task_id, body, config=config)
            task = annotate_planned_new_write_scope(root, config, task)
            task["mission_source"] = str(path)
            task["sprint"] = str(sprint)
            out[task_id] = task
    return out


def sprint_mission_paths(
    root: Path,
    config: dict[str, Any],
    sprint: str,
    *,
    mission_path: str | Path | None = None,
) -> list[Path]:
    if mission_path:
        path = resolve_mission_path(root, mission_path)
        if not path.exists():
            raise ValueError(f"mission file does not exist: {path}")
        if not path.is_file():
            raise ValueError(f"mission path is not a file: {path}")
        return [path]
    missions_dir = root / str(config_get(config, "orchx.missions_dir", "missions"))
    patterns = [f"sprint-{sprint}-*.md", f"sprint_{sprint}_*.md"]
    paths: list[Path] = []
    for pattern in patterns:
        paths.extend(sorted(missions_dir.glob(pattern)))
    return [path for path in paths if path.is_file()]


def resolve_mission_path(root: Path, value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return path


def infer_sprint_from_mission_path(path: str | Path) -> str:
    match = SPRINT_FROM_MISSION_RE.search(Path(path).name)
    return match.group(1) if match else ""


def split_task_sections(text: str) -> list[tuple[str, str]]:
    matches = list(TASK_HEADING_RE.finditer(text))
    sections: list[tuple[str, str]] = []
    for index, match in enumerate(matches):
        start = match.end()
        end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
        sections.append((match.group(1).strip(), text[start:end]))
    return sections


def parse_task_section(task_id: str, body: str, *, config: dict[str, Any] | None = None) -> dict[str, Any]:
    buckets: dict[str, list[str]] = {}
    current = ""
    for raw_line in body.splitlines():
        line = raw_line.rstrip()
        match = FIELD_RE.match(line.strip())
        if match:
            current = FIELD_MAP[match.group(1).strip().lower()]
            buckets.setdefault(current, [])
            tail = match.group(2).strip()
            if tail:
                buckets[current].append(tail)
            continue
        if current:
            buckets.setdefault(current, []).append(line)

    lane = first_scalar(buckets.get("lane")) or "default"
    task_kind = first_scalar(buckets.get("task_kind"))
    owner_domain = first_scalar(buckets.get("owner_domain"))
    module_owner = first_scalar(buckets.get("module_owner"))
    write_scope = parse_list_block(buckets.get("write_scope"))
    conflict_scope = parse_list_block(buckets.get("conflict_scope"))
    new_write_scope = parse_list_block(buckets.get("new_write_scope"))
    allow_missing_write_scope = parse_list_block(buckets.get("allow_missing_write_scope"))
    read_scope = parse_list_block(buckets.get("read_scope"))
    forbidden_scope = parse_list_block(buckets.get("forbidden_scope"))
    acceptance = parse_list_block(buckets.get("acceptance"))
    depends_on = parse_list_block(buckets.get("depends_on"))
    goal_items = parse_list_block(buckets.get("goal"))
    goal = " ".join(goal_items).strip() or first_paragraph(buckets.get("goal"))
    lane_role = infer_lane_role(task_kind, lane)

    return {
        "id": task_id,
        "status": "ready",
        "verify_status": "unknown",
        "priority": "P1",
        "architect": "mission-registration",
        "title": humanize_task_id(task_id),
        "task_kind": task_kind,
        "owner_domain": owner_domain,
        "module_owner": module_owner,
        "lane": lane,
        "lane_role": lane_role,
        "goal": goal,
        "depends_on": depends_on,
        "write_scope": write_scope,
        "conflict_scope": conflict_scope,
        "new_write_scope": new_write_scope,
        "allow_missing_write_scope": allow_missing_write_scope,
        "read_scope": read_scope,
        "forbidden_scope": forbidden_scope,
        "input_contracts": [
            "Mission card read_scope and acceptance are authoritative task inputs.",
            "Worker must request scope expansion before writing outside write_scope.",
        ],
        "output_contracts": [
            "Changed paths must stay inside declared write_scope.",
            "Final review must include commands, changed paths, artifact references, and residual risks.",
        ],
        "acceptance": acceptance,
        "affected_tests": infer_affected_tests(task_id, write_scope, read_scope, config=config),
        "risk": [
            "Do not treat worker self-report as verification.",
            "Do not promote blocked or missing browser evidence to verified success.",
        ],
        "evidence": [],
        "contract_fields_missing": [
            field
            for field in CORE_TASK_CONTRACT_FIELDS
            if not first_scalar(buckets.get(field))
        ],
    }


def annotate_planned_new_write_scope(
    root: Path,
    config: dict[str, Any],
    task: dict[str, Any],
) -> dict[str, Any]:
    """Mark obvious new evidence/doc files so preflight can allow creation.

    Mission cards often declare per-task evidence documents in write_scope.  The
    source guard must still fail closed for missing product source, so this only
    infers concrete Markdown files under a docs directory whose parent already
    exists.  Broader new-file ownership should be stated explicitly in the
    mission card through `New write scope` or `Allow missing write scope`.
    """

    inferred: list[str] = []
    already_allowed = {
        normalize_scope_text(value)
        for value in [
            *parse_list_block(task.get("new_write_scope") if isinstance(task.get("new_write_scope"), list) else []),
            *parse_list_block(
                task.get("allow_missing_write_scope")
                if isinstance(task.get("allow_missing_write_scope"), list)
                else []
            ),
        ]
    }
    for raw in task.get("write_scope") or []:
        text = str(raw or "").strip()
        normalized = normalize_scope_text(text)
        if not text or normalized in already_allowed:
            continue
        if not should_infer_planned_new_write_scope(root, config, text):
            continue
        inferred.append(text)
        already_allowed.add(normalized)

    if not inferred:
        return task
    updated = dict(task)
    updated["new_write_scope"] = list(dict.fromkeys([*(task.get("new_write_scope") or []), *inferred]))
    updated["registration_notes"] = [
        *(task.get("registration_notes") or []),
        "Mission registration inferred missing Markdown docs write_scope as planned new evidence artifacts.",
    ]
    return updated


def should_infer_planned_new_write_scope(root: Path, config: dict[str, Any], raw: str) -> bool:
    text = str(raw or "").strip()
    if not text or is_placeholder_scope(text) or has_glob_pattern(text) or "{" in text or "}" in text:
        return False
    normalized = normalize_scope_text(text)
    parts = Path(normalized).parts
    if "docs" not in parts or not normalized.lower().endswith(".md"):
        return False
    path, _base = resolve_declared_scope_path(root, config, text)
    return not path.exists() and path.parent.exists()


def parse_list_block(lines: list[str] | None) -> list[str]:
    values: list[str] = []
    for raw_line in lines or []:
        text = raw_line.strip()
        if not text:
            continue
        bullet = re.match(r"^\s*[-+*]\s+(.*)$", raw_line)
        if bullet:
            text = bullet.group(1).strip()
        elif not values:
            text = text.strip()
        elif raw_line[:1].isspace():
            continuation = strip_inline_code(text)
            if continuation:
                values[-1] = f"{values[-1]} {continuation}".strip()
            continue
        else:
            continue
        text = strip_inline_code(text)
        if text:
            values.append(text)
    return values


ROUND_TRIP_FIELDS = (
    "task_kind",
    "owner_domain",
    "module_owner",
    "lane",
    "depends_on",
    "write_scope",
    "conflict_scope",
    "new_write_scope",
    "allow_missing_write_scope",
    "read_scope",
    "forbidden_scope",
    "goal",
    "acceptance",
)


def mission_contract_round_trip(task: dict[str, Any], *, config: dict[str, Any] | None = None) -> dict[str, Any]:
    field_labels = {
        "task_kind": "Task kind",
        "owner_domain": "Owner domain",
        "module_owner": "Module owner",
        "lane": "Lane",
        "depends_on": "Depends on",
        "write_scope": "Write scope",
        "conflict_scope": "Conflict scope",
        "new_write_scope": "New write scope",
        "allow_missing_write_scope": "Allow missing write scope",
        "read_scope": "Read scope",
        "forbidden_scope": "Forbidden scope",
        "goal": "Goal",
        "acceptance": "Acceptance",
    }
    lines: list[str] = []
    for field in ROUND_TRIP_FIELDS:
        value = task.get(field)
        if value in (None, "", []):
            continue
        rendered_values = [f"- {item}" for item in value] if isinstance(value, list) else [f"- {value}"]
        lines.extend([f"{field_labels[field]}:", *rendered_values, ""])
    parsed = parse_task_section(str(task.get("id") or "round-trip"), "\n".join(lines), config=config)
    mismatches = [field for field in ROUND_TRIP_FIELDS if parsed.get(field) != task.get(field)]
    return {
        "task_id": str(task.get("id") or ""),
        "status": "ok" if not mismatches else "mismatch",
        "mismatches": mismatches,
    }


def infer_lane_role(task_kind: str, lane: str) -> str:
    kind = str(task_kind or "").strip().lower()
    lane_text = str(lane or "").strip().lower()
    if kind in {"audit", "verification", "review"}:
        return "verifier"
    if lane_text in {"audit", "review", "verifier", "browser-verifier"}:
        return "verifier"
    return "executor"


def first_scalar(lines: list[str] | None) -> str:
    for line in lines or []:
        text = strip_inline_code(line.strip())
        if text and not text.startswith("- "):
            return text
    values = parse_list_block(lines)
    return values[0] if values else ""


def first_paragraph(lines: list[str] | None) -> str:
    parts = [line.strip() for line in lines or [] if line.strip() and not line.strip().startswith("- ")]
    return " ".join(parts).strip()


def strip_inline_code(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        return text[1:-1].strip()
    return text


def humanize_task_id(task_id: str) -> str:
    text = task_id.replace("-", " ")
    return text[:1].upper() + text[1:] if text else task_id


def infer_affected_tests(
    task_id: str,
    write_scope: list[str],
    read_scope: list[str],
    *,
    config: dict[str, Any] | None = None,
) -> list[str]:
    joined = " ".join([task_id, *write_scope, *read_scope])
    tests: list[str] = []
    for rule in affected_test_rules(config or {}):
        if any(token and token in joined for token in rule["match_any"]):
            tests.append(rule["command"])
    return list(dict.fromkeys(tests))


def affected_test_rules(config: dict[str, Any]) -> list[dict[str, Any]]:
    raw_rules = config_get(config, "mission_registration.affected_test_rules", [])
    if isinstance(raw_rules, dict):
        raw_rules = [raw_rules]
    if not isinstance(raw_rules, list):
        return []
    rules: list[dict[str, Any]] = []
    for raw in raw_rules:
        if not isinstance(raw, dict):
            continue
        command = str(raw.get("command") or "").strip()
        match_any = (
            [str(value).strip() for value in raw.get("match_any", []) if str(value).strip()]
            if isinstance(raw.get("match_any"), list)
            else []
        )
        if command and match_any:
            rules.append({"command": command, "match_any": match_any})
    return rules
