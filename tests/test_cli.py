import json
import re
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import orchx.cli as cli  # noqa: E402
import orchx.execution.preflight as preflight  # noqa: E402
from orchx.supervision.autopilot.gates import run_click_verifier_agent  # noqa: E402
from orchx.supervision.autopilot.options import AutopilotOptions  # noqa: E402
from orchx.supervision.autopilot.runner import AutopilotRunner  # noqa: E402
from orchx.cli import main  # noqa: E402
from orchx.execution.lifecycle import record_worker_lifecycle  # noqa: E402
from orchx.state import StateRepository  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[logging]",
                'dir = "state/logs"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[shadow]",
                'root = "state/shadow"',
                'index_file = "index.json"',
                "[codex]",
                'model = "gpt-5.5"',
                'reasoning_effort = "xhigh"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    missions = root / "missions"
    missions.mkdir()
    (missions / "sprint-1-test.md").write_text("# Test mission\n", encoding="utf-8")


def allow_shared_worktree_parallel(root: Path) -> None:
    with (root / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("\n[dispatch]\nallow_shared_worktree_parallel = true\n")


def use_legacy_governance(root: Path) -> None:
    with (root / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write('\n[governance]\nmode = "legacy"\n')


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    state_dir = root / "state"
    state_dir.mkdir()
    normalized: dict[str, dict] = {}
    for task_id, task in tasks.items():
        record = dict(task)
        no_contract_defaults = bool(record.pop("_no_contract_defaults", False))
        record.setdefault("task_kind", "test-task")
        record.setdefault("owner_domain", "tests")
        record.setdefault("module_owner", "test-suite")
        if not no_contract_defaults:
            record.setdefault("goal", "Exercise OrchX dispatch through a complete task contract.")
            record.setdefault("forbidden_scope", ["outside/**"])
            record.setdefault("input_contracts", ["input contract"])
            record.setdefault("output_contracts", ["output contract"])
            record.setdefault("affected_tests", ["pytest -q"])
            record.setdefault("acceptance", ["expected dispatch behavior is preserved"])
        normalized[task_id] = record
    (state_dir / "tasks.json").write_text(
        json.dumps({"tasks": normalized}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def test_config_validate_accepts_schema_and_rejects_misplaced_sprint(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)

    assert main(["--root", str(tmp_path), "config", "validate", "--json"]) == 0
    valid = json.loads(capsys.readouterr().out)
    assert valid["status"] == "ok"

    config_path = tmp_path / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'dir = "state/logs"',
            'dir = "state/logs"\nsprint_83 = ["misplaced-task"]',
        ),
        encoding="utf-8",
    )

    assert main(["--root", str(tmp_path), "config", "validate", "--json"]) == 1
    invalid = json.loads(capsys.readouterr().out)
    assert invalid["status"] == "invalid"
    assert invalid["errors"][0]["path"] == "logging.sprint_83"


REGISTER_MISSION = """# Sprint 318

### `demo-s318-audit`

Task kind: `audit`
Owner domain: `supervision`
Module owner: `test-suite`
Lane: `audit`

Write scope:
- `README.md`

Read scope:
- `src/**`

Forbidden scope:
- `dist/**`

Goal:
- Register a durable audit card.

Acceptance:
- Audit task is registered.
"""


def write_register_repo(root: Path) -> Path:
    write_config(root)
    with (root / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write(
            '\n[mission_registration]\n'
            'affected_test_rules = [{ name = "readme", match_any = ["README.md"], '
            'command = "test -f README.md" }]\n'
        )
    (root / "workspace").mkdir()
    (root / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    write_tasks(root, {})
    mission_dir = root / "missions"
    mission = mission_dir / "sprint-318-register-demo.md"
    mission.write_text(REGISTER_MISSION, encoding="utf-8")
    return mission


def test_register_mission_file_updates_config_and_tasks(tmp_path: Path, capsys) -> None:
    mission = write_register_repo(tmp_path)

    exit_code = main(["--root", str(tmp_path), "register", str(mission), "--json"])
    payload = json.loads(capsys.readouterr().out)

    config = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
    tasks = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))["tasks"]
    assert exit_code == 0
    assert config["sprint_modules"]["sprint_318"] == ["demo-s318-audit"]
    assert payload["config_updated"] is True
    assert payload["added_to_config_task_ids"] == ["demo-s318-audit"]
    assert payload["applied_task_ids"] == ["demo-s318-audit"]
    assert sorted(tasks) == ["demo-s318-audit"]


def test_reg_alias_dry_run_does_not_write_config_tasks_or_events(tmp_path: Path, capsys) -> None:
    mission = write_register_repo(tmp_path)
    before_config = (tmp_path / "config.toml").read_text(encoding="utf-8")
    before_tasks = (tmp_path / "state/tasks.json").read_text(encoding="utf-8")

    exit_code = main(["--root", str(tmp_path), "reg", str(mission), "--dry-run", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["dry_run"] is True
    assert payload["would_add_to_config_task_ids"] == ["demo-s318-audit"]
    assert (tmp_path / "config.toml").read_text(encoding="utf-8") == before_config
    assert (tmp_path / "state/tasks.json").read_text(encoding="utf-8") == before_tasks
    assert not (tmp_path / "state/events.jsonl").exists()


def test_register_numeric_sprint_does_not_auto_configure_mission_tasks(tmp_path: Path, capsys) -> None:
    write_register_repo(tmp_path)

    exit_code = main(["--root", str(tmp_path), "register", "318", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["status"] == "noop"
    assert payload["unconfigured_mission_task_ids"] == ["demo-s318-audit"]
    assert "sprint_modules" not in tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))


def test_register_no_config_update_fails_for_unconfigured_mission_file(tmp_path: Path, capsys) -> None:
    mission = write_register_repo(tmp_path)

    exit_code = main(["--root", str(tmp_path), "register", str(mission), "--no-config-update"])
    captured = capsys.readouterr()

    assert exit_code == 1
    assert "not configured in sprint_modules" in captured.err
    assert "sprint_modules" not in tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))


def test_register_mission_file_can_include_lanes_report(tmp_path: Path, capsys) -> None:
    mission = write_register_repo(tmp_path)

    exit_code = main(["--root", str(tmp_path), "register", str(mission), "--lanes", "--parallel", "1", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["lanes"]["filters"]["sprint"] == "318"
    assert "demo-s318-audit" in {item["id"] for item in payload["lanes"]["tasks"]}


def test_doctor_exec_smoke_reports_local_codex_probe(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()

    monkeypatch.setattr(cli, "inspect_local_codex", lambda: {"version": "codex-test", "codex_path": "/bin/codex"})

    def fake_smoke(workspace: Path, config: dict, *, timeout: float) -> dict:
        return {
            "available": True,
            "workspace": str(workspace),
            "classification": "ok",
            "elapsed_seconds": 0.01,
            "detail": "codex exec returned the expected token",
        }

    monkeypatch.setattr(cli, "run_codex_exec_smoke", fake_smoke)

    exit_code = main(["--root", str(tmp_path), "doctor", "--exec-smoke", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["local_exec_smoke"]["available"] is True
    assert payload["local_exec_smoke"]["workspace"] == str((tmp_path / "workspace").resolve())


def test_run_codex_exec_smoke_reports_missing_codex(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(preflight.shutil, "which", lambda name: None)

    result = preflight.run_codex_exec_smoke(tmp_path, {}, timeout=1.0)

    assert result["available"] is False
    assert result["classification"] == "codex_missing"


def test_doctor_exec_smoke_failure_returns_nonzero(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(cli, "inspect_local_codex", lambda: {"version": "codex-test", "codex_path": "/bin/codex"})
    monkeypatch.setattr(
        cli,
        "run_codex_exec_smoke",
        lambda workspace, config, *, timeout: {
            "available": False,
            "workspace": str(workspace),
            "classification": "auth_unavailable",
            "detail": "not authenticated",
        },
    )

    exit_code = main(["--root", str(tmp_path), "doctor", "--exec-smoke"])

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "[local_exec_smoke]" in output
    assert "classification: auth_unavailable" in output


def test_workflow_show_defaults_to_idle(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)

    exit_code = main(["--root", str(tmp_path), "workflow", "show", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["state"] == "idle"
    assert payload["valid"] is True
    assert payload["path"] == str(tmp_path / "state" / "workflow.json")


def test_workflow_set_persists_state_and_status_exposes_it(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path, {})

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "workflow",
            "set",
            "dispatching",
            "--note",
            "starting worker wave",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["state"] == "dispatching"
    assert payload["note"] == "starting worker wave"

    exit_code = main(["--root", str(tmp_path), "status", "--json"])
    snapshot = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert snapshot["workflow"]["state"] == "dispatching"
    assert snapshot["workflow"]["note"] == "starting worker wave"


def test_cli_task_approve_mutates_through_state_repository(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["pytest passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "task", "sample", "approve", "--evidence", "supervisor approved"])

    assert exit_code == 0
    assert "status=verified" in capsys.readouterr().out
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["sample"]["status"] == "verified"
    assert saved["tasks"]["sample"]["verify_status"] == "verified"
    assert saved["tasks"]["sample"]["evidence"] == ["pytest passed", "supervisor approved"]


def test_cli_task_supersede_closes_with_evidence(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "blocked",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": [],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "task",
            "sample",
            "supersede",
            "--reason",
            "replaced by broader audit",
            "--superseded-by",
            "broader-audit",
            "--evidence",
            "supervisor: broader-audit verified",
        ]
    )

    assert exit_code == 0
    assert "status=superseded" in capsys.readouterr().out
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["sample"]["status"] == "superseded"
    assert saved["tasks"]["sample"]["verify_status"] == "superseded"
    assert saved["tasks"]["sample"]["superseded_by"] == "broader-audit"
    assert saved["tasks"]["sample"]["evidence"] == ["supervisor: broader-audit verified"]


def test_cli_task_request_changes_returns_review_task_to_ready(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["node --check passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "task", "sample", "request_changes", "--reason", "tighten boundary"])

    assert exit_code == 0
    assert "status=ready" in capsys.readouterr().out
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["sample"]["status"] == "ready"
    assert saved["tasks"]["sample"]["verify_status"] == "changes_requested"
    assert saved["tasks"]["sample"]["changes_requested_reason"] == "tighten boundary"


def test_cli_task_request_changes_records_structured_repair_contract(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config/verification-commands.json").write_text(
        json.dumps(
            {
                "commands": [
                    {
                        "id": "owner_scan_routes_check",
                        "cwd": ".",
                        "timeout_seconds": 5,
                        "argv_template": ["python3", "-c", "print('ok')"],
                        "owner_domain": "tests",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["node --check passed"],
                "write_scope": ["app-backend/owners/scan_routes.py"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "task",
            "sample",
            "request_changes",
            "--reason",
            "remove compatibility text",
            "--blocking-reason",
            "scan_routes.py still advertises forward compatibility",
            "--allowed-path",
            "app-backend/owners/scan_routes.py",
            "--forbidden-pattern",
            "app-backend/owners/scan_routes.py::compatibility",
            "--verify-cmd-id",
            "owner_scan_routes_check",
        ]
    )

    assert exit_code == 0
    assert "status=ready" in capsys.readouterr().out
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    request = saved["tasks"]["sample"]["change_requests"][-1]
    assert request["allowed_paths"] == ["app-backend/owners/scan_routes.py"]
    assert request["forbidden_patterns"] == [
        {
            "path": "app-backend/owners/scan_routes.py",
            "operator": "regex_search",
            "value": "compatibility",
            "required": False,
            "legacy": True,
        }
    ]
    assert request["verification_command_ids"] == ["owner_scan_routes_check"]
    assert request["blocking_reason"] == "scan_routes.py still advertises forward compatibility"


def test_cli_task_request_changes_rejects_freeform_verify_cmd(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "task",
            "sample",
            "request_changes",
            "--reason",
            "no free shell",
            "--verify-cmd",
            "python -c 'print(1)'",
        ]
    )

    assert exit_code == 1
    assert "--verify-cmd is not allowed" in capsys.readouterr().err


def test_cli_intervention_send_and_resolve(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "in_progress",
                "verify_status": "pending",
                "owner": "worker-sample",
                "write_scope": ["README.md"],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "intervention",
            "send",
            "sample",
            "--message",
            "Answer supervisor question.",
            "--response-required",
            "--json",
        ]
    )
    item = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert item["response_required"] is True

    exit_code = main(["--root", str(tmp_path), "intervention", "resolve", "sample", item["id"], "--json"])
    resolved = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert resolved["status"] == "resolved"


def test_cli_agent_create_and_heartbeat(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "agent",
            "create",
            "backend-agent",
            "--role",
            "executor",
            "--domain",
            "backend",
            "--capability",
            "patch",
            "--json",
        ]
    )
    agent = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert agent["agent_kind"] == "persistent_lane_agent"
    assert agent["domain"] == "backend"

    exit_code = main(["--root", str(tmp_path), "agent", "heartbeat", "backend-agent", "--status", "idle", "--json"])
    updated = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert updated["heartbeat_at"]


def test_cli_knowledge_search_builds_default_index(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "README.md").write_text("# Runtime Notes\n\nPersistent agent lease and intervention mailbox.\n", encoding="utf-8")

    exit_code = main(["--root", str(tmp_path), "knowledge", "search", "agent intervention", "--json"])
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert result["matches"]
    assert result["matches"][0]["path"] == "README.md"


def test_cli_task_review_after_changes_requested_resets_verify_pending(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "in_progress",
                "verify_status": "changes_requested",
                "owner": "worker-sample",
                "evidence": ["previous evidence"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "task", "sample", "review", "--evidence", "node --check passed"])

    assert exit_code == 0
    assert "status=review" in capsys.readouterr().out
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["sample"]["status"] == "review"
    assert saved["tasks"]["sample"]["verify_status"] == "pending"


def test_dispatch_wave_plan_defers_same_wave_write_scope_conflict(tmp_path: Path) -> None:
    write_config(tmp_path)
    allow_shared_worktree_parallel(tmp_path)
    write_tasks(
        tmp_path,
        {
            "os": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "OS Lane",
                "write_scope": ["app-ui/src/os"],
                "conflict_scope": ["app-ui/src/os"],
                "depends_on": [],
            },
            "os-overlap": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "OS Lane",
                "write_scope": ["app-ui/src/os/contracts/runtime.ts"],
                "conflict_scope": ["app-ui/src/os/contracts/runtime.ts"],
                "depends_on": [],
            },
            "admin": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "Admin Lane",
                "write_scope": ["app-ui/admin"],
                "depends_on": [],
            },
        },
    )

    plan = cli.build_dispatch_wave_plan(
        tmp_path,
        cli.load_config(tmp_path),
        ["os", "os-overlap", "admin"],
        parallel=3,
    )

    assert plan["selected_modules"] == ["os", "admin"]
    assert plan["deferred"][0]["module"] == "os-overlap"
    assert plan["deferred"][0]["reason"] == "wave_write_scope_conflict"
    assert plan["deferred"][0]["conflict_task"] == "os"


def test_dispatch_wave_plan_uses_conflict_scope_for_parallel_selection(tmp_path: Path) -> None:
    write_config(tmp_path)
    allow_shared_worktree_parallel(tmp_path)
    write_tasks(
        tmp_path,
        {
            "studio": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "UI Lane",
                "write_scope": ["app-ui/src/**"],
                "conflict_scope": ["app-ui/src/apps/builtin/studio/**"],
                "depends_on": [],
            },
            "notes": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "UI Lane",
                "write_scope": ["app-ui/src/**"],
                "conflict_scope": ["app-ui/src/apps/builtin/notes/**"],
                "depends_on": [],
            },
        },
    )

    plan = cli.build_dispatch_wave_plan(
        tmp_path,
        cli.load_config(tmp_path),
        ["studio", "notes"],
        parallel=2,
    )

    assert plan["selected_modules"] == ["studio", "notes"]
    assert plan["deferred"] == []


def test_autopilot_supervisor_approves_structured_sync_back_scope_request(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "failed",
                "verify_status": "pending",
                "write_scope": ["docs/**"],
                "forbidden_scope": ["secrets/**"],
                "depends_on": [],
                "scope_expansion_requests": [
                    {
                        "id": "scope-1",
                        "status": "pending",
                        "paths": ["src/app.py"],
                        "reason": "isolated sync-back blocked",
                        "details": {
                            "source": "isolated_sync_back",
                            "changed_paths": ["src/app.py"],
                            "recommended_paths": ["src/app.py"],
                            "forbidden_hits": [],
                        },
                    }
                ],
            }
        },
    )
    runner = AutopilotRunner(
        tmp_path,
        cli.load_config(tmp_path),
        AutopilotOptions(task_ids=["sample"], dry_run=False),
    )

    decisions = runner._supervisor_scope_decisions(["sample"])
    saved = StateRepository(tmp_path).get_task("sample")

    assert decisions[0]["decision"] == "approve"
    assert saved["status"] == "ready"
    assert "src/app.py" in saved["write_scope"]
    assert saved["scope_expansion_requests"][0]["status"] == "approved"


def test_dispatch_wave_plan_treats_review_task_as_write_scope_reserved(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "pending-review": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-pending-review",
                "evidence": ["worker finished; verifier not done"],
                "write_scope": ["app-ui/src/apps/builtin/studio/App.tsx"],
                "conflict_scope": ["app-ui/src/apps/builtin/studio/App.tsx"],
                "depends_on": [],
            },
            "candidate": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["app-ui/src/apps/builtin/studio"],
                "conflict_scope": ["app-ui/src/apps/builtin/studio"],
                "depends_on": [],
            },
        },
    )

    plan = cli.build_dispatch_wave_plan(
        tmp_path,
        cli.load_config(tmp_path),
        ["candidate"],
        parallel=2,
    )

    assert plan["selected_modules"] == []
    assert plan["deferred"][0]["module"] == "candidate"
    assert plan["deferred"][0]["reason"] == "active_write_scope_conflict"
    assert plan["deferred"][0]["conflict_task"] == "pending-review"


def full_task(*, lane: str, write_scope: list[str], depends_on: list[str] | None = None) -> dict:
    return {
        "status": "ready",
        "verify_status": "pending",
        "lane": lane,
        "goal": "Change a bounded module through its public contract.",
        "write_scope": write_scope,
        "forbidden_scope": ["outside/**"],
        "input_contracts": ["input contract"],
        "output_contracts": ["output contract"],
        "affected_tests": ["pytest -q"],
        "acceptance": ["tests pass"],
        "depends_on": depends_on or [],
    }


def test_lanes_command_reports_contract_gaps_without_launching_workers(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    use_legacy_governance(tmp_path)
    allow_shared_worktree_parallel(tmp_path)
    write_tasks(
        tmp_path,
        {
            "os": full_task(lane="OS Lane", write_scope=["app-ui/src/os"]),
            "thin": {
                "_no_contract_defaults": True,
                "status": "ready",
                "verify_status": "pending",
                "lane": "Studio Lane",
                "goal": "Too thin to safely dispatch.",
                "write_scope": ["app-ui/src/apps/builtin/studio"],
                "acceptance": ["some check"],
                "depends_on": [],
            },
        },
    )

    exit_code = main(["--root", str(tmp_path), "lanes", "--task-id", "os", "--task-id", "thin", "--parallel", "2"])

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "multi-lane plan:" in out
    assert "selected=os" in out
    assert "thin: forbidden_scope, input_contracts, output_contracts, affected_tests" in out
    assert "thin: contract_fields_missing" in out


def test_lanes_json_reports_same_wave_write_scope_conflict(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    use_legacy_governance(tmp_path)
    allow_shared_worktree_parallel(tmp_path)
    write_tasks(
        tmp_path,
        {
            "os": full_task(lane="OS Lane", write_scope=["app-ui/src/os"]),
            "os-contract": full_task(lane="Architecture Lane", write_scope=["app-ui/src/os/contracts/runtime.ts"]),
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "lanes",
            "--task-id",
            "os",
            "--task-id",
            "os-contract",
            "--parallel",
            "2",
            "--json",
        ]
    )

    assert exit_code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["wave"]["selected_task_ids"] == ["os"]
    assert report["wave"]["deferred"][0]["task_id"] == "os-contract"
    assert report["wave"]["deferred"][0]["reason"] == "wave_write_scope_conflict"
    assert report["write_scope_conflicts"][0]["left_task"] == "os"
    assert report["write_scope_conflicts"][0]["right_task"] == "os-contract"


def test_lanes_json_blocks_task_when_write_scope_overlaps_own_forbidden_scope(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "bad-scope": full_task(
                lane="Audit Lane",
                write_scope=["app-backend/docs/report.md"],
            )
            | {"forbidden_scope": ["app-backend/docs/**"]},
        },
    )

    exit_code = main(["--root", str(tmp_path), "lanes", "--task-id", "bad-scope", "--parallel", "1", "--json"])

    assert exit_code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["wave"]["selected_task_ids"] == []
    assert report["wave"]["deferred"][0]["task_id"] == "bad-scope"
    assert report["wave"]["deferred"][0]["reason"] == "write_scope_forbidden_scope_conflict"
    assert report["scope_contract_conflicts"][0]["task_id"] == "bad-scope"
    assert report["scope_contract_conflicts"][0]["write_scope"] == "app-backend/docs/report.md"
    assert report["scope_contract_conflicts"][0]["forbidden_scope"] == "app-backend/docs/**"


def test_dispatch_wave_plan_caps_parallel_on_shared_worktree_by_default(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "os": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "OS Lane",
                "write_scope": ["app-ui/src/os"],
                "depends_on": [],
            },
            "admin": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "Admin Lane",
                "write_scope": ["app-ui/admin"],
                "depends_on": [],
            },
        },
    )

    plan = cli.build_dispatch_wave_plan(
        tmp_path,
        cli.load_config(tmp_path),
        ["os", "admin"],
        parallel=2,
    )

    assert plan["selected_modules"] == ["os"]
    assert plan["effective_parallel"] == 1
    assert plan["parallel_safety"]["reason"] == "shared_worktree_parallel_disabled"
    assert plan["deferred"][0]["module"] == "admin"
    assert plan["deferred"][0]["reason"] == "shared_worktree_parallel_disabled"


def test_dispatch_wave_plan_does_not_trust_isolated_mode_without_runtime(tmp_path: Path) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("\n[dispatch]\nworker_workspace_mode = \"isolated\"\n")
    write_tasks(
        tmp_path,
        {
            "os": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "OS Lane",
                "write_scope": ["app-ui/src/os"],
                "depends_on": [],
            },
            "admin": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "Admin Lane",
                "write_scope": ["app-ui/admin"],
                "depends_on": [],
            },
        },
    )

    plan = cli.build_dispatch_wave_plan(
        tmp_path,
        cli.load_config(tmp_path),
        ["os", "admin"],
        parallel=2,
    )

    assert plan["selected_modules"] == ["os"]
    assert plan["effective_parallel"] == 1
    assert plan["parallel_safety"]["worker_workspace_mode"] == "isolated"
    assert plan["parallel_safety"]["isolated_workspace_enabled"] is False
    assert plan["parallel_safety"]["isolated_worktree_parallel_enabled"] is False
    assert plan["parallel_safety"]["reason"] == "isolated_workspace_runtime_not_enabled"
    assert plan["deferred"][0]["module"] == "admin"
    assert plan["deferred"][0]["reason"] == "isolated_workspace_runtime_not_enabled"


def test_dispatch_wave_plan_allows_isolated_parallel_only_when_runtime_enabled(tmp_path: Path) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[dispatch]\n"
            "worker_workspace_mode = \"isolated\"\n"
            "isolated_worktree_enabled = true\n"
        )
    write_tasks(
        tmp_path,
        {
            "os": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "OS Lane",
                "write_scope": ["app-ui/src/os"],
                "depends_on": [],
            },
            "admin": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "Admin Lane",
                "write_scope": ["app-ui/admin"],
                "depends_on": [],
            },
        },
    )

    plan = cli.build_dispatch_wave_plan(
        tmp_path,
        cli.load_config(tmp_path),
        ["os", "admin"],
        parallel=2,
    )

    assert plan["selected_modules"] == ["os", "admin"]
    assert plan["effective_parallel"] == 2
    assert plan["parallel_safety"]["isolated_workspace_enabled"] is True
    assert plan["parallel_safety"]["isolated_worktree_parallel_enabled"] is True
    assert plan["parallel_safety"]["reason"] == ""
    assert plan["deferred"] == []


def test_dispatch_wave_plan_allows_isolated_workspace_parallel_when_enabled(tmp_path: Path) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[dispatch]\n"
            "worker_workspace_mode = \"isolated\"\n"
            "isolated_workspace_enabled = true\n"
            "isolated_workspace_strategy = \"copy\"\n"
        )
    write_tasks(
        tmp_path,
        {
            "os": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "OS Lane",
                "write_scope": ["app-ui/src/os"],
                "depends_on": [],
            },
            "admin": {
                "status": "ready",
                "verify_status": "pending",
                "lane": "Admin Lane",
                "write_scope": ["app-ui/admin"],
                "depends_on": [],
            },
        },
    )

    plan = cli.build_dispatch_wave_plan(
        tmp_path,
        cli.load_config(tmp_path),
        ["os", "admin"],
        parallel=2,
    )

    assert plan["selected_modules"] == ["os", "admin"]
    assert plan["effective_parallel"] == 2
    assert plan["parallel_safety"]["isolated_workspace_enabled"] is True
    assert plan["parallel_safety"]["isolated_workspace_strategy"] == "copy"
    assert plan["parallel_safety"]["reason"] == ""


def test_dispatch_fails_fast_when_sprint_mission_is_missing(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": full_task(lane="Architecture Lane", write_scope=["README.md"]),
        },
    )

    exit_code = main(["--root", str(tmp_path), "dispatch", "--sprint", "99", "--module", "sample", "--dry-run"])

    assert exit_code == 1
    assert "missing mission file for sprint 99" in capsys.readouterr().err


def test_cli_prep_includes_retry_packet_and_current_attempt_evidence(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "changes_requested",
                "owner": "worker-sample",
                "goal": "Keep contract shape stable.",
                "acceptance": ["contract probe passes"],
                "evidence": ["attempt 1: build passed but probe failed"],
                "attempt": 2,
                "attempts": [
                    {
                        "attempt": 1,
                        "status": "changes_requested",
                        "evidence": ["attempt 1: build passed but probe failed"],
                        "changes_requested_reason": "backend emits agent_session only",
                    },
                    {
                        "attempt": 2,
                        "status": "claimed",
                        "evidence": [],
                    },
                ],
                "change_requests": [
                    {
                        "id": "cr-1",
                        "attempt": 1,
                        "status": "open",
                        "reason": "backend emits agent_session only",
                        "requested_at": "2026-04-28T00:00:00+00:00",
                    }
                ],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "prep", "sample", "--json"])
    packet = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert packet["task"]["retry"]["is_retry"] is True
    assert packet["task"]["retry"]["reason"] == "backend emits agent_session only"
    assert packet["task"]["attempt"] == 2
    assert packet["task"]["current_attempt"]["attempt"] == 2
    assert packet["task"]["current_attempt_evidence"] == []
    assert "point-by-point response" in packet["verification"]["retry_required"][0]


def test_cli_task_append_evidence_keeps_current_review_state(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["worker evidence"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "task", "sample", "append_evidence", "--evidence", "supervisor note"])

    assert exit_code == 0
    assert "status=review" in capsys.readouterr().out
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["sample"]["status"] == "review"
    assert saved["tasks"]["sample"]["verify_status"] == "pending"
    assert saved["tasks"]["sample"]["evidence"] == ["worker evidence", "supervisor note"]


def test_cli_task_review_extracts_verification_evidence_from_log(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "in_progress",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": [],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    log_path = log_dir / "worker-sample.log"
    log_path.write_text(
        "\n".join(
            [
                "已完成并提交到 review。",
                "验证结果：",
                "- `pytest -q tests/unit/test_sample.py`: 3 passed",
                "- `npx tsc --noEmit --pretty false`: exit 0",
                "- `npm run build`: exit 0, built successfully",
                "备注：其他 dirty files were not touched.",
            ]
        ),
        encoding="utf-8",
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "task",
            "sample",
            "review",
            "--evidence",
            "local worker completed",
            "--evidence-from-log",
            "state/logs/worker-sample.log",
        ]
    )

    assert exit_code == 0
    assert "status=review" in capsys.readouterr().out
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    evidence = saved["tasks"]["sample"]["evidence"]
    assert evidence[0] == "local worker completed"
    assert any("pytest -q tests/unit/test_sample.py" in item and "3 passed" in item for item in evidence)
    assert any("npx tsc --noEmit --pretty false" in item and "exit 0" in item for item in evidence)
    assert any("npm run build" in item and "built successfully" in item for item in evidence)


def test_cli_logs_filters_module_and_tails_lines(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    (log_dir / "worker-sample.log").write_text("one\ntwo\nthree\n", encoding="utf-8")
    (log_dir / "worker-other.log").write_text("hidden\n", encoding="utf-8")

    exit_code = main(["--root", str(tmp_path), "logs", "sample", "--lines", "2"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "worker-sample.log" in output
    assert "two" in output
    assert "three" in output
    assert "hidden" not in output


def test_cli_watch_once_prints_task_table(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["pytest passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "watch", "--once"])

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "tasks=1" in output
    assert "verify_status" in output
    assert "evidence_status" in output
    assert "sample" in output
    assert "worker-sample" in output
    assert "review" in output
    assert "pending" in output
    assert "present" in output


def test_cli_watch_once_json_prints_snapshot(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["pytest passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "watch", "--once", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["summary"]["task_count"] == 1
    assert payload["tasks"][0]["id"] == "sample"
    assert payload["tasks"][0]["owner"] == "worker-sample"
    assert payload["tasks"][0]["status"] == "review"
    assert payload["tasks"][0]["verify_status"] == "pending"
    assert payload["tasks"][0]["evidence_status"] == "present"


def test_cli_stage_audit_recommends_consolidation_for_verified_hotspots(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "phase-a": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-a",
                "write_scope": ["src/matcher.py"],
                "evidence": ["pytest -q -> passed"],
                "attempt": 1,
            },
            "phase-b": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-b",
                "write_scope": ["src/matcher.py"],
                "evidence": ["pytest -q -> passed", "audit warning=1 conditional_complexity"],
                "attempt": 2,
            },
            "phase-c": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-c",
                "write_scope": ["src/matcher.py"],
                "evidence": ["pytest -q -> passed"],
                "attempt": 1,
            },
            "phase-d": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-d",
                "write_scope": ["src/other.py"],
                "evidence": ["pytest -q -> passed", "audit warning=0 conditional_complexity=0"],
                "attempt": 1,
            },
            "phase-e": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-e",
                "write_scope": ["src/other.py"],
                "evidence": ["pytest -q -> passed", "audit warning=1 conditional_complexity"],
                "attempt": 2,
                "attempts": [
                    {"attempt": 1, "evidence": ["audit warning=1 conditional_complexity"]},
                    {"attempt": 2, "evidence": ["pytest -q -> passed", "audit warning=0 conditional_complexity=0"]},
                ],
            },
            "other": {
                "status": "ready",
                "verify_status": "unknown",
                "owner": "worker-other",
                "write_scope": ["src/other.py"],
                "evidence": [],
            },
        },
    )

    exit_code = main(["--root", str(tmp_path), "stage-audit", "--task-prefix", "phase-", "--json"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["task_count"] == 5
    assert payload["summary"]["verified_with_evidence"] == 5
    assert payload["recommendation"]["path"] == "consolidate_before_expansion"
    assert payload["hotspots"][0] == {"path": "src/matcher.py", "count": 3}
    assert payload["risks"]["conditional_complexity_tasks"] == ["phase-b"]


def test_cli_stage_audit_treats_superseded_task_as_closed(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "phase-a": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-a",
                "write_scope": ["src/a.py"],
                "evidence": ["pytest -q -> passed"],
            },
            "phase-b": {
                "status": "superseded",
                "verify_status": "superseded",
                "owner": "worker-b",
                "write_scope": ["src/b.py"],
                "evidence": ["supervisor: replaced by phase-a and verified there"],
                "superseded_by": "phase-a",
            },
        },
    )

    exit_code = main(["--root", str(tmp_path), "stage-audit", "--task-prefix", "phase-", "--json"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["verified_with_evidence"] == 1
    assert payload["summary"]["closed_with_evidence"] == 1
    assert payload["summary"]["unverified_count"] == 0
    assert payload["risks"]["unverified_tasks"] == []
    assert payload["risks"]["closed_tasks"] == ["phase-b"]
    assert payload["recommendation"]["path"] == "advance_next_stage"


def test_cli_stage_audit_counts_only_open_change_requests_as_open(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "phase-open": {
                "status": "ready",
                "verify_status": "changes_requested",
                "owner": "worker-open",
                "write_scope": ["src/open.py"],
                "evidence": ["worker responded once"],
                "attempt": 2,
                "change_requests": [
                    {"id": "cr-open", "attempt": 1, "status": "open", "reason": "needs correction"}
                ],
                "open_change_request": {"id": "cr-open", "attempt": 1, "status": "open", "reason": "needs correction"},
            },
            "phase-answered-waiting": {
                "status": "ready",
                "verify_status": "changes_requested",
                "owner": "worker-answered",
                "write_scope": ["src/answered.py"],
                "evidence": ["worker addressed change request"],
                "attempt": 1,
                "change_requests": [
                    {"id": "cr-answered", "attempt": 1, "status": "answered", "reason": "needs correction"}
                ],
                "open_change_request": {"id": "cr-answered", "attempt": 1, "status": "answered", "reason": "needs correction"},
            },
            "phase-answered-reviewed": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-reviewed",
                "write_scope": ["src/reviewed.py"],
                "evidence": ["pytest -q -> passed"],
                "attempt": 1,
                "change_requests": [
                    {"id": "cr-reviewed", "attempt": 1, "status": "answered", "reason": "needs correction"}
                ],
                "open_change_request": {"id": "cr-reviewed", "attempt": 1, "status": "answered", "reason": "needs correction"},
            },
            "phase-resolved": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-resolved",
                "write_scope": ["src/resolved.py"],
                "evidence": ["pytest -q -> passed"],
                "attempt": 1,
                "change_requests": [
                    {"id": "cr-resolved", "attempt": 1, "status": "resolved", "reason": "needs correction"}
                ],
                "open_change_request": {"id": "cr-resolved", "attempt": 1, "status": "resolved", "reason": "needs correction"},
            },
        },
    )

    exit_code = main(["--root", str(tmp_path), "stage-audit", "--task-prefix", "phase-", "--json"])

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["summary"]["open_change_request_count"] == 1
    assert payload["risks"]["open_change_request_tasks"] == ["phase-open"]
    assert {"id": "phase-answered-waiting", "attempt": 1, "attempt_count": 0} in payload["risks"]["retry_tasks"]
    retry_ids = {item["id"] for item in payload["risks"]["retry_tasks"]}
    assert "phase-answered-reviewed" not in retry_ids
    assert "phase-resolved" not in retry_ids
    assert "phase-resolved" not in payload["risks"]["open_change_request_tasks"]


def test_cli_request_lifecycle_routes_answers_decides_and_resolves(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "consumer-task": {
                "status": "ready",
                "verify_status": "pending",
                "owner": "worker-consumer",
                "write_scope": ["consumer.py"],
            }
        },
    )
    request = StateRepository(tmp_path).record_agent_request(
        task_id="consumer-task",
        worker_id="worker-consumer",
        request_type="import_request",
        target_module="runtime",
        summary="Need runtime.build contract.",
        reason="Consumer must use runtime public surface.",
        requested_contract={"input": "projectRoot", "output": "BuildResult"},
    )
    contract_path = tmp_path / "runtime-contract.md"
    contract_path.write_text("runtime.build(projectRoot) -> BuildResult\n", encoding="utf-8")

    assert main(["--root", str(tmp_path), "request", "list", "--json"]) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["agent_requests"][0]["id"] == request["id"]

    assert main(["--root", str(tmp_path), "request", "route", request["id"], "--owner", "runtime-task", "--json"]) == 0
    routed = json.loads(capsys.readouterr().out)
    assert routed["status"] == "routed"
    assert routed["owner"] == "runtime-task"

    assert main(["--root", str(tmp_path), "request", "answer", request["id"], "--contract", str(contract_path), "--actor", "runtime-task", "--json"]) == 0
    answered = json.loads(capsys.readouterr().out)
    assert answered["status"] == "answered"
    assert answered["owner_response"] == "runtime.build(projectRoot) -> BuildResult"

    assert main(["--root", str(tmp_path), "request", "decide", request["id"], "--accept", "--reason", "contract matches consumer need", "--json"]) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert accepted["status"] == "accepted"
    assert accepted["supervisor_decision"]["decision"] == "accept"

    assert main(["--root", str(tmp_path), "request", "resolve", request["id"], "--resolution", "consumer adopted contract", "--json"]) == 0
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["status"] == "resolved"
    assert resolved["resolution"] == "consumer adopted contract"


def test_cli_config_reports_multi_workspace_roots(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace(
            'target = "workspace"',
            'target = "workspace"\nroots = ["backend", "ui"]',
        ),
        encoding="utf-8",
    )

    exit_code = main(["--root", str(tmp_path), "config", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["workspace"]["roots"] == [
        str((tmp_path / "backend").resolve()),
        str((tmp_path / "ui").resolve()),
    ]


def test_cli_preflight_classifies_sandbox_bwrap_failure(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None)

    def fake_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 1, stdout="", stderr="bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\n")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    exit_code = main(["--root", str(tmp_path), "preflight", "--mode", "sandbox", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert payload["workspace_probe"]["writable"] is True
    assert payload["codex_probes"][0]["classification"] == "sandbox_unavailable"
    assert payload["decision"]["status"] == "infrastructure_blocked"


def test_cli_preflight_recommends_no_sandbox_when_allowed_and_marker_written(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None)

    def fake_run(command, input=None, cwd=None, **kwargs):
        if "--dangerously-bypass-approvals-and-sandbox" not in command:
            return subprocess.CompletedProcess(command, 1, stdout="", stderr="bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\n")
        token = re.search(r"exact token \"([^\"]+)\"", input or "").group(1)
        filename = re.search(r"file \"([^\"]+)\"", input or "").group(1)
        Path(cwd, filename).write_text(token, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    exit_code = main(["--root", str(tmp_path), "preflight", "--mode", "both", "--allow-no-sandbox", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    probes = {item["mode"]: item for item in payload["codex_probes"]}
    assert probes["sandbox"]["classification"] == "sandbox_unavailable"
    assert probes["no-sandbox"]["available"] is True
    assert payload["decision"]["status"] == "ok_with_no_sandbox"
    assert payload["decision"]["recommended_mode"] == "no-sandbox"


def test_cli_preflight_checks_task_write_scope(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "write_scope": ["orchx_probe_target.txt"],
                "depends_on": [],
            }
        },
    )
    monkeypatch.setattr(preflight.shutil, "which", lambda name: "/usr/bin/codex" if name == "codex" else None)
    monkeypatch.setattr(preflight, "inspect_local_codex", lambda: {"codex_path": "/usr/bin/codex"})

    def fake_run(command, input=None, cwd=None, **kwargs):
        token = re.search(r"exact token \"([^\"]+)\"", input or "").group(1)
        filename = re.search(r"file \"([^\"]+)\"", input or "").group(1)
        Path(cwd, filename).write_text(token, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    exit_code = main(["--root", str(tmp_path), "preflight", "--mode", "sandbox", "--task", "sample", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["write_scope_probe"]["ok"] is True
    assert payload["write_scope_probe"]["items"][0]["classification"] == "ok"


def test_cli_dispatch_blocks_when_preflight_fails(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )
    monkeypatch.setattr(preflight, "inspect_local_codex", lambda: {"codex_path": "/usr/bin/codex"})
    monkeypatch.setattr(
        preflight,
        "run_codex_preflight_probe",
        lambda workspace, config, *, mode, timeout: {
            "mode": mode,
            "available": False,
            "classification": "sandbox_unavailable",
            "detail": "bwrap failed",
        },
    )

    def fail_run_commands(*args, **kwargs):
        raise AssertionError("dispatch should not launch workers after a blocked preflight")

    monkeypatch.setattr(cli, "run_commands", fail_run_commands)

    exit_code = main(["--root", str(tmp_path), "dispatch", "--module", "sample", "--preflight-timeout", "1"])
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))

    assert exit_code == 1
    assert "preflight blocked sample" in capsys.readouterr().out
    assert saved["tasks"]["sample"]["status"] == "blocked"
    assert "infrastructure_blocked" in saved["tasks"]["sample"]["blocked_reason"]


def test_cli_dispatch_blocks_missing_write_scope_before_worker_launch(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    use_legacy_governance(tmp_path)
    (tmp_path / "workspace/app-ui/scripts").mkdir(parents=True)
    (tmp_path / "workspace/app-ui/scripts/studio-dogfood.mjs").write_text("ok\n", encoding="utf-8")
    (tmp_path / "workspace/scripts").mkdir(parents=True)
    (tmp_path / "workspace/scripts/run-studio-dogfood.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "write_scope": [
                    "app-ui/scripts/studio-dogfood.mjs",
                    "app-ui/scripts/run-studio-dogfood.sh",
                ],
                "depends_on": [],
            }
        },
    )

    def fail_preflight(*args, **kwargs):
        raise AssertionError("codex preflight should not run after scope path preflight blocks")

    def fail_run_commands(*args, **kwargs):
        raise AssertionError("dispatch should not launch workers with invalid write_scope paths")

    monkeypatch.setattr(cli, "build_preflight_result", fail_preflight)
    monkeypatch.setattr(cli, "run_commands", fail_run_commands)

    exit_code = main(["--root", str(tmp_path), "dispatch", "--module", "sample", "--preflight-timeout", "1"])
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))

    assert exit_code == 1
    output = capsys.readouterr().out
    assert "status=scope_blocked" in output
    assert "write_scope_path_missing" in output
    assert saved["tasks"]["sample"]["status"] == "blocked"
    assert "scope_blocked" in saved["tasks"]["sample"]["blocked_reason"]
    assert "app-ui/scripts/run-studio-dogfood.sh" in saved["tasks"]["sample"]["blocked_reason"]


def test_cli_dispatch_allows_explicit_new_write_scope_path(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace/app-ui/scripts").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "write_scope": ["app-ui/scripts/new-gate.mjs"],
                "allow_missing_write_scope": ["app-ui/scripts/new-gate.mjs"],
                "depends_on": [],
            }
        },
    )
    monkeypatch.setattr(
        cli,
        "build_preflight_result",
        lambda *args, **kwargs: {"decision": {"status": "ok", "reason": "ok", "recommended_mode": "sandbox"}},
    )

    captured: dict[str, str] = {}

    def fake_run_commands(root, config, commands, *, remote, parallel, env_overrides=None):
        captured["command"] = shlex.join(commands[0][1])
        return 0

    monkeypatch.setattr(cli, "run_commands", fake_run_commands)

    exit_code = main(["--root", str(tmp_path), "dispatch", "--module", "sample", "--preflight-timeout", "1"])

    assert exit_code == 0
    assert "preflight recommended execution mode: sandbox" in capsys.readouterr().out
    assert "run-worker.sh 1 sample" in captured["command"]


def test_cli_dispatch_allows_approved_scope_expansion_new_file_path(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace/app-ui/scripts").mkdir(parents=True)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "write_scope": ["app-ui/scripts/new-gate.mjs"],
                "scope_expansion_requests": [
                    {
                        "id": "scope-1",
                        "status": "approved",
                        "paths": ["app-ui/scripts/new-gate.mjs"],
                    },
                ],
                "depends_on": [],
            }
        },
    )
    monkeypatch.setattr(
        cli,
        "build_preflight_result",
        lambda *args, **kwargs: {"decision": {"status": "ok", "reason": "ok", "recommended_mode": "sandbox"}},
    )

    captured: dict[str, str] = {}

    def fake_run_commands(root, config, commands, *, remote, parallel, env_overrides=None):
        captured["command"] = shlex.join(commands[0][1])
        return 0

    monkeypatch.setattr(cli, "run_commands", fake_run_commands)

    exit_code = main(["--root", str(tmp_path), "dispatch", "--module", "sample", "--preflight-timeout", "1"])

    assert exit_code == 0
    assert "preflight recommended execution mode: sandbox" in capsys.readouterr().out
    assert "run-worker.sh 1 sample" in captured["command"]


def test_cli_dispatch_passes_worker_provider_override(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )
    captured: dict[str, str] = {}

    def fake_preflight(*args, **kwargs):
        captured["provider_id"] = kwargs.get("provider_id", "")
        return {"decision": {"status": "ok", "reason": "ok", "recommended_mode": ""}}

    def fake_run_commands(root, config, commands, *, remote, parallel, env_overrides=None):
        captured["command"] = shlex.join(commands[0][1])
        captured.update(env_overrides or {})
        return 0

    monkeypatch.setattr(cli, "build_preflight_result", fake_preflight)
    monkeypatch.setattr(cli, "run_commands", fake_run_commands)

    exit_code = main(["--root", str(tmp_path), "dispatch", "--module", "sample", "--provider", "claude"])

    assert exit_code == 0
    assert captured["provider_id"] == "claude"
    assert captured["ORCHX_WORKER_PROVIDER"] == "claude"
    assert "run-worker.sh 1 sample" in captured["command"]


def test_cli_dispatch_dry_run_prints_provider_label(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[worker.providers.claude]\n"
            'adapter = "claude"\n'
            'model = "sonnet"\n'
        )
    (tmp_path / "workspace").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"], "depends_on": []}})

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "dispatch",
            "--module",
            "sample",
            "--provider",
            "claude",
            "--dry-run",
            "--skip-preflight",
        ]
    )

    output = capsys.readouterr().out
    assert exit_code == 0
    assert "# provider claude: claude -p model=sonnet" in output
    assert "ORCHX_WORKER_PROVIDER=claude" in output


def test_cli_dispatch_falls_back_to_no_sandbox_when_trusted(tmp_path: Path, capsys, monkeypatch) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write('execution_mode = "no-sandbox"\n')
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )
    monkeypatch.setattr(preflight, "inspect_local_codex", lambda: {"codex_path": "/usr/bin/codex"})
    probed_modes: list[str] = []

    def fake_probe(workspace, config, *, mode, timeout):
        probed_modes.append(mode)
        if mode == "no-sandbox":
            return {"mode": mode, "available": True, "classification": "ok", "detail": "ok"}
        return {"mode": mode, "available": False, "classification": "sandbox_unavailable", "detail": "bwrap failed"}

    monkeypatch.setattr(preflight, "run_codex_preflight_probe", fake_probe)
    captured: dict[str, str] = {}

    def fake_run_commands(root, config, commands, *, remote, parallel, env_overrides=None):
        captured.update(env_overrides or {})
        return 0

    monkeypatch.setattr(cli, "run_commands", fake_run_commands)

    exit_code = main(["--root", str(tmp_path), "dispatch", "--module", "sample", "--preflight-timeout", "1"])

    assert exit_code == 0
    assert probed_modes == ["no-sandbox"]
    assert captured["ORCHX_CODEX_EXECUTION_MODE"] == "no-sandbox"
    assert "preflight recommended execution mode: no-sandbox" in capsys.readouterr().out


def test_cli_autopilot_run_audit_only_holds_clean_review_task(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["worker: pytest -q -> 1 passed"],
                "affected_tests": ["pytest -q"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    (log_dir / "worker-sample.log").write_text("pytest -q -> 1 passed\n", encoding="utf-8")

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert exit_code == 0
    assert payload["status"] == "stopped"
    assert payload["stop_reason"] == "awaiting_supervisor_approval"
    assert saved["tasks"]["sample"]["status"] == "review"
    assert saved["tasks"]["sample"]["verify_status"] == "pending"
    assert any("held for Supervisor approval" in item for item in saved["tasks"]["sample"]["evidence"])
    assert Path(payload["report_path"]).exists()


def test_cli_rejects_audit_only_auto_approval(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--verification",
            "audit-only",
            "--approval-mode",
            "auto",
        ]
    )

    assert exit_code == 1
    assert "audit-only cannot be combined" in capsys.readouterr().err


def test_cli_autopilot_reviews_entire_wave_before_stopping_on_critical(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "needs-rework": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-a",
                "evidence": [],
                "write_scope": ["README.md"],
                "depends_on": [],
            },
            "clean": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-b",
                "evidence": ["worker: pytest -q -> 1 passed"],
                "affected_tests": ["pytest -q"],
                "write_scope": ["README.md"],
                "depends_on": [],
            },
        },
    )
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    (log_dir / "worker-b.log").write_text("pytest -q -> 1 passed\n", encoding="utf-8")

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "needs-rework",
            "--task-id",
            "clean",
            "--verification",
            "audit-only",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))

    assert exit_code == 0
    assert payload["status"] == "stopped"
    assert payload["stop_reason"] == "critical_review_failure"
    assert [item["task_id"] for item in payload["waves"][0]["reviews"]] == ["needs-rework", "clean"]
    assert saved["tasks"]["needs-rework"]["verify_status"] == "changes_requested"
    assert saved["tasks"]["clean"]["status"] == "review"
    assert saved["tasks"]["clean"]["verify_status"] == "pending"
    report_text = Path(payload["report_path"]).read_text(encoding="utf-8")
    assert "infra_notices=`" in report_text


def test_cli_autopilot_click_verifier_failure_returns_nonzero(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("[autopilot.click_verifier]\n")
        handle.write("enabled = true\n")
        handle.write('commands = ["python -c \\"import sys; sys.exit(1)\\""]\n')
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-sample",
                "evidence": ["pytest -q -> 1 passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 1
    assert payload["status"] == "stopped"
    assert payload["stop_reason"] == "click_verifier_failed"
    assert payload["waves"][0]["stage_audit"]["summary"]["unverified_count"] == 0
    assert payload["waves"][0]["click_verifier"]["status"] == "failed"


def test_cli_autopilot_stop_on_none_continues_after_click_verifier_failure(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("[autopilot.click_verifier]\n")
        handle.write("enabled = true\n")
        handle.write('commands = ["python -c \\"import sys; sys.exit(1)\\""]\n')
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-sample",
                "evidence": ["pytest -q -> 1 passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--stop-on",
            "none",
            "--max-waves",
            "2",
            "--interval",
            "0",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["status"] == "stopped"
    assert payload["stop_reason"] == "max_waves_reached"
    assert len(payload["waves"]) == 2
    assert all(wave["click_verifier"]["status"] == "failed" for wave in payload["waves"])


def test_cli_autopilot_dispatch_infers_sprint_for_explicit_task_id(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("[profile]\n")
        handle.write("default_sprint = 1\n")
        handle.write("[sprint_modules]\n")
        handle.write('sprint_17 = ["sample"]\n')
    (tmp_path / "workspace").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "unknown",
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--dry-run",
            "--skip-preflight",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--git-cadence",
            "per-task",
            "--interval",
            "0",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    command = payload["waves"][0]["dispatch"]["commands"][0]
    assert command.endswith("run-worker.sh 17 sample")
    assert payload["longrun"]["git_cadence"] == "per-task"
    assert payload["waves"][0]["git_cycle"]["status"] == "planned"
    assert payload["waves"][0]["git_cycle"]["cadence"] == "per-task"
    assert payload["waves"][0]["git_cycle"]["apply"] is False


def test_cli_autopilot_dispatch_treats_pending_task_as_ready(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "pending",
                "verify_status": "pending",
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--sprint",
            "1",
            "--dry-run",
            "--skip-preflight",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--interval",
            "0",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["waves"][0]["dispatch"]["status"] == "dry_run"
    assert payload["waves"][0]["dispatch"]["task_ids"] == ["sample"]


def test_cli_autopilot_dry_run_completion_policy_does_not_create_tasks(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "pending",
                "verify_status": "pending",
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--sprint",
            "1",
            "--dry-run",
            "--completion-policy",
            "continue-project",
            "--skip-preflight",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--interval",
            "0",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))

    assert exit_code == 0
    assert payload["completion_policy_result"]["status"] == "skipped"
    assert payload["completion_policy_result"]["created_task_ids"] == []
    assert sorted(saved["tasks"]) == ["sample"]


def test_cli_autopilot_dispatch_respects_dependency_gate(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "upstream": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["upstream.md"],
                "depends_on": [],
            },
            "downstream": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["downstream.md"],
                "depends_on": ["upstream"],
            },
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "upstream",
            "--task-id",
            "downstream",
            "--sprint",
            "1",
            "--dry-run",
            "--skip-preflight",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--interval",
            "0",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    wave = payload["waves"][0]

    assert exit_code == 0
    assert wave["dispatch"]["status"] == "dry_run"
    assert wave["dispatch"]["task_ids"] == ["upstream"]
    assert wave["dependency_gate"]["ready_task_ids"] == ["upstream"]
    assert wave["dependency_gate"]["blocked"][0]["task_id"] == "downstream"
    assert wave["dependency_gate"]["blocked"][0]["blocked_by"][0]["dependency"] == "upstream"


def test_cli_autopilot_backfills_ready_sprint_work_when_selected_task_is_dependency_blocked(
    tmp_path: Path,
    capsys,
) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write("[sprint_modules]\n")
        handle.write('sprint_7 = ["blocked-consumer", "other-ready"]\n')
    (tmp_path / "workspace").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "blocked-consumer": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["blocked.md"],
                "depends_on": ["missing-provider"],
            },
            "other-ready": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["other.md"],
                "depends_on": [],
            },
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "blocked-consumer",
            "--sprint",
            "7",
            "--dry-run",
            "--skip-preflight",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--interval",
            "0",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    wave = payload["waves"][0]

    assert exit_code == 0
    assert wave["dispatch"]["status"] == "dry_run"
    assert wave["dispatch"]["task_ids"] == ["other-ready"]
    assert wave["dependency_gate"]["backfill_task_ids"] == ["other-ready"]
    assert payload["task_ids"] == ["blocked-consumer", "other-ready"]


def test_cli_autopilot_report_includes_stop_summary_and_write_delta(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-sample",
                "evidence": ["pytest -q -> passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    report_text = Path(payload["report_path"]).read_text(encoding="utf-8")

    assert exit_code == 0
    assert payload["stop_reason"] == "all_tasks_verified"
    assert payload["stop_summary"]["next_action"] == "stage can advance; checkpoint and archive evidence"
    assert Path(payload["stop_summary_path"]).is_file()
    assert Path(payload["stop_summary"]["json_path"]).is_file()
    assert "## Stop Summary" in report_text
    assert "#### Write Scope Delta" in report_text


def test_cli_autopilot_strict_progress_gate_requests_changes(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[autopilot.progress_gate]\n"
            'mode = "strict"\n'
            "require_terminal_command = true\n"
        )
    (tmp_path / "workspace").mkdir()
    (tmp_path / "workspace/README.md").write_text("ready\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["worker evidence present"],
                "write_scope": ["README.md"],
                "affected_tests": [],
                "depends_on": [],
            }
        },
    )
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-sample",
        task_id="sample",
        status="running",
        kind="progress",
        payload={"phase": "analysis", "summary": "read task"},
    )
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-sample",
        task_id="sample",
        status="running",
        kind="progress",
        payload={"phase": "implementation", "summary": "edited file"},
    )
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-sample",
        task_id="sample",
        status="running",
        kind="command",
        payload={"cmd": "npm run test:unit", "status": "running"},
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    task = StateRepository(tmp_path).get_task("sample")

    assert exit_code == 0
    assert payload["waves"][0]["reviews"][0]["progress_gate"]["status"] == "warning"
    assert payload["waves"][0]["reviews"][0]["decision"] == "request_changes"
    assert payload["waves"][0]["reviews"][0]["decision_action"] == "request_changes"
    assert payload["waves"][0]["reviews"][0]["decision_source"] == "progress_gate"
    assert payload["waves"][0]["reviews"][0]["decision_evidence_count"] >= 1
    assert task is not None
    assert task["status"] == "ready"
    assert task["verify_status"] == "changes_requested"
    assert "progress_gate_failed" in task["changes_requested_reason"]


def test_cli_autopilot_strict_outcome_gate_rejects_docs_only_for_source_goal(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[profile]\n"
            "default_sprint = 1\n"
            "\n[autopilot.progress_gate]\n"
            'mode = "strict"\n'
            "require_terminal_command = true\n"
            "\n[autopilot.outcome_gate]\n"
            'mode = "strict"\n'
            'primary_artifact_kinds = ["source", "test"]\n'
            'supporting_artifact_kinds = ["docs", "state", "generated"]\n'
            "docs_only_allowed = false\n"
            "require_behavior_evidence = false\n"
        )
    (tmp_path / "workspace/src").mkdir(parents=True)
    (tmp_path / "workspace/docs").mkdir(parents=True)
    (tmp_path / "workspace/src/app.ts").write_text("export const value = 1;\n", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    worker = tmp_path / "scripts/run-worker.sh"
    worker.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
task_id="$2"
echo 'ORCHX_EVENT {"kind":"progress","phase":"analysis","summary":"read source goal"}'
echo 'ORCHX_EVENT {"kind":"progress","phase":"implementation","summary":"wrote supporting doc only"}'
mkdir -p workspace/docs
printf 'supporting note\\n' > workspace/docs/note.md
echo 'ORCHX_EVENT {"kind":"command","cmd":"bash -n scripts/run-worker.sh","status":"passed","exit":0}'
echo 'ORCHX_EVENT {"kind":"progress","phase":"verification","summary":"recorded terminal command"}'
echo 'ORCHX_EVENT {"kind":"progress","phase":"completion","summary":"submitted evidence"}'
python3 - "$PWD" "$task_id" <<'PY'
import json
import sys
from pathlib import Path
root = Path(sys.argv[1])
task_id = sys.argv[2]
path = root / "state" / "tasks.json"
raw = json.loads(path.read_text())
task = raw["tasks"][task_id]
task["status"] = "review"
task["verify_status"] = "pending"
task["evidence"] = ["worker: wrote docs/note.md and ran bash -n scripts/run-worker.sh -> passed"]
path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
PY
""",
        encoding="utf-8",
    )
    worker.chmod(0o755)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "pending",
                "owner": "worker-sample",
                    "evidence": [],
                    "write_scope": ["src/app.ts", "docs/note.md"],
                    "affected_tests": ["bash -n scripts/run-worker.sh"],
                    "depends_on": [],
                }
            },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--sprint",
            "1",
            "--verification",
            "audit-only",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--skip-preflight",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    task = StateRepository(tmp_path).get_task("sample")

    assert exit_code == 0
    review = payload["waves"][0]["reviews"][0]
    assert review["outcome_gate"]["status"] == "warning"
    assert review["decision"] == "request_changes"
    assert task is not None
    assert task["verify_status"] == "changes_requested"
    assert "outcome_gate_failed" in task["changes_requested_reason"]


def test_cli_autopilot_blocks_task_with_terminal_dependency(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "failed-provider": {
                "status": "rejected",
                "verify_status": "failing",
                "write_scope": ["provider.md"],
                "evidence": ["verification failed"],
            },
            "consumer": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["consumer.md"],
                "depends_on": ["failed-provider"],
            },
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "consumer",
            "--sprint",
            "1",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--skip-preflight",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))

    assert exit_code == 0
    assert payload["waves"][0]["dependency_blocks_applied"][0]["task_id"] == "consumer"
    assert saved["tasks"]["consumer"]["status"] == "blocked"
    assert saved["tasks"]["consumer"]["blocked_reason"].startswith("dependency_blocked:")


def test_cli_autopilot_caps_parallel_on_shared_worktree_by_default(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/run-worker.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "os": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["app-ui/src/os"],
                "depends_on": [],
            },
            "admin": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["app-ui/admin"],
                "depends_on": [],
            },
        },
    )

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "os",
            "--task-id",
            "admin",
            "--sprint",
            "1",
            "--parallel",
            "2",
            "--dry-run",
            "--skip-preflight",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--interval",
            "0",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    wave = payload["waves"][0]

    assert exit_code == 0
    assert wave["dependency_gate"]["ready_task_ids"] == ["os", "admin"]
    assert wave["dispatch"]["task_ids"] == ["os"]
    assert wave["dispatch"]["deferred_task_ids"] == ["admin"]
    assert wave["dispatch"]["parallel_safety"]["reason"] == "shared_worktree_parallel_disabled"


def test_cli_autopilot_status_and_report_read_latest_state(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir()
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-sample",
                "evidence": ["pytest -q -> 1 passed"],
                "write_scope": ["README.md"],
                "depends_on": [],
            }
        },
    )

    run_exit = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--max-waves",
            "1",
            "--interval",
            "0",
        ]
    )
    capsys.readouterr()

    status_exit = main(["--root", str(tmp_path), "autopilot", "status", "--json"])
    status_payload = json.loads(capsys.readouterr().out)

    report_exit = main(["--root", str(tmp_path), "autopilot", "report", "--path"])
    report_path = Path(capsys.readouterr().out.strip())

    assert run_exit == 0
    assert status_exit == 0
    assert report_exit == 0
    assert status_payload["stop_reason"] == "all_tasks_verified"
    assert report_path.exists()


def write_sample_workspace(root: Path) -> None:
    workspace = root / "workspace"
    (workspace / "src/pkg").mkdir(parents=True)
    (workspace / "tests").mkdir()
    (workspace / "src/pkg/app.py").write_text("from .utils import helper\n", encoding="utf-8")
    (workspace / "src/pkg/utils.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (workspace / "tests/test_app.py").write_text("from src.pkg.app import helper\n", encoding="utf-8")


def test_cli_autopilot_refreshes_shadow_and_injects_reuse_probe(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_sample_workspace(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "unknown",
                "owner": "",
                "goal": "Change helper behavior through the existing contract.",
                "input_contracts": ["helper"],
                "output_contracts": ["helper result"],
                "public_interfaces": ["src/pkg/app.py:helper"],
                "write_scope": ["src/pkg/app.py"],
                "affected_tests": ["pytest -q tests/test_app.py"],
                "depends_on": [],
            }
        },
    )

    run_exit = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "sample",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--verification",
            "audit-only",
            "--positioning-doc",
            "config.toml",
            "--browser-smoke-command",
            f"{sys.executable} -c \"print('browser smoke ok')\"",
            "--click-verify-command",
            f"{sys.executable} -c \"print('click verifier ok')\"",
            "--dry-run",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert run_exit == 0
    wave = payload["waves"][0]
    assert wave["shadow"]["status"] == "ok"
    assert wave["shadow"]["counts"]["code_files"] == 3
    assert wave["git_before"]["status"] in {"ok", "unavailable"}
    assert wave["git_after"]["status"] in {"ok", "unavailable"}
    assert wave["reuse_probes"][0]["status"] == "ok"
    artifact_path = Path(wave["reuse_probes"][0]["artifact_path"])
    assert artifact_path.exists()
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    assert artifact["reuse_candidates"]["preferred_boundary"]["owners"] == ["src"]
    assert artifact["query"]["preferred_path_prefixes"] == ["src/pkg/app.py"]
    assert artifact["reuse_candidates"]["lexical_matches"][0]["score"] >= artifact["reuse_candidates"]["lexical_matches"][0]["raw_score"]
    assert wave["browser_smoke"][0]["status"] == "skipped"
    assert wave["browser_smoke"][0]["reason"] == "dry_run"
    assert wave["click_verifier"]["agent"] == "browser-click-verifier"
    assert wave["click_verifier"]["status"] == "skipped"
    assert wave["click_verifier"]["reason"] == "dry_run"
    assert payload["positioning_docs"]["docs"][0]["exists"] is True
    report_text = Path(payload["report_path"]).read_text(encoding="utf-8")
    assert "#### Git Before" in report_text
    assert "#### Reuse Probes" in report_text
    assert "#### Browser Smoke" in report_text
    assert "#### Click Verifier Agent" in report_text

    prep_exit = main(["--root", str(tmp_path), "prep", "sample", "--json"])
    prep_payload = json.loads(capsys.readouterr().out)

    assert prep_exit == 0
    assert prep_payload["tools"]["reuse_probe"]["available"] is True
    assert prep_payload["tools"]["reuse_probe"]["candidate_counts"]["lexical_matches"] >= 1
    assert prep_payload["tools"]["reuse_probe"]["preview"]["preferred_boundary"]["owners"] == ["src"]

    click_prep_exit = main(["--root", str(tmp_path), "prep", "sample", "--role", "click_verifier", "--json"])
    click_prep_payload = json.loads(capsys.readouterr().out)
    assert click_prep_exit == 0
    assert "browser console" in " ".join(click_prep_payload["verification"]["evidence_required"])


def test_click_verifier_retries_transient_failure(tmp_path: Path) -> None:
    script = tmp_path / "flaky_click.py"
    marker = tmp_path / "attempt.txt"
    script.write_text(
        "\n".join(
            [
                "from pathlib import Path",
                f"marker = Path({str(marker)!r})",
                "count = int(marker.read_text(encoding='utf-8')) if marker.exists() else 0",
                "marker.write_text(str(count + 1), encoding='utf-8')",
                "print(f'attempt={count + 1}')",
                "raise SystemExit(1 if count == 0 else 0)",
            ]
        ),
        encoding="utf-8",
    )

    payload = run_click_verifier_agent(
        tmp_path,
        [f"{sys.executable} {script}"],
        timeout=10,
        env={},
        max_retries=1,
        retry_delay_seconds=0,
    )

    assert payload["status"] == "ok"
    assert payload["retry_count"] == 1
    assert len(payload["attempts"]) == 2
    assert payload["attempts"][0]["status"] == "failed"
    assert payload["attempts"][1]["status"] == "ok"
    assert payload["results"][0]["exit_code"] == 0


def test_click_verifier_preflight_failure_skips_click_commands(tmp_path: Path) -> None:
    script = tmp_path / "click.py"
    marker = tmp_path / "ran.txt"
    script.write_text(
        "\n".join(
            [
                "from pathlib import Path",
                f"Path({str(marker)!r}).write_text('ran', encoding='utf-8')",
                "print('should not run')",
            ]
        ),
        encoding="utf-8",
    )

    payload = run_click_verifier_agent(
        tmp_path,
        [f"{sys.executable} {script}"],
        timeout=10,
        env={},
        max_retries=0,
        retry_delay_seconds=0,
        preflight_urls=["http://127.0.0.1:9/health"],
        preflight_timeout_seconds=0.05,
        preflight_interval_seconds=0.01,
    )

    assert payload["status"] == "failed"
    assert payload["preflight_urls"] == ["http://127.0.0.1:9/health"]
    assert payload["attempts"][0]["status"] == "preflight_failed"
    assert payload["attempts"][0]["results"] == []
    assert payload["preflight"][0]["ok"] is False
    assert not marker.exists()


def test_reuse_probe_penalizes_sibling_paths_outside_write_scope(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    workspace = tmp_path / "workspace"
    (workspace / "src/apps/builtin/assistant").mkdir(parents=True)
    (workspace / "src/apps/builtin/studio").mkdir(parents=True)
    (workspace / "src/apps/builtin/assistant/App.tsx").write_text(
        "export function Assistant(){ return 'assistant click panel'; }\n",
        encoding="utf-8",
    )
    (workspace / "src/apps/builtin/studio/App.tsx").write_text(
        "export function Studio(){ return 'assistant click panel studio app'; }\n",
        encoding="utf-8",
    )
    write_tasks(
        tmp_path,
        {
            "click-smoke": {
                "status": "ready",
                "verify_status": "unknown",
                "goal": "Add assistant click coverage without touching sibling apps.",
                "write_scope": ["src/apps/builtin/assistant/**"],
                "acceptance": ["assistant click panel is verified"],
                "depends_on": [],
            }
        },
    )

    run_exit = main(
        [
            "--root",
            str(tmp_path),
            "autopilot",
            "run",
            "--task-id",
            "click-smoke",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--verification",
            "audit-only",
            "--dry-run",
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert run_exit == 0
    artifact_path = Path(payload["waves"][0]["reuse_probes"][0]["artifact_path"])
    artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
    matches = artifact["reuse_candidates"]["lexical_matches"]
    paths = [item["path"] for item in matches[:2]]
    assert paths[0] == "src/apps/builtin/assistant/App.tsx"
    studio = next(item for item in matches if item["path"] == "src/apps/builtin/studio/App.tsx")
    assert studio["path_affinity"]["relation"] == "sibling_outside_write_scope"


def test_cli_shadow_build_query_impact_and_context(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_sample_workspace(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "unknown",
                "owner": "",
                "evidence": [],
                "write_scope": ["src/pkg/app.py"],
                "input_contracts": ["AppRequest"],
                "output_contracts": ["AppResult"],
                "public_interfaces": ["src/pkg/app.py:helper"],
                "forbidden_scope": ["src/pkg/private.py"],
                "side_effects": ["none"],
                "depends_on": [],
            }
        },
    )

    build_exit = main(["--root", str(tmp_path), "shadow", "build", "--json"])
    build_payload = json.loads(capsys.readouterr().out)

    assert build_exit == 0
    assert build_payload["counts"]["code_files"] == 3
    assert (tmp_path / "state/shadow/index.json").exists()

    query_exit = main(["--root", str(tmp_path), "shadow", "query", "src/pkg/app.py", "--json"])
    query_payload = json.loads(capsys.readouterr().out)

    assert query_exit == 0
    assert query_payload["found"] is True
    assert query_payload["imports"] == ["src/pkg/utils.py"]

    impact_exit = main(["--root", str(tmp_path), "shadow", "impact", "src/pkg/app.py", "--json"])
    impact_payload = json.loads(capsys.readouterr().out)

    assert impact_exit == 0
    assert "src/pkg/utils.py" in impact_payload["impact_set"]
    assert "tests/test_app.py" in impact_payload["affected_tests"]

    context_exit = main(["--root", str(tmp_path), "shadow", "context", "sample", "--role", "verifier", "--json"])
    context_payload = json.loads(capsys.readouterr().out)

    assert context_exit == 0
    assert context_payload["task_id"] == "sample"
    assert context_payload["role"] == "verifier"
    assert "src/pkg/utils.py" in context_payload["impact_set"]
    assert "tests/test_app.py" in context_payload["affected_tests"]

    prep_exit = main(["--root", str(tmp_path), "prep", "sample", "--role", "executor", "--json"])
    prep_payload = json.loads(capsys.readouterr().out)

    assert prep_exit == 0
    assert prep_payload["boundary"]["mode"] == "contract_bounded_black_box"
    assert prep_payload["boundary"]["input_contracts"] == ["AppRequest"]
    assert prep_payload["boundary"]["output_contracts"] == ["AppResult"]
    assert prep_payload["boundary"]["forbidden_scope"] == ["src/pkg/private.py"]
    assert prep_payload["shadow"]["available"] is True
    assert "src/pkg/utils.py" in prep_payload["shadow"]["impact_set"]
    assert "tests/test_app.py" in prep_payload["verification"]["affected_tests"]


def test_cli_tool_run_and_context_build_emit_provider_artifacts(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_sample_workspace(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "unknown",
                "owner": "",
                "evidence": [],
                "write_scope": ["src/pkg/app.py"],
                "depends_on": [],
            }
        },
    )

    list_exit = main(["--root", str(tmp_path), "tool", "list", "--json"])
    list_payload = json.loads(capsys.readouterr().out)

    assert list_exit == 0
    assert any(item["name"] == "orchx-shadow" for item in list_payload["tools"])

    run_exit = main(
        [
            "--root",
            str(tmp_path),
            "tool",
            "run",
            "orchx-shadow",
            "--changed",
            "src/pkg/app.py",
            "--json",
        ]
    )
    run_payload = json.loads(capsys.readouterr().out)

    assert run_exit == 0
    assert run_payload["provider"] == "orchx-shadow"
    assert run_payload["permissions"]["can_write_workspace"] is False
    assert "src/pkg/utils.py" in run_payload["impact_set"]
    assert "tests/test_app.py" in run_payload["suggested_tests"]

    output_path = tmp_path / "state/context/orchx-shadow.json"
    build_exit = main(
        [
            "--root",
            str(tmp_path),
            "context",
            "build",
            "--provider",
            "orchx-shadow",
            "--changed",
            "src/pkg/app.py",
            "--output",
            str(output_path),
        ]
    )
    summary = capsys.readouterr().out

    assert build_exit == 0
    assert output_path.exists()
    assert "context_artifact:" in summary
    saved = json.loads(output_path.read_text(encoding="utf-8"))
    assert saved["provider"] == "orchx-shadow"

    prep_exit = main(
        [
            "--root",
            str(tmp_path),
            "prep",
            "sample",
            "--tool-context",
            str(output_path),
            "--json",
        ]
    )
    prep_payload = json.loads(capsys.readouterr().out)

    assert prep_exit == 0
    assert prep_payload["tools"]["advisory_only"] is True
    assert prep_payload["tools"]["contexts"][0]["provider"] == "orchx-shadow"
    assert prep_payload["tools"]["contexts"][0]["mode"] == "summary"
    assert "src/pkg/utils.py" in prep_payload["tools"]["contexts"][0]["impact_preview"]

    inline_exit = main(
        [
            "--root",
            str(tmp_path),
            "prep",
            "sample",
            "--tool-context",
            str(output_path),
            "--inline-tool-contexts",
            "--json",
        ]
    )
    inline_payload = json.loads(capsys.readouterr().out)

    assert inline_exit == 0
    assert inline_payload["tools"]["contexts"][0]["mode"] == "inline"
    assert "src/pkg/utils.py" in inline_payload["tools"]["contexts"][0]["impact_set"]


def test_cli_context_show_resolves_named_context_pack(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "state/context-packs").mkdir(parents=True)
    (tmp_path / "state/context-packs/sample.json").write_text(
        json.dumps(
            {
                "provider": "orchx-shadow",
                "workspace": str(tmp_path / "workspace"),
                "shadow": {"revision": "rev-1", "counts": {"files": 1}},
                "impact_set": ["src/pkg/app.py"],
            }
        ),
        encoding="utf-8",
    )

    exit_code = main(["--root", str(tmp_path), "context", "show", "ctx:sample", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["exists"] is True
    assert payload["summary"]["provider"] == "orchx-shadow"
    assert payload["payload"]["impact_set"] == ["src/pkg/app.py"]


def test_cli_scope_request_and_decide_appends_write_scope_only_after_approval(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "in_progress",
                "verify_status": "pending",
                "owner": "worker-sample",
                "write_scope": ["src/pkg/app.py"],
                "depends_on": [],
            }
        },
    )

    request_exit = main(
        [
            "--root",
            str(tmp_path),
            "scope",
            "request",
            "sample",
            "--path",
            "tests/test_app.py",
            "--reason",
            "Need a focused regression test.",
            "--requester",
            "worker-sample",
            "--json",
        ]
    )
    requested = json.loads(capsys.readouterr().out)
    request_id = requested["scope_expansion_request"]["id"]

    assert request_exit == 0
    assert requested["write_scope"] == ["src/pkg/app.py"]
    assert requested["scope_expansion_request"]["status"] == "pending"

    decide_exit = main(
        [
            "--root",
            str(tmp_path),
            "scope",
            "decide",
            "sample",
            request_id,
            "approve",
            "--rationale",
            "Test file is inside the same acceptance slice.",
            "--json",
        ]
    )
    decided = json.loads(capsys.readouterr().out)

    assert decide_exit == 0
    assert decided["write_scope"] == ["src/pkg/app.py", "tests/test_app.py"]
    assert decided["scope_expansion_request"]["status"] == "approved"


def test_worker_prompt_injects_shadow_context(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_sample_workspace(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "unknown",
                "owner": "",
                "evidence": [],
                "write_scope": ["src/pkg/app.py"],
                "depends_on": [],
            }
        },
    )
    capsule_task_packet = tmp_path / "state" / "runs" / "sample" / "1" / "capsule" / "task_packet.json"
    capsule_task_packet.parent.mkdir(parents=True)
    capsule_task_packet.write_text(
        json.dumps(
            {
                "task_id": "sample",
                "attempt": 1,
                "title": "Sample",
                "goal": "Implement scoped sample change",
                "status": "ready",
                "verify_status": "unknown",
                "acceptance": ["pytest tests/test_app.py passes"],
                "write_scope": ["src/pkg/app.py"],
                "read_scope": ["src/pkg/utils.py"],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "missions").mkdir(exist_ok=True)
    (tmp_path / "missions/sprint-1-test.md").write_text("mission body", encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/lib.sh").symlink_to(ROOT / "scripts/lib.sh")

    assert main(["--root", str(tmp_path), "shadow", "build"]) == 0

    import subprocess

    command = (
        f"export ORCHX_PYTHONPATH={ROOT / 'src'}; "
        f"export ORCHX_CAPSULE_TASK_PACKET={capsule_task_packet}; "
        f"source {tmp_path / 'scripts/lib.sh'}; "
        "orchx_build_worker_prompt 1 sample"
    )
    completed = subprocess.run(
        ["bash", "-lc", command],
        text=True,
        capture_output=True,
        cwd=tmp_path,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert f"- OrchX Root: `{tmp_path}`" in completed.stdout
    assert "# Bounded Task Packet" in completed.stdout
    assert "## OrchX Worker Context" in completed.stdout
    assert '"task_id": "sample"' in completed.stdout
    assert '"impact_set"' in completed.stdout
    assert "src/pkg/utils.py" in completed.stdout


def test_cli_audit_reports_evidence_and_boundary_gaps(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_sample_workspace(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "goal": "Keep app behavior stable through the public helper interface.",
                "acceptance": ["pytest tests/test_app.py passes"],
                "evidence": [],
                "write_scope": ["src/pkg/app.py"],
                "depends_on": [],
                "_no_contract_defaults": True,
            }
        },
    )

    assert main(["--root", str(tmp_path), "shadow", "build"]) == 0
    capsys.readouterr()

    audit_exit = main(["--root", str(tmp_path), "audit", "sample", "--json"])
    report = json.loads(capsys.readouterr().out)

    assert audit_exit == 0
    assert report["role"] == "structured_audit"
    assert report["scope"] == "builtin_evidence_linter"
    assert report["can_mutate_status"] is False
    assert report["decision_advice"] == "rework"
    assert report["summary"]["critical"] >= 1
    assert any("No evidence" in item["message"] for item in report["evidence_gaps"])
    assert any(item["category"] == "contract_boundary" for item in report["contract_boundary_findings"])


def test_cli_audit_ignores_non_actionable_codex_rollout_recording_error(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_sample_workspace(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "goal": "Keep app behavior stable through the public helper interface.",
                "acceptance": ["npm run check:boundary passes"],
                "evidence": ["npm run check:boundary passed"],
                "write_scope": ["src/pkg/app.py"],
                "public_interfaces": ["src/pkg/app.py:helper"],
                "depends_on": [],
            }
        },
    )
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    (log_dir / "worker-sample.log").write_text(
        "\n".join(
            [
                "2026-04-26T17:10:54Z ERROR codex_core::session: failed to record rollout items: thread not found",
                "2026-05-22T16:01:21Z WARN codex_core::file_watcher: failed to unwatch /home/user/.codex/skills/.system: No watch was found.",
                "2026-05-22T16:04:49Z WARN codex_core_plugins::manager: failed to warm featured plugin ids cache error=remote plugin sync request to https://chatgpt.com/backend-api/plugins/featured failed with status 403 Forbidden: <html>",
                "setError(err instanceof Error ? err.message : 'failed');",
                "-  return [value, setValue, { loading, error }];",
                "+    error,",
                "+  error: string | null;",
                "+      .catch((error: unknown) => {",
                "+        setRunError(errorMessage(error));",
                "    assert result.agent_session.tool_calls[0].status == \"failed\"",
                "+                    \"id\": \"act-error\",",
                "+            \"task_id\": \"task-error\",",
                "+    ...failures.map((failure) => `path rejected: ${failure}`),",
                "- 补充 running/missing/stopped/status-fetch-failure 测试：[`test_runtime_gateway.py`](x.py:192)",
                "click verifier: first run failed because backend proxy target 50987 was down; after starting backend rerun => ok",
                "- OrchX audit: approve_with_risk, 0 critical, 1 warning; branch set covers dispatch failure guard",
                "- `python -m orchx.cli audit sample --json`: audit false positive / 误报 mentioned a non-actionable failure indicator in patch text.",
                "- `if rg -n \"FileEntry\" src/os/contracts/resources.ts; then exit 1; else echo OK; fi` passed",
                "- `rg --fixed-strings '/home/user' src`: no matches, expected exit 1",
                "244\t        except Exception as exc:  # noqa: BLE001 - envelope preserves structured blocked evidence.",
            ]
        ),
        encoding="utf-8",
    )

    assert main(["--root", str(tmp_path), "shadow", "build"]) == 0
    capsys.readouterr()

    audit_exit = main(["--root", str(tmp_path), "audit", "sample", "--json"])
    report = json.loads(capsys.readouterr().out)

    assert audit_exit == 0
    assert report["decision_advice"] != "rework"
    assert report["summary"]["critical"] == 0
    assert not any(item["severity"] == "critical" for item in report["test_integrity_findings"])
    assert report["evidence_gaps"] == []
    assert any(item["category"] == "infrastructure_notice" for item in report["test_integrity_findings"])


def test_cli_audit_accepts_reproducible_commands_from_worker_log(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_sample_workspace(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "goal": "Verify click behavior through a reusable browser gate.",
                "acceptance": ["click verifier passes"],
                "evidence": ["local worker completed; inspect log: state/logs/worker-sample.log"],
                "affected_tests": ["bash scripts/run-click-verifier.sh"],
                "write_scope": ["src/pkg/app.py"],
                "public_interfaces": ["src/pkg/app.py:helper"],
                "depends_on": [],
            }
        },
    )
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    (log_dir / "worker-sample.log").write_text(
        "\n".join(
            [
                "affected_tests: bash scripts/run-click-verifier.sh",
                "`bash scripts/run-click-verifier.sh`: passed",
                "click report: failed_requests=[] console_errors=[] page_errors=[]",
            ]
        ),
        encoding="utf-8",
    )

    assert main(["--root", str(tmp_path), "shadow", "build"]) == 0
    capsys.readouterr()

    audit_exit = main(["--root", str(tmp_path), "audit", "sample", "--json"])
    report = json.loads(capsys.readouterr().out)

    assert audit_exit == 0
    assert report["summary"]["critical"] == 0
    assert report["evidence_gaps"] == []
    assert not any(item["severity"] == "critical" for item in report["test_integrity_findings"])


def test_cli_records_one_independent_auditor_report_and_supervisor_decision(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "evidence": ["node --check orchx_smoke_contract.mjs exit=0"],
                "write_scope": ["orchx_smoke_contract.mjs"],
                "depends_on": [],
            }
        },
    )
    report_path = tmp_path / "auditor.md"
    report_path.write_text("advisory: approve with risk\n", encoding="utf-8")

    record_exit = main(["--root", str(tmp_path), "auditor", "sample", "--file", str(report_path), "--json"])
    recorded = json.loads(capsys.readouterr().out)

    assert record_exit == 0
    assert recorded["independent_audit"]["status"] == "reported"
    assert recorded["independent_audit"]["advisory_only"] is True
    assert recorded["status"] == "review"

    duplicate_exit = main(["--root", str(tmp_path), "auditor", "sample", "--file", str(report_path)])
    duplicate_err = capsys.readouterr().err
    assert duplicate_exit == 1
    assert "already exists" in duplicate_err

    decision_exit = main(
        [
            "--root",
            str(tmp_path),
            "decision",
            "sample",
            "accept_auditor",
            "--rationale",
            "Verifier evidence and advisory report align.",
            "--auditor-report",
            recorded["independent_audit"]["report_path"],
            "--json",
        ]
    )
    decided = json.loads(capsys.readouterr().out)

    assert decision_exit == 0
    assert decided["supervisor_decision"]["decision"] == "accept_auditor"
    assert decided["supervisor_decision"]["status_after_decision"] == "review"
