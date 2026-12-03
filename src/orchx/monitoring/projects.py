"""Project registry and monitor contexts for the OrchX board."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchx.execution.dispatcher import OrchXDispatcher
from orchx.monitoring.assistant import PlanningAssistant
from orchx.monitoring.project_launchpad import read_project_registry
from orchx.shared.common import config_get
from orchx.state import StateRepository
from orchx.supervision.supervisor import AutoSupervisor


class ProjectContext:
    """A monitor-safe OrchX root registered behind the single LAN board."""

    def __init__(self, *, project_id: str, label: str, root: Path) -> None:
        self.project_id = project_id
        self.root = root.resolve()
        self.repository = StateRepository(self.root)
        self.label = label or project_id
        self.planner = PlanningAssistant(self.repository.root_dir, self.repository.config)
        self.dispatcher = OrchXDispatcher(self.repository.root_dir, self.repository.config, self.repository.log_dir)
        self.supervisor = AutoSupervisor(self.repository)

    def to_dict(self) -> dict[str, object]:
        profile = config_get(self.repository.config, "profile", {})
        workspace = config_get(self.repository.config, "workspace", {})
        return {
            "id": self.project_id,
            "label": self.label,
            "root": str(self.root),
            "profile_id": str(profile.get("id") or self.project_id) if isinstance(profile, dict) else self.project_id,
            "profile_name": str(profile.get("name") or self.label) if isinstance(profile, dict) else self.label,
            "workspace_name": str(workspace.get("name") or "") if isinstance(workspace, dict) else "",
            "workspace_root": str(self.repository.workspace_root_dir()),
        }

def build_project_contexts(root: Path) -> tuple[dict[str, ProjectContext], str]:
    """Build the allowlisted monitor project registry.

    The single monitor may switch between multiple OrchX roots, but only roots
    discovered from the current root's config or local dogfood folders are
    exposed. Request parameters never accept arbitrary filesystem paths.
    """

    root = root.resolve()
    default_repo = StateRepository(root)
    specs: list[dict[str, str]] = [
        {
            "id": project_id_from_config(default_repo.config, fallback=root.name),
            "label": project_label_from_config(default_repo.config, fallback=root.name),
            "root": str(root),
        }
    ]
    specs.extend(configured_project_specs(root, default_repo.config))
    specs.extend(registered_project_specs(root, default_repo.config))
    specs.extend(auto_dogfood_project_specs(root))

    contexts: dict[str, ProjectContext] = {}
    for spec in specs:
        project_root = Path(spec["root"]).resolve()
        if not (project_root / "config.toml").exists():
            continue
        project_id = unique_project_id(contexts, spec["id"])
        contexts[project_id] = ProjectContext(
            project_id=project_id,
            label=spec.get("label") or project_id,
            root=project_root,
        )

    default_project_id = specs[0]["id"]
    if default_project_id not in contexts:
        default_project_id = next(iter(contexts), "")
    return contexts, default_project_id

def configured_project_specs(root: Path, config: dict[str, Any]) -> list[dict[str, str]]:
    raw = config_get(config, "monitor.projects", [])
    specs: list[dict[str, str]] = []
    if isinstance(raw, dict):
        items = raw.items()
        for project_id, item in items:
            if not isinstance(item, dict):
                continue
            project_root = resolve_registered_project_root(root, item.get("root"))
            if project_root is None:
                continue
            specs.append({
                "id": str(item.get("id") or project_id),
                "label": str(item.get("label") or item.get("name") or project_id),
                "root": str(project_root),
            })
    elif isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            project_root = resolve_registered_project_root(root, item.get("root"))
            if project_root is None:
                continue
            project_id = str(item.get("id") or project_root.name)
            specs.append({
                "id": project_id,
                "label": str(item.get("label") or item.get("name") or project_id),
                "root": str(project_root),
            })
    return specs

def registered_project_specs(root: Path, config: dict[str, Any]) -> list[dict[str, str]]:
    """Return monitor projects registered from the local Project Launchpad."""

    specs: list[dict[str, str]] = []
    for item in read_project_registry(root, config):
        project_root = resolve_registered_project_root(root, item.get("root"))
        if project_root is None:
            continue
        specs.append({
            "id": str(item.get("id") or project_root.name),
            "label": str(item.get("label") or item.get("id") or project_root.name),
            "root": str(project_root),
        })
    return specs

def auto_dogfood_project_specs(root: Path) -> list[dict[str, str]]:
    specs: list[dict[str, str]] = []
    dogfood_dir = root / ".dogfood"
    if not dogfood_dir.exists():
        return specs
    for config_path in sorted(dogfood_dir.glob("*/config.toml")):
        project_root = config_path.parent.resolve()
        try:
            repo = StateRepository(project_root)
        except Exception:  # noqa: BLE001 - discovery must be best-effort
            continue
        specs.append({
            "id": project_id_from_config(repo.config, fallback=project_root.name),
            "label": project_label_from_config(repo.config, fallback=project_root.name),
            "root": str(project_root),
        })
    return specs

def resolve_registered_project_root(root: Path, value: Any) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = root / candidate
    return candidate.resolve()

def project_id_from_config(config: dict[str, Any], *, fallback: str) -> str:
    profile = config_get(config, "profile", {})
    workspace = config_get(config, "workspace", {})
    for value in (
        profile.get("id") if isinstance(profile, dict) else "",
        workspace.get("name") if isinstance(workspace, dict) else "",
        fallback,
    ):
        project_id = safe_project_id(str(value or ""))
        if project_id:
            return project_id
    return "orchx"

def project_label_from_config(config: dict[str, Any], *, fallback: str) -> str:
    profile = config_get(config, "profile", {})
    workspace = config_get(config, "workspace", {})
    orchx = config_get(config, "orchx", {})
    for value in (
        profile.get("name") if isinstance(profile, dict) else "",
        workspace.get("name") if isinstance(workspace, dict) else "",
        orchx.get("name") if isinstance(orchx, dict) else "",
        fallback,
    ):
        text = str(value or "").strip()
        if text:
            return text
    return fallback

def safe_project_id(value: str) -> str:
    lowered = value.strip().lower()
    result = []
    previous_dash = False
    for char in lowered:
        if char.isalnum():
            result.append(char)
            previous_dash = False
        elif not previous_dash:
            result.append("-")
            previous_dash = True
    return "".join(result).strip("-")

def unique_project_id(existing: dict[str, ProjectContext], wanted: str) -> str:
    base = safe_project_id(wanted) or "project"
    if base not in existing:
        return base
    index = 2
    while f"{base}-{index}" in existing:
        index += 1
    return f"{base}-{index}"
