"""Project-neutral gates used by the unattended autopilot loop."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib import error, request

from orchx.shared.common import as_list, config_get, resolve_path, resolve_workspace_path, safe_name
from orchx.execution.packets import resolve_shadow_index_path, shadow_skip_dirs
from orchx.knowledge.shadow import build_shadow_index, impact_for_paths, load_shadow_index, write_shadow_index
from orchx.config.workspace_map import git_snapshot


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def refresh_shadow_index(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the configured shadow index and return a compact summary."""

    workspace = resolve_workspace_path(root, config, "workspace.target")
    output_path = resolve_shadow_index_path(root, config)
    index = build_shadow_index(
        workspace,
        skip_dirs=shadow_skip_dirs(config, []),
        max_file_bytes=int(config_get(config, "shadow.max_file_bytes", 120_000)),
        max_files=int(config_get(config, "shadow.max_files", 50_000)),
    )
    write_shadow_index(index, output_path)
    return {
        "status": "ok",
        "index_path": str(output_path),
        "workspace": str(workspace),
        "revision": str(index.get("revision") or ""),
        "counts": index.get("counts", {}),
        "generated_at": index.get("generated_at", ""),
    }


def build_reuse_probe(
    root: Path,
    config: dict[str, Any],
    task_id: str,
    task: dict[str, Any],
    *,
    output_dir: Path,
    max_matches: int = 30,
) -> dict[str, Any]:
    """Build a reuse-first advisory artifact for a task.

    The probe is deliberately read-only. It uses the latest shadow index and a
    small lexical scan to point workers at existing contracts, modules, and
    likely related implementations before they create new code.
    """

    output_dir.mkdir(parents=True, exist_ok=True)
    workspace = resolve_workspace_path(root, config, "workspace.target")
    index_path = resolve_shadow_index_path(root, config)
    try:
        index = load_shadow_index(index_path)
    except RuntimeError:
        refresh_shadow_index(root, config)
        index = load_shadow_index(index_path)

    write_scope = as_list(task.get("write_scope"))
    changed = [normalize_to_shadow_path(index, item) for item in write_scope]
    changed = [item for item in changed if item]
    preferred = preferred_boundary(index, changed)
    impact = impact_for_paths(index, changed, depth=1) if changed else {
        "shadow_revision": index.get("revision", ""),
        "changed": [],
        "impact_set": [],
        "affected_tests": [],
        "dependency_context": [],
    }
    tokens = reuse_tokens(task_id, task, write_scope)
    scope_prefixes = scope_path_prefixes(write_scope)
    lexical_matches = lexical_search(
        workspace,
        index,
        tokens,
        max_matches=max_matches,
        preferred_owners=preferred["owners"],
        preferred_layers=preferred["layers"],
        preferred_path_prefixes=scope_prefixes,
    )
    module_boundaries = module_boundary_summary(index, changed, impact.get("impact_set", []))
    public_surface_candidates = public_surface_matches(
        index,
        lexical_matches,
        preferred_owners=preferred["owners"],
    )
    artifact = {
        "version": "0.1-orchx-reuse-probe",
        "provider": "orchx-reuse-probe",
        "generated_at": now_iso(),
        "task_id": task_id,
        "workspace": str(workspace),
        "shadow": {
            "index_path": str(index_path),
            "revision": str(index.get("revision") or ""),
            "counts": index.get("counts", {}),
        },
        "query": {
            "tokens": tokens,
            "write_scope": write_scope,
            "input_contracts": as_list(task.get("input_contracts")),
            "output_contracts": as_list(task.get("output_contracts")),
            "public_interfaces": as_list(task.get("public_interfaces")),
            "preferred_path_prefixes": scope_prefixes,
        },
        "reuse_candidates": {
            "preferred_boundary": preferred,
            "dependency_neighbors": impact.get("dependency_context", []),
            "impact_set": impact.get("impact_set", []),
            "affected_tests": impact.get("affected_tests", []),
            "lexical_matches": lexical_matches,
            "public_surface_candidates": public_surface_candidates,
            "module_boundaries": module_boundaries,
        },
        "agent_guidance": [
            "Before adding a new abstraction, inspect reuse_candidates for existing contracts, registries, adapters, helpers, and tests.",
            "If you create a new implementation, record why the listed candidates are not sufficient.",
            "Treat folders as black boxes behind declared public interfaces; do not import another module's internals to save time.",
        ],
    }
    path = output_dir / f"reuse-{safe_name(task_id)}.json"
    path.write_text(json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "task_id": task_id,
        "status": "ok",
        "artifact_path": str(path),
        "shadow_revision": str(index.get("revision") or ""),
        "candidate_counts": {
            "dependency_neighbors": len(artifact["reuse_candidates"]["dependency_neighbors"]),
            "impact_set": len(artifact["reuse_candidates"]["impact_set"]),
            "affected_tests": len(artifact["reuse_candidates"]["affected_tests"]),
            "lexical_matches": len(lexical_matches),
            "public_surface_candidates": len(public_surface_candidates),
        },
        "top_candidates": {
            "lexical_matches": lexical_matches[:5],
            "public_surface_candidates": public_surface_candidates[:5],
        },
    }


def normalize_to_shadow_path(index: dict[str, Any], value: str) -> str:
    text = str(value or "").replace("\\", "/").strip().lstrip("./")
    if not text:
        return ""
    workspace = Path(str(index.get("workspace") or "")).expanduser()
    path = Path(text)
    if path.is_absolute() and workspace:
        try:
            return path.resolve().relative_to(workspace.resolve()).as_posix()
        except ValueError:
            return text
    nodes = {str(item.get("path") or "") for item in index.get("nodes", []) if isinstance(item, dict)}
    if text in nodes:
        return text
    # Multi-root projects often record write scopes from one workspace root
    # while the shadow index is built at the project root.
    suffix_matches = [item for item in nodes if item.endswith("/" + text)]
    return sorted(suffix_matches, key=len)[0] if suffix_matches else text


def reuse_tokens(task_id: str, task: dict[str, Any], write_scope: list[str]) -> list[str]:
    raw: list[str] = [task_id, str(task.get("title") or ""), str(task.get("goal") or "")]
    raw.extend(write_scope)
    raw.extend(as_list(task.get("input_contracts")))
    raw.extend(as_list(task.get("output_contracts")))
    raw.extend(as_list(task.get("public_interfaces")))
    raw.extend(as_list(task.get("acceptance")))
    tokens: list[str] = []
    for item in raw:
        for token in split_identifier(item):
            if len(token) < 4 or token.isdigit():
                continue
            if token not in tokens:
                tokens.append(token)
    return tokens[:40]


def split_identifier(value: str) -> list[str]:
    normalized = "".join(char if char.isalnum() else " " for char in str(value))
    parts: list[str] = []
    for item in normalized.split():
        words = []
        start = 0
        for index, char in enumerate(item):
            if index and char.isupper() and not item[index - 1].isupper():
                words.append(item[start:index])
                start = index
        words.append(item[start:])
        parts.extend(word.lower() for word in words if word)
    return parts


def preferred_boundary(index: dict[str, Any], changed: list[str]) -> dict[str, Any]:
    """Return the task's likely owner/layer boundary from changed paths."""

    node_by_path = {
        str(item.get("path") or ""): item
        for item in index.get("nodes", [])
        if isinstance(item, dict)
    }
    owners: set[str] = set()
    layers: set[str] = set()
    for path in changed:
        node = node_by_path.get(path, {})
        owner = str(node.get("owner") or path.split("/", 1)[0] or "root")
        layer = str(node.get("layer") or "unknown")
        if owner:
            owners.add(owner)
        if layer:
            layers.add(layer)
    return {"owners": sorted(owners), "layers": sorted(layers), "paths": sorted(set(changed))}


def lexical_search(
    workspace: Path,
    index: dict[str, Any],
    tokens: list[str],
    *,
    max_matches: int,
    preferred_owners: list[str] | None = None,
    preferred_layers: list[str] | None = None,
    preferred_path_prefixes: list[str] | None = None,
) -> list[dict[str, Any]]:
    if not tokens:
        return []
    token_set = set(tokens)
    owner_set = {str(item) for item in (preferred_owners or []) if str(item)}
    layer_set = {str(item) for item in (preferred_layers or []) if str(item)}
    path_prefixes = [str(item) for item in (preferred_path_prefixes or []) if str(item)]
    matches: list[dict[str, Any]] = []
    nodes = [
        item for item in index.get("nodes", [])
        if isinstance(item, dict) and str(item.get("kind") or "") in {"code", "test", "doc"}
    ]
    for node in nodes:
        rel = str(node.get("path") or "")
        path = workspace / rel
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:80_000].lower()
        except OSError:
            continue
        found = sorted(token for token in token_set if token in text)
        if not found:
            continue
        kind = str(node.get("kind") or "")
        owner = str(node.get("owner") or "")
        layer = str(node.get("layer") or "")
        same_owner = bool(owner_set and owner in owner_set)
        same_layer = bool(layer_set and layer in layer_set)
        path_tokens = set(split_identifier(rel))
        path_token_hits = sorted(path_tokens.intersection(token_set))
        path_affinity = path_prefix_affinity(rel, path_prefixes)
        raw_score = len(found)
        score = reuse_match_score(
            rel,
            kind=kind,
            raw_score=raw_score,
            path_token_hits=path_token_hits,
            same_owner=same_owner,
            same_layer=same_layer,
            has_preferred_owner=bool(owner_set),
            path_affinity=path_affinity,
        )
        matches.append(
            {
                "path": rel,
                "tokens": found[:8],
                "score": score,
                "raw_score": raw_score,
                "path_token_hits": path_token_hits[:6],
                "same_owner": same_owner,
                "same_layer": same_layer,
                "path_affinity": path_affinity,
                "kind": kind,
                "owner": owner,
                "layer": layer,
            }
        )
    return sorted(
        matches,
        key=lambda item: (-int(item["score"]), -int(item["raw_score"]), str(item["path"])),
    )[:max_matches]


def reuse_match_score(
    path: str,
    *,
    kind: str,
    raw_score: int,
    path_token_hits: list[str],
    same_owner: bool,
    same_layer: bool,
    has_preferred_owner: bool,
    path_affinity: dict[str, Any] | None = None,
) -> int:
    score = int(raw_score)
    affinity = path_affinity or {}
    if same_owner:
        score += 4
    elif has_preferred_owner:
        score -= 1
    if same_layer:
        score += 2
    if path_token_hits:
        score += min(3, len(path_token_hits))
    score += int(affinity.get("score_delta") or 0)
    if is_public_surface_path(path):
        score += 2
    if kind == "doc" and not same_owner:
        score -= 3
    return max(1, score)


def scope_path_prefixes(write_scope: list[str]) -> list[str]:
    """Derive advisory path prefixes from task write scopes.

    This is intentionally project-neutral. It strips glob syntax and keeps the
    most specific path anchors so reuse probes prefer files inside the declared
    implementation boundary over sibling modules that merely share generic
    tokens like ``app`` or ``click``.
    """

    prefixes: list[str] = []
    for raw in write_scope:
        text = str(raw or "").replace("\\", "/").strip().lstrip("./")
        if not text:
            continue
        glob_indexes = [index for index in (text.find("*"), text.find("?"), text.find("[")) if index >= 0]
        if glob_indexes:
            text = text[: min(glob_indexes)].rstrip("/")
        if text.endswith("/"):
            text = text.rstrip("/")
        if not text:
            continue
        value = text.rstrip("/")
        if value and value != "." and value not in prefixes:
            prefixes.append(value)
    return sorted(prefixes, key=lambda item: (-len(item.split("/")), item))[:24]


def path_prefix_affinity(path: str, prefixes: list[str]) -> dict[str, Any]:
    if not prefixes:
        return {"relation": "none", "score_delta": 0}
    path_parts = path.split("/")
    best_relation = "none"
    best_prefix = ""
    best_common = 0
    for prefix in prefixes:
        cleaned = prefix.rstrip("/")
        if path == cleaned or path.startswith(cleaned + "/"):
            return {
                "relation": "inside_write_scope",
                "prefix": cleaned,
                "common_depth": len(cleaned.split("/")),
                "score_delta": 8,
            }
        prefix_parts = cleaned.split("/")
        common = common_prefix_depth(path_parts, prefix_parts)
        if common > best_common:
            best_common = common
            best_prefix = cleaned
    score_delta = 0
    if best_common >= 3:
        best_relation = "near_boundary"
        score_delta = 1
    if best_prefix and sibling_drift(path_parts, best_prefix.split("/"), best_common):
        best_relation = "sibling_outside_write_scope"
        score_delta = -6
    return {
        "relation": best_relation,
        "prefix": best_prefix,
        "common_depth": best_common,
        "score_delta": score_delta,
    }


def common_prefix_depth(left: list[str], right: list[str]) -> int:
    depth = 0
    for l_item, r_item in zip(left, right, strict=False):
        if l_item != r_item:
            break
        depth += 1
    return depth


def sibling_drift(path_parts: list[str], prefix_parts: list[str], common_depth: int) -> bool:
    if common_depth < 3:
        return False
    if common_depth >= len(prefix_parts):
        return False
    if common_depth >= len(path_parts):
        return False
    return path_parts[common_depth] != prefix_parts[common_depth]


def is_public_surface_path(path: str) -> bool:
    surface_parts = ("contract", "contracts", "sdk", "api", "index", "__init__", "registry", "adapter")
    parts = path.lower().replace("\\", "/").split("/")
    return any(part in surface_parts or Path(part).stem in surface_parts for part in parts)


def public_surface_matches(
    index: dict[str, Any],
    lexical_matches: list[dict[str, Any]],
    *,
    preferred_owners: list[str] | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    owner_set = {str(item) for item in (preferred_owners or []) if str(item)}
    risk = index.get("risk", {}) if isinstance(index.get("risk"), dict) else {}
    for item in lexical_matches:
        path = str(item.get("path") or "")
        if not is_public_surface_path(path):
            continue
        owner = str(item.get("owner") or "")
        same_owner = bool(owner_set and owner in owner_set)
        if owner_set and str(item.get("kind") or "") == "doc" and not same_owner:
            continue
        item_risk = risk.get(path, {}) if isinstance(risk.get(path, {}), dict) else {}
        out.append(
            {
                "path": path,
                "tokens": item.get("tokens", []),
                "score": item.get("score", 0),
                "raw_score": item.get("raw_score", 0),
                "same_owner": same_owner,
                "owner": owner,
                "layer": item.get("layer", ""),
                "fan_in": item_risk.get("fan_in", 0),
                "fan_out": item_risk.get("fan_out", 0),
                "high_coupling": item_risk.get("high_coupling", False),
            }
        )
    return sorted(
        out,
        key=lambda item: (
            not bool(item.get("same_owner")),
            -int(item.get("score") or 0),
            -int(item.get("fan_in") or 0),
            str(item.get("path") or ""),
        ),
    )[:12]


def module_boundary_summary(index: dict[str, Any], changed: list[str], impact_set: list[str]) -> dict[str, Any]:
    owners: dict[str, int] = {}
    layers: dict[str, int] = {}
    node_by_path = {
        str(item.get("path") or ""): item
        for item in index.get("nodes", [])
        if isinstance(item, dict)
    }
    for path in sorted(set(changed + as_list(impact_set))):
        node = node_by_path.get(path, {})
        owner = str(node.get("owner") or path.split("/", 1)[0] or "root")
        layer = str(node.get("layer") or "unknown")
        owners[owner] = owners.get(owner, 0) + 1
        layers[layer] = layers.get(layer, 0) + 1
    return {
        "owners": dict(sorted(owners.items())),
        "layers": dict(sorted(layers.items())),
        "guidance": "Prefer stable public interfaces across owners/layers; avoid direct internal imports across module owners.",
    }


def positioning_snapshot(root: Path, config: dict[str, Any], extra_docs: list[str]) -> dict[str, Any]:
    configured = config_get(config, "autopilot.positioning_docs", [])
    values = []
    if isinstance(configured, list):
        values.extend(str(item) for item in configured)
    values.extend(extra_docs)
    if not values:
        values = ["README.md"]
    deduped: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in deduped:
            deduped.append(text)
    values = deduped
    docs = []
    workspace = resolve_workspace_path(root, config, "workspace.target")
    for value in values:
        path, resolved_from = resolve_positioning_doc(root, workspace, value)
        item = {
            "path": str(path),
            "exists": path.exists(),
            "sha256": "",
            "preview": "",
            "resolved_from": resolved_from,
        }
        if path.exists() and path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            item["sha256"] = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:16]
            item["preview"] = " ".join(text.split())[:500]
        docs.append(item)
    return {
        "status": "ok",
        "docs": docs,
        "guidance": [
            "Check each wave against these positioning docs before expanding scope.",
            "Stop or split when implementation drifts into project-specific shortcuts or violates stated architecture.",
        ],
    }


def resolve_positioning_doc(root: Path, workspace: Path, value: str) -> tuple[Path, str]:
    """Resolve positioning docs project-neutrally.

    Relative docs usually describe the target workspace.  Older configs used
    OrchX-root-relative paths, so keep that as a fallback for compatibility.
    """

    text = str(value or "").strip()
    raw = Path(text).expanduser()
    if raw.is_absolute():
        return raw.resolve(strict=False), "absolute"
    workspace_path = (workspace / raw).resolve(strict=False)
    if workspace_path.exists():
        return workspace_path, "workspace"
    root_path = resolve_path(root, text)
    if root_path.exists():
        return root_path, "orchx_root"
    return workspace_path, "workspace_missing"


def build_verification_preflight(workspace: Path, tasks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Check obvious verification-command prerequisites before spending worker time.

    This is intentionally narrow and project-neutral.  It only validates npm
    scripts/executables because those failures are deterministic and cheap to
    classify before dispatch.
    """

    items: list[dict[str, Any]] = []
    blocked_task_ids: list[str] = []
    for task_id, task in tasks.items():
        task_items = []
        for command in as_list(task.get("affected_tests")):
            task_items.extend(check_verification_command(workspace, task, command))
        task_blocked = any(item.get("blocked") for item in task_items)
        if task_blocked:
            blocked_task_ids.append(task_id)
        items.append(
            {
                "task_id": task_id,
                "status": "blocked" if task_blocked else "ok",
                "checks": task_items,
            }
        )
    return {
        "status": "blocked" if blocked_task_ids else "ok",
        "blocked_task_ids": blocked_task_ids,
        "items": items,
    }


def check_verification_command(workspace: Path, task: dict[str, Any], command: str) -> list[dict[str, Any]]:
    cwd, shell_command = command_cwd_and_body(workspace, command)
    npm_checks = npm_script_invocations(shell_command)
    if not npm_checks:
        return []
    package_json = cwd / "package.json"
    package_writable = task_can_modify_package_json(task, cwd, workspace)
    if not package_json.exists():
        return [
            {
                "command": command,
                "cwd": str(cwd),
                "kind": "npm_package",
                "status": "missing_package_json",
                "blocked": not package_writable,
                "detail": "npm verification command has no package.json in its working directory",
            }
        ]
    try:
        package = json.loads(package_json.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return [
            {
                "command": command,
                "cwd": str(cwd),
                "kind": "npm_package",
                "status": "invalid_package_json",
                "blocked": True,
                "detail": str(exc),
            }
        ]
    scripts = package.get("scripts") if isinstance(package.get("scripts"), dict) else {}
    checks = []
    for script_name in npm_checks:
        script = str(scripts.get(script_name) or "")
        if not script:
            checks.append(
                {
                    "command": command,
                    "cwd": str(cwd),
                    "kind": "npm_script",
                    "script": script_name,
                    "status": "missing_script",
                    "blocked": not package_writable,
                    "detail": f"package.json does not define script {script_name!r}",
                }
            )
            continue
        executable = script_executable(script)
        if executable and executable_needs_node_modules(executable) and not executable_available(cwd, executable):
            checks.append(
                {
                    "command": command,
                    "cwd": str(cwd),
                    "kind": "npm_script_executable",
                    "script": script_name,
                    "executable": executable,
                    "status": "missing_executable",
                    "blocked": not package_writable,
                    "detail": f"script {script_name!r} invokes {executable!r}, but it is not available in node_modules/.bin or PATH",
                }
            )
            continue
        checks.append(
            {
                "command": command,
                "cwd": str(cwd),
                "kind": "npm_script",
                "script": script_name,
                "status": "ok",
                "blocked": False,
                "detail": "script is declared and executable preflight passed",
            }
        )
    return checks


def command_cwd_and_body(workspace: Path, command: str) -> tuple[Path, str]:
    match = re.match(r"^\s*cd\s+(.+?)\s+&&\s+(.+)$", str(command or ""), re.S)
    if not match:
        return workspace, str(command or "")
    cd_text = match.group(1).strip()
    try:
        parts = shlex.split(cd_text)
    except ValueError:
        parts = [cd_text]
    target = Path(parts[0]).expanduser() if parts else workspace
    cwd = target.resolve(strict=False) if target.is_absolute() else (workspace / target).resolve(strict=False)
    return cwd, match.group(2).strip()


def npm_script_invocations(command: str) -> list[str]:
    scripts: list[str] = []
    for match in re.finditer(r"(?:^|[;&|]\s*)npm\s+run\s+([A-Za-z0-9:_-]+)", command):
        script = match.group(1)
        if script not in scripts:
            scripts.append(script)
    if re.search(r"(?:^|[;&|]\s*)npm\s+test(?:\s|$)", command) and "test" not in scripts:
        scripts.append("test")
    return scripts


def task_can_modify_package_json(task: dict[str, Any], cwd: Path, workspace: Path) -> bool:
    package_path = cwd / "package.json"
    try:
        rel = package_path.resolve(strict=False).relative_to(workspace.resolve(strict=False)).as_posix()
    except ValueError:
        rel = str(package_path)
    scopes = [*as_list(task.get("write_scope")), *as_list(task.get("new_write_scope"))]
    normalized = {scope.strip().replace("\\", "/").lstrip("./") for scope in scopes}
    return "package.json" in normalized or rel in normalized or any(scope.endswith("/package.json") for scope in normalized)


def script_executable(script: str) -> str:
    try:
        parts = shlex.split(script)
    except ValueError:
        parts = str(script).split()
    while parts and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", parts[0]):
        parts.pop(0)
    return parts[0] if parts else ""


def executable_needs_node_modules(executable: str) -> bool:
    if not executable or "/" in executable:
        return False
    return executable not in {"node", "bash", "sh", "python", "python3", "npm", "npx", "pnpm", "yarn"}


def executable_available(cwd: Path, executable: str) -> bool:
    local = cwd / "node_modules" / ".bin" / executable
    return local.exists() or shutil.which(executable) is not None


def run_browser_smoke_commands(
    workspace: Path,
    commands: list[str],
    *,
    timeout: float,
    env: dict[str, str],
) -> list[dict[str, Any]]:
    results = []
    for command in commands:
        started = now_iso()
        completed = subprocess.run(
            command,
            cwd=workspace,
            shell=True,
            text=True,
            capture_output=True,
            timeout=max(1.0, timeout),
            check=False,
            env=env,
        )
        results.append(
            {
                "command": command,
                "started_at": started,
                "completed_at": now_iso(),
                "exit_code": completed.returncode,
                "output_tail": compact_output(completed.stdout, completed.stderr),
            }
        )
    return results


def run_click_verifier_agent(
    workspace: Path,
    commands: list[str],
    *,
    timeout: float,
    env: dict[str, str],
    agent_name: str = "browser-click-verifier",
    test_account: dict[str, Any] | None = None,
    max_retries: int = 0,
    retry_delay_seconds: float = 0.0,
    preflight_urls: list[str] | None = None,
    preflight_timeout_seconds: float = 30.0,
    preflight_interval_seconds: float = 1.0,
) -> dict[str, Any]:
    """Run post-iteration click verification through a dedicated browser agent."""

    account = normalize_click_verifier_account(test_account or {}, env)
    run_env = dict(env)
    run_env["ORCHX_CLICK_VERIFIER_AGENT"] = agent_name
    if account.get("email"):
        run_env.setdefault("ORCHX_CLICK_TEST_EMAIL", str(account["email"]))
    if account.get("username"):
        run_env.setdefault("ORCHX_CLICK_TEST_USERNAME", str(account["username"]))
    if account.get("password"):
        run_env.setdefault("ORCHX_CLICK_TEST_PASSWORD", str(account["password"]))

    attempts: list[dict[str, Any]] = []
    retries = max(0, int(max_retries))
    total_attempts = 1 + retries
    results: list[dict[str, Any]] = []
    preflight: list[dict[str, Any]] = []
    urls = [str(item).strip() for item in (preflight_urls or []) if str(item).strip()]
    status = "skipped"
    if commands:
        for attempt in range(1, total_attempts + 1):
            if urls:
                preflight = run_click_verifier_preflight(
                    urls,
                    timeout_seconds=preflight_timeout_seconds,
                    interval_seconds=preflight_interval_seconds,
                    env=run_env,
                )
                if any(not bool(item.get("ok")) for item in preflight):
                    attempts.append(
                        {
                            "attempt": attempt,
                            "status": "preflight_failed",
                            "preflight": preflight,
                            "results": [],
                            "completed_at": now_iso(),
                        }
                    )
                    status = "failed"
                    results = []
                    if attempt >= total_attempts:
                        break
                    if retry_delay_seconds > 0:
                        time.sleep(float(retry_delay_seconds))
                    continue
            results = run_browser_smoke_commands(workspace, commands, timeout=timeout, env=run_env)
            attempt_status = "ok" if results and all(int(item.get("exit_code") or 0) == 0 for item in results) else "failed"
            attempts.append(
                {
                    "attempt": attempt,
                    "status": attempt_status,
                    "preflight": preflight,
                    "results": results,
                    "completed_at": now_iso(),
                }
            )
            status = attempt_status
            if attempt_status == "ok" or attempt >= total_attempts:
                break
            if retry_delay_seconds > 0:
                time.sleep(float(retry_delay_seconds))
    return {
        "agent": agent_name,
        "status": status,
        "workspace": str(workspace),
        "test_account": mask_click_verifier_account(account),
        "commands": list(commands),
        "max_retries": retries,
        "retry_delay_seconds": max(0.0, float(retry_delay_seconds)),
        "preflight_urls": urls,
        "preflight_timeout_seconds": max(0.0, float(preflight_timeout_seconds)),
        "preflight_interval_seconds": max(0.0, float(preflight_interval_seconds)),
        "preflight": preflight,
        "retry_count": max(0, len(attempts) - 1),
        "attempts": attempts,
        "results": results,
        "completed_at": now_iso(),
    }


def run_click_verifier_preflight(
    urls: list[str],
    *,
    timeout_seconds: float,
    interval_seconds: float,
    env: dict[str, str],
) -> list[dict[str, Any]]:
    """Wait for externally managed browser-test services before clicking.

    This is optional because many project-owned verifier commands start their
    own backend/frontend processes. When configured, preflight failures are
    reported separately from browser assertion failures.
    """

    return [
        wait_for_preflight_url(
            url,
            timeout_seconds=max(0.0, float(timeout_seconds)),
            interval_seconds=max(0.01, float(interval_seconds)),
            env=env,
        )
        for url in urls
        if str(url).strip()
    ]


ENV_DEFAULT_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}")
ENV_BRACED_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
ENV_BARE_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


def expand_env_template(value: str, env: dict[str, str]) -> str:
    """Expand common env placeholders without invoking a shell."""

    text = str(value or "")
    text = ENV_DEFAULT_RE.sub(lambda match: env.get(match.group(1), "") or match.group(2), text)
    text = ENV_BRACED_RE.sub(lambda match: env.get(match.group(1), ""), text)
    text = ENV_BARE_RE.sub(lambda match: env.get(match.group(1), ""), text)
    return text


def wait_for_preflight_url(
    url: str,
    *,
    timeout_seconds: float,
    interval_seconds: float,
    env: dict[str, str],
) -> dict[str, Any]:
    expanded_url = expand_env_template(url, env)
    timeout_seconds = max(0.0, float(timeout_seconds))
    interval_seconds = max(0.01, float(interval_seconds))
    deadline = time.monotonic() + timeout_seconds
    attempts = 0
    last_error = ""
    last_status: int | None = None
    started_at = now_iso()

    while True:
        attempts += 1
        remaining = max(0.0, deadline - time.monotonic())
        request_timeout = max(0.05, min(2.0, remaining if remaining > 0 else timeout_seconds or 0.05))
        try:
            probe = request.Request(expanded_url, method="GET")
            with request.urlopen(probe, timeout=request_timeout) as response:
                last_status = int(response.getcode())
                if 200 <= last_status < 400:
                    return {
                        "url": expanded_url,
                        "ok": True,
                        "status_code": last_status,
                        "attempts": attempts,
                        "started_at": started_at,
                        "completed_at": now_iso(),
                    }
                last_error = f"http_status={last_status}"
        except error.HTTPError as exc:
            last_status = int(exc.code)
            last_error = f"http_status={last_status}"
        except Exception as exc:  # noqa: BLE001 - diagnostics must preserve the concrete failure
            last_error = f"{type(exc).__name__}: {exc}"

        if time.monotonic() >= deadline:
            return {
                "url": expanded_url,
                "ok": False,
                "status_code": last_status,
                "attempts": attempts,
                "error": last_error or "timeout",
                "started_at": started_at,
                "completed_at": now_iso(),
            }
        time.sleep(min(interval_seconds, max(0.0, deadline - time.monotonic())))


def normalize_click_verifier_account(account: dict[str, Any], env: dict[str, str]) -> dict[str, str]:
    email = str(account.get("email") or env.get("ORCHX_CLICK_TEST_EMAIL") or "").strip()
    username = str(account.get("username") or env.get("ORCHX_CLICK_TEST_USERNAME") or "").strip()
    password = str(account.get("password") or env.get("ORCHX_CLICK_TEST_PASSWORD") or "")
    return {"email": email, "username": username, "password": password}


def mask_click_verifier_account(account: dict[str, str]) -> dict[str, Any]:
    password = account.get("password") or ""
    return {
        "email": account.get("email", ""),
        "username": account.get("username", ""),
        "password_set": bool(password),
    }


def compact_output(stdout: str, stderr: str, limit: int = 800) -> str:
    text = "\n".join(part.strip() for part in (stdout, stderr) if part and part.strip())
    text = " ".join(text.split())
    return (text or "no output")[-limit:]
