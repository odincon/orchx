"""Server-side launch form preferences for the monitor UI."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, resolve_path


LAUNCH_PREFERENCE_FIELDS = {
    "task_prefix",
    "provider",
    "mode",
    "parallel",
    "budget_hours",
    "stop_on",
    "git_cadence",
    "git_cadence_minutes",
    "completion_policy",
    "show_historical",
}
LAUNCH_MODES = {"supervisor", "autopilot"}
STOP_ON_VALUES = {"critical", "failure", "none"}
GIT_CADENCE_VALUES = {"off", "per-task", "timed"}
COMPLETION_POLICY_VALUES = {"stop", "residual-tasks", "continue-project"}


DEFAULT_LAUNCH_PREFERENCES: dict[str, Any] = {
    "task_prefix": "",
    "provider": "",
    "mode": "supervisor",
    "parallel": 1,
    "budget_hours": 3.0,
    "stop_on": "none",
    "git_cadence": "off",
    "git_cadence_minutes": 60.0,
    "completion_policy": "stop",
    "show_historical": False,
}


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def preferences_path(root: Path, config: dict[str, Any]) -> Path:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    return state_dir / "monitor" / "preferences.json"


def profile_key(config: dict[str, Any], project_id: str = "") -> str:
    profile_id = str(config_get(config, "profile.id", "") or "").strip()
    workspace_name = str(config_get(config, "workspace.name", "") or "").strip()
    return profile_id or str(project_id or "").strip() or workspace_name or "default"


def load_preferences_file(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"projects": {}}
    return payload if isinstance(payload, dict) else {"projects": {}}


def write_preferences_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f"{path.suffix}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def normalize_launch_preferences(payload: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("launch preferences must be a JSON object")
    unknown = sorted(set(payload) - LAUNCH_PREFERENCE_FIELDS)
    if unknown:
        raise ValueError(f"unknown launch preference fields: {', '.join(unknown)}")
    base = {} if partial else dict(DEFAULT_LAUNCH_PREFERENCES)
    for key, value in payload.items():
        base[key] = value

    if "task_prefix" in base:
        base["task_prefix"] = str(base.get("task_prefix") or "").strip()
    if "provider" in base:
        provider = str(base.get("provider") or "").strip()
        base["provider"] = "" if provider == "default" else provider
    if "mode" in base:
        mode = str(base.get("mode") or "supervisor").strip().lower()
        if mode not in LAUNCH_MODES:
            raise ValueError("mode must be one of supervisor, autopilot")
        base["mode"] = mode
    if "parallel" in base:
        base["parallel"] = bounded_int(base.get("parallel"), default=1, minimum=1, maximum=4, field="parallel")
    if "budget_hours" in base:
        base["budget_hours"] = bounded_float(
            base.get("budget_hours"),
            default=3.0,
            minimum=0.1,
            maximum=24.0,
            field="budget_hours",
        )
    if "stop_on" in base:
        stop_on = str(base.get("stop_on") or "none").strip().lower()
        if stop_on not in STOP_ON_VALUES:
            raise ValueError("stop_on must be one of critical, failure, none")
        base["stop_on"] = stop_on
    if "git_cadence" in base:
        git_cadence = str(base.get("git_cadence") or "off").strip().lower()
        if git_cadence not in GIT_CADENCE_VALUES:
            raise ValueError("git_cadence must be one of off, per-task, timed")
        base["git_cadence"] = git_cadence
    if "git_cadence_minutes" in base:
        base["git_cadence_minutes"] = bounded_float(
            base.get("git_cadence_minutes"),
            default=60.0,
            minimum=1.0,
            maximum=1440.0,
            field="git_cadence_minutes",
        )
    if "completion_policy" in base:
        completion_policy = str(base.get("completion_policy") or "stop").strip().lower()
        if completion_policy not in COMPLETION_POLICY_VALUES:
            raise ValueError("completion_policy must be one of stop, residual-tasks, continue-project")
        base["completion_policy"] = completion_policy
    if "show_historical" in base:
        base["show_historical"] = bool(base.get("show_historical"))
    return base


def bounded_int(value: Any, *, default: int, minimum: int, maximum: int, field: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    if number < minimum or number > maximum:
        raise ValueError(f"{field} must be between {minimum} and {maximum}")
    return number


def bounded_float(value: Any, *, default: float, minimum: float, maximum: float, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if number < minimum or number > maximum:
        raise ValueError(f"{field} must be between {minimum:g} and {maximum:g}")
    return number


def load_launch_preferences(root: Path, config: dict[str, Any], *, project_id: str = "") -> dict[str, Any]:
    path = preferences_path(root, config)
    payload = load_preferences_file(path)
    projects = payload.get("projects") if isinstance(payload.get("projects"), dict) else {}
    key = profile_key(config, project_id)
    record = projects.get(key) if isinstance(projects.get(key), dict) else {}
    launch = record.get("launch") if isinstance(record.get("launch"), dict) else {}
    try:
        normalized = normalize_launch_preferences({**DEFAULT_LAUNCH_PREFERENCES, **launch})
    except ValueError:
        normalized = dict(DEFAULT_LAUNCH_PREFERENCES)
    return {
        "profile_id": key,
        "source": "state/monitor/preferences.json" if launch else "defaults",
        "updated_at": str(record.get("updated_at") or ""),
        "launch_preferences": normalized,
    }


def save_launch_preferences(
    root: Path,
    config: dict[str, Any],
    payload: dict[str, Any],
    *,
    project_id: str = "",
) -> dict[str, Any]:
    normalized = normalize_launch_preferences(payload)
    path = preferences_path(root, config)
    current = load_preferences_file(path)
    projects = current.get("projects") if isinstance(current.get("projects"), dict) else {}
    key = profile_key(config, project_id)
    before = projects.get(key) if isinstance(projects.get(key), dict) else {}
    before_launch = before.get("launch") if isinstance(before.get("launch"), dict) else {}
    changed_keys = sorted(key for key in LAUNCH_PREFERENCE_FIELDS if before_launch.get(key) != normalized.get(key))
    updated_at = now_iso()
    projects[key] = {
        "profile_id": key,
        "project_id": str(project_id or ""),
        "updated_at": updated_at,
        "launch": normalized,
    }
    current["projects"] = projects
    current["updated_at"] = updated_at
    write_preferences_file(path, current)
    return {
        "profile_id": key,
        "source": "state/monitor/preferences.json",
        "updated_at": updated_at,
        "changed_keys": changed_keys,
        "launch_preferences": normalized,
    }
