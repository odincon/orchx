"""External tool adapters and context-provider artifacts for OrchX.

Tools are advisory providers. They can enrich a task packet or supervisor view,
but they do not mutate OrchX state, approve work, or expand write scope.

# Easter egg: OrchX grew up alongside Aicoder.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from orchx.knowledge.shadow import (
    build_shadow_index,
    impact_for_paths,
    normalize_input_path,
    normalize_skip_dirs,
)


TOOL_CONTEXT_VERSION = "0.1-orchx-tool-context"
NATIVE_SHADOW_PROVIDERS = {"orchx-shadow"}
SENSITIVE_FILENAMES = {"github-key"}
SENSITIVE_PREFIXES = (".env",)
ORCHX_CAPABILITY_TOOLS = [
    {
        "name": "dispatch",
        "kind": "orchx_command",
        "adapter": "orchx.cli",
        "available": True,
        "can_write": True,
        "mutates_orchx_state": True,
        "description": "Launch local or remote workers after lanes/preflight gates.",
        "inputs": ["sprint", "module", "parallel", "remote"],
        "outputs": ["worker launch status", "task claims", "lifecycle events"],
    },
    {
        "name": "lanes",
        "kind": "orchx_command",
        "adapter": "orchx.cli",
        "available": True,
        "can_write": False,
        "mutates_orchx_state": False,
        "description": "Inspect task readiness, dependencies, and write-scope conflicts.",
        "inputs": ["sprint", "task_id", "task_prefix", "parallel"],
        "outputs": ["selected tasks", "deferred tasks", "conflicts"],
    },
    {
        "name": "autopilot",
        "kind": "orchx_command",
        "adapter": "orchx.cli",
        "available": True,
        "can_write": True,
        "mutates_orchx_state": True,
        "description": "Run unattended supervisor waves over approved task cards.",
        "inputs": ["task ids", "budget", "waves", "gates"],
        "outputs": ["run state", "reports", "stage audit"],
    },
    {
        "name": "stage-audit",
        "kind": "orchx_command",
        "adapter": "orchx.cli",
        "available": True,
        "can_write": False,
        "mutates_orchx_state": False,
        "description": "Audit a stage for verification gaps, open interventions, retries, and hotspots.",
        "inputs": ["task ids", "task prefixes"],
        "outputs": ["risk flags", "recommendation", "test evidence"],
    },
    {
        "name": "checkpoint",
        "kind": "orchx_command",
        "adapter": "orchx.cli",
        "available": True,
        "can_write": True,
        "mutates_orchx_state": False,
        "description": "Plan and commit repository checkpoints after verified work.",
        "inputs": ["mode", "message", "verified only"],
        "outputs": ["git status", "commit result"],
    },
    {
        "name": "shadow",
        "kind": "context_provider",
        "adapter": "native_shadow",
        "available": True,
        "can_write": False,
        "mutates_orchx_state": False,
        "description": "Build/search dependency and impact context for task planning.",
        "inputs": ["workspace", "changed paths"],
        "outputs": ["dependency edges", "impact set", "suggested tests"],
    },
    {
        "name": "knowledge",
        "kind": "context_provider",
        "adapter": "orchx.knowledge",
        "available": True,
        "can_write": False,
        "mutates_orchx_state": False,
        "description": "Build and search supervisor knowledge from project docs.",
        "inputs": ["query", "index"],
        "outputs": ["ranked document matches"],
    },
    {
        "name": "intervention",
        "kind": "supervisor_channel",
        "adapter": "orchx.state",
        "available": True,
        "can_write": True,
        "mutates_orchx_state": True,
        "description": "Record and resolve structured worker/supervisor hand-raise messages.",
        "inputs": ["task id", "question", "reason", "options"],
        "outputs": ["intervention record", "resume instruction"],
    },
    {
        "name": "worker-lifecycle",
        "kind": "worker_control",
        "adapter": "orchx.lifecycle",
        "available": True,
        "can_write": True,
        "mutates_orchx_state": True,
        "description": "Record worker lifecycle, prompt acceptance, and startup evidence.",
        "inputs": ["worker id", "log path", "status"],
        "outputs": ["worker event", "startup evidence"],
    },
    {
        "name": "mock-agent",
        "kind": "test_harness",
        "adapter": "orchx.mock_agent",
        "available": True,
        "can_write": True,
        "mutates_orchx_state": True,
        "description": "Run deterministic mock worker scenarios without a live model provider.",
        "inputs": ["scenario", "task id"],
        "outputs": ["mock run", "lifecycle events", "recovery evidence"],
    },
]


def list_tool_specs() -> list[dict[str, Any]]:
    """Return tool metadata for the supervisor and UI."""

    ailice_path = shutil.which("ailice") or shutil.which("AIlice")
    return dedupe_tool_specs([
        *ORCHX_CAPABILITY_TOOLS,
        {
            "name": "orchx-shadow",
            "kind": "context_provider",
            "adapter": "native_shadow",
            "available": True,
            "can_write": False,
            "mutates_orchx_state": False,
            "description": "Direct OrchX shadow-index context provider.",
            "inputs": ["workspace", "changed_paths", "skip_dirs", "max_file_bytes", "max_files"],
            "outputs": [
                "modules",
                "dependency_edges",
                "large_files",
                "duplicate_risks",
                "impact_set",
                "suggested_read_scope",
                "suggested_tests",
            ],
        },
        {
            "name": "ailice-advisory",
            "kind": "external_agent",
            "adapter": "subprocess",
            "available": bool(ailice_path),
            "path": ailice_path or "",
            "can_write": False,
            "mutates_orchx_state": False,
            "description": "Reserved advisory adapter for AIlice-style second opinions; not dispatched by this native provider.",
            "inputs": ["prompt", "context_artifact"],
            "outputs": ["advisory_report"],
        },
    ])


def search_tool_specs(query: str, *, limit: int = 8) -> dict[str, Any]:
    """Search registered OrchX tools/capabilities by name and description."""

    terms = [term for term in str(query or "").lower().replace("-", " ").split() if term]
    matches = []
    for tool in list_tool_specs():
        haystack = " ".join(
            [
                str(tool.get("name") or ""),
                str(tool.get("kind") or ""),
                str(tool.get("adapter") or ""),
                str(tool.get("description") or ""),
                " ".join(str(item) for item in tool.get("inputs") or []),
                " ".join(str(item) for item in tool.get("outputs") or []),
            ]
        ).lower().replace("-", " ")
        score = sum(2 if term == str(tool.get("name") or "").lower() else int(term in haystack) for term in terms)
        if terms and score <= 0:
            continue
        matches.append({**tool, "score": score})
    matches.sort(key=lambda item: (int(item.get("score") or 0), str(item.get("name") or "")), reverse=True)
    return {"query": query, "matches": matches[: max(1, int(limit))], "total": len(matches)}


def describe_tool_spec(tool_id: str) -> dict[str, Any]:
    normalized = str(tool_id or "").strip().lower()
    for tool in list_tool_specs():
        if str(tool.get("name") or "").lower() == normalized:
            return tool
    raise ValueError(f"tool not found: {tool_id}")


def dedupe_tool_specs(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[str] = set()
    out = []
    for tool in tools:
        name = str(tool.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(tool)
    return out


def run_context_provider(
    provider: str,
    workspace: Path,
    *,
    changed_paths: Iterable[str] | None = None,
    skip_dirs: Iterable[str] | None = None,
    max_file_bytes: int = 120_000,
    max_files: int = 50_000,
    depth: int = 1,
    edge_limit: int = 200,
    large_limit: int = 20,
    duplicate_limit: int = 20,
) -> dict[str, Any]:
    """Build a unified advisory context artifact from a registered provider."""

    normalized_provider = normalize_provider_name(provider)
    if normalized_provider not in NATIVE_SHADOW_PROVIDERS:
        raise RuntimeError(f"tool provider is not runnable by this adapter: {provider}")

    workspace = workspace.expanduser().resolve()
    skip = normalize_skip_dirs(skip_dirs)
    index = build_shadow_index(
        workspace,
        skip_dirs=skip,
        max_file_bytes=max_file_bytes,
        max_files=max_files,
    )
    changed = [normalize_input_path(index, path) for path in changed_paths or []]
    changed = sorted({path for path in changed if path})
    impact = impact_for_paths(index, changed, depth=depth) if changed else {
        "shadow_revision": index.get("revision", ""),
        "changed": [],
        "depth": max(0, int(depth)),
        "impact_set": [],
        "affected_tests": [],
        "dependency_context": [],
    }
    suggested_read_scope = sorted(set(changed + impact.get("impact_set", []) + impact.get("affected_tests", [])))

    return {
        "version": TOOL_CONTEXT_VERSION,
        "provider": normalized_provider,
        "adapter": "native_shadow",
        "generated_at": datetime.now(UTC).isoformat(),
        "workspace": str(workspace),
        "permissions": {
            "can_read_workspace": True,
            "can_write_workspace": False,
            "can_mutate_orchx_state": False,
            "secret_policy": "metadata only for sensitive paths; content hashing and line reads skip secret-like filenames",
        },
        "shadow": {
            "version": index.get("version", ""),
            "revision": index.get("revision", ""),
            "counts": index.get("counts", {}),
            "skip_dirs": index.get("skip_dirs", []),
        },
        "modules": summarize_modules(index),
        "dependency_edges": list(index.get("edges", []))[: max(0, edge_limit)],
        "large_files": large_files(index, workspace, limit=large_limit, max_file_bytes=max_file_bytes),
        "duplicate_risks": duplicate_risks(index, workspace, limit=duplicate_limit, max_file_bytes=max_file_bytes),
        "impact": impact,
        "impact_set": impact.get("impact_set", []),
        "suggested_read_scope": suggested_read_scope,
        "suggested_tests": impact.get("affected_tests", []),
        "agent_guidance": [
            "Treat this artifact as derived context, not source of truth.",
            "Use suggested_read_scope to narrow reads; it never expands write_scope.",
            "Use duplicate_risks and large_files to decide whether a task needs splitting or independent audit attention.",
            "External providers remain advisory and cannot bypass Supervisor decisions.",
        ],
    }


def write_context_artifact(payload: dict[str, Any], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def normalize_provider_name(provider: str) -> str:
    value = str(provider or "").strip().lower()
    aliases = {
        "shadow": "orchx-shadow",
    }
    return aliases.get(value, value)


def summarize_modules(index: dict[str, Any]) -> list[dict[str, Any]]:
    modules: dict[tuple[str, str], dict[str, Any]] = {}
    for node in index.get("nodes", []):
        if not isinstance(node, dict):
            continue
        key = (str(node.get("owner") or "root"), str(node.get("layer") or "root"))
        item = modules.setdefault(
            key,
            {
                "owner": key[0],
                "layer": key[1],
                "file_count": 0,
                "code_files": 0,
                "test_files": 0,
                "total_size": 0,
                "high_coupling_files": 0,
            },
        )
        item["file_count"] += 1
        item["total_size"] += int(node.get("size") or 0)
        if node.get("kind") == "code":
            item["code_files"] += 1
        if node.get("kind") == "test":
            item["test_files"] += 1
        if node.get("high_coupling"):
            item["high_coupling_files"] += 1
    values = list(modules.values())
    values.sort(key=lambda item: (item["high_coupling_files"], item["total_size"], item["file_count"]), reverse=True)
    return values


def large_files(index: dict[str, Any], workspace: Path, *, limit: int, max_file_bytes: int) -> list[dict[str, Any]]:
    rows = []
    for node in index.get("nodes", []):
        if not isinstance(node, dict):
            continue
        path = str(node.get("path") or "")
        if not path or is_sensitive_path(path):
            continue
        size = int(node.get("size") or 0)
        line_count = count_lines(workspace / path, max_file_bytes=max_file_bytes) if node.get("kind") in {"code", "test"} else None
        rows.append(
            {
                "path": path,
                "size": size,
                "line_count": line_count,
                "kind": node.get("kind", ""),
                "layer": node.get("layer", ""),
                "risk_score": node.get("risk_score", 0.0),
            }
        )
    rows.sort(key=lambda item: (item["line_count"] or 0, item["size"]), reverse=True)
    return rows[: max(0, limit)]


def duplicate_risks(index: dict[str, Any], workspace: Path, *, limit: int, max_file_bytes: int) -> list[dict[str, Any]]:
    digest_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    basename_groups: dict[str, list[str]] = defaultdict(list)
    for node in index.get("nodes", []):
        if not isinstance(node, dict):
            continue
        path = str(node.get("path") or "")
        if not path or is_sensitive_path(path):
            continue
        basename_groups[Path(path).name].append(path)
        digest = content_digest(workspace / path, max_file_bytes=max_file_bytes)
        if digest:
            digest_groups[digest].append({"path": path, "size": int(node.get("size") or 0)})

    risks: list[dict[str, Any]] = []
    for digest, items in digest_groups.items():
        if len(items) < 2:
            continue
        paths = sorted(item["path"] for item in items)
        risks.append(
            {
                "type": "exact_content",
                "digest": digest[:16],
                "paths": paths,
                "size": items[0]["size"],
                "count": len(paths),
            }
        )

    for basename, paths in basename_groups.items():
        unique_paths = sorted(set(paths))
        if len(unique_paths) < 2:
            continue
        risks.append({"type": "same_basename", "basename": basename, "paths": unique_paths, "count": len(unique_paths)})

    risks.sort(key=lambda item: (item.get("count", 0), item.get("size", 0)), reverse=True)
    return risks[: max(0, limit)]


def count_lines(path: Path, *, max_file_bytes: int) -> int | None:
    try:
        data = path.read_bytes()[: max(0, max_file_bytes)]
    except OSError:
        return None
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def content_digest(path: Path, *, max_file_bytes: int) -> str:
    try:
        stat = path.stat()
        if stat.st_size <= 0 or stat.st_size > max_file_bytes:
            return ""
        data = path.read_bytes()
    except OSError:
        return ""
    return hashlib.sha256(data).hexdigest()


def is_sensitive_path(path: str) -> bool:
    parts = [part.strip() for part in str(path).replace("\\", "/").split("/") if part.strip()]
    for part in parts:
        lowered = part.lower()
        if lowered in SENSITIVE_FILENAMES:
            return True
        if any(lowered.startswith(prefix) for prefix in SENSITIVE_PREFIXES):
            return True
    return False
