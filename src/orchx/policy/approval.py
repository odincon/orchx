"""Mechanical approval gate and Supervisor override receipts."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.policy.detectors import detector_status_for_task


TASK_SCHEMA_V2_REQUIRED_FIELDS = (
    "task_kind",
    "lane",
    "owner_domain",
    "module_owner",
    "write_scope",
    "conflict_scope",
    "read_scope",
    "forbidden_scope",
    "acceptance",
    "required_evidence",
    "affected_tests",
    "detectors",
    "scope_expansion_policy",
    "visible_write_required",
    "strict_artifact_policy",
)

OPEN_SCOPE_STATUSES = {"pending", "open", "routed", "answered"}
OPEN_INTERVENTION_STATUSES = {"open", "pending", "answered"}
RESOLVED_FAILURE_STATUSES = {"resolved", "accepted", "overridden", "superseded"}
NON_OVERRIDABLE_GATE_KINDS = {
    "worker_run_receipt",
    "worker_outcome",
}


@dataclass(frozen=True)
class ApprovalGateResult:
    status: str
    blockers: list[dict[str, Any]]
    warnings: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "blockers": self.blockers,
            "warnings": self.warnings,
            "blocker_count": len(self.blockers),
            "warning_count": len(self.warnings),
        }

    @property
    def non_overridable_blockers(self) -> list[dict[str, Any]]:
        return [
            item
            for item in self.blockers
            if str(item.get("kind") or "") in NON_OVERRIDABLE_GATE_KINDS
        ]


@dataclass(frozen=True)
class TransitionGuard:
    """Single mechanical decision point for task status transitions."""

    record: dict[str, Any]
    open_interventions: list[dict[str, Any]]
    open_agent_requests: list[dict[str, Any]]

    def approval(self) -> ApprovalGateResult:
        return _evaluate_approval_gate(
            self.record,
            open_interventions=self.open_interventions,
            open_agent_requests=self.open_agent_requests,
        )


@dataclass(frozen=True)
class SupervisorOverride:
    id: str
    actor: str
    reason: str
    risks: list[str]
    evidence_refs: list[Any]
    artifact_refs: list[dict[str, Any]]
    overridden_gate_items: list[dict[str, Any]]
    recorded_at: str
    task_id: str
    attempt: int
    run_id: str
    claim_id: str
    hash_status: str
    receipt_version: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "receipt_version": self.receipt_version,
            "task_id": self.task_id,
            "attempt": self.attempt,
            "run_id": self.run_id,
            "claim_id": self.claim_id,
            "actor": self.actor,
            "reason": self.reason,
            "risks": self.risks,
            "evidence_refs": self.evidence_refs,
            "artifact_refs": self.artifact_refs,
            "hash_status": self.hash_status,
            "overridden_gate_items": self.overridden_gate_items,
            "recorded_at": self.recorded_at,
            "authority": "supervisor_human_equivalent",
            "can_mutate_task_status": True,
        }


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def task_schema_version(record: dict[str, Any]) -> int:
    value = record.get("schema_version", record.get("task_schema_version", 1))
    try:
        return int(value or 1)
    except (TypeError, ValueError):
        return 1


def field_is_present(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set, dict)):
        return True
    return True


def task_schema_v2_missing_fields(record: dict[str, Any]) -> list[str]:
    if task_schema_version(record) < 2:
        return []
    missing: list[str] = []
    for field in TASK_SCHEMA_V2_REQUIRED_FIELDS:
        if field not in record or not field_is_present(record.get(field)):
            missing.append(field)
    return missing


def evaluate_approval_gate(
    record: dict[str, Any],
    *,
    open_interventions: list[dict[str, Any]] | None = None,
    open_agent_requests: list[dict[str, Any]] | None = None,
) -> ApprovalGateResult:
    """Return mechanical blockers that worker/verifier output cannot bypass."""

    return TransitionGuard(
        record=record,
        open_interventions=list(open_interventions or []),
        open_agent_requests=list(open_agent_requests or []),
    ).approval()


def _evaluate_approval_gate(
    record: dict[str, Any],
    *,
    open_interventions: list[dict[str, Any]],
    open_agent_requests: list[dict[str, Any]],
) -> ApprovalGateResult:
    """Implementation for :class:`TransitionGuard`."""

    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    missing_fields = task_schema_v2_missing_fields(record)
    if missing_fields:
        blockers.append({"kind": "task_schema_v2_missing_fields", "fields": missing_fields})

    pre_approval = record.get("pre_approval") if isinstance(record.get("pre_approval"), dict) else {}
    if pre_approval and str(pre_approval.get("status") or "").strip() not in {"", "ok", "pass"}:
        blockers.append(
            {
                "kind": "pre_approval",
                "reason": str(pre_approval.get("reason") or "pre_approval_blocked"),
                "checks": pre_approval.get("checks") if isinstance(pre_approval.get("checks"), dict) else {},
            }
        )

    run_receipt = record.get("run_receipt") if isinstance(record.get("run_receipt"), dict) else {}
    requires_receipt = bool(
        run_receipt
        or record.get("run_id")
        or record.get("claim_id")
        or record.get("attempt")
        or task_schema_version(record) >= 2
    )
    receipt_ok, receipt_reason = worker_run_receipt_status(run_receipt, record=record, required=requires_receipt)
    if not receipt_ok:
        blockers.append({"kind": "worker_run_receipt", "reason": receipt_reason})

    sync_receipt = record.get("sync_back_receipt") if isinstance(record.get("sync_back_receipt"), dict) else {}
    if sync_receipt:
        transfer_status = str(sync_receipt.get("transfer_status") or "").strip().lower()
        legacy_status = str(sync_receipt.get("status") or "").strip().lower()
        target_hash_verified = sync_receipt.get("target_hash_verified")
        if target_hash_verified is None:
            target_hash_verified = sync_receipt.get("post_write_verified")
        if transfer_status in {"blocked", "partial"} or legacy_status in {"blocked", "failed", "error", "partial_ok"}:
            blockers.append(
                {
                    "kind": "sync_transfer",
                    "reason": str(sync_receipt.get("reason") or transfer_status or legacy_status),
                }
            )
        elif target_hash_verified is False:
            blockers.append({"kind": "sync_transfer", "reason": "target_hash_not_verified"})

    for request in record.get("scope_expansion_requests") or []:
        if not isinstance(request, dict):
            continue
        if str(request.get("status") or "") in OPEN_SCOPE_STATUSES:
            blockers.append(
                {
                    "kind": "pending_scope_expansion",
                    "id": str(request.get("id") or ""),
                    "paths": request.get("paths") if isinstance(request.get("paths"), list) else [],
                }
            )

    latest_failure = record.get("latest_failure_packet") if isinstance(record.get("latest_failure_packet"), dict) else {}
    if (
        latest_failure
        and failure_packet_applies_to_current_attempt(record, latest_failure)
        and str(latest_failure.get("status") or "") not in RESOLVED_FAILURE_STATUSES
    ):
        blockers.append(
            {
                "kind": "unresolved_failure_packet",
                "failure_class": str(latest_failure.get("failure_class") or ""),
                "reason": str(latest_failure.get("reason") or ""),
                "attempt": latest_failure.get("attempt"),
            }
        )

    for intervention in open_interventions or []:
        if not isinstance(intervention, dict):
            continue
        if str(intervention.get("status") or "") not in OPEN_INTERVENTION_STATUSES:
            continue
        if intervention_is_blocking(intervention):
            blockers.append(
                {
                    "kind": "blocking_intervention",
                    "id": str(intervention.get("id") or ""),
                    "intervention_kind": str(intervention.get("kind") or ""),
                    "reason": str(intervention.get("reason") or intervention.get("message") or ""),
                }
            )
        else:
            warnings.append({"kind": "open_intervention", "id": str(intervention.get("id") or "")})

    for request in open_agent_requests or []:
        if not isinstance(request, dict):
            continue
        if str(request.get("status") or "") in {"open", "routed", "answered"}:
            blockers.append(
                {
                    "kind": "open_agent_request",
                    "id": str(request.get("id") or ""),
                    "request_type": str(request.get("request_type") or ""),
                    "status": str(request.get("status") or ""),
                }
            )

    for item in runtime_statuses_from_record(record):
        if item["status"] in {"blocked", "failed", "error", "partial_ok"}:
            blockers.append({"kind": "runtime_artifact_status", **item})

    detector_status = record.get("detector_status") if isinstance(record.get("detector_status"), dict) else detector_status_for_task(record)
    detector_state = str(detector_status.get("status") or "").strip()
    if detector_state in {"fail", "missing", "unknown"}:
        blockers.append({"kind": "detector_status", "status": detector_state, "detectors": detector_status.get("detectors") or []})
    else:
        advisory_detectors = [
            item for item in detector_status.get("detectors") or []
            if isinstance(item, dict) and item.get("status") in {"fail", "missing", "unknown"}
        ]
        if advisory_detectors:
            warnings.append({"kind": "detector_advisory", "detectors": advisory_detectors})

    return ApprovalGateResult(status="blocked" if blockers else "pass", blockers=blockers, warnings=warnings)


def worker_run_receipt_status(
    receipt: dict[str, Any],
    *,
    record: dict[str, Any],
    required: bool,
) -> tuple[bool, str]:
    """Validate a terminal worker outcome for the current attempt."""

    if not receipt:
        return (False, "run_receipt_missing") if required else (True, "")
    status = str(receipt.get("status") or "").strip().lower()
    if status not in {"ok", "completed", "finished", "succeeded", "success"}:
        return False, f"run_receipt_nonterminal:{status or 'missing'}"
    finished_at = str(
        receipt.get("finished_at")
        or receipt.get("completed_at")
        or receipt.get("terminal_at")
        or ""
    ).strip()
    if not finished_at:
        return False, "run_receipt_terminal_timestamp_missing"
    try:
        exit_code = int(receipt.get("exit_code", 0))
    except (TypeError, ValueError):
        return False, "run_receipt_exit_code_invalid"
    if exit_code != 0:
        return False, f"run_receipt_exit_code:{exit_code}"
    current_attempt = _positive_int(record.get("attempt"))
    receipt_attempt = _positive_int(receipt.get("attempt"))
    if current_attempt and receipt_attempt and receipt_attempt != current_attempt:
        return False, f"run_receipt_attempt_mismatch:{receipt_attempt}!={current_attempt}"
    record_run_id = str(record.get("run_id") or "").strip()
    receipt_run_id = str(receipt.get("run_id") or "").strip()
    if record_run_id and receipt_run_id and receipt_run_id != record_run_id:
        return False, "run_receipt_run_id_mismatch"
    return True, ""


def _positive_int(value: Any) -> int:
    try:
        result = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return result if result > 0 else 0


def intervention_is_blocking(intervention: dict[str, Any]) -> bool:
    kind = str(intervention.get("kind") or "").lower()
    risk = str(intervention.get("risk") or "").lower()
    return bool(intervention.get("response_required")) or risk in {"high", "critical"} or "block" in kind


def manifest_status_from_record(record: dict[str, Any]) -> str:
    statuses = runtime_statuses_from_record(record)
    for item in statuses:
        if item["status"] in {"blocked", "failed", "error", "partial_ok"}:
            return item["status"]
    for item in statuses:
        if item["status"]:
            return item["status"]
    return ""


def runtime_statuses_from_record(record: dict[str, Any]) -> list[dict[str, str]]:
    statuses: list[dict[str, str]] = []
    for key in ("artifact_manifest", "sync_back_receipt"):
        value = record.get(key)
        if isinstance(value, dict):
            status = str(value.get("status") or "").strip()
            if status:
                statuses.append({"source": key, "status": status})
    for key in ("manifest_status", "sync_back_status"):
        value = record.get(key)
        if isinstance(value, str) and value.strip():
            statuses.append({"source": key, "status": value.strip()})
        elif isinstance(value, dict):
            status = str(value.get("status") or "").strip()
            if status:
                statuses.append({"source": key, "status": status})
    return statuses


def failure_packet_applies_to_current_attempt(record: dict[str, Any], packet: dict[str, Any]) -> bool:
    try:
        current_attempt = int(record.get("attempt") or 0)
    except (TypeError, ValueError):
        current_attempt = 0
    try:
        packet_attempt = int(packet.get("attempt") or 0)
    except (TypeError, ValueError):
        packet_attempt = 0
    if current_attempt <= 0 or packet_attempt <= 0:
        return True
    return packet_attempt >= current_attempt


def normalize_override_payload(value: Any) -> dict[str, Any]:
    if value is True:
        return {}
    if isinstance(value, dict):
        return dict(value)
    return {}


def build_supervisor_override(
    task_id: str,
    *,
    actor: str,
    payload: dict[str, Any],
    gate: ApprovalGateResult,
    root: Path | None = None,
    record: dict[str, Any] | None = None,
) -> SupervisorOverride:
    reason = str(payload.get("reason") or payload.get("rationale") or "").strip()
    if not reason:
        raise ValueError("supervisor override requires reason")
    risks = [str(item) for item in normalize_list(payload.get("risks") or payload.get("risk")) if str(item).strip()]
    evidence_refs = normalize_list(payload.get("evidence_refs") or payload.get("evidence"))
    artifact_refs = normalize_list(payload.get("artifact_refs") or payload.get("artifact_ref"))
    if not risks:
        raise ValueError("supervisor override requires at least one risk")
    if not evidence_refs:
        raise ValueError("supervisor override requires at least one evidence_ref")
    if not artifact_refs:
        artifact_refs = list(evidence_refs)

    attempt = _override_attempt(payload, record)
    identity = _override_runtime_identity(root, task_id, attempt, payload, record)
    run_id = str(identity.get("run_id") or "").strip()
    claim_id = str(identity.get("claim_id") or "").strip()
    if root is not None:
        if attempt <= 0:
            raise ValueError("supervisor override requires current attempt")
        if not run_id:
            raise ValueError("supervisor override requires run_id")
        if not claim_id:
            raise ValueError("supervisor override requires claim_id")
        evidence_refs = [
            _hash_current_attempt_ref(root, task_id, attempt, item, ref_kind="evidence")
            for item in evidence_refs
        ]
        artifact_refs = [
            _hash_current_attempt_ref(root, task_id, attempt, item, ref_kind="artifact")
            for item in artifact_refs
        ]
    else:
        evidence_refs = [_legacy_ref_item(item, ref_kind="evidence") for item in evidence_refs]
        artifact_refs = [_legacy_ref_item(item, ref_kind="artifact") for item in artifact_refs]
    seed = json.dumps(
        {
            "task_id": task_id,
            "actor": actor,
            "reason": reason,
            "blockers": gate.blockers,
            "evidence_refs": evidence_refs,
            "artifact_refs": artifact_refs,
            "at": now_iso(),
        },
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:10]
    return SupervisorOverride(
        id=f"override-{digest}",
        actor=actor or "supervisor",
        reason=reason,
        risks=risks,
        evidence_refs=evidence_refs,
        artifact_refs=artifact_refs,
        overridden_gate_items=gate.blockers,
        recorded_at=now_iso(),
        task_id=task_id,
        attempt=attempt,
        run_id=run_id,
        claim_id=claim_id,
        hash_status="verified" if all(str(item.get("sha256") or "") for item in [*evidence_refs, *artifact_refs] if isinstance(item, dict)) else "unverified",
    )


def normalize_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _override_attempt(payload: dict[str, Any], record: dict[str, Any] | None) -> int:
    for source in (payload, record or {}):
        try:
            attempt = int(source.get("attempt") or 0)
        except (TypeError, ValueError):
            attempt = 0
        if attempt > 0:
            return attempt
    return 0


def _override_runtime_identity(
    root: Path | None,
    task_id: str,
    attempt: int,
    payload: dict[str, Any],
    record: dict[str, Any] | None,
) -> dict[str, str]:
    sources: list[dict[str, Any]] = [payload, record or {}]
    attempt_record = _attempt_record(record or {}, attempt)
    if attempt_record:
        sources.append(attempt_record)
    for key in ("run_receipt", "sync_back_receipt", "artifact_manifest"):
        value = (record or {}).get(key)
        if isinstance(value, dict):
            sources.append(value)
    if root is not None and attempt > 0:
        run_dir = root / "state" / "runs" / _safe_task_id(task_id) / str(attempt)
        evidence_dir = root / "state" / "evidence" / _safe_task_id(task_id) / str(attempt)
        for path in (
            run_dir / "run_receipt.json",
            run_dir / "sync_back_receipt.json",
            evidence_dir / "artifact_manifest.json",
        ):
            payload_from_file = _read_json_dict(path)
            if payload_from_file:
                sources.append(payload_from_file)

    run_id = ""
    claim_id = ""
    for source in sources:
        if not run_id:
            run_id = str(source.get("run_id") or "").strip()
        if not claim_id:
            claim_id = str(source.get("claim_id") or "").strip()
        if run_id and claim_id:
            break
    return {"run_id": run_id, "claim_id": claim_id}


def _attempt_record(record: dict[str, Any], attempt: int) -> dict[str, Any]:
    attempts = record.get("attempts")
    if not isinstance(attempts, list):
        return {}
    for item in reversed(attempts):
        if not isinstance(item, dict):
            continue
        try:
            item_attempt = int(item.get("attempt") or 0)
        except (TypeError, ValueError):
            item_attempt = 0
        if attempt > 0 and item_attempt == attempt:
            return item
    return {}


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _hash_current_attempt_ref(root: Path, task_id: str, attempt: int, item: Any, *, ref_kind: str) -> dict[str, Any]:
    raw_path = ""
    if isinstance(item, dict):
        raw_path = str(item.get("path") or item.get("value") or item.get("ref") or "").strip()
    else:
        raw_path = str(item or "").strip()
    if not raw_path:
        raise ValueError(f"supervisor override {ref_kind}_ref requires a path")
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = root / path
    try:
        resolved = path.resolve()
    except OSError as exc:
        raise ValueError(f"supervisor override {ref_kind}_ref is invalid: {raw_path}") from exc
    allowed_roots = [
        (root / "state" / "runs" / _safe_task_id(task_id) / str(attempt)).resolve(),
        (root / "state" / "evidence" / _safe_task_id(task_id) / str(attempt)).resolve(),
    ]
    if not any(_is_relative_to(resolved, allowed) for allowed in allowed_roots):
        raise ValueError(
            f"supervisor override {ref_kind}_ref must belong to current attempt "
            f"state/runs/{_safe_task_id(task_id)}/{attempt} or state/evidence/{_safe_task_id(task_id)}/{attempt}: {raw_path}"
        )
    if not resolved.is_file():
        raise ValueError(f"supervisor override {ref_kind}_ref does not exist: {raw_path}")
    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
    rel = resolved.relative_to(root.resolve()).as_posix()
    result = {"type": ref_kind, "path": rel, "sha256": digest}
    if isinstance(item, dict):
        for key in ("kind", "label", "description"):
            if item.get(key):
                result[key] = item[key]
    return result


def _legacy_ref_item(item: Any, *, ref_kind: str) -> dict[str, Any]:
    if isinstance(item, dict):
        value = dict(item)
        value.setdefault("type", ref_kind)
        return value
    return {"type": ref_kind, "value": item, "sha256": ""}


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _safe_task_id(task_id: str) -> str:
    return "".join(char if char.isalnum() or char in "._-" else "_" for char in str(task_id or "")) or "task"
