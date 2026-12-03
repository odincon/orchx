import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.planning.lane_plan import select_safe_wave  # noqa: E402


def task(**extra):
    base = {
        "status": "ready",
        "verify_status": "unknown",
        "task_kind": "test-task",
        "owner_domain": "tests",
        "module_owner": "test-suite",
        "goal": "Exercise lane planner contract.",
        "write_scope": ["src/**"],
        "forbidden_scope": ["outside/**"],
        "input_contracts": ["input"],
        "output_contracts": ["output"],
        "affected_tests": ["pytest"],
        "acceptance": ["planner result is stable"],
        "depends_on": [],
    }
    base.update(extra)
    return base


def planner_config(mode: str) -> dict:
    return {
        "governance": {"mode": mode},
        "dispatch": {
            "worker_workspace_mode": "isolated",
            "isolated_workspace_enabled": True,
            "allow_shared_worktree_parallel": False,
        },
    }


def test_autonomous_wave_does_not_serialize_on_wide_write_scope() -> None:
    tasks = {
        "task-a": task(),
        "task-b": task(),
        "task-c": task(),
        "task-d": task(),
    }

    wave = select_safe_wave(tasks, list(tasks), planner_config("autonomous"), parallel=4)

    assert wave["governance_mode"] == "autonomous"
    assert wave["selected_task_ids"] == ["task-a", "task-b", "task-c", "task-d"]
    assert wave["deferred"] == []


def test_legacy_wave_keeps_write_scope_as_runtime_lock() -> None:
    tasks = {
        "task-a": task(),
        "task-b": task(),
    }

    wave = select_safe_wave(tasks, list(tasks), planner_config("legacy"), parallel=2)

    assert wave["governance_mode"] == "legacy"
    assert wave["selected_task_ids"] == ["task-a"]
    assert wave["deferred"][0]["task_id"] == "task-b"
    assert wave["deferred"][0]["reason"] == "wave_write_scope_conflict"


def test_autonomous_wave_still_honors_explicit_conflict_scope() -> None:
    tasks = {
        "task-a": task(conflict_scope=["runtime/shared"]),
        "task-b": task(conflict_scope=["runtime/shared/file.txt"]),
        "task-c": task(conflict_scope=["runtime/other"]),
    }

    wave = select_safe_wave(tasks, list(tasks), planner_config("autonomous"), parallel=3)

    assert wave["selected_task_ids"] == ["task-a", "task-c"]
    assert wave["deferred"][0]["task_id"] == "task-b"
    assert wave["deferred"][0]["reason"] == "wave_write_scope_conflict"


def test_wave_never_selects_missing_task_card() -> None:
    wave = select_safe_wave({}, ["missing-task"], planner_config("autonomous"), parallel=1)

    assert wave["selected_task_ids"] == []
    assert wave["deferred"][0]["task_id"] == "missing-task"
    assert wave["deferred"][0]["reason"] == "missing_task_card"


def test_wave_blocks_missing_canonical_owner_fields() -> None:
    tasks = {
        "task-a": task(task_kind="", owner_domain="", module_owner=""),
    }

    wave = select_safe_wave(tasks, ["task-a"], planner_config("autonomous"), parallel=1)

    assert wave["selected_task_ids"] == []
    assert wave["deferred"][0]["task_id"] == "task-a"
    assert wave["deferred"][0]["reason"] == "contract_fields_missing"
    assert wave["deferred"][0]["missing_fields"][:3] == [
        "task_kind",
        "owner_domain",
        "module_owner",
    ]
