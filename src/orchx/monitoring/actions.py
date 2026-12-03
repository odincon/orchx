"""Controlled monitor action helpers."""

from __future__ import annotations

from typing import Any

from orchx.state import StateRepository


def normalize_task_action(action: str) -> str:
    return str(action or "").strip().replace("-", "_")

def resolve_intervention_by_id(
    repository: StateRepository,
    intervention_id: str,
    *,
    actor: str,
    resolution: str,
) -> dict[str, Any]:
    wanted = str(intervention_id or "").strip()
    if not wanted:
        raise ValueError("intervention id is required")
    for item in repository.list_interventions(status="", limit=10_000):
        if str(item.get("id") or "") == wanted:
            task_id = str(item.get("task_id") or "")
            return repository.resolve_intervention(task_id, wanted, actor=actor, resolution=resolution)
    raise ValueError(f"intervention not found: {wanted}")
