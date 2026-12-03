import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.supervision.autopilot.runner import AutopilotOptions, AutopilotRunner  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402
from orchx.planning.lane_plan import LanePlanFilters, build_multilane_plan  # noqa: E402
from orchx.planning.mission_bundle import ensure_sprint_mission  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                'missions_dir = "missions"',
                "[logging]",
                'dir = "state/logs"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[codex]",
                'model = "gpt-5.5"',
                'reasoning_effort = "xhigh"',
                "[autopilot]",
                "auto_create_missing_mission = true",
                "[sprint_modules]",
                'sprint_17 = ["sample"]',
            ]
        ),
        encoding="utf-8",
    )


def write_task(root: Path) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "sample": {
                        "task_kind": "docs",
                        "owner_domain": "orchx.test",
                        "module_owner": "orchx-test-owner",
                        "status": "ready",
                        "verify_status": "pending",
                        "lane": "Dogfood Lane",
                        "goal": "Write a bounded report.",
                        "write_scope": ["docs/report.md"],
                        "forbidden_scope": ["src/**"],
                        "input_contracts": ["Use the task card as source of truth."],
                        "output_contracts": ["A report exists."],
                        "affected_tests": ["test -f docs/report.md"],
                        "acceptance": ["Only report file changes."],
                    }
                }
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def test_ensure_sprint_mission_creates_supervisor_scaffold_from_tasks(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_task(tmp_path)
    config = load_config(tmp_path)
    task = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))["tasks"]

    result = ensure_sprint_mission(
        tmp_path,
        config,
        "17",
        task,
        ["sample"],
        create=True,
        source="test-supervisor",
    )

    assert result["status"] == "created"
    mission_path = Path(result["files"][0])
    assert mission_path.name == "sprint-17-supervisor-scaffold.md"
    body = mission_path.read_text(encoding="utf-8")
    assert "sample" in body
    assert "Write a bounded report." in body
    assert "docs/report.md" in body


def test_lanes_reports_missing_sprint_mission_before_worker_launch(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_task(tmp_path)
    config = load_config(tmp_path)

    report = build_multilane_plan(
        tmp_path,
        config,
        LanePlanFilters(sprint="17"),
        parallel=1,
    )

    assert report["mission"]["status"] == "missing"
    assert report["mission"]["sprint"] == "17"
    assert report["wave"]["selected_task_ids"] == ["sample"]


def test_autopilot_dispatch_auto_creates_missing_mission_before_worker(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_task(tmp_path)
    (tmp_path / "workspace").mkdir()
    script = tmp_path / "scripts/run-worker.sh"
    script.parent.mkdir()
    script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    script.chmod(0o755)
    config = load_config(tmp_path)
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(
            label="mission-guard-test",
            sprint="17",
            skip_preflight=True,
            click_verifier_enabled=False,
            reuse_probe=False,
            shadow_refresh="off",
        ),
    )

    result = runner._dispatch(["sample"])

    assert result["status"] == "ok"
    assert result["mission_guard"]["status"] == "created"
    assert (tmp_path / "missions/sprint-17-supervisor-scaffold.md").exists()
    events = [
        json.loads(line)
        for line in (tmp_path / "state/events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(event["kind"] == "mission" and "sprint 17" in event["message"] for event in events)
