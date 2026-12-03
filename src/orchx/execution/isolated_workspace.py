"""Isolated workspace materialization and guarded sync-back for workers."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import hmac
import json
import os
import secrets
import shutil
import shlex
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from orchx.execution.failure_packet import append_only_json_record, failure_packet_from_result
from orchx.policy.scope_guard import split_strict_artifact_violations, strict_artifact_delete_changes
from orchx.shared.common import (
    as_list,
    config_get,
    load_config,
    resolve_path,
    resolve_workspace_path,
    safe_name,
)

try:  # pragma: no cover - non-Linux fallback is defensive.
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


DEFAULT_EXCLUDES = [
    ".git",
    ".claude",
    ".codex",
    ".ssh",
    ".env",
    ".env.*",
    ".venv",
    ".cache",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    "coverage",
    ".logs",
    ".e2e",
    "*.tar",
    "*.tar.gz",
    "*.tgz",
    "*.zip",
    "*.db",
    "*.db-shm",
    "*.db-wal",
    "*.sqlite",
    "*.sqlite-shm",
    "*.sqlite-wal",
    "*.sqlite3",
    "*.sqlite3-shm",
    "*.sqlite3-wal",
    "state/logs",
    "state/logs/**",
    "state/workspaces",
    "state/workspaces/**",
    "state/provider-homes",
    "state/provider-homes/**",
    "docs/evidence/funcverify-*",
    "docs/evidence/funcverify-*/**",
]

ISOLATED_MODES = {
    "isolated",
    "per-worker",
    "per_worker",
    "worktree",
    "worktrees",
    "per-worker-worktree",
    "per_worker_worktree",
}

MISSING_HASH = "__orchx_missing__"
METADATA_SIGNATURE_FIELD = "metadata_signature"
IMMUTABLE_SYNC_BACK_SCOPES = (
    "state/agent-request-events.jsonl",
    "state/agent-requests",
    "state/agent-requests/**",
    "state/audits",
    "state/audits/**",
    "state/events-archive",
    "state/events-archive/**",
    "state/events.jsonl",
    "state/events.seq",
    "state/evidence",
    "state/evidence/**",
    "state/interventions",
    "state/interventions/**",
    "state/logs",
    "state/logs/**",
    "state/mailbox",
    "state/mailbox/**",
    "state/runs",
    "state/runs/**",
    "state/worker-events.jsonl",
)


@dataclass(frozen=True)
class IsolationSettings:
    enabled: bool
    mode: str
    strategy: str
    root: Path
    keep: str
    excludes: list[str]


@dataclass(frozen=True)
class DependencyMount:
    name: str
    source: Path
    target: str
    required: bool
    source_base: str


@dataclass(frozen=True)
class DependencyMountSettings:
    enabled: bool
    mode: str
    mounts: list[DependencyMount]


@contextmanager
def source_workspace_lock(root: Path):
    """Serialize source workspace snapshot and sync-back phases."""

    lock_dir = root / "state" / "workspaces"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_path = lock_dir / ".source-workspace.lock"
    with lock_path.open("a+", encoding="utf-8") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def metadata_control_dir(root: Path) -> Path:
    return root / "state" / "workspaces" / ".control"


def metadata_signing_key(root: Path) -> bytes:
    """Return the local control-plane key used to detect metadata tampering."""

    path = metadata_control_dir(root) / "metadata-signing.key"
    try:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text:
                return text.encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        text = secrets.token_hex(32)
        path.write_text(text + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return text.encode("utf-8")
    except OSError:
        return b"orchx-metadata-signing-fallback"


def metadata_signature_payload(metadata: dict[str, Any]) -> bytes:
    payload = {key: value for key, value in metadata.items() if key != METADATA_SIGNATURE_FIELD}
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")


def sign_metadata(root: Path, metadata: dict[str, Any]) -> dict[str, Any]:
    signed = dict(metadata)
    signed.pop(METADATA_SIGNATURE_FIELD, None)
    signed[METADATA_SIGNATURE_FIELD] = hmac.new(
        metadata_signing_key(root),
        metadata_signature_payload(signed),
        hashlib.sha256,
    ).hexdigest()
    return signed


def metadata_signature_status(root: Path, metadata: dict[str, Any]) -> dict[str, Any]:
    expected = str(metadata.get(METADATA_SIGNATURE_FIELD) or "").strip()
    if not expected:
        return {"status": "blocked", "reason": "metadata_signature_missing"}
    actual = sign_metadata(root, metadata).get(METADATA_SIGNATURE_FIELD)
    if not hmac.compare_digest(str(actual), expected):
        return {"status": "blocked", "reason": "metadata_signature_invalid"}
    return {"status": "ok"}


def copytree_ignore(source_root: Path, excludes: list[str]):
    """Return a copytree ignore callback that matches paths relative to source_root.

    ``shutil.ignore_patterns`` matches only basenames at every directory depth. That
    is unsafe for OrchX self-workspaces because excluding the runtime ``state/`` at
    the repository root must not exclude Python packages such as
    ``src/orchx/state``.
    """

    source_root = source_root.resolve()

    def _ignore(directory: str, names: list[str]) -> set[str]:
        current = Path(directory).resolve()
        ignored: set[str] = set()
        for name in names:
            candidate = current / name
            try:
                rel = candidate.relative_to(source_root).as_posix()
            except ValueError:
                rel = name
            if rel_excluded(rel, excludes):
                ignored.add(name)
        return ignored

    return _ignore



def isolation_settings(root: Path, config: dict[str, Any]) -> IsolationSettings:
    mode = str(config_get(config, "dispatch.worker_workspace_mode", "shared") or "shared").strip().lower()
    enabled = bool(config_get(config, "dispatch.isolated_workspace_enabled", False))
    if not enabled:
        enabled = bool(config_get(config, "dispatch.isolated_worktree_enabled", False))
    strategy = str(config_get(config, "dispatch.isolated_workspace_strategy", "auto") or "auto").strip().lower()
    workspace_root = resolve_path(root, config_get(config, "dispatch.isolated_workspace_root", "state/workspaces"))
    keep = str(config_get(config, "dispatch.isolated_workspace_keep", "on_failure") or "on_failure").strip().lower()
    excludes = [*DEFAULT_EXCLUDES, *as_list(config_get(config, "dispatch.isolated_workspace_exclude", []))]
    return IsolationSettings(
        enabled=enabled and mode in ISOLATED_MODES,
        mode=mode,
        strategy=strategy,
        root=workspace_root,
        keep=keep,
        excludes=list(dict.fromkeys(excludes)),
    )


def dependency_mount_settings(root: Path, config: dict[str, Any]) -> DependencyMountSettings:
    section = config_get(config, "dispatch.dependency_mounts", {})
    if not isinstance(section, dict):
        return DependencyMountSettings(enabled=False, mode="disabled", mounts=[])
    enabled = bool(section.get("enabled", False))
    mode = str(section.get("mode") or "symlink").strip().lower()
    raw_mounts = section.get("mounts") or []
    if not isinstance(raw_mounts, list):
        raw_mounts = [raw_mounts]
    source_root, source_target, _ = source_paths(root, config)
    mounts: list[DependencyMount] = []
    for index, raw in enumerate(raw_mounts, start=1):
        if not isinstance(raw, dict):
            continue
        source_text = str(raw.get("source") or "").strip()
        target_text = str(raw.get("target") or "").strip()
        if not source_text or not target_text:
            continue
        source_base = str(raw.get("source_base") or "orchx_root").strip().lower()
        source = resolve_dependency_mount_source(root, source_root, source_target, source_text, source_base)
        mounts.append(
            DependencyMount(
                name=str(raw.get("name") or target_text or f"mount-{index}"),
                source=source,
                target=target_text,
                required=bool(raw.get("required", False)),
                source_base=source_base,
            )
        )
    return DependencyMountSettings(enabled=enabled, mode=mode, mounts=mounts)


def resolve_dependency_mount_source(
    root: Path,
    source_root: Path,
    source_target: Path,
    source_text: str,
    source_base: str,
) -> Path:
    path = Path(source_text).expanduser()
    if path.is_absolute():
        return path.resolve()
    if source_base == "workspace_root":
        return (source_root / path).resolve()
    if source_base == "workspace_target":
        return (source_target / path).resolve()
    return (root / path).resolve()


def dependency_mount_target_excludes(settings: DependencyMountSettings) -> list[str]:
    excludes: list[str] = []
    if not settings.enabled:
        return excludes
    for mount in settings.mounts:
        target = clean_dependency_mount_target(mount.target)
        if target:
            excludes.extend([target, f"{target}/**"])
    return excludes


def clean_dependency_mount_target(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/").strip("/")
    if not text:
        return ""
    candidate = Path(text)
    if candidate.is_absolute() or any(part in {"..", ""} for part in candidate.parts):
        raise ValueError(f"invalid dependency mount target: {value}")
    return candidate.as_posix()


def configured_strategy(config: dict[str, Any]) -> str:
    return str(config_get(config, "dispatch.isolated_workspace_strategy", "auto") or "auto").strip().lower()


def source_paths(root: Path, config: dict[str, Any]) -> tuple[Path, Path, str]:
    workspace_root = resolve_path(root, config_get(config, "workspace.root", "."))
    workspace_target = resolve_workspace_path(root, config, "workspace.target")
    try:
        target_relative = workspace_target.relative_to(workspace_root).as_posix()
    except ValueError:
        target_relative = "."
    return workspace_root, workspace_target, target_relative


def task_uses_orchx_root(task_id: str, task: dict[str, Any], config: dict[str, Any] | None = None) -> bool:
    """Return true for OrchX control-plane tasks.

    OrchX tasks must snapshot/sync the OrchX repo root.  Using the active
    profile's business workspace makes sync-back appear successful while
    writing into the wrong target tree.
    """

    del task_id  # identity strings are not authority
    configured = config or {}
    kind = str(
        task.get("target_kind")
        or task.get("workspace_kind")
        or config_get(configured, "workspace.kind", "")
        or ""
    ).strip().lower()
    return kind in {"orchx", "orchestrator", "control-plane", "control_plane"}


def source_paths_for_task(root: Path, config: dict[str, Any], task_id: str, task: dict[str, Any]) -> tuple[Path, Path, str]:
    if task_uses_orchx_root(task_id, task, config):
        resolved_root = root.resolve()
        return resolved_root, resolved_root, "."
    return source_paths(root, config)


def git_root(path: Path) -> Path | None:
    completed = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return None
    text = (completed.stdout or "").strip()
    return Path(text).resolve() if text else None


def choose_strategy(root: Path, config: dict[str, Any]) -> str:
    settings = isolation_settings(root, config)
    strategy = settings.strategy
    if strategy not in {"auto", "git_worktree", "worktree", "copy"}:
        raise ValueError(f"invalid isolated workspace strategy: {strategy}")
    if strategy in {"git_worktree", "worktree"}:
        return "git_worktree"
    if strategy == "copy":
        return "copy"
    _, workspace_target, _ = source_paths(root, config)
    return "git_worktree" if git_root(workspace_target) == workspace_target.resolve() else "copy"


def prepare_workspace(root: Path, task_id: str) -> dict[str, Any]:
    with source_workspace_lock(root):
        return _prepare_workspace_unlocked(root, task_id)


def _prepare_workspace_unlocked(root: Path, task_id: str) -> dict[str, Any]:
    config = load_config(root)
    settings = isolation_settings(root, config)
    if not settings.enabled:
        return {"enabled": False, "reason": "isolated_workspace_disabled"}

    task = load_task(root, task_id)
    source_root, source_target, target_relative = source_paths_for_task(root, config, task_id, task)
    is_orchx_self_task = task_uses_orchx_root(task_id, task, config)
    mount_settings = (
        DependencyMountSettings(enabled=False, mode="disabled", mounts=[])
        if is_orchx_self_task
        else dependency_mount_settings(root, config)
    )
    self_excludes = ["/state", "/state/**"] if is_orchx_self_task else []
    effective_excludes = list(dict.fromkeys([*settings.excludes, *self_excludes, *dependency_mount_target_excludes(mount_settings)]))
    strategy = "copy" if is_orchx_self_task else choose_strategy(root, config)
    task_root = settings.root / safe_name(task_id)
    isolated_root = task_root / "workspace"
    isolated_target = isolated_root if target_relative in {"", "."} else isolated_root / target_relative
    metadata_path = task_root / "metadata.json"

    if task_root.exists():
        remove_registered_worktree(source_target, isolated_target)
        shutil.rmtree(task_root)
    task_root.mkdir(parents=True, exist_ok=True)

    if strategy == "git_worktree":
        materialize_git_worktree(source_target, isolated_target)
        effective_root = isolated_target
        effective_target = isolated_target
    else:
        shutil.copytree(source_root, isolated_root, ignore=copytree_ignore(source_root, effective_excludes))
        effective_root = isolated_root
        effective_target = isolated_target

    dependency_mounts = apply_dependency_mounts(mount_settings, effective_target)
    write_scope = as_list(task.get("write_scope") if task else [])
    forbidden_scope = list(dict.fromkeys([*as_list(task.get("forbidden_scope") if task else []), *as_list(config_get(config, "scope.forbidden_defaults", []))]))
    source_base_hashes = build_base_hashes(source_target, write_scope, effective_excludes)
    isolated_base_hashes = build_base_hashes(effective_target, write_scope, effective_excludes)
    isolated_workspace_base_hashes = build_base_hashes(effective_target, ["**"], effective_excludes)
    metadata = {
        "task_id": task_id,
        "enabled": True,
        "strategy": strategy,
        "source_root": str(source_root),
        "source_target": str(source_target),
        "target_relative": target_relative,
        "source_profile": "orchx" if is_orchx_self_task else "workspace",
        "isolated_root": str(effective_root),
        "isolated_target": str(effective_target),
        "metadata_path": str(metadata_path),
        "write_scope": write_scope,
        "forbidden_scope": forbidden_scope,
        "excludes": effective_excludes,
        "dependency_mounts": dependency_mounts,
        # ``base_hashes`` remains a read-compatibility alias for old tools.
        "base_hashes": source_base_hashes,
        "source_base_hashes": source_base_hashes,
        "isolated_base_hashes": isolated_base_hashes,
        "workspace_base_hashes": isolated_workspace_base_hashes,
        "created_at": now_iso(),
    }
    if task:
        metadata["task_fence"] = task_fence_snapshot(task_id, task)
        metadata["task_fence_capture"] = {"status": "ok", "fence": metadata["task_fence"], "source": "prepare"}
    metadata = write_metadata(root, metadata)
    return metadata


def apply_dependency_mounts(settings: DependencyMountSettings, isolated_target: Path) -> dict[str, Any]:
    if not settings.enabled:
        return {"enabled": False, "mode": "disabled", "mounts": []}
    if settings.mode not in {"symlink", "readonly_symlink", "shared_symlink"}:
        raise ValueError(f"invalid dependency mount mode: {settings.mode}")
    records: list[dict[str, Any]] = []
    for mount in settings.mounts:
        target_rel = clean_dependency_mount_target(mount.target)
        target_path = isolated_target / target_rel
        record: dict[str, Any] = {
            "name": mount.name,
            "source": str(mount.source),
            "target": target_rel,
            "required": mount.required,
            "source_base": mount.source_base,
            "mode": settings.mode,
        }
        if not mount.source.exists():
            record.update({"status": "missing", "reason": "source_missing"})
            records.append(record)
            if mount.required:
                raise RuntimeError(f"required dependency mount source missing: {mount.source}")
            continue
        if target_path.exists() or target_path.is_symlink():
            if target_path.is_symlink() and Path(os.readlink(target_path)) == mount.source:
                record.update({"status": "mounted", "reason": "already_mounted"})
            else:
                record.update({"status": "skipped", "reason": "target_exists"})
            records.append(record)
            if mount.required:
                raise RuntimeError(f"required dependency mount target already exists: {target_path}")
            continue
        target_path.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(mount.source, target_path, target_is_directory=mount.source.is_dir())
        record.update({"status": "mounted", "reason": "", "target_path": str(target_path)})
        records.append(record)
    return {
        "enabled": True,
        "mode": settings.mode,
        "write_protection": "not_enforced_by_symlink",
        "mounts": records,
    }


def materialize_git_worktree(source_target: Path, isolated_target: Path) -> None:
    isolated_target.parent.mkdir(parents=True, exist_ok=True)
    completed = subprocess.run(
        ["git", "-C", str(source_target), "worktree", "add", "--detach", str(isolated_target), "HEAD"],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(f"git worktree add failed: {detail}")


def remove_registered_worktree(source_target: Path, isolated_target: Path) -> None:
    """Remove an exact stale registration before deleting its directory."""

    if git_root(source_target) is None:
        return
    subprocess.run(
        ["git", "-C", str(source_target), "worktree", "remove", "--force", str(isolated_target)],
        text=True,
        capture_output=True,
        check=False,
    )
    subprocess.run(
        ["git", "-C", str(source_target), "worktree", "prune"],
        text=True,
        capture_output=True,
        check=False,
    )


def load_task(root: Path, task_id: str) -> dict[str, Any]:
    path = root / "state" / "tasks.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    task = (payload.get("tasks") or {}).get(task_id) or {}
    return task if isinstance(task, dict) else {}


def normalize_task_status(value: Any) -> str:
    raw = str(value or "draft").strip().lower()
    return {
        "idle": "draft",
        "running": "in_progress",
        "completed": "review",
        "done": "merged",
        "queued": "ready",
        "pending": "ready",
        "waiting": "draft",
    }.get(raw, raw)


def coerce_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def latest_attempt_record(task: dict[str, Any], attempt: int | None) -> dict[str, Any]:
    if attempt is None:
        return {}
    records = task.get("attempts")
    if not isinstance(records, list):
        return {}
    for item in reversed(records):
        if isinstance(item, dict) and coerce_int(item.get("attempt")) == attempt:
            return item
    return {}


def blocking_change_requests(task: dict[str, Any], attempt: int | None) -> list[dict[str, Any]]:
    requests = task.get("change_requests")
    if not isinstance(requests, list):
        return []
    blocked: list[dict[str, Any]] = []
    for item in requests:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "") != "open":
            continue
        request_attempt = coerce_int(item.get("attempt"))
        if request_attempt is None:
            request_attempt = coerce_int(item.get("source_attempt"))
        if attempt is None or request_attempt is None or request_attempt >= attempt:
            blocked.append(item)
    return blocked


def capture_task_fence(root: Path, task_id: str) -> dict[str, Any]:
    """Persist the claim/attempt identity that may later sync back changes."""

    metadata = load_metadata(root, task_id)
    if not metadata.get("enabled"):
        return {"status": "skipped", "reason": metadata.get("reason", "metadata_missing")}
    task = load_task(root, task_id)
    if not task:
        result = {"status": "blocked", "reason": "task_missing", "task_id": task_id}
        update_metadata(root, task_id, result, key="task_fence_capture")
        return result
    fence = task_fence_snapshot(task_id, task)
    metadata["task_fence"] = fence
    metadata["task_fence_capture"] = {"status": "ok", "fence": fence}
    write_metadata(root, metadata)
    return {"status": "ok", "fence": fence}


def task_fence_snapshot(task_id: str, task: dict[str, Any]) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "attempt": coerce_int(task.get("attempt")),
        "claim_id": str(task.get("claim_id") or ""),
        "owner": str(task.get("owner") or ""),
        "claimed_by": str(task.get("claimed_by") or ""),
        "run_id": str(task.get("run_id") or ""),
        "status": normalize_task_status(task.get("status")),
        "verify_status": str(task.get("verify_status") or ""),
        "captured_at": now_iso(),
    }


def validate_task_fence(root: Path, task_id: str) -> dict[str, Any]:
    """Return blocked when a late worker no longer owns the current attempt."""

    metadata = load_metadata(root, task_id)
    if not metadata.get("enabled"):
        return {"status": "skipped", "reason": metadata.get("reason", "metadata_missing")}
    fence = metadata.get("task_fence")
    if not isinstance(fence, dict):
        return {
            "status": "blocked",
            "reason": "task_fence_missing",
            "message": "isolated sync-back requires a captured task fence for the current attempt",
        }
    task = load_task(root, task_id)
    if not task:
        return stale_task_fence_result(fence, {}, "task_missing")

    expected_attempt = coerce_int(fence.get("attempt"))
    current_attempt = coerce_int(task.get("attempt"))
    current_status = normalize_task_status(task.get("status"))
    current_verify = str(task.get("verify_status") or "")
    current_claim_id = str(task.get("claim_id") or "")
    current_owner = str(task.get("owner") or "")
    current_run_id = str(task.get("run_id") or "")
    current_attempt_record = latest_attempt_record(task, expected_attempt)

    if expected_attempt is not None and current_attempt != expected_attempt:
        return stale_task_fence_result(fence, task, "attempt_changed")
    expected_claim_id = str(fence.get("claim_id") or "")
    if expected_claim_id and current_claim_id and current_claim_id != expected_claim_id:
        return stale_task_fence_result(fence, task, "claim_id_changed")
    expected_owner = str(fence.get("owner") or "")
    if expected_owner and current_owner and current_owner != expected_owner:
        return stale_task_fence_result(fence, task, "owner_changed")
    expected_run_id = str(fence.get("run_id") or "")
    if expected_run_id and current_run_id and current_run_id != expected_run_id:
        return stale_task_fence_result(fence, task, "run_id_changed")
    if current_status not in {"claimed", "in_progress", "running", "review"}:
        return stale_task_fence_result(fence, task, "status_not_active_for_sync_back")
    if current_verify in {"fail", "failing", "rejected", "superseded"}:
        return stale_task_fence_result(fence, task, "verify_status_blocks_sync_back")
    if current_attempt_record and str(current_attempt_record.get("status") or "") in {
        "changes_requested",
        "rejected",
        "blocked",
        "superseded",
        "verified",
    }:
        return stale_task_fence_result(fence, task, "attempt_status_closed")
    open_requests = blocking_change_requests(task, expected_attempt)
    if open_requests:
        result = stale_task_fence_result(fence, task, "open_change_request_for_attempt")
        result["open_change_requests"] = open_requests
        return result

    return {
        "status": "ok",
        "fence": fence,
        "current": {
            "attempt": current_attempt,
            "claim_id": current_claim_id,
            "owner": current_owner,
            "run_id": current_run_id,
            "status": current_status,
            "verify_status": current_verify,
        },
    }


def stale_task_fence_result(fence: dict[str, Any], task: dict[str, Any], detail: str) -> dict[str, Any]:
    return {
        "status": "blocked",
        "reason": "stale_task_attempt",
        "detail": detail,
        "message": "isolated worker no longer owns the current task attempt; sync-back is disabled",
        "expected": {
            "attempt": coerce_int(fence.get("attempt")),
            "claim_id": str(fence.get("claim_id") or ""),
            "owner": str(fence.get("owner") or ""),
            "run_id": str(fence.get("run_id") or ""),
            "status": str(fence.get("status") or ""),
            "verify_status": str(fence.get("verify_status") or ""),
        },
        "current": {
            "attempt": coerce_int(task.get("attempt")) if task else None,
            "claim_id": str(task.get("claim_id") or "") if task else "",
            "owner": str(task.get("owner") or "") if task else "",
            "run_id": str(task.get("run_id") or "") if task else "",
            "status": normalize_task_status(task.get("status")) if task else "",
            "verify_status": str(task.get("verify_status") or "") if task else "",
        },
    }


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_metadata(root: Path, metadata: dict[str, Any]) -> dict[str, Any]:
    signed = sign_metadata(root, metadata)
    write_json(Path(str(signed["metadata_path"])), signed)
    return signed


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def path_hash(path: Path) -> str:
    return file_hash(path) if path.exists() and path.is_file() else MISSING_HASH


def build_base_hashes(source_target: Path, write_scope: list[str], excludes: list[str] | None = None) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for rel in expand_scope_files(source_target, write_scope, excludes=excludes):
        path = source_target / rel
        hashes[rel] = path_hash(path)
    return hashes


def expand_scope_files(base: Path, scopes: list[str], excludes: list[str] | None = None) -> list[str]:
    out: set[str] = set()
    base_resolved = base.resolve()
    for raw in scopes:
        text = clean_scope(raw)
        if not text:
            continue
        if rel_excluded(text, excludes or []):
            continue
        candidate = base / text
        if has_glob(text):
            for match in base.glob(text):
                if match.is_file():
                    try:
                        rel = match.resolve().relative_to(base_resolved).as_posix()
                    except ValueError:
                        continue
                    if not rel_excluded(rel, excludes or []):
                        out.add(rel)
            continue
        if candidate.is_file():
            try:
                rel = candidate.resolve().relative_to(base_resolved).as_posix()
            except ValueError:
                continue
            if not rel_excluded(rel, excludes or []):
                out.add(rel)
        elif candidate.is_dir():
            for match in candidate.rglob("*"):
                if match.is_file():
                    try:
                        rel = match.resolve().relative_to(base_resolved).as_posix()
                    except ValueError:
                        continue
                    if not rel_excluded(rel, excludes or []):
                        out.add(rel)
        else:
            if not rel_excluded(text, excludes or []):
                out.add(text)
    return sorted(out)


def clean_scope(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    if not text or text in {"-", "—"} or text.lower() in {"none", "null"}:
        return ""
    if re_match_windows_drive(text) or text.startswith("/"):
        return ""
    text = text.strip("/")
    if not text:
        return ""
    parts = PurePosixPath(text).parts
    if any(part == ".." for part in parts):
        return ""
    return text


def re_match_windows_drive(text: str) -> bool:
    return len(text) >= 2 and text[1] == ":" and text[0].isalpha()


def has_glob(value: str) -> bool:
    return any(char in value for char in "*?[")


def rel_excluded(rel: str, excludes: list[str]) -> bool:
    normalized = rel.strip("/")
    name = Path(normalized).name
    parts = normalized.split("/") if normalized else []
    for raw in excludes:
        text = str(raw or "").strip()
        anchored = text.startswith("/")
        pattern = text.strip("/")
        if not pattern:
            continue
        if anchored:
            if fnmatch.fnmatch(normalized, pattern):
                return True
            if pattern.endswith("/**"):
                prefix = pattern[:-3].rstrip("/")
                if normalized == prefix or normalized.startswith(prefix + "/"):
                    return True
            elif normalized == pattern or normalized.startswith(pattern.rstrip("/") + "/"):
                return True
            continue
        if fnmatch.fnmatch(normalized, pattern) or fnmatch.fnmatch(name, pattern):
            return True
        if "/" not in pattern and pattern in parts:
            return True
        if normalized == pattern or normalized.startswith(pattern.rstrip("/") + "/"):
            return True
    return False


def rel_in_scope(rel: str, scopes: list[str]) -> bool:
    normalized = clean_scope(rel)
    if not normalized:
        return False
    for raw in scopes:
        scope = clean_scope(raw)
        if not scope:
            continue
        if has_glob(scope):
            if fnmatch.fnmatch(normalized, scope):
                return True
            if scope.endswith("/**") and (normalized == scope[:-3] or normalized.startswith(scope[:-3].rstrip("/") + "/")):
                return True
            continue
        if normalized == scope or normalized.startswith(scope.rstrip("/") + "/"):
            return True
    return False


def rel_in_any_scope(rel: str, scopes: list[str]) -> bool:
    return bool(scopes and rel_in_scope(rel, scopes))


def merged_excludes(value: Any) -> list[str]:
    return list(dict.fromkeys([*DEFAULT_EXCLUDES, *as_list(value)]))


def sync_back_authority_context(root: Path, config: dict[str, Any], task_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
    """Recompute sync-back authority from current task/config, not mutable metadata."""

    task = load_task(root, task_id)
    if not task:
        return {"status": "blocked", "reason": "task_missing", "task_id": task_id}
    source_root, source_target, target_relative = source_paths_for_task(root, config, task_id, task)
    is_orchx_self_task = task_uses_orchx_root(task_id, task, config)
    expected_profile = "orchx" if is_orchx_self_task else "workspace"
    settings = isolation_settings(root, config)
    task_root = settings.root / safe_name(task_id)
    isolated_target = Path(str(metadata.get("isolated_target") or ""))
    mismatches: list[dict[str, str]] = []

    def compare_path(field: str, expected: Path) -> None:
        raw = str(metadata.get(field) or "").strip()
        if not raw:
            mismatches.append({"field": field, "expected": str(expected), "actual": ""})
            return
        try:
            actual = Path(raw).resolve()
        except OSError:
            mismatches.append({"field": field, "expected": str(expected), "actual": raw})
            return
        expected_resolved = expected.resolve()
        if actual != expected_resolved:
            mismatches.append({"field": field, "expected": str(expected_resolved), "actual": str(actual)})

    compare_path("source_root", source_root)
    compare_path("source_target", source_target)
    if str(metadata.get("target_relative") or "") != target_relative:
        mismatches.append(
            {
                "field": "target_relative",
                "expected": target_relative,
                "actual": str(metadata.get("target_relative") or ""),
            }
        )
    if str(metadata.get("source_profile") or "") != expected_profile:
        mismatches.append(
            {
                "field": "source_profile",
                "expected": expected_profile,
                "actual": str(metadata.get("source_profile") or ""),
            }
        )
    try:
        isolated_target.resolve().relative_to(task_root.resolve())
    except (OSError, ValueError):
        mismatches.append(
            {
                "field": "isolated_target",
                "expected": f"inside {task_root.resolve()}",
                "actual": str(isolated_target),
            }
        )
    fence = metadata.get("task_fence") if isinstance(metadata.get("task_fence"), dict) else {}
    if fence and str(fence.get("task_id") or "") != task_id:
        mismatches.append({"field": "task_fence.task_id", "expected": task_id, "actual": str(fence.get("task_id") or "")})

    if mismatches:
        return {
            "status": "blocked",
            "reason": "metadata_authority_mismatch",
            "mismatches": mismatches,
            "message": "isolated sync-back metadata does not match current task/config authority",
        }
    return {
        "status": "ok",
        "task": task,
        "source_root": source_root,
        "source_target": source_target,
        "target_relative": target_relative,
        "isolated_target": isolated_target,
        "write_scope": as_list(task.get("write_scope")),
        "forbidden_scope": list(
            dict.fromkeys([*as_list(task.get("forbidden_scope")), *as_list(config_get(config, "scope.forbidden_defaults", []))])
        ),
        "source_profile": expected_profile,
    }


def sync_back(root: Path, task_id: str) -> dict[str, Any]:
    with source_workspace_lock(root):
        return _sync_back_unlocked(root, task_id)


def _sync_back_unlocked(root: Path, task_id: str) -> dict[str, Any]:
    config = load_config(root)
    metadata = load_metadata(root, task_id)
    if not metadata.get("enabled"):
        return finalize_sync_back(root, task_id, {"status": "skipped", "reason": "isolated_workspace_disabled"}, metadata)

    signature_status = metadata_signature_status(root, metadata)
    if signature_status.get("status") == "blocked":
        return finalize_sync_back(
            root,
            task_id,
            signature_status,
            metadata,
            persist_metadata=False,
            collect_manifest=False,
        )

    fence_status = validate_task_fence(root, task_id)
    if fence_status.get("status") == "blocked":
        return finalize_sync_back(root, task_id, fence_status, metadata)

    authority = sync_back_authority_context(root, config, task_id, metadata)
    if authority.get("status") == "blocked":
        return finalize_sync_back(
            root,
            task_id,
            authority,
            metadata,
            persist_metadata=False,
            collect_manifest=False,
        )

    source_target = authority["source_target"]
    isolated_target = authority["isolated_target"]
    write_scope = authority["write_scope"]
    forbidden_scope = authority["forbidden_scope"]
    excludes = merged_excludes(metadata.get("excludes"))
    source_base_hashes = dict(metadata.get("source_base_hashes") or metadata.get("base_hashes") or {})
    isolated_base_hashes = dict(metadata.get("isolated_base_hashes") or metadata.get("base_hashes") or {})
    workspace_base_hashes = dict(metadata.get("workspace_base_hashes") or {})
    if not workspace_base_hashes:
        workspace_base_hashes = build_base_hashes(source_target, ["**"], excludes)
    final_files = expand_scope_files(isolated_target, write_scope, excludes=excludes)
    source_files = expand_scope_files(source_target, write_scope, excludes=excludes)
    candidates = sorted(
        set(source_base_hashes)
        | set(isolated_base_hashes)
        | set(final_files)
        | set(source_files)
    )
    changed: list[dict[str, str]] = []
    conflicts: list[dict[str, str]] = []
    source_mutations: list[dict[str, str]] = []
    isolated_violations = isolated_scope_violations(
        isolated_target,
        workspace_base_hashes,
        write_scope,
        excludes,
    )
    violations: list[str] = []

    for rel in candidates:
        if rel_excluded(rel, excludes):
            continue
        if not rel_in_scope(rel, write_scope):
            continue
        source_base_hash = str(source_base_hashes.get(rel, MISSING_HASH))
        isolated_base_hash = str(isolated_base_hashes.get(rel, MISSING_HASH))
        final_hash = path_hash(isolated_target / rel)
        current_hash = path_hash(source_target / rel)
        if current_hash != source_base_hash:
            source_mutations.append(
                {
                    "path": rel,
                    "base_hash": source_base_hash,
                    "current_hash": current_hash,
                }
            )
        if final_hash == isolated_base_hash:
            continue
        if rel_in_any_scope(rel, forbidden_scope):
            violations.append(rel)
            continue
        if current_hash != source_base_hash:
            conflicts.append({"path": rel, "base_hash": source_base_hash, "current_hash": current_hash})
            continue
        if source_base_hash != isolated_base_hash:
            conflicts.append(
                {
                    "path": rel,
                    "base_hash": source_base_hash,
                    "current_hash": current_hash,
                    "reason": "preexisting_source_diff_not_materialized",
                }
            )
            continue
        changed.append({"path": rel, "action": "delete" if final_hash == MISSING_HASH else "upsert"})

    delete_changes = [item for item in changed if str(item.get("action") or "") == "delete"]
    task = load_task(root, task_id)
    authorized_delete_paths = supervisor_authorized_delete_paths(task)
    strict_delete_changes = strict_artifact_delete_changes(
        [
            item
            for item in delete_changes
            if str(item.get("path") or "") not in authorized_delete_paths
        ]
    )
    if strict_delete_changes:
        result = {
            "status": "blocked",
            "reason": "strict_artifact_delete_guard",
            "verdict": "reject_all",
            "changed": changed,
            "accepted_paths": [],
            "pending_overflow_paths": [],
            "rejected_paths": [item.get("path", "") for item in changed],
            "adjudication_required": True,
            "delete_changes": delete_changes,
            "strict_delete_changes": strict_delete_changes,
            "message": "worker sync-back may not delete evidence, logs, tests, gates, or owner policy artifacts",
        }
        return finalize_sync_back(root, task_id, result, metadata)

    immutable_violations = immutable_sync_back_violations(
        changed,
        authorized_delete_paths=authorized_delete_paths,
    )
    if immutable_violations:
        result = {
            "status": "blocked",
            "reason": "immutable_evidence_path_violation",
            "verdict": "reject_all",
            "immutable_paths": immutable_violations,
            "changed": changed,
            "changed_count": len(changed),
            "accepted_paths": [],
            "pending_overflow_paths": [],
            "rejected_paths": [item.get("path", "") for item in changed],
            "adjudication_required": True,
            "message": "isolated sync-back refuses to mutate append-only evidence, log, and failure packet paths",
            "pre_write_blocked": True,
        }
        return finalize_sync_back(root, task_id, result, metadata)

    if delete_changes and not sync_back_deletes_allowed(root, config, task_id, delete_changes=delete_changes):
        result = {
            "status": "blocked",
            "reason": "sync_back_delete_guard",
            "verdict": "reject_all",
            "changed": changed,
            "accepted_paths": [],
            "pending_overflow_paths": [],
            "rejected_paths": [item.get("path", "") for item in changed],
            "adjudication_required": True,
            "delete_changes": delete_changes,
            "message": (
                "isolated sync-back refuses delete actions unless the task card "
                "or dispatch config explicitly allows delete sync-back"
            ),
        }
        return finalize_sync_back(root, task_id, result, metadata)

    if violations:
        result = {
            "status": "blocked",
            "reason": "forbidden_scope_violation",
            "verdict": "reject_all",
            "violations": violations,
            "accepted_paths": [],
            "pending_overflow_paths": [],
            "rejected_paths": sorted(set(violations + [item.get("path", "") for item in changed])),
            "adjudication_required": True,
        }
        return finalize_sync_back(root, task_id, result, metadata)
    if conflicts:
        result = {
            "status": "blocked",
            "reason": "hash_conflict",
            "verdict": "reject_all",
            "conflicts": conflicts,
            "accepted_paths": [],
            "pending_overflow_paths": [],
            "rejected_paths": [item.get("path", "") for item in changed],
            "adjudication_required": True,
        }
        return finalize_sync_back(root, task_id, result, metadata)
    if source_mutations:
        result = {
            "status": "blocked",
            "reason": "source_workspace_mutation",
            "verdict": "reject_all",
            "mutations": source_mutations,
            "accepted_paths": [],
            "pending_overflow_paths": [],
            "rejected_paths": [item.get("path", "") for item in changed],
            "adjudication_required": True,
            "message": "source workspace changed within task write_scope before isolated sync-back",
        }
        return finalize_sync_back(root, task_id, result, metadata)

    scope_expansion_request: dict[str, Any] | None = None
    if isolated_violations:
        strict_violations, ordinary_violations = split_strict_artifact_violations(isolated_violations)
        if strict_violations:
            scope_expansion_request = strict_artifact_scope_request_block(strict_violations, ordinary_violations)
        else:
            scope_expansion_request = scope_expansion_request_for_violations(
                root,
                task_id,
                isolated_violations,
                forbidden_scope,
                metadata,
            )
        reason = "strict_artifact_scope_violation" if strict_violations else "isolated_write_scope_violation"
        pending_paths = [str(item.get("path") or "").strip() for item in ordinary_violations if str(item.get("path") or "").strip()]
        if strict_violations:
            result = {
                "status": "blocked",
                "reason": reason,
                "verdict": "reject_all",
                "violations": isolated_violations,
                "strict_violations": strict_violations,
                "ordinary_violations": ordinary_violations,
                "changed": changed,
                "changed_count": len(changed),
                "accepted_paths": [],
                "pending_overflow_paths": pending_paths,
                "rejected_paths": sorted(
                    set(
                        [
                            *[str(item.get("path") or "").strip() for item in isolated_violations],
                            *[str(item.get("path") or "").strip() for item in changed],
                        ]
                    )
                ),
                "adjudication_required": True,
                "message": (
                    "strict artifact overflow is a hard block; Supervisor must explicitly override "
                    "or issue a non-retroactive scope decision before closure"
                ),
                "scope_expansion_request": scope_expansion_request,
            }
            return finalize_sync_back(root, task_id, result, metadata)

        apply_changed_files(source_target, isolated_target, changed)
        verified_targets = verify_changed_targets(source_target, isolated_target, changed)
        failed_verification = [item for item in verified_targets if not item.get("verified")]
        if failed_verification:
            result = {
                "status": "blocked",
                "reason": "partial_sync_back_post_write_verification_failed",
                "verdict": "reject_all",
                "changed": changed,
                "changed_count": len(changed),
                "accepted_paths": [],
                "pending_overflow_paths": pending_paths,
                "rejected_paths": [item.get("path", "") for item in changed],
                "adjudication_required": True,
                "post_write_verified": False,
                "verified_target_hashes": verified_targets,
                "source_root": str(metadata.get("source_root") or ""),
                "target_root": str(source_target),
                "source_root_kind": str(metadata.get("source_profile") or "workspace"),
            }
            return finalize_sync_back(root, task_id, result, metadata)
        result = {
            "status": "blocked",
            "reason": reason,
            "verdict": "approve_partial",
            "violations": isolated_violations,
            "strict_violations": strict_violations,
            "ordinary_violations": ordinary_violations,
            "changed": changed,
            "changed_count": len(changed),
            "accepted_paths": [item.get("path", "") for item in changed],
            "pending_overflow_paths": pending_paths,
            "rejected_paths": [],
            "adjudication_required": True,
            "post_write_verified": True,
            "verified_target_hashes": verified_targets,
            "message": (
                "isolated worker changed files outside declared write_scope; "
                "declared-scope changes were synced, overflow paths are pending Supervisor adjudication"
            ),
            "scope_expansion_request": scope_expansion_request,
        }
        return finalize_sync_back(root, task_id, result, metadata)

    apply_changed_files(source_target, isolated_target, changed)

    verified_targets = verify_changed_targets(source_target, isolated_target, changed)
    failed_verification = [item for item in verified_targets if not item.get("verified")]
    if failed_verification:
        result = {
            "status": "blocked",
            "reason": "sync_back_post_write_verification_failed",
            "verdict": "reject_all",
            "changed": changed,
            "changed_count": len(changed),
            "accepted_paths": [],
            "pending_overflow_paths": [],
            "rejected_paths": [item.get("path", "") for item in changed],
            "adjudication_required": True,
            "post_write_verified": False,
            "verified_target_hashes": verified_targets,
            "source_root": str(metadata.get("source_root") or ""),
            "target_root": str(source_target),
            "source_root_kind": str(metadata.get("source_profile") or "workspace"),
        }
        return finalize_sync_back(root, task_id, result, metadata)

    result = {
        "status": "ok",
        "verdict": "approve_full",
        "changed": changed,
        "changed_count": len(changed),
        "accepted_paths": [item.get("path", "") for item in changed],
        "pending_overflow_paths": [],
        "rejected_paths": [],
        "adjudication_required": False,
        "post_write_verified": True,
        "verified_target_hashes": verified_targets,
        "source_root": str(metadata.get("source_root") or ""),
        "source_target": str(source_target),
        "target_root": str(source_target),
        "isolated_target": str(isolated_target),
        "source_root_kind": str(metadata.get("source_profile") or "workspace"),
    }
    return finalize_sync_back(root, task_id, result, metadata)


def sync_back_deletes_allowed(
    root: Path,
    config: dict[str, Any],
    task_id: str,
    *,
    delete_changes: list[dict[str, str]] | None = None,
) -> bool:
    """Return whether this task may propagate deletes from its isolated copy."""

    task = load_task(root, task_id)
    authorized_paths = supervisor_authorized_delete_paths(task)
    if all(str(item.get("path") or "") in authorized_paths for item in delete_changes or []):
        return True
    if delete_changes_allowed_by_active_repair_request(task, delete_changes or []):
        return True
    task_value = task.get("allow_delete_sync_back")
    if task_value is None:
        task_value = task.get("sync_back_allow_delete")
    if task_value is not None:
        return bool(task_value)
    return bool(config_get(config, "dispatch.allow_delete_sync_back", False))


def supervisor_authorized_delete_paths(task: dict[str, Any]) -> set[str]:
    """Return exact delete paths authorized for the current task attempt."""

    try:
        attempt = max(1, int(task.get("attempt") or 1))
    except (TypeError, ValueError):
        attempt = 1
    paths: set[str] = set()
    for item in task.get("delete_authorizations") or []:
        if not isinstance(item, dict):
            continue
        try:
            authorized_attempt = int(item.get("attempt") or 0)
        except (TypeError, ValueError):
            continue
        if authorized_attempt != attempt or str(item.get("decision") or "") != "authorize":
            continue
        for path in item.get("paths") or []:
            rel = str(path or "").strip().replace("\\", "/").lstrip("/")
            if rel:
                paths.add(rel)
    return paths


def delete_changes_allowed_by_active_repair_request(task: dict[str, Any], delete_changes: list[dict[str, str]]) -> bool:
    if not delete_changes:
        return False
    request = active_sync_back_repair_request(task)
    if not request:
        return False
    allowed_paths = as_list(request.get("allowed_paths")) or as_list(task.get("write_scope"))
    if not allowed_paths:
        return False
    return all(rel_in_any_scope(str(item.get("path") or ""), allowed_paths) for item in delete_changes)


def active_sync_back_repair_request(task: dict[str, Any]) -> dict[str, Any]:
    requests = task.get("change_requests")
    if not isinstance(requests, list):
        return {}
    for item in reversed(requests):
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "") in {"open", "gate_failed"}:
            return item
    return {}


def apply_changed_files(source_target: Path, isolated_target: Path, changed: list[dict[str, str]]) -> None:
    for item in changed:
        rel = item["path"]
        source_path = source_target / rel
        isolated_path = isolated_target / rel
        if item["action"] == "delete":
            if source_path.exists() and source_path.is_file():
                source_path.unlink()
        else:
            source_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(isolated_path, source_path)


def immutable_sync_back_violations(
    changed: list[dict[str, str]],
    *,
    authorized_delete_paths: set[str] | None = None,
) -> list[dict[str, str]]:
    violations: list[dict[str, str]] = []
    authorized = authorized_delete_paths or set()
    for item in changed:
        rel = str(item.get("path") or "").strip()
        if not rel:
            continue
        if str(item.get("action") or "") == "delete" and rel in authorized:
            continue
        if rel_in_scope(rel, list(IMMUTABLE_SYNC_BACK_SCOPES)):
            violations.append({"path": rel, "action": str(item.get("action") or "")})
    return violations


def strict_artifact_scope_request_block(
    strict_violations: list[dict[str, str]],
    ordinary_violations: list[dict[str, str]],
) -> dict[str, Any]:
    changed_paths = [
        str(item.get("path") or "").strip()
        for item in [*strict_violations, *ordinary_violations]
        if str(item.get("path") or "").strip()
    ]
    return {
        "status": "not_created",
        "reason": "strict_artifact_requires_supervisor_override",
        "details": {
            "source": "isolated_sync_back",
            "reason": "strict_artifact_scope_violation",
            "changed_paths": list(dict.fromkeys(changed_paths)),
            "strict_paths": [
                str(item.get("path") or "").strip()
                for item in strict_violations
                if str(item.get("path") or "").strip()
            ],
            "ordinary_paths": [
                str(item.get("path") or "").strip()
                for item in ordinary_violations
                if str(item.get("path") or "").strip()
            ],
            "strict_artifact_blocked": True,
            "requires_supervisor_override": True,
            "non_retroactive": True,
            "allowed_change_classes": [],
        },
    }


def verify_changed_targets(source_target: Path, isolated_target: Path, changed: list[dict[str, str]]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for item in changed:
        rel = str(item.get("path") or "").strip()
        action = str(item.get("action") or "")
        if not rel:
            continue
        source_path = source_target / rel
        isolated_path = isolated_target / rel
        isolated_hash = path_hash(isolated_path)
        target_hash = path_hash(source_path)
        if action == "delete":
            verified = target_hash == MISSING_HASH
        else:
            verified = target_hash != MISSING_HASH and target_hash == isolated_hash
        records.append(
            {
                "path": rel,
                "action": action,
                "isolated_hash": isolated_hash,
                "target_hash": target_hash,
                "verified": verified,
            }
        )
    return records


def isolated_scope_violations(
    isolated_target: Path,
    workspace_base_hashes: dict[str, str],
    write_scope: list[str],
    excludes: list[str],
) -> list[dict[str, str]]:
    final_files = expand_scope_files(isolated_target, ["**"], excludes=excludes)
    candidates = sorted(set(workspace_base_hashes) | set(final_files))
    violations: list[dict[str, str]] = []
    for rel in candidates:
        if rel_excluded(rel, excludes):
            continue
        if rel_in_scope(rel, write_scope):
            continue
        base_hash = str(workspace_base_hashes.get(rel, MISSING_HASH))
        final_hash = path_hash(isolated_target / rel)
        if final_hash == base_hash:
            continue
        action = "delete" if final_hash == MISSING_HASH else "create" if base_hash == MISSING_HASH else "modify"
        violations.append(
            {
                "path": rel,
                "action": action,
                "base_hash": base_hash,
                "final_hash": final_hash,
            }
        )
    return violations


def scope_expansion_request_for_violations(
    root: Path,
    task_id: str,
    violations: list[dict[str, str]],
    forbidden_scope: list[str],
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Create an actionable pending scope request for out-of-scope changes."""

    changed_paths = [str(item.get("path") or "").strip() for item in violations if str(item.get("path") or "").strip()]
    recommended_paths = list(dict.fromkeys(changed_paths))
    forbidden_hits = [path for path in recommended_paths if rel_in_any_scope(path, forbidden_scope)]
    details = {
        "source": "isolated_sync_back",
        "reason": "isolated_write_scope_violation",
        "request_timing": "post_facto_detected",
        "changed_paths": changed_paths,
        "recommended_paths": recommended_paths,
        "forbidden_hits": forbidden_hits,
        "violations": violations,
        "non_retroactive": True,
        "allowed_change_classes": ["source"],
    }
    if not recommended_paths:
        return {"status": "not_created", "reason": "no_recommended_paths", "details": details}
    if forbidden_hits:
        return {"status": "not_created", "reason": "forbidden_scope_conflict", "details": details}

    fence = metadata.get("task_fence") if isinstance(metadata.get("task_fence"), dict) else {}
    requested_by = str(fence.get("owner") or fence.get("claimed_by") or f"worker-{task_id}")
    try:
        from orchx.state import StateRepository  # local import avoids module cycle at CLI startup

        updated = StateRepository(root).request_scope_expansion(
            task_id,
            paths=recommended_paths,
            reason="isolated sync-back blocked by out-of-scope changed files; approve to retry guarded sync-back",
            requested_by=requested_by,
            details=details,
        )
    except Exception as exc:  # noqa: BLE001 - sync-back receipt should preserve the failure
        return {
            "status": "error",
            "reason": f"{exc.__class__.__name__}: {exc}",
            "details": details,
        }
    request = updated.get("scope_expansion_request") if isinstance(updated, dict) else {}
    return {
        "status": str(request.get("status") or "pending"),
        "id": str(request.get("id") or ""),
        "paths": as_list(request.get("paths")),
        "details": request.get("details") if isinstance(request.get("details"), dict) else details,
    }


def source_status(root: Path, task_id: str) -> dict[str, Any]:
    metadata = load_metadata(root, task_id)
    if not metadata.get("enabled"):
        return {"status": "skipped", "reason": "isolated_workspace_disabled"}

    signature_status = metadata_signature_status(root, metadata)
    if signature_status.get("status") == "blocked":
        return signature_status
    config = load_config(root)
    authority = sync_back_authority_context(root, config, task_id, metadata)
    if authority.get("status") == "blocked":
        return authority

    source_target = authority["source_target"]
    write_scope = authority["write_scope"]
    excludes = merged_excludes(metadata.get("excludes"))
    base_hashes = dict(metadata.get("source_base_hashes") or metadata.get("base_hashes") or {})
    source_files = expand_scope_files(source_target, write_scope, excludes=excludes)
    candidates = sorted(set(base_hashes) | set(source_files))
    mutations: list[dict[str, str]] = []

    for rel in candidates:
        if rel_excluded(rel, excludes):
            continue
        if not rel_in_scope(rel, write_scope):
            continue
        base_hash = str(base_hashes.get(rel, MISSING_HASH))
        current_hash = path_hash(source_target / rel)
        if current_hash != base_hash:
            mutations.append({"path": rel, "base_hash": base_hash, "current_hash": current_hash})

    if mutations:
        return {
            "status": "blocked",
            "reason": "source_workspace_mutation",
            "mutations": mutations,
            "message": "source workspace changed within task write_scope while isolated worker was active",
        }
    return {"status": "ok", "mutation_count": 0}


def load_metadata(root: Path, task_id: str) -> dict[str, Any]:
    settings = isolation_settings(root, load_config(root))
    path = settings.root / safe_name(task_id) / "metadata.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"enabled": False, "reason": "metadata_missing", "metadata_path": str(path)}
    return payload if isinstance(payload, dict) else {"enabled": False, "reason": "metadata_invalid"}


def update_metadata(root: Path, task_id: str, result: dict[str, Any], *, key: str = "sync_back") -> None:
    metadata = load_metadata(root, task_id)
    if not metadata.get("metadata_path"):
        return
    metadata[key] = result
    metadata[f"{key}_at"] = now_iso()
    write_metadata(root, metadata)


def finalize_sync_back(
    root: Path,
    task_id: str,
    result: dict[str, Any],
    metadata: dict[str, Any] | None = None,
    *,
    persist_metadata: bool = True,
    collect_manifest: bool = True,
) -> dict[str, Any]:
    """Persist sync-back state, receipt, and runtime artifacts before cleanup."""

    final = transfer_receipt_result(result)
    if persist_metadata:
        update_metadata(root, task_id, final)
    if metadata is None:
        metadata = load_metadata(root, task_id)
    if collect_manifest and metadata.get("enabled"):
        try:
            from orchx.execution.run_capsule import persist_runtime_artifacts  # local import avoids module cycle

            final["artifact_manifest"] = persist_runtime_artifacts(root, task_id, metadata)
        except Exception as exc:  # noqa: BLE001 - sync-back result must still be recorded
            final["artifact_manifest"] = {"status": "error", "error": f"{exc.__class__.__name__}: {exc}"}
    maybe_attach_failure_packet(root, task_id, final, metadata)
    write_sync_back_receipt(root, task_id, final)
    return final


def transfer_receipt_result(result: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy sync wording into byte-transfer-only semantics."""

    final = dict(result)
    legacy_verdict = str(final.pop("verdict", "") or "")
    legacy_verified = final.pop("post_write_verified", None)
    status = str(final.get("status") or "").strip().lower()
    accepted = [str(item) for item in final.get("accepted_paths") or [] if str(item)]
    if status == "skipped":
        transfer_status = "none"
    elif status == "ok":
        transfer_status = "full"
    elif accepted or legacy_verdict == "approve_partial":
        transfer_status = "partial"
    else:
        transfer_status = "blocked"
    final["transfer_status"] = transfer_status
    final["target_hash_verified"] = bool(legacy_verified) if legacy_verified is not None else bool(
        status in {"ok", "skipped"} and not final.get("reason")
    )
    final["changed_paths"] = [
        str(item.get("path") or "")
        for item in final.get("changed") or []
        if isinstance(item, dict) and str(item.get("path") or "")
    ]
    return final


def maybe_attach_failure_packet(root: Path, task_id: str, result: dict[str, Any], metadata: dict[str, Any]) -> None:
    status = str(result.get("status") or "").strip().lower()
    reason = str(result.get("reason") or result.get("blocked_reason") or "").strip()
    if status in {"ok", "skipped"}:
        return
    if status == "partial_ok" and not reason:
        reason = "partial_sync_back"
    if not reason:
        reason = status or "unknown_failure"
    fence = metadata.get("task_fence") if isinstance(metadata.get("task_fence"), dict) else {}
    attempt = coerce_int(fence.get("attempt")) or coerce_int((load_task(root, task_id) or {}).get("attempt")) or 1
    details = {
        "status": status,
        "reason": reason,
        "changed_paths": [item.get("path") for item in result.get("changed") or [] if isinstance(item, dict)],
        "overflow_paths": result.get("overflow_paths")
        or [item.get("path") for item in result.get("violations") or [] if isinstance(item, dict)],
        "scope_expansion_request": result.get("scope_expansion_request"),
        "target_hash_verified": result.get("target_hash_verified"),
        "verified_target_hashes": result.get("verified_target_hashes"),
    }
    evidence_refs: list[Any] = []
    if result.get("artifact_manifest"):
        evidence_refs.append({"type": "artifact_manifest", "value": result.get("artifact_manifest")})
    if result.get("scope_expansion_request"):
        evidence_refs.append({"type": "scope_expansion_request", "value": result.get("scope_expansion_request")})
    packet = failure_packet_from_result(
        root,
        task_id,
        status=status,
        reason=reason,
        attempt=attempt,
        run_id=str(fence.get("run_id") or ""),
        claim_id=str(fence.get("claim_id") or ""),
        evidence_refs=evidence_refs,
        details=details,
    )
    result["failure_packet"] = packet


def write_sync_back_receipt(root: Path, task_id: str, result: dict[str, Any]) -> None:
    """Write an immutable-ish sync-back receipt outside the isolated workspace."""

    try:
        from orchx.execution.run_capsule import run_root  # local import avoids module cycle

        task = load_task(root, task_id)
        metadata = load_metadata(root, task_id)
        fence = metadata.get("task_fence") if isinstance(metadata.get("task_fence"), dict) else {}
        attempt = coerce_int(fence.get("attempt")) or coerce_int(task.get("attempt")) or 1
        payload = dict(result)
        payload["task_id"] = task_id
        payload["attempt"] = attempt
        payload["claim_id"] = str(fence.get("claim_id") or task.get("claim_id") or "")
        payload["run_id"] = str(fence.get("run_id") or task.get("run_id") or "")
        payload["current_attempt_at_write"] = coerce_int(task.get("attempt")) or 1
        payload["current_claim_id_at_write"] = str(task.get("claim_id") or "")
        payload["recorded_at"] = now_iso()
        run_dir = run_root(root, task_id, attempt)
        record = append_only_json_record(run_dir / "sync-back-receipts", "sync_back_receipt", payload)
        latest_path = run_dir / "sync_back_receipt.json"
        latest = {**record, "latest_view_path": str(latest_path)}
        write_json(latest_path, latest)
    except Exception:
        return


def cleanup_workspace(root: Path, task_id: str, *, outcome: str) -> dict[str, Any]:
    config = load_config(root)
    settings = isolation_settings(root, config)
    metadata = load_metadata(root, task_id)
    if not metadata.get("enabled"):
        return {"status": "skipped", "reason": metadata.get("reason", "metadata_missing")}
    keep = settings.keep
    should_keep = keep == "always" or outcome == "partial" or (keep == "on_failure" and outcome != "success")
    task_root = settings.root / safe_name(task_id)
    if should_keep:
        return {"status": "kept", "path": str(task_root), "keep": keep, "outcome": outcome}
    strategy = str(metadata.get("strategy") or "")
    isolated_target = Path(str(metadata.get("isolated_target") or task_root / "workspace"))
    if strategy == "git_worktree":
        source_target = Path(str(metadata.get("source_target") or "."))
        remove_registered_worktree(source_target, isolated_target)
    shutil.rmtree(task_root, ignore_errors=True)
    return {"status": "removed", "path": str(task_root), "keep": keep, "outcome": outcome}


def shell_exports(payload: dict[str, Any]) -> str:
    if not payload.get("enabled"):
        return ""
    dependency_mounts = payload.get("dependency_mounts") if isinstance(payload.get("dependency_mounts"), dict) else {}
    mounted_count = sum(
        1
        for item in dependency_mounts.get("mounts", [])
        if isinstance(item, dict) and item.get("status") == "mounted"
    )
    values = {
        "ORCHX_ISOLATED_WORKSPACE_ENABLED": "1",
        "ORCHX_ISOLATED_WORKSPACE_STRATEGY": str(payload.get("strategy") or ""),
        "ORCHX_ISOLATED_WORKSPACE_METADATA": str(payload.get("metadata_path") or ""),
        "ORCHX_EFFECTIVE_WORKSPACE_ROOT": str(payload.get("isolated_root") or ""),
        "ORCHX_EFFECTIVE_WORKSPACE_TARGET": str(payload.get("isolated_target") or ""),
        "ORCHX_ASSIGNED_WORKTREE_ROOT": str(payload.get("isolated_root") or ""),
        "ORCHX_SOURCE_WORKSPACE_TARGET": str(payload.get("source_target") or ""),
        "ORCHX_DEPENDENCY_MOUNT_MODE": str(dependency_mounts.get("mode") or ""),
        "ORCHX_DEPENDENCY_MOUNT_COUNT": str(mounted_count) if dependency_mounts.get("enabled") else "",
    }
    return "\n".join(f"export {key}={shlex.quote(value)}" for key, value in values.items() if value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage OrchX isolated worker workspaces.")
    parser.add_argument("--root", default=".", help="OrchX root directory.")
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare")
    prepare.add_argument("--task-id", required=True)
    prepare.add_argument("--shell", action="store_true")

    sync = sub.add_parser("sync-back")
    sync.add_argument("--task-id", required=True)

    capture_fence = sub.add_parser("capture-fence")
    capture_fence.add_argument("--task-id", required=True)

    validate_fence = sub.add_parser("validate-fence")
    validate_fence.add_argument("--task-id", required=True)

    source = sub.add_parser("source-status")
    source.add_argument("--task-id", required=True)

    cleanup = sub.add_parser("cleanup")
    cleanup.add_argument("--task-id", required=True)
    cleanup.add_argument("--outcome", choices=["success", "failure"], default="success")

    args = parser.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    try:
        if args.command == "prepare":
            result = prepare_workspace(root, args.task_id)
            print(shell_exports(result) if args.shell else json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "sync-back":
            result = sync_back(root, args.task_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "capture-fence":
            result = capture_task_fence(root, args.task_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "validate-fence":
            result = validate_task_fence(root, args.task_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result.get("status") == "blocked":
                return 2
        elif args.command == "source-status":
            result = source_status(root, args.task_id)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            if result.get("status") == "blocked":
                return 2
        elif args.command == "cleanup":
            result = cleanup_workspace(root, args.task_id, outcome=args.outcome)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:  # pragma: no cover - shell launcher safety net
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
