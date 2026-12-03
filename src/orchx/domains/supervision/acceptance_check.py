"""Pre-approval safety checks for autopilot supervisor review.

The autopilot ``_review_task`` pipeline previously promoted a task to
``approve`` whenever the audit was not critical and ``affected_tests`` did not
report failures. Tasks that declared no ``affected_tests`` and whose acceptance
asked for browser/screenshot evidence could pass through with nothing more
than lint+build, because the policy-level ``require_browser_screenshots`` rule
lived in ``supervisor_agent`` and was bypassed entirely by autopilot.

This module collects structural integrity checks that must hold before any
review approval is granted:

* sync-back integrity -- the isolated workspace last reported ``status=ok``
  (not ``forbidden_scope_violation`` / ``isolated_write_scope_violation`` /
  ``hash_conflict`` / ``source_workspace_mutation`` / ``stale_task_attempt``).
* worker dispatch -- the wave that produced this task did not stop with
  ``worker_failed`` or ``blocked``.
* acceptance/evidence consistency -- a task whose acceptance asks for
  browser/screenshot evidence must reference at least one screenshot or
  browser-gate report path in its accumulated evidence.

All functions are pure (the isolated workspace metadata is read through
``isolated_workspace.load_metadata`` which is the public accessor) so they can
be reused by the autopilot review loop, the supervisor agent, and a CLI
``audit-acceptance`` command.
"""

from __future__ import annotations

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

from orchx.shared.common import as_list

from .approval_gate import ApprovalGateFinding, build_approval_gate_result, make_finding


BROWSER_ACCEPTANCE_TOKENS: tuple[str, ...] = (
    "screenshot",
    "screenshots",
    "截图",
    "browser",
    "headed",
    "click verifier",
    "click-verifier",
    "playwright",
    "ui gate",
    "ui门",
)
UI_EVIDENCE_TOKENS: tuple[str, ...] = (
    "visible",
    "clickable",
    "keyboard",
    "mouse",
    "focus",
    "render",
    "styled",
    "window control",
    "window controls",
    "double-click",
    "input accepts",
    "user-facing text",
    "可见",
    "点击",
    "键盘",
    "鼠标",
    "焦点",
    "渲染",
    "样式",
    "窗口控制",
    "用户可见",
)
BROWSER_EVIDENCE_HINT_TOKENS: tuple[str, ...] = (
    "screenshot",
    "click-verifier",
    "click_verifier",
    "browser",
    "headed",
    "playwright",
    "trace",
    ".e2e/",
    "artifacts-",
)
SCREENSHOT_SUFFIXES: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp"})
REPORT_SUFFIXES: frozenset[str] = frozenset({".json", ".md", ".html", ".zip", ".trace"})
_PATH_RE = re.compile(
    r"(?P<path>(?:~|/|[A-Za-z0-9_.-])[\w@./:+~=-]*\.(?:png|jpe?g|webp|json|md|html|zip|trace))"
)

REASON_SYNC_BACK_BLOCKED = "sync_back_blocked"
REASON_SYNC_BACK_MISSING = "sync_back_missing"
REASON_METADATA_UNAVAILABLE = "metadata_unavailable"
REASON_WORKER_FAILED = "worker_failed"
REASON_WORKER_DISPATCH_UNKNOWN = "worker_dispatch_unknown"
REASON_BROWSER_EVIDENCE_MISSING = "browser_acceptance_evidence_missing"
REASON_BROWSER_ARTIFACT_MISSING = "browser_artifact_missing"
REASON_BROWSER_REPORT_BLOCKED = "browser_report_blocked"
REASON_BROWSER_REPORT_FAILED = "browser_report_failed"
REASON_RUN_RECEIPT_MISSING = "run_receipt_missing"
REASON_RUN_RECEIPT_BLOCKED = "run_receipt_blocked"
REASON_RUN_RECEIPT_REVIEW_ONLY = "run_receipt_review_only"
REASON_ARTIFACT_MANIFEST_MISSING = "artifact_manifest_missing"
REASON_ARTIFACT_MANIFEST_BLOCKED = "artifact_manifest_blocked"
REASON_PATCH_SHAPE_BLOCKED = "patch_shape_blocked"

SYNC_BACK_OK_STATUSES: frozenset[str] = frozenset({"ok", "skipped"})
WORKER_DISPATCH_OK_STATUSES: frozenset[str] = frozenset({"", "ok", "skipped", "completed", "dry_run"})
WORKER_DISPATCH_BLOCK_STATUSES: frozenset[str] = frozenset(
    {
        "auth_failed",
        "blocked",
        "provider_unavailable",
        "quota_limited",
        "source_guard_blocked",
        "sync_back_failed",
        "timeout",
        "worker_failed",
    }
)
REPORT_STATUS_KEYS: frozenset[str] = frozenset(
    {
        "status",
        "verify_status",
        "verifyStatus",
        "result",
        "outcome",
    }
)
REPORT_BLOCKED_VALUES: frozenset[str] = frozenset(
    {
        "blocked",
        "blocked_environment_recorded",
        "cancelled",
        "error",
        "failed",
        "failure",
        "not_started",
        "rejected",
        "timeout",
    }
)
DOC_ONLY_SUFFIXES: frozenset[str] = frozenset({".md", ".mdx", ".txt", ".rst"})
CONTRACT_ONLY_BROWSER_TOKENS: tuple[str, ...] = (
    "audit",
    "baseline",
    "contract",
    "define",
    "defines",
    "requirement",
    "requirements",
    "downstream",
    "minimum browser",
    "审计",
    "基线",
    "契约",
    "定义",
    "证据要求",
    "下游",
)
BROWSER_EXECUTION_TOKENS: tuple[str, ...] = (
    "browser gate opens",
    "gate opens",
    "gate launches",
    "gate captures",
    "captures screenshots",
    "double-clicks",
    "types a",
    "performs real",
    "verifies styled",
    "opens /",
    "打开",
    "点击",
    "输入",
    "执行浏览器",
)
RUN_RECEIPT_OK_STATUSES: frozenset[str] = frozenset({"ok", "completed", "finished", "succeeded", "success"})
RUN_RECEIPT_BLOCK_STATUSES: frozenset[str] = frozenset(
    {"review", "blocked", "failed", "frozen", "changes_requested", "error", "timeout", "cancelled"}
)
STRUCTURED_BROWSER_EVIDENCE_FIELDS: tuple[str, ...] = (
    "requires_browser_evidence",
    "browser_evidence_required",
    "require_browser_evidence",
)
STRUCTURED_BROWSER_EVIDENCE_TOKENS: frozenset[str] = frozenset(
    {
        "browser",
        "browser_artifact",
        "browser_artifacts",
        "click_input",
        "click_transcript",
        "input_transcript",
        "playwright",
        "screenshot",
        "screenshots",
        "trace",
    }
)


def task_acceptance_text(task: dict[str, Any]) -> str:
    """Return concatenated lower-cased acceptance/goal text for token scanning."""

    parts = [
        str(task.get("goal") or ""),
        " ".join(as_list(task.get("acceptance"))),
    ]
    return " ".join(parts).lower()


def task_requires_browser_evidence(task: dict[str, Any]) -> bool:
    """Return True when task text indicates browser-grade evidence is relevant.

    This detector is advisory for approval. A hard approval block requires
    explicit structured task/result fields; see
    ``task_has_structured_browser_evidence_requirement``.
    """

    text = task_acceptance_text(task)
    if any(token in text for token in BROWSER_ACCEPTANCE_TOKENS):
        return True
    matched_ui_tokens = {token for token in UI_EVIDENCE_TOKENS if token in text}
    return len(matched_ui_tokens) >= 2


def task_has_structured_browser_evidence_requirement(task: dict[str, Any]) -> tuple[bool, str]:
    """Return whether structured task fields require browser evidence."""

    for field in STRUCTURED_BROWSER_EVIDENCE_FIELDS:
        if bool(task.get(field)):
            return True, field
    for field in ("verification", "evidence_requirements", "required_evidence", "outcome_policy"):
        value = task.get(field)
        found = structured_browser_requirement_from_value(value)
        if found:
            return True, f"{field}.{found}"
    return False, ""


def structured_browser_requirement_from_value(value: Any) -> str:
    if isinstance(value, dict):
        for key, item in value.items():
            key_text = str(key).strip().lower()
            if key_text in STRUCTURED_BROWSER_EVIDENCE_FIELDS and bool(item):
                return key_text
            if key_text in STRUCTURED_BROWSER_EVIDENCE_TOKENS and bool(item):
                return key_text
            found = structured_browser_requirement_from_value(item)
            if found:
                return f"{key_text}.{found}"
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip().lower() in STRUCTURED_BROWSER_EVIDENCE_TOKENS:
                return item.strip().lower()
            found = structured_browser_requirement_from_value(item)
            if found:
                return found
    if isinstance(value, str) and value.strip().lower() in STRUCTURED_BROWSER_EVIDENCE_TOKENS:
        return value.strip().lower()
    return ""


def _candidate_artifact_paths(evidence: list[str] | tuple[str, ...] | None) -> list[str]:
    paths: list[str] = []
    for line in evidence or ():
        text = str(line)
        for match in _PATH_RE.finditer(text):
            paths.append(match.group("path"))
    return paths


def _resolve_artifact_path(path: str, artifact_root: Path | None) -> Path:
    candidate = Path(path).expanduser()
    if candidate.is_absolute() or artifact_root is None:
        return candidate
    return artifact_root / candidate


def _collect_report_statuses(value: Any) -> list[str]:
    statuses: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in REPORT_STATUS_KEYS and isinstance(item, (str, int, float, bool)):
                statuses.append(str(item).strip().lower())
            statuses.extend(_collect_report_statuses(item))
    elif isinstance(value, list):
        for item in value:
            statuses.extend(_collect_report_statuses(item))
    return statuses


def _json_report_failure(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - unreadable reports cannot prove browser success.
        return REASON_BROWSER_REPORT_FAILED
    statuses = _collect_report_statuses(payload)
    for status in statuses:
        if status in REPORT_BLOCKED_VALUES or status.startswith("blocked"):
            return f"{REASON_BROWSER_REPORT_BLOCKED}:{status}"
    return ""


def _browser_artifact_path_ok(path: str, artifact_root: Path | None) -> tuple[bool, str]:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix not in SCREENSHOT_SUFFIXES and suffix not in REPORT_SUFFIXES:
        return False, ""
    if suffix in REPORT_SUFFIXES and suffix != ".trace":
        lowered = path.lower()
        if not any(token in lowered for token in BROWSER_EVIDENCE_HINT_TOKENS):
            return False, ""
    resolved = _resolve_artifact_path(path, artifact_root)
    if artifact_root is not None and not resolved.is_file():
        return False, f"{REASON_BROWSER_ARTIFACT_MISSING}:{path}"
    if suffix == ".json" and artifact_root is not None:
        failure = _json_report_failure(resolved)
        if failure:
            return False, failure
    return True, ""


def browser_artifact_check(
    evidence: list[str] | tuple[str, ...] | None,
    *,
    artifact_root: Path | str | None = None,
) -> tuple[bool, str]:
    """Validate that evidence references a real browser artifact when possible."""

    root = Path(artifact_root) if artifact_root is not None else None
    blocked_reasons: list[str] = []
    for path in _candidate_artifact_paths(evidence):
        ok, reason = _browser_artifact_path_ok(path, root)
        if ok:
            return True, ""
        if reason:
            blocked_reasons.append(reason)
    if blocked_reasons:
        return False, blocked_reasons[0]
    return False, REASON_BROWSER_EVIDENCE_MISSING


def evidence_has_browser_artifact(
    evidence: list[str] | tuple[str, ...] | None,
    *,
    artifact_root: Path | str | None = None,
) -> bool:
    """Return True when any evidence string references a screenshot/report path.

    A bare ``.md`` doc path is not enough on its own -- supervisor reports
    routinely cite docs and we do not want a doc reference to satisfy an
    acceptance asking for *real* browser proof. Reports/trace files only count
    when the path also carries a browser-oriented hint token.
    """

    ok, _reason = browser_artifact_check(evidence, artifact_root=artifact_root)
    return ok


def _scope_paths(task: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("write_scope", "changed_paths"):
        for item in as_list(task.get(key)):
            if item:
                paths.append(str(item))
    return paths


def _path_is_docs_only(path: str) -> bool:
    clean = path.rstrip("/")
    if clean.endswith("/**"):
        clean = clean[:-3]
    suffix = PurePosixPath(clean).suffix.lower()
    parts = PurePosixPath(clean).parts
    return suffix in DOC_ONLY_SUFFIXES or "docs" in parts or clean.startswith("profiles/")


def task_is_docs_only(task: dict[str, Any]) -> bool:
    paths = _scope_paths(task)
    return bool(paths) and all(_path_is_docs_only(path) for path in paths)


def task_is_browser_evidence_contract(task: dict[str, Any]) -> bool:
    """Return True when a docs-only audit defines downstream browser evidence.

    A baseline or contract document may mention screenshots, click transcripts,
    or browser gates as requirements for later tasks.  That is not the same as
    the current docs-only task claiming it has executed the browser gate.
    """

    if not task_is_docs_only(task) or not task_requires_browser_evidence(task):
        return False
    text = task_acceptance_text(task)
    if any(token in text for token in BROWSER_EXECUTION_TOKENS):
        return False
    return any(token in text for token in CONTRACT_ONLY_BROWSER_TOKENS)


def _metadata_unavailable(metadata: dict[str, Any]) -> bool:
    reason = str(metadata.get("reason") or "").strip().lower()
    return reason.startswith("metadata_unavailable") or reason.startswith("metadata_loader_error")


def sync_back_check(metadata: dict[str, Any], task: dict[str, Any] | None = None) -> tuple[bool, str]:
    """Inspect isolated workspace metadata for sync-back integrity."""

    if metadata and _metadata_unavailable(metadata) and _scope_paths(task or {}) and not task_is_docs_only(task or {}):
        return False, REASON_METADATA_UNAVAILABLE
    if not metadata or not metadata.get("enabled"):
        return True, ""
    sync_back = metadata.get("sync_back")
    if not isinstance(sync_back, dict):
        return False, REASON_SYNC_BACK_MISSING
    status = str(sync_back.get("status") or "").strip().lower()
    if status in SYNC_BACK_OK_STATUSES:
        return True, ""
    reason = str(sync_back.get("reason") or status or "blocked")
    return False, f"{REASON_SYNC_BACK_BLOCKED}:{reason}"


def worker_dispatch_check(dispatch_status: str) -> tuple[bool, str]:
    """Reject approval when the dispatch wave reported worker_failed/blocked."""

    text = str(dispatch_status or "").strip().lower()
    if text in WORKER_DISPATCH_OK_STATUSES:
        return True, ""
    if text in WORKER_DISPATCH_BLOCK_STATUSES:
        return False, f"{REASON_WORKER_FAILED}:{text}"
    return False, f"{REASON_WORKER_DISPATCH_UNKNOWN}:{text}"


def run_receipt_check(receipt: dict[str, Any] | None, *, required: bool = False) -> tuple[bool, str]:
    """Validate provider-neutral worker run receipt integrity."""

    if not receipt:
        return (False, REASON_RUN_RECEIPT_MISSING) if required else (True, "")
    status = str(receipt.get("status") or "").strip().lower()
    boundary = receipt.get("boundary") if isinstance(receipt.get("boundary"), dict) else {}
    if boundary.get("review_only") or boundary.get("can_sync_back") is False:
        return False, REASON_RUN_RECEIPT_REVIEW_ONLY
    if status in RUN_RECEIPT_OK_STATUSES:
        finished_at = str(
            receipt.get("finished_at")
            or receipt.get("completed_at")
            or receipt.get("terminal_at")
            or ""
        ).strip()
        if not finished_at:
            return False, f"{REASON_RUN_RECEIPT_BLOCKED}:terminal_timestamp_missing"
        try:
            exit_code = int(receipt.get("exit_code", 0))
        except (TypeError, ValueError):
            return False, f"{REASON_RUN_RECEIPT_BLOCKED}:exit_code_invalid"
        if exit_code != 0:
            return False, f"{REASON_RUN_RECEIPT_BLOCKED}:exit_code_{exit_code}"
        return True, ""
    reason = str(receipt.get("blocked_reason") or status or "unknown")
    if status in RUN_RECEIPT_BLOCK_STATUSES or reason:
        return False, f"{REASON_RUN_RECEIPT_BLOCKED}:{reason}"
    return False, f"{REASON_RUN_RECEIPT_BLOCKED}:status_{status or 'missing'}"


def artifact_manifest_check(
    task: dict[str, Any],
    manifest: dict[str, Any] | None,
    *,
    required: bool = False,
) -> tuple[bool, str]:
    """Validate persisted artifact manifest presence for browser/UI tasks."""

    structured_required, _field = task_has_structured_browser_evidence_requirement(task)
    if task_is_browser_evidence_contract(task):
        return True, ""
    if not manifest and not structured_required and not required:
        return True, ""
    if not manifest:
        return (False, REASON_ARTIFACT_MANIFEST_MISSING) if required else (True, "")
    status = str(manifest.get("status") or "").strip().lower()
    if status in {"blocked", "error", "failed"}:
        reason = str(manifest.get("reason") or manifest.get("error") or status)
        return False, f"{REASON_ARTIFACT_MANIFEST_BLOCKED}:{reason}"
    return True, ""


def patch_shape_check(report: dict[str, Any] | None) -> tuple[bool, str]:
    """Validate provider-neutral patch-shape audit output."""

    if not report:
        return True, ""
    status = str(report.get("status") or "").strip().lower()
    if status in {"", "ok", "skipped", "warning"}:
        return True, ""
    if status == "blocked":
        reason = str(report.get("reason") or "critical")
        return False, f"{REASON_PATCH_SHAPE_BLOCKED}:{reason}"
    return False, f"{REASON_PATCH_SHAPE_BLOCKED}:status_{status}"


def acceptance_consistency_check(
    task: dict[str, Any],
    evidence: list[str] | tuple[str, ...] | None,
    *,
    artifact_root: Path | str | None = None,
) -> tuple[bool, str]:
    """A task that asks for browser evidence must show at least one artifact."""

    structured_required, _field = task_has_structured_browser_evidence_requirement(task)
    if not structured_required or task_is_browser_evidence_contract(task):
        return True, ""
    return browser_artifact_check(evidence, artifact_root=artifact_root)


def browser_keyword_advisory_finding(
    task: dict[str, Any],
    evidence: list[str] | tuple[str, ...] | None,
    *,
    artifact_root: Path | str | None = None,
) -> ApprovalGateFinding | None:
    structured_required, _field = task_has_structured_browser_evidence_requirement(task)
    if structured_required or task_is_browser_evidence_contract(task) or not task_requires_browser_evidence(task):
        return None
    ok, reason = browser_artifact_check(evidence, artifact_root=artifact_root)
    if ok:
        return None
    return make_finding(
        source="acceptance_keywords",
        code=reason or REASON_BROWSER_EVIDENCE_MISSING,
        severity="blocker",
        message="Browser evidence keywords were detected in task text, but no structured evidence field makes this a hard gate.",
        structured_evidence=False,
        details={"reason": reason or REASON_BROWSER_EVIDENCE_MISSING},
    )


def pre_approval_check(
    task: dict[str, Any],
    *,
    evidence: list[str] | tuple[str, ...] | None,
    metadata: dict[str, Any] | None = None,
    dispatch_status: str = "ok",
    artifact_root: Path | str | None = None,
    run_receipt: dict[str, Any] | None = None,
    require_run_receipt: bool = False,
    artifact_manifest: dict[str, Any] | None = None,
    require_artifact_manifest: bool = False,
    patch_shape_report: dict[str, Any] | None = None,
    detector_findings: list[dict[str, Any]] | None = None,
    audit_findings: list[dict[str, Any]] | None = None,
    focused_passed: bool | None = None,
    standard_gate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Aggregate pre-approval checks.

    Returns a dict with ``status`` (``"ok"`` or ``"blocked"``), ``reason`` (a
    short machine-readable code on block), ``evidence`` (audit lines suitable
    to append to a review evidence list), and ``checks`` (per-check booleans).
    """

    evidence = list(evidence or [])
    metadata = metadata or {}

    sync_ok, sync_reason = sync_back_check(metadata, task)
    worker_ok, worker_reason = worker_dispatch_check(dispatch_status)
    accept_ok, accept_reason = acceptance_consistency_check(task, evidence, artifact_root=artifact_root)
    receipt_ok, receipt_reason = run_receipt_check(run_receipt, required=require_run_receipt)
    manifest_ok, manifest_reason = artifact_manifest_check(
        task,
        artifact_manifest,
        required=require_artifact_manifest,
    )
    patch_ok, patch_reason = patch_shape_check(patch_shape_report)

    audit_lines = [
        f"pre_approval: sync_back={'ok' if sync_ok else 'blocked'} reason={sync_reason or 'ok'}",
        f"pre_approval: dispatch={'ok' if worker_ok else 'blocked'} reason={worker_reason or 'ok'}",
        f"pre_approval: acceptance={'ok' if accept_ok else 'blocked'} reason={accept_reason or 'ok'}",
    ]
    if run_receipt is not None or require_run_receipt:
        audit_lines.append(f"pre_approval: run_receipt={'ok' if receipt_ok else 'blocked'} reason={receipt_reason or 'ok'}")
    if artifact_manifest is not None or require_artifact_manifest:
        audit_lines.append(f"pre_approval: artifact_manifest={'ok' if manifest_ok else 'blocked'} reason={manifest_reason or 'ok'}")
    if patch_shape_report is not None:
        audit_lines.append(
            "pre_approval: patch_shape={status} critical={critical} warnings={warning} reason={reason}".format(
                status=str(patch_shape_report.get("status") or "unknown"),
                critical=int(patch_shape_report.get("critical_count") or 0),
                warning=int(patch_shape_report.get("warning_count") or 0),
                reason=patch_reason or str(patch_shape_report.get("reason") or "ok"),
            )
        )
    checks = {
        "sync_back": {"ok": sync_ok, "reason": sync_reason},
        "worker_dispatch": {"ok": worker_ok, "reason": worker_reason},
        "acceptance_consistency": {"ok": accept_ok, "reason": accept_reason},
    }
    if run_receipt is not None or require_run_receipt:
        checks["run_receipt"] = {"ok": receipt_ok, "reason": receipt_reason}
    if artifact_manifest is not None or require_artifact_manifest:
        checks["artifact_manifest"] = {"ok": manifest_ok, "reason": manifest_reason}
    if patch_shape_report is not None:
        checks["patch_shape"] = {"ok": patch_ok, "reason": patch_reason}

    keyword_finding = browser_keyword_advisory_finding(task, evidence, artifact_root=artifact_root)
    approval_gate = build_approval_gate_result(
        checks=checks,
        evidence=audit_lines,
        findings=[keyword_finding] if keyword_finding is not None else [],
        detector_findings=detector_findings,
        audit_findings=audit_findings,
        focused_passed=focused_passed,
        standard_gate=standard_gate,
    )

    status = "blocked" if approval_gate["status"] == "blocked" else "ok"
    first_failure = ""
    if approval_gate["status"] == "blocked":
        first_failure = next(
            (
                str(item.get("details", {}).get("reason") or item.get("code") or "")
                for item in approval_gate.get("findings", [])
                if item.get("severity") == "blocker"
            ),
            "",
        )
    return {
        "status": status,
        "reason": f"pre_approval_blocked: {first_failure}" if first_failure else "",
        "evidence": audit_lines,
        "checks": checks,
        "approval_gate": approval_gate,
    }


def audit_existing_tasks(
    tasks: dict[str, dict[str, Any]],
    *,
    metadata_loader,
    artifact_root: Path | str | None = None,
    only_status: frozenset[str] = frozenset({"verified", "merged"}),
) -> list[dict[str, Any]]:
    """Dry-run scan of tasks.json: report tasks whose verified state would be rejected.

    ``metadata_loader`` is a callable ``(task_id) -> dict`` returning the
    isolated workspace metadata. Caller passes ``isolated_workspace.load_metadata``
    bound to the OrchX root.

    Only tasks whose ``status`` is in ``only_status`` are checked. ``worker_dispatch``
    is treated as ``ok`` because per-wave dispatch status is not persisted on the
    task card. Audit therefore catches sync_back + acceptance_consistency drift,
    which is the dominant failure mode observed in S153.
    """

    findings: list[dict[str, Any]] = []
    for task_id, task in tasks.items():
        if str(task.get("status") or "") not in only_status:
            continue
        evidence_value = task.get("evidence")
        evidence = (
            list(evidence_value)
            if isinstance(evidence_value, list)
            else ([str(evidence_value)] if evidence_value else [])
        )
        try:
            metadata = metadata_loader(task_id) or {}
        except Exception as exc:  # noqa: BLE001 - defensive: don't crash audit on one task
            metadata = {"enabled": False, "reason": f"metadata_loader_error:{exc.__class__.__name__}"}
        result = pre_approval_check(
            task,
            evidence=evidence,
            metadata=metadata,
            dispatch_status="ok",
            artifact_root=artifact_root,
        )
        if result["status"] != "ok":
            findings.append(
                {
                    "task_id": task_id,
                    "status": task.get("status"),
                    "verify_status": task.get("verify_status"),
                    "reason": result["reason"],
                    "checks": result["checks"],
                }
            )
    return findings


__all__ = [
    "BROWSER_ACCEPTANCE_TOKENS",
    "REASON_BROWSER_EVIDENCE_MISSING",
    "REASON_BROWSER_ARTIFACT_MISSING",
    "REASON_BROWSER_REPORT_BLOCKED",
    "REASON_ARTIFACT_MANIFEST_BLOCKED",
    "REASON_ARTIFACT_MANIFEST_MISSING",
    "REASON_RUN_RECEIPT_BLOCKED",
    "REASON_RUN_RECEIPT_MISSING",
    "REASON_RUN_RECEIPT_REVIEW_ONLY",
    "REASON_PATCH_SHAPE_BLOCKED",
    "REASON_SYNC_BACK_BLOCKED",
    "REASON_SYNC_BACK_MISSING",
    "REASON_METADATA_UNAVAILABLE",
    "REASON_WORKER_FAILED",
    "REASON_WORKER_DISPATCH_UNKNOWN",
    "acceptance_consistency_check",
    "artifact_manifest_check",
    "audit_existing_tasks",
    "browser_artifact_check",
    "browser_keyword_advisory_finding",
    "evidence_has_browser_artifact",
    "pre_approval_check",
    "patch_shape_check",
    "run_receipt_check",
    "sync_back_check",
    "task_acceptance_text",
    "task_has_structured_browser_evidence_requirement",
    "task_is_browser_evidence_contract",
    "task_requires_browser_evidence",
    "worker_dispatch_check",
]
