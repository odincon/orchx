"""Structured failure packets for retry and supervision feedback."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import as_list, safe_name
from orchx.state import StateRepository


FAILURE_CLASS_BY_REASON = {
    "forbidden_scope_violation": "forbidden_hit",
    "immutable_evidence_path_violation": "forbidden_hit",
    "isolated_write_scope_violation": "write_scope_overflow",
    "sync_back_post_write_verification_failed": "sync_back_mismatch",
    "hash_conflict": "sync_back_mismatch",
    "source_workspace_mutation": "sync_back_mismatch",
    "stale_task_attempt": "attempt_drift",
    "worker_provider_exit_nonzero": "provider_error",
    "source_guard_blocked": "forbidden_hit",
}

APPEND_RECORD_METADATA_FIELDS = {"content_hash", "latest_view_path", "record_id", "record_path"}


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def classify_failure(reason: str, status: str = "") -> str:
    text = str(reason or status or "").strip().lower()
    for key, value in FAILURE_CLASS_BY_REASON.items():
        if key in text:
            return value
    if "dependency" in text:
        return "dependency_unmet"
    if "provider" in text or "codex" in text or "claude" in text:
        return "provider_error"
    if "acceptance" in text or "pre_approval" in text:
        return "acceptance_missing"
    return "sync_back_mismatch" if "sync" in text else "prompt_confusion"


def evidence_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def append_record_content_hash(value: dict[str, Any]) -> str:
    payload = {
        key: item
        for key, item in value.items()
        if key not in APPEND_RECORD_METADATA_FIELDS
    }
    return evidence_hash(payload)


def append_only_json_record(directory: Path, prefix: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Write one unique JSON evidence record without replacing earlier records."""

    directory.mkdir(parents=True, exist_ok=True)
    base_payload = dict(payload)
    content_hash = append_record_content_hash(base_payload)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    safe_prefix = safe_name(prefix) or "record"
    for index in range(1, 1000):
        suffix = "" if index == 1 else f"-{index}"
        record_id = f"{safe_prefix}-{stamp}-{content_hash[:12]}{suffix}"
        path = directory / f"{record_id}.json"
        record = {
            **base_payload,
            "record_id": record_id,
            "content_hash": content_hash,
            "record_path": str(path),
        }
        try:
            with path.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
            return record
        except FileExistsError:
            continue
    raise RuntimeError(f"could not allocate append-only record path under {directory}")


def run_packet_dir(root: Path, task_id: str, attempt: int) -> Path:
    return root / "state" / "runs" / safe_name(task_id) / str(max(1, int(attempt or 1)))


def latest_task_failure_packets(root: Path, task_id: str, *, limit: int = 5) -> list[dict[str, Any]]:
    task = StateRepository(root).get_task(task_id) or {}
    packets = [item for item in task.get("failure_packets") or [] if isinstance(item, dict)]
    return packets[-max(1, limit):]


def build_failure_packet(
    *,
    task_id: str,
    run_id: str,
    claim_id: str,
    attempt: int,
    status: str,
    reason: str,
    evidence_refs: list[Any] | None = None,
    details: dict[str, Any] | None = None,
    recovery_action: dict[str, Any] | None = None,
    prior_packets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    refs = evidence_refs or []
    failure_class = classify_failure(reason, status)
    prior_digest = [
        {
            "attempt": item.get("attempt"),
            "failure_class": item.get("failure_class"),
            "evidence_hash": item.get("evidence_hash"),
        }
        for item in prior_packets or []
        if isinstance(item, dict)
    ]
    packet = {
        "schema": "orchx.failure_packet.v1",
        "task_id": task_id,
        "run_id": str(run_id or ""),
        "claim_id": str(claim_id or ""),
        "attempt": max(1, int(attempt or 1)),
        "status": str(status or ""),
        "reason": str(reason or ""),
        "failure_class": failure_class,
        "evidence_refs": refs,
        "recoverable": failure_class not in {"forbidden_hit"},
        "recovery_action": recovery_action or default_recovery_action(failure_class, details or {}),
        "prior_attempts_digest": prior_digest,
        "evidence_hash": evidence_hash({"reason": reason, "refs": refs, "details": details or {}}),
        "created_at": now_iso(),
    }
    if details:
        packet["details"] = details
    return packet


def default_recovery_action(failure_class: str, details: dict[str, Any]) -> dict[str, Any]:
    if failure_class == "write_scope_overflow":
        return {
            "type": "expand_write_scope",
            "payload": {
                "paths": as_list(details.get("overflow_paths") or details.get("changed_paths") or details.get("recommended_paths")),
            },
        }
    if failure_class == "dependency_unmet":
        return {"type": "unblock_dependency", "payload": {}}
    if failure_class == "provider_error":
        return {"type": "retry_with_provider", "payload": {}}
    if failure_class == "forbidden_hit":
        return {"type": "abort", "payload": {}}
    return {"type": "retry_with_context", "payload": {}}


def persist_failure_packet(root: Path, task_id: str, packet: dict[str, Any]) -> dict[str, Any]:
    attempt = max(1, int(packet.get("attempt") or 1))
    recorded = append_only_json_record(
        run_packet_dir(root, task_id, attempt) / "failure-packets",
        "failure_packet",
        packet,
    )
    recorded["path"] = str(recorded.get("record_path") or "")
    try:
        StateRepository(root).record_failure_packet(task_id, recorded)
    except Exception:  # noqa: BLE001 - packet file is the durable fallback
        pass
    return recorded


def failure_packet_from_result(
    root: Path,
    task_id: str,
    *,
    status: str,
    reason: str,
    attempt: int,
    run_id: str = "",
    claim_id: str = "",
    evidence_refs: list[Any] | None = None,
    details: dict[str, Any] | None = None,
    recovery_action: dict[str, Any] | None = None,
) -> dict[str, Any]:
    packet = build_failure_packet(
        task_id=task_id,
        run_id=run_id,
        claim_id=claim_id,
        attempt=attempt,
        status=status,
        reason=reason,
        evidence_refs=evidence_refs,
        details=details,
        recovery_action=recovery_action,
        prior_packets=latest_task_failure_packets(root, task_id),
    )
    return persist_failure_packet(root, task_id, packet)
