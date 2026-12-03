"""Read-only landing audit for task sync-back and evidence visibility."""

from __future__ import annotations

import fnmatch
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.domains.supervision.acceptance_check import task_is_docs_only, task_requires_browser_evidence
from orchx.shared.common import config_get, resolve_path, safe_name
from orchx.state import StateRepository
from orchx.supervision.autopilot.control import pid_is_running
from orchx.supervision.checkpoint import build_checkpoint_plan


SPRINT_RE = re.compile(r"-s(\d+)(?:-|$)")
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
REPORT_SUFFIXES = {".md", ".html", ".json", ".zip", ".trace"}
OPERATIONAL_RECEIPTS = {
    "artifact_manifest.json",
    "run_receipt.json",
    "sync_back_receipt.json",
    "patch_shape_report.json",
    "metadata.json",
}


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def build_landing_audit(
    root: Path,
    config: dict[str, Any],
    *,
    sprint: str = "",
    include: list[str] | tuple[str, ...] = (),
    task_ids: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Build a read-only audit of task landing, artifacts, and run consistency."""

    repository = StateRepository(root)
    tasks = repository.task_map()
    selected_ids = select_audit_task_ids(tasks, sprint=sprint, include=include, task_ids=task_ids)
    checkpoint = build_safe_checkpoint(root, config, tasks, selected_ids)
    checkpoint_by_task = checkpoint_task_index(checkpoint)
    rows = []
    findings: list[dict[str, Any]] = []
    for task_id in selected_ids:
        task = tasks.get(task_id) or {"id": task_id}
        sync_back = latest_sync_back(root, config, task_id)
        artifacts = collect_artifacts(root, config, task_id)
        changed_paths = sync_back.get("changed_paths") or []
        coverage = write_scope_coverage(task, changed_paths)
        task_findings = task_landing_findings(task_id, task, sync_back, artifacts, coverage, checkpoint_by_task.get(task_id, {}))
        findings.extend(task_findings)
        rows.append(
            {
                "task_id": task_id,
                "title": str(task.get("title") or task.get("goal") or task_id),
                "claimed_status": {
                    "status": str(task.get("status") or ""),
                    "verify_status": str(task.get("verify_status") or ""),
                    "evidence_count": len(task.get("evidence") or []),
                },
                "docs_only": task_is_docs_only(task),
                "browser_required": task_requires_browser_evidence(task),
                "write_scope": string_list(task.get("write_scope")),
                "sync_back": sync_back,
                "changed_paths": changed_paths,
                "artifacts": artifacts,
                "write_scope_coverage": coverage,
                "checkpoint": checkpoint_by_task.get(task_id, checkpoint_zero()),
                "findings": task_findings,
            }
        )

    run_findings = run_consistency_findings(root, config, selected_ids)
    findings.extend(run_findings)
    summary = summarize_audit(rows, findings, checkpoint)
    return {
        "generated_at": now_iso(),
        "sprints": sorted({sprint_number(task_id) for task_id in selected_ids if sprint_number(task_id)}),
        "task_count": len(rows),
        "summary": summary,
        "tasks": rows,
        "run_findings": run_findings,
        "findings": findings,
        "checkpoint": {
            "status": "ok" if not checkpoint.get("error") else "error",
            "summary": checkpoint.get("summary") or {},
            "error": checkpoint.get("error") or "",
        },
    }


def select_audit_task_ids(
    tasks: dict[str, dict[str, Any]],
    *,
    sprint: str = "",
    include: list[str] | tuple[str, ...] = (),
    task_ids: list[str] | tuple[str, ...] = (),
) -> list[str]:
    explicit = [str(item).strip() for item in task_ids if str(item or "").strip()]
    if explicit:
        return sorted(dict.fromkeys(explicit))
    sprints = {str(sprint).strip()} if str(sprint or "").strip() else set()
    sprints.update(str(item).strip() for item in include if str(item or "").strip())
    sprints.discard("")
    if sprints:
        return sorted(task_id for task_id in tasks if sprint_number(task_id) in sprints)
    return sorted(tasks)


def sprint_number(task_id: str) -> str:
    match = SPRINT_RE.search(str(task_id or ""))
    return match.group(1) if match else ""


def state_dir(root: Path, config: dict[str, Any]) -> Path:
    return resolve_path(root, config_get(config, "orchx.state_dir", "state"))


def latest_sync_back(root: Path, config: dict[str, Any], task_id: str) -> dict[str, Any]:
    candidates = sorted(
        (state_dir(root, config) / "runs" / safe_name(task_id)).glob("*/sync_back_receipt.json"),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not candidates:
        return {"status": "missing", "path": "", "changed_count": 0, "changed_paths": []}
    path = candidates[0]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "invalid", "path": str(path), "changed_count": 0, "changed_paths": []}
    changed = payload.get("changed") if isinstance(payload.get("changed"), list) else []
    changed_paths = [
        normalize_path(item.get("path") if isinstance(item, dict) else item)
        for item in changed
        if normalize_path(item.get("path") if isinstance(item, dict) else item)
    ]
    return {
        "status": str(payload.get("status") or ""),
        "path": str(path),
        "attempt": payload.get("attempt"),
        "recorded_at": str(payload.get("recorded_at") or ""),
        "changed_count": int(payload.get("changed_count") if payload.get("changed_count") is not None else len(changed_paths)),
        "changed_paths": changed_paths,
    }


def collect_artifacts(root: Path, config: dict[str, Any], task_id: str) -> dict[str, Any]:
    run_root = state_dir(root, config) / "runs" / safe_name(task_id)
    evidence_run_root = state_dir(root, config) / "evidence" / safe_name(task_id)
    manifest_paths = sorted(
        list(run_root.glob("**/artifact_manifest.json")) + list(evidence_run_root.glob("**/artifact_manifest.json")),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    artifact_paths: list[str] = []
    for manifest_path in manifest_paths:
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), list) else []
        for artifact in artifacts:
            path = normalize_path(artifact.get("path") if isinstance(artifact, dict) else artifact)
            if path:
                artifact_paths.append(path)
    direct_files = [path for base in (run_root, evidence_run_root) for path in base.glob("**/*") if path.is_file()]
    for file_path in direct_files:
        if file_path.name == "artifact_manifest.json":
            continue
        artifact_paths.append(normalize_path(str(file_path.relative_to(root))))
    unique_paths = sorted(dict.fromkeys(artifact_paths))
    screenshot_paths = [path for path in unique_paths if Path(path).suffix.lower() in IMAGE_SUFFIXES]
    report_paths = [
        path
        for path in unique_paths
        if Path(path).name not in OPERATIONAL_RECEIPTS
        and (Path(path).suffix.lower() in REPORT_SUFFIXES or any(token in path.lower() for token in ("report", "evidence")))
    ]
    return {
        "manifest_count": len(manifest_paths),
        "artifact_count": len(unique_paths),
        "screenshot_count": len(screenshot_paths),
        "report_count": len(report_paths),
        "screenshots": screenshot_paths[:20],
        "reports": report_paths[:20],
        "latest_manifest": str(manifest_paths[0]) if manifest_paths else "",
    }


def write_scope_coverage(task: dict[str, Any], changed_paths: list[str]) -> dict[str, Any]:
    scopes = [normalize_path(scope) for scope in string_list(task.get("write_scope"))]
    inside = []
    outside = []
    for path in changed_paths:
        if any(scope_matches(path, scope) for scope in scopes):
            inside.append(path)
        else:
            outside.append(path)
    return {"inside": inside, "outside": outside, "inside_count": len(inside), "outside_count": len(outside)}


def task_landing_findings(
    task_id: str,
    task: dict[str, Any],
    sync_back: dict[str, Any],
    artifacts: dict[str, Any],
    coverage: dict[str, Any],
    checkpoint: dict[str, Any],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    status = str(task.get("status") or "")
    verify = str(task.get("verify_status") or "")
    verified = status in {"verified", "merged"} or verify in {"verified", "pass"}
    sync_status = str(sync_back.get("status") or "")
    changed_count = int(sync_back.get("changed_count") or 0)
    docs_only = task_is_docs_only(task)
    if verified and sync_status == "missing":
        findings.append(finding("critical", "verified_without_sync_back", task_id, "Task is verified but has no sync-back receipt."))
    elif sync_status and sync_status not in {"ok", "skipped", "partial_ok", "missing"}:
        findings.append(finding("critical", "sync_back_not_ok", task_id, f"sync-back status is {sync_status}."))
    if verified and not docs_only and sync_status != "missing" and changed_count == 0:
        findings.append(finding("warning", "verified_without_changed_paths", task_id, "Non-docs task is verified with changed_count=0."))
    if task_requires_browser_evidence(task) and not (artifacts.get("screenshot_count") or artifacts.get("report_count")):
        findings.append(finding("critical", "browser_evidence_missing", task_id, "Browser-required task has no screenshot/report artifact."))
    if coverage.get("outside"):
        findings.append(
            finding(
                "critical",
                "changed_path_outside_write_scope",
                task_id,
                "Changed paths fall outside write_scope.",
                paths=coverage.get("outside") or [],
            )
        )
    if int(checkpoint.get("uncovered") or 0) > 0:
        findings.append(finding("warning", "checkpoint_uncovered", task_id, "Dirty files remain outside verified checkpoint coverage."))
    if int(checkpoint.get("active_blocked") or 0) > 0:
        findings.append(finding("warning", "checkpoint_active_blocked", task_id, "Dirty files overlap active unfinished task scope."))
    return findings


def finding(severity: str, code: str, task_id: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"severity": severity, "code": code, "task_id": task_id, "message": message, **extra}


def build_safe_checkpoint(root: Path, config: dict[str, Any], tasks: dict[str, dict[str, Any]], selected_ids: list[str]) -> dict[str, Any]:
    try:
        return build_checkpoint_plan(root, config, tasks, task_ids=selected_ids)
    except Exception as exc:  # noqa: BLE001 - audit must not block monitor availability
        return {"error": f"{type(exc).__name__}: {exc}", "repositories": [], "summary": {}}


def checkpoint_task_index(checkpoint: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    for repo in checkpoint.get("repositories") or []:
        for bucket, key in (("covered", "covered"), ("uncovered", "uncovered"), ("active_blocked", "active_blocked")):
            for entry in repo.get(bucket) or []:
                task_ids = entry.get("task_ids") or entry.get("active_task_ids") or ["<unowned>"]
                for task_id in task_ids:
                    record = index.setdefault(str(task_id), checkpoint_zero())
                    record[key] += 1
                    record[f"{key}_paths"].append(str(entry.get("workspace_path") or entry.get("repo_path") or ""))
    return index


def checkpoint_zero() -> dict[str, Any]:
    return {
        "covered": 0,
        "uncovered": 0,
        "active_blocked": 0,
        "covered_paths": [],
        "uncovered_paths": [],
        "active_blocked_paths": [],
    }


def run_consistency_findings(root: Path, config: dict[str, Any], selected_ids: list[str]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    supervisor_dir = state_dir(root, config) / "supervisor"
    candidates = list((supervisor_dir / "runs").glob("*.json"))
    latest = supervisor_dir / "latest.json"
    if latest.exists():
        candidates.append(latest)
    seen: set[Path] = set()
    selected = set(selected_ids)
    for path in sorted(candidates, key=lambda item: item.stat().st_mtime, reverse=True):
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        task_ids = {str(item) for item in payload.get("task_ids") or []}
        if selected and task_ids and not (task_ids & selected):
            continue
        stop_reason = str(payload.get("stop_reason") or "")
        autopilot = payload.get("autopilot") if isinstance(payload.get("autopilot"), dict) else {}
        autopilot_reason = str(autopilot.get("stop_reason") or "")
        if stop_reason == "evidence_incomplete" and autopilot_reason and autopilot_reason != "completed":
            findings.append(
                {
                    "severity": "warning",
                    "code": "supervisor_stop_reason_masks_autopilot",
                    "task_id": "",
                    "run_id": str(payload.get("run_id") or path.stem),
                    "message": f"Supervisor stop_reason={stop_reason} masked autopilot stop_reason={autopilot_reason}.",
                }
            )
        if str(payload.get("status") or "") in {"starting", "running"} and payload.get("pid") and not pid_is_running(payload.get("pid")):
            findings.append(
                {
                    "severity": "critical",
                    "code": "run_state_stale_pid_dead",
                    "task_id": "",
                    "run_id": str(payload.get("run_id") or path.stem),
                    "message": "Run is marked running but pid is not alive.",
                }
            )
        verification = payload.get("main_worktree_verification") if isinstance(payload.get("main_worktree_verification"), dict) else {}
        if str(verification.get("status") or "") == "skipped" and not str(verification.get("reason") or "").strip():
            findings.append(
                {
                    "severity": "warning",
                    "code": "verification_skipped_without_reason",
                    "task_id": "",
                    "run_id": str(payload.get("run_id") or path.stem),
                    "message": "main_worktree_verification was skipped without an explanatory reason.",
                }
            )
    return findings


def summarize_audit(rows: list[dict[str, Any]], findings: list[dict[str, Any]], checkpoint: dict[str, Any]) -> dict[str, Any]:
    return {
        "critical": sum(1 for item in findings if item.get("severity") == "critical"),
        "warning": sum(1 for item in findings if item.get("severity") == "warning"),
        "verified_tasks": sum(1 for item in rows if item.get("claimed_status", {}).get("status") in {"verified", "merged"}),
        "changed_task_count": sum(1 for item in rows if int(item.get("sync_back", {}).get("changed_count") or 0) > 0),
        "sync_back_ok": sum(1 for item in rows if item.get("sync_back", {}).get("status") == "ok"),
        "artifact_count": sum(int(item.get("artifacts", {}).get("artifact_count") or 0) for item in rows),
        "screenshot_count": sum(int(item.get("artifacts", {}).get("screenshot_count") or 0) for item in rows),
        "report_count": sum(int(item.get("artifacts", {}).get("report_count") or 0) for item in rows),
        "checkpoint_covered": int(checkpoint.get("summary", {}).get("covered_files") or 0),
        "checkpoint_uncovered": int(checkpoint.get("summary", {}).get("uncovered_files") or 0),
        "checkpoint_active_blocked": int(checkpoint.get("summary", {}).get("active_blocked_files") or 0),
    }


def summarize_landing_audit(audit: dict[str, Any]) -> dict[str, Any]:
    summary = audit.get("summary") if isinstance(audit.get("summary"), dict) else {}
    return {
        "generated_at": str(audit.get("generated_at") or ""),
        "task_count": int(audit.get("task_count") or 0),
        "critical": int(summary.get("critical") or 0),
        "warning": int(summary.get("warning") or 0),
        "changed_task_count": int(summary.get("changed_task_count") or 0),
        "sync_back_ok": int(summary.get("sync_back_ok") or 0),
        "artifact_count": int(summary.get("artifact_count") or 0),
        "screenshot_count": int(summary.get("screenshot_count") or 0),
        "report_count": int(summary.get("report_count") or 0),
        "top_findings": (audit.get("findings") or [])[:5],
    }


def scope_matches(path: str, scope: str) -> bool:
    normalized_path = normalize_path(path)
    normalized_scope = normalize_path(scope)
    if not normalized_path or not normalized_scope:
        return False
    if normalized_path == normalized_scope:
        return True
    if normalized_scope.endswith("/**"):
        prefix = normalized_scope[:-3].rstrip("/")
        return normalized_path == prefix or normalized_path.startswith(f"{prefix}/")
    if any(token in normalized_scope for token in "*?["):
        return fnmatch.fnmatch(normalized_path, normalized_scope)
    return normalized_path.startswith(f"{normalized_scope.rstrip('/')}/")


def normalize_path(value: Any) -> str:
    text = str(value or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item or "").strip()]
