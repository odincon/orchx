"""Task-card read helpers shared by CLI, preflight, and packet builders."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from orchx.state import StateRepository


def find_task_payload(root: Path, task_id: str) -> dict[str, Any]:
    repository = StateRepository(root)
    if not repository.tasks_path.exists():
        raise RuntimeError(f"tasks file does not exist: {repository.tasks_path}")
    try:
        raw = json.loads(repository.tasks_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"tasks file is invalid JSON: {repository.tasks_path}") from exc
    raw_tasks = raw.get("tasks", {})
    if isinstance(raw_tasks, dict):
        task = raw_tasks.get(task_id)
        if isinstance(task, dict):
            return {"id": task_id, **task}
    if isinstance(raw_tasks, list):
        for item in raw_tasks:
            if isinstance(item, dict) and str(item.get("id") or item.get("task_id")) == task_id:
                return dict(item)
    raise RuntimeError(f"task not found: {task_id}")
