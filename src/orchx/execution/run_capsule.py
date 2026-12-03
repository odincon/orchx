"""Worker run capsule, receipts, and persisted evidence artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.execution.boundary import resolve_boundary_policy, shell_assignments as boundary_shell_assignments
from orchx.execution.context_broker import build_context_pack, persist_context_pack
from orchx.execution.failure_packet import append_only_json_record, failure_packet_from_result, latest_task_failure_packets
from orchx.execution.isolated_workspace import load_metadata
from orchx.execution.worker_provider import provider_public, resolve_worker_provider
from orchx.prompts.renderer import render_prompt
from orchx.shared.common import as_list, config_get, governance_mode, load_config, repo_root, resolve_workspace_path, safe_name
from orchx.shared.redaction import mask_sensitive_value, normalize_sensitive_patterns
from orchx.planning.task_cards import find_task_payload
from orchx.state import active_repair_change_request, normalize_change_requests


ARTIFACT_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".json", ".html", ".zip", ".trace", ".txt"}
RUNTIME_ARTIFACT_ROOT_PARTS = {".e2e", "artifacts", "reports", "test-results", "playwright-report"}
ARTIFACT_FILENAME_TOKENS = (
    "report",
    "screenshot",
    "trace",
    "console",
    "network",
    "transcript",
    "input",
)


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def current_attempt(task: dict[str, Any]) -> int:
    try:
        return max(1, int(task.get("attempt") or 1))
    except (TypeError, ValueError):
        return 1


def contract_predicates(value: Any) -> list[Any]:
    """Preserve structured CR predicates while accepting legacy scalars."""

    raw = value if isinstance(value, list | tuple) else [value]
    return [
        dict(item) if isinstance(item, dict) else str(item)
        for item in raw
        if isinstance(item, dict) or str(item or "").strip()
    ]


def run_root(root: Path, task_id: str, attempt: int) -> Path:
    return root / "state" / "runs" / safe_name(task_id) / str(attempt)


def evidence_root(root: Path, task_id: str, attempt: int) -> Path:
    return root / "state" / "evidence" / safe_name(task_id) / str(attempt)


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def write_append_only_json_with_latest(
    *,
    record_dir: Path,
    prefix: str,
    latest_path: Path,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Persist a unique evidence record and refresh the legacy latest view."""

    record = append_only_json_record(record_dir, prefix, payload)
    latest = {**record, "latest_view_path": str(latest_path)}
    write_json(latest_path, latest)
    return latest


def sha256_file(path: Path, max_bytes: int = 2_000_000) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        remaining = max_bytes
        while remaining > 0:
            chunk = handle.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
    return digest.hexdigest()


def stat_artifact(path: Path, *, display_path: str) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError:
        return {"path": display_path, "exists": False}
    return {
        "path": display_path,
        "exists": path.is_file(),
        "size": int(stat.st_size),
        "mtime": datetime.fromtimestamp(stat.st_mtime, tz=UTC).isoformat(),
        "sha256_head": sha256_file(path) if path.is_file() else "",
    }


def runtime_artifact_candidate(path: Path, workspace: Path) -> bool:
    if not path.is_file() or path.suffix.lower() not in ARTIFACT_SUFFIXES:
        return False
    try:
        rel = path.relative_to(workspace)
    except ValueError:
        return False
    rel_text = rel.as_posix()
    filename = path.name.lower()
    return ".e2e/" in f"/{rel_text}" or (
        bool(set(rel.parts) & RUNTIME_ARTIFACT_ROOT_PARTS)
        and any(token in filename for token in ARTIFACT_FILENAME_TOKENS)
    )


def runtime_artifact_baseline(workspace: Path) -> dict[str, dict[str, Any]]:
    if not workspace.exists():
        return {}
    baseline: dict[str, dict[str, Any]] = {}
    for path in sorted(workspace.rglob("*")):
        if not runtime_artifact_candidate(path, workspace):
            continue
        rel = path.relative_to(workspace).as_posix()
        baseline[rel] = stat_artifact(path, display_path=rel)
    return baseline


def artifact_candidates(root: Path, config: dict[str, Any], patterns: list[str]) -> list[dict[str, Any]]:
    workspace = resolve_workspace_path(root, config, "workspace.target").resolve()
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in patterns:
        text = str(raw or "").strip()
        if not text:
            continue
        base = Path(text).expanduser()
        if not base.is_absolute():
            base = (workspace / base).resolve(strict=False)
        matches = sorted(base.parent.glob(base.name)) if any(ch in text for ch in "*?[") else [base]
        for path in matches:
            key = str(path.resolve(strict=False))
            if key in seen:
                continue
            seen.add(key)
            try:
                display = str(path.resolve(strict=False).relative_to(workspace))
            except ValueError:
                display = str(path)
            out.append(stat_artifact(path, display_path=display))
    return out


def build_capsule(root: Path, task_id: str, *, provider_id: str = "", workspace: Path | None = None) -> dict[str, Any]:
    config = load_config(root)
    redaction_patterns = normalize_sensitive_patterns(config_get(config, "trace.redact_patterns", []))
    task = find_task_payload(root, task_id)
    attempt = current_attempt(task)
    workspace = (workspace or resolve_workspace_path(root, config, "workspace.target")).resolve()
    provider = resolve_worker_provider(root, config, task_id=task_id, override=provider_id)
    boundary = resolve_boundary_policy(root, config, provider, workspace=workspace)
    if boundary.get("provider_home"):
        Path(str(boundary["provider_home"])).mkdir(parents=True, exist_ok=True)
    run_dir = run_root(root, task_id, attempt)
    capsule_dir = run_dir / "capsule"
    evidence_dir = evidence_root(root, task_id, attempt)
    capsule_dir.mkdir(parents=True, exist_ok=True)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    repair_request = active_repair_change_request(normalize_change_requests(task.get("change_requests")))
    repair_context = capsule_repair_context(root, config, task, repair_request) if repair_request else {}
    execution_mode = str(repair_context.get("mode") or "standard")
    task_write_scope = as_list(repair_context.get("allowed_paths")) if repair_context else as_list(task.get("write_scope"))
    task_acceptance = (
        [
            "The change-request repair gate passes in the target worktree.",
            "Only allowed repair paths are changed unless Supervisor has approved scope expansion.",
            "Current-attempt evidence includes repair gate output and changed paths.",
        ]
        if repair_context
        else as_list(task.get("acceptance"))
    )

    task_packet = {
        "task_id": task_id,
        "attempt": attempt,
        "execution_mode": execution_mode,
        "title": task.get("title", ""),
        "lane": task.get("lane", ""),
        "priority": task.get("priority", ""),
        "goal": str(repair_context.get("blocking_reason") or task.get("goal", "")),
        "status": task.get("status", ""),
        "verify_status": task.get("verify_status", ""),
        "acceptance": task_acceptance,
        "original_task_background": {
            "goal": task.get("goal", ""),
            "acceptance": as_list(task.get("acceptance")),
            "affected_tests": as_list(task.get("affected_tests")),
        }
        if repair_context
        else {},
        "repair": repair_context,
        "write_scope": task_write_scope,
        "conflict_scope": task_write_scope if repair_context else as_list(task.get("conflict_scope")),
        "read_scope": as_list(task.get("read_scope")),
        "forbidden_scope": as_list(task.get("forbidden_scope")),
        "governance_mode": governance_mode(config),
        "affected_tests": [] if repair_context else as_list(task.get("affected_tests")),
        "input_contracts": as_list(task.get("input_contracts")),
        "output_contracts": as_list(task.get("output_contracts")),
        "failure_packets": latest_task_failure_packets(root, task_id, limit=3),
    }
    artifact_manifest = {
        "task_id": task_id,
        "attempt": attempt,
        "claim_id": str(task.get("claim_id") or ""),
        "run_id": str(task.get("run_id") or ""),
        "execution_mode": execution_mode,
        "repair_cr_id": str((repair_request or {}).get("id") or ""),
        "generated_at": now_iso(),
        "read_scope": task_packet["read_scope"],
        "artifacts": artifact_candidates(root, config, task_packet["read_scope"]),
    }
    worker_boundary = {
        "provider": boundary.get("provider", {}),
        "boundary_grade": boundary.get("boundary_grade", ""),
        "jail_enabled": bool(boundary.get("jail_enabled")),
        "jail_available": bool(boundary.get("jail_available")),
        "jail_kind": boundary.get("jail_kind", ""),
        "can_sync_back": bool(boundary.get("can_sync_back")),
        "review_only": bool(boundary.get("review_only")),
        "reason": boundary.get("reason", ""),
    }
    workspace_manifest = {
        "task_id": task_id,
        "attempt": attempt,
        "generated_at": now_iso(),
        "workspace": "$WORKSPACE",
        "boundary": worker_boundary,
        "isolated_workspace": load_metadata(root, task_id),
        "artifact_baseline": runtime_artifact_baseline(workspace),
    }
    context_pack = build_context_pack(root, task_id, role="executor", request_type="initial", request_id="initial")
    context_pack_file = persist_context_pack(root, task_id, context_pack, request_id="initial")
    supervisor_contract_prompt = render_prompt("orchx.run_capsule.supervisor_contract")
    supervisor_contract = supervisor_contract_prompt.text
    write_json(capsule_dir / "task_packet.json", task_packet)
    artifact_manifest = write_append_only_json_with_latest(
        record_dir=capsule_dir / "artifact-manifests",
        prefix="artifact_manifest",
        latest_path=capsule_dir / "artifact_manifest.json",
        payload=artifact_manifest,
    )
    write_json(capsule_dir / "workspace_manifest.json", workspace_manifest)
    (capsule_dir / "supervisor_contract.md").write_text(supervisor_contract, encoding="utf-8")
    capsule_files = {
        "task_packet": capsule_dir / "task_packet.json",
        "artifact_manifest": capsule_dir / "artifact_manifest.json",
        "workspace_manifest": capsule_dir / "workspace_manifest.json",
        "supervisor_contract": capsule_dir / "supervisor_contract.md",
    }
    capsule_manifest = {
        "task_id": task_id,
        "attempt": attempt,
        "claim_id": str(task.get("claim_id") or ""),
        "run_id": str(task.get("run_id") or ""),
        "generated_at": now_iso(),
        "files": {
            name: stat_artifact(path, display_path=str(path.relative_to(root)))
            for name, path in capsule_files.items()
        },
        "task_packet_sha256": sha256_file(capsule_files["task_packet"]),
        "supervisor_contract_prompt": supervisor_contract_prompt.metadata(),
    }
    write_json(capsule_dir / "capsule_manifest.json", capsule_manifest)
    receipt = {
        "task_id": task_id,
        "attempt": attempt,
        "claim_id": str(task.get("claim_id") or ""),
        "run_id": str(task.get("run_id") or ""),
        "status": "running",
        "execution_mode": execution_mode,
        "repair_cr_id": str((repair_request or {}).get("id") or ""),
        "started_at": now_iso(),
        "provider": provider_public(provider),
        "boundary": boundary,
        "capsule_dir": str(capsule_dir),
        "capsule_manifest": str(capsule_dir / "capsule_manifest.json"),
        "task_packet_sha256": capsule_manifest["task_packet_sha256"],
        "artifact_manifest": str(capsule_dir / "artifact_manifest.json"),
        "workspace_manifest": str(capsule_dir / "workspace_manifest.json"),
        "context_pack": str(context_pack_file),
        "supervisor_contract_prompt": supervisor_contract_prompt.metadata(),
        "log_path": "",
        "trace_path": "",
        "exit_code": None,
        "blocked_reason": "",
    }
    write_json(
        run_dir / "run_receipt.json",
        mask_sensitive_value(receipt, redaction_patterns),
    )
    return {
        "task_id": task_id,
        "attempt": attempt,
        "claim_id": str(task.get("claim_id") or ""),
        "run_id": str(task.get("run_id") or ""),
        "run_dir": str(run_dir),
        "capsule_dir": str(capsule_dir),
        "evidence_dir": str(evidence_dir),
        "run_receipt": str(run_dir / "run_receipt.json"),
        "capsule_manifest": str(capsule_dir / "capsule_manifest.json"),
        "task_packet_sha256": capsule_manifest["task_packet_sha256"],
        "artifact_manifest": str(capsule_dir / "artifact_manifest.json"),
        "workspace_manifest": str(capsule_dir / "workspace_manifest.json"),
        "context_pack": str(context_pack_file),
        "supervisor_contract": str(capsule_dir / "supervisor_contract.md"),
        "provider": provider_public(provider),
        "boundary": boundary,
    }


def update_run_receipt(
    root: Path,
    task_id: str,
    *,
    status: str,
    exit_code: int | None = None,
    log_path: str = "",
    trace_path: str = "",
    blocked_reason: str = "",
) -> dict[str, Any]:
    config = load_config(root)
    redaction_patterns = normalize_sensitive_patterns(config_get(config, "trace.redact_patterns", []))
    task = find_task_payload(root, task_id)
    metadata = load_metadata(root, task_id)
    fence = metadata.get("task_fence") if isinstance(metadata.get("task_fence"), dict) else {}
    attempt = int(fence.get("attempt") or current_attempt(task))
    path = run_root(root, task_id, attempt) / "run_receipt.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        payload = {"task_id": task_id, "attempt": attempt, "started_at": "", "provider": {}, "boundary": {}}
    finished_at = now_iso()
    normalized_status = str(status or "").strip().lower()
    outcome_status = {
        "ok": "succeeded",
        "success": "succeeded",
        "completed": "succeeded",
        "finished": "succeeded",
        "succeeded": "succeeded",
        "blocked": "blocked",
        "failed": "failed",
        "error": "failed",
        "frozen": "frozen",
        "changes_requested": "changes_requested",
    }.get(normalized_status, normalized_status or "failed")
    payload.update(
        {
            "status": outcome_status,
            "completed_at": finished_at,
            "finished_at": finished_at,
            "exit_code": exit_code,
            "log_path": log_path or payload.get("log_path", ""),
            "trace_path": trace_path or payload.get("trace_path", ""),
            "blocked_reason": blocked_reason,
            "task_id": task_id,
            "attempt": attempt,
            "claim_id": str(fence.get("claim_id") or task.get("claim_id") or payload.get("claim_id") or ""),
            "run_id": str(fence.get("run_id") or task.get("run_id") or payload.get("run_id") or ""),
            "current_attempt_at_write": current_attempt(task),
            "current_claim_id_at_write": str(task.get("claim_id") or ""),
            "worker_outcome": {
                "status": outcome_status,
                "finished_at": finished_at,
                "exit_code": exit_code,
                "reason": blocked_reason,
                "evidence_ids": [
                    value
                    for value in (log_path or payload.get("log_path", ""), trace_path or payload.get("trace_path", ""))
                    if value
                ],
            },
        }
    )
    payload = mask_sensitive_value(payload, redaction_patterns)
    if receipt_is_failure(payload):
        evidence_refs: list[Any] = []
        if payload.get("log_path"):
            evidence_refs.append({"type": "log", "path": str(payload.get("log_path"))})
        if payload.get("trace_path"):
            evidence_refs.append({"type": "trace", "path": str(payload.get("trace_path"))})
        packet = failure_packet_from_result(
            root,
            task_id,
            status=str(payload.get("status") or ""),
            reason=str(payload.get("blocked_reason") or payload.get("status") or "worker_failed"),
            attempt=attempt,
            run_id=str(payload.get("run_id") or ""),
            claim_id=str(payload.get("claim_id") or ""),
            evidence_refs=evidence_refs,
            details={
                "exit_code": payload.get("exit_code"),
                "log_path": payload.get("log_path"),
                "trace_path": payload.get("trace_path"),
                "boundary": payload.get("boundary"),
            },
        )
        payload["failure_packet"] = mask_sensitive_value(packet, redaction_patterns)
    write_json(path, payload)
    return payload


def receipt_is_failure(payload: dict[str, Any]) -> bool:
    status = str(payload.get("status") or "").strip().lower()
    if status in {"blocked", "failed", "error", "timeout", "cancelled"}:
        return True
    try:
        exit_code = int(payload.get("exit_code"))
    except (TypeError, ValueError):
        exit_code = 0
    return exit_code != 0


def capsule_repair_context(
    root: Path,
    config: dict[str, Any],
    task: dict[str, Any],
    request: dict[str, Any] | None,
) -> dict[str, Any]:
    if not request:
        return {}
    target = resolve_workspace_path(root, config, "workspace.target")
    allowed_paths = as_list(request.get("allowed_paths")) or as_list(task.get("write_scope"))
    return {
        "mode": "change_request_repair",
        "cr_id": str(request.get("id") or ""),
        "status": str(request.get("status") or ""),
        "blocking_reason": str(request.get("blocking_reason") or request.get("reason") or ""),
        "allowed_paths": allowed_paths,
        "required_patterns": contract_predicates(request.get("required_patterns")),
        "forbidden_patterns": contract_predicates(request.get("forbidden_patterns")),
        "verification_command_ids": as_list(request.get("verification_command_ids")),
        "target_worktree": str(request.get("target_worktree") or target),
        "failure_count": int(request.get("failure_count") or 0),
        "required_output": [
            "actual diff in allowed_paths",
            "repair gate result from the current attempt",
            "repair plan and changed paths if the CR is reason-only",
        ],
    }


def persist_runtime_artifacts(root: Path, task_id: str, metadata: dict[str, Any]) -> dict[str, Any]:
    task = find_task_payload(root, task_id)
    fence = metadata.get("task_fence") if isinstance(metadata.get("task_fence"), dict) else {}
    attempt = int(fence.get("attempt") or current_attempt(task))
    isolated_target = Path(str(metadata.get("isolated_target") or ""))
    workspace_manifest_path = run_root(root, task_id, attempt) / "capsule" / "workspace_manifest.json"
    try:
        workspace_manifest = json.loads(workspace_manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        workspace_manifest = {}
    artifact_baseline = (
        workspace_manifest.get("artifact_baseline")
        if isinstance(workspace_manifest.get("artifact_baseline"), dict)
        else {}
    )
    target = evidence_root(root, task_id, attempt) / "artifacts"
    repair_request = active_repair_change_request(normalize_change_requests(task.get("change_requests")))
    collection_mode = "change_request_repair" if repair_request else "normal"
    copied: list[dict[str, Any]] = [] if repair_request else collect_existing_evidence_artifacts(root, target)
    base_result = {
        "task_id": task_id,
        "attempt": attempt,
        "claim_id": str(fence.get("claim_id") or task.get("claim_id") or ""),
        "run_id": str(fence.get("run_id") or task.get("run_id") or ""),
        "collection_mode": collection_mode,
        "repair_cr_id": str((repair_request or {}).get("id") or ""),
        "current_attempt_at_write": current_attempt(task),
        "current_claim_id_at_write": str(task.get("claim_id") or ""),
    }
    if repair_request:
        receipt_path = run_root(root, task_id, attempt) / "run_receipt.json"
        if receipt_path.exists():
            copied.append(stat_artifact(receipt_path, display_path=str(receipt_path.relative_to(root))))
    if not isolated_target.exists():
        result = {**base_result, "status": "skipped", "reason": "isolated_target_missing", "artifacts": copied}
        return write_append_only_json_with_latest(
            record_dir=evidence_root(root, task_id, attempt) / "artifact-manifests",
            prefix="artifact_manifest",
            latest_path=evidence_root(root, task_id, attempt) / "artifact_manifest.json",
            payload=result,
        )
    for path in sorted(isolated_target.rglob("*")):
        if not runtime_artifact_candidate(path, isolated_target):
            continue
        try:
            rel = path.relative_to(isolated_target)
        except ValueError:
            continue
        rel_text = rel.as_posix()
        if repair_request and not (rel_text == ".e2e" or rel_text.startswith(".e2e/")):
            continue
        current_stat = stat_artifact(path, display_path=rel_text)
        baseline_stat = artifact_baseline.get(rel_text)
        if isinstance(baseline_stat, dict) and all(
            current_stat.get(key) == baseline_stat.get(key) for key in ("size", "sha256_head")
        ):
            continue
        destination = target / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
        copied.append(stat_artifact(destination, display_path=str(destination.relative_to(root))))
    copied = dedupe_artifacts(copied)
    result = {
        **base_result,
        "status": "ok",
        "generated_at": now_iso(),
        "artifact_count": len(copied),
        "artifacts": copied,
    }
    return write_append_only_json_with_latest(
        record_dir=evidence_root(root, task_id, attempt) / "artifact-manifests",
        prefix="artifact_manifest",
        latest_path=evidence_root(root, task_id, attempt) / "artifact_manifest.json",
        payload=result,
    )


def collect_existing_evidence_artifacts(root: Path, target: Path) -> list[dict[str, Any]]:
    if not target.exists():
        return []
    artifacts: list[dict[str, Any]] = []
    for path in sorted(target.rglob("*")):
        if not path.is_file() or path.name == "artifact_manifest.json" or path.suffix.lower() not in ARTIFACT_SUFFIXES:
            continue
        artifacts.append(stat_artifact(path, display_path=str(path.relative_to(root))))
    return artifacts


def dedupe_artifacts(artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for artifact in artifacts:
        path = str(artifact.get("path") or "")
        if not path or path in seen:
            continue
        seen.add(path)
        deduped.append(artifact)
    return deduped


def shell_exports(payload: dict[str, Any]) -> str:
    boundary = payload.get("boundary") if isinstance(payload.get("boundary"), dict) else {}
    values = {
        "ORCHX_RUN_DIR": payload.get("run_dir", ""),
        "ORCHX_RUN_RECEIPT": payload.get("run_receipt", ""),
        "ORCHX_RUN_ID": payload.get("run_id", ""),
        "ORCHX_CLAIM_ID": payload.get("claim_id", ""),
        "ORCHX_ATTEMPT": payload.get("attempt", ""),
        "ORCHX_CAPSULE_DIR": payload.get("capsule_dir", ""),
        "ORCHX_CAPSULE_TASK_PACKET": str(Path(str(payload.get("capsule_dir") or "")) / "task_packet.json"),
        "ORCHX_CAPSULE_MANIFEST": payload.get("capsule_manifest", ""),
        "ORCHX_CAPSULE_ARTIFACT_MANIFEST": payload.get("artifact_manifest", ""),
        "ORCHX_CAPSULE_WORKSPACE_MANIFEST": payload.get("workspace_manifest", ""),
        "ORCHX_CAPSULE_CONTEXT_PACK": payload.get("context_pack", ""),
        "ORCHX_CAPSULE_SUPERVISOR_CONTRACT": payload.get("supervisor_contract", ""),
        "ORCHX_EVIDENCE_DIR": payload.get("evidence_dir", ""),
    }
    lines = [f"export {key}={json.dumps(str(value))}" for key, value in values.items()]
    lines.append(boundary_shell_assignments(boundary))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create OrchX worker run capsules and receipts.")
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)

    prepare = sub.add_parser("prepare")
    prepare.add_argument("--task-id", required=True)
    prepare.add_argument("--provider", default="")
    prepare.add_argument("--workspace", default="")
    prepare.add_argument("--shell", action="store_true")

    finish = sub.add_parser("finish")
    finish.add_argument("--task-id", required=True)
    finish.add_argument("--status", required=True)
    finish.add_argument("--exit-code", type=int)
    finish.add_argument("--log-path", default="")
    finish.add_argument("--trace-path", default="")
    finish.add_argument("--blocked-reason", default="")

    args = parser.parse_args(argv)
    root = repo_root(args.root)
    if args.command == "prepare":
        workspace = Path(args.workspace).resolve() if args.workspace else None
        payload = build_capsule(root, args.task_id, provider_id=args.provider, workspace=workspace)
        print(shell_exports(payload) if args.shell else json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    payload = update_run_receipt(
        root,
        args.task_id,
        status=args.status,
        exit_code=args.exit_code,
        log_path=args.log_path,
        trace_path=args.trace_path,
        blocked_reason=args.blocked_reason,
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
