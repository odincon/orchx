"""Bounded worker context packs and auditable context requests."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.execution.packet_support import load_or_refresh_shadow_index
from orchx.execution.path_refs import PathRefError, path_ref, path_ref_values, resolve_path_ref
from orchx.knowledge.shadow import context_for_task
from orchx.planning.task_cards import find_task_payload
from orchx.shared.common import as_list, load_config, repo_root, resolve_workspace_path, safe_name


CONTEXT_PACK_VERSION = "0.1-orchx-context-pack"
CONTEXT_REQUEST_VERSION = "0.1-orchx-context-request"
CONTROL_DENY_PREFIXES = (
    ".claude/",
    ".codex/",
    ".ssh/",
)
CONTROL_DENY_NAMES = {
    "state/tasks.json",
    "config.toml",
    ".claude",
    ".codex",
    ".ssh",
    "Desktop",
    "Downloads",
}


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def task_attempt(task: dict[str, Any]) -> int:
    try:
        return max(1, int(task.get("attempt") or 1))
    except (TypeError, ValueError):
        return 1


def sha256_file(path: Path, max_bytes: int = 2_000_000) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        remaining = max_bytes
        while remaining > 0:
            chunk = handle.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def context_root(root: Path, task_id: str, attempt: int) -> Path:
    return root / "state" / "runs" / safe_name(task_id) / str(attempt) / "capsule"


def context_request_root(root: Path, task_id: str, attempt: int) -> Path:
    return root / "state" / "context-requests" / safe_name(task_id) / str(attempt)


def context_pack_path(root: Path, task_id: str, attempt: int, request_id: str = "initial") -> Path:
    suffix = "context_pack.json" if request_id == "initial" else f"context_pack-{safe_name(request_id)}.json"
    return context_root(root, task_id, attempt) / suffix


def normalize_surface_path(value: Any) -> str:
    raw = value.get("path") if isinstance(value, dict) else value
    text = str(raw or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def forbidden_surface_reason(raw: Any, *, root: Path, config: dict[str, Any], workspace: Path) -> str:
    try:
        resolved, ref = resolve_path_ref(root, config, raw)
    except PathRefError as exc:
        return str(exc)
    text = normalize_surface_path(ref)
    if not text:
        return "empty_path"
    if ref["base"] == "absolute":
        try:
            resolved.relative_to(workspace.resolve(strict=False))
        except ValueError:
            return "absolute_path_outside_workspace"
        text = resolved.relative_to(workspace.resolve(strict=False)).as_posix()
    if ref["base"] == "orchx_root":
        normalized = text.lstrip("./")
        if normalized == "config.toml" or normalized == "state" or normalized.startswith("state/"):
            return "control_or_provider_private_surface"
    parts = [part for part in text.split("/") if part]
    if text in CONTROL_DENY_NAMES or any(part in CONTROL_DENY_NAMES for part in parts):
        return "control_or_provider_private_surface"
    if any(text.startswith(prefix) for prefix in CONTROL_DENY_PREFIXES):
        return "control_or_provider_private_surface"
    if ".." in parts:
        return "parent_traversal"
    return ""


def resolve_workspace_candidates(
    root: Path,
    config: dict[str, Any],
    pattern: Any,
    *,
    limit: int = 12,
) -> tuple[dict[str, str], Path, list[Path]]:
    resolved, ref = resolve_path_ref(root, config, pattern)
    text = normalize_surface_path(ref)
    if not text:
        return ref, resolved, []
    owner = resolved
    while any(char in owner.name for char in "*?["):
        owner = owner.parent
    base_root = resolved
    if ref["base"] == "workspace":
        base_root = resolve_workspace_path(root, config, "workspace.target")
    elif ref["base"] == "orchx_root":
        base_root = root.resolve(strict=False)
    elif ref["base"] == "absolute":
        base_root = resolved.parent
    if any(char in text for char in "*?["):
        relative_pattern = text if ref["base"] != "absolute" else resolved.name
        return ref, base_root, [path for path in sorted(base_root.glob(relative_pattern))[:limit] if path.is_file()]
    return ref, base_root, [resolved]


def preview_file(path: Path, *, max_bytes: int = 4_000) -> str:
    try:
        data = path.read_bytes()[:max_bytes]
    except OSError:
        return ""
    if b"\0" in data:
        return ""
    return data.decode("utf-8", errors="replace")


def stat_candidate(base_root: Path, path: Path, *, base: str) -> dict[str, Any]:
    try:
        rel = path.resolve(strict=False).relative_to(base_root.resolve(strict=False)).as_posix()
    except ValueError:
        rel = path.name
    try:
        stat = path.stat()
    except OSError:
        return {"path": rel, "exists": False}
    item = {
        "path": rel,
        "base": base,
        "exists": path.is_file(),
        "size": int(stat.st_size),
        "sha256_head": sha256_file(path) if path.is_file() else "",
    }
    if path.is_file() and stat.st_size <= 80_000 and path.suffix.lower() in {".py", ".js", ".jsx", ".ts", ".tsx", ".md", ".json", ".toml", ".sh"}:
        item["preview"] = preview_file(path)
    return item


def unique(values: list[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for value in values:
        try:
            ref = path_ref(value)
        except PathRefError:
            ref = {"path": normalize_surface_path(value), "base": "workspace"}
        key = (ref["base"], ref["path"])
        if ref["path"] and key not in seen:
            seen.add(key)
            out.append(ref)
    return out


def shadow_context_summary(root: Path, config: dict[str, Any], task: dict[str, Any], role: str) -> dict[str, Any]:
    try:
        index = load_or_refresh_shadow_index(root, config, None)
        context = context_for_task(index, task, role=role)
    except RuntimeError as exc:
        return {"available": False, "error": str(exc)}
    return {
        "available": True,
        "revision": str(context.get("shadow_revision") or index.get("revision") or ""),
        "read_scope": as_list(context.get("read_scope"))[:30],
        "impact_set": as_list(context.get("impact_set"))[:30],
        "affected_tests": as_list(context.get("affected_tests"))[:30],
        "dependency_context": context.get("dependency_context", [])[:30]
        if isinstance(context.get("dependency_context"), list)
        else [],
        "provenance": {
            "kind": "derived_shadow_context",
            "raw_index_not_exposed": True,
        },
    }


def build_context_pack(
    root: Path,
    task_id: str,
    *,
    role: str = "executor",
    request_type: str = "initial",
    requested_paths: list[str] | None = None,
    reason: str = "",
    request_id: str = "initial",
) -> dict[str, Any]:
    config = load_config(root)
    task = find_task_payload(root, task_id)
    attempt = task_attempt(task)
    workspace = resolve_workspace_path(root, config, "workspace.target").resolve()
    shadow = shadow_context_summary(root, config, task, role)
    task_paths = unique(
        [
            *path_ref_values(task.get("write_scope")),
            *path_ref_values(task.get("read_scope")),
            *as_list(shadow.get("read_scope")),
            *as_list(shadow.get("impact_set")),
            *as_list(shadow.get("affected_tests")),
            *(requested_paths or []),
        ]
    )

    denied: list[dict[str, str]] = []
    allowed_patterns: list[dict[str, str]] = []
    artifacts: list[dict[str, Any]] = []
    seen_artifacts: set[str] = set()
    for raw in task_paths:
        reason_text = forbidden_surface_reason(raw, root=root, config=config, workspace=workspace)
        if reason_text:
            denied.append({"path": normalize_surface_path(raw), "base": str(raw.get("base") if isinstance(raw, dict) else "workspace"), "reason": reason_text})
            continue
        allowed_patterns.append(raw)
        ref, base_root, candidates = resolve_workspace_candidates(root, config, raw)
        for candidate in candidates:
            key = candidate.resolve(strict=False).as_posix()
            if key in seen_artifacts:
                continue
            seen_artifacts.add(key)
            artifacts.append(stat_candidate(base_root, candidate, base=ref["base"]))

    task_packet = {
        "task_id": task_id,
        "attempt": attempt,
        "title": str(task.get("title") or ""),
        "lane": str(task.get("lane") or ""),
        "goal": str(task.get("goal") or ""),
        "acceptance": as_list(task.get("acceptance")),
        "write_scope": as_list(task.get("write_scope")),
        "read_scope": as_list(task.get("read_scope")),
        "forbidden_scope": as_list(task.get("forbidden_scope")),
        "affected_tests": as_list(task.get("affected_tests")),
    }
    return {
        "version": CONTEXT_PACK_VERSION,
        "task_id": task_id,
        "attempt": attempt,
        "role": role,
        "request_id": request_id,
        "request_type": request_type,
        "reason": reason,
        "generated_at": now_iso(),
        "policy": {
            "surface": "worker_bounded",
            "raw_tasks_json_exposed": False,
            "provider_memory_exposed": False,
            "raw_shadow_index_exposed": False,
        },
        "task": task_packet,
        "read_surface": {
            "workspace_root_alias": "$WORKSPACE",
            "allowed_patterns": allowed_patterns,
            "denied_paths": denied,
        },
        "verification": {
            "affected_tests": as_list(task.get("affected_tests")),
            "shadow_affected_tests": as_list(shadow.get("affected_tests")),
            "commands_are_not_read_surface": True,
        },
        "artifacts": artifacts,
        "shadow": shadow,
        "provenance": {
            "task_packet_hash": sha256_text(json.dumps(task_packet, ensure_ascii=False, sort_keys=True)),
            "generated_by": "orchx.context_broker",
        },
    }


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def persist_context_pack(root: Path, task_id: str, pack: dict[str, Any], *, request_id: str = "initial") -> Path:
    attempt = int(pack.get("attempt") or 1)
    path = context_pack_path(root, task_id, attempt, request_id=request_id)
    write_json(path, pack)
    return path


def record_context_request(
    root: Path,
    task_id: str,
    *,
    role: str,
    request_type: str,
    requested_paths: list[str],
    reason: str,
) -> dict[str, Any]:
    task = find_task_payload(root, task_id)
    attempt = task_attempt(task)
    request_id = safe_name(f"{datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%S.%fZ')}-{request_type or 'context'}")
    pack = build_context_pack(
        root,
        task_id,
        role=role,
        request_type=request_type,
        requested_paths=requested_paths,
        reason=reason,
        request_id=request_id,
    )
    pack_path = persist_context_pack(root, task_id, pack, request_id=request_id)
    denied = pack.get("read_surface", {}).get("denied_paths", [])
    request = {
        "version": CONTEXT_REQUEST_VERSION,
        "task_id": task_id,
        "attempt": attempt,
        "request_id": request_id,
        "role": role,
        "request_type": request_type,
        "reason": reason,
        "requested_paths": requested_paths,
        "status": "generated_with_denials" if denied else "generated",
        "denied_paths": denied,
        "context_pack": str(pack_path.relative_to(root)),
        "context_pack_sha256": sha256_file(pack_path),
        "generated_at": now_iso(),
    }
    write_json(context_request_root(root, task_id, attempt) / f"{request_id}.json", request)
    return request


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build bounded OrchX worker context packs.")
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)

    pack_parser = sub.add_parser("pack")
    pack_parser.add_argument("--task-id", required=True)
    pack_parser.add_argument("--role", default="executor")
    pack_parser.add_argument("--request-type", default="initial")
    pack_parser.add_argument("--request-id", default="initial")
    pack_parser.add_argument("--reason", default="")
    pack_parser.add_argument("--path", action="append", default=[])
    pack_parser.add_argument("--output", default="")
    pack_parser.add_argument("--json", action="store_true")

    request_parser = sub.add_parser("request")
    request_parser.add_argument("--task-id", required=True)
    request_parser.add_argument("--role", default="executor")
    request_parser.add_argument("--request-type", default="dependency_context")
    request_parser.add_argument("--reason", required=True)
    request_parser.add_argument("--path", action="append", default=[])
    request_parser.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    root = repo_root(args.root)
    if args.command == "pack":
        payload = build_context_pack(
            root,
            args.task_id,
            role=args.role,
            request_type=args.request_type,
            requested_paths=list(args.path or []),
            reason=args.reason,
            request_id=args.request_id,
        )
        if args.output:
            write_json((root / args.output).resolve() if not Path(args.output).is_absolute() else Path(args.output), payload)
        if args.json or not args.output:
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    result = record_context_request(
        root,
        args.task_id,
        role=args.role,
        request_type=args.request_type,
        requested_paths=list(args.path or []),
        reason=args.reason,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) if args.json else result["context_pack"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
