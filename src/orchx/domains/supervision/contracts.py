"""Contracts owned by the supervision domain."""

from __future__ import annotations

from typing import Any, Literal, TypedDict


ArtifactKind = Literal["source", "test", "config", "contract", "docs", "state", "generated", "asset", "unknown"]
GateStatus = Literal["ok", "warning", "skipped"]
ApprovalFindingSeverity = Literal["blocker", "warning", "advisory"]
ApprovalGateStatus = Literal["ok", "blocked", "warning"]


class OutcomePolicyContract(TypedDict, total=False):
    """Expected artifact/outcome policy for one task or mission."""

    primary_artifact_kinds: list[ArtifactKind]
    supporting_artifact_kinds: list[ArtifactKind]
    docs_only_allowed: bool
    require_behavior_evidence: bool
    mode: str


class OutcomeGateContract(TypedDict, total=False):
    """Result of checking whether task artifacts match the mission outcome."""

    status: GateStatus
    task_id: str
    policy: OutcomePolicyContract
    changed_count: int
    changed_paths: list[str]
    artifact_kinds: dict[str, int]
    primary_hits: list[ArtifactKind]
    supporting_only: bool
    docs_only: bool
    behavior_evidence: bool
    findings: list[dict[str, str]]
    evidence: str


class ApprovalGateFindingContract(TypedDict, total=False):
    """Typed approval finding from a detector, audit, or pre-approval check."""

    source: str
    code: str
    severity: ApprovalFindingSeverity
    message: str
    structured_evidence: bool
    details: dict[str, Any]


class ApprovalGateResultContract(TypedDict, total=False):
    """Single blocking approval verdict consumed before repository mutation."""

    version: str
    status: ApprovalGateStatus
    reason: str
    checks: dict[str, dict[str, Any]]
    findings: list[ApprovalGateFindingContract]
    evidence: list[str]
