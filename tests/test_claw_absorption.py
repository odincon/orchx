import json
import os
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.supervision.audit import build_audit_report  # noqa: E402
from orchx.supervision.autopilot.runner import (  # noqa: E402
    AutopilotOptions,
    AutopilotRunner,
    load_latest_state,
    reconcile_finished_worker_artifacts,
    reconcile_stale_running_tasks,
    run_worker_commands,
    terminate_latest,
)
from orchx.supervision.autopilot import runner as runner_module  # noqa: E402
from orchx.cli import main  # noqa: E402
from orchx.execution.lifecycle import build_startup_evidence, record_worker_lifecycle, worker_ready_snapshot  # noqa: E402
from orchx.tools.mock_agent import run_mock_agent  # noqa: E402
from orchx.execution.packets import build_run_packet  # noqa: E402
from orchx.execution.recovery import apply_recovery, classify_recovery  # noqa: E402
from orchx.supervision.stage_audit import build_stage_audit  # noqa: E402
from orchx.state import StateRepository  # noqa: E402
from orchx.tools import describe_tool_spec, search_tool_specs  # noqa: E402


def write_config(root: Path) -> dict:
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
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "workspace").mkdir()
    return StateRepository(root).load_config()


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    state_dir = root / "state"
    state_dir.mkdir(exist_ok=True)
    normalized: dict[str, dict] = {}
    for task_id, task in tasks.items():
        if not task:
            normalized[task_id] = task
            continue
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
    (state_dir / "tasks.json").write_text(json.dumps({"tasks": normalized}, ensure_ascii=False, indent=2), encoding="utf-8")


def test_lifecycle_records_prompt_acceptance_and_startup_evidence(tmp_path: Path) -> None:
    write_config(tmp_path)
    event = record_worker_lifecycle(
        tmp_path,
        worker_id="worker-alpha",
        task_id="alpha",
        status="prompt_sent",
        payload={"prompt_sent_at": "2020-01-01T00:00:00+00:00"},
    )

    assert event["event_id"].startswith("we-")
    assert worker_ready_snapshot(tmp_path, "worker-alpha")["ready"] is True
    evidence = build_startup_evidence(tmp_path, "worker-alpha")
    assert evidence["classification"] == "prompt_acceptance_timeout"
    assert evidence["prompt_sent_at"]


def test_lifecycle_event_binds_current_task_fence(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "alpha": {
                "status": "claimed",
                "run_id": "run-current",
                "claim_id": "claim-current",
                "attempt": 4,
            }
        },
    )

    event = record_worker_lifecycle(
        tmp_path,
        worker_id="worker-alpha",
        task_id="alpha",
        status="running",
        payload={"pid": 12345},
    )
    worker = StateRepository(tmp_path).load_custom_workers()[0]

    assert event["run_id"] == "run-current"
    assert event["claim_id"] == "claim-current"
    assert event["attempt"] == "4"
    assert worker["run_id"] == "run-current"
    assert worker["claim_id"] == "claim-current"
    assert worker["attempt"] == "4"


def test_lifecycle_treats_stale_finish_as_terminal_not_ready(tmp_path: Path) -> None:
    write_config(tmp_path)
    event = record_worker_lifecycle(
        tmp_path,
        worker_id="worker-alpha",
        task_id="alpha",
        status="stale_finish",
        detail="late finish skipped",
    )

    snapshot = worker_ready_snapshot(tmp_path, "worker-alpha")

    assert event["status"] == "stale_finish"
    assert snapshot["status"] == "stale_finish"
    assert snapshot["terminal"] is True
    assert snapshot["ready"] is False


def test_worker_lifecycle_events_are_atomic_under_parallel_writes(tmp_path: Path) -> None:
    write_config(tmp_path)

    def write_event(index: int) -> None:
        record_worker_lifecycle(
            tmp_path,
            worker_id=f"worker-{index % 5}",
            task_id=f"task-{index}",
            status="running",
            kind="lifecycle",
            detail=f"event {index}",
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(write_event, range(50)))

    path = tmp_path / "state/worker-events.jsonl"
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    seqs = [int(row["seq"]) for row in rows]
    event_ids = [row["event_id"] for row in rows]
    assert len(rows) == 50
    assert len(seqs) == len(set(seqs))
    assert len(event_ids) == len(set(event_ids))


def test_worker_observe_cli_classifies_prompt_accepted_log(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    log_path = tmp_path / "state/logs/worker-alpha.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("starting work\nprompt accepted\n", encoding="utf-8")

    exit_code = main(["--root", str(tmp_path), "worker", "observe", "worker-alpha", "--log", str(log_path), "--json"])
    result = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert result["event"]["status"] == "prompt_accepted"
    assert result["evidence"]["prompt_accepted"] is True


def test_worker_evidence_finalizes_completed_worker_from_log_and_artifact(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "alpha": {
                "status": "in_progress",
                "verify_status": "pending",
                "owner": "worker-alpha",
                "write_scope": ["README.md"],
            }
        },
    )
    (tmp_path / "workspace/README.md").write_text("done", encoding="utf-8")
    log_path = tmp_path / "state/logs/worker-alpha.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("prompt accepted\n✅ Worker 完成！模块: alpha\n已释放锁\n", encoding="utf-8")
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-alpha",
        task_id="alpha",
        status="prompt_accepted",
        payload={"log_path": str(log_path), "prompt_sent_at": "2020-01-01T00:00:00+00:00"},
    )

    evidence = build_startup_evidence(tmp_path, "worker-alpha", log_path=log_path)

    assert evidence["process_alive"] is False
    assert evidence["status"] == "prompt_accepted"
    assert evidence["log_tail"] == []
    assert evidence["log_diagnostic_only"] is True
    assert evidence["write_scope_artifacts"]["existing_count"] == 1


def test_worker_evidence_uses_live_task_lock_when_worker_pid_is_missing(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "alpha": {
                "status": "in_progress",
                "verify_status": "pending",
                "owner": "worker-alpha",
                "write_scope": ["README.md"],
            }
        },
    )
    (tmp_path / "workspace/README.md").write_text("landed", encoding="utf-8")
    lock_path = tmp_path / "state/locks/alpha.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(str(os.getpid()), encoding="utf-8")
    log_path = tmp_path / "state/logs/worker-alpha.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("old attempt: ✅ Worker 完成！模块: alpha\ncurrent attempt: prompt accepted\n", encoding="utf-8")
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-alpha",
        task_id="alpha",
        status="prompt_accepted",
        payload={"log_path": str(log_path), "prompt_sent_at": "2020-01-01T00:00:00+00:00"},
    )

    evidence = build_startup_evidence(tmp_path, "worker-alpha", log_path=log_path)

    assert evidence["pid"] == os.getpid()
    assert evidence["process_alive"] is True
    assert evidence["status"] == "prompt_accepted"


def test_reconcile_finished_worker_artifacts_does_not_review_live_locked_worker(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "alpha": {
                "status": "in_progress",
                "verify_status": "pending",
                "owner": "worker-alpha",
                "write_scope": ["README.md"],
            }
        },
    )
    (tmp_path / "workspace/README.md").write_text("landed", encoding="utf-8")
    lock_path = tmp_path / "state/locks/alpha.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(str(os.getpid()), encoding="utf-8")
    log_path = tmp_path / "state/logs/worker-alpha.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("old attempt: ✅ Worker 完成！模块: alpha\ncurrent attempt: prompt accepted\n", encoding="utf-8")
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-alpha",
        task_id="alpha",
        status="prompt_accepted",
        payload={"log_path": str(log_path), "prompt_sent_at": "2020-01-01T00:00:00+00:00"},
    )

    result = reconcile_finished_worker_artifacts(tmp_path, config, ["alpha"], force=True)

    assert result == []
    assert StateRepository(tmp_path).get_task("alpha")["status"] == "in_progress"


def test_autopilot_review_queue_skips_live_locked_review_task(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "alpha": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-alpha",
                "evidence": ["old artifact reconciliation moved to review"],
            }
        },
    )
    lock_path = tmp_path / "state/locks/alpha.lock"
    lock_path.parent.mkdir(parents=True)
    lock_path.write_text(str(os.getpid()), encoding="utf-8")
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="live-review", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )

    assert runner._review_task_ids(["alpha"]) == []


def test_audit_downgrades_retry_explanations_for_prior_failed_attempt() -> None:
    report = build_audit_report(
        prep_packet={
            "task_id": "sample",
            "task": {
                "id": "sample",
                "status": "review",
                "verify_status": "pending",
                "goal": "Record retry evidence.",
                "acceptance": ["retry response documents previous failure"],
                "evidence": ["npm run verify -> passed"],
                "current_attempt_evidence": ["npm run verify -> passed"],
            },
            "boundary": {"write_scope": ["docs/report.md"], "input_contracts": ["read logs"], "output_contracts": ["report"]},
            "verification": {"affected_tests": ["npm run verify"]},
        },
        log_records=[
            {
                "name": "worker-sample.log",
                "tail": [
                    "Attempt 2 addresses the change request: audit critical finding: Recent logs contain failure/error indicators.",
                    "The only substantive failed command marker found in the prior attempt was `ORCHX_EVENT {\"kind\":\"command\",\"cmd\":\"test -f docs/*.md\",\"status\":\"failed\",\"exit\":2}`.",
                    "That command failed because the shell glob expanded to multiple files; it is prior-attempt evidence only.",
                    "They do not describe a current failed verification command unless paired with a current command record and nonzero exit status.",
                    "| `test -f docs/*.md` | 2 | Attempt 1 evidence only: glob expanded to multiple files. This is the failed command marker addressed by the retry response. |",
                    "| `npm run verify` | 0 | passed |",
                ],
            }
        ],
    )

    assert report["summary"]["critical"] == 0
    assert report["decision_advice"] != "rework"
    assert any(item["category"] == "infrastructure_notice" for item in report["test_integrity_findings"])


def test_audit_downgrades_historical_failure_wording_from_dogfood_reports() -> None:
    report = build_audit_report(
        prep_packet={
            "task_id": "dogfood-report",
            "task": {
                "id": "dogfood-report",
                "status": "review",
                "verify_status": "pending",
                "goal": "Review unattended dogfood stability.",
                "acceptance": ["report records current command evidence"],
                "evidence": ["npm run orchx:health -> exit 0", "test -f docs/report.md -> exit 0"],
                "current_attempt_evidence": ["npm run orchx:health -> exit 0", "test -f docs/report.md -> exit 0"],
            },
            "boundary": {"write_scope": ["docs/report.md"], "input_contracts": ["read reports"], "output_contracts": ["report"]},
            "verification": {"affected_tests": ["npm run orchx:health", "test -f docs/report.md"]},
        },
        log_records=[
            {
                "name": "worker-dogfood-report.log",
                "tail": [
                    "+3. Recovery and retry handling improved once historical failures were separated from current-attempt command results. "
                    "The Sprint 905 synthesis retry showed a real failed marker from `test -f docs/orchx-905-*.md`, caused by shell glob expansion into multiple paths. "
                    "Sprint 906 audit work clarified that prompt text, fenced examples, empty `error` fields, and historical failure wording should not become current critical findings without source and attempt classification.",
                    "| `npm run orchx:health` | 0 | Passed. Runtime health reported 0 scan errors. |",
                    "| `test -f docs/report.md` | 0 | Passed. |",
                ],
            }
        ],
    )

    assert report["summary"]["critical"] == 0
    assert report["decision_advice"] != "rework"
    assert any(item["category"] == "infrastructure_notice" for item in report["test_integrity_findings"])


def test_autopilot_terminate_marks_latest_state_stopped(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    state_dir = tmp_path / "state/autopilot"
    runs_dir = state_dir / "runs"
    runs_dir.mkdir(parents=True)
    state = {
        "run_id": "run-stop",
        "status": "running",
        "pid": 999999999,
        "updated_at": "2020-01-01T00:00:00+00:00",
    }
    (state_dir / "latest.json").write_text(json.dumps(state), encoding="utf-8")
    (runs_dir / "run-stop.json").write_text(json.dumps(state), encoding="utf-8")

    payload = terminate_latest(tmp_path, config)
    latest = load_latest_state(tmp_path, config)
    run_state = json.loads((runs_dir / "run-stop.json").read_text(encoding="utf-8"))

    assert payload["run_id"] == "run-stop"
    assert latest["status"] == "stopped"
    assert latest["stop_reason"] == "manual_terminate"
    assert latest["pid_running"] is False
    assert run_state["status"] == "stopped"


def test_autopilot_terminate_prefers_process_group(tmp_path: Path, monkeypatch) -> None:
    config = write_config(tmp_path)
    state_dir = tmp_path / "state/autopilot"
    runs_dir = state_dir / "runs"
    runs_dir.mkdir(parents=True)
    state = {
        "run_id": "run-stop",
        "status": "running",
        "pid": 12345,
        "updated_at": "2020-01-01T00:00:00+00:00",
    }
    (state_dir / "latest.json").write_text(json.dumps(state), encoding="utf-8")
    (runs_dir / "run-stop.json").write_text(json.dumps(state), encoding="utf-8")
    calls: list[tuple[str, int, int]] = []

    checks = iter([True, True, False, False])
    monkeypatch.setattr(
        "orchx.supervision.autopilot.control.pid_is_running",
        lambda pid: next(checks, False),
    )
    monkeypatch.setattr("orchx.supervision.autopilot.control.os.getpgid", lambda pid: 54321)

    def fake_killpg(pgid: int, sig: int) -> None:
        calls.append(("pg", pgid, sig))

    def fake_kill(pid: int, sig: int) -> None:
        calls.append(("pid", pid, sig))

    monkeypatch.setattr("orchx.supervision.autopilot.control.os.killpg", fake_killpg)
    monkeypatch.setattr("orchx.supervision.autopilot.control.os.kill", fake_kill)

    payload = terminate_latest(tmp_path, config)
    latest = load_latest_state(tmp_path, config)

    assert payload["signal_scope"] == "process_group"
    assert payload["pgid"] == 54321
    assert latest["stop_signal_scope"] == "process_group"
    assert latest["stop_pgid"] == 54321
    assert calls == [("pg", 54321, 15)]


def test_autopilot_active_wave_is_persisted_without_duplicates(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="wave-live-test", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )
    runner._ensure_dirs()

    runner._update_active_wave({"wave": 1, "dispatch": {"status": "starting"}})
    runner._update_active_wave({"wave": 1, "dispatch": {"status": "running"}})
    runner._store_wave({"wave": 1, "dispatch": {"status": "done"}}, active=False)

    latest = load_latest_state(tmp_path, config)
    assert "active_wave" not in latest
    assert len(latest["waves"]) == 1
    assert latest["waves"][0]["dispatch"]["status"] == "done"


def test_autopilot_dispatch_filters_preflight_blocked_candidates(tmp_path: Path, monkeypatch) -> None:
    config = write_config(tmp_path)
    (tmp_path / "config.toml").write_text(
        (tmp_path / "config.toml").read_text(encoding="utf-8")
        + "\n[dispatch]\nallow_shared_worktree_parallel = true\n",
        encoding="utf-8",
    )
    config = StateRepository(tmp_path).load_config()
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    worker_script = scripts_dir / "run-worker.sh"
    worker_script.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    worker_script.chmod(0o755)
    write_tasks(
        tmp_path,
        {
            "bad": {"status": "ready", "verify_status": "unknown", "write_scope": ["bad.md"]},
            "good": {"status": "ready", "verify_status": "unknown", "write_scope": ["good.md"]},
            "third": {"status": "ready", "verify_status": "unknown", "write_scope": ["third.md"]},
        },
    )
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(
            label="partial-preflight",
            sprint="1",
            parallel=2,
            dry_run=True,
            reuse_probe=False,
            shadow_refresh="off",
        ),
    )

    def fake_preflight(task_ids: list[str]) -> dict:
        results = [
            {
                "task_id": task_id,
                "status": "infrastructure_blocked" if task_id == "bad" else "ok",
                "blocked": task_id == "bad",
                "reason": "provider unavailable" if task_id == "bad" else "ok",
                "recommended_mode": "sandbox" if task_id != "bad" else "",
            }
            for task_id in task_ids
        ]
        if any(item["blocked"] for item in results):
            return {"status": "infrastructure_blocked", "results": results, "recommended_mode": ""}
        return {"status": "ok", "results": results, "recommended_mode": "sandbox"}

    monkeypatch.setattr(runner, "_dispatch_preflight", fake_preflight)

    result = runner._dispatch(["bad", "good", "third"])

    assert result["status"] == "dry_run"
    assert result["task_ids"] == ["good", "third"]
    assert result["preflight_blocked_task_ids"] == ["bad"]
    assert result["preflight"]["status"] == "partial_ok"
    assert all(" bad" not in command for command in result["commands"])


def test_completion_policy_continuation_seed_is_planning_only(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(tmp_path, {})
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(
            label="seed-planning-only",
            task_prefixes=["demo-s999"],
            reuse_probe=False,
            shadow_refresh="off",
        ),
    )

    created = runner._materialize_continuation_seed_task({"reason": "max_waves_reached", "next_action": "continue"})
    task = StateRepository(tmp_path).get_task(created[0])
    gate = runner._dependency_gate(created)

    assert task["dispatch_policy"] == "planning-only"
    assert task["planning_only"] is True
    assert task["forbidden_scope"]
    assert task["input_contracts"]
    assert task["output_contracts"]
    assert gate["ready_task_ids"] == []
    assert gate["planning_only_task_ids"] == created


def test_reconcile_finished_worker_artifacts_moves_task_to_review(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    (tmp_path / "workspace/docs").mkdir(parents=True)
    (tmp_path / "workspace/docs/result.md").write_text("done\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-sample",
                "write_scope": ["docs/result.md"],
            }
        },
    )
    log_path = tmp_path / "state/logs/worker-sample.log"
    log_path.parent.mkdir(parents=True)
    log_path.write_text("worker finished\n", encoding="utf-8")
    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-sample",
        task_id="sample",
        status="prompt_accepted",
        payload={"log_path": str(log_path)},
    )
    receipt_dir = tmp_path / "state/runs/sample/1"
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "run_receipt.json").write_text(
        json.dumps(
            {
                "task_id": "sample",
                "attempt": 1,
                "status": "succeeded",
                "exit_code": 0,
                "terminal_at": datetime.now(UTC).isoformat(),
            }
        ),
        encoding="utf-8",
    )

    result = reconcile_finished_worker_artifacts(tmp_path, config, ["sample"], force=True)
    task = StateRepository(tmp_path).get_task("sample")

    assert result[0]["status"] == "review"
    assert task["status"] == "review"
    assert any("autopilot reconciliation" in item for item in task["evidence"])


def test_reconcile_stale_running_task_blocks_dead_worker_and_releases_scope(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    old = datetime.now(UTC) - timedelta(hours=2)
    write_tasks(
        tmp_path,
        {
            "stale": {
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-stale",
                "write_scope": ["src/**"],
                "updated_at": old.isoformat(),
                "claimed_at": old.isoformat(),
                "heartbeat_at": old.isoformat(),
            },
            "next": {
                "status": "ready",
                "verify_status": "unknown",
                "owner": "worker-next",
                "write_scope": ["src/app.ts"],
            },
        },
    )

    result = reconcile_stale_running_tasks(tmp_path, config, ["stale"])
    repo = StateRepository(tmp_path)

    assert result[0]["status"] == "blocked"
    assert repo.get_task("stale")["status"] == "blocked"
    claimed = repo.mutate_task("next", "claim", {"owner": "worker-next"})
    assert claimed["status"] == "claimed"
    assert "stale_worker_inactive" in repo.get_task("stale")["blocked_reason"]


def test_reconcile_stale_running_task_requeues_after_manual_stop(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    old = datetime.now(UTC) - timedelta(hours=2)
    stop_time = old + timedelta(minutes=10)
    write_tasks(
        tmp_path,
        {
            "stale": {
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-stale",
                "write_scope": ["src/**"],
                "updated_at": old.isoformat(),
                "claimed_at": old.isoformat(),
                "heartbeat_at": old.isoformat(),
            }
        },
    )
    stop_path = tmp_path / "state/autopilot/stop.json"
    stop_path.parent.mkdir(parents=True)
    stop_path.write_text(
        json.dumps({"run_id": "run-stop", "requested_at": stop_time.isoformat(), "target_pid": 12345}),
        encoding="utf-8",
    )

    result = reconcile_stale_running_tasks(tmp_path, config, ["stale"])
    task = StateRepository(tmp_path).get_task("stale")

    assert result[0]["status"] == "ready"
    assert result[0]["reason"].startswith("manual_stop_resume")
    assert task["status"] == "ready"
    assert task["requeued_reason"].startswith("manual_stop_resume")
    assert any("requeued inactive worker" in item for item in task["evidence"])


def test_reconcile_stale_running_task_with_existing_evidence_moves_to_review(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    old = datetime.now(UTC) - timedelta(hours=2)
    write_tasks(
        tmp_path,
        {
            "stale": {
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-stale",
                "write_scope": ["docs/report.md"],
                "updated_at": old.isoformat(),
                "heartbeat_at": old.isoformat(),
                "evidence": ["worker: pytest -q passed"],
            }
        },
    )

    result = reconcile_stale_running_tasks(tmp_path, config, ["stale"])
    task = StateRepository(tmp_path).get_task("stale")

    assert result[0]["status"] == "blocked"
    assert task["status"] == "blocked"
    assert "stale worker" in task["blocked_reason"]


def test_run_worker_commands_polls_supervisor_callback(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    calls: list[str] = []

    exit_code = run_worker_commands(
        tmp_path,
        config,
        [("sample", [sys.executable, "-c", "import time; time.sleep(0.7)"])],
        remote=False,
        parallel=1,
        on_poll=lambda: calls.append("poll"),
    )

    assert exit_code == 0
    assert calls


def test_run_worker_commands_preserves_attempt_log_and_updates_latest_pointer(tmp_path: Path) -> None:
    config = write_config(tmp_path)

    exit_code = run_worker_commands(
        tmp_path,
        config,
        [("sample", [sys.executable, "-c", "print('fresh current attempt')"])],
        remote=False,
        parallel=1,
        run_id="run-attempt-log",
    )

    log_path = tmp_path / "state/runs/run-attempt-log/sample/1/worker.log"
    pointer = json.loads(
        (tmp_path / "state/logs/worker-sample.latest.json").read_text(encoding="utf-8")
    )
    assert exit_code == 0
    assert "fresh current attempt" in log_path.read_text(encoding="utf-8")
    assert pointer["run_id"] == "run-attempt-log"
    assert pointer["attempt"] == 1
    assert pointer["log_path"] == str(log_path)


def test_run_worker_commands_stop_reaps_worker_process_group_only(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    pid_file = tmp_path / "worker-pids.json"
    sentinel = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    command = [
        sys.executable,
        "-c",
        (
            "import json, os, subprocess, sys, time; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)']); "
            f"open({str(pid_file)!r},'w').write(json.dumps([os.getpid(),child.pid])); "
            "time.sleep(30)"
        ),
    ]
    polls = 0

    def should_stop() -> bool:
        nonlocal polls
        polls += 1
        return pid_file.exists() and polls >= 2

    try:
        exit_code = run_worker_commands(
            tmp_path,
            config,
            [("sample", command)],
            remote=False,
            parallel=1,
            should_stop=should_stop,
            run_id="run-stop-tree",
        )
        worker_pids = json.loads(pid_file.read_text(encoding="utf-8"))

        assert exit_code == 130
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and any(Path(f"/proc/{pid}").exists() for pid in worker_pids):
            time.sleep(0.05)
        assert all(not Path(f"/proc/{pid}").exists() for pid in worker_pids)
        assert sentinel.poll() is None
        receipt = json.loads(
            (tmp_path / "state/processes/run-stop-tree.stop.json").read_text(encoding="utf-8")
        )
        assert receipt["survivors"] == []
        assert receipt["signaled"]
    finally:
        if sentinel.poll() is None:
            os.killpg(os.getpgid(sentinel.pid), signal.SIGKILL)
        sentinel.wait(timeout=3)


def test_reuse_probe_emits_phase_events_and_times_out(
    tmp_path: Path,
    monkeypatch,
) -> None:
    config = write_config(tmp_path)
    config["autopilot"] = {"reuse_probe_timeout_seconds": 0.1}
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "pending",
                "owner": "worker-sample",
            }
        },
    )
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="reuse-timeout", skip_preflight=True, shadow_refresh="off"),
    )

    def slow_probe(*_args, **_kwargs):
        time.sleep(1)
        return {"status": "ok"}

    monkeypatch.setattr(runner_module, "build_reuse_probe", slow_probe)
    result = runner._build_reuse_probes(["sample"])

    assert result[0]["status"] == "timeout"
    events = (tmp_path / "state/events.jsonl").read_text(encoding="utf-8")
    assert "reuse probe started" in events
    assert "reuse probe timed out" in events


def test_autopilot_retry_fuse_blocks_repeated_same_review_reason(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "write_scope": ["README.md"],
                "attempt": 2,
                "attempts": [
                    {
                        "attempt": 1,
                        "status": "changes_requested",
                        "changes_requested_reason": "audit critical finding: same reason",
                    }
                ],
            }
        },
    )
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="retry-fuse", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )

    decision = runner._request_changes("sample", "audit critical finding: same reason", ["audit repeated"])
    task = StateRepository(tmp_path).get_task("sample")

    assert decision == "block"
    assert task["status"] == "blocked"
    assert task["blocked_reason"].startswith("retry_fuse:")
    assert "audit repeated" in task["evidence"]


def test_autopilot_outcome_gate_mode_can_be_task_strict(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "verify_status": "pending",
                "owner": "worker-sample",
                "write_scope": ["src/app.ts"],
                "outcome_policy": {"mode": "strict"},
            }
        },
    )
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="task-outcome-mode", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )

    assert runner._outcome_gate_mode("sample") == "strict"


def test_autopilot_stop_on_none_continues_when_other_tasks_are_ready(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "blocked": {"status": "blocked", "verify_status": "pending", "write_scope": ["blocked.md"]},
            "ready": {"status": "ready", "verify_status": "unknown", "write_scope": ["ready.md"]},
        },
    )
    runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(
            label="continue-after-blocked",
            stop_on="none",
            skip_preflight=True,
            reuse_probe=False,
            shadow_refresh="off",
        ),
    )

    assert runner._wave_stop_reason({"reviews": [], "dispatch": {}}, ["blocked", "ready"]) == ""


def test_autopilot_stop_on_none_does_not_stop_on_dependency_dispatch_gate(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "blocked": {"status": "blocked", "verify_status": "pending", "write_scope": ["blocked.md"]},
            "ready": {"status": "ready", "verify_status": "unknown", "write_scope": ["ready.md"]},
        },
    )
    wave = {
        "reviews": [],
        "dispatch": {"status": "skipped", "reason": "dependencies_not_satisfied", "task_ids": []},
    }

    failure_runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="dependency-failure", stop_on="failure", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )
    none_runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="dependency-none", stop_on="none", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )

    assert failure_runner._wave_stop_reason(wave, ["blocked", "ready"]) == "dependencies_not_satisfied"
    assert none_runner._wave_stop_reason(wave, ["blocked", "ready"]) == ""


def test_autopilot_stop_policy_controls_browser_and_click_gates(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "ready": {"status": "ready", "verify_status": "unknown", "write_scope": ["ready.md"]},
        },
    )
    wave = {
        "reviews": [],
        "dispatch": {},
        "browser_smoke": [{"exit_code": 1}],
        "click_verifier": {"status": "failed"},
    }

    failure_runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="failure-gates", stop_on="failure", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )
    critical_runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="critical-gates", stop_on="critical", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )
    none_runner = AutopilotRunner(
        tmp_path,
        config,
        AutopilotOptions(label="none-gates", stop_on="none", skip_preflight=True, reuse_probe=False, shadow_refresh="off"),
    )

    assert failure_runner._wave_stop_reason(wave, ["ready"]) == "browser_smoke_failed"
    assert critical_runner._wave_stop_reason(wave, ["ready"]) == "browser_smoke_failed"
    assert none_runner._wave_stop_reason(wave, ["ready"]) == ""


def test_structured_intervention_and_stage_audit_open_intervention(tmp_path: Path) -> None:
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
    repo = StateRepository(tmp_path)
    item = repo.record_intervention(
        task_id="sample",
        message="Need route choice.",
        actor="worker-sample",
        kind="worker_question",
        response_required=True,
        question="Which route should I use?",
        reason="two viable interfaces",
        options=["existing facade", "new adapter"],
        risk="medium",
    )

    assert item["question"] == "Which route should I use?"
    assert item["options"] == ["existing facade", "new adapter"]
    audit = build_stage_audit(repo.snapshot(), task_ids=["sample"])
    assert audit["summary"]["open_intervention_count"] == 1
    assert audit["risks"]["open_intervention_tasks"] == ["sample"]


def test_stage_audit_flags_open_and_answered_agent_requests(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "consumer": {
                "status": "ready",
                "verify_status": "pending",
                "owner": "worker-consumer",
                "write_scope": ["consumer.py"],
            },
            "consumer-answered": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-consumer-answered",
                "write_scope": ["consumer_answered.py"],
                "evidence": ["provider answered import contract"],
            },
            "consumer-resolved": {
                "status": "verified",
                "verify_status": "verified",
                "owner": "worker-consumer-resolved",
                "write_scope": ["consumer_resolved.py"],
                "evidence": ["pytest -q -> passed"],
            },
            "consumer-superseded": {
                "status": "superseded",
                "verify_status": "superseded",
                "owner": "worker-consumer-superseded",
                "write_scope": ["consumer_superseded.py"],
                "evidence": ["supervisor: replaced by consumer-resolved"],
                "superseded_by": "consumer-resolved",
            },
        },
    )
    repo = StateRepository(tmp_path)
    repo.record_agent_request(
        task_id="consumer",
        worker_id="worker-consumer",
        request_type="import_request",
        target_module="provider",
        summary="Need provider.read contract.",
        reason="Consumer should not edit provider internals.",
        requested_contract={"input": "id", "output": "ProviderRecord"},
    )
    answered = repo.record_agent_request(
        task_id="consumer-answered",
        worker_id="worker-consumer-answered",
        request_type="contract_change_request",
        target_module="provider",
        summary="Need provider.write response shape.",
        reason="Review needs stable conformance evidence.",
    )
    repo.answer_agent_request(answered["id"], contract="provider.write(input) -> WriteResult", actor="provider-task")
    resolved = repo.record_agent_request(
        task_id="consumer-resolved",
        worker_id="worker-consumer-resolved",
        request_type="import_request",
        target_module="provider",
        summary="Need resolved import.",
        reason="Already handled.",
    )
    repo.resolve_agent_request(resolved["id"], resolution="consumer adopted existing contract")
    repo.record_agent_request(
        task_id="consumer-superseded",
        worker_id="worker-consumer-superseded",
        request_type="integration_conflict",
        target_module="provider",
        summary="Historical request from a superseded attempt.",
        reason="The task was replaced by a narrower recovery task.",
    )

    audit = build_stage_audit(
        repo.snapshot(),
        task_ids=["consumer", "consumer-answered", "consumer-resolved", "consumer-superseded"],
    )

    assert audit["summary"]["open_agent_request_count"] == 1
    assert audit["summary"]["answered_agent_request_count"] == 1
    assert audit["risks"]["open_agent_request_tasks"] == ["consumer"]
    assert audit["risks"]["answered_agent_request_tasks"] == ["consumer-answered"]
    assert "consumer-resolved" not in audit["risks"]["open_agent_request_tasks"]
    assert "consumer-superseded" not in audit["risks"]["open_agent_request_tasks"]


def test_task_card_derives_minimal_run_packet(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "packet": {
                "title": "Packet task",
                "goal": "Implement packet",
                "write_scope": ["src/a.py"],
                "forbidden_scope": ["src/private.py"],
                "affected_tests": ["pytest tests/test_a.py -q"],
            }
        },
    )

    packet = build_run_packet(tmp_path, config, "packet")

    assert packet["version"] == "orchx.run_packet.v1"
    assert packet["objective"] == "Implement packet"
    assert packet["scope"]["write_scope"] == ["src/a.py"]
    assert packet["acceptance_tests"] == ["pytest tests/test_a.py -q"]


def test_tool_search_and_describe_find_worker_lifecycle() -> None:
    result = search_tool_specs("worker lifecycle startup evidence")

    names = [item["name"] for item in result["matches"]]
    assert "worker-lifecycle" in names
    assert describe_tool_spec("mock-agent")["kind"] == "test_harness"


def test_recovery_recipe_only_auto_recovers_once(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "recover": {
                "status": "blocked",
                "verify_status": "failed",
                "owner": "worker-recover",
                "blocked_reason": "provider 500 failure",
                "write_scope": ["README.md"],
            }
        },
    )

    first = apply_recovery(tmp_path, "recover")
    second = classify_recovery(tmp_path, "recover")

    assert first["action"] == "auto_recovery"
    assert second["auto_recovery_available"] is False
    assert second["requires_supervisor"] is True


def test_mock_agent_runs_handraise_and_writes_artifacts(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "mocked": {
                "status": "in_progress",
                "verify_status": "pending",
                "owner": "mock-mocked",
                "write_scope": ["README.md"],
            }
        },
    )

    result = run_mock_agent(tmp_path, "worker_asks_question", task_id="mocked")

    assert Path(result["path"]).exists()
    assert result["outcome"]["status"] == "waiting_for_supervisor"
    assert StateRepository(tmp_path).list_interventions(task_id="mocked", status="open")
