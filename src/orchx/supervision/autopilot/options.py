"""Autopilot run options and shared status helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from orchx.shared.common import safe_name
from orchx.state.statuses import (
    READY_TASK_STATUSES,
    REVIEW_TASK_STATUSES,
    RUNNING_TASK_STATUSES,
    VERIFIED_TASK_STATUSES,
)


RUNNING_STATUSES = RUNNING_TASK_STATUSES
READY_STATUSES = READY_TASK_STATUSES
REVIEW_STATUSES = REVIEW_TASK_STATUSES
DONE_STATUSES = VERIFIED_TASK_STATUSES
FAILED_STOP_REASONS = {
    "browser_smoke_failed",
    "click_verifier_failed",
    "worker_failed",
}
DEFAULT_MAX_SAME_REASON_CHANGES = 2

def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")

def run_id_from_now(label: str = "") -> str:
    prefix = safe_name(label.strip()) if label.strip() else "autopilot"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}"

def autopilot_run_has_failed_gate(state: dict[str, Any]) -> bool:
    """Return true when a stopped run has a concrete failing gate.

    ``stopped`` can mean an operator stop, max-waves exhaustion, or a quality
    gate failure. CLI callers need a red exit code for the latter without
    rewriting the historical state shape.
    """

    if str(state.get("status") or "") == "failed":
        return True
    return str(state.get("stop_reason") or "") in FAILED_STOP_REASONS

@dataclass
class AutopilotOptions:
    """User-facing policy for one unattended supervisor run."""

    label: str = "autopilot"
    sprint: str = ""
    modules: list[str] = field(default_factory=list)
    task_ids: list[str] = field(default_factory=list)
    task_prefixes: list[str] = field(default_factory=list)
    max_waves: int = 1
    parallel: int = 1
    budget_hours: float = 1.0
    interval_seconds: float = 10.0
    allow_no_sandbox: bool = False
    skip_preflight: bool = False
    remote: bool = False
    provider: str = ""
    stop_on: str = "critical"
    git_cadence: str = "off"
    git_cadence_minutes: float = 60.0
    completion_policy: str = "stop"
    verification: str = "affected-tests"
    approval_mode: str = "hold"
    command_timeout: float = 600.0
    audit_log_lines: int = 120
    shadow_refresh: str = "wave"
    reuse_probe: bool = True
    positioning_docs: list[str] = field(default_factory=list)
    browser_smoke_commands: list[str] = field(default_factory=list)
    click_verifier_enabled: bool = True
    click_verifier_commands: list[str] = field(default_factory=list)
    dry_run: bool = False
    run_id: str = ""
