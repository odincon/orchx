"""Recovery classification and one-attempt recipes for OrchX workers."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import safe_name
from orchx.execution.lifecycle import build_startup_evidence, latest_worker_record
from orchx.state import StateRepository


RECOVERY_RECIPES: dict[str, dict[str, Any]] = {
    "trust_prompt_unresolved": {
        "steps": ["request_intervention"],
        "escalation": "supervisor_decision",
    },
    "tool_permission_required": {
        "steps": ["request_intervention"],
        "escalation": "supervisor_decision",
    },
    "prompt_misdelivery": {
        "steps": ["resend_prompt_once_with_receipt"],
        "escalation": "supervisor_decision",
    },
    "prompt_acceptance_timeout": {
        "steps": ["restart_worker_once"],
        "escalation": "supervisor_decision",
    },
    "worker_crashed": {
        "steps": ["restart_worker_once"],
        "escalation": "supervisor_decision",
    },
    "provider_failure": {
        "steps": ["retry_once"],
        "escalation": "block_task",
    },
    "stale_branch": {
        "steps": ["warn_or_block_by_config"],
        "escalation": "supervisor_decision",
    },
    "test_failed": {
        "steps": ["return_to_worker_once_with_failure_evidence"],
        "escalation": "supervisor_decision",
    },
    "unknown": {
        "steps": ["request_supervisor_review"],
        "escalation": "supervisor_decision",
    },
}

STARTUP_TO_RECOVERY = {
    "trust_required": "trust_prompt_unresolved",
    "tool_permission_required": "tool_permission_required",
    "prompt_misdelivery": "prompt_misdelivery",
    "prompt_acceptance_timeout": "prompt_acceptance_timeout",
    "transport_dead": "provider_failure",
    "worker_crashed": "worker_crashed",
    "unknown": "unknown",
}

TEST_RE = re.compile(r"\b(test|pytest|npm\s+run|tsc|build|lint|assertion|failed)\b", re.I)
PROVIDER_RE = re.compile(r"\b(provider|openrouter|qwen|claude|codex|rate\s*limit|429|500|api)\b", re.I)
STALE_RE = re.compile(r"\b(stale|behind|diverged|rebase|merge\s+main)\b", re.I)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def classify_recovery(root: Path, task_id: str) -> dict[str, Any]:
    repo = StateRepository(root)
    task = repo.get_task(task_id) or {}
    owner = str(task.get("owner") or f"worker-{task_id}")
    worker_id = safe_name(owner)
    evidence = build_startup_evidence(root, worker_id)
    text = "\n".join(
        [
            str(task.get("blocked_reason") or ""),
            str(task.get("changes_requested_reason") or ""),
            "\n".join(str(item) for item in task.get("evidence") or []),
            "\n".join(str(line) for line in evidence.get("log_tail") or []),
        ]
    )
    scenario = STARTUP_TO_RECOVERY.get(str(evidence.get("classification") or ""), "unknown")
    if scenario == "unknown":
        if STALE_RE.search(text):
            scenario = "stale_branch"
        elif PROVIDER_RE.search(text):
            scenario = "provider_failure"
        elif TEST_RE.search(text) and str(task.get("verify_status") or "") not in {"verified", "pass"}:
            scenario = "test_failed"
    recipe = RECOVERY_RECIPES.get(scenario, RECOVERY_RECIPES["unknown"])
    attempts = load_recovery_attempts(root, task_id, scenario)
    return {
        "task_id": task_id,
        "worker_id": worker_id,
        "scenario": scenario,
        "recipe": recipe,
        "attempt_count": len(attempts),
        "auto_recovery_available": len(attempts) == 0,
        "requires_supervisor": len(attempts) > 0,
        "startup_evidence": evidence,
        "task_status": str(task.get("status") or ""),
        "verify_status": str(task.get("verify_status") or ""),
    }


def apply_recovery(root: Path, task_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    classification = classify_recovery(root, task_id)
    scenario = classification["scenario"]
    recipe = classification["recipe"]
    action = "auto_recovery" if classification["auto_recovery_available"] else "supervisor_required"
    result = {
        "task_id": task_id,
        "scenario": scenario,
        "dry_run": bool(dry_run),
        "action": action,
        "steps": recipe.get("steps", []),
        "escalation": recipe.get("escalation", ""),
        "classification": classification,
    }
    if dry_run:
        return result
    recovery_dir(root, task_id).mkdir(parents=True, exist_ok=True)
    record = {
        **result,
        "created_at": now_iso(),
        "attempt_number": classification["attempt_count"] + 1,
    }
    path = recovery_dir(root, task_id) / f"recovery-{safe_name(scenario)}-{record['attempt_number']}.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    StateRepository(root).append_event(
        kind="recovery",
        source="orchx",
        level="notice" if action == "supervisor_required" else "info",
        message=f"task {task_id}: recovery {scenario} action={action}",
        task_id=task_id,
    )
    return {**record, "path": str(path)}


def recovery_dir(root: Path, task_id: str) -> Path:
    return StateRepository(root).state_dir / "recovery" / safe_name(task_id)


def load_recovery_attempts(root: Path, task_id: str, scenario: str = "") -> list[dict[str, Any]]:
    directory = recovery_dir(root, task_id)
    if not directory.exists():
        return []
    rows: list[dict[str, Any]] = []
    for path in sorted(directory.glob("recovery-*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(payload, dict):
            continue
        if scenario and str(payload.get("scenario") or "") != scenario:
            continue
        rows.append({**payload, "path": str(path)})
    return rows


def latest_worker_for_task(root: Path, task_id: str) -> dict[str, Any] | None:
    task = StateRepository(root).get_task(task_id) or {}
    owner = str(task.get("owner") or f"worker-{task_id}")
    return latest_worker_record(root, owner)
