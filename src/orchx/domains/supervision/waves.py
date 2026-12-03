"""Wave-level verification and write-scope helpers."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


COMMAND_RE = re.compile(
    r"\b(pytest|npm\s+run|npx|pnpm|yarn|go\s+test|cargo\s+test|ruff|mypy|python|uv|make)\b",
    re.I,
)


def selected_verification_commands(values: list[Any]) -> list[str]:
    commands: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if not text or "orchx.cli audit" in text:
            continue
        if not COMMAND_RE.search(text):
            continue
        if text not in commands:
            commands.append(text)
    return commands


def write_scope_snapshot_for_task(repository: Any, task: dict[str, Any]) -> dict[str, Any]:
    """Capture compact mtime/size metadata for a task write scope."""

    items: list[dict[str, Any]] = []
    for path in repository.iter_write_scope_paths(as_list(task.get("write_scope"))):
        if len(items) >= 250:
            break
        try:
            exists = path.exists()
            stat = path.stat() if exists else None
        except OSError:
            exists = False
            stat = None
        items.append(
            {
                "path": display_workspace_path(repository, path),
                "exists": bool(exists),
                "size": int(stat.st_size) if stat else 0,
                "mtime": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat() if stat else "",
            }
        )
    return {
        "item_count": len(items),
        "items": items,
    }


def diff_write_scope_snapshot(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Return per-task write-scope changes between two wave snapshots."""

    before_tasks = before.get("tasks") if isinstance(before.get("tasks"), dict) else {}
    after_tasks = after.get("tasks") if isinstance(after.get("tasks"), dict) else {}
    task_ids = sorted(set(before_tasks) | set(after_tasks))
    tasks: dict[str, Any] = {}
    changed_task_ids: list[str] = []
    for task_id in task_ids:
        delta = diff_write_scope_items(
            (before_tasks.get(task_id) or {}).get("items") or [],
            (after_tasks.get(task_id) or {}).get("items") or [],
        )
        tasks[task_id] = delta
        if int(delta.get("changed_count") or 0) > 0:
            changed_task_ids.append(task_id)
    return {
        "captured_at": now_iso(),
        "task_count": len(task_ids),
        "changed_task_ids": changed_task_ids,
        "changed_task_count": len(changed_task_ids),
        "tasks": tasks,
    }


def diff_write_scope_items(before: list[Any], after: list[Any]) -> dict[str, Any]:
    before_by_path = {
        str(item.get("path") or ""): item
        for item in before
        if isinstance(item, dict) and str(item.get("path") or "")
    }
    after_by_path = {
        str(item.get("path") or ""): item
        for item in after
        if isinstance(item, dict) and str(item.get("path") or "")
    }
    changes: list[dict[str, Any]] = []
    for path, item in after_by_path.items():
        previous = before_by_path.get(path)
        if previous is None:
            status = "created" if item.get("exists") else "missing"
        elif bool(previous.get("exists")) and not bool(item.get("exists")):
            status = "deleted"
        elif previous.get("mtime") != item.get("mtime") or previous.get("size") != item.get("size"):
            status = "modified"
        else:
            status = "unchanged"
        if status != "unchanged":
            changes.append({"status": status, **item})
    for path, item in before_by_path.items():
        if path not in after_by_path and item.get("exists"):
            changes.append({"status": "deleted", **item, "exists": False})
    return {
        "changed_count": len(changes),
        "changes": changes[:80],
    }


def display_workspace_path(repository: Any, path: Path) -> str:
    workspace = repository.workspace_root_dir()
    try:
        return path.resolve(strict=False).relative_to(workspace).as_posix()
    except ValueError:
        return str(path)


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
