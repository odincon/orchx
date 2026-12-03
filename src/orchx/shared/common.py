"""Shared lightweight helpers for OrchX runtime modules."""

from __future__ import annotations

import subprocess
import tomllib
from pathlib import Path
from typing import Any


def load_config(root: Path) -> dict[str, Any]:
    path = root / "config.toml"
    if not path.exists():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def config_get(config: dict[str, Any], dotted_key: str, default: Any = None) -> Any:
    current: Any = config
    for part in dotted_key.split("."):
        if not isinstance(current, dict):
            return default
        current = current.get(part, default)
    return current


def governance_mode(config: dict[str, Any]) -> str:
    """Return the configured governance mode.

    Autonomous mode is the default because OrchX workers run in isolated
    workspaces and should be constrained by forbidden paths plus final review,
    not by a growing set of preflight contract blockers.
    """

    value = str(config_get(config, "governance.mode", "autonomous") or "autonomous").strip().lower()
    return value if value in {"autonomous", "legacy"} else "autonomous"


def autonomous_governance(config: dict[str, Any]) -> bool:
    return governance_mode(config) == "autonomous"


def repo_root(value: str) -> Path:
    return Path(value).expanduser().resolve()


def resolve_path(root: Path, value: Any) -> Path:
    path = Path(str(value or ".")).expanduser()
    if path.is_absolute():
        return path
    return (root / path).resolve()


def resolve_workspace_path(root: Path, config: dict[str, Any], dotted_key: str) -> Path:
    workspace_root = resolve_path(root, config_get(config, "workspace.root", "."))
    value = config_get(config, dotted_key, "")
    if not value:
        return workspace_root
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else (workspace_root / path).resolve()


def resolve_workspace_roots(root: Path, config: dict[str, Any]) -> list[Path]:
    """Resolve all configured workspace roots for multi-root projects."""

    workspace_root = resolve_path(root, config_get(config, "workspace.root", "."))
    configured = config_get(config, "workspace.roots", [])
    if isinstance(configured, list) and configured:
        values = configured
    else:
        target = config_get(config, "workspace.target", "")
        reference = config_get(config, "workspace.reference", "")
        values = [item for item in (target, reference) if str(item or "").strip()]
    if not values:
        return [workspace_root]

    roots: list[Path] = []
    for item in values:
        path = Path(str(item)).expanduser()
        resolved = path.resolve() if path.is_absolute() else (workspace_root / path).resolve()
        if resolved not in roots:
            roots.append(resolved)
    return roots


def safe_name(value: str) -> str:
    return "".join(char if char.isalnum() or char in "._-" else "_" for char in value)


def run_capture(command: list[str]) -> str:
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    return (completed.stdout or completed.stderr).strip()


def tail_lines(path: Path, line_count: int) -> list[str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError as exc:
        raise RuntimeError(f"cannot read log {path}: {exc}") from exc
    return lines[-line_count:]


def as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        raw_values = value
    elif isinstance(value, tuple | set):
        raw_values = list(value)
    else:
        raw_values = [value]
    out: list[str] = []
    for item in raw_values:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def normalize_json_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]
