"""Mechanical gates for structured change-request repair attempts."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.execution.run_capsule import current_attempt, evidence_root, stat_artifact
from orchx.policy.verification_commands import run_verification_command_id
from orchx.shared.common import config_get, resolve_workspace_path
from orchx.state import (
    StateRepository,
    active_repair_change_request,
    normalize_change_requests,
    path_is_within_scope,
)


DEFAULT_MAX_REPAIR_FAILURES = 2


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def active_repair_request(task: dict[str, Any]) -> dict[str, Any] | None:
    return active_repair_change_request(normalize_change_requests(task.get("change_requests")))


def task_in_change_request_repair_mode(task: dict[str, Any]) -> bool:
    return active_repair_request(task) is not None


def build_change_request_repair_context(root: Path, config: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    request = active_repair_request(task)
    if not request:
        return {}
    target = resolve_workspace_path(root, config, "workspace.target").resolve(strict=False)
    allowed_paths = list(request.get("allowed_paths") or task.get("write_scope") or [])
    return {
        "mode": "change_request_repair",
        "cr_id": str(request.get("id") or ""),
        "status": str(request.get("status") or ""),
        "blocking_reason": str(request.get("blocking_reason") or request.get("reason") or ""),
        "allowed_paths": allowed_paths,
        "required_patterns": list(request.get("required_patterns") or []),
        "forbidden_patterns": list(request.get("forbidden_patterns") or []),
        "verification_command_ids": list(request.get("verification_command_ids") or []),
        "target_worktree": str(request.get("target_worktree") or target),
        "failure_count": int(request.get("failure_count") or 0),
        "required_output": [
            "actual diff in allowed_paths",
            "repair plan if the CR lacks patterns or verification command ids",
            "current-attempt gate evidence; previous evidence cannot close the CR",
        ],
    }


def run_change_request_repair_gate(
    root: Path,
    config: dict[str, Any],
    task_id: str,
    task: dict[str, Any],
    *,
    sync_back_receipt: dict[str, Any] | None = None,
    max_failures: int | None = None,
) -> dict[str, Any]:
    request = active_repair_request(task)
    if not request:
        return {"status": "skipped", "reason": "no_active_change_request"}
    target = resolve_workspace_path(root, config, "workspace.target").resolve(strict=False)
    allowed_paths = list(request.get("allowed_paths") or task.get("write_scope") or [])
    results: list[dict[str, Any]] = []
    failed_reasons: list[str] = []

    if not (
        request.get("required_patterns")
        or request.get("forbidden_patterns")
        or request.get("verification_command_ids")
        or request.get("repair_checks")
    ):
        failed_reasons.append("unstructured_change_request")
        results.append(
            {
                "kind": "structure",
                "status": "failed",
                "failed_reason": "missing_patterns_or_verification_command_ids",
            }
        )

    sync_result = check_sync_back_status(sync_back_receipt)
    results.append(sync_result)
    if sync_result.get("status") == "failed":
        failed_reasons.append(str(sync_result.get("failed_reason") or "sync_back_not_ok"))

    changed_results = check_changed_paths(sync_back_receipt or {}, allowed_paths)
    results.extend(changed_results)
    failed_reasons.extend(result["failed_reason"] for result in changed_results if result.get("status") == "failed")

    for pattern in request.get("required_patterns") or []:
        result = check_pattern(target, allowed_paths, pattern, required=True)
        results.append(result)
        if result.get("status") == "failed":
            failed_reasons.append(str(result.get("failed_reason") or "required_pattern_missing"))
    for pattern in request.get("forbidden_patterns") or []:
        result = check_pattern(target, allowed_paths, pattern, required=False)
        results.append(result)
        if result.get("status") == "failed":
            failed_reasons.append(str(result.get("failed_reason") or "forbidden_pattern_present"))
    for command_id in request.get("verification_command_ids") or []:
        result = run_verification_command_id(root, config, str(command_id))
        result["kind"] = "verification_command"
        results.append(result)
        if result.get("status") != "ok":
            failed_reasons.append(f"verification_command_failed:{command_id}")
    for repair_check in request.get("repair_checks") or []:
        result = run_repair_check(root, config, task_id, task, sync_back_receipt or {}, repair_check)
        results.append(result)
        if result.get("status") != "ok":
            failed_reasons.append(str(result.get("failed_reason") or "repair_check_failed"))

    status = "ok" if not failed_reasons else "failed"
    gate = {
        "status": status,
        "cr_id": str(request.get("id") or ""),
        "ran_at": now_iso(),
        "cwd": str(target),
        "target_worktree": str(target),
        "results": results,
        "failed_reason": "; ".join(dict.fromkeys(failed_reasons)),
    }
    persist_repair_gate(root, task_id, task, gate)
    return apply_change_request_gate_result(
        root,
        task_id,
        gate,
        max_failures=max_failures
        if max_failures is not None
        else int(config_get(config, "autopilot.change_request_repair.max_failures", DEFAULT_MAX_REPAIR_FAILURES) or DEFAULT_MAX_REPAIR_FAILURES),
    )


def check_changed_paths(sync_back_receipt: dict[str, Any], allowed_paths: list[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for path in changed_paths_from_sync_back(sync_back_receipt):
        if not path:
            continue
        if path_is_within_scope(path, allowed_paths):
            results.append({"kind": "changed_path", "path": path, "status": "ok"})
        else:
            results.append({"kind": "changed_path", "path": path, "status": "failed", "failed_reason": "changed_path_outside_cr_allowed_paths"})
    return results


def check_sync_back_status(sync_back_receipt: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(sync_back_receipt, dict) or not sync_back_receipt:
        return {"kind": "sync_back", "status": "failed", "failed_reason": "sync_back_receipt_missing"}
    status = str(sync_back_receipt.get("status") or "").strip().lower()
    if status == "ok":
        return {"kind": "sync_back", "status": "ok", "receipt_status": status}
    return {
        "kind": "sync_back",
        "status": "failed",
        "receipt_status": status,
        "failed_reason": str(sync_back_receipt.get("reason") or sync_back_receipt.get("blocked_reason") or status or "sync_back_not_ok"),
    }


def changed_paths_from_sync_back(sync_back_receipt: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in (
        "changed",
        "changed_paths",
        "overflow_paths",
        "pending_overflow_paths",
        "rejected_paths",
        "violations",
        "immutable_paths",
        "delete_changes",
    ):
        value = sync_back_receipt.get(key)
        if isinstance(value, list):
            for item in value:
                path = str(item.get("path") if isinstance(item, dict) else item or "").strip()
                if path:
                    paths.append(path)
    return list(dict.fromkeys(paths))


def check_pattern(target: Path, allowed_paths: list[str], pattern: Any, *, required: bool) -> dict[str, Any]:
    predicate = normalize_gate_predicate(pattern, required=required)
    if not predicate:
        return {"kind": "predicate", "predicate": pattern, "status": "failed", "failed_reason": "invalid_pattern_predicate"}
    path_hint = str(predicate.get("path") or "")
    operator = str(predicate.get("operator") or "")
    expected = str(predicate.get("value") or "")
    paths = [path_hint] if path_hint else allowed_paths
    matched_paths: list[str] = []
    regex = None
    if operator == "regex_search":
        try:
            regex = re.compile(expected)
        except re.error as exc:
            return {"kind": "predicate", "predicate": predicate, "status": "failed", "failed_reason": f"invalid_regex:{exc.__class__.__name__}"}
    for raw in paths:
        rel = str(raw or "").strip().replace("\\", "/").lstrip("./")
        if not rel or any(token in rel for token in "*?[]"):
            continue
        path = target / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if (operator == "contains_literal" and expected in text) or (regex is not None and regex.search(text)):
            matched_paths.append(rel)
    if required:
        status = "ok" if matched_paths else "failed"
        reason = "" if matched_paths else "required_pattern_missing"
    else:
        status = "failed" if matched_paths else "ok"
        reason = "forbidden_pattern_present" if matched_paths else ""
    return {
        "kind": "predicate",
        "predicate": predicate,
        "required": required,
        "status": status,
        "matched_paths": matched_paths,
        "failed_reason": reason,
    }


def normalize_gate_predicate(pattern: Any, *, required: bool) -> dict[str, Any]:
    if isinstance(pattern, dict):
        path = str(pattern.get("path") or "").strip().replace("\\", "/").lstrip("./")
        operator = str(pattern.get("operator") or pattern.get("matcher") or "").strip()
        value = str(pattern.get("value") or pattern.get("pattern") or "")
        if operator in {"literal", "contains"}:
            operator = "contains_literal"
        elif operator == "regex":
            operator = "regex_search"
        if operator not in {"contains_literal", "regex_search"} or not value:
            return {}
        return {"path": path, "operator": operator, "value": value, "required": required}
    text = str(pattern or "").strip()
    if not text:
        return {}
    path, value = text.split("::", 1) if "::" in text else ("", text)
    return {
        "path": path.strip().replace("\\", "/").lstrip("./"),
        "operator": "regex_search",
        "value": value.strip(),
        "required": required,
        "legacy": True,
    }


def run_repair_check(
    root: Path,
    config: dict[str, Any],
    task_id: str,
    task: dict[str, Any],
    sync_back_receipt: dict[str, Any],
    check: Any,
) -> dict[str, Any]:
    kind = str(check.get("kind") if isinstance(check, dict) else "").strip()
    if kind != "patch_shape_clean":
        return {"kind": "repair_check", "check": check, "status": "failed", "failed_reason": f"unsupported_repair_check:{kind or 'missing'}"}
    from orchx.execution.worker_receipts import load_bugfix_receipt
    from orchx.supervision.patch_shape import audit_patch_shape

    report = audit_patch_shape(
        root,
        config,
        task_id,
        task,
        sync_back_receipt=sync_back_receipt,
        bugfix_receipt=load_bugfix_receipt(root, task_id, task),
    )
    return {
        "kind": "repair_check",
        "check": {"kind": kind},
        "status": "ok" if report.get("status") != "blocked" else "failed",
        "failed_reason": "patch_shape_still_blocked" if report.get("status") == "blocked" else "",
        "report": report,
    }


def persist_repair_gate(root: Path, task_id: str, task: dict[str, Any], gate: dict[str, Any]) -> None:
    attempt = current_attempt(task)
    path = evidence_root(root, task_id, attempt) / "repair_gate.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(gate, ensure_ascii=False, indent=2), encoding="utf-8")
    attach_repair_gate_to_manifest(root, task_id, task, path)


def attach_repair_gate_to_manifest(root: Path, task_id: str, task: dict[str, Any], gate_path: Path) -> None:
    attempt = current_attempt(task)
    manifest_path = evidence_root(root, task_id, attempt) / "artifact_manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(manifest, dict):
        return
    artifacts = manifest.get("artifacts") if isinstance(manifest.get("artifacts"), list) else []
    gate_artifact = stat_artifact(gate_path, display_path=str(gate_path.relative_to(root)))
    artifacts = [item for item in artifacts if isinstance(item, dict) and str(item.get("path") or "") != gate_artifact["path"]]
    artifacts.append(gate_artifact)
    manifest["artifacts"] = artifacts
    manifest["artifact_count"] = len(artifacts)
    manifest["collection_mode"] = "change_request_repair"
    manifest["repair_cr_id"] = str((active_repair_request(task) or {}).get("id") or "")
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def apply_change_request_gate_result(
    root: Path,
    task_id: str,
    gate: dict[str, Any],
    *,
    max_failures: int,
) -> dict[str, Any]:
    repo = StateRepository(root)
    timestamp = now_iso()
    with repo._tasks_lock():  # package-internal state mutation for CR sub-state
        raw = repo._read_raw_tasks()
        tasks = raw.get("tasks") if isinstance(raw.get("tasks"), dict) else {}
        task = tasks.get(task_id)
        if not isinstance(task, dict):
            gate["status"] = "failed"
            gate["failed_reason"] = "task_missing"
            return gate
        requests = normalize_change_requests(task.get("change_requests"))
        cr_id = str(gate.get("cr_id") or "")
        for request in reversed(requests):
            if str(request.get("id") or "") != cr_id:
                continue
            request["last_gate"] = gate
            if gate.get("status") == "ok":
                request["status"] = "answered"
                request["answered_by_gate_at"] = timestamp
                task["status"] = "review"
                task["verify_status"] = "pending"
            else:
                failure_count = int(request.get("failure_count") or 0) + 1
                request["failure_count"] = failure_count
                blocked = failure_count >= max(1, int(max_failures or DEFAULT_MAX_REPAIR_FAILURES))
                request["status"] = "blocked" if blocked else "gate_failed"
                task["status"] = "blocked" if blocked else "ready"
                task["verify_status"] = "control_plane_blocked" if blocked else "changes_requested"
                task["changes_requested_reason"] = str(gate.get("failed_reason") or "change_request_repair_gate_failed")
                if blocked:
                    task["blocked_reason"] = f"change_request_repair_failed_twice:{cr_id}"
            task["latest_change_request"] = request
            break
        task["change_requests"] = requests
        tasks[task_id] = task
        raw["tasks"] = tasks
        raw["updated_at"] = timestamp
        repo._write_raw_tasks(raw)
    repo.append_event(
        kind="task",
        source="change-request-repair",
        level="info" if gate.get("status") == "ok" else "warning",
        message=f"repair gate {gate.get('status')} task={task_id} cr={gate.get('cr_id')} reason={gate.get('failed_reason', '')}",
        task_id=task_id,
    )
    return gate
