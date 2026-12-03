"""Workspace repository discovery helpers.

The configured workspace may be a plain aggregation directory that contains
multiple independent git repositories. Agents need that map before they run git
commands, otherwise ``git status`` at the aggregation root is misleading.
"""

from __future__ import annotations

import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def workspace_repo_map(path: Path) -> dict[str, Any]:
    """Return a compact git repository map for a workspace target."""

    base = path.expanduser().resolve()
    roots = discover_git_roots(base)
    target_root = git_root_for(base)
    repositories = [repo_identity(root, workspace=base, is_target_repo=(target_root == root)) for root in roots]
    return {
        "workspace": str(base),
        "target_is_git_repo": bool(target_root and target_root == base),
        "repositories": repositories,
        "repository_count": len(repositories),
        "guidance": repo_map_guidance(base, repositories, bool(target_root and target_root == base)),
    }


def repo_map_guidance(base: Path, repositories: list[dict[str, Any]], target_is_git_repo: bool) -> list[str]:
    if target_is_git_repo:
        return [
            "The workspace target is itself a git repository; git commands can run at workspace root.",
            "Still prefer the narrowest repository root when a task writes inside a nested checkout.",
        ]
    if repositories:
        roots = ", ".join(str(item.get("relative_path") or item.get("root") or "") for item in repositories)
        return [
            "The workspace target is an aggregation directory, not the authoritative git root.",
            f"Run git commands inside one of the discovered repository roots: {roots}.",
            "Do not treat a git failure at the aggregation directory as a source-control failure.",
        ]
    return [
        f"No git repository was discovered under {base}.",
        "Treat git evidence as unavailable unless the supervisor supplies a different repository root.",
    ]


def git_snapshot(path: Path, *, label: str = "") -> dict[str, Any]:
    """Capture a read-only git status snapshot for one workspace or nested repos."""

    roots = discover_git_roots(path)
    if not roots:
        return {
            "status": "unavailable",
            "label": label,
            "path": str(path),
            "captured_at": now_iso(),
            "reason": "no_git_repository_found",
            "repositories": [],
        }
    repositories = [snapshot_git_repo(root) for root in roots]
    return {
        "status": "ok",
        "label": label,
        "path": str(path),
        "captured_at": now_iso(),
        "repositories": repositories,
        "dirty": any(bool(repo.get("dirty")) for repo in repositories),
        "changed_count": sum(int(repo.get("changed_count") or 0) for repo in repositories),
    }


def discover_git_roots(path: Path) -> list[Path]:
    candidates: list[Path] = []
    base = path.expanduser().resolve()
    if base.exists():
        candidates.append(base)
        if base.is_dir():
            try:
                candidates.extend(item for item in base.iterdir() if item.is_dir())
            except OSError:
                pass
    seen: set[str] = set()
    roots: list[Path] = []
    for candidate in candidates:
        root = git_root_for(candidate)
        if not root:
            continue
        key = str(root)
        if key in seen:
            continue
        seen.add(key)
        roots.append(root)
    return roots


def git_root_for(path: Path) -> Path | None:
    candidate = path.expanduser().resolve()
    completed = run_git(path, "rev-parse", "--show-toplevel")
    if completed.get("exit_code") != 0:
        return None
    root = str(completed.get("stdout") or "").strip().splitlines()
    if not root:
        return None
    resolved_root = Path(root[-1]).expanduser().resolve()
    if resolved_root != candidate and is_ignored_by_git(resolved_root, candidate):
        return None
    return resolved_root


def is_ignored_by_git(root: Path, path: Path) -> bool:
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        return False
    completed = run_git(root, "check-ignore", "-q", "--", relative)
    return completed.get("exit_code") == 0


def repo_identity(root: Path, *, workspace: Path, is_target_repo: bool) -> dict[str, Any]:
    branch = run_git(root, "rev-parse", "--abbrev-ref", "HEAD")
    head = run_git(root, "rev-parse", "--short", "HEAD")
    try:
        relative = root.relative_to(workspace)
        relative_path = "." if str(relative) == "." else relative.as_posix()
    except ValueError:
        relative_path = str(root)
    return {
        "root": str(root),
        "relative_path": relative_path,
        "is_target_repo": is_target_repo,
        "branch": str(branch.get("stdout") or "").strip(),
        "head": str(head.get("stdout") or "").strip(),
    }


def snapshot_git_repo(root: Path) -> dict[str, Any]:
    identity = repo_identity(root, workspace=root, is_target_repo=True)
    status = run_git(root, "status", "--short")
    lines = [line for line in str(status.get("stdout") or "").splitlines() if line.strip()]
    counts = git_status_counts(lines)
    return {
        "root": identity["root"],
        "branch": identity["branch"],
        "head": identity["head"],
        "dirty": bool(lines),
        "changed_count": len(lines),
        "counts": counts,
        "changed_files": git_status_entries(lines[:50]),
    }


def run_git(cwd: Path, *args: str) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(cwd), *args],
            text=True,
            capture_output=True,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"exit_code": 124, "stdout": "", "stderr": str(exc)}
    return {"exit_code": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}


def git_status_counts(lines: list[str]) -> dict[str, int]:
    counts = {"staged": 0, "unstaged": 0, "untracked": 0}
    for line in lines:
        status = line[:2]
        if status == "??":
            counts["untracked"] += 1
            continue
        if len(status) >= 1 and status[0] != " ":
            counts["staged"] += 1
        if len(status) >= 2 and status[1] != " ":
            counts["unstaged"] += 1
    return counts


def git_status_entries(lines: list[str]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for line in lines:
        status = line[:2].strip() or line[:2]
        path = line[3:].strip() if len(line) > 3 else ""
        entries.append({"status": status, "path": path})
    return entries
