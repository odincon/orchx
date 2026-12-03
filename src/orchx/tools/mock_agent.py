"""Deterministic mock worker/provider scenarios for OrchX regression tests."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import safe_name
from orchx.execution.lifecycle import record_worker_lifecycle
from orchx.execution.recovery import apply_recovery
from orchx.state import StateRepository


MOCK_SCENARIOS = {
    "prompt_accepted",
    "write_denied",
    "worker_asks_question",
    "worker_produces_evidence",
    "worker_fails_test",
    "worker_recovers_once",
    "worker_finishes_verified",
    "prompt_timeout",
}


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def run_mock_agent(root: Path, scenario: str, *, task_id: str = "mock-task", worker_id: str = "") -> dict[str, Any]:
    normalized = safe_name(scenario)
    if normalized not in MOCK_SCENARIOS:
        raise ValueError(f"unknown mock-agent scenario: {scenario}")
    worker = safe_name(worker_id or f"mock-{task_id}")
    repo = StateRepository(root)
    events: list[dict[str, Any]] = []
    task = repo.get_task(task_id) or {}

    def event(status: str, detail: str, payload: dict[str, Any] | None = None) -> None:
        events.append(
            record_worker_lifecycle(
                root,
                worker_id=worker,
                task_id=task_id,
                status=status,
                kind="mock_agent",
                provenance="mock",
                confidence="high",
                detail=detail,
                payload=payload or {},
            )
        )

    event("spawning", "mock worker spawned", {"scenario": normalized})
    if normalized == "prompt_timeout":
        event("prompt_sent", "mock prompt sent but not accepted", {"prompt_sent_at": "2020-01-01T00:00:00+00:00"})
        outcome = {"status": "timeout", "classification": "prompt_acceptance_timeout"}
    elif normalized == "worker_asks_question":
        event("running", "mock worker asks supervisor question")
        intervention = repo.record_intervention(
            task_id=task_id,
            message="Mock worker needs supervisor clarification.",
            actor=worker,
            target="supervisor",
            kind="worker_question",
            response_required=True,
            question="Which safe path should this worker use?",
            reason="mock hand-raise scenario",
            options=["continue within write_scope", "block task"],
            risk="medium",
        )
        outcome = {"status": "waiting_for_supervisor", "intervention": intervention}
    elif normalized == "write_denied":
        event("blocked", "mock write denied by scope guard")
        outcome = {"status": "blocked", "reason": "write_scope_denied"}
    elif normalized == "worker_fails_test":
        event("running", "mock worker produced a failing test result")
        outcome = {"status": "failed", "evidence": "pytest -q -> failed"}
        if task:
            repo.mutate_task(task_id, "block", {"reason": "mock test failure"})
    elif normalized == "worker_recovers_once":
        event("failed", "mock provider failure before recovery")
        recovery = apply_recovery(root, task_id, dry_run=False)
        event("running", "mock worker resumed after one recovery attempt")
        outcome = {"status": "recovered_once", "recovery": recovery}
    elif normalized == "worker_finishes_verified":
        event("running", "mock worker running verified task")
        event("finished", "mock worker finished with verification evidence")
        if task:
            repo.mutate_task(task_id, "review", {"evidence": ["mock-agent: pytest -q -> passed"]})
            repo.mutate_task(task_id, "approve", {"evidence": ["mock-agent: supervisor verified"]})
        outcome = {"status": "verified"}
    elif normalized == "worker_produces_evidence":
        event("running", "mock worker produced evidence")
        if task:
            repo.mutate_task(task_id, "append_evidence", {"evidence": ["mock-agent: evidence produced"]})
        outcome = {"status": "evidence_recorded"}
    else:
        event("prompt_sent", "mock prompt sent", {"prompt_sent_at": now_iso()})
        event("prompt_accepted", "mock prompt accepted", {"prompt_accepted_at": now_iso()})
        event("running", "mock worker running")
        outcome = {"status": "accepted"}

    payload = {
        "scenario": normalized,
        "task_id": task_id,
        "worker_id": worker,
        "events": events,
        "outcome": outcome,
        "created_at": now_iso(),
    }
    path = write_mock_run(root, payload)
    return {**payload, "path": str(path)}


def write_mock_run(root: Path, payload: dict[str, Any]) -> Path:
    repo = StateRepository(root)
    directory = repo.state_dir / "mock-agent" / "runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{safe_name(payload['scenario'])}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    repo.append_event(
        kind="mock_agent",
        source=str(payload.get("worker_id") or "mock-agent"),
        level="info",
        message=f"mock-agent scenario {payload.get('scenario')} completed",
    )
    return path
