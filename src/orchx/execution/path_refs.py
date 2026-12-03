"""Provenance-preserving path references.

Relative paths are meaningless without an owner root.  This module keeps that
owner explicit and provides one resolver for task cards, context packs, and
runtime boundaries.  Legacy string values remain readable and default to the
product workspace; new writes should use ``{"path": ..., "base": ...}``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, TypedDict

from orchx.shared.common import resolve_workspace_path


PathBase = Literal["workspace", "orchx_root", "isolated", "absolute"]
PATH_BASES: frozenset[str] = frozenset({"workspace", "orchx_root", "isolated", "absolute"})


class PathRef(TypedDict):
    path: str
    base: PathBase


class PathRefError(ValueError):
    """Raised when a path reference is missing or has contradictory provenance."""


def path_ref(value: Any, *, default_base: PathBase = "workspace") -> PathRef:
    if isinstance(value, dict):
        raw_path = value.get("path")
        raw_base = value.get("base")
        if raw_path is None or raw_base is None:
            raise PathRefError("path_ref_requires_path_and_base")
        text = str(raw_path).strip()
        base = str(raw_base).strip().lower()
    else:
        text = str(value or "").strip()
        base = "absolute" if Path(text).expanduser().is_absolute() else default_base
    if not text:
        raise PathRefError("path_ref_empty")
    if base not in PATH_BASES:
        raise PathRefError(f"path_ref_invalid_base:{base or 'missing'}")
    expanded = Path(text).expanduser()
    if base == "absolute" and not expanded.is_absolute():
        raise PathRefError("absolute_path_ref_requires_absolute_path")
    if base != "absolute" and expanded.is_absolute():
        raise PathRefError(f"relative_path_ref_required_for_base:{base}")
    if base != "absolute" and ".." in expanded.parts:
        raise PathRefError("path_ref_parent_traversal")
    return {"path": text, "base": base}  # type: ignore[return-value]


def resolve_path_ref(
    root: Path,
    config: dict[str, Any],
    value: Any,
    *,
    default_base: PathBase = "workspace",
    isolated_root: Path | None = None,
) -> tuple[Path, PathRef]:
    ref = path_ref(value, default_base=default_base)
    base = ref["base"]
    raw_path = Path(ref["path"]).expanduser()
    if base == "absolute":
        return raw_path.resolve(strict=False), ref
    if base == "workspace":
        owner = resolve_workspace_path(root, config, "workspace.target")
    elif base == "orchx_root":
        owner = root.resolve(strict=False)
    else:
        if isolated_root is None:
            raise PathRefError("isolated_path_ref_requires_isolated_root")
        owner = isolated_root.resolve(strict=False)
    resolved = (owner / raw_path).resolve(strict=False)
    try:
        resolved.relative_to(owner.resolve(strict=False))
    except ValueError as exc:
        raise PathRefError(f"path_ref_escapes_base:{base}") from exc
    return resolved, ref


def path_ref_values(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, tuple | set):
        return list(value)
    return [value]
