"""Contracts owned by the planning domain."""

from __future__ import annotations

from typing import Any, Literal, TypedDict


RiskLevel = Literal["low", "medium", "high"]


class TaskCardContract(TypedDict, total=False):
    """Minimum task-card shape produced by Architect Planner."""

    id: str
    title: str
    goal: str
    task_kind: str
    write_scope: list[str]
    forbidden_scope: list[str]
    input_contracts: list[str]
    output_contracts: list[str]
    affected_tests: list[str]
    acceptance: list[str]
    expected_artifact_kinds: list[str]
    outcome_policy: dict[str, Any]


class ArchitectProposalContract(TypedDict, total=False):
    """Auditable macro-goal decomposition output."""

    proposal_id: str
    sprint: str
    label: str
    risk: RiskLevel
    tasks: list[TaskCardContract]
    materializable: bool
