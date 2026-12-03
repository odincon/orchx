"""Project-neutral dispatch parallelism safety helpers."""

from __future__ import annotations

from typing import Any

from orchx.shared.common import config_get


ISOLATED_WORKSPACE_MODES = {
    "isolated",
    "per-worker",
    "per_worker",
    "worktree",
    "worktrees",
    "per-worker-worktree",
    "per_worker_worktree",
}


def worker_workspace_mode(config: dict[str, Any]) -> str:
    return str(config_get(config, "dispatch.worker_workspace_mode", "shared") or "shared").strip().lower()


def isolated_worktree_parallel_enabled(config: dict[str, Any]) -> bool:
    """Return true only when the real per-worker workspace runtime is enabled."""

    mode = worker_workspace_mode(config)
    if mode not in ISOLATED_WORKSPACE_MODES:
        return False
    return bool(config_get(config, "dispatch.isolated_worktree_enabled", False))


def isolated_workspace_parallel_enabled(config: dict[str, Any]) -> bool:
    """Return true when isolated worker workspace materialization is enabled."""

    mode = worker_workspace_mode(config)
    if mode not in ISOLATED_WORKSPACE_MODES:
        return False
    if bool(config_get(config, "dispatch.isolated_workspace_enabled", False)):
        return True
    return isolated_worktree_parallel_enabled(config)


def shared_worktree_parallel_allowed(config: dict[str, Any]) -> bool:
    """Return true when parallel worker writes are explicitly isolated or trusted."""

    if isolated_workspace_parallel_enabled(config):
        return True
    return bool(config_get(config, "dispatch.allow_shared_worktree_parallel", False))


def effective_worker_parallel(config: dict[str, Any], requested_parallel: int) -> int:
    requested = max(1, int(requested_parallel or 1))
    if requested <= 1 or shared_worktree_parallel_allowed(config):
        return requested
    return 1


def parallel_safety_record(config: dict[str, Any], requested_parallel: int) -> dict[str, Any]:
    requested = max(1, int(requested_parallel or 1))
    effective = effective_worker_parallel(config, requested)
    mode = worker_workspace_mode(config)
    reason = ""
    if effective != requested:
        reason = "isolated_workspace_runtime_not_enabled" if mode in ISOLATED_WORKSPACE_MODES else "shared_worktree_parallel_disabled"
    strategy = str(config_get(config, "dispatch.isolated_workspace_strategy", "auto") or "auto")
    mount_section = config_get(config, "dispatch.dependency_mounts", {})
    dependency_mounts_enabled = bool(mount_section.get("enabled", False)) if isinstance(mount_section, dict) else False
    dependency_mount_mode = str(mount_section.get("mode") or "") if isinstance(mount_section, dict) else ""
    return {
        "requested_parallel": requested,
        "effective_parallel": effective,
        "worker_workspace_mode": mode,
        "isolated_workspace_enabled": isolated_workspace_parallel_enabled(config),
        "isolated_workspace_strategy": strategy,
        "dependency_mounts_enabled": dependency_mounts_enabled,
        "dependency_mount_mode": dependency_mount_mode,
        "shared_worktree_parallel_allowed": shared_worktree_parallel_allowed(config),
        "isolated_worktree_parallel_enabled": isolated_worktree_parallel_enabled(config),
        "reason": reason,
    }
