"""Contracts owned by the monitoring domain."""

from __future__ import annotations

from typing import Any, TypedDict


class BoardSnapshotContract(TypedDict, total=False):
    """Single-screen supervisor board payload."""

    project: dict[str, Any]
    summary: dict[str, Any]
    task_columns: dict[str, list[dict[str, Any]]]
    active_workers: list[dict[str, Any]]
    alerts: list[dict[str, Any]]
    agent_requests: list[dict[str, Any]]
    recent_events: list[dict[str, Any]]
    revision: str


class WorkerStreamEventContract(TypedDict, total=False):
    """Worker drawer stream event."""

    kind: str
    worker_id: str
    task_id: str
    timestamp: str
    payload: dict[str, Any]

