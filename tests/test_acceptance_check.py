"""Tests for pre-approval acceptance checks."""

from __future__ import annotations

import pytest

from orchx.domains.supervision.acceptance_check import (
    REASON_ARTIFACT_MANIFEST_MISSING,
    REASON_BROWSER_ARTIFACT_MISSING,
    REASON_BROWSER_EVIDENCE_MISSING,
    REASON_BROWSER_REPORT_BLOCKED,
    REASON_METADATA_UNAVAILABLE,
    REASON_PATCH_SHAPE_BLOCKED,
    REASON_RUN_RECEIPT_BLOCKED,
    REASON_RUN_RECEIPT_MISSING,
    REASON_RUN_RECEIPT_REVIEW_ONLY,
    REASON_SYNC_BACK_BLOCKED,
    REASON_SYNC_BACK_MISSING,
    REASON_WORKER_FAILED,
    REASON_WORKER_DISPATCH_UNKNOWN,
    acceptance_consistency_check,
    audit_existing_tasks,
    evidence_has_browser_artifact,
    pre_approval_check,
    patch_shape_check,
    run_receipt_check,
    task_has_structured_browser_evidence_requirement,
    sync_back_check,
    task_requires_browser_evidence,
    worker_dispatch_check,
)
from orchx.domains.supervision.approval_gate import build_approval_gate_result


# ── sync_back_check ────────────────────────────────────────────────


def test_sync_back_check_skips_when_isolation_disabled() -> None:
    ok, reason = sync_back_check({"enabled": False})
    assert ok is True
    assert reason == ""


def test_sync_back_check_passes_on_ok_status() -> None:
    ok, reason = sync_back_check({"enabled": True, "sync_back": {"status": "ok"}})
    assert ok is True
    assert reason == ""


def test_sync_back_check_passes_on_skipped_status() -> None:
    ok, reason = sync_back_check({"enabled": True, "sync_back": {"status": "skipped"}})
    assert ok is True


def test_sync_back_check_blocks_partial_ok_for_final_approval() -> None:
    ok, reason = sync_back_check(
        {"enabled": True, "sync_back": {"status": "partial_ok", "reason": "isolated_write_scope_violation"}}
    )
    assert ok is False
    assert reason == f"{REASON_SYNC_BACK_BLOCKED}:isolated_write_scope_violation"


def test_sync_back_check_blocks_when_metadata_missing_sync_back() -> None:
    ok, reason = sync_back_check({"enabled": True})
    assert ok is False
    assert reason == REASON_SYNC_BACK_MISSING


def test_sync_back_check_blocks_on_source_workspace_mutation() -> None:
    metadata = {
        "enabled": True,
        "sync_back": {"status": "blocked", "reason": "source_workspace_mutation"},
    }
    ok, reason = sync_back_check(metadata)
    assert ok is False
    assert reason.startswith(REASON_SYNC_BACK_BLOCKED)
    assert "source_workspace_mutation" in reason


def test_sync_back_check_blocks_on_forbidden_scope_violation() -> None:
    metadata = {
        "enabled": True,
        "sync_back": {"status": "blocked", "reason": "forbidden_scope_violation"},
    }
    ok, reason = sync_back_check(metadata)
    assert ok is False
    assert "forbidden_scope_violation" in reason


# ── worker_dispatch_check ───────────────────────────────────────────


@pytest.mark.parametrize("status", ["ok", "", "skipped", "completed", "dry_run"])
def test_worker_dispatch_passes_for_benign_statuses(status: str) -> None:
    ok, reason = worker_dispatch_check(status)
    assert ok is True
    assert reason == ""


@pytest.mark.parametrize("status", ["worker_failed", "blocked"])
def test_worker_dispatch_blocks_on_failure_status(status: str) -> None:
    ok, reason = worker_dispatch_check(status)
    assert ok is False
    assert reason.startswith(REASON_WORKER_FAILED)
    assert status in reason


@pytest.mark.parametrize("status", ["quota_limited", "provider_unavailable", "source_guard_blocked"])
def test_worker_dispatch_blocks_provider_failures(status: str) -> None:
    ok, reason = worker_dispatch_check(status)
    assert ok is False
    assert status in reason


def test_worker_dispatch_blocks_unknown_status_fail_closed() -> None:
    ok, reason = worker_dispatch_check("surprising-provider-state")
    assert ok is False
    assert reason.startswith(REASON_WORKER_DISPATCH_UNKNOWN)


# ── run_receipt_check ────────────────────────────────────────────────


def test_run_receipt_check_blocks_missing_when_required() -> None:
    ok, reason = run_receipt_check(None, required=True)
    assert ok is False
    assert reason == REASON_RUN_RECEIPT_MISSING


def test_run_receipt_check_blocks_failed_worker_receipt() -> None:
    ok, reason = run_receipt_check({"status": "failed", "blocked_reason": "worker_provider_exit_nonzero"})
    assert ok is False
    assert reason.startswith(REASON_RUN_RECEIPT_BLOCKED)
    assert "worker_provider_exit_nonzero" in reason


def test_run_receipt_check_blocks_review_only_boundary() -> None:
    ok, reason = run_receipt_check({"status": "review", "boundary": {"review_only": True}})
    assert ok is False
    assert reason == REASON_RUN_RECEIPT_REVIEW_ONLY


def test_run_receipt_check_blocks_review_even_without_review_only_boundary() -> None:
    ok, reason = run_receipt_check(
        {"status": "review", "finished_at": None, "blocked_reason": "missing_context"},
        required=True,
    )

    assert ok is False
    assert reason == f"{REASON_RUN_RECEIPT_BLOCKED}:missing_context"


def test_run_receipt_check_requires_terminal_timestamp_and_zero_exit() -> None:
    ok, reason = run_receipt_check({"status": "succeeded"}, required=True)
    assert ok is False
    assert reason.endswith("terminal_timestamp_missing")

    ok, reason = run_receipt_check(
        {"status": "succeeded", "finished_at": "2026-07-23T00:00:00Z", "exit_code": 7},
        required=True,
    )
    assert ok is False
    assert reason.endswith("exit_code_7")

    ok, reason = run_receipt_check(
        {"status": "succeeded", "finished_at": "2026-07-23T00:00:00Z", "exit_code": 0},
        required=True,
    )
    assert (ok, reason) == (True, "")


def test_patch_shape_check_blocks_critical_report() -> None:
    ok, reason = patch_shape_check({"status": "blocked", "reason": "patch_shape_critical"})

    assert ok is False
    assert reason.startswith(REASON_PATCH_SHAPE_BLOCKED)


# ── acceptance_consistency_check ─────────────────────────────────────


def test_task_requires_browser_evidence_recognises_screenshot_keyword() -> None:
    task = {"acceptance": ["Gate captures real screenshots and click transcript"]}
    assert task_requires_browser_evidence(task) is True


def test_task_requires_browser_evidence_recognises_chinese_keyword() -> None:
    task = {"goal": "记录浏览器 click 路径", "acceptance": ["截图与 transcript"]}
    assert task_requires_browser_evidence(task) is True


def test_task_requires_browser_evidence_recognises_ui_interaction_contract() -> None:
    task = {"acceptance": ["Window controls are visible and keyboard/mouse reachable."]}
    assert task_requires_browser_evidence(task) is True


def test_task_requires_browser_evidence_does_not_treat_visible_copy_as_browser_gate() -> None:
    task = {"acceptance": ["Empty input and generation failure states are visible, honest, and covered by targeted tests."]}
    assert task_requires_browser_evidence(task) is False


def test_task_requires_browser_evidence_false_for_docs_only() -> None:
    task = {"acceptance": ["Audit doc lists accepted and rejected themes"]}
    assert task_requires_browser_evidence(task) is False


def test_evidence_has_browser_artifact_detects_png() -> None:
    assert evidence_has_browser_artifact(["screenshots: /tmp/foo.png recorded"]) is True


def test_evidence_has_browser_artifact_requires_existing_file_when_root_provided(tmp_path) -> None:
    assert (
        evidence_has_browser_artifact(["screenshots: artifacts/missing.png"], artifact_root=tmp_path)
        is False
    )


def test_evidence_has_browser_artifact_accepts_existing_png_with_root(tmp_path) -> None:
    shot = tmp_path / "artifacts" / "gate.png"
    shot.parent.mkdir()
    shot.write_bytes(b"png")
    assert (
        evidence_has_browser_artifact(["screenshots: artifacts/gate.png"], artifact_root=tmp_path)
        is True
    )


def test_evidence_has_browser_artifact_rejects_plain_md() -> None:
    assert (
        evidence_has_browser_artifact(["see docs/DEMO_S153_FOO.md for details"])
        is False
    )


def test_evidence_has_browser_artifact_accepts_browser_hinted_json_report() -> None:
    assert (
        evidence_has_browser_artifact(
            [".e2e/artifacts-demo-s153/click-verifier-report.json"]
        )
        is True
    )


def test_evidence_has_browser_artifact_rejects_blocked_json_report(tmp_path) -> None:
    report = tmp_path / ".e2e" / "artifacts-demo-s153" / "click-verifier-report.json"
    report.parent.mkdir(parents=True)
    report.write_text('{"status":"blocked","verify_status":"blocked_environment_recorded"}')
    assert (
        evidence_has_browser_artifact(
            [".e2e/artifacts-demo-s153/click-verifier-report.json"],
            artifact_root=tmp_path,
        )
        is False
    )


def test_evidence_has_browser_artifact_handles_none() -> None:
    assert evidence_has_browser_artifact(None) is False


def test_acceptance_consistency_passes_when_browser_evidence_provided() -> None:
    task = {"acceptance": ["Real screenshots required"]}
    evidence = ["screenshot at /tmp/run.png"]
    ok, reason = acceptance_consistency_check(task, evidence)
    assert ok is True
    assert reason == ""


def test_acceptance_consistency_blocks_when_browser_evidence_missing() -> None:
    task = {"acceptance": ["Real screenshots required"], "requires_browser_evidence": True}
    evidence = ["npm run build passed", "boundary check passed"]
    ok, reason = acceptance_consistency_check(task, evidence)
    assert ok is False
    assert reason == REASON_BROWSER_EVIDENCE_MISSING


def test_acceptance_consistency_treats_keyword_only_browser_requirement_as_advisory() -> None:
    task = {"acceptance": ["Real screenshots required"]}
    evidence = ["npm run build passed", "boundary check passed"]
    ok, reason = acceptance_consistency_check(task, evidence)
    assert ok is True
    assert reason == ""


def test_acceptance_consistency_skips_docs_only_baseline_contract_that_defines_downstream_browser_requirements() -> None:
    task = {
        "goal": "Produce a baseline audit for browser evidence requirements",
        "write_scope": ["docs/S156_BASELINE_AUDIT.md"],
        "acceptance": [
            "Audit defines the minimum browser screenshots and click/input transcript required by downstream tasks."
        ],
    }
    evidence = ["docs/S156_BASELINE_AUDIT.md updated"]
    ok, reason = acceptance_consistency_check(task, evidence)
    assert ok is True
    assert reason == ""


def test_acceptance_consistency_blocks_when_referenced_artifact_missing(tmp_path) -> None:
    task = {"acceptance": ["Real screenshots required"], "evidence_requirements": {"screenshots": True}}
    ok, reason = acceptance_consistency_check(
        task,
        ["screenshot at artifacts/missing.png"],
        artifact_root=tmp_path,
    )
    assert ok is False
    assert reason.startswith(REASON_BROWSER_ARTIFACT_MISSING)


def test_acceptance_consistency_blocks_when_report_is_blocked(tmp_path) -> None:
    report = tmp_path / "click-verifier-report.json"
    report.write_text('{"status":"blocked","verify_status":"blocked_environment_recorded"}')
    task = {"acceptance": ["Browser report required"], "verification": {"browser": True}}
    ok, reason = acceptance_consistency_check(
        task,
        ["report: click-verifier-report.json"],
        artifact_root=tmp_path,
    )
    assert ok is False
    assert reason.startswith(REASON_BROWSER_REPORT_BLOCKED)


def test_acceptance_consistency_skips_when_not_required() -> None:
    task = {"acceptance": ["Audit doc lists themes"]}
    ok, reason = acceptance_consistency_check(task, [])
    assert ok is True


# ── pre_approval_check aggregate ─────────────────────────────────────


def test_pre_approval_passes_for_clean_browser_gate() -> None:
    task = {"acceptance": ["Screenshots required for browser gate"]}
    evidence = ["screenshot saved to /tmp/gate.png", "console clean"]
    metadata = {"enabled": True, "sync_back": {"status": "ok"}}
    result = pre_approval_check(task, evidence=evidence, metadata=metadata)
    assert result["status"] == "ok"
    assert result["reason"] == ""
    assert result["checks"]["sync_back"]["ok"] is True
    assert result["checks"]["acceptance_consistency"]["ok"] is True


def test_pre_approval_blocks_patch_shape_report() -> None:
    task = {"acceptance": ["unit evidence is enough"]}
    result = pre_approval_check(
        task,
        evidence=["pytest passed"],
        metadata={"enabled": False},
        patch_shape_report={"status": "blocked", "reason": "patch_shape_critical", "critical_count": 1},
    )

    assert result["status"] == "blocked"
    assert result["checks"]["patch_shape"]["ok"] is False


def test_pre_approval_blocks_when_sync_back_indicates_source_mutation() -> None:
    task = {"acceptance": ["Audit doc lists themes"]}
    metadata = {
        "enabled": True,
        "sync_back": {"status": "blocked", "reason": "source_workspace_mutation"},
    }
    result = pre_approval_check(task, evidence=[], metadata=metadata)
    assert result["status"] == "blocked"
    assert "source_workspace_mutation" in result["reason"]


def test_pre_approval_blocks_on_worker_failed_dispatch() -> None:
    task = {"acceptance": ["Some docs change"]}
    metadata = {"enabled": True, "sync_back": {"status": "ok"}}
    result = pre_approval_check(
        task, evidence=[], metadata=metadata, dispatch_status="worker_failed"
    )
    assert result["status"] == "blocked"
    assert "worker_failed" in result["reason"]


def test_pre_approval_blocks_on_unknown_dispatch_state() -> None:
    task = {"acceptance": ["Some docs change"]}
    metadata = {"enabled": True, "sync_back": {"status": "ok"}}
    result = pre_approval_check(
        task, evidence=[], metadata=metadata, dispatch_status="mystery_state"
    )
    assert result["status"] == "blocked"
    assert REASON_WORKER_DISPATCH_UNKNOWN in result["reason"]


def test_pre_approval_blocks_when_browser_acceptance_lacks_screenshot() -> None:
    """Structured browser requirements block; prompt-like keyword matches are advisory."""

    task = {
        "requires_browser_evidence": True,
        "acceptance": [
            "Gate performs real focus, keyboard paste, readback, and screenshots",
            "Report includes screenshots, click/input/paste transcript",
        ]
    }
    evidence = [
        "Log verification: npm run check:boundary: passed, 0 violations",
        "Log verification: npm run build: passed",
        "autopilot audit: critical=0 warnings=0 evidence_gaps=0 advice=approve",
        "autopilot verification: no runnable affected_tests command selected; audit-only gate applied",
    ]
    metadata = {"enabled": True, "sync_back": {"status": "ok"}}
    result = pre_approval_check(task, evidence=evidence, metadata=metadata)
    assert result["status"] == "blocked"
    assert REASON_BROWSER_EVIDENCE_MISSING in result["reason"]


def test_pre_approval_records_keyword_browser_gap_as_advisory_not_blocker() -> None:
    task = {
        "acceptance": [
            "Gate performs real focus, keyboard paste, readback, and screenshots",
            "Report includes screenshots, click/input/paste transcript",
        ]
    }
    evidence = ["Log verification: npm run build: passed"]
    result = pre_approval_check(task, evidence=evidence, metadata={"enabled": True, "sync_back": {"status": "ok"}})

    assert result["status"] == "ok"
    findings = result["approval_gate"]["findings"]
    assert findings[0]["source"] == "acceptance_keywords"
    assert findings[0]["severity"] == "advisory"
    assert findings[0]["structured_evidence"] is False


def test_pre_approval_blocks_when_required_run_receipt_missing() -> None:
    task = {"acceptance": ["unit tests pass"], "write_scope": ["src/orchx/foo.py"]}
    result = pre_approval_check(
        task,
        evidence=["pytest passed"],
        metadata={"enabled": True, "sync_back": {"status": "ok"}},
        require_run_receipt=True,
    )
    assert result["status"] == "blocked"
    assert REASON_RUN_RECEIPT_MISSING in result["reason"]


def test_pre_approval_blocks_when_browser_artifact_manifest_required_missing() -> None:
    task = {"acceptance": ["Screenshots required for browser gate"]}
    result = pre_approval_check(
        task,
        evidence=["screenshot saved to /tmp/gate.png"],
        metadata={"enabled": True, "sync_back": {"status": "ok"}},
        run_receipt={
            "status": "succeeded",
            "finished_at": "2026-07-23T00:00:00Z",
            "exit_code": 0,
            "boundary": {"can_sync_back": True},
        },
        require_run_receipt=True,
        require_artifact_manifest=True,
    )
    assert result["status"] == "blocked"
    assert REASON_ARTIFACT_MANIFEST_MISSING in result["reason"]


def test_pre_approval_does_not_require_screenshot_for_docs_only_task() -> None:
    task = {"acceptance": ["Classify themes accepted or rejected in audit doc"]}
    evidence = ["DEMO_S153_OS_CLIPBOARD_RECONCILIATION_AUDIT.md updated"]
    metadata = {"enabled": True, "sync_back": {"status": "ok"}}
    result = pre_approval_check(task, evidence=evidence, metadata=metadata)
    assert result["status"] == "ok"


def test_pre_approval_passes_for_non_isolated_task() -> None:
    task = {"acceptance": ["unit tests pass"]}
    evidence = ["pytest passed"]
    result = pre_approval_check(task, evidence=evidence, metadata={"enabled": False})
    assert result["status"] == "ok"


def test_pre_approval_blocks_metadata_unavailable_for_source_scope() -> None:
    task = {
        "acceptance": ["unit tests pass"],
        "write_scope": ["src/orchx/supervision/autopilot/runner.py"],
    }
    result = pre_approval_check(
        task,
        evidence=["pytest passed"],
        metadata={"enabled": False, "reason": "metadata_unavailable"},
    )
    assert result["status"] == "blocked"
    assert REASON_METADATA_UNAVAILABLE in result["reason"]


def test_pre_approval_allows_metadata_unavailable_for_docs_only_scope() -> None:
    task = {
        "acceptance": ["audit doc only"],
        "write_scope": ["docs/SOME_AUDIT.md"],
    }
    result = pre_approval_check(
        task,
        evidence=["docs/SOME_AUDIT.md updated"],
        metadata={"enabled": False, "reason": "metadata_unavailable"},
    )
    assert result["status"] == "ok"


def test_pre_approval_evidence_contains_three_audit_lines() -> None:
    task = {"acceptance": ["audit doc only"]}
    result = pre_approval_check(task, evidence=[], metadata={"enabled": False})
    assert len(result["evidence"]) == 3
    assert all(line.startswith("pre_approval:") for line in result["evidence"])


def test_structured_browser_requirement_detects_nested_fields() -> None:
    required, field = task_has_structured_browser_evidence_requirement(
        {"evidence_requirements": {"required_artifacts": ["screenshots"]}}
    )

    assert required is True
    assert field == "evidence_requirements.required_artifacts.screenshots"


def test_approval_gate_downgrades_unstructured_blocker_to_advisory() -> None:
    result = build_approval_gate_result(
        findings=[
            {
                "source": "prompt_keyword_detector",
                "code": "prompt_token_match",
                "severity": "critical",
                "message": "Prompt text mentioned screenshots.",
            }
        ]
    )

    assert result["status"] == "ok"
    assert result["findings"][0]["severity"] == "advisory"


def test_approval_gate_records_focused_standard_gate_mismatch() -> None:
    result = build_approval_gate_result(focused_passed=True, standard_gate={"status": "failed", "reason": "lint failed"})

    assert result["status"] == "warning"
    assert result["findings"][0]["code"] == "gate-mismatch"
    assert result["findings"][0]["structured_evidence"] is True


# ── audit_existing_tasks dry-run ─────────────────────────────────────


def test_audit_existing_tasks_flags_browser_acceptance_without_screenshot(tmp_path) -> None:
    shot = tmp_path / "evidence" / "ok.png"
    shot.parent.mkdir()
    shot.write_bytes(b"png")
    tasks = {
        "task-with-screenshot": {
            "status": "verified",
            "verify_status": "verified",
            "requires_browser_evidence": True,
            "acceptance": ["Browser gate captures screenshots"],
            "evidence": ["screenshot at evidence/ok.png"],
        },
        "task-missing-screenshot": {
            "status": "verified",
            "verify_status": "verified",
            "requires_browser_evidence": True,
            "acceptance": ["Browser gate captures screenshots"],
            "evidence": ["npm run build passed"],
        },
        "task-docs-only": {
            "status": "verified",
            "verify_status": "verified",
            "acceptance": ["Audit doc lists themes"],
            "evidence": ["doc updated"],
        },
    }
    findings = audit_existing_tasks(
        tasks,
        metadata_loader=lambda _tid: {"enabled": False},
        artifact_root=tmp_path,
    )
    finding_ids = {item["task_id"] for item in findings}
    assert "task-missing-screenshot" in finding_ids
    assert "task-with-screenshot" not in finding_ids
    assert "task-docs-only" not in finding_ids


def test_audit_existing_tasks_ignores_non_verified_tasks() -> None:
    tasks = {
        "draft-task": {
            "status": "ready",
            "verify_status": "pending",
            "acceptance": ["Screenshots required"],
            "evidence": [],
        }
    }
    findings = audit_existing_tasks(tasks, metadata_loader=lambda _tid: {"enabled": False})
    assert findings == []


def test_audit_existing_tasks_handles_metadata_loader_errors_gracefully() -> None:
    tasks = {
        "x": {
            "status": "verified",
            "verify_status": "verified",
            "acceptance": ["audit doc only"],
            "evidence": ["doc updated"],
        }
    }

    def boom(_tid: str) -> dict:
        raise RuntimeError("metadata broken")

    findings = audit_existing_tasks(tasks, metadata_loader=boom)
    # docs-only task with metadata loader error: not isolated -> defaults pass
    # but loader returned synthetic enabled=False so still passes.
    assert findings == []


def test_audit_existing_tasks_flags_metadata_loader_error_for_source_task() -> None:
    tasks = {
        "x": {
            "status": "verified",
            "verify_status": "verified",
            "write_scope": ["src/orchx/foo.py"],
            "acceptance": ["source task"],
            "evidence": ["pytest passed"],
        }
    }

    def boom(_tid: str) -> dict:
        raise RuntimeError("metadata broken")

    findings = audit_existing_tasks(tasks, metadata_loader=boom)
    assert [item["task_id"] for item in findings] == ["x"]
    assert REASON_METADATA_UNAVAILABLE in findings[0]["reason"]
