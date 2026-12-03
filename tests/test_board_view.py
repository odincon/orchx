import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.monitoring.server import (  # noqa: E402
    OrchXRequestHandler,
    build_autopilot_launch_options,
    monitor_auth_required,
    normalize_task_action,
    resolve_intervention_by_id,
)
from orchx.monitoring.launch_preferences import load_launch_preferences, normalize_launch_preferences, save_launch_preferences  # noqa: E402
from orchx.state import StateRepository  # noqa: E402
from orchx.monitoring.view_models import build_board_snapshot, build_provider_catalog, build_worker_audit_snapshot, compact_autopilot  # noqa: E402
from orchx.execution.lifecycle import record_worker_lifecycle  # noqa: E402
from orchx.execution.worker_stream import build_task_progress_gate, build_worker_delta, build_worker_timeline  # noqa: E402


def make_repo(tmp_path: Path, tasks: dict[str, dict]) -> StateRepository:
    (tmp_path / "state").mkdir(exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (tmp_path / "config.toml").write_text(
        "\n".join(
            [
                "[workspace]",
                'root = "."',
                'target = "."',
                "[monitor]",
                'host = "127.0.0.1"',
                "port = 38765",
                "control_enabled = true",
                'auth_required = "auto"',
            ]
        ),
        encoding="utf-8",
    )
    return StateRepository(tmp_path)


def test_launch_preferences_roundtrip_and_launch_options_defaults(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"demo-s160-task": {"status": "ready", "verify_status": "pending"}})

    saved = save_launch_preferences(
        tmp_path,
        repo.config,
        {
            "task_prefix": "demo-s160",
            "provider": "default",
            "mode": "supervisor",
            "parallel": 3,
            "budget_hours": 9,
            "stop_on": "none",
            "git_cadence": "timed",
            "git_cadence_minutes": 45,
            "completion_policy": "continue-project",
            "show_historical": True,
        },
        project_id="demo",
    )

    assert saved["launch_preferences"]["provider"] == ""
    loaded = load_launch_preferences(tmp_path, repo.config, project_id="demo")
    assert loaded["launch_preferences"]["task_prefix"] == "demo-s160"
    assert loaded["launch_preferences"]["completion_policy"] == "continue-project"
    options = build_autopilot_launch_options(SimpleNamespace(root=tmp_path, repository=repo, project_id="demo"))
    assert options["launch_preferences"]["task_prefix"] == "demo-s160"
    assert options["preferences_source"] == "state/monitor/preferences.json"

    try:
        normalize_launch_preferences({"unknown": "nope"})
    except ValueError as exc:
        assert "unknown launch preference fields" in str(exc)
    else:
        raise AssertionError("unknown preference fields must be rejected")


def test_board_snapshot_compacts_supervisor_state_without_debug_snapshot(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("artifact", encoding="utf-8")
    (tmp_path / "state/logs").mkdir(parents=True)
    (tmp_path / "state/logs/old-worker.log").write_text("old line\n", encoding="utf-8")
    (tmp_path / "state/logs/worker-running.log").write_text(
        "\n".join(
            [
                "starting",
                "codex",
                'ORCHX_EVENT {"kind":"progress","phase":"analysis","summary":"checking files"}',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "state/logs/worker.log").write_text("line 1\nline 2\n\n", encoding="utf-8")
    repo = make_repo(
        tmp_path,
        {
            "running": {
                "title": "Running task",
                "owner": "worker-running",
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["README.md"],
                "evidence": ["worker: created README"],
                "heartbeat_at": "2026-05-10T00:00:00+00:00",
                "lease_expires_at": "2099-05-10T00:00:00+00:00",
            },
            "review": {
                "title": "Review task",
                "owner": "worker-review",
                "status": "review",
                "verify_status": "pending",
                "write_scope": ["docs/report.md"],
                "evidence": ["pytest -q passed"],
            },
            "blocked": {
                "title": "Blocked task",
                "owner": "worker-blocked",
                "status": "blocked",
                "verify_status": "unknown",
                "write_scope": ["docs/block.md"],
                "blocked_reason": "needs decision",
            },
            "superseded": {
                "title": "Superseded task",
                "owner": "worker-superseded",
                "status": "superseded",
                "verify_status": "superseded",
                "write_scope": ["docs/old.md"],
                "evidence": ["supervisor: replaced by running task"],
                "superseded_by": "running",
            },
        },
    )
    repo.record_intervention(task_id="running", message="Need supervisor answer", response_required=True)
    repo.record_agent_request(
        task_id="running",
        worker_id="worker-running",
        request_type="import_request",
        target_module="runtime",
        summary="Need runtime build contract",
    )
    repo.record_agent_request(
        task_id="superseded",
        worker_id="worker-superseded",
        request_type="integration_conflict",
        target_module="runtime",
        summary="Historical request from superseded task",
    )

    board = build_board_snapshot(repo, autopilot={"running": True, "policy": {"enabled": True}})

    assert board["task_columns"]["running"][0]["id"] == "running"
    assert board["task_columns"]["review"][0]["id"] == "review"
    assert board["task_columns"]["blocked"][0]["id"] == "blocked"
    running_worker = next(item for item in board["active_workers"] if item["task_id"] == "running")
    assert running_worker["write_scope_artifacts"][0]["exists"] is True
    assert running_worker["latest_progress"] == {}
    assert running_worker["diagnostic_logs_only"] is True
    assert not any(item["kind"] == "worker_progress" for item in board["recent_events"])
    assert board["interventions"][0]["task_id"] == "running"
    assert board["agent_requests"][0]["request_type"] == "import_request"
    assert board["summary"]["open_agent_request_count"] == 1
    assert all(item["task_id"] != "superseded" for item in board["agent_requests"])
    assert board["recent_logs"] == []
    assert "logs" not in board
    assert "manager" not in board
    assert len(board["revision"]) == 16


def test_board_snapshot_does_not_read_raw_logs_by_default(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(tmp_path, {"demo-s160-task": {"status": "ready", "verify_status": "pending"}})

    def fail_load_logs():
        raise AssertionError("raw logs must stay diagnostic-only")

    monkeypatch.setattr(repo, "load_logs", fail_load_logs)

    board = build_board_snapshot(repo, autopilot={"running": False})

    assert board["task_columns"]["ready"][0]["id"] == "demo-s160-task"
    assert board["recent_logs"] == []


def test_board_snapshot_treats_live_locked_review_task_as_running(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "alpha": {
                "title": "Alpha",
                "owner": "worker-alpha",
                "status": "review",
                "verify_status": "pending",
                "write_scope": ["README.md"],
                "evidence": ["old artifact reconciliation moved to review"],
            }
        },
    )
    lock_path = tmp_path / "state/locks/alpha.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(str(os.getpid()), encoding="utf-8")

    board = build_board_snapshot(repo, autopilot={"running": True, "policy": {"enabled": True}})

    assert board["task_columns"]["review"] == []
    assert board["task_columns"]["running"][0]["id"] == "alpha"
    assert board["active_workers"][0]["task_id"] == "alpha"
    assert board["active_workers"][0]["status"] == "in_progress"
    assert board["summary"]["parallel"]["running_count"] == 1


def test_board_snapshot_reports_parallel_bottlenecks(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "ready": {
                "title": "Ready",
                "owner": "worker-ready",
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["README.md"],
            },
            "blocked": {
                "title": "Blocked",
                "owner": "worker-blocked",
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["blocked.md"],
                "depends_on": ["missing"],
            },
        },
    )
    autopilot = {
        "cli_run": {
            "status": "running",
            "pid_running": True,
            "parallel": 3,
            "task_ids": ["ready", "blocked"],
            "waves": [
                {
                    "dependency_gate": {
                        "ready_task_ids": ["ready"],
                        "blocked_count": 2,
                        "planning_only_count": 1,
                    },
                    "dispatch": {
                        "status": "dry_run",
                        "preflight_blocked_task_ids": ["bad"],
                        "deferred_task_ids": [
                            {"task_id": "conflict", "reason": "wave_write_scope_conflict"},
                        ],
                    },
                }
            ],
        }
    }

    board = build_board_snapshot(repo, autopilot=autopilot)

    parallel = board["summary"]["parallel"]
    assert parallel["parallel"] == 3
    assert parallel["ready_count"] == 2
    assert parallel["dependency_blocked_count"] == 2
    assert parallel["preflight_blocked_count"] == 1
    assert parallel["conflict_blocked_count"] == 1
    assert parallel["planning_only_count"] == 1
    assert parallel["parallel_capacity_unused_reason"] == "preflight_blocked"


def test_board_snapshot_compacts_structured_evidence_for_card_rendering(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "structured": {
                "title": "Structured evidence task",
                "owner": "worker-structured",
                "status": "ready",
                "verify_status": "unknown",
                "write_scope": ["docs/report.md"],
                "evidence": [
                    {
                        "kind": "supervisor_state_repair",
                        "status": "ok",
                        "summary": "Reset to ready after planned new scope annotation.",
                        "artifact_refs": ["src/orchx/planning/mission_registration.py"],
                        "blocked_reason_before": "scope_blocked",
                    }
                ],
            }
        },
    )

    board = build_board_snapshot(repo)
    task = board["task_columns"]["ready"][0]

    assert isinstance(task["latest_evidence"][0], str)
    assert "kind=supervisor_state_repair" in task["latest_evidence"][0]
    assert "artifacts=src/orchx/planning/mission_registration.py" in task["latest_evidence"][0]


def test_board_snapshot_filters_stale_risks_when_autopilot_has_current_run_focus(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s126-old-blocker": {
                "title": "Old blocker",
                "owner": "worker-old",
                "status": "blocked",
                "verify_status": "pending",
                "blocked_reason": "stale blocker",
            },
            "demo-s156-current-blocker": {
                "title": "Current blocker",
                "owner": "worker-current",
                "status": "blocked",
                "verify_status": "pending",
                "blocked_reason": "current blocker",
            },
        },
    )

    board = build_board_snapshot(
        repo,
        autopilot={"task_ids": ["demo-s156-current-blocker"], "sprint": "156"},
    )

    assert [item["task_id"] for item in board["alerts"]] == ["demo-s156-current-blocker"]
    assert board["risk_scope"]["mode"] == "current-run"
    assert board["risk_scope"]["hidden_signal_count"] == 1


def test_board_snapshot_filters_stale_risks_to_latest_open_sprint_when_idle(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s126-old-blocker": {
                "title": "Old blocker",
                "owner": "worker-old",
                "status": "blocked",
                "verify_status": "pending",
                "blocked_reason": "stale blocker",
            },
            "demo-s156-current-ready": {
                "title": "Current ready",
                "owner": "",
                "status": "ready",
                "verify_status": "unknown",
            },
            "demo-s156-current-blocker": {
                "title": "Current blocker",
                "owner": "worker-current",
                "status": "blocked",
                "verify_status": "pending",
                "blocked_reason": "current blocker",
            },
        },
    )

    board = build_board_snapshot(repo)

    assert [item["task_id"] for item in board["alerts"]] == ["demo-s156-current-blocker"]
    assert board["risk_scope"]["mode"] == "latest-open-sprint"
    assert board["risk_scope"]["hidden_signal_count"] == 1


def test_board_snapshot_filters_task_columns_to_active_sprint(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s85-old": {
                "title": "Old task",
                "status": "ready",
                "verify_status": "unknown",
            },
            "demo-s156-verified": {
                "title": "Earlier verified task",
                "status": "verified",
                "verify_status": "verified",
            },
            "demo-s160-current": {
                "title": "Current task",
                "status": "ready",
                "verify_status": "unknown",
            },
        },
    )
    repo.set_active_sprint(160)

    board = build_board_snapshot(repo)
    visible_ids = [item["id"] for column in board["task_columns"].values() for item in column]
    historical_ids = [item["id"] for column in board["historical_task_columns"].values() for item in column]

    assert visible_ids == ["demo-s160-current"]
    assert historical_ids == []
    board_with_history = build_board_snapshot(repo, include_historical=True)
    historical_ids = [item["id"] for column in board_with_history["historical_task_columns"].values() for item in column]
    assert "demo-s85-old" in historical_ids
    assert board["risk_scope"]["mode"] == "active-sprint"
    assert board["risk_scope"]["hidden_task_count"] == 2


def test_board_snapshot_prefers_supervisor_scope_over_active_sprint(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s85-old": {"title": "Old task", "status": "ready", "verify_status": "unknown"},
            "demo-s160-current": {"title": "Current task", "status": "ready", "verify_status": "unknown"},
        },
    )
    repo.set_active_sprint(160)

    board = build_board_snapshot(repo, supervisor={"task_ids": ["demo-s85-old"], "status": "running"})
    visible_ids = [item["id"] for column in board["task_columns"].values() for item in column]

    assert visible_ids == ["demo-s85-old"]
    assert board["risk_scope"]["mode"] == "current-supervisor"


def test_launch_options_scope_to_active_sprint_and_keep_historical_separate(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s85-old": {"title": "Old task", "status": "ready", "verify_status": "unknown"},
            "demo-s160-current": {"title": "Current task", "status": "ready", "verify_status": "unknown"},
        },
    )
    repo.set_active_sprint(160)
    context = SimpleNamespace(root=tmp_path, repository=StateRepository(tmp_path))

    options = build_autopilot_launch_options(context)

    assert options["active_sprint"] == "160"
    assert [item["id"] for item in options["tasks"]] == ["demo-s160-current"]
    assert [item["id"] for item in options["historical_tasks"]] == ["demo-s85-old"]
    assert options["recommended_prefixes"][0]["prefix"] == "demo-s160"
    assert options["summary"]["historical_task_count"] == 1


def test_launch_options_prefer_current_supervisor_over_stale_active_sprint(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s153-stale": {"title": "Stale task", "status": "ready", "verify_status": "unknown"},
            "demo-s160-current": {"title": "Current task", "status": "ready", "verify_status": "unknown"},
        },
    )
    repo.set_active_sprint(153)
    latest = tmp_path / "state/supervisor/latest.json"
    latest.parent.mkdir(parents=True, exist_ok=True)
    latest.write_text(
        json.dumps(
            {
                "run_id": "s160-current",
                "status": "needs_attention",
                "task_ids": ["demo-s160-current"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    context = SimpleNamespace(root=tmp_path, repository=StateRepository(tmp_path))

    options = build_autopilot_launch_options(context)

    assert options["active_sprint"] == "160"
    assert options["active_sprint_source"] == "current-supervisor"
    assert [item["id"] for item in options["tasks"]] == ["demo-s160-current"]
    assert [item["id"] for item in options["historical_tasks"]] == ["demo-s153-stale"]


def test_monitor_supervisor_launch_dry_run_preserves_stop_on_none(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s160-current": {
                "title": "Current task",
                "status": "ready",
                "verify_status": "unknown",
                "write_scope": ["README.md"],
            },
        },
    )
    context = SimpleNamespace(root=tmp_path, repository=repo)

    result = OrchXRequestHandler.launch_supervisor_cli(
        object(),
        context,
        {
            "task_prefix": "demo-s160",
            "provider": "default",
            "parallel": 1,
            "budget_hours": 0.1,
            "stop_on": "none",
            "git_cadence": "timed",
            "git_cadence_minutes": 15,
            "completion_policy": "continue-project",
            "dry_run": True,
        },
    )

    assert result["stop_on"] == "none"
    assert result["git_cadence"] == "timed"
    assert result["git_cadence_minutes"] == 15
    assert result["completion_policy"] == "continue-project"
    assert "--stop-on none" in result["command_label"]
    assert "--max-waves" in result["command_label"]
    assert result["max_waves"] >= 24
    assert "--git-cadence timed" in result["command_label"]
    assert "--completion-policy continue-project" in result["command_label"]
    assert result["matched_task_count"] == 1
    assert result["provider"] == ""


def test_monitor_autopilot_launch_treats_default_provider_as_config_default(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s160-current": {
                "title": "Current task",
                "status": "ready",
                "verify_status": "unknown",
                "write_scope": ["README.md"],
            },
        },
    )
    context = SimpleNamespace(root=tmp_path, repository=repo)

    result = OrchXRequestHandler.launch_autopilot_cli(
        object(),
        context,
        {
            "task_prefix": "demo-s160",
            "provider": "default",
            "parallel": 1,
            "budget_hours": 0.1,
            "stop_on": "none",
            "dry_run": True,
        },
    )

    assert result["status"] == "ok"
    assert result["provider"] == ""
    assert "--provider default" not in result["command_label"]
    assert "--stop-on none" in result["command_label"]
    assert "--max-waves" in result["command_label"]
    assert result["max_waves"] >= 24


def test_monitor_launch_accepts_catalog_builtin_codex_provider(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo-s160-current": {
                "title": "Current task",
                "status": "ready",
                "verify_status": "unknown",
                "write_scope": ["README.md"],
            },
        },
    )
    context = SimpleNamespace(root=tmp_path, repository=repo)

    result = OrchXRequestHandler.launch_supervisor_cli(
        object(),
        context,
        {
            "task_prefix": "demo-s160",
            "provider": "codex",
            "parallel": 1,
            "budget_hours": 0.1,
            "stop_on": "none",
            "dry_run": True,
        },
    )

    assert result["status"] == "ok"
    assert result["provider"] == "codex"
    assert "--provider codex" in result["command_label"]


def test_lan_auth_defaults_to_loopback_safe_and_lan_required() -> None:
    assert monitor_auth_required("127.0.0.1", "auto") is False
    assert monitor_auth_required("localhost", "auto") is False
    assert monitor_auth_required("0.0.0.0", "auto") is True
    assert monitor_auth_required("192.168.1.5", "auto") is True
    assert monitor_auth_required("127.0.0.1", "always") is True
    assert monitor_auth_required("0.0.0.0", "never") is False


def test_lan_task_action_alias_and_intervention_resolution(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "sample": {
                "title": "Sample",
                "owner": "worker-sample",
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["README.md"],
                "evidence": [],
            }
        },
    )
    intervention = repo.record_intervention(task_id="sample", message="Answer this")

    assert normalize_task_action("request-changes") == "request_changes"
    resolved = resolve_intervention_by_id(repo, intervention["id"], actor="lan-ui", resolution="done")

    assert resolved["status"] == "resolved"
    assert resolved["resolved_by"] == "lan-ui"


def test_worker_timeline_collects_lifecycle_progress_writes_and_evidence(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "state/logs").mkdir(parents=True)
    (tmp_path / "state/logs/worker-demo.log").write_text(
        "\n".join(
            [
                "starting",
                "codex",
                'ORCHX_EVENT {"kind":"progress","phase":"analysis","summary":"checking files"}',
                "codex",
                'ORCHX_EVENT {"kind":"command","cmd":"npm run test:unit","status":"running"}',
            ]
        ),
        encoding="utf-8",
    )
    repo = make_repo(
        tmp_path,
        {
            "demo": {
                "title": "Demo",
                "owner": "worker-demo",
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["src/app.py"],
                "affected_tests": ["pytest -q"],
                "evidence": ["pytest -q pending"],
            }
        },
    )
    record_worker_lifecycle(tmp_path, worker_id="worker-demo", status="running", task_id="demo", detail="accepted")

    timeline = build_worker_timeline(repo, "worker-demo")

    assert timeline is not None
    assert timeline["worker"]["name"] == "worker-demo"
    assert timeline["task"]["id"] == "demo"
    assert timeline["log"]["total_lines"] == 5
    assert timeline["progress"][0]["summary"] == "checking files"
    assert timeline["writes"][0]["path"] == "src/app.py"
    assert timeline["evidence"]["evidence"] == ["pytest -q pending"]
    assert timeline["lifecycle"][0]["status"] == "running"


def test_provider_catalog_and_worker_audit_handle_local_advisory_provider(tmp_path: Path, monkeypatch) -> None:
    repo = make_repo(
        tmp_path,
        {
            "demo": {
                "title": "Demo",
                "owner": "worker-demo",
                "status": "blocked",
                "verify_status": "unknown",
                "write_scope": ["src/app.py"],
                "blocked_reason": "boundary_review_only_no_sync_back",
                "attempt": 1,
            }
        },
    )
    with (tmp_path / "config.toml").open("a", encoding="utf-8") as handle:
        handle.write(
            "\n[worker.local_models]\n"
            "enabled = true\n"
            "\n[trace]\n"
            "record_raw_events = true\n"
            "allow_hidden_payload_preview = false\n"
            'hidden_thinking = "redact"\n'
            "\n[worker.providers.qwen_local]\n"
            'adapter = "codex"\n'
            'model = "qwen3.6-coder"\n'
            "oss = true\n"
            'local_provider = "ollama"\n'
            'role = "advisory"\n'
        )
    repo = StateRepository(tmp_path)
    (tmp_path / "state/runs/demo/1").mkdir(parents=True)
    (tmp_path / "state/runs/demo/1/run_receipt.json").write_text(
        json.dumps(
            {
                "status": "blocked",
                "provider": {
                    "provider_id": "qwen_local",
                    "adapter": "codex",
                    "model": "qwen3.6-coder",
                    "local_provider": "ollama",
                    "role": "advisory",
                },
                "boundary": {"boundary_grade": "advisory", "can_sync_back": False},
                "blocked_reason": "boundary_review_only_no_sync_back",
                "context_pack": "state/runs/demo/1/capsule/context_pack.json",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("orchx.execution.worker_provider.shutil.which", lambda name: f"/usr/bin/{name}" if name == "codex" else None)

    catalog = build_provider_catalog(repo)
    audit = build_worker_audit_snapshot(repo)

    local = next(item for item in catalog["providers"] if item["provider_id"] == "qwen_local")
    assert catalog["local_models"]["enabled"] is True
    assert catalog["trace"]["record_raw_events"] is True
    assert catalog["trace"]["allow_hidden_payload_preview"] is False
    assert local["oss"] is True
    assert local["enabled"] is True
    assert local["local_provider"] == "ollama"
    assert local["role"] == "advisory"
    row = next(item for item in audit["workers"] if item["task_id"] == "demo")
    assert row["receipt_status"]["provider_id"] == "qwen_local"
    assert row["receipt_status"]["can_sync_back"] is False
    assert row["blockers"][0]["kind"] == "task_blocked"


def test_worker_timeline_includes_provider_trace_events_and_files(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "state/logs").mkdir(parents=True)
    (tmp_path / "state/logs/worker-demo.log").write_text("starting\n", encoding="utf-8")
    trace_dir = tmp_path / "state/traces/worker-demo"
    trace_dir.mkdir(parents=True)
    (trace_dir / "metadata.json").write_text(json.dumps({"worker_id": "worker-demo", "turn_id": "turn-1"}), encoding="utf-8")
    (trace_dir / "turn-1.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "schema": "orchx.trace.v1",
                        "worker_id": "worker-demo",
                        "turn_id": "turn-1",
                        "ts": "2026-05-23T00:00:00+00:00",
                        "event_type": "agent_message",
                        "payload": {"text": "I inspected the scoped files."},
                    }
                ),
                json.dumps(
                    {
                        "schema": "orchx.trace.v1",
                        "worker_id": "worker-demo",
                        "turn_id": "turn-1",
                        "ts": "2026-05-23T00:00:01+00:00",
                        "event_type": "tool_call",
                        "payload": {"tool": "Bash", "args": {"cmd": "pytest -q"}, "status": "passed"},
                    }
                ),
            ]
        ),
        encoding="utf-8",
    )
    repo = make_repo(
        tmp_path,
        {
            "demo": {
                "title": "Demo",
                "owner": "worker-demo",
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["src/app.py"],
                "evidence": [],
            }
        },
    )

    timeline = build_worker_timeline(repo, "worker-demo")

    assert timeline is not None
    assert timeline["trace"]["full_trace_retained"] is True
    assert timeline["trace"]["trace_dir"] == "state/traces/worker-demo"
    assert timeline["trace"]["files"][0]["path"] == "state/traces/worker-demo/turn-1.jsonl"
    assert timeline["trace"]["event_counts"] == {"agent_message": 1, "tool_call": 1}
    assert timeline["trace"]["events"][0]["summary"] == "I inspected the scoped files."
    assert "pytest -q" in timeline["trace"]["events"][1]["summary"]


def test_worker_timeline_hides_hidden_trace_payload_until_explicitly_requested(tmp_path: Path) -> None:
    (tmp_path / "state/logs").mkdir(parents=True)
    (tmp_path / "state/logs/worker-demo.log").write_text("starting\n", encoding="utf-8")
    trace_dir = tmp_path / "state/traces/worker-demo"
    trace_dir.mkdir(parents=True)
    (trace_dir / "turn-1.jsonl").write_text(
        json.dumps(
            {
                "schema": "orchx.trace.v1",
                "worker_id": "worker-demo",
                "turn_id": "turn-1",
                "ts": "2026-05-23T00:00:00+00:00",
                "event_type": "raw",
                "payload": {
                    "adapter": "provider",
                    "payload": {
                        "message": {
                            "content": [
                                {"type": "thinking", "thinking": "raw hidden note"},
                                {"type": "text", "text": "visible note"},
                            ]
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    repo = make_repo(tmp_path, {})

    timeline = build_worker_timeline(repo, "worker-demo")
    raw_timeline = build_worker_timeline(repo, "worker-demo", include_hidden_thinking=True)

    assert timeline is not None
    assert raw_timeline is not None
    event = timeline["trace"]["events"][0]
    raw_event = raw_timeline["trace"]["events"][0]
    assert timeline["trace"]["hidden_payload_events"] == 1
    assert timeline["trace"]["hidden_payload_redacted"] is True
    assert event["hidden_payload_redacted"] is True
    assert "raw hidden note" not in event["payload_preview"]
    assert "hidden_trace_payload" in event["payload_preview"]
    assert raw_timeline["trace"]["hidden_payload_redacted"] is False
    assert raw_event["hidden_payload_redacted"] is False
    assert "raw hidden note" in raw_event["payload_preview"]


def test_worker_timeline_can_open_recent_log_name_as_historical_worker(tmp_path: Path) -> None:
    (tmp_path / "state/logs").mkdir(parents=True)
    (tmp_path / "state/logs/worker-history.log").write_text("old line\n", encoding="utf-8")
    repo = make_repo(tmp_path, {})

    timeline = build_worker_timeline(repo, "worker-history.log")

    assert timeline is not None
    assert timeline["worker"]["name"] == "worker-history"
    assert timeline["worker"]["status"] == "historical"
    assert timeline["log"]["tail"] == ["old line"]


def test_board_does_not_report_preexisting_write_scope_as_current_task_output(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    file_path = tmp_path / "src/utils.ts"
    file_path.write_text("export const value = 1\n", encoding="utf-8")
    os.utime(file_path, (1_700_000_000, 1_700_000_000))
    repo = make_repo(
        tmp_path,
        {
            "blocked": {
                "title": "Blocked preflight task",
                "owner": "worker-blocked",
                "status": "blocked",
                "verify_status": "unknown",
                "updated_at": "2026-05-12T04:17:09+00:00",
                "write_scope": ["src/utils.ts"],
                "blocked_reason": "preflight blocked before worker start",
            }
        },
    )

    board = build_board_snapshot(repo)
    task = board["task_columns"]["blocked"][0]
    timeline = build_worker_timeline(repo, "worker-blocked")

    assert task["last_write_scope_change_at"] == ""
    assert board["active_workers"] == []
    assert timeline is not None
    assert timeline["writes"][0]["changed_in_task"] is False
    assert timeline["stream_state"]["worker_active"] is False


def test_board_autopilot_compacts_cli_longrun_as_running() -> None:
    state = compact_autopilot(
        {
            "running": False,
            "policy": {"enabled": False},
            "cli_run": {
                "run_id": "nightly",
                "status": "running",
                "pid_running": True,
                "updated_at": "2026-05-12T12:00:00+00:00",
            },
        }
    )

    assert state["running"] is True
    assert state["last_tick"] == "2026-05-12T12:00:00+00:00"
    assert state["cli_run"]["run_id"] == "nightly"


def test_board_autopilot_marks_dead_cli_longrun_as_stale() -> None:
    state = compact_autopilot(
        {
            "running": False,
            "policy": {"enabled": False},
            "cli_run": {
                "run_id": "nightly",
                "status": "running",
                "pid_running": False,
                "updated_at": "2026-05-12T12:00:00+00:00",
            },
        }
    )

    assert state["running"] is False
    assert state["cli_run"]["status"] == "stale"
    assert state["cli_run"]["raw_status"] == "running"


def test_board_runtime_marks_dead_supervisor_pid_as_stale(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"demo-s160-task": {"status": "ready", "verify_status": "pending"}})

    board = build_board_snapshot(
        repo,
        supervisor={
            "run_id": "s160-nightly",
            "status": "running",
            "pid_running": False,
            "started_at": "2026-05-24T00:00:00+00:00",
            "updated_at": "2026-05-24T01:00:00+00:00",
            "task_ids": ["demo-s160-task"],
        },
    )

    assert board["supervisor"]["status"] == "stale"
    assert board["runtime"]["mode"] == "supervisor"
    assert board["runtime"]["stale_reason"] == "pid_not_running"
    assert board["runtime"]["elapsed_seconds"] > 0


def test_worker_timeline_keeps_progress_events_outside_log_tail(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "state/logs").mkdir(parents=True)
    lines = ["codex", 'ORCHX_EVENT {"kind":"progress","phase":"analysis","summary":"early marker"}']
    lines.extend(f"filler {index}" for index in range(300))
    lines.extend(["codex", 'ORCHX_EVENT {"kind":"progress","phase":"completion","summary":"late marker"}'])
    (tmp_path / "state/logs/worker-demo.log").write_text("\n".join(lines), encoding="utf-8")
    repo = make_repo(
        tmp_path,
        {
            "demo": {
                "title": "Demo",
                "owner": "worker-demo",
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["src/app.py"],
                "affected_tests": ["pytest -q"],
                "evidence": [],
            }
        },
    )

    timeline = build_worker_timeline(repo, "worker-demo", log_lines=20)

    assert timeline is not None
    assert [event["summary"] for event in timeline["progress"]] == ["early marker", "late marker"]
    assert timeline["progress"][0]["line_no"] == 2


def test_worker_timeline_accepts_bare_orchx_event_markers_but_skips_prompt_examples(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('hello')\n", encoding="utf-8")
    (tmp_path / "state/logs").mkdir(parents=True)
    (tmp_path / "state/logs/worker-demo.log").write_text(
        "\n".join(
            [
                'Example progress marker: ORCHX_EVENT {"kind":"progress","phase":"analysis","summary":"checking contract boundaries"}.',
                'ORCHX_EVENT {"kind":"progress","phase":"analysis","summary":"reading task card and scoped files"}',
                'ORCHX_EVENT {"kind":"progress","phase":"implementation","summary":"writing scoped artifact inside write_scope"}',
                '+ORCHX_EVENT {"kind":"progress","phase":"verification","summary":"diff marker"}',
                '/tmp/log:1:ORCHX_EVENT {"kind":"progress","phase":"verification","summary":"rg marker"}',
                'ORCHX_EVENT {"kind":"progress","phase":"analysis","summary":"reading current module"}',
                'ORCHX_EVENT {"kind":"command","cmd":"rg current ORCHX_EVENT markers in worker log","status":"passed","exit":0}',
            ]
        ),
        encoding="utf-8",
    )
    repo = make_repo(
        tmp_path,
        {
            "demo": {
                "title": "Demo",
                "owner": "worker-demo",
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["src/app.py"],
                "affected_tests": ["pytest -q"],
                "evidence": [],
            }
        },
    )

    timeline = build_worker_timeline(repo, "worker-demo")

    assert timeline is not None
    assert [event["summary"] for event in timeline["progress"]] == [
        "reading current module",
        "rg current ORCHX_EVENT markers in worker log",
    ]


def test_task_progress_gate_reports_missing_public_phase_and_terminal_command(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src/app.py").write_text("print('hello')\n", encoding="utf-8")
    repo = make_repo(
        tmp_path,
        {
            "demo": {
                "title": "Demo",
                "owner": "worker-demo",
                "status": "review",
                "verify_status": "pending",
                "write_scope": ["src/app.py"],
                "evidence": ["worker says ready"],
            }
        },
    )
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-demo",
        task_id="demo",
        status="running",
        kind="progress",
        payload={"phase": "analysis", "summary": "read task card"},
    )
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-demo",
        task_id="demo",
        status="running",
        kind="progress",
        payload={"phase": "implementation", "summary": "edited scoped file"},
    )
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-demo",
        task_id="demo",
        status="running",
        kind="command",
        payload={"cmd": "npm run test:unit", "status": "running"},
    )

    gate = build_task_progress_gate(repo, repo.load_tasks()[0])

    assert gate["status"] == "warning"
    assert gate["missing_phases"] == ["verification", "completion"]
    assert gate["unterminated_commands"][0]["cmd"] == "npm run test:unit"
    assert "missing=verification,completion" in gate["evidence"]


def test_worker_delta_streams_only_new_log_and_write_changes(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    file_path = tmp_path / "src/app.py"
    file_path.write_text("first\n", encoding="utf-8")
    log_path = tmp_path / "state/logs/worker-demo.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("starting\n", encoding="utf-8")
    repo = make_repo(
        tmp_path,
        {
            "demo": {
                "title": "Demo",
                "owner": "worker-demo",
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["src/app.py"],
                "evidence": [],
            }
        },
    )

    first, state = build_worker_delta(repo, "worker-demo", None)
    log_path.write_text("starting\nnext\n", encoding="utf-8")
    file_path.write_text("second change\n", encoding="utf-8")
    second, next_state = build_worker_delta(repo, "worker-demo", state)

    assert first is not None
    assert [event["kind"] for event in first["events"]] == ["snapshot"]
    assert first["events"][0]["writes"][0]["path"] == "src/app.py"
    assert second is not None
    assert next_state is not None
    assert [event["kind"] for event in second["events"]] == ["snapshot", "log", "write"]
    assert second["events"][1]["text"] == "next"
    assert second["events"][2]["status"] == "modified"
