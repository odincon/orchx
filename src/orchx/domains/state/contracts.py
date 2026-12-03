"""Contracts owned by the state domain."""

from __future__ import annotations

from typing import Any, TypedDict

from orchx.state.statuses import TaskStatus, VerifyStatus


class TaskRecordContract(TypedDict, total=False):
    """Persisted task state contract used by repository consumers."""

    id: str
    title: str
    owner: str
    status: TaskStatus
    verify_status: VerifyStatus
    task_kind: str
    owner_domain: str
    module_owner: str
    legacy_readonly: bool
    write_scope: list[str]
    forbidden_scope: list[str]
    affected_tests: list[str]
    acceptance: list[str]
    evidence: list[Any]
    outcome_policy: dict[str, Any]


class AgentRequestContract(TypedDict, total=False):
    """Structured cross-agent request / contract handshake."""

    request_id: str
    task_id: str
    worker_id: str
    request_type: str
    target_module: str
    summary: str
    reason: str
    requested_contract: dict[str, Any]
    status: str
    owner_response: str
    supervisor_decision: str
