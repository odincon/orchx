"""Project and profile read models for OrchX state."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from orchx.config.workspace_map import git_snapshot
from orchx.shared.common import resolve_workspace_roots
from orchx.state.helpers import coerce_int, infer_sprint_number


DEFAULT_PROJECT_NAME = "OrchX"
DEFAULT_WORKSPACE_NAME = "standalone"
DEFAULT_SESSION_NAME = "orchx"


class ProjectStateMixin:
    """Read project/profile metadata from config, missions, and brief state."""

    config: dict[str, Any]
    root_dir: Path
    missions_dir: Path
    tasks_path: Path

    def load_project_metadata(self, brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """Load project and workspace metadata from config.toml and manager brief."""

        brief = brief or {}
        raw = self.config
        orchx_config = raw.get("orchx", {})
        workspace_config = raw.get("workspace", {})
        team_config = raw.get("team", {})
        monitor_config = raw.get("monitor", {})
        profile = self.load_profile_metadata()

        workspace_name = str(brief.get("project_name") or workspace_config.get("name", DEFAULT_WORKSPACE_NAME))
        workspace_target = self.normalize_project_path(brief.get("project_path") or workspace_config.get("target", ""))
        workspace_target_path = Path(workspace_target).expanduser().resolve() if workspace_target else self.workspace_root_dir()

        return {
            "name": orchx_config.get("name", DEFAULT_PROJECT_NAME),
            "workspace_name": workspace_name,
            "session_name": team_config.get("session_name", DEFAULT_SESSION_NAME),
            "monitor_port": monitor_config.get("port", 38765),
            "monitor_refresh_seconds": monitor_config.get("refresh_seconds", 2),
            "root_dir": str(self.root_dir),
            "workspace_root": str(self.workspace_root_dir()),
            "workspace_roots": [str(path) for path in resolve_workspace_roots(self.root_dir, raw)],
            "workspace_runtime_root": str(workspace_config.get("runtime_root", "runtime")),
            "workspace_target": workspace_target,
            "vcs": self.workspace_vcs_snapshot(workspace_target_path),
            "profile": profile,
        }

    def workspace_vcs_snapshot(self, workspace_target: Path) -> dict[str, Any]:
        """Return a read-only, live source-control snapshot for the target workspace.

        If the target workspace is not a git repository, include the latest
        isolated sync-back evidence so supervisors still get a live "what
        changed" view for ignored/copy-based profile workspaces.
        """

        snapshot = git_snapshot(workspace_target, label=workspace_target.name or "workspace")
        snapshot["recent_sync_back"] = self.latest_isolated_sync_back(workspace_target)
        return snapshot

    def latest_isolated_sync_back(self, workspace_target: Path) -> dict[str, Any] | None:
        """Return the latest isolated workspace sync-back affecting this target."""

        state_dir = getattr(self, "state_dir", self.root_dir / "state")
        workspaces_dir = state_dir / "workspaces"
        if not workspaces_dir.exists():
            return None
        target_text = str(workspace_target.expanduser().resolve())
        latest: dict[str, Any] | None = None
        latest_at = ""
        for metadata_path in workspaces_dir.glob("*/metadata.json"):
            try:
                metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if str(metadata.get("source_target") or "") != target_text:
                continue
            sync_back = metadata.get("sync_back")
            if not isinstance(sync_back, dict):
                continue
            captured_at = str(metadata.get("sync_back_at") or metadata.get("created_at") or "")
            if latest is not None and captured_at <= latest_at:
                continue
            latest_at = captured_at
            changed = sync_back.get("changed") if isinstance(sync_back.get("changed"), list) else []
            latest = {
                "task_id": str(metadata.get("task_id") or ""),
                "status": str(sync_back.get("status") or ""),
                "reason": str(sync_back.get("reason") or ""),
                "changed_count": int(sync_back.get("changed_count") or len(changed)),
                "changed_files": [
                    {
                        "path": str(item.get("path") or ""),
                        "action": str(item.get("action") or ""),
                    }
                    for item in changed[:50]
                    if isinstance(item, dict)
                ],
                "captured_at": captured_at,
                "strategy": str(metadata.get("strategy") or ""),
            }
        return latest

    def workspace_root_dir(self) -> Path:
        """Resolve the configured workspace root relative to the OrchX project."""

        workspace_config = self.config.get("workspace", {})
        raw = str(workspace_config.get("root", "")).strip()
        if not raw:
            return self.root_dir.parent.resolve()

        path = Path(raw)
        if path.is_absolute():
            return path.resolve()
        return (self.root_dir / path).resolve()

    def normalize_project_path(self, value: Any) -> str:
        """Resolve a project path to an absolute path when possible."""

        raw = str(value or "").strip()
        if not raw:
            return ""

        path = Path(raw)
        if path.is_absolute():
            return str(path)
        return str((self.workspace_root_dir() / path).resolve())

    def load_profile_metadata(self) -> dict[str, Any]:
        """Describe the current execution profile and its mission source."""

        profile_config = self.config.get("profile", {})
        profile_dir = self.resolve_orchx_path(profile_config.get("dir"))
        prompt_context_file = str(profile_config.get("prompt_context_file", "")).strip()
        prompt_context_path = str((profile_dir / prompt_context_file).resolve()) if prompt_context_file else ""
        mission_entries: list[dict[str, Any]] = []

        if self.missions_dir.exists():
            for path in sorted(self.missions_dir.glob("sprint-*.md")):
                sprint = infer_sprint_number(path.name)
                mission_entries.append(
                    {
                        "name": path.name,
                        "path": str(path),
                        "sprint": sprint,
                    }
                )

        available_sprints = [entry["sprint"] for entry in mission_entries if isinstance(entry["sprint"], int)]
        default_sprint = coerce_int(profile_config.get("default_sprint")) or (
            available_sprints[0] if available_sprints else 1
        )
        active_sprint = self.detect_active_sprint(default_sprint)
        current_mission = next(
            (entry for entry in mission_entries if entry.get("sprint") == active_sprint),
            mission_entries[0] if mission_entries else None,
        )

        return {
            "id": str(profile_config.get("id", "default")),
            "dir": str(profile_dir),
            "name": str(profile_config.get("name", "默认执行画像")),
            "description": str(profile_config.get("description", "")),
            "task_source": str(profile_config.get("task_source", "missions")),
            "default_sprint": default_sprint,
            "active_sprint": active_sprint,
            "missions_dir": str(self.missions_dir),
            "prompt_context_path": prompt_context_path,
            "mission_count": len(mission_entries),
            "available_sprints": available_sprints,
            "missions": mission_entries,
            "current_mission": current_mission,
        }

    def detect_active_sprint(self, default_sprint: int) -> int:
        """Choose the sprint most relevant to the current state."""

        if self.tasks_path.exists():
            try:
                with self.tasks_path.open("r", encoding="utf-8") as handle:
                    raw = json.load(handle)
            except (OSError, json.JSONDecodeError):
                raw = {}
            active = coerce_int(raw.get("sprint")) if isinstance(raw, dict) else None
            if active is not None:
                return active
        return default_sprint
