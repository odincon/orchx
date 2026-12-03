"""Resolve reusable context and acceptance references for thin task cards."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, normalize_json_list, resolve_path


DEFAULT_CONTEXT_PACK_DIR = "state/context-packs"
DEFAULT_ACCEPTANCE_DIR = "state/acceptance"


def load_context_refs(root: Path, config: dict[str, Any], refs: list[str]) -> list[dict[str, Any]]:
    """Return compact summaries for reusable context packs.

    Context refs are intentionally summarized instead of fully inlined into
    prep packets. Workers can inspect the full pack with ``orchx context show``.
    """

    return [summarize_ref(root, config, ref, kind_hint="context") for ref in refs]


def load_acceptance_refs(root: Path, config: dict[str, Any], refs: list[str]) -> list[dict[str, Any]]:
    """Return small acceptance templates referenced by a task card."""

    return [summarize_ref(root, config, ref, kind_hint="acceptance", include_text=True) for ref in refs]


def show_ref(root: Path, config: dict[str, Any], ref: str) -> dict[str, Any]:
    """Load a reference for explicit CLI inspection."""

    path = resolve_ref_path(root, config, ref)
    summary = summarize_path(path, ref=ref, include_text=True)
    if summary.get("exists") and summary.get("format") == "json":
        try:
            summary["payload"] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            summary["payload"] = None
    return summary


def summarize_ref(
    root: Path,
    config: dict[str, Any],
    ref: str,
    *,
    kind_hint: str,
    include_text: bool = False,
) -> dict[str, Any]:
    path = resolve_ref_path(root, config, ref, kind_hint=kind_hint)
    return summarize_path(path, ref=ref, kind_hint=kind_hint, include_text=include_text)


def resolve_ref_path(root: Path, config: dict[str, Any], ref: str, *, kind_hint: str = "context") -> Path:
    value = str(ref or "").strip()
    if not value:
        raise RuntimeError("empty context reference")

    if value.startswith("ctx:"):
        name = value[len("ctx:") :].strip()
        return first_existing_or_default(
            [
                context_pack_dir(root, config) / ensure_json_suffix(name),
                context_artifact_dir(root, config) / ensure_json_suffix(name),
                profile_dir(root, config) / "context-packs" / ensure_json_suffix(name),
            ]
        )
    if value.startswith("accept:"):
        name = value[len("accept:") :].strip()
        return first_existing_or_default(
            [
                acceptance_dir(root, config) / ensure_md_suffix(name),
                profile_dir(root, config) / "acceptance" / ensure_md_suffix(name),
                profile_dir(root, config) / "acceptance" / ensure_json_suffix(name),
            ]
        )
    if kind_hint == "acceptance" and not Path(value).suffix:
        return first_existing_or_default(
            [
                acceptance_dir(root, config) / ensure_md_suffix(value),
                profile_dir(root, config) / "acceptance" / ensure_md_suffix(value),
                profile_dir(root, config) / "acceptance" / ensure_json_suffix(value),
            ]
        )
    return resolve_path(root, value)


def context_pack_dir(root: Path, config: dict[str, Any]) -> Path:
    return resolve_path(root, config_get(config, "context.packs_dir", DEFAULT_CONTEXT_PACK_DIR))


def context_artifact_dir(root: Path, config: dict[str, Any]) -> Path:
    return resolve_path(root, config_get(config, "context.artifacts_dir", "state/context"))


def acceptance_dir(root: Path, config: dict[str, Any]) -> Path:
    return resolve_path(root, config_get(config, "context.acceptance_dir", DEFAULT_ACCEPTANCE_DIR))


def profile_dir(root: Path, config: dict[str, Any]) -> Path:
    return resolve_path(root, config_get(config, "profile.dir", "profiles/default"))


def first_existing_or_default(candidates: list[Path]) -> Path:
    for path in candidates:
        if path.exists():
            return path.resolve()
    return candidates[0].resolve()


def ensure_json_suffix(name: str) -> str:
    return name if Path(name).suffix else f"{name}.json"


def ensure_md_suffix(name: str) -> str:
    return name if Path(name).suffix else f"{name}.md"


def summarize_path(
    path: Path,
    *,
    ref: str,
    kind_hint: str = "context",
    include_text: bool = False,
) -> dict[str, Any]:
    path = path.expanduser().resolve()
    base: dict[str, Any] = {
        "ref": ref,
        "kind": kind_hint,
        "path": str(path),
        "exists": path.exists() and path.is_file(),
    }
    if not base["exists"]:
        base["error"] = "reference file does not exist"
        return base

    try:
        data = path.read_bytes()
    except OSError as exc:
        base["error"] = str(exc)
        return base

    base["bytes"] = len(data)
    base["sha256"] = hashlib.sha256(data).hexdigest()
    suffix = path.suffix.lower()
    if suffix == ".json":
        base["format"] = "json"
        try:
            payload = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            base["error"] = f"invalid JSON: {exc}"
            return base
        if isinstance(payload, dict):
            base["summary"] = summarize_json_payload(payload)
        else:
            base["summary"] = {"type": type(payload).__name__}
        return base

    base["format"] = "text"
    text = data.decode("utf-8", errors="replace")
    lines = [line.rstrip() for line in text.splitlines()]
    base["line_count"] = len(lines)
    if include_text:
        base["text"] = "\n".join(lines[:120])
        if len(lines) > 120:
            base["truncated"] = True
    else:
        preview = [line for line in lines if line.strip()][:8]
        base["preview"] = preview
    return base


def summarize_json_payload(payload: dict[str, Any]) -> dict[str, Any]:
    impact_set = normalize_json_list(payload.get("impact_set"))
    suggested_tests = normalize_json_list(payload.get("suggested_tests"))
    modules = normalize_json_list(payload.get("modules"))
    large_files = normalize_json_list(payload.get("large_files"))
    duplicate_risks = normalize_json_list(payload.get("duplicate_risks"))
    shadow = payload.get("shadow") if isinstance(payload.get("shadow"), dict) else {}
    permissions = payload.get("permissions") if isinstance(payload.get("permissions"), dict) else {}
    impact = payload.get("impact") if isinstance(payload.get("impact"), dict) else {}

    return {
        "provider": str(payload.get("provider") or ""),
        "version": str(payload.get("version") or ""),
        "workspace": str(payload.get("workspace") or ""),
        "generated_at": str(payload.get("generated_at") or ""),
        "permissions": permissions,
        "shadow_revision": str(shadow.get("revision") or impact.get("shadow_revision") or ""),
        "shadow_counts": shadow.get("counts", {}),
        "module_count": len(modules),
        "top_modules": modules[:5],
        "impact_count": len(impact_set),
        "impact_preview": impact_set[:10],
        "suggested_tests_count": len(suggested_tests),
        "suggested_tests_preview": suggested_tests[:10],
        "large_files_preview": large_files[:5],
        "duplicate_risks_preview": duplicate_risks[:5],
        "agent_guidance": normalize_json_list(payload.get("agent_guidance"))[:8],
    }
