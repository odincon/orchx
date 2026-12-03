"""Supervisor workflow state for OrchX control-plane observability."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, resolve_path


WORKFLOW_STATES = {
    "idle",
    "task_carding",
    "dispatching",
    "reviewing",
    "gating",
    "blocked",
    "finished",
}


def workflow_state_path(root: Path, config: dict[str, Any]) -> Path:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    return state_dir / "workflow.json"


def load_workflow_state(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    path = workflow_state_path(root, config)
    default = {
        "state": "idle",
        "valid": True,
        "note": "",
        "actor": "supervisor",
        "updated_at": None,
        "path": str(path),
    }
    if not path.exists():
        return default

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            **default,
            "state": "unknown",
            "valid": False,
            "note": f"cannot read workflow state: {exc}",
        }

    if not isinstance(payload, dict):
        return {
            **default,
            "state": "unknown",
            "valid": False,
            "note": "workflow state file is not a JSON object",
        }

    state = str(payload.get("state") or "").strip()
    valid = state in WORKFLOW_STATES
    return {
        **default,
        "state": state if state else "unknown",
        "valid": valid,
        "note": str(payload.get("note") or ""),
        "actor": str(payload.get("actor") or "supervisor"),
        "updated_at": payload.get("updated_at"),
    }


def save_workflow_state(
    root: Path,
    config: dict[str, Any],
    state: str,
    *,
    note: str = "",
    actor: str = "supervisor",
) -> dict[str, Any]:
    normalized = str(state or "").strip()
    if normalized not in WORKFLOW_STATES:
        allowed = ", ".join(sorted(WORKFLOW_STATES))
        raise RuntimeError(f"unsupported workflow state: {state}; expected one of: {allowed}")

    path = workflow_state_path(root, config)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "state": normalized,
        "valid": True,
        "note": str(note or ""),
        "actor": str(actor or "supervisor"),
        "updated_at": datetime.now(tz=UTC).isoformat(),
        "path": str(path),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
