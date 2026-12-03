"""Owner and module-boundary policy readers."""

from __future__ import annotations

import fnmatch
import json
from pathlib import Path
from typing import Any


DEFAULT_MODULE_REGISTRY = {
    "version": 1,
    "modules": {
        "root": {"owner": "orchx-root-owner", "paths": ["src/orchx/__init__.py"]},
        "cli": {"owner": "orchx-cli-owner", "paths": ["src/orchx/__main__.py", "src/orchx/cli/**"]},
        "config": {"owner": "orchx-config-owner", "paths": ["src/orchx/config/**", "config.toml"]},
        "domains": {"owner": "orchx-domains-owner", "paths": ["src/orchx/domains/__init__.py"]},
        "execution": {"owner": "orchx-execution-owner", "paths": ["src/orchx/execution/**"]},
        "state": {"owner": "orchx-state-owner", "paths": ["src/orchx/state/**", "src/orchx/domains/state/**"]},
        "supervision": {"owner": "orchx-supervision-owner", "paths": ["src/orchx/supervision/**", "src/orchx/domains/supervision/**"]},
        "planning": {"owner": "orchx-planning-owner", "paths": ["src/orchx/planning/**", "src/orchx/domains/planning/**"]},
        "monitoring": {"owner": "orchx-monitoring-owner", "paths": ["src/orchx/monitoring/**", "web/**"]},
        "prompts": {"owner": "orchx-prompts-owner", "paths": ["src/orchx/prompts/**", "templates/**", "agents/**"]},
        "scripts": {"owner": "orchx-runtime-owner", "paths": ["scripts/**"]},
        "knowledge": {"owner": "orchx-knowledge-owner", "paths": ["src/orchx/knowledge/**"]},
        "policy": {"owner": "orchx-policy-owner", "paths": ["src/orchx/policy/**", "policies/**"]},
        "shared": {"owner": "orchx-shared-owner", "paths": ["src/orchx/shared/**"]},
    },
    "forbidden_import_prefixes": {},
}

DEFAULT_OWNER_POLICY = DEFAULT_MODULE_REGISTRY


def load_policy_file(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return dict(default)
    text = path.read_text(encoding="utf-8")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = parse_restricted_yaml(text)
    return payload if isinstance(payload, dict) else dict(default)


def load_module_registry(root: Path) -> dict[str, Any]:
    registry_path = root / "policies" / "modules.yaml"
    if registry_path.exists():
        return normalize_module_registry(load_policy_file(registry_path, DEFAULT_MODULE_REGISTRY))
    return normalize_module_registry(load_policy_file(root / "policies" / "owner.yaml", DEFAULT_OWNER_POLICY))


def load_owner_policy(root: Path) -> dict[str, Any]:
    return load_module_registry(root)


def module_for_path(policy: dict[str, Any], path: str) -> str:
    rel = str(path or "").strip().replace("\\", "/")
    while rel.startswith("./"):
        rel = rel[2:]
    rel = rel.lstrip("/")
    modules = policy.get("modules") if isinstance(policy.get("modules"), dict) else {}
    for name, module in modules.items():
        if not isinstance(module, dict):
            continue
        for pattern in module.get("paths") or []:
            if fnmatch.fnmatch(rel, str(pattern)):
                return str(name)
    return ""


def owner_for_path(policy: dict[str, Any], path: str) -> str:
    module = module_for_path(policy, path)
    if not module:
        return ""
    modules = policy.get("modules") if isinstance(policy.get("modules"), dict) else {}
    item = modules.get(module)
    return str(item.get("module_owner") or item.get("owner") or "") if isinstance(item, dict) else ""


def owners_for_paths(root: Path, paths: list[str]) -> dict[str, str]:
    policy = load_owner_policy(root)
    return {path: owner_for_path(policy, path) for path in paths}


def parse_restricted_yaml(text: str) -> dict[str, Any]:
    """Parse the small YAML subset used by OrchX policy files.

    JSON is preferred and fully supported. This fallback handles only top-level
    ``key: value`` pairs so the runtime stays dependency-free.
    """

    payload: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        value = value.strip().strip("'\"")
        if value.isdigit():
            payload[key.strip()] = int(value)
        else:
            payload[key.strip()] = value
    return payload


def normalize_module_registry(registry: dict[str, Any]) -> dict[str, Any]:
    payload = dict(registry)
    modules = payload.get("modules") if isinstance(payload.get("modules"), dict) else {}
    normalized: dict[str, Any] = {}
    for module_id, raw in modules.items():
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        text_id = str(item.get("module_id") or module_id)
        owner = str(item.get("module_owner") or item.get("owner") or f"orchx-{text_id}-owner")
        item["module_id"] = text_id
        item["module_owner"] = owner
        item["owner"] = owner
        item["owner_domain"] = str(item.get("owner_domain") or f"orchx.{text_id}")
        item["paths"] = [str(value) for value in ensure_list(item.get("paths")) if str(value or "").strip()]
        item["public_api"] = [str(value) for value in ensure_list(item.get("public_api")) if str(value or "").strip()]
        item["allowed_deps"] = [str(value) for value in ensure_list(item.get("allowed_deps")) if str(value or "").strip()]
        item["protected_paths"] = [str(value) for value in ensure_list(item.get("protected_paths")) if str(value or "").strip()]
        item["detector_ids"] = [str(value) for value in ensure_list(item.get("detector_ids")) if str(value or "").strip()]
        item["approval_categories"] = [
            str(value) for value in ensure_list(item.get("approval_categories")) if str(value or "").strip()
        ]
        normalized[str(module_id)] = item
    payload["modules"] = normalized
    return payload


def ensure_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]
