"""Single source of truth for OrchX task and verification states."""

from __future__ import annotations

from typing import Literal


TaskStatus = Literal[
    "draft",
    "pending",
    "ready",
    "claimed",
    "in_progress",
    "running",
    "review",
    "verified",
    "blocked",
    "failed",
    "rejected",
    "merged",
    "superseded",
]
VerifyStatus = Literal[
    "unknown",
    "pending",
    "changes_requested",
    "verified",
    "pass",
    "fail",
    "failing",
    "rejected",
    "control_plane_blocked",
    "superseded",
]
LifecycleStatus = Literal[
    "spawning",
    "trust_required",
    "tool_permission_required",
    "ready_for_prompt",
    "prompt_sent",
    "prompt_accepted",
    "running",
    "blocked",
    "finished",
    "stale_finish",
    "failed",
]

READY_TASK_STATUSES = {"draft", "pending", "ready"}
RUNNING_TASK_STATUSES = {"claimed", "in_progress", "running"}
REVIEW_TASK_STATUSES = {"review"}
BLOCKED_TASK_STATUSES = {"blocked", "failed", "rejected"}
VERIFIED_TASK_STATUSES = {"verified", "merged"}
DONE_DEPENDENCY_STATUSES = {"verified", "merged"}
DONE_VERIFY_STATUSES = {"verified", "pass"}
CLOSED_TASK_STATUSES = {"superseded"}
SCOPE_RESERVED_TASK_STATUSES = {*RUNNING_TASK_STATUSES, "review"}
CLAIMABLE_TASK_STATUSES = READY_TASK_STATUSES


def normalize_status(status: str) -> str:
    """Translate legacy states into the current OrchX vocabulary."""

    mapping = {
        "idle": "draft",
        "running": "in_progress",
        "completed": "review",
        "failed": "failed",
        "done": "merged",
        "pass": "verified",
        "queued": "ready",
        "waiting": "draft",
    }
    return mapping.get(status, status)


def effective_status(status: str, verify_status: str = "") -> str:
    """Return the board/audit status without mutating persisted state."""

    normalized = normalize_status(str(status or ""))
    if str(verify_status or "") in DONE_VERIFY_STATUSES:
        return "verified"
    return normalized
