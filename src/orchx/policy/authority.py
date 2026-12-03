"""Supervisor mutation authority checks for state-changing control paths."""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


SUPERVISOR_MUTATION_ACTIONS = {
    "approve",
    "merge",
    "authorize_delete",
    "reject",
    "supersede",
    "request_changes",
    "block",
    "unblock",
    "requeue",
    "reassign",
    "scope_decide",
    "global_review_adjudicate",
    "checkpoint_apply",
}

AGENT_ROLES = {
    "architect",
    "auditor",
    "cartographer",
    "click_verifier",
    "executor",
    "global_alignment_warden",
    "verifier",
    "warden",
    "worker",
}

AGENT_ENV_MARKERS = (
    "ORCHX_AGENT_ROLE",
    "ORCHX_WORKER_ID",
    "ORCHX_RUN_ID",
    "ORCHX_CAPSULE_PATH",
    "ORCHX_CAPSULE_ID",
    "ORCHX_TASK_ID",
)


def supervisor_authority_context(
    root: Path,
    *,
    actor: str = "supervisor",
    source: str = "cli",
    token: str = "",
) -> dict[str, Any]:
    """Build a non-secret Supervisor authority context for mutation calls."""

    raw_token = token or os.environ.get("ORCHX_SUPERVISOR_SESSION_TOKEN", "")
    return {
        "actor": str(actor or "supervisor"),
        "role": "supervisor",
        "source": str(source or "cli"),
        "pid": os.getpid(),
        "uid": _current_uid(),
        "repo_owner_uid": _path_owner_uid(root),
        "session_token": raw_token,
        "session_token_hash": _token_hash(raw_token),
    }


def verify_supervisor_mutation_authority(
    root: Path,
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    actor: str = "",
) -> dict[str, Any]:
    """Return an authority receipt or a structured permission denial."""

    if action not in SUPERVISOR_MUTATION_ACTIONS:
        return {
            "status": "not_required",
            "action": action,
            "checked_at": _now_iso(),
        }

    payload = payload if isinstance(payload, dict) else {}
    authority = payload.get("mutation_authority") or payload.get("supervisor_authority")
    if not isinstance(authority, dict):
        authority = _authority_from_environment(actor=actor)

    role = str(authority.get("role") or authority.get("actor_role") or "").strip().lower()
    actor_name = str(authority.get("actor") or actor or "unknown").strip() or "unknown"
    token = str(authority.get("session_token") or authority.get("token") or "").strip()
    token_valid = _token_is_valid(root, token)
    env_agent_role = _environment_agent_role()
    authority_agent_role = role in AGENT_ROLES and role != "supervisor"
    if (env_agent_role or authority_agent_role) and not token_valid:
        return _denial(
            action,
            actor_name,
            reason="agent_runtime_without_supervisor_capability",
            role=role or env_agent_role,
        )

    interactive_valid = _interactive_unix_owner_valid(root, actor_name, authority)
    if token_valid or interactive_valid:
        receipt = {
            "status": "ok",
            "action": action,
            "actor": actor_name,
            "role": "supervisor",
            "source": str(authority.get("source") or "unknown"),
            "credential_kind": "supervisor_session_token" if token_valid else "unix_owner_interactive",
            "pid": int(authority.get("pid") or os.getpid()),
            "uid": int(authority.get("uid") or (_current_uid() or -1)),
            "repo_owner_uid": _path_owner_uid(root),
            "session_token_hash": _token_hash(token),
            "checked_at": _now_iso(),
        }
        return {key: value for key, value in receipt.items() if value not in {"", None}}

    return _denial(
        action,
        actor_name,
        reason="supervisor_capability_required",
        role=role or env_agent_role or "unknown",
    )


def require_supervisor_mutation_authority(
    root: Path,
    action: str,
    payload: dict[str, Any] | None = None,
    *,
    actor: str = "",
) -> dict[str, Any]:
    result = verify_supervisor_mutation_authority(root, action, payload, actor=actor)
    if result.get("status") == "denied":
        raise PermissionError(
            "permission_denied: supervisor mutation authority required "
            f"for {action} ({result.get('reason', '')})"
        )
    return result


def authority_public_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    """Strip raw secrets from authority metadata before persistence."""

    return {
        key: value
        for key, value in dict(receipt or {}).items()
        if key not in {"session_token", "token"} and value not in {"", None}
    }


def _authority_from_environment(*, actor: str = "") -> dict[str, Any]:
    role = os.environ.get("ORCHX_AGENT_ROLE", "")
    if not role:
        role = os.environ.get("ORCHX_WORKER_ROLE", "")
    return {
        "actor": actor or os.environ.get("ORCHX_MUTATION_ACTOR", "") or os.environ.get("USER", "") or "unknown",
        "role": role or "supervisor",
        "source": "environment",
        "pid": os.getpid(),
        "uid": _current_uid(),
        "session_token": os.environ.get("ORCHX_SUPERVISOR_SESSION_TOKEN", ""),
    }


def _token_is_valid(root: Path, token: str) -> bool:
    if not token:
        return False
    fake = os.environ.get("ORCHX_TEST_SUPERVISOR_TOKEN", "")
    if fake and token == fake:
        return True
    digest = _token_hash(token)
    expected = os.environ.get("ORCHX_SUPERVISOR_SESSION_TOKEN_HASH", "")
    if expected and digest == expected:
        return True
    for rel in ("state/supervisor/session-token.sha256", "state/supervisor/session_token.sha256"):
        path = root / rel
        if not path.exists():
            continue
        try:
            if path.read_text(encoding="utf-8").strip() == digest:
                return True
        except OSError:
            continue
    return False


def _interactive_unix_owner_valid(root: Path, actor: str, authority: dict[str, Any]) -> bool:
    actor_lower = str(actor or "").strip().lower()
    if (
        actor_lower not in {"supervisor", "human", "operator", "admin"}
        and not actor_lower.startswith("supervisor")
        and not actor_lower.endswith("-supervisor")
    ):
        return False
    if _environment_agent_role():
        return False
    uid = _current_uid()
    owner = _path_owner_uid(root)
    if uid is None or owner is None:
        return False
    if int(authority.get("uid") or uid) != uid:
        return False
    return uid == owner


def _environment_agent_role() -> str:
    role = os.environ.get("ORCHX_AGENT_ROLE", "") or os.environ.get("ORCHX_WORKER_ROLE", "")
    role = role.strip().lower()
    if role in AGENT_ROLES:
        return role
    for marker in AGENT_ENV_MARKERS[1:]:
        if os.environ.get(marker):
            return role or "worker"
    return ""


def _denial(action: str, actor: str, *, reason: str, role: str) -> dict[str, Any]:
    return {
        "status": "denied",
        "action": action,
        "actor": actor,
        "role": role,
        "reason": reason,
        "checked_at": _now_iso(),
    }


def _token_hash(token: str) -> str:
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _current_uid() -> int | None:
    return os.getuid() if hasattr(os, "getuid") else None


def _path_owner_uid(path: Path) -> int | None:
    try:
        return path.resolve().stat().st_uid
    except OSError:
        return None


def _now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()
