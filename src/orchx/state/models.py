"""Core data structures for the OrchX monitor."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(slots=True)
class TaskRecord:
    """A normalized task card used by the monitor UI."""

    id: str
    title: str
    owner: str
    status: str
    verify_status: str = "unknown"
    schema_version: int = 1
    priority: str = "P2"
    goal: str = ""
    task_kind: str = ""
    lane: str = ""
    owner_domain: str = ""
    module_owner: str = ""
    legacy_readonly: bool = False
    updated_at: str | None = None
    blocked_reason: str | None = None
    depends_on: list[str] = field(default_factory=list)
    write_scope: list[str] = field(default_factory=list)
    conflict_scope: list[str] = field(default_factory=list)
    read_scope: list[str] = field(default_factory=list)
    input_contracts: list[str] = field(default_factory=list)
    output_contracts: list[str] = field(default_factory=list)
    required_contracts: list[str] = field(default_factory=list)
    provided_contracts: list[str] = field(default_factory=list)
    public_interfaces: list[str] = field(default_factory=list)
    forbidden_scope: list[str] = field(default_factory=list)
    side_effects: list[str] = field(default_factory=list)
    shadow_revision: str | None = None
    dependency_context: list[Any] = field(default_factory=list)
    impact_set: list[str] = field(default_factory=list)
    affected_tests: list[str] = field(default_factory=list)
    required_evidence: list[str] = field(default_factory=list)
    detectors: list[str] = field(default_factory=list)
    scope_expansion_policy: dict[str, Any] = field(default_factory=dict)
    visible_write_required: bool = False
    strict_artifact_policy: dict[str, Any] = field(default_factory=dict)
    forbidden_edges: list[Any] = field(default_factory=list)
    acceptance: list[str] = field(default_factory=list)
    risk: list[str] = field(default_factory=list)
    evidence: list[Any] = field(default_factory=list)
    attempts: list[Any] = field(default_factory=list)
    current_attempt: dict[str, Any] | None = None
    change_requests: list[Any] = field(default_factory=list)
    open_change_request: dict[str, Any] | None = None
    scope_expansion_requests: list[Any] = field(default_factory=list)
    pending_scope_expansion_count: int = 0
    claim_id: str | None = None
    claimed_by: str | None = None
    claimed_at: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None
    run_id: str | None = None
    attempt: int | None = None
    worker_host: str | None = None
    worker_endpoint: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    evidence_status: str = "missing"
    mechanical_gate: dict[str, Any] = field(default_factory=dict)
    manifest_status: str = "missing"
    blocking_interventions: list[Any] = field(default_factory=list)
    detector_status: dict[str, Any] = field(default_factory=dict)
    supervisor_override: dict[str, Any] = field(default_factory=dict)
    mutation_authority: dict[str, Any] = field(default_factory=dict)
    sync_back_status: str = "missing"
    mailbox_count: int = 0
    is_locked: bool = False
    worker_pid: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class WorkerRecord:
    """A monitor-friendly view of the worker currently handling a task."""

    name: str
    task_id: str
    status: str
    pid: int | None
    updated_at: str | None
    verify_status: str
    mailbox_count: int = 0
    is_locked: bool = False
    is_custom: bool = False
    role: str = "executor"
    claim_id: str | None = None
    claimed_by: str | None = None
    claimed_at: str | None = None
    lease_expires_at: str | None = None
    heartbeat_at: str | None = None
    run_id: str | None = None
    attempt: int | None = None
    worker_host: str | None = None
    worker_endpoint: str | None = None
    branch: str | None = None
    head_sha: str | None = None
    evidence_status: str = "missing"
    agent_kind: str | None = None
    domain: str | None = None
    capabilities: list[str] = field(default_factory=list)
    workspace_scope: list[str] = field(default_factory=list)
    provider_id: str | None = None
    adapter: str | None = None
    model: str | None = None
    local_provider: str | None = None
    provider_role: str | None = None
    command: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class LogRecord:
    """A tailed log record exposed to the UI."""

    name: str
    updated_at: str | None
    tail: list[str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class EventRecord:
    """An event record shown in the live timeline."""

    kind: str
    source: str
    message: str
    timestamp: str | None = None
    level: str = "info"
    event_id: str | None = None
    seq: int | None = None
    worker_id: str | None = None
    task_id: str | None = None
    provenance: str | None = None
    confidence: str | None = None
    fingerprint: str | None = None
    dedupe_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
