import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.cli import main  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402
from orchx.planning.planning_agent import PlanningRunOptions, PlanningRunner, planning_status  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "workspace"',
                'target = "."',
                "[sprint_modules]",
                'sprint_1 = ["s1-blocked", "s1-review", "s1-ready", "s1-done"]',
                "",
            ]
        ),
        encoding="utf-8",
    )


def write_tasks(root: Path) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "s1-blocked": {
                        "priority": "P0",
                        "status": "blocked",
                        "verify_status": "blocked_environment_recorded",
                        "title": "Runtime provider is unavailable",
                        "goal": "Keep the user-visible runtime path honest.",
                        "write_scope": ["src/runtime.py"],
                        "acceptance": ["blocked is recorded as blocked"],
                        "blocked_reason": "provider unavailable",
                    },
                    "s1-review": {
                        "priority": "P1",
                        "status": "review",
                        "verify_status": "pending",
                        "title": "Review browser evidence",
                        "write_scope": ["docs/evidence.md"],
                        "acceptance": ["screenshot and report are present"],
                        "evidence": ["worker: report written", "pre_approval: patch_shape=blocked critical=1 warnings=0"],
                    },
                    "s1-ready": {
                        "priority": "P1",
                        "status": "ready",
                        "verify_status": "pending",
                        "title": "Implement bounded UI fix",
                        "write_scope": ["src/ui.py"],
                        "acceptance": ["UI path is stable"],
                    },
                    "s1-done": {
                        "priority": "P1",
                        "status": "verified",
                        "verify_status": "verified",
                        "title": "Done task",
                        "write_scope": ["src/done.py"],
                        "evidence": ["pytest passed"],
                    },
                    "other": {
                        "status": "ready",
                        "title": "Out of selected sprint",
                        "write_scope": ["src/other.py"],
                    },
                }
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def test_planning_runner_writes_decision_record_without_mutating_tasks(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    patch_report = tmp_path / "state/runs/s1-ready/1/patch_shape_report.json"
    patch_report.parent.mkdir(parents=True)
    patch_report.write_text(
        json.dumps({"status": "blocked", "critical_count": 1, "warning_count": 0}),
        encoding="utf-8",
    )
    before = (tmp_path / "state/tasks.json").read_text(encoding="utf-8")

    runner = PlanningRunner(
        tmp_path,
        load_config(tmp_path),
        PlanningRunOptions(
            label="handoff",
            objective="ship internal test with honest runtime blockers",
            sprint="1",
            budget_hours=1,
            run_id="plan-1",
        ),
    )
    payload = runner.run()

    assert payload["status"] == "completed"
    assert payload["recommendation"]["path"] == "resolve_blockers"
    assert payload["summary"]["blocked"] == 1
    assert payload["summary"]["needs_supervisor_review"] == 1
    assert payload["summary"]["ready_for_worker"] == 1
    assert payload["next_wave"][0]["task_id"] == "s1-blocked"
    assert any(item["kind"] == "patch_shape_gate" for item in payload["risk_register"])
    assert any(
        item["task_id"] == "s1-ready" and item["patch_shape_status"] == "blocked"
        for item in payload["task_digest"]
    )
    assert (tmp_path / "state/planning/runs/plan-1.json").is_file()
    assert (tmp_path / "state/planning/reports/plan-1.md").is_file()
    assert (tmp_path / "state/tasks.json").read_text(encoding="utf-8") == before


def test_cli_planning_run_status_and_report(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "planning",
            "run",
            "--sprint",
            "1",
            "--objective",
            "internal test freeze",
            "--run-id",
            "plan-cli",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["run_id"] == "plan-cli"
    assert payload["role"] == "user_proxy_strategy"

    assert main(["--root", str(tmp_path), "planning", "status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["run_id"] == "plan-cli"
    assert planning_status(tmp_path, load_config(tmp_path))["running"] is False

    assert main(["--root", str(tmp_path), "planning", "report", "--path"]) == 0
    report_path = Path(capsys.readouterr().out.strip())
    assert report_path.is_file()
    assert "Planning Run" in report_path.read_text(encoding="utf-8")
