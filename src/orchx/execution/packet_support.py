"""Support helpers for packet assembly, shadow indexes, and audit logs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchx.shared.common import as_list, config_get, resolve_path, resolve_workspace_path, safe_name, tail_lines
from orchx.knowledge.shadow import DEFAULT_SKIP_DIRS, build_shadow_index, load_shadow_index, write_shadow_index


def shadow_skip_dirs(config: dict[str, Any], extra: list[str]) -> list[str]:
    configured = config_get(config, "shadow.skip_dirs", [])
    values = set(DEFAULT_SKIP_DIRS)
    if isinstance(configured, list):
        values.update(str(item) for item in configured)
    values.update(str(item) for item in extra)
    return sorted(item for item in values if item.strip())

def load_or_refresh_shadow_index(
    root: Path,
    config: dict[str, Any],
    override: str | None = None,
) -> dict[str, Any]:
    """Load the shadow index, refreshing the default snapshot before use.

    OrchX treats the shadow index as derived context. For default indexes, build
    a fresh snapshot at command time so workers do not receive stale dependency
    context after files are added or changed. A caller-provided override remains
    an explicit immutable snapshot and is only loaded.
    """

    index_path = resolve_shadow_index_path(root, config, override)
    if override:
        return load_shadow_index(index_path)
    if not shadow_auto_refresh_enabled(config):
        return load_shadow_index(index_path)

    workspace = resolve_workspace_path(root, config, "workspace.target")
    index = build_shadow_index(
        workspace,
        skip_dirs=shadow_skip_dirs(config, []),
        max_file_bytes=int(config_get(config, "shadow.max_file_bytes", 120_000)),
        max_files=int(config_get(config, "shadow.max_files", 50_000)),
    )
    write_shadow_index(index, index_path)
    return index

def shadow_auto_refresh_enabled(config: dict[str, Any]) -> bool:
    value = config_get(config, "shadow.auto_refresh", True)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return bool(value)

def resolve_shadow_index_path(root: Path, config: dict[str, Any], override: str | None = None) -> Path:
    if override:
        return resolve_path(root, override)
    shadow_root = resolve_path(root, config_get(config, "shadow.root", "state/shadow"))
    index_name = str(config_get(config, "shadow.index_file", "index.json") or "index.json")
    index_path = Path(index_name).expanduser()
    if index_path.is_absolute():
        return index_path
    return (shadow_root / index_path).resolve()

def resolve_audit_workspace(packet: dict[str, Any]) -> Path | None:
    index_path = str(packet.get("shadow", {}).get("index_path") or "")
    if not index_path:
        return None
    try:
        index = load_shadow_index(Path(index_path))
    except RuntimeError:
        return None
    workspace = str(index.get("workspace") or "").strip()
    return Path(workspace).expanduser().resolve() if workspace else None

def collect_audit_logs(root: Path, config: dict[str, Any], task: dict[str, Any], lines: int) -> list[dict[str, Any]]:
    log_dir = resolve_path(root, config_get(config, "logging.dir", "state/logs"))
    if not log_dir.exists():
        return []

    task_id = str(task.get("id") or task.get("task_id") or task.get("module") or "")
    owner = str(task.get("owner") or task.get("worker") or "")
    names = {task_id, owner, safe_name(task_id), safe_name(owner)}
    names.update(f"worker-{item}" for item in list(names) if item)
    names.update(f"remote-{item}" for item in list(names) if item)
    names.update(f"verifier-{item}" for item in list(names) if item)
    names = {item for item in names if item}

    records: list[dict[str, Any]] = []
    for path in sorted(log_dir.glob("*.log")):
        if path.stem not in names and path.name not in {f"{item}.log" for item in names}:
            continue
        records.append({"name": path.name, "path": str(path), "tail": tail_lines(path, lines)})
    return records

def sprint_modules(config: dict[str, Any], sprint: str) -> list[str]:
    value = config_get(config, f"sprint_modules.sprint_{sprint}", [])
    return [str(item) for item in value] if isinstance(value, list) else []
