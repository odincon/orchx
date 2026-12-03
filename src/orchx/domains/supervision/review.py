"""Review decision helpers for autopilot supervision."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass(frozen=True)
class ReviewDecision:
    """A normalized supervisor decision before side effects are applied."""

    action: str
    source: str
    reason: str = ""
    evidence: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def approve(cls, *, source: str, evidence: list[str]) -> "ReviewDecision":
        return cls(action="approve", source=source, evidence=tuple(evidence))

    @classmethod
    def request_changes(cls, *, source: str, reason: str, evidence: list[str]) -> "ReviewDecision":
        return cls(action="request_changes", source=source, reason=reason, evidence=tuple(evidence))

    @classmethod
    def block(cls, *, source: str, reason: str, evidence: list[str]) -> "ReviewDecision":
        return cls(action="block", source=source, reason=reason, evidence=tuple(evidence))

    @classmethod
    def hold(cls, *, source: str, reason: str, evidence: list[str]) -> "ReviewDecision":
        return cls(action="hold", source=source, reason=reason, evidence=tuple(evidence))

    def evidence_list(self) -> list[str]:
        return list(self.evidence)

    def dry_run_label(self) -> str:
        if self.action == "approve":
            return "would_approve"
        if self.action == "request_changes":
            return "would_request_changes"
        if self.action == "block":
            return "would_block"
        if self.action == "hold":
            return "would_hold"
        return "wait"


def new_review_record(task_id: str) -> dict[str, Any]:
    """Create the stable review result envelope used by reports and gates."""

    return {
        "task_id": task_id,
        "started_at": now_iso(),
        "audit": {},
        "progress_gate": {},
        "outcome_gate": {},
        "verification": [],
        "decision": "wait",
        "reason": "",
    }


def complete_review(review: dict[str, Any], *, decision: str | None = None, reason: str | None = None) -> dict[str, Any]:
    """Finalize a review record without changing existing populated fields."""

    if decision is not None:
        review["decision"] = decision
    if reason is not None:
        review["reason"] = reason
    review["completed_at"] = now_iso()
    return review


def progress_gate_failure_reason(gate: dict[str, Any]) -> str:
    findings = gate.get("findings") if isinstance(gate.get("findings"), list) else []
    messages = []
    for finding in findings[:3]:
        if isinstance(finding, dict):
            messages.append(str(finding.get("message") or finding.get("code") or "progress gate finding"))
    if not messages:
        messages.append("public worker progress contract was not satisfied")
    return "progress_gate_failed: " + "; ".join(messages)


def audit_is_critical(report: dict[str, Any]) -> bool:
    summary = report.get("summary") or {}
    return int(summary.get("critical") or 0) > 0 or any(
        str(item.get("severity") or "") == "critical"
        for item in report.get("evidence_gaps") or []
        if isinstance(item, dict)
    )


def audit_reason(report: dict[str, Any]) -> str:
    gaps = [
        item
        for item in report.get("evidence_gaps") or []
        if isinstance(item, dict) and str(item.get("severity") or "") == "critical"
    ]
    if gaps:
        return "audit evidence gap: " + "; ".join(str(item.get("message") or item) for item in gaps[:3])
    findings: list[str] = []
    for key in (
        "macro_alignment",
        "contract_boundary_findings",
        "cohesion_coupling_findings",
        "conditional_complexity_findings",
        "test_integrity_findings",
    ):
        for item in report.get(key) or []:
            if str(item.get("severity") or "") == "critical":
                findings.append(str(item.get("message") or item))
    return "audit critical finding: " + "; ".join(findings[:3] or ["unknown critical finding"])


def structural_audit_block_reason(report: dict[str, Any]) -> str:
    """Return a block reason for failures a worker cannot repair by editing code."""

    for item in report.get("contract_boundary_findings") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("severity") or "") != "critical":
            continue
        message = str(item.get("message") or "contract boundary critical finding").strip()
        return f"task_card_invalid: {message}"
    return ""


def normalize_review_reason(reason: str) -> str:
    return " ".join(str(reason or "").strip().lower().split())


def config_flag(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def compact_audit(report: dict[str, Any]) -> dict[str, Any]:
    infrastructure_notices = [
        item
        for item in report.get("test_integrity_findings") or []
        if isinstance(item, dict) and str(item.get("category") or "") == "infrastructure_notice"
    ]
    return {
        "decision_advice": report.get("decision_advice", ""),
        "summary": report.get("summary", {}),
        "evidence_gap_count": len(report.get("evidence_gaps") or []),
        "critical_evidence_gap_count": len(
            [
                item
                for item in report.get("evidence_gaps") or []
                if isinstance(item, dict) and str(item.get("severity") or "") == "critical"
            ]
        ),
        "infrastructure_notice_count": len(infrastructure_notices),
        "questions_for_supervisor": report.get("questions_for_supervisor", []),
    }


def verification_preflight_reason(result: dict[str, Any], task_id: str) -> str:
    for item in result.get("items") or []:
        if str(item.get("task_id") or "") != task_id:
            continue
        for check in item.get("checks") or []:
            if check.get("blocked"):
                return str(check.get("detail") or check.get("status") or "verification preflight blocked")
    return "verification preflight blocked"


def compact_command_output(stdout: str, stderr: str, limit: int = 500) -> str:
    text = "\n".join(part.strip() for part in (stdout, stderr) if part and part.strip())
    text = " ".join(text.split())
    if not text:
        return "no output"
    return text[-limit:]


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
