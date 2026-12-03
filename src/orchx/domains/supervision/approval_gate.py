"""Single structured approval verdict adapter for supervision gates."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from .contracts import ApprovalFindingSeverity, ApprovalGateFindingContract, ApprovalGateResultContract


APPROVAL_GATE_VERSION = "orchx.approval_gate.v1"
BLOCKING_STATUSES = {"blocked", "critical", "error", "failed", "failure", "rejected"}
PASSING_STATUSES = {"", "ok", "pass", "passed", "skipped", "success", "succeeded", "warning"}
SEVERITY_ALIASES: dict[str, ApprovalFindingSeverity] = {
    "block": "blocker",
    "blocked": "blocker",
    "blocker": "blocker",
    "critical": "blocker",
    "error": "blocker",
    "failed": "blocker",
    "failure": "blocker",
    "warning": "warning",
    "warn": "warning",
    "advisory": "advisory",
    "info": "advisory",
    "notice": "advisory",
}


@dataclass(frozen=True)
class ApprovalGateFinding:
    """Normalized approval finding.

    A blocker is only allowed to stay blocking when it is backed by structured
    evidence. Natural-language detectors can still be recorded, but they remain
    advisory until a structured task/result field supports them.
    """

    source: str
    code: str
    severity: ApprovalFindingSeverity = "advisory"
    message: str = ""
    structured_evidence: bool = False
    details: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        severity = normalize_severity(self.severity, structured_evidence=self.structured_evidence)
        object.__setattr__(self, "severity", severity)

    def to_dict(self) -> ApprovalGateFindingContract:
        return {
            "source": self.source,
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "structured_evidence": bool(self.structured_evidence),
            "details": dict(self.details),
        }


def normalize_severity(value: Any, *, structured_evidence: bool) -> ApprovalFindingSeverity:
    text = str(value or "advisory").strip().lower()
    severity = SEVERITY_ALIASES.get(text, "advisory")
    if severity == "blocker" and not structured_evidence:
        return "advisory"
    return severity


def make_finding(
    *,
    source: str,
    code: str,
    severity: ApprovalFindingSeverity = "advisory",
    message: str = "",
    structured_evidence: bool = False,
    details: Mapping[str, Any] | None = None,
) -> ApprovalGateFinding:
    return ApprovalGateFinding(
        source=str(source or "approval_gate"),
        code=str(code or "finding"),
        severity=severity,
        message=str(message or ""),
        structured_evidence=bool(structured_evidence),
        details=dict(details or {}),
    )


def finding_from_check(
    source: str,
    check: Mapping[str, Any],
    *,
    structured_evidence: bool = True,
    message: str = "",
) -> ApprovalGateFinding | None:
    if bool(check.get("ok")):
        return None
    reason = str(check.get("reason") or "").strip()
    code = reason.split(":", 1)[0].strip() or f"{source}_blocked"
    return make_finding(
        source=source,
        code=code,
        severity="blocker",
        message=message or reason or f"{source} blocked approval",
        structured_evidence=structured_evidence,
        details={"reason": reason},
    )


def normalize_external_findings(
    findings: Iterable[Mapping[str, Any]] | None,
    *,
    default_source: str,
) -> list[ApprovalGateFinding]:
    normalized: list[ApprovalGateFinding] = []
    for item in findings or ():
        if not isinstance(item, Mapping):
            continue
        source = str(item.get("source") or default_source)
        code = str(item.get("code") or item.get("category") or item.get("id") or "finding")
        severity = severity_from_external(item)
        structured = bool(
            item.get("structured_evidence")
            or item.get("structured")
            or item.get("evidence_fields")
            or item.get("data")
            or item.get("details")
        )
        normalized.append(
            make_finding(
                source=source,
                code=code,
                severity=severity,
                message=str(item.get("message") or item.get("reason") or ""),
                structured_evidence=structured,
                details=dict(item.get("details") if isinstance(item.get("details"), Mapping) else item),
            )
        )
    return normalized


def severity_from_external(item: Mapping[str, Any]) -> ApprovalFindingSeverity:
    explicit = item.get("severity") or item.get("level")
    if explicit:
        return SEVERITY_ALIASES.get(str(explicit).strip().lower(), "advisory")
    status = str(item.get("status") or item.get("result") or "").strip().lower()
    if status in BLOCKING_STATUSES or bool(item.get("blocked")):
        return "blocker"
    if status and status not in PASSING_STATUSES:
        return "warning"
    return "advisory"


def gate_mismatch_finding(
    *,
    focused_passed: bool | None,
    standard_gate: Mapping[str, Any] | None,
) -> ApprovalGateFinding | None:
    if focused_passed is not True or not standard_gate:
        return None
    status = str(standard_gate.get("status") or standard_gate.get("result") or "").strip().lower()
    reason = str(standard_gate.get("reason") or standard_gate.get("message") or status).strip()
    if status in PASSING_STATUSES and not bool(standard_gate.get("blocked")):
        return None
    return make_finding(
        source="approval_gate",
        code="gate-mismatch",
        severity="warning",
        message="Focused approval passed while a standard gate reported a failure.",
        structured_evidence=True,
        details={"focused_passed": True, "standard_gate_status": status, "standard_gate_reason": reason},
    )


def build_approval_gate_result(
    *,
    checks: Mapping[str, Mapping[str, Any]] | None = None,
    evidence: Iterable[str] | None = None,
    findings: Iterable[ApprovalGateFinding | Mapping[str, Any]] | None = None,
    detector_findings: Iterable[Mapping[str, Any]] | None = None,
    audit_findings: Iterable[Mapping[str, Any]] | None = None,
    focused_passed: bool | None = None,
    standard_gate: Mapping[str, Any] | None = None,
) -> ApprovalGateResultContract:
    normalized: list[ApprovalGateFinding] = []
    for source, check in (checks or {}).items():
        if not isinstance(check, Mapping):
            continue
        structured = bool(check.get("structured_evidence", True))
        finding = finding_from_check(source, check, structured_evidence=structured)
        if finding is not None:
            normalized.append(finding)
    for item in findings or ():
        if isinstance(item, ApprovalGateFinding):
            normalized.append(item)
        elif isinstance(item, Mapping):
            normalized.extend(normalize_external_findings([item], default_source="approval_gate"))
    normalized.extend(normalize_external_findings(detector_findings, default_source="detector"))
    normalized.extend(normalize_external_findings(audit_findings, default_source="audit"))
    mismatch = gate_mismatch_finding(focused_passed=focused_passed, standard_gate=standard_gate)
    if mismatch is not None:
        normalized.append(mismatch)

    blocking = [item for item in normalized if item.severity == "blocker"]
    warnings = [item for item in normalized if item.severity == "warning"]
    status = "blocked" if blocking else ("warning" if warnings else "ok")
    first = blocking[0] if blocking else None
    reason = f"approval_gate_blocked: {first.code}" if first else ""
    evidence_lines = list(evidence or [])
    evidence_lines.append(
        "approval_gate: status={status} blockers={blockers} warnings={warnings} advisory={advisory}".format(
            status=status,
            blockers=len(blocking),
            warnings=len(warnings),
            advisory=len([item for item in normalized if item.severity == "advisory"]),
        )
    )
    return {
        "version": APPROVAL_GATE_VERSION,
        "status": status,
        "reason": reason,
        "checks": {str(key): dict(value) for key, value in (checks or {}).items()},
        "findings": [item.to_dict() for item in normalized],
        "evidence": evidence_lines,
    }


__all__ = [
    "APPROVAL_GATE_VERSION",
    "ApprovalGateFinding",
    "build_approval_gate_result",
    "finding_from_check",
    "gate_mismatch_finding",
    "make_finding",
    "normalize_external_findings",
]
