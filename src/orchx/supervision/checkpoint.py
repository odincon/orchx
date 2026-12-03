"""Verified-task git checkpoint planning for OrchX workspaces."""

from __future__ import annotations

import fnmatch
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import resolve_workspace_path
from orchx.config.workspace_map import discover_git_roots, git_status_counts, run_git


DONE_STATUSES = {"verified", "merged"}
DONE_VERIFY_STATUSES = {"verified", "pass"}


@dataclass(frozen=True, slots=True)
class CheckpointCommitResult:
    """Result for one repository checkpoint commit."""

    repo: str
    status: str
    message: str
    files: tuple[str, ...]
    commit: str = ""
    stdout: str = ""
    stderr: str = ""


def build_checkpoint_plan(
    root: Path,
    config: dict[str, Any],
    tasks: Mapping[str, dict[str, Any]],
    *,
    task_ids: Sequence[str] = (),
    repo_filter: str = "",
) -> dict[str, Any]:
    """Build a read-only plan for checkpointing verified task changes."""

    workspace = resolve_workspace_path(root, config, "workspace.target")
    selected_tasks = select_checkpoint_tasks(tasks, task_ids=task_ids)
    scope_index = build_scope_index(selected_tasks)
    active_scope_index = build_scope_index(select_active_tasks(tasks))
    repositories = []
    for repo in discover_git_roots(workspace):
        repo_rel = workspace_relative(repo, workspace)
        if repo_filter and repo_filter not in {repo_rel, str(repo)}:
            continue
        repositories.append(
            checkpoint_repo_plan(
                repo,
                workspace=workspace,
                repo_relative=repo_rel,
                scope_index=scope_index,
                active_scope_index=active_scope_index,
            )
        )

    covered = sum(len(repo.get("covered", [])) for repo in repositories)
    uncovered = sum(len(repo.get("uncovered", [])) for repo in repositories)
    active_blocked = sum(len(repo.get("active_blocked", [])) for repo in repositories)
    changed = sum(int(repo.get("changed_count") or 0) for repo in repositories)
    return {
        "workspace": str(workspace),
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "task_selection": {
            "mode": "explicit" if task_ids else "verified",
            "task_ids": [task["id"] for task in selected_tasks],
            "task_count": len(selected_tasks),
        },
        "repositories": repositories,
        "summary": {
            "repositories": len(repositories),
            "dirty_repositories": sum(1 for repo in repositories if repo.get("dirty")),
            "changed_files": changed,
            "covered_files": covered,
            "uncovered_files": uncovered,
            "active_blocked_files": active_blocked,
            "checkpoint_ready": covered > 0 and uncovered == 0 and active_blocked == 0,
        },
    }


def commit_checkpoint_plan(
    plan: dict[str, Any],
    *,
    message: str,
    dry_run: bool = True,
) -> list[CheckpointCommitResult]:
    """Commit covered files per repository, refusing ambiguous staged state."""

    results: list[CheckpointCommitResult] = []
    for repo in plan.get("repositories", []):
        covered_paths = tuple(item["repo_path"] for item in repo.get("covered", []))
        if not covered_paths:
            continue
        repo_root = Path(str(repo.get("root") or "")).expanduser().resolve()
        staged = staged_paths(repo_root)
        if staged:
            results.append(
                CheckpointCommitResult(
                    repo=str(repo_root),
                    status="blocked",
                    message="repository already has staged changes; checkpoint will not guess ownership",
                    files=covered_paths,
                    stderr="\n".join(staged),
                )
            )
            continue
        if dry_run:
            results.append(
                CheckpointCommitResult(
                    repo=str(repo_root),
                    status="dry_run",
                    message=message,
                    files=covered_paths,
                )
            )
            continue
        results.append(commit_repo_paths(repo_root, covered_paths, message=message))
    return results


def select_checkpoint_tasks(
    tasks: Mapping[str, dict[str, Any]],
    *,
    task_ids: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """Select explicit tasks or all verified tasks with evidence."""

    if task_ids:
        selected = []
        for task_id in task_ids:
            try:
                task = tasks[task_id]
            except KeyError as exc:
                raise ValueError(f"unknown task id: {task_id}") from exc
            selected.append(task_with_id(task_id, task))
        return selected

    selected = []
    for task_id, task in tasks.items():
        status = str(task.get("status") or "")
        verify = str(task.get("verify_status") or "")
        evidence = task.get("evidence") or []
        if status in DONE_STATUSES and verify in DONE_VERIFY_STATUSES and evidence:
            selected.append(task_with_id(task_id, task))
    return selected


def select_active_tasks(tasks: Mapping[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Select unfinished tasks that may currently own dirty files."""

    selected = []
    for task_id, task in tasks.items():
        status = str(task.get("status") or "")
        verify = str(task.get("verify_status") or "")
        evidence = task.get("evidence") or []
        if status in DONE_STATUSES and verify in DONE_VERIFY_STATUSES:
            continue
        if status == "superseded":
            continue
        if status in {"draft", "ready", "pending"} and verify != "changes_requested" and not evidence:
            continue
        selected.append(task_with_id(task_id, task))
    return selected


def task_with_id(task_id: str, task: Mapping[str, Any]) -> dict[str, Any]:
    value = dict(task)
    value["id"] = str(value.get("id") or task_id)
    return value


def build_scope_index(tasks: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    scopes: list[dict[str, str]] = []
    for task in tasks:
        task_id = str(task.get("id") or "")
        for scope in as_string_list(task.get("write_scope")):
            normalized = normalize_path(scope)
            if normalized:
                scopes.append({"task_id": task_id, "scope": normalized})
    return scopes


def checkpoint_repo_plan(
    repo: Path,
    *,
    workspace: Path,
    repo_relative: str,
    scope_index: list[dict[str, str]],
    active_scope_index: list[dict[str, str]],
) -> dict[str, Any]:
    # Git's default porcelain output collapses an untracked directory to one
    # synthetic entry.  Checkpoint ownership is file-granular, so force the
    # complete list before mapping paths to task scopes.
    status = run_git(repo, "status", "--short", "--untracked-files=all")
    lines = [line for line in str(status.get("stdout") or "").splitlines() if line.strip()]
    entries = []
    for line in lines:
        entry = git_status_entry(line)
        workspace_path = join_workspace_path(repo_relative, entry["repo_path"])
        matching_tasks = matching_scope_tasks(workspace_path, scope_index)
        active_task_ids = matching_scope_tasks(workspace_path, active_scope_index)
        entries.append(
            {
                **entry,
                "workspace_path": workspace_path,
                "covered": bool(matching_tasks) and not active_task_ids,
                "active_blocked": bool(active_task_ids),
                "task_ids": matching_tasks,
                "active_task_ids": active_task_ids,
            }
        )

    covered = [entry for entry in entries if entry["covered"]]
    active_blocked = [entry for entry in entries if entry["active_blocked"]]
    uncovered = [entry for entry in entries if not entry["covered"] and not entry["active_blocked"]]
    return {
        "root": str(repo),
        "relative_path": repo_relative,
        "dirty": bool(entries),
        "changed_count": len(entries),
        "counts": git_status_counts(lines),
        "covered": covered,
        "active_blocked": active_blocked,
        "uncovered": uncovered,
        "checkpoint_ready": bool(covered) and not uncovered and not active_blocked,
    }


def git_status_entry(line: str) -> dict[str, str]:
    status = line[:2]
    path_text = line[3:].strip() if len(line) > 3 else ""
    if " -> " in path_text:
        path_text = path_text.rsplit(" -> ", 1)[-1]
    return {
        "status": status.strip() or status,
        "repo_path": normalize_path(path_text),
    }


def matching_scope_tasks(path: str, scope_index: list[dict[str, str]]) -> list[str]:
    return [
        item["task_id"]
        for item in scope_index
        if scope_matches(path, item["scope"])
    ]


def scope_matches(path: str, scope: str) -> bool:
    normalized_path = normalize_path(path)
    normalized_scope = normalize_path(scope)
    if not normalized_path or not normalized_scope:
        return False
    if normalized_path == normalized_scope:
        return True
    if normalized_scope.endswith("/**"):
        prefix = normalized_scope[:-3].rstrip("/")
        return normalized_path == prefix or normalized_path.startswith(f"{prefix}/")
    if any(token in normalized_scope for token in "*?["):
        return fnmatch.fnmatch(normalized_path, normalized_scope)
    return normalized_path.startswith(f"{normalized_scope.rstrip('/')}/")


def commit_repo_paths(
    repo: Path,
    paths: Sequence[str],
    *,
    message: str,
) -> CheckpointCommitResult:
    add = run_git(repo, "add", "--", *paths)
    if add.get("exit_code") != 0:
        return CheckpointCommitResult(
            repo=str(repo),
            status="failed",
            message=message,
            files=tuple(paths),
            stdout=str(add.get("stdout") or ""),
            stderr=str(add.get("stderr") or ""),
        )
    commit = run_git(repo, "commit", "-m", message)
    if commit.get("exit_code") != 0:
        return CheckpointCommitResult(
            repo=str(repo),
            status="failed",
            message=message,
            files=tuple(paths),
            stdout=str(commit.get("stdout") or ""),
            stderr=str(commit.get("stderr") or ""),
        )
    head = run_git(repo, "rev-parse", "--short", "HEAD")
    return CheckpointCommitResult(
        repo=str(repo),
        status="committed",
        message=message,
        files=tuple(paths),
        commit=str(head.get("stdout") or "").strip(),
        stdout=str(commit.get("stdout") or ""),
        stderr=str(commit.get("stderr") or ""),
    )


def staged_paths(repo: Path) -> list[str]:
    result = run_git(repo, "diff", "--cached", "--name-only")
    if result.get("exit_code") != 0:
        return ["<unable-to-read-staged-state>"]
    return [line.strip() for line in str(result.get("stdout") or "").splitlines() if line.strip()]


def load_tasks(root: Path, state_dir: str | None = None) -> dict[str, dict[str, Any]]:
    state_root = Path(state_dir) if state_dir else root / "state"
    if not state_root.is_absolute():
        state_root = root / state_root
    payload = json_load(state_root / "tasks.json")
    raw_tasks = payload.get("tasks", {}) if isinstance(payload, dict) else {}
    if not isinstance(raw_tasks, Mapping):
        raise ValueError("tasks.json uses an unsupported shape")
    return {str(key): dict(value) for key, value in raw_tasks.items() if isinstance(value, dict)}


def json_load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def workspace_relative(path: Path, workspace: Path) -> str:
    try:
        value = path.resolve().relative_to(workspace.resolve()).as_posix()
    except ValueError:
        value = str(path.resolve())
    return "." if value == "." else value


def join_workspace_path(repo_relative: str, repo_path: str) -> str:
    if repo_relative in {"", "."}:
        return normalize_path(repo_path)
    return normalize_path(f"{repo_relative}/{repo_path}")


def normalize_path(path: str) -> str:
    return str(path or "").replace("\\", "/").strip().strip("/")


def as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable):
        return [str(item) for item in value if str(item).strip()]
    return []
