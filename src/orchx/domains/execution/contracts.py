"""Contracts owned by the execution domain."""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from orchx.execution.path_refs import PathRef


WorkerLifecycleState = Literal[
    "spawning",
    "trust_required",
    "tool_permission_required",
    "ready_for_prompt",
    "prompt_sent",
    "prompt_accepted",
    "running",
    "blocked",
    "finished",
    "failed",
]


class RunPacketContract(TypedDict, total=False):
    """Minimal executor packet derived from a full task card."""

    objective: str
    scope: list[str | PathRef]
    write_scope: list[str | PathRef]
    forbidden_scope: list[str | PathRef]
    workspace: str
    branch_policy: str
    acceptance_tests: list[str]
    evidence_contract: list[str]
    escalation_policy: str


class WorkerLifecycleEventContract(TypedDict, total=False):
    """Structured lifecycle event emitted by launchers and workers."""

    worker_id: str
    task_id: str
    state: WorkerLifecycleState
    timestamp: str
    message: str
    provider_id: str
    adapter: str
    model: str


WorkerOutcomeState = Literal[
    "succeeded",
    "blocked",
    "failed",
    "frozen",
    "changes_requested",
]


class WorkerOutcome(TypedDict):
    """Provider-neutral terminal outcome for one exact task attempt."""

    task_id: str
    attempt: int
    run_id: str
    status: WorkerOutcomeState
    finished_at: str
    exit_code: int
    reason: NotRequired[str]
    evidence_ids: NotRequired[list[str]]


TransferStatus = Literal["full", "partial", "none", "blocked"]


class TransferReceipt(TypedDict):
    """Byte-transfer result.  It intentionally carries no approval decision."""

    task_id: str
    attempt: int
    run_id: str
    transfer_status: TransferStatus
    target_hash_verified: bool
    changed_paths: list[str]
    reason: NotRequired[str]


class ApprovalReceipt(TypedDict):
    task_id: str
    attempt: int
    decision: Literal["approve", "request_changes", "reject"]
    actor: str
    decided_at: str
    evidence_ids: list[str]
    reason: NotRequired[str]


class ProcessRecord(TypedDict):
    run_id: str
    task_id: str
    attempt: int
    role: str
    pid: int
    pgid: int
    sid: int
    started_at: str


class StopRequest(TypedDict):
    request_id: str
    run_id: str
    requested_at: str
    status: Literal["stop_requested"]
    reason: str
    deadline: str


class StopReceipt(TypedDict):
    request_id: str
    run_id: str
    completed_at: str
    signaled: list[int]
    exited: list[int]
    escalated: list[int]
    survivors: list[int]
