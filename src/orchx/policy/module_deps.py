"""Module dependency policy checks for OrchX core code."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

from orchx.policy.owners import load_module_registry, load_policy_file, module_for_path


DEFAULT_MODULE_DEPS_POLICY = {
    "version": 1,
    "modules": {
        "cli": ["config", "domains", "execution", "knowledge", "monitoring", "planning", "policy", "shared", "state", "supervision"],
        "execution": ["config", "domains", "knowledge", "planning", "policy", "prompts", "shared", "state"],
        "state": ["config", "domains", "policy", "shared"],
        "supervision": ["config", "domains", "execution", "knowledge", "planning", "policy", "shared", "state"],
        "planning": ["config", "domains", "execution", "policy", "shared", "state", "supervision"],
        "monitoring": ["config", "execution", "planning", "policy", "prompts", "shared", "state", "supervision"],
        "prompts": ["shared"],
        "scripts": ["config", "execution", "policy", "prompts", "shared", "state"],
        "knowledge": ["shared", "state"],
        "policy": ["shared"],
        "shared": [],
    },
    "forbidden_import_prefixes": {},
}


def load_module_deps_policy(root: Path) -> dict[str, Any]:
    registry_path = root / "policies" / "modules.yaml"
    if registry_path.exists():
        return module_deps_policy_from_registry(load_module_registry(root))
    return load_policy_file(root / "policies" / "module-deps.yaml", DEFAULT_MODULE_DEPS_POLICY)


def module_deps_policy_from_registry(registry: dict[str, Any]) -> dict[str, Any]:
    modules = registry.get("modules") if isinstance(registry.get("modules"), dict) else {}
    deps: dict[str, list[str]] = {}
    for name, module in modules.items():
        if not isinstance(module, dict):
            continue
        deps[str(name)] = [str(item) for item in ensure_list(module.get("allowed_deps")) if str(item or "").strip()]
    forbidden = registry.get("forbidden_import_prefixes")
    return {
        "version": registry.get("version", 1),
        "modules": deps,
        "forbidden_import_prefixes": forbidden if isinstance(forbidden, dict) else {},
    }


def module_dependency_findings(root: Path) -> list[dict[str, Any]]:
    """Return project-neutral module-boundary violations in OrchX core files."""

    policy = load_module_deps_policy(root)
    findings: list[dict[str, Any]] = []
    findings.extend(forbidden_prefix_findings(root, policy))
    findings.extend(import_dependency_findings(root, policy))
    return sorted(findings, key=lambda item: (str(item.get("path") or ""), str(item.get("kind") or "")))


def forbidden_prefix_findings(root: Path, policy: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    prefixes = policy.get("forbidden_import_prefixes") if isinstance(policy.get("forbidden_import_prefixes"), dict) else {}
    for raw_prefix, raw_tokens in prefixes.items():
        prefix = clean_rel(raw_prefix)
        base = root / prefix
        if not base.exists():
            continue
        tokens = [str(item) for item in ensure_list(raw_tokens) if str(item or "").strip()]
        for path in iter_text_files(base):
            rel = path.relative_to(root).as_posix()
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for token in tokens:
                if token and token in text:
                    findings.append(
                        {
                            "kind": "forbidden_profile_binding",
                            "path": rel,
                            "prefix": prefix,
                            "token": token,
                            "message": "core OrchX code must not bind directly to a business profile path",
                        }
                    )
    return findings


def import_dependency_findings(root: Path, policy: dict[str, Any]) -> list[dict[str, Any]]:
    modules = policy.get("modules") if isinstance(policy.get("modules"), dict) else {}
    owner_policy = load_module_registry(root)
    findings: list[dict[str, Any]] = []
    for path in (root / "src" / "orchx").rglob("*.py"):
        rel = path.relative_to(root).as_posix()
        source_module = module_for_path(owner_policy, rel) or source_module_from_rel(rel)
        if source_module not in modules:
            continue
        allowed = {str(item) for item in ensure_list(modules.get(source_module))}
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=rel)
        except (OSError, SyntaxError) as exc:
            findings.append({"kind": "module_parse_error", "path": rel, "module": source_module, "message": str(exc)})
            continue
        for imported in orchx_imports(tree):
            target_module = dependency_module_from_import(imported)
            if not target_module or target_module == source_module:
                continue
            if internal_module_import(imported):
                findings.append(
                    {
                        "kind": "internal_import_violation",
                        "path": rel,
                        "module": source_module,
                        "dependency": target_module,
                        "import": imported,
                        "message": "cross-module imports must use public module surfaces, not _internal packages",
                    }
                )
                continue
            if target_module not in modules and target_module != "domains":
                continue
            if target_module in allowed:
                continue
            findings.append(
                {
                    "kind": "module_dependency_violation",
                    "path": rel,
                    "module": source_module,
                    "dependency": target_module,
                    "import": imported,
                    "allowed": sorted(allowed),
                }
            )
    return findings


def owner_policy_for_dependency_scan(root: Path) -> dict[str, Any]:
    from orchx.policy.owners import load_owner_policy

    return load_owner_policy(root)


def orchx_imports(tree: ast.AST) -> list[str]:
    imports: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = str(alias.name or "")
                if name.startswith("orchx."):
                    imports.append(name)
        elif isinstance(node, ast.ImportFrom):
            module = str(node.module or "")
            if module.startswith("orchx."):
                imports.append(module)
                for alias in node.names:
                    name = str(alias.name or "")
                    if name and name != "*":
                        imports.append(f"{module}.{name}")
    return imports


def dependency_module_from_import(name: str) -> str:
    parts = name.split(".")
    if len(parts) < 2 or parts[0] != "orchx":
        return ""
    return parts[1]


def internal_module_import(name: str) -> bool:
    parts = name.split(".")
    return any(part == "_internal" for part in parts[2:])


def source_module_from_rel(rel: str) -> str:
    parts = clean_rel(rel).split("/")
    if len(parts) >= 3 and parts[0] == "src" and parts[1] == "orchx":
        return parts[2]
    return ""


def iter_text_files(base: Path):
    suffixes = {".py", ".md", ".toml", ".yaml", ".yml", ".json", ".js", ".jsx", ".ts", ".tsx"}
    for path in base.rglob("*"):
        if path.is_file() and path.suffix.lower() in suffixes:
            yield path


def clean_rel(value: Any) -> str:
    return str(value or "").strip().replace("\\", "/").strip("/")


def ensure_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]
