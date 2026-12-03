"""Task scope path preflight helpers.

These checks are intentionally project-neutral.  They validate task-card path
ownership before a worker is launched so workers do not have to guess whether a
path belongs to a nested repo, an aggregation workspace, or OrchX control-plane
state.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchx.execution.path_refs import PathRefError, path_ref_values, resolve_path_ref
from orchx.shared.common import as_list, config_get, normalize_json_list, resolve_path, resolve_workspace_path, resolve_workspace_roots


def build_scope_path_preflight(
    root: Path,
    config: dict[str, Any],
    task_id: str,
    task: dict[str, Any],
) -> dict[str, Any]:
    """Validate declared task-card scope paths against configured roots."""

    write_items = [
        resolve_scope_item(root, config, "write_scope", raw, task=task)
        for raw in path_ref_values(task.get("write_scope"))
    ]
    read_items = [
        resolve_scope_item(root, config, "read_scope", raw, task=task)
        for raw in path_ref_values(task.get("read_scope"))
    ]
    items = [*write_items, *read_items]
    blockers = [item for item in write_items if item.get("blocked")]
    warnings = [item for item in items if item.get("severity") == "warning"]
    status = "blocked" if blockers else "ok"
    return {
        "task_id": task_id,
        "status": status,
        "ok": status == "ok",
        "items": items,
        "blockers": blockers,
        "warnings": warnings,
        "reason": scope_block_reason(blockers),
    }


def resolve_scope_item(
    root: Path,
    config: dict[str, Any],
    field: str,
    raw: Any,
    *,
    task: dict[str, Any],
) -> dict[str, Any]:
    text = str(raw.get("path") if isinstance(raw, dict) else raw or "").strip()
    item: dict[str, Any] = {
        "field": field,
        "path": text,
        "base": "",
        "absolute_path": "",
        "owner_root": "",
        "owner_relative_path": "",
        "exists": False,
        "parent": "",
        "parent_exists": False,
        "classification": "",
        "severity": "ok",
        "blocked": False,
        "detail": "",
    }
    if not text:
        item.update(
            {
                "classification": "empty_scope_entry",
                "severity": "blocker" if field == "write_scope" else "warning",
                "blocked": field == "write_scope",
                "detail": f"{field} contains an empty path entry",
            }
        )
        return item
    if is_placeholder_scope(text):
        item.update({"classification": "placeholder_scope", "severity": "warning", "detail": "placeholder scope ignored"})
        return item

    try:
        path, base = resolve_declared_scope_path(root, config, raw)
    except PathRefError as exc:
        item.update(
            {
                "base": str(raw.get("base") if isinstance(raw, dict) else "workspace"),
                "classification": "invalid_path_ref",
                "severity": "blocker" if field == "write_scope" else "warning",
                "blocked": field == "write_scope",
                "detail": str(exc),
            }
        )
        return item
    item["base"] = base
    item["absolute_path"] = str(path)
    owner = scope_owner(root, config, path)
    item["owner_root"] = owner["root"]
    item["owner_relative_path"] = owner["relative_path"]

    if not owner["allowed"]:
        item.update(
            {
                "classification": "outside_configured_roots",
                "severity": "blocker" if field == "write_scope" else "warning",
                "blocked": field == "write_scope",
                "detail": f"{field} escapes configured workspace/control roots: {text}",
            }
        )
        return item

    if has_glob_pattern(text):
        return classify_glob_scope_item(root, config, item, path, text, field, task, base=base)

    exists = path.exists()
    parent = path if exists and path.is_dir() else path.parent
    item["exists"] = exists
    item["parent"] = str(parent)
    item["parent_exists"] = parent.exists()
    if exists:
        item.update({"classification": "ok", "detail": f"{field} path exists"})
        return item
    if field != "write_scope":
        item.update(
            {
                "classification": "missing_read_scope_path",
                "severity": "warning",
                "detail": f"read_scope path does not exist: {text}",
            }
        )
        return item
    if missing_write_scope_allowed(task, text):
        item.update(
            {
                "classification": "planned_new_write_scope_path",
                "severity": "warning",
                "detail": f"write_scope path is missing but task explicitly allows creating it: {text}",
            }
        )
        return item
    if not parent.exists():
        item.update(
            {
                "classification": "write_scope_parent_missing",
                "severity": "blocker",
                "blocked": True,
                "detail": f"write_scope parent does not exist and creation was not declared: {parent}",
            }
        )
        return item
    item.update(
        {
            "classification": "write_scope_path_missing",
            "severity": "blocker",
            "blocked": True,
            "detail": f"write_scope path does not exist; declare it in allow_missing_write_scope/new_write_scope if this is a new file: {text}",
        }
    )
    return item


def classify_glob_scope_item(
    root: Path,
    config: dict[str, Any],
    item: dict[str, Any],
    path: Path,
    text: str,
    field: str,
    task: dict[str, Any],
    *,
    base: str,
) -> dict[str, Any]:
    owner_root = root.resolve(strict=False) if base == "orchx_root" else resolve_workspace_path(root, config, "workspace.target")
    glob_base, pattern = fixed_glob_base(owner_root, text)
    matches = list(glob_base.glob(pattern)) if glob_base.exists() else []
    item["absolute_path"] = str(path)
    item["parent"] = str(glob_base)
    item["parent_exists"] = glob_base.exists()
    item["exists"] = bool(matches)
    item["match_count"] = len(matches)
    if matches:
        item.update({"classification": "ok", "detail": f"{field} glob matched {len(matches)} path(s)"})
        return item
    if field == "write_scope" and not missing_write_scope_allowed(task, text):
        item.update(
            {
                "classification": "write_scope_glob_no_matches",
                "severity": "blocker",
                "blocked": True,
                "detail": f"write_scope glob matched no files; declare allow_missing_write_scope/new_write_scope if intentional: {text}",
            }
        )
        return item
    item.update(
        {
            "classification": "glob_no_matches",
            "severity": "warning",
            "detail": f"{field} glob matched no files: {text}",
        }
    )
    return item


def resolve_declared_scope_path(root: Path, config: dict[str, Any], raw: Any) -> tuple[Path, str]:
    resolved, ref = resolve_path_ref(root, config, raw)
    return resolved, ref["base"]


def scope_owner(root: Path, config: dict[str, Any], path: Path) -> dict[str, Any]:
    resolved = path.resolve(strict=False)
    roots = [
        ("workspace_root", resolve_path(root, config_get(config, "workspace.root", "."))),
        ("workspace_target", resolve_workspace_path(root, config, "workspace.target")),
        *[(f"workspace_roots[{index}]", candidate) for index, candidate in enumerate(resolve_workspace_roots(root, config))],
        ("orchx_root", root.resolve()),
    ]
    roots = sorted(roots, key=lambda item: len(str(item[1])), reverse=True)
    for label, candidate in roots:
        candidate = candidate.resolve(strict=False)
        if path_is_relative_to(resolved, candidate):
            relative = "." if resolved == candidate else resolved.relative_to(candidate).as_posix()
            return {"allowed": True, "label": label, "root": str(candidate), "relative_path": relative}
    return {"allowed": False, "label": "", "root": "", "relative_path": ""}


def missing_write_scope_allowed(task: dict[str, Any], raw: str) -> bool:
    if task.get("allow_missing_write_scope") is True:
        return True
    allowed = [
        *as_list(task.get("allow_missing_write_scope")),
        *as_list(task.get("new_write_scope")),
        *as_list(task.get("new_file_scope")),
    ]
    for request in normalize_json_list(task.get("scope_expansion_requests")):
        if not isinstance(request, dict):
            continue
        if str(request.get("status") or "") != "approved":
            continue
        allowed.extend(as_list(request.get("paths")))
    normalized_raw = normalize_scope_text(raw)
    return any(normalized_raw == normalize_scope_text(value) for value in allowed)


def fixed_glob_base(workspace_target: Path, raw: str) -> tuple[Path, str]:
    parts = Path(raw).parts
    fixed: list[str] = []
    rest: list[str] = []
    found_glob = False
    for part in parts:
        if not found_glob and not has_glob_pattern(part):
            fixed.append(part)
            continue
        found_glob = True
        rest.append(part)
    base = (workspace_target / Path(*fixed)).resolve(strict=False) if fixed else workspace_target
    pattern = str(Path(*rest)) if rest else "*"
    return base, pattern


def scope_block_reason(blockers: list[dict[str, Any]]) -> str:
    if not blockers:
        return ""
    first = blockers[0]
    return "{classification}: {path} ({detail})".format(
        classification=first.get("classification") or "scope_blocked",
        path=first.get("path") or "",
        detail=first.get("detail") or "",
    )


def normalize_scope_text(value: Any) -> str:
    raw = value.get("path") if isinstance(value, dict) else value
    return str(raw or "").replace("\\", "/").strip().lstrip("./").rstrip("/")


def has_glob_pattern(value: str) -> bool:
    return any(token in value for token in ("*", "?", "["))


def is_placeholder_scope(value: str) -> bool:
    text = value.strip()
    return bool(text.startswith("<") and text.endswith(">")) or text in {"-", "—"} or text.lower() in {"none", "null"}


def path_is_relative_to(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False
