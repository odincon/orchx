"""Task dependency gate helpers for unattended supervision."""

from __future__ import annotations

from typing import Any, Callable


def dependency_blockers(
    task: dict[str, Any],
    all_tasks: dict[str, Any],
    *,
    done_dependency_statuses: set[str],
    done_verify_statuses: set[str],
    has_evidence: Callable[[Any], bool],
) -> list[dict[str, Any]]:
    blockers: list[dict[str, Any]] = []
    for dependency in as_list(task.get("depends_on")):
        dependency_id = str(dependency or "").strip()
        if not dependency_id:
            continue
        dependency_record = all_tasks.get(dependency_id)
        if not isinstance(dependency_record, dict):
            blockers.append(
                {
                    "dependency": dependency_id,
                    "reason": "missing",
                    "status": "missing",
                    "verify_status": "missing",
                    "evidence_status": "missing",
                }
            )
            continue
        status = str(dependency_record.get("status") or "")
        verify_status = str(dependency_record.get("verify_status") or "")
        evidence_present = has_evidence(dependency_record.get("evidence"))
        if (
            status not in done_dependency_statuses
            or verify_status not in done_verify_statuses
            or not evidence_present
        ):
            blockers.append(
                {
                    "dependency": dependency_id,
                    "reason": "not_verified_with_evidence",
                    "status": status or "unknown",
                    "verify_status": verify_status or "unknown",
                    "evidence_status": "present" if evidence_present else "missing",
                }
            )
    return blockers


def dependency_blocker_is_terminal(blocker: Any) -> bool:
    if not isinstance(blocker, dict):
        return False
    reason = str(blocker.get("reason") or "")
    status = str(blocker.get("status") or "")
    verify_status = str(blocker.get("verify_status") or "")
    if reason == "missing":
        return True
    if status in {"blocked", "failed", "rejected"}:
        return True
    return verify_status in {"failing", "rejected"}


def dependency_block_reason(task_id: str, blockers: list[dict[str, Any]]) -> str:
    rendered = []
    for blocker in blockers[:5]:
        rendered.append(
            "{dependency}(status={status}, verify={verify_status}, reason={reason})".format(
                dependency=blocker.get("dependency", ""),
                status=blocker.get("status", ""),
                verify_status=blocker.get("verify_status", ""),
                reason=blocker.get("reason", ""),
            )
        )
    return f"dependency_blocked: {task_id} cannot proceed until terminal dependency is resolved: " + "; ".join(rendered)


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]
