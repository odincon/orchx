import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.supervision.audit import build_audit_report  # noqa: E402
from orchx.supervision.autopilot.gates import build_verification_preflight, positioning_snapshot  # noqa: E402
from orchx.execution.lifecycle import build_startup_evidence, record_worker_lifecycle  # noqa: E402
from orchx.planning.lane_plan import LanePlanFilters, build_multilane_plan  # noqa: E402
from orchx.state import StateRepository  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "workspace"',
                'target = "."',
                "[autopilot]",
                'positioning_docs = ["README.md"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "workspace").mkdir()


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    state_dir = root / "state"
    state_dir.mkdir(exist_ok=True)
    normalized: dict[str, dict] = {}
    for task_id, task in tasks.items():
        normalized[task_id] = {
            "task_kind": "test",
            "owner_domain": "orchx.test",
            "module_owner": "orchx-test-owner",
            "goal": f"Test task {task_id}",
            "write_scope": ["docs/report.md"],
            "forbidden_scope": ["state/**"],
            "input_contracts": ["test input"],
            "output_contracts": ["test output"],
            "affected_tests": ["test -f docs/report.md"],
            "acceptance": ["test task completes"],
            **task,
        }
    (state_dir / "tasks.json").write_text(
        json.dumps({"tasks": normalized}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def test_positioning_docs_prefer_workspace_relative_paths(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "README.md").write_text("orchx root readme", encoding="utf-8")
    (tmp_path / "workspace/README.md").write_text("workspace readme", encoding="utf-8")
    config = StateRepository(tmp_path).load_config()

    result = positioning_snapshot(tmp_path, config, [])

    assert result["docs"][0]["path"] == str((tmp_path / "workspace/README.md").resolve())
    assert result["docs"][0]["resolved_from"] == "workspace"
    assert "workspace readme" in result["docs"][0]["preview"]


def test_verification_preflight_blocks_missing_npm_script_and_binary(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "package.json").write_text(
        json.dumps({"scripts": {"typecheck": "tsc --noEmit"}}),
        encoding="utf-8",
    )
    tasks = {
        "missing-script": {
            "affected_tests": ["npm run orchx:health"],
            "write_scope": ["docs/report.md"],
        },
        "missing-binary": {
            "affected_tests": ["npm run typecheck -- --pretty false"],
            "write_scope": ["docs/report.md"],
        },
    }

    result = build_verification_preflight(workspace, tasks)

    assert result["status"] == "blocked"
    assert result["blocked_task_ids"] == ["missing-script", "missing-binary"]
    checks = {item["task_id"]: item["checks"][0]["status"] for item in result["items"]}
    assert checks["missing-script"] == "missing_script"
    assert checks["missing-binary"] == "missing_executable"


def test_audit_expected_failure_baseline_downgrades_failure_logs() -> None:
    packet = {
        "task_id": "baseline",
        "task": {
            "status": "review",
            "verify_status": "pending",
            "goal": "Record failing baseline.",
            "acceptance": ["records missing script baseline"],
            "evidence": ["npm run orchx:health -> exit 1 (expected baseline)"],
            "expected_failures": ["Missing script", "tsc: not found"],
        },
        "boundary": {"write_scope": ["docs/report.md"], "forbidden_scope": ["src/**"]},
        "verification": {"affected_tests": ["npm run orchx:health"]},
    }
    logs = [{"tail": ['Error: Missing script: "orchx:health"', "Error: tsc: not found"]}]

    report = build_audit_report(prep_packet=packet, log_records=logs)

    assert report["summary"]["critical"] == 0
    assert report["decision_advice"] != "rework"
    assert any(item["category"] == "expected_baseline_failure" for item in report["test_integrity_findings"])


def test_audit_infers_missing_runtime_as_baseline_only_for_baseline_tasks() -> None:
    packet = {
        "task_id": "baseline",
        "task": {
            "status": "review",
            "verify_status": "pending",
            "title": "Runtime health baseline",
            "goal": "Record the current baseline without changing source code.",
            "acceptance": ["Report records current typecheck and test baseline."],
            "evidence": ["npm run orchx:health -> exit 0"],
        },
        "boundary": {"write_scope": ["docs/report.md"], "forbidden_scope": ["src/**"]},
        "verification": {"affected_tests": ["npm run orchx:health"]},
    }
    logs = [{"tail": ["sh: 1: tsc: not found", "sh: 1: jest: not found"]}]

    report = build_audit_report(prep_packet=packet, log_records=logs)

    assert report["summary"]["critical"] == 0
    assert report["decision_advice"] != "rework"
    finding = next(item for item in report["test_integrity_findings"] if item["category"] == "expected_baseline_failure")
    assert finding["details"]["inferred_expected_missing_runtime_count"] == 2


def test_audit_downgrades_declared_missing_tooling_for_source_task() -> None:
    packet = {
        "task_id": "source-task",
        "task": {
            "status": "review",
            "verify_status": "pending",
            "title": "Real source code dogfood",
            "goal": "Modify a source utility and record tooling limitations honestly.",
            "acceptance": ["Source file changed", "Tooling availability is recorded."],
            "input_contracts": [
                "If Jest/TypeScript commands cannot run because dependencies are absent, record that as tooling evidence."
            ],
            "evidence": [
                "node_modules missing; Jest and TypeScript executables are unavailable",
                "npm run orchx:health -> exit 0",
            ],
        },
        "boundary": {"write_scope": ["src/lib/utils.ts", "src/lib/utils.test.ts"], "forbidden_scope": ["docs/**"]},
        "verification": {"affected_tests": ["npm run orchx:health"]},
    }
    logs = [{"tail": ["sh: 1: jest: not found", "sh: 1: tsc: not found"]}]

    report = build_audit_report(prep_packet=packet, log_records=logs)

    assert report["summary"]["critical"] == 0
    assert report["decision_advice"] != "rework"
    finding = next(item for item in report["test_integrity_findings"] if item["category"] == "expected_baseline_failure")
    assert finding["details"]["inferred_expected_missing_runtime_count"] == 2


def test_audit_warns_when_write_scope_contains_forbidden_subscope() -> None:
    packet = {
        "task_id": "frontend-surface",
        "task": {
            "status": "review",
            "verify_status": "pending",
            "goal": "Update frontend surfaces.",
            "acceptance": ["npm run build passes"],
            "evidence": ["npm run build passed"],
        },
        "boundary": {
            "write_scope": ["app-ui/src/**"],
            "forbidden_scope": ["app-backend/**", "app-ui/src/**/internal/**"],
            "input_contracts": ["existing app-facing contracts"],
        },
        "verification": {"affected_tests": ["npm run build"]},
    }

    report = build_audit_report(prep_packet=packet)

    assert report["summary"]["critical"] == 0
    assert any(
        item["severity"] == "warning"
        and item["message"] == "write_scope contains a forbidden sub-scope; enforce the exclusion during review."
        for item in report["contract_boundary_findings"]
    )


def test_audit_keeps_exact_forbidden_write_scope_critical() -> None:
    packet = {
        "task_id": "bad-scope",
        "task": {
            "status": "review",
            "verify_status": "pending",
            "goal": "Update private internals.",
            "acceptance": ["pytest passes"],
            "evidence": ["pytest passed"],
        },
        "boundary": {
            "write_scope": ["src/internal/**"],
            "forbidden_scope": ["src/internal/**"],
            "input_contracts": ["public contract"],
        },
        "verification": {"affected_tests": ["pytest -q"]},
    }

    report = build_audit_report(prep_packet=packet)

    assert report["summary"]["critical"] >= 1
    assert any(
        item["severity"] == "critical" and item["message"] == "write_scope overlaps forbidden_scope."
        for item in report["contract_boundary_findings"]
    )


def test_rejected_tasks_are_not_claimable_without_explicit_unblock(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "config.toml").write_text(
        (tmp_path / "config.toml").read_text(encoding="utf-8")
        + "\n[profile]\ndefault_sprint = 1\n[sprint_modules]\nsprint_1 = [\"rejected-task\", \"ready-task\"]\n",
        encoding="utf-8",
    )
    write_tasks(
        tmp_path,
        {
            "rejected-task": {
                "status": "rejected",
                "verify_status": "failing",
                "lane": "source",
                "goal": "Rejected task",
                "write_scope": ["src/a.ts"],
                "forbidden_scope": ["dist/**"],
                "input_contracts": ["existing contract"],
                "output_contracts": ["no change"],
                "affected_tests": ["npm test"],
                "acceptance": ["blocked until supervisor unblocks"],
            },
            "ready-task": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "docs",
                "goal": "Ready task",
                "write_scope": ["docs/report.md"],
                "forbidden_scope": ["src/**"],
                "input_contracts": ["existing docs"],
                "output_contracts": ["updated report"],
                "affected_tests": ["test -f docs/report.md"],
                "acceptance": ["report exists"],
            },
        },
    )
    config = StateRepository(tmp_path).load_config()

    plan = build_multilane_plan(tmp_path, config, LanePlanFilters(sprint="1"), parallel=2)

    by_id = {item["id"]: item for item in plan["tasks"]}
    assert by_id["rejected-task"]["claimable"] is False
    assert by_id["ready-task"]["claimable"] is True
    assert "rejected-task" not in plan["wave"]["selected_task_ids"]
    assert "ready-task" in plan["wave"]["selected_task_ids"]


def test_audit_keeps_missing_runtime_critical_for_non_baseline_tasks() -> None:
    packet = {
        "task_id": "feature",
        "task": {
            "status": "review",
            "verify_status": "pending",
            "goal": "Implement the feature and pass the verification command.",
            "acceptance": ["Verification command passes."],
            "evidence": ["npm run typecheck -> exit 127"],
        },
        "boundary": {"write_scope": ["src/app.py"], "forbidden_scope": []},
        "verification": {"affected_tests": ["npm run typecheck"]},
    }
    logs = [{"tail": ["sh: 1: tsc: not found"]}]

    report = build_audit_report(prep_packet=packet, log_records=logs)

    assert report["summary"]["critical"] == 1
    assert report["decision_advice"] == "rework"


def test_worker_evidence_reports_write_scope_artifact_presence(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace/docs").mkdir()
    report = tmp_path / "workspace/docs/report.md"
    report.write_text("done", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "artifact": {
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-artifact",
                "write_scope": ["docs/report.md"],
            }
        },
    )
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-artifact",
        task_id="artifact",
        status="prompt_accepted",
        payload={"prompt_sent_at": datetime.now(UTC).isoformat()},
    )

    evidence = build_startup_evidence(tmp_path, "worker-artifact")

    artifacts = evidence["write_scope_artifacts"]
    assert artifacts["available"] is True
    assert artifacts["existing_count"] == 1
    assert artifacts["paths"][0]["exists"] is True


def test_alert_when_artifact_changed_but_worker_not_in_review(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace/docs").mkdir()
    report = tmp_path / "workspace/docs/report.md"
    report.write_text("done", encoding="utf-8")
    now = datetime.now(UTC)
    written_at = now - timedelta(minutes=3)
    heartbeat_at = now - timedelta(seconds=90)
    os.utime(report, (written_at.timestamp(), written_at.timestamp()))
    write_tasks(
        tmp_path,
        {
            "artifact": {
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-artifact",
                "write_scope": ["docs/report.md"],
                "claimed_at": (now - timedelta(minutes=20)).isoformat(),
                "updated_at": (now - timedelta(minutes=20)).isoformat(),
                "heartbeat_at": heartbeat_at.isoformat(),
                "lease_expires_at": (now + timedelta(minutes=5)).isoformat(),
            }
        },
    )
    repo = StateRepository(tmp_path)
    task = repo.load_tasks()[0]

    alert = repo.build_write_scope_artifact_pending_review_alert(task, now, 60)

    assert alert is not None
    assert alert["category"] == "write_scope_artifact_pending_review"
