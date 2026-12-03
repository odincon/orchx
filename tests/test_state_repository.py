import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.state import StateRepository  # noqa: E402


def make_repo(tmp_path: Path, tasks: dict[str, dict]) -> StateRepository:
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "tasks.json").write_text(
        json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return StateRepository(tmp_path)


def persisted_task(repo: StateRepository, task_id: str) -> dict:
    raw = json.loads(repo.tasks_path.read_text(encoding="utf-8"))
    return raw["tasks"][task_id]


def ready_task(**overrides: object) -> dict:
    task = {
        "title": "Test task",
        "owner": "",
        "status": "ready",
        "verify_status": "unknown",
        "depends_on": [],
        "write_scope": ["README.md"],
        "acceptance": ["expected behavior is covered"],
        "evidence": [],
    }
    task.update(overrides)
    return task


def test_claim_records_remote_worker_metadata(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"docs": ready_task(write_scope=["README.md"])})

    updated = repo.mutate_task(
        "docs",
        "claim",
        {
            "owner": "worker-c",
            "claim": {
                "worker_id": "worker-c",
                "run_id": "remote-001",
                "command": "scripts/run-remote-worker.sh docs --owner worker-c",
            },
        },
    )

    assert updated["status"] == "claimed"
    assert updated["owner"] == "worker-c"
    assert updated["claim"] == {
        "worker_id": "worker-c",
        "run_id": "remote-001",
        "command": "scripts/run-remote-worker.sh docs --owner worker-c",
    }
    assert isinstance(updated["claimed_at"], str)

    saved = persisted_task(repo, "docs")
    assert saved["claim"]["run_id"] == "remote-001"
    assert saved["claimed_at"] == updated["claimed_at"]


def test_claim_accepts_pending_task_for_autopilot_compatibility(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"docs": ready_task(status="pending", verify_status="pending")})

    updated = repo.mutate_task("docs", "claim", {"owner": "worker-c"})

    assert updated["status"] == "claimed"
    assert updated["verify_status"] == "pending"
    assert updated["owner"] == "worker-c"


def test_claim_blocks_until_dependencies_are_verified_with_evidence(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "upstream": ready_task(
                status="review",
                verify_status="verified",
                evidence=["pytest tests/test_upstream.py"],
            ),
            "downstream": ready_task(depends_on=["upstream"], write_scope=["README.md"]),
        },
    )

    with pytest.raises(ValueError, match="depend|upstream"):
        repo.mutate_task("downstream", "claim", {"owner": "worker-c"})

    assert persisted_task(repo, "downstream")["status"] == "ready"


def test_claim_blocks_when_explicit_conflict_scope_conflicts_with_active_task(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "active": ready_task(
                owner="worker-a",
                status="claimed",
                write_scope=["README.md"],
                conflict_scope=["README.md"],
            ),
            "candidate": ready_task(write_scope=["README.md"], conflict_scope=["README.md"]),
        },
    )

    with pytest.raises(ValueError, match="write_scope|conflict|active"):
        repo.mutate_task("candidate", "claim", {"owner": "worker-c"})

    assert persisted_task(repo, "candidate")["status"] == "ready"


def test_claim_does_not_use_write_scope_as_runtime_lock_when_conflict_scope_is_narrower(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "active": ready_task(
                owner="worker-a",
                status="claimed",
                write_scope=["app-ui/src/**"],
                conflict_scope=["app-ui/src/apps/builtin/studio/**"],
            ),
            "candidate": ready_task(
                write_scope=["app-ui/src/**"],
                conflict_scope=["app-ui/src/apps/builtin/notes/**"],
            ),
        },
    )

    repo.mutate_task("candidate", "claim", {"owner": "worker-c"})
    assert persisted_task(repo, "candidate")["status"] == "claimed"


def test_claim_blocks_when_write_scope_conflicts_with_own_forbidden_scope(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "candidate": ready_task(
                write_scope=["docs/report.md"],
                forbidden_scope=["docs/**"],
            ),
        },
    )

    with pytest.raises(ValueError, match="forbidden_scope"):
        repo.mutate_task("candidate", "claim", {"owner": "worker-c"})

    assert persisted_task(repo, "candidate")["status"] == "ready"


def test_review_requires_evidence(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "docs": ready_task(
                owner="worker-c",
                status="in_progress",
                write_scope=["README.md", "tests/test_state_repository.py"],
            )
        },
    )

    with pytest.raises(ValueError, match="evidence"):
        repo.mutate_task("docs", "review", {"evidence": []})

    assert persisted_task(repo, "docs")["status"] == "in_progress"


def test_approve_requires_review_status_and_preserves_evidence(tmp_path: Path) -> None:
    evidence = [
        "modified: README.md",
        "modified: tests/test_state_repository.py",
        "pytest tests/test_state_repository.py",
    ]
    repo = make_repo(
        tmp_path,
        {
            "ready": ready_task(status="ready"),
            "review": ready_task(
                owner="worker-c",
                status="review",
                verify_status="pending",
                evidence=list(evidence),
            ),
        },
    )

    with pytest.raises(ValueError, match="review"):
        repo.mutate_task("ready", "approve", {})

    updated = repo.mutate_task("review", "approve", {})

    assert updated["status"] == "verified"
    assert updated["verify_status"] == "verified"
    assert updated["evidence"] == evidence
    assert persisted_task(repo, "review")["evidence"] == evidence


def test_approve_appends_supervisor_evidence_without_losing_worker_evidence(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="review",
                verify_status="pending",
                evidence=["worker: pytest passed", "worker: build passed"],
            ),
        },
    )

    updated = repo.mutate_task("review", "approve", {"evidence": ["supervisor: audit reviewed", "worker: build passed"]})

    assert updated["status"] == "verified"
    assert updated["evidence"] == [
        "worker: pytest passed",
        "worker: build passed",
        "supervisor: audit reviewed",
    ]


def test_approve_override_uses_current_attempt_receipt_identity_when_task_run_id_missing(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="review",
                verify_status="pending",
                attempt=2,
                claim_id="",
                run_id="",
                evidence=["worker: repaired CR"],
                attempts=[
                    {"attempt": 1, "status": "changes_requested"},
                    {"attempt": 2, "status": "review"},
                ],
                change_requests=[
                    {
                        "id": "cr-1",
                        "status": "answered",
                        "source_attempt": 1,
                        "blocking_reason": "repair exact blocker",
                        "allowed_paths": ["README.md"],
                        "failure_count": 0,
                    }
                ],
            ),
        },
    )
    evidence = tmp_path / "state/evidence/review/2/repair_gate.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"status":"ok"}\n', encoding="utf-8")
    run_dir = tmp_path / "state/runs/review/2"
    run_dir.mkdir(parents=True)
    (run_dir / "run_receipt.json").write_text(
        json.dumps(
            {
                "status": "ok",
                "attempt": 2,
                "run_id": "run-repair-2",
                "claim_id": "claim-repair-2",
                "finished_at": "2026-07-23T00:00:00Z",
                "exit_code": 0,
            }
        ),
        encoding="utf-8",
    )
    (run_dir / "sync_back_receipt.json").write_text(
        json.dumps(
            {
                "status": "blocked",
                "reason": "sync_back_delete_guard",
                "attempt": 2,
                "run_id": "run-repair-2",
                "claim_id": "claim-repair-2",
            }
        ),
        encoding="utf-8",
    )

    updated = repo.mutate_task(
        "review",
        "approve",
        {
            "override": {
                "reason": "repair gate passed on target tree; stale sync-back blocker is accepted for this CR",
                "risks": ["delete repair was limited to the CR allowed path"],
                "evidence_refs": ["state/evidence/review/2/repair_gate.json"],
                "artifact_refs": ["state/evidence/review/2/repair_gate.json"],
            }
        },
    )

    assert updated["status"] == "verified"
    assert updated["change_requests"][-1]["status"] == "resolved"
    assert updated["supervisor_override"]["run_id"] == "run-repair-2"
    assert updated["supervisor_override"]["claim_id"] == "claim-repair-2"
    assert updated["supervisor_override"]["hash_status"] == "verified"


def test_snapshot_builds_one_read_index_without_n_plus_one_state_scans(
    tmp_path: Path,
    monkeypatch,
) -> None:
    tasks = {
        f"task-{index:04d}": ready_task(
            owner=f"worker-{index:04d}",
            status="ready",
            evidence=["x" * 4096],
        )
        for index in range(1000)
    }
    repo = make_repo(tmp_path, tasks)
    counts = {"tasks": 0, "interventions": 0, "requests": 0}
    original_read = repo._read_raw_tasks
    original_interventions = repo.list_interventions
    original_requests = repo.agent_request_store.list

    def counted_read():
        counts["tasks"] += 1
        return original_read()

    def counted_interventions(**kwargs):
        counts["interventions"] += 1
        return original_interventions(**kwargs)

    def counted_requests(**kwargs):
        counts["requests"] += 1
        return original_requests(**kwargs)

    monkeypatch.setattr(repo, "_read_raw_tasks", counted_read)
    monkeypatch.setattr(repo, "list_interventions", counted_interventions)
    monkeypatch.setattr(repo.agent_request_store, "list", counted_requests)

    snapshot = repo.snapshot(include_logs=False)

    assert len(snapshot["tasks"]) == 1000
    assert counts == {"tasks": 1, "interventions": 1, "requests": 1}


def test_project_metadata_exposes_live_workspace_vcs_and_sync_back(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'name = "demo-current"',
                'root = "workspace"',
                'target = "."',
                "[profile]",
                'id = "test"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    metadata_dir = tmp_path / "state" / "workspaces" / "task-a"
    metadata_dir.mkdir(parents=True)
    (metadata_dir / "metadata.json").write_text(
        json.dumps(
            {
                "task_id": "task-a",
                "strategy": "copy",
                "source_target": str(workspace.resolve()),
                "sync_back_at": "2026-05-18T12:00:00+00:00",
                "sync_back": {
                    "status": "ok",
                    "changed_count": 1,
                    "changed": [{"path": "app-backend/runtime/assistant/intent.py", "action": "upsert"}],
                },
            }
        ),
        encoding="utf-8",
    )

    project = StateRepository(tmp_path).load_project_metadata({})

    assert project["vcs"]["status"] == "unavailable"
    assert project["vcs"]["reason"] == "no_git_repository_found"
    assert project["vcs"]["recent_sync_back"] == {
        "task_id": "task-a",
        "status": "ok",
        "reason": "",
        "changed_count": 1,
        "changed_files": [{"path": "app-backend/runtime/assistant/intent.py", "action": "upsert"}],
        "captured_at": "2026-05-18T12:00:00+00:00",
        "strategy": "copy",
    }


def test_supersede_closes_task_with_required_evidence(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "obsolete": ready_task(
                status="blocked",
                verify_status="pending",
                evidence=[],
            )
        },
    )

    with pytest.raises(ValueError, match="reason"):
        repo.mutate_task("obsolete", "supersede", {"evidence": ["replacement task verified"]})

    with pytest.raises(ValueError, match="evidence"):
        repo.mutate_task("obsolete", "supersede", {"reason": "replaced by broader OS audit"})

    updated = repo.mutate_task(
        "obsolete",
        "supersede",
        {
            "reason": "replaced by broader OS audit",
            "superseded_by": "os-base-operation-audit",
            "evidence": ["supervisor: superseded by os-base-operation-audit"],
        },
    )

    assert updated["status"] == "superseded"
    assert updated["verify_status"] == "superseded"
    assert updated["superseded_by"] == "os-base-operation-audit"
    assert updated["evidence_status"] == "present"
    assert updated["evidence"] == ["supervisor: superseded by os-base-operation-audit"]
    assert persisted_task(repo, "obsolete")["closed_at"]


def test_append_evidence_preserves_review_status_and_verify_status(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="review",
                verify_status="pending",
                evidence=["worker: pytest passed"],
            ),
        },
    )

    updated = repo.mutate_task(
        "review",
        "append_evidence",
        {"evidence": ["supervisor: structured audit reviewed", "worker: pytest passed"]},
    )

    assert updated["status"] == "review"
    assert updated["verify_status"] == "pending"
    assert updated["evidence_status"] == "present"
    assert updated["evidence"] == [
        "worker: pytest passed",
        "supervisor: structured audit reviewed",
    ]
    supervisor_ref = next(
        item
        for item in updated["evidence_refs"]
        if item.get("value") == "supervisor: structured audit reviewed"
    )
    assert supervisor_ref["type"] == "note"
    assert supervisor_ref["source"] == "append_evidence"
    assert persisted_task(repo, "review")["evidence_appended_at"]


def test_review_is_idempotent_for_worker_finalization(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="review",
                verify_status="pending",
                evidence=["worker: tests passed"],
            ),
        },
    )

    updated = repo.mutate_task(
        "review",
        "review",
        {"evidence": ["launcher: local worker completed", "worker: tests passed"]},
    )

    assert updated["status"] == "review"
    assert updated["verify_status"] == "pending"
    assert updated["evidence"] == [
        "worker: tests passed",
        "launcher: local worker completed",
    ]


def test_late_review_after_verified_keeps_verified_status(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="verified",
                verify_status="verified",
                evidence=["worker: tests passed", "supervisor: approved"],
                attempts=[
                    {
                        "attempt": 1,
                        "status": "verified",
                        "evidence": ["worker: tests passed", "supervisor: approved"],
                    }
                ],
            ),
        },
    )

    updated = repo.mutate_task(
        "review",
        "review",
        {"evidence": ["launcher: local worker completed", "worker: tests passed"]},
    )

    assert updated["status"] == "verified"
    assert updated["verify_status"] == "verified"
    assert updated["evidence"] == [
        "worker: tests passed",
        "supervisor: approved",
        "launcher: local worker completed",
    ]
    assert updated["attempts"][-1]["status"] == "verified"
    assert updated["attempts"][-1]["evidence"] == [
        "worker: tests passed",
        "supervisor: approved",
        "launcher: local worker completed",
    ]


def test_request_changes_tracks_attempt_and_change_request_history(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="review",
                verify_status="pending",
                attempt=1,
                evidence=["worker: stale build passed"],
                attempts=[
                    {
                        "attempt": 1,
                        "status": "review",
                        "evidence": ["worker: stale build passed"],
                    }
                ],
            ),
        },
    )

    changed = repo.mutate_task("review", "request_changes", {"reason": "wire contract mismatch"})

    assert changed["status"] == "ready"
    assert changed["verify_status"] == "changes_requested"
    assert changed["change_requests"][-1]["status"] == "open"
    assert changed["change_requests"][-1]["reason"] == "wire contract mismatch"
    assert changed["change_requests"][-1]["blocking_reason"] == "wire contract mismatch"
    assert changed["change_requests"][-1]["allowed_paths"] == ["README.md"]
    assert changed["attempts"][-1]["status"] == "changes_requested"
    assert changed["attempts"][-1]["changes_requested_reason"] == "wire contract mismatch"

    claimed = repo.mutate_task("review", "claim", {"owner": "worker-c"})
    assert claimed["attempt"] == 2
    assert claimed["attempts"][-1]["attempt"] == 2
    assert claimed["attempts"][-1]["evidence"] == []
    assert claimed["change_requests"][-1]["status"] == "open"
    assert claimed["execution_mode"] == "change_request_repair"
    assert claimed["repair_cr_id"] == "cr-1"
    assert claimed["attempts"][-1]["execution_mode"] == "change_request_repair"

    reviewed = repo.mutate_task("review", "start", {})
    reviewed = repo.mutate_task("review", "review", {"evidence": ["worker: fixed mismatch", "pytest -q"]})
    assert reviewed["verify_status"] == "pending"
    assert reviewed["change_requests"][-1]["status"] == "open"
    assert reviewed["attempts"][-1]["evidence"] == ["worker: fixed mismatch", "pytest -q"]
    assert "worker: stale build passed" in reviewed["evidence"]


def test_request_changes_allowed_paths_must_stay_inside_write_scope(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                status="review",
                verify_status="pending",
                write_scope=["src/app.py"],
            ),
        },
    )

    with pytest.raises(ValueError, match="allowed_paths must stay inside write_scope"):
        repo.mutate_task(
            "review",
            "request_changes",
            {"reason": "repair exact file", "allowed_paths": ["tests/test_app.py"]},
        )

    changed = repo.mutate_task(
        "review",
        "request_changes",
        {
            "reason": "repair exact file",
            "allowed_paths": ["tests/test_app.py"],
            "scope_expansion_approved_by": "supervisor",
            "scope_decision_ref": "scope-1",
        },
    )

    request = changed["change_requests"][-1]
    assert request["allowed_paths"] == ["tests/test_app.py"]
    assert request["scope_expansion_approved_by"] == "supervisor"
    assert request["scope_decision_ref"] == "scope-1"


def test_request_changes_unknown_verification_command_id_fails_closed(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(status="review", verify_status="pending"),
        },
    )

    with pytest.raises(ValueError, match="unknown verification command id"):
        repo.mutate_task(
            "review",
            "request_changes",
            {"reason": "run exact gate", "verification_command_ids": ["missing_gate"]},
        )


def test_scope_expansion_requires_supervisor_decision_before_write_scope_changes(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="in_progress",
                write_scope=["src/app.py"],
                forbidden_scope=["secrets"],
            ),
        },
    )

    requested = repo.request_scope_expansion(
        "review",
        paths=["tests/test_app.py"],
        reason="Need to add coverage for the changed public behavior.",
        requested_by="worker-c",
    )
    request_id = requested["scope_expansion_request"]["id"]

    saved = persisted_task(repo, "review")
    assert saved["write_scope"] == ["src/app.py"]
    assert saved["scope_expansion_requests"][0]["status"] == "pending"

    decided = repo.decide_scope_expansion(
        "review",
        request_id=request_id,
        decision="approve",
        rationale="The requested test file verifies the declared acceptance criteria.",
        decided_by="supervisor",
    )

    assert decided["write_scope"] == ["src/app.py", "tests/test_app.py"]
    assert decided["scope_expansion_requests"][0]["status"] == "approved"
    assert decided["scope_expansion_requests"][0]["request_timing"] == "pre_requested"


def test_post_facto_scope_expansion_cannot_be_autopilot_approved(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="in_progress",
                write_scope=["src/app.py"],
                forbidden_scope=[],
            ),
        },
    )

    requested = repo.request_scope_expansion(
        "review",
        paths=["tests/test_app.py"],
        reason="sync-back found an out-of-scope test file after worker execution.",
        requested_by="worker-c",
        details={
            "source": "isolated_sync_back",
            "request_timing": "post_facto_detected",
            "changed_paths": ["tests/test_app.py"],
        },
    )
    request_id = requested["scope_expansion_request"]["id"]

    with pytest.raises(ValueError, match="post_facto_detected"):
        repo.decide_scope_expansion(
            "review",
            request_id=request_id,
            decision="approve",
            rationale="autopilot cannot approve post-facto changes",
            decided_by="autopilot-supervisor",
        )

    saved = persisted_task(repo, "review")
    assert saved["write_scope"] == ["src/app.py"]
    assert saved["scope_expansion_requests"][0]["status"] == "pending"
    assert saved["scope_expansion_requests"][0]["request_timing"] == "post_facto_detected"

    decided = repo.decide_scope_expansion(
        "review",
        request_id=request_id,
        decision="approve",
        rationale="Human supervisor reviewed the post-facto expansion context.",
        decided_by="supervisor",
    )

    assert decided["write_scope"] == ["src/app.py", "tests/test_app.py"]
    assert decided["scope_expansion_requests"][0]["status"] == "approved"


def test_scope_expansion_approval_blocks_forbidden_scope(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "review": ready_task(
                owner="worker-c",
                status="in_progress",
                write_scope=["src/app.py"],
                forbidden_scope=["secrets"],
            ),
        },
    )
    requested = repo.request_scope_expansion(
        "review",
        paths=["secrets/token.txt"],
        reason="Need to inspect a generated credential.",
        requested_by="worker-c",
    )

    with pytest.raises(ValueError, match="forbidden_scope"):
        repo.decide_scope_expansion(
            "review",
            request_id=requested["scope_expansion_request"]["id"],
            decision="approve",
            rationale="unsafe request",
            decided_by="supervisor",
        )

    assert persisted_task(repo, "review")["write_scope"] == ["src/app.py"]


def test_snapshot_adds_notice_for_live_heartbeat_without_write_progress(tmp_path: Path) -> None:
    workspace_file = tmp_path / "src/app.py"
    workspace_file.parent.mkdir()
    workspace_file.write_text("print('old')\n", encoding="utf-8")
    old = datetime.now(tz=UTC) - timedelta(minutes=10)
    os.utime(workspace_file, (old.timestamp(), old.timestamp()))
    future = datetime.now(tz=UTC) + timedelta(minutes=5)

    repo = make_repo(
        tmp_path,
        {
            "slow": ready_task(
                status="in_progress",
                owner="worker-slow",
                write_scope=["src/app.py"],
                updated_at=old.isoformat(),
                heartbeat_at=datetime.now(tz=UTC).isoformat(),
                lease_expires_at=future.isoformat(),
            )
        },
    )

    snapshot = repo.snapshot()

    notices = [alert for alert in snapshot["alerts"] if alert.get("category") == "heartbeat_no_write"]
    assert len(notices) == 1
    assert notices[0]["level"] == "notice"
    assert notices[0]["advisory"] is True
    assert snapshot["summary"]["healthy"] is True


def test_snapshot_suppresses_no_write_notice_after_recent_write(tmp_path: Path) -> None:
    workspace_file = tmp_path / "src/app.py"
    workspace_file.parent.mkdir()
    workspace_file.write_text("print('fresh')\n", encoding="utf-8")
    old = datetime.now(tz=UTC) - timedelta(minutes=10)
    future = datetime.now(tz=UTC) + timedelta(minutes=5)

    repo = make_repo(
        tmp_path,
        {
            "fresh": ready_task(
                status="in_progress",
                owner="worker-fresh",
                write_scope=["src/app.py"],
                updated_at=old.isoformat(),
                heartbeat_at=datetime.now(tz=UTC).isoformat(),
                lease_expires_at=future.isoformat(),
            )
        },
    )

    snapshot = repo.snapshot()

    assert [alert for alert in snapshot["alerts"] if alert.get("category") == "heartbeat_no_write"] == []


def test_snapshot_warns_when_evidence_exists_before_review_lifecycle(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "stuck": ready_task(
                status="ready",
                verify_status="unknown",
                evidence=["worker: pytest passed"],
            ),
            "changes": ready_task(
                status="ready",
                verify_status="changes_requested",
                evidence=["worker: earlier attempt failed review"],
            ),
        },
    )

    snapshot = repo.snapshot()

    alerts = [alert for alert in snapshot["alerts"] if alert.get("category") == "evidence_state_mismatch"]
    assert len(alerts) == 1
    assert alerts[0]["task_id"] == "stuck"
    assert alerts[0]["level"] == "warning"


def test_snapshot_adds_notice_for_live_worker_log_without_review_evidence(tmp_path: Path) -> None:
    old = datetime.now(tz=UTC) - timedelta(minutes=8)
    recent = datetime.now(tz=UTC)
    future = datetime.now(tz=UTC) + timedelta(minutes=5)
    repo = make_repo(
        tmp_path,
        {
            "stalled": ready_task(
                status="in_progress",
                owner="worker-stalled",
                updated_at=old.isoformat(),
                heartbeat_at=recent.isoformat(),
                lease_expires_at=future.isoformat(),
                evidence=[],
            )
        },
    )
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    worker_log = log_dir / "worker-stalled.log"
    worker_log.write_text("pytest passed but final response not recorded yet\n", encoding="utf-8")
    os.utime(worker_log, (recent.timestamp(), recent.timestamp()))

    snapshot = repo.snapshot()

    notices = [alert for alert in snapshot["alerts"] if alert.get("category") == "worker_finalization_stalled"]
    assert len(notices) == 1
    assert notices[0]["level"] == "notice"
    assert notices[0]["advisory"] is True
    assert snapshot["summary"]["healthy"] is True


def test_snapshot_suppresses_finalization_notice_when_evidence_exists(tmp_path: Path) -> None:
    old = datetime.now(tz=UTC) - timedelta(minutes=8)
    recent = datetime.now(tz=UTC)
    future = datetime.now(tz=UTC) + timedelta(minutes=5)
    repo = make_repo(
        tmp_path,
        {
            "complete": ready_task(
                status="in_progress",
                owner="worker-complete",
                updated_at=old.isoformat(),
                heartbeat_at=recent.isoformat(),
                lease_expires_at=future.isoformat(),
                evidence=["worker: pytest passed"],
            )
        },
    )
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    worker_log = log_dir / "worker-complete.log"
    worker_log.write_text("pytest passed\n", encoding="utf-8")
    os.utime(worker_log, (recent.timestamp(), recent.timestamp()))

    snapshot = repo.snapshot()

    assert [alert for alert in snapshot["alerts"] if alert.get("category") == "worker_finalization_stalled"] == []


def test_intervention_records_open_mailbox_and_resolves(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "sample": ready_task(
                status="in_progress",
                verify_status="pending",
                owner="worker-sample",
            )
        },
    )

    intervention = repo.record_intervention(
        task_id="sample",
        message="Please answer the verifier concern before review.",
        actor="supervisor",
        response_required=True,
    )

    assert intervention["status"] == "open"
    snapshot = repo.snapshot()
    task = next(item for item in snapshot["tasks"] if item["id"] == "sample")
    assert task["mailbox_count"] == 1
    assert any(alert.get("task_id") == "sample" and "follow-up requests" in alert.get("message", "") for alert in snapshot["alerts"])

    resolved = repo.resolve_intervention("sample", intervention["id"], resolution="worker responded")
    assert resolved["status"] == "resolved"
    assert repo.list_interventions(task_id="sample", status="open") == []


def test_response_required_intervention_records_delivery_and_provider_ack(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"sample": ready_task(status="in_progress")})
    item = repo.record_intervention(
        task_id="sample",
        message="Retain the evidence hash.",
        response_required=True,
    )

    delivered = repo.mark_intervention_delivery(
        "sample",
        item["id"],
        provider="codex",
        channel="same_session_resume",
    )
    acknowledged = repo.acknowledge_intervention(
        "sample",
        item["id"],
        response_ref="state/runs/sample/1/intervention-response.txt",
    )

    assert delivered["delivery_status"] == "delivered"
    assert acknowledged["provider_ack_status"] == "acknowledged"
    assert acknowledged["status"] == "acknowledged"


def test_agent_request_records_contract_handshake_lifecycle(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"consumer": ready_task(owner="worker-consumer")})

    created = repo.record_agent_request(
        task_id="consumer",
        worker_id="worker-consumer",
        request_type="import_request",
        target_module="runtime",
        summary="Need build contract",
        reason="preview gate needs build evidence",
        requested_contract={"input": "projectRoot", "output": "BuildResult"},
        affected_interfaces=["runtime.build"],
    )
    routed = repo.route_agent_request(created["id"], owner="runtime-task", actor="architect")
    answered = repo.answer_agent_request(created["id"], contract="runtime.build(projectRoot) -> BuildResult", actor="runtime-task")
    accepted = repo.decide_agent_request(created["id"], decision="accept", reason="contract is sufficient", actor="supervisor")
    resolved = repo.resolve_agent_request(created["id"], resolution="consumer adopted contract", actor="supervisor")

    assert created["status"] == "open"
    assert routed["status"] == "routed"
    assert routed["owner"] == "runtime-task"
    assert answered["status"] == "answered"
    assert "BuildResult" in answered["owner_response"]
    assert accepted["status"] == "accepted"
    assert accepted["supervisor_decision"]["decision"] == "accept"
    assert resolved["status"] == "resolved"
    assert repo.list_agent_requests(status="open") == []
    assert repo.list_agent_requests(status="resolved")[0]["id"] == created["id"]


def test_superseded_agent_request_does_not_count_as_mailbox(tmp_path: Path) -> None:
    repo = make_repo(
        tmp_path,
        {
            "active": ready_task(owner="worker-active", status="ready", verify_status="pending"),
            "old": ready_task(
                owner="worker-old",
                status="superseded",
                verify_status="superseded",
                evidence=["supervisor: replaced by active"],
            ),
        },
    )
    repo.record_agent_request(
        task_id="active",
        worker_id="worker-active",
        request_type="import_request",
        target_module="provider",
        summary="Need provider contract.",
    )
    repo.record_agent_request(
        task_id="old",
        worker_id="worker-old",
        request_type="integration_conflict",
        target_module="provider",
        summary="Historical request from superseded task.",
    )

    counts = repo.read_mailbox_counts()

    assert counts["active"] == 1
    assert counts["worker-active"] == 1
    assert "old" not in counts
    assert "worker-old" not in counts


def test_agent_request_ingests_orchx_request_marker_once(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"consumer": ready_task(owner="worker-consumer")})
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    (log_dir / "worker-consumer.log").write_text(
        "\n".join(
            [
                "starting",
                'ORCHX_REQUEST {"request_type":"export_request","target_module":"files","summary":"Expose file analysis output","reason":"assistant needs stable card shape","requested_contract":{"output":"FileAnalysisResult"},"affected_interfaces":["files.analysis"],"risk":"medium"}',
            ]
        ),
        encoding="utf-8",
    )

    first = repo.ingest_agent_request_markers_from_logs()
    second = repo.ingest_agent_request_markers_from_logs()
    requests = repo.list_agent_requests(status="")

    assert len(first) == 1
    assert second == [first[0]]
    assert len([item for item in requests if item["request_type"] == "export_request"]) == 1
    assert requests[0]["task_id"] == "consumer"


def test_agent_request_ingest_ignores_fenced_prompt_examples(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"consumer": ready_task(owner="worker-consumer")})
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    (log_dir / "worker-consumer.log").write_text(
        "\n".join(
            [
                "prompt packet",
                "```text",
                'ORCHX_REQUEST {"request_type":"import_request","target_module":"runtime","summary":"Prompt example only","reason":"example","requested_contract":{"input":"projectRoot","output":"BuildResult"}}',
                "```",
                'ORCHX_REQUEST {"request_type":"export_request","target_module":"files","summary":"Expose file analysis output","reason":"assistant needs stable card shape","requested_contract":{"output":"FileAnalysisResult"},"affected_interfaces":["files.analysis"],"risk":"medium"}',
            ]
        ),
        encoding="utf-8",
    )

    created = repo.ingest_agent_request_markers_from_logs()
    requests = repo.list_agent_requests(status="")

    assert len(created) == 1
    assert len(requests) == 1
    assert requests[0]["request_type"] == "export_request"
    assert requests[0]["summary"] == "Expose file analysis output"


def test_agent_request_ingest_keeps_fence_state_when_tail_starts_inside_block(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"consumer": ready_task(owner="worker-consumer")})
    log_dir = tmp_path / "state/logs"
    log_dir.mkdir(parents=True)
    lines = [
        "prompt packet",
        "```text",
        'ORCHX_REQUEST {"request_type":"import_request","target_module":"runtime","summary":"Prompt example only","reason":"example","requested_contract":{"input":"projectRoot","output":"BuildResult"}}',
    ]
    lines.extend(f"prompt filler {index}" for index in range(12))
    lines.extend(
        [
            "```",
            "codex",
            'ORCHX_REQUEST {"request_type":"export_request","target_module":"files","summary":"Expose file analysis output","reason":"assistant needs stable card shape","requested_contract":{"output":"FileAnalysisResult"},"affected_interfaces":["files.analysis"],"risk":"medium"}',
        ]
    )
    (log_dir / "worker-consumer.log").write_text("\n".join(lines), encoding="utf-8")

    created = repo.ingest_agent_request_markers_from_logs(max_lines_per_log=10)
    requests = repo.list_agent_requests(status="")

    assert len(created) == 1
    assert len(requests) == 1
    assert requests[0]["request_type"] == "export_request"
    assert requests[0]["summary"] == "Expose file analysis output"


def test_scope_expansion_maps_to_agent_request_read_model(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {"sample": ready_task(write_scope=["src/app.py"])})

    task = repo.request_scope_expansion(
        "sample",
        paths=["src/contracts.py"],
        reason="shared contract required",
        requested_by="worker-sample",
    )
    request = repo.list_agent_requests(status="open", request_type="scope_expansion_request")[0]

    assert task["scope_expansion_request"]["status"] == "pending"
    assert request["request_type"] == "scope_expansion_request"
    assert request["affected_interfaces"] == ["src/contracts.py"]


def test_custom_agent_keeps_domain_and_heartbeat(tmp_path: Path) -> None:
    repo = make_repo(tmp_path, {})

    agent = repo.add_worker(
        {
            "name": "architecture-agent",
            "role": "architect",
            "agent_kind": "persistent_lane_agent",
            "domain": "contracts",
            "capabilities": ["plan", "review"],
            "workspace_scope": ["src/orchx/"],
        }
    )
    updated = repo.heartbeat_worker("architecture-agent", status="idle")

    assert agent["domain"] == "contracts"
    assert updated["heartbeat_at"]
    worker = next(item for item in repo.snapshot()["workers"] if item["name"] == "architecture-agent")
    assert worker["agent_kind"] == "persistent_lane_agent"
    assert worker["domain"] == "contracts"
    assert worker["capabilities"] == ["plan", "review"]


def test_event_ledger_stays_append_only_beyond_legacy_line_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path, {})
    monkeypatch.setattr(StateRepository, "MAX_EVENT_LINES", 4)

    for index in range(7):
        repo.append_event(kind="task", source="test", message=f"event {index}")
    for index in range(7, 12):
        repo.append_event(kind="task", source="test", message=f"event {index}")

    lines = repo.events_path.read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in lines if line.strip()]
    text = "\n".join(lines)

    assert not (repo.state_dir / "events-archive").exists()
    assert len(events) == 12
    assert [event["seq"] for event in events] == list(range(1, 13))
    assert "event 0" in text
    assert "event 6" in text
    assert "event 11" in text
    for payload in events:
        assert payload["prev_hash"]
        assert payload["content_hash"]
        assert payload["chain_hash"]
    for previous, current in zip(events, events[1:]):
        assert current["prev_hash"] == previous["chain_hash"]


def test_snapshot_ignores_directory_mtime_for_no_write_notice(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "src"
    workspace_dir.mkdir()
    workspace_file = workspace_dir / "app.py"
    workspace_file.write_text("print('old')\n", encoding="utf-8")
    old = datetime.now(tz=UTC) - timedelta(minutes=10)
    os.utime(workspace_file, (old.timestamp(), old.timestamp()))
    os.utime(workspace_dir, None)
    future = datetime.now(tz=UTC) + timedelta(minutes=5)

    repo = make_repo(
        tmp_path,
        {
            "slow": ready_task(
                status="in_progress",
                owner="worker-slow",
                write_scope=["src/**"],
                updated_at=old.isoformat(),
                heartbeat_at=datetime.now(tz=UTC).isoformat(),
                lease_expires_at=future.isoformat(),
            )
        },
    )

    snapshot = repo.snapshot()

    notices = [alert for alert in snapshot["alerts"] if alert.get("category") == "heartbeat_no_write"]
    assert len(notices) == 1
