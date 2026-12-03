"""Manager brief persistence for OrchX state."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from orchx.state.helpers import normalize_brief_value, now_iso


class BriefStateMixin:
    """Load and persist the manager-facing project brief."""

    config: dict[str, Any]
    state_dir: Path
    brief_path: Path

    def load_brief(self) -> dict[str, Any]:
        """Load the manager brief or return workspace-derived defaults."""

        raw = self.config
        workspace_config = raw.get("workspace", {})
        default_brief = {
            "project_name": str(workspace_config.get("name", "")),
            "project_path": self.normalize_project_path(workspace_config.get("target", "")),
            "objective": "",
            "requirements": "",
            "constraints": "",
            "execution_mode": "balanced",
            "status": "draft",
            "updated_at": None,
        }

        if not self.brief_path.exists():
            return default_brief

        try:
            with self.brief_path.open("r", encoding="utf-8") as handle:
                saved = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return default_brief

        for key in default_brief:
            if key in saved:
                default_brief[key] = saved[key]
        return default_brief

    def save_brief(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Persist a manager brief and append an audit event."""

        brief = self.load_brief()
        allowed_keys = {
            "project_name",
            "project_path",
            "objective",
            "requirements",
            "constraints",
            "execution_mode",
            "status",
        }
        for key in allowed_keys:
            if key in payload:
                brief[key] = normalize_brief_value(payload[key])

        if "project_path" in payload:
            brief["project_path"] = self.normalize_project_path(brief.get("project_path"))

        brief["status"] = str(payload.get("status") or brief.get("status") or "draft")
        brief["updated_at"] = now_iso()

        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.brief_path.write_text(json.dumps(brief, ensure_ascii=False, indent=2), encoding="utf-8")

        label = brief.get("project_name") or brief.get("project_path") or "未命名项目"
        self.append_event(
            kind="brief",
            source="manager",
            level="info",
            message=f"Updated brief for {label}.",
        )
        return brief
