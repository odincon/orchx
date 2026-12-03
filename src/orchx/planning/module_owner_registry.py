"""Canonical module-owner registry for OrchX paths."""

from __future__ import annotations

import fnmatch
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DEFAULT_REGISTRY_PATH = Path("config/module-registry.json")


@dataclass(frozen=True)
class ModuleOwner:
    module_id: str
    owner_domain: str
    module_owner: str
    paths: tuple[str, ...]


def load_module_registry(root: Path, path: Path | None = None) -> list[ModuleOwner]:
    registry_path = root / (path or DEFAULT_REGISTRY_PATH)
    data = json.loads(registry_path.read_text(encoding="utf-8"))
    modules = data.get("modules")
    if not isinstance(modules, list):
        raise ValueError(f"module registry must contain a modules list: {registry_path}")
    owners: list[ModuleOwner] = []
    for index, raw in enumerate(modules):
        if not isinstance(raw, dict):
            raise ValueError(f"module registry entry {index} must be an object")
        module_id = str(raw.get("module_id") or "").strip()
        owner_domain = str(raw.get("owner_domain") or "").strip()
        module_owner = str(raw.get("module_owner") or "").strip()
        paths = tuple(str(item or "").strip() for item in raw.get("paths") or [] if str(item or "").strip())
        if not module_id or not owner_domain or not module_owner or not paths:
            raise ValueError(f"module registry entry {index} is incomplete")
        owners.append(ModuleOwner(module_id=module_id, owner_domain=owner_domain, module_owner=module_owner, paths=paths))
    return owners


def normalize_registry_path(path: str | Path) -> str:
    text = str(path).replace("\\", "/").lstrip("./")
    return text


def owners_for_path(path: str | Path, owners: list[ModuleOwner]) -> list[ModuleOwner]:
    text = normalize_registry_path(path)
    matches: list[ModuleOwner] = []
    for owner in owners:
        if any(registry_pattern_matches(text, pattern) for pattern in owner.paths):
            matches.append(owner)
    return matches


def registry_pattern_matches(text: str, pattern: str) -> bool:
    normalized = normalize_registry_path(pattern)
    if "**" not in normalized and normalized.count("/") != text.count("/"):
        return False
    return fnmatch.fnmatch(text, normalized)


def unique_owner_for_path(path: str | Path, owners: list[ModuleOwner]) -> ModuleOwner:
    matches = owners_for_path(path, owners)
    if len(matches) != 1:
        ids = ", ".join(owner.module_id for owner in matches) or "none"
        raise ValueError(f"path must resolve to exactly one module owner: {path} ({ids})")
    return matches[0]


def owner_registry_report(root: Path, paths: list[str | Path]) -> dict[str, Any]:
    owners = load_module_registry(root)
    missing: list[str] = []
    ambiguous: list[dict[str, Any]] = []
    resolved: dict[str, str] = {}
    for path in paths:
        text = normalize_registry_path(path)
        matches = owners_for_path(text, owners)
        if not matches:
            missing.append(text)
            continue
        if len(matches) > 1:
            ambiguous.append({"path": text, "owners": [owner.module_id for owner in matches]})
            continue
        resolved[text] = matches[0].module_id
    return {
        "status": "ok" if not missing and not ambiguous else "blocked",
        "missing": missing,
        "ambiguous": ambiguous,
        "resolved": resolved,
        "owner_count": len(owners),
    }
