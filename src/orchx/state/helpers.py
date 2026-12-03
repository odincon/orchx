"""State normalization helpers and task record utilities for OrchX."""

from __future__ import annotations

import hashlib
import fnmatch
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.state.models import TaskRecord
from orchx.state.statuses import (
    CLOSED_TASK_STATUSES,
    DONE_DEPENDENCY_STATUSES,
    DONE_VERIFY_STATUSES,
    RUNNING_TASK_STATUSES,
    SCOPE_RESERVED_TASK_STATUSES,
    normalize_status,
)


REMOTE_METADATA_FIELDS = (
    "claim_id",
    "claimed_by",
    "claimed_at",
    "lease_expires_at",
    "heartbeat_at",
    "run_id",
    "attempt",
    "worker_host",
    "worker_endpoint",
    "branch",
    "head_sha",
    "evidence_status",
)
RUNTIME_METADATA_FIELDS = tuple(field for field in REMOTE_METADATA_FIELDS if field != "evidence_status")
ACTIVE_TASK_STATUSES = RUNNING_TASK_STATUSES
CONTROL_PLANE_PATH_PREFIXES = (
    "config.toml",
    "missions/",
    "profiles/",
    "state/",
    "templates/",
)
WRITE_SCOPE_MTIME_SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "site-packages",
    "state/shadow",
    "target",
    "venv",
}
DEFAULT_NO_WRITE_HEARTBEAT_NOTICE_SECONDS = 300
DEFAULT_WORKER_FINALIZATION_NOTICE_SECONDS = 180
MAX_WRITE_SCOPE_MTIME_PATHS = 2000

def read_tail_lines(path: Path, lines: int, *, chunk_size: int = 8192) -> list[str]:
    """Read a text file tail without decoding the whole file.

    Monitor surfaces poll frequently while worker logs can be hundreds of
    thousands of lines.  Tail-only reads keep those hot paths bounded.
    """

    requested = max(0, int(lines or 0))
    if requested <= 0:
        return []
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            position = handle.tell()
            chunks: list[bytes] = []
            newline_count = 0
            while position > 0 and newline_count <= requested:
                read_size = min(chunk_size, position)
                position -= read_size
                handle.seek(position)
                chunk = handle.read(read_size)
                chunks.append(chunk)
                newline_count += chunk.count(b"\n")
    except OSError:
        return []
    payload = b"".join(reversed(chunks))
    return payload.decode("utf-8", errors="replace").splitlines()[-requested:]

def ensure_list(value: Any) -> list[Any]:
    """Normalize list-like fields from tasks.json."""

    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def append_unique_list(existing: Any, additions: Any) -> list[Any]:
    """Append normalized items while preserving existing order and evidence history."""

    merged = list(ensure_list(existing))
    for item in ensure_list(additions):
        if item not in merged:
            merged.append(item)
    return merged


def normalize_attempts(value: Any) -> list[dict[str, Any]]:
    """Keep attempt records structurally predictable while accepting old state files."""

    attempts: list[dict[str, Any]] = []
    for item in ensure_list(value):
        if not isinstance(item, dict):
            continue
        attempt = coerce_int(item.get("attempt"))
        if attempt is None:
            continue
        attempts.append(
            {
                **item,
                "attempt": attempt,
                "evidence": ensure_list(item.get("evidence")),
            }
        )
    return attempts


def latest_attempt(attempts: list[dict[str, Any]], attempt: int | None = None) -> dict[str, Any] | None:
    """Return the current attempt record by number, falling back to the newest attempt."""

    if not attempts:
        return None
    if attempt is not None:
        for item in reversed(attempts):
            if coerce_int(item.get("attempt")) == attempt:
                return item
        return None
    return max(attempts, key=lambda item: coerce_int(item.get("attempt")) or 0)


def normalize_change_requests(value: Any) -> list[dict[str, Any]]:
    """Normalize verifier/supervisor change requests into a compact history."""

    requests: list[dict[str, Any]] = []
    for item in ensure_list(value):
        if not isinstance(item, dict):
            continue
        request_id = optional_str(item.get("id"))
        if not request_id:
            continue
        requests.append(
            {
                **item,
                "id": request_id,
                "attempt": coerce_int(item.get("attempt")),
                "source_attempt": coerce_int(item.get("source_attempt")) or coerce_int(item.get("attempt")) or 0,
                "status": normalize_change_request_status(optional_str(item.get("status")) or "open"),
                "reason": optional_str(item.get("reason")) or "",
                "blocking_reason": optional_str(item.get("blocking_reason")) or optional_str(item.get("reason")) or "",
                "allowed_paths": string_list(item.get("allowed_paths")),
                "required_patterns": normalize_pattern_predicates(item.get("required_patterns"), required=True),
                "forbidden_patterns": normalize_pattern_predicates(item.get("forbidden_patterns"), required=False),
                "repair_checks": normalize_repair_checks(item.get("repair_checks")),
                "verification_command_ids": string_list(item.get("verification_command_ids")),
                "verification_commands_legacy": string_list(item.get("verification_commands_legacy")),
                "repair_attempts": normalize_repair_attempts(item.get("repair_attempts")),
                "failure_count": coerce_int(item.get("failure_count")) or 0,
                "target_worktree": optional_str(item.get("target_worktree")) or "",
            }
        )
    return requests


def open_change_request(change_requests: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the latest change request that still needs supervisor attention."""

    for item in reversed(change_requests):
        if str(item.get("status") or "") in {"open", "gate_failed", "answered"}:
            return item
    return None


def active_repair_change_request(change_requests: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the latest CR that should drive repair-mode execution."""

    for item in reversed(change_requests):
        if str(item.get("status") or "") in {"open", "gate_failed"}:
            return item
    return None


def ensure_attempt_record(record: dict[str, Any], timestamp: str, *, status: str) -> dict[str, Any]:
    """Create or update the attempt record for the active claim."""

    attempt = coerce_int(record.get("attempt")) or 1
    attempts = normalize_attempts(record.get("attempts"))
    current = latest_attempt(attempts, attempt)
    if current is None:
        current = {
            "attempt": attempt,
            "status": status,
            "created_at": timestamp,
            "evidence": [],
        }
        attempts.append(current)
    current["status"] = status
    current["updated_at"] = timestamp
    for field in ("claim_id", "claimed_by", "claimed_at", "run_id", "worker_host", "worker_endpoint", "branch", "head_sha"):
        value = record.get(field)
        if value is not None and value != "":
            current[field] = value
    record["attempts"] = attempts
    return current


def update_attempt_record(
    record: dict[str, Any],
    timestamp: str,
    *,
    status: str | None = None,
    evidence: Any = None,
    **metadata: Any,
) -> dict[str, Any]:
    """Update the current attempt with evidence and lifecycle metadata."""

    current = ensure_attempt_record(record, timestamp, status=status or str(record.get("status") or "in_progress"))
    if status:
        current["status"] = status
    current["updated_at"] = timestamp
    if evidence is not None:
        current["evidence"] = append_unique_list(current.get("evidence"), evidence)
    for key, value in metadata.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        current[key] = value
    return current


def record_repair_attempt_for_active_cr(record: dict[str, Any], timestamp: str) -> dict[str, Any] | None:
    requests = normalize_change_requests(record.get("change_requests"))
    active = active_repair_change_request(requests)
    if not active:
        return None
    attempt = coerce_int(record.get("attempt")) or 0
    repair_attempt = {
        "attempt": attempt,
        "claim_id": optional_str(record.get("claim_id")) or "",
        "run_id": optional_str(record.get("run_id")) or "",
        "started_at": timestamp,
    }
    for request in reversed(requests):
        if request.get("id") == active.get("id"):
            attempts = normalize_repair_attempts(request.get("repair_attempts"))
            if not any(coerce_int(item.get("attempt")) == attempt for item in attempts):
                attempts.append(repair_attempt)
            request["repair_attempts"] = attempts
            request["status"] = normalize_change_request_status(str(request.get("status") or "open"))
            record["latest_change_request"] = request
            record["repair_cr_id"] = request["id"]
            record["execution_mode"] = "change_request_repair"
            current = update_attempt_record(
                record,
                timestamp,
                execution_mode="change_request_repair",
                repair_cr_id=request["id"],
            )
            current["execution_mode"] = "change_request_repair"
            current["repair_cr_id"] = request["id"]
            break
    record["change_requests"] = requests
    return record.get("latest_change_request") if isinstance(record.get("latest_change_request"), dict) else None


def record_change_request(
    record: dict[str, Any],
    timestamp: str,
    reason: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a change request without letting it overwrite attempt history."""

    payload = payload or {}
    attempt = coerce_int(record.get("attempt")) or 0
    requests = normalize_change_requests(record.get("change_requests"))
    allowed_paths = string_list(payload.get("allowed_paths")) or string_list(record.get("write_scope"))
    scope_approver = optional_str(payload.get("scope_expansion_approved_by")) or ""
    scope_decision_ref = optional_str(payload.get("scope_decision_ref")) or ""
    validate_change_request_allowed_paths(
        record,
        allowed_paths,
        scope_expansion_approved_by=scope_approver,
    )
    request = {
        "id": f"cr-{len(requests) + 1}",
        "attempt": attempt,
        "source_attempt": attempt,
        "status": "open",
        "reason": reason,
        "blocking_reason": optional_str(payload.get("blocking_reason")) or reason,
        "allowed_paths": allowed_paths,
        "required_patterns": normalize_pattern_predicates(payload.get("required_patterns"), required=True),
        "forbidden_patterns": normalize_pattern_predicates(payload.get("forbidden_patterns"), required=False),
        "repair_checks": normalize_repair_checks(payload.get("repair_checks")),
        "verification_command_ids": string_list(payload.get("verification_command_ids")),
        "verification_commands_legacy": string_list(payload.get("verification_commands_legacy")),
        "repair_attempts": [],
        "failure_count": 0,
        "target_worktree": optional_str(payload.get("target_worktree")) or "",
        "requested_at": timestamp,
    }
    if scope_approver:
        request["scope_expansion_approved_by"] = scope_approver
    if scope_decision_ref:
        request["scope_decision_ref"] = scope_decision_ref
    requests.append(request)
    record["change_requests"] = requests
    record["latest_change_request"] = request
    return request


def normalize_pattern_predicates(value: Any, *, required: bool) -> list[dict[str, Any]]:
    """Normalize legacy regex strings and explicit literal/regex predicates."""

    predicates: list[dict[str, Any]] = []
    for item in ensure_list(value):
        if isinstance(item, dict):
            path = optional_str(item.get("path")) or ""
            operator = optional_str(item.get("operator") or item.get("matcher")) or ""
            expected = optional_str(item.get("value") or item.get("pattern")) or ""
            if operator in {"literal", "contains"}:
                operator = "contains_literal"
            elif operator == "regex":
                operator = "regex_search"
            if operator not in {"contains_literal", "regex_search"} or not expected:
                continue
            predicates.append(
                {
                    "path": path,
                    "operator": operator,
                    "value": expected,
                    "required": bool(item.get("required", required)),
                }
            )
            continue
        text = optional_str(item) or ""
        if not text:
            continue
        path, pattern = text.split("::", 1) if "::" in text else ("", text)
        predicates.append(
            {
                "path": path.strip().replace("\\", "/").lstrip("./"),
                "operator": "regex_search",
                "value": pattern.strip(),
                "required": required,
                "legacy": True,
            }
        )
    return predicates


def normalize_repair_checks(value: Any) -> list[dict[str, Any]]:
    return [
        dict(item)
        for item in ensure_list(value)
        if isinstance(item, dict) and optional_str(item.get("kind"))
    ]


def mark_open_change_request(record: dict[str, Any], *, status: str, timestamp: str) -> None:
    """Mark the latest open change request as answered or resolved."""

    requests = normalize_change_requests(record.get("change_requests"))
    for request in reversed(requests):
        if str(request.get("status") or "") in {"open", "gate_failed", "answered"}:
            request["status"] = status
            field = (
                "answered_by_gate_at"
                if status == "answered"
                else "resolved_by_supervisor_at"
                if status == "resolved"
                else f"{status}_at"
            )
            request[field] = timestamp
            record["latest_change_request"] = request
            break
    if requests:
        record["change_requests"] = requests


def normalize_change_request_status(value: str) -> str:
    status = str(value or "").strip()
    if status in {"open", "gate_failed", "answered", "resolved", "blocked"}:
        return status
    return "open"


def normalize_repair_attempts(value: Any) -> list[dict[str, Any]]:
    attempts: list[dict[str, Any]] = []
    for item in ensure_list(value):
        if isinstance(item, dict):
            attempts.append(dict(item))
    return attempts


def string_list(value: Any) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in ensure_list(value):
        text = optional_str(item)
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def validate_change_request_allowed_paths(
    record: dict[str, Any],
    allowed_paths: list[str],
    *,
    scope_expansion_approved_by: str = "",
) -> None:
    if not allowed_paths:
        return
    write_scope = string_list(record.get("write_scope"))
    if not write_scope:
        return
    outside = [path for path in allowed_paths if not path_is_within_scope(path, write_scope)]
    if outside and scope_expansion_approved_by != "supervisor":
        raise ValueError(
            "change_request allowed_paths must stay inside write_scope unless "
            "scope_expansion_approved_by=supervisor: " + ", ".join(outside)
        )


def path_is_within_scope(path: str, scope: list[str]) -> bool:
    candidate = normalize_scope_pattern(path)
    if not candidate:
        return False
    for raw in scope:
        pattern = normalize_scope_pattern(raw)
        if not pattern:
            continue
        if pattern in {"*", "**", "**/*"}:
            return True
        if candidate == pattern or fnmatch.fnmatch(candidate, pattern):
            return True
        if pattern.endswith("/**") and candidate.startswith(pattern[:-3].rstrip("/") + "/"):
            return True
    return False


def normalize_scope_pattern(value: str) -> str:
    text = optional_str(value)
    if len(text) >= 2 and text.startswith("`") and text.endswith("`"):
        text = text[1:-1].strip()
    return text.replace("\\", "/").lstrip("./")


def count_pending_scope_expansions(item: dict[str, Any]) -> int:
    """Count pending write-scope expansion requests on a raw task record."""

    count = 0
    for request in ensure_list(item.get("scope_expansion_requests")):
        if isinstance(request, dict) and str(request.get("status") or "") == "pending":
            count += 1
    return count


def agent_request_fingerprint(payload: dict[str, Any]) -> str:
    """Return a stable fingerprint for agent request de-duplication."""

    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def scope_agent_request_status(status: str) -> str:
    """Map legacy scope expansion status into the agent-request read model."""

    value = str(status or "").strip()
    if value == "pending":
        return "open"
    if value == "approved":
        return "accepted"
    if value == "rejected":
        return "rejected"
    return value or "open"


def find_scope_request_index(requests: list[Any], request_id: str) -> int | None:
    """Find a scope expansion request by id or 1-based ordinal."""

    wanted = str(request_id or "").strip()
    if not wanted:
        return None
    if wanted.isdigit():
        index = int(wanted) - 1
        if 0 <= index < len(requests):
            return index
    for index, request in enumerate(requests):
        if isinstance(request, dict) and str(request.get("id") or "") == wanted:
            return index
    return None


def normalize_remote_metadata(item: dict[str, Any], evidence: Any) -> dict[str, Any]:
    """Extract remote worker metadata while keeping old task records valid."""

    return {
        "claim_id": optional_str(item.get("claim_id")),
        "claimed_by": optional_str(item.get("claimed_by")),
        "claimed_at": optional_str(item.get("claimed_at")),
        "lease_expires_at": optional_str(item.get("lease_expires_at")),
        "heartbeat_at": optional_str(item.get("heartbeat_at")),
        "run_id": optional_str(item.get("run_id")),
        "attempt": coerce_int(item.get("attempt")),
        "worker_host": optional_str(item.get("worker_host")),
        "worker_endpoint": optional_str(item.get("worker_endpoint")),
        "branch": optional_str(item.get("branch")),
        "head_sha": optional_str(item.get("head_sha")),
        "evidence_status": normalize_evidence_status(item.get("evidence_status"), evidence),
    }


def optional_str(value: Any) -> str | None:
    """Return a stripped string, treating missing or blank values as absent."""

    if value is None:
        return None
    raw = str(value).strip()
    return raw or None


def claim_payload_str(payload: Any, field: str) -> str | None:
    """Read a string metadata field from a legacy nested claim object."""

    if not isinstance(payload, dict):
        return None
    return optional_str(payload.get(field))


def normalize_evidence_status(value: Any, evidence: Any) -> str:
    """Use explicit evidence_status when present, otherwise derive it from evidence."""

    explicit = optional_str(value)
    if explicit:
        return explicit
    return evidence_status_for(evidence)


def evidence_status_for(evidence: Any) -> str:
    """Return the default evidence status for a raw evidence field."""

    return "present" if has_evidence(evidence) else "missing"


def has_evidence(evidence: Any) -> bool:
    """Decide whether a task has concrete evidence rather than an empty placeholder."""

    for item in ensure_list(evidence):
        if item is None:
            continue
        if isinstance(item, str):
            if item.strip():
                return True
            continue
        if isinstance(item, (list, tuple, set, dict)):
            if len(item) > 0:
                return True
            continue
        if bool(item):
            return True
    return False


def require_task_evidence(record: dict[str, Any], action: str) -> None:
    """Reject state transitions that require evidence but do not have it."""

    if not has_evidence(record.get("evidence")):
        raise ValueError(f"Cannot {action} without evidence")


def update_runtime_metadata(
    record: dict[str, Any],
    payload: dict[str, Any],
    default_heartbeat_at: str | None = None,
) -> None:
    """Apply remote execution metadata without changing task lifecycle fields."""

    for field in RUNTIME_METADATA_FIELDS:
        if field == "attempt":
            if field in payload:
                attempt = coerce_int(payload.get(field))
                if attempt is not None:
                    record[field] = attempt
            continue
        if field not in payload:
            continue
        value = optional_str(payload.get(field))
        if value is not None:
            record[field] = value

    if default_heartbeat_at and not optional_str(payload.get("heartbeat_at")):
        record["heartbeat_at"] = default_heartbeat_at


def validate_dependencies_satisfied(
    task_id: str,
    record: dict[str, Any],
    tasks: dict[str, Any],
) -> None:
    """Ensure all declared dependencies have reached a terminal accepted state."""

    for dependency in ensure_list(record.get("depends_on")):
        dependency_id = optional_str(dependency)
        if not dependency_id:
            continue
        dependency_record = tasks.get(dependency_id)
        if not isinstance(dependency_record, dict):
            raise ValueError(f"Cannot claim task '{task_id}': dependency '{dependency_id}' not found")
        dependency_status = normalize_status(str(dependency_record.get("status", "draft")))
        if dependency_status not in DONE_DEPENDENCY_STATUSES:
            raise ValueError(
                f"Cannot claim task '{task_id}': dependency '{dependency_id}' "
                f"is '{dependency_status}', expected verified/merged"
            )
        dependency_verify_status = optional_str(dependency_record.get("verify_status")) or "unknown"
        if dependency_verify_status not in DONE_VERIFY_STATUSES:
            raise ValueError(
                f"Cannot claim task '{task_id}': dependency '{dependency_id}' "
                f"verify_status is '{dependency_verify_status}', expected verified/pass"
            )
        if not has_evidence(dependency_record.get("evidence")):
            raise ValueError(
                f"Cannot claim task '{task_id}': dependency '{dependency_id}' has no evidence"
            )


def validate_write_scope_available(
    task_id: str,
    record: dict[str, Any],
    tasks: dict[str, Any],
) -> None:
    """Prevent two active tasks from claiming overlapping write scopes."""

    write_scope = normalize_write_scope(record.get("write_scope"))
    reservation_scope = normalize_conflict_scope(record)
    if not write_scope and not reservation_scope:
        return

    forbidden_scope = normalize_write_scope(record.get("forbidden_scope"))
    self_conflict = first_scope_conflict(write_scope, forbidden_scope)
    if self_conflict is not None:
        current_scope, forbidden = self_conflict
        raise ValueError(
            f"Cannot claim task '{task_id}': write_scope '{current_scope}' "
            f"conflicts with forbidden_scope '{forbidden}'"
        )

    now = datetime.now(tz=UTC)
    for other_id, other_record in tasks.items():
        other_task_id = str(other_id)
        if other_task_id == task_id or not isinstance(other_record, dict):
            continue
        if not is_active_task_record(other_record, now):
            continue
        other_scope = normalize_conflict_scope(other_record)
        conflict = first_scope_conflict(reservation_scope, other_scope)
        if conflict is None:
            continue
        current_scope, active_scope = conflict
        raise ValueError(
            f"Cannot claim task '{task_id}': conflict_scope '{current_scope}' "
            f"conflicts with active task '{other_task_id}' scope '{active_scope}'"
        )


def is_active_task_record(record: dict[str, Any], now: datetime) -> bool:
    """Return whether a raw task should reserve its write scope."""

    status = normalize_status(str(record.get("status", "draft")))
    if status not in SCOPE_RESERVED_TASK_STATUSES:
        return False
    lease_expires_at = optional_str(record.get("lease_expires_at"))
    if lease_expires_at and lease_is_expired(lease_expires_at, now):
        return False
    return True


def lease_is_expired(value: str, now: datetime) -> bool:
    """Treat parseable past leases as inactive and malformed leases as active."""

    expires_at = parse_iso_datetime(value)
    return expires_at is not None and expires_at <= now


def lease_is_active(value: Any) -> bool:
    """Return True when a remote worker lease is parseable and still valid."""

    expires_at = parse_iso_datetime(value)
    return expires_at is not None and expires_at > datetime.now(tz=UTC)


def parse_iso_datetime(value: Any) -> datetime | None:
    """Parse common ISO datetime strings into UTC datetimes."""

    raw = optional_str(value)
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = f"{raw[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalize_write_scope(value: Any) -> list[str]:
    """Normalize write scope entries enough for conservative conflict checks."""

    normalized: list[str] = []
    for item in ensure_list(value):
        raw = optional_str(item)
        if not raw:
            continue
        if raw.startswith("<") and raw.endswith(">"):
            continue
        if raw in {"-", "—"} or raw.lower() in {"none", "null"}:
            continue
        normalized.append(raw.rstrip("/") or raw)
    return normalized


def normalize_conflict_scope(record: dict[str, Any]) -> list[str]:
    """Return explicit runtime reservation scope for a task.

    In the current autonomous model, ``write_scope`` is a merge/review envelope,
    not a pre-claim execution lock.  Workers run in isolated workspaces; final
    review and sync-back catch out-of-envelope changes.  ``conflict_scope`` is
    the explicit coordination lock when a task really must avoid concurrent
    work with another task.
    """

    return normalize_write_scope(record.get("conflict_scope"))


def first_scope_conflict(left: list[str], right: list[str]) -> tuple[str, str] | None:
    """Return the first overlapping scope pair, if one exists."""

    for current_scope in left:
        for active_scope in right:
            if scopes_conflict(current_scope, active_scope):
                return current_scope, active_scope
    return None


def scopes_conflict(left: str, right: str) -> bool:
    """Check exact and parent/child path conflicts."""

    if left in {"*", "."} or right in {"*", "."}:
        return True
    if has_glob_pattern(left) or has_glob_pattern(right):
        if fnmatch.fnmatch(left, right) or fnmatch.fnmatch(right, left):
            return True
        left_prefix = left[:-3].rstrip("/") if left.endswith("/**") else ""
        right_prefix = right[:-3].rstrip("/") if right.endswith("/**") else ""
        if left_prefix and (right == left_prefix or right.startswith(f"{left_prefix}/")):
            return True
        if right_prefix and (left == right_prefix or left.startswith(f"{right_prefix}/")):
            return True
        return False
    if left == right:
        return True
    return left.startswith(f"{right}/") or right.startswith(f"{left}/")


def has_glob_pattern(value: str) -> bool:
    """Return True when a path string contains shell-style glob tokens."""

    return any(token in value for token in ("*", "?", "["))


def is_control_plane_relative_path(value: str) -> bool:
    """Return True for OrchX control-plane paths rather than workspace paths."""

    return any(value == prefix.rstrip("/") or value.startswith(prefix) for prefix in CONTROL_PLANE_PATH_PREFIXES)


def should_skip_mtime_path(path: Path) -> bool:
    """Avoid expensive/generated directories when sampling write_scope mtimes."""

    parts = path.parts
    for index, part in enumerate(parts):
        if part in WRITE_SCOPE_MTIME_SKIP_DIRS:
            return True
        suffix = "/".join(parts[index:])
        if suffix in WRITE_SCOPE_MTIME_SKIP_DIRS:
            return True
    return False


def normalize_brief_value(value: Any) -> str:
    """Normalize brief fields into strings."""

    if value is None:
        return ""
    return str(value).strip()


def task_sort_key(task: TaskRecord) -> tuple[int, str, str]:
    """Order tasks by urgency first and then by update time."""

    priorities = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
    return (priorities.get(task.priority, 9), task.updated_at or "", task.id)


def humanize_task_id(task_id: str) -> str:
    """Turn an id into a display-friendly label."""

    return task_id.replace("-", " ").replace("_", " ").strip().title() or task_id


def infer_owner(task_id: str) -> str:
    """Infer a worker name from the task id when metadata is missing."""

    return f"worker-{task_id}"


def severity_for_task(status: str, verify_status: str) -> str:
    """Assign a level to synthesized timeline events."""

    if status in CLOSED_TASK_STATUSES:
        return "info"
    if status in {"blocked", "failed", "rejected"} or verify_status == "fail":
        return "warning"
    if status in {"review", "verified", "merged"}:
        return "success"
    return "info"


def file_mtime_iso(path: Path) -> str | None:
    """Return an ISO timestamp for a file's mtime."""

    if not path.exists():
        return None
    timestamp = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    return timestamp.isoformat()


def now_iso() -> str:
    """Return an ISO-8601 timestamp with timezone."""

    return datetime.now(tz=UTC).isoformat()


def now_compact() -> str:
    """Return a filesystem-friendly UTC timestamp."""

    return datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")


def safe_event_name(value: str) -> str:
    """Make task ids safe for artifact filenames."""

    name = re.sub(r"[^A-Za-z0-9._-]+", "_", str(value or "").strip())
    return name.strip("._-") or "task"


def coerce_int(value: Any) -> int | None:
    """Convert a dynamic value to int when possible."""

    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def extract_focus_points(text: str | None, limit: int = 4) -> list[str]:
    """Extract human-readable focus points from a brief."""

    if not text:
        return []

    lines = []
    for chunk in text.splitlines():
        normalized = re.sub(r"^[\s\-*•\d\.\)\(]+", "", chunk).strip()
        if normalized:
            lines.append(normalized)

    if not lines:
        pieces = re.split(r"[。；;!！?\n]+", text)
        lines = [piece.strip() for piece in pieces if piece.strip()]

    return lines[:limit]


def path_label(raw_path: str | None) -> str:
    """Return the trailing folder name for a path-like value."""

    if not raw_path:
        return ""
    try:
        return Path(raw_path).name or raw_path
    except (TypeError, ValueError):
        return str(raw_path)


def infer_sprint_number(filename: str) -> int | None:
    """Parse a sprint number from a mission filename."""

    match = re.match(r"^sprint-(\d+)-", filename)
    if not match:
        return None
    return int(match.group(1))


def humanize_task_source(task_source: str) -> str:
    """Turn a config task source into a UI-facing label."""

    mapping = {
        "sprint-missions": "Sprint missions",
        "missions": "Mission files",
        "task-cards": "Task cards",
    }
    return mapping.get(task_source, task_source or "未命名来源")


def infer_role(owner: str) -> str:
    """Guess the worker role from the owner name."""

    lower = owner.lower()
    if "architect" in lower:
        return "architect"
    if "verif" in lower:
        return "verifier"
    return "executor"
