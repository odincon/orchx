"""Runtime helpers for OrchX autopilot worker execution.

This module contains process-level worker launch and conservative artifact
reconciliation.  It is intentionally project-neutral and only reads OrchX
state plus profile configuration.
"""

from __future__ import annotations

import os
import json
import signal
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, resolve_path, safe_name
from orchx.execution.lifecycle import build_startup_evidence
from orchx.execution.run_capsule import current_attempt, evidence_root, run_root, sha256_file
from orchx.state import StateRepository, has_evidence, lease_is_active, parse_iso_datetime
from orchx.supervision.process_registry import ProcessRegistry


RUNNING_STATUSES = {"claimed", "in_progress", "running"}
DEFAULT_STALE_WORKER_CLEANUP_SECONDS = 900


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def verification_env(root: Path) -> dict[str, str]:
    env = os.environ.copy()
    pythonpath = str(root / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = pythonpath if not existing else f"{pythonpath}{os.pathsep}{existing}"
    return env


def click_verifier_env(root: Path, workspace: Path, env_file: str = "") -> dict[str, str]:
    env = verification_env(root)
    if env_file:
        env.update(read_env_file(workspace, env_file))
    return env


def read_env_file(workspace: Path, env_file: str) -> dict[str, str]:
    path = Path(env_file).expanduser()
    if not path.is_absolute():
        path = (workspace / path).resolve()
    if not path.exists() or not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        values[key] = value.strip().strip('"').strip("'")
    return values


def dispatch_preflight_modes(config: dict[str, Any], *, allow_no_sandbox: bool) -> list[str]:
    configured = str(config_get(config, "codex.execution_mode", "sandbox") or "sandbox").strip().lower()
    if configured in {"no-sandbox", "nosandbox", "danger-full-access"}:
        return ["no-sandbox"] if allow_no_sandbox else ["sandbox"]
    return ["sandbox", "no-sandbox"] if allow_no_sandbox else ["sandbox"]


def run_worker_commands(
    root: Path,
    config: dict[str, Any],
    commands: list[tuple[str, list[str]]],
    *,
    remote: bool,
    parallel: int,
    env_overrides: dict[str, str] | None = None,
    on_poll: Any | None = None,
    should_stop: Any | None = None,
    run_id: str = "",
) -> int:
    log_dir = resolve_path(root, config_get(config, "logging.dir", "state/logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    pending = list(commands)
    running: list[tuple[str, int, subprocess.Popen[bytes], Any, Path]] = []
    worst_exit = 0
    prefix = "remote" if remote else "worker"
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    configured_redactions = config_get(config, "trace.redact_patterns", [])
    if isinstance(configured_redactions, list) and configured_redactions:
        env["ORCHX_TRACE_REDACT_PATTERNS"] = json.dumps(
            [str(item) for item in configured_redactions if str(item).strip()],
            ensure_ascii=False,
        )
    effective_run_id = str(run_id or env.get("ORCHX_RUN_ID") or "standalone")
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    registry = ProcessRegistry(state_dir, effective_run_id)

    def stop_running(exit_code: int = 130) -> int:
        nonlocal running
        receipt = registry.terminate(
            request_id=f"runtime-stop-{safe_name(effective_run_id)}",
            grace_seconds=5.0,
        )
        for _, _, process, handle, _ in running:
            try:
                process.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                pass
            registry.mark_exited(process.pid, process.poll())
            handle.close()
        running = []
        return max(worst_exit, exit_code if not receipt.get("survivors") else 137)

    try:
        while pending or running:
            while pending and len(running) < parallel:
                module, command = pending.pop(0)
                task = StateRepository(root).get_task(module) or {}
                attempt = max(1, current_attempt(task))
                attempt_dir = state_dir / "runs" / safe_name(effective_run_id) / safe_name(module) / str(attempt)
                attempt_dir.mkdir(parents=True, exist_ok=True)
                log_path = attempt_dir / "worker.log"
                handle = log_path.open("ab")
                handle.write(
                    f"\n--- orchx worker start run={effective_run_id} task={module} attempt={attempt} at={now_iso()} ---\n".encode()
                )
                handle.flush()
                child_env = dict(env)
                child_env["ORCHX_WORKER_LOG_PATH"] = str(log_path)
                child_env["ORCHX_OUTPUT_CAPTURED"] = "1"
                process = subprocess.Popen(
                    command,
                    cwd=root,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    env=child_env,
                    start_new_session=True,
                )
                registry.register(
                    task_id=module,
                    attempt=attempt,
                    role="remote-worker" if remote else "worker",
                    pid=process.pid,
                    pgid=os.getpgid(process.pid),
                    sid=os.getsid(process.pid),
                    log_path=str(log_path),
                )
                latest_pointer = log_dir / f"{prefix}-{safe_name(module)}.latest.json"
                latest_pointer.write_text(
                    json.dumps(
                        {
                            "run_id": effective_run_id,
                            "task_id": module,
                            "attempt": attempt,
                            "log_path": str(log_path),
                            "pid": process.pid,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                legacy_log = log_dir / f"{prefix}-{safe_name(module)}.log"
                if not legacy_log.exists():
                    try:
                        legacy_log.symlink_to(log_path)
                    except OSError:
                        pass
                running.append((module, attempt, process, handle, log_path))

            time.sleep(0.5)
            stop_requested = False
            if should_stop is not None:
                try:
                    stop_requested = bool(should_stop())
                except Exception:
                    stop_requested = False
            if stop_requested:
                return stop_running()
            if on_poll is not None:
                try:
                    on_poll()
                except Exception:
                    pass
            still_running = []
            for module, attempt, process, handle, log_path in running:
                code = process.poll()
                if code is None:
                    still_running.append((module, attempt, process, handle, log_path))
                    continue
                handle.close()
                registry.mark_exited(process.pid, code)
                worst_exit = max(worst_exit, code or 0)
            running = still_running
    except BaseException:
        stop_running()
        raise

    return worst_exit


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _current_attempt_artifacts(root: Path, task_id: str, task: dict[str, Any]) -> dict[str, Any]:
    attempt = current_attempt(task)
    run_dir = run_root(root, task_id, attempt)
    evidence_dir = evidence_root(root, task_id, attempt)
    return {
        "attempt": attempt,
        "run_receipt": _read_json(run_dir / "run_receipt.json"),
        "sync_back_receipt": _read_json(run_dir / "sync_back_receipt.json"),
        "artifact_manifest": _read_json(evidence_dir / "artifact_manifest.json"),
        "capsule_manifest": _read_json(run_dir / "capsule" / "capsule_manifest.json"),
    }


def _artifact_matches_attempt(payload: dict[str, Any], task_id: str, attempt: int) -> bool:
    if not payload:
        return False
    payload_task = str(payload.get("task_id") or task_id)
    payload_attempt = payload.get("attempt")
    try:
        payload_attempt_int = int(payload_attempt)
    except (TypeError, ValueError):
        payload_attempt_int = attempt
    return payload_task == task_id and payload_attempt_int == attempt


def _receipt_terminal_for_review(receipt: dict[str, Any]) -> bool:
    if not receipt:
        return False
    status = str(receipt.get("status") or "").strip().lower()
    if status in {"succeeded", "finished", "completed", "success", "ok"}:
        return True
    has_terminal_marker = bool(receipt.get("terminal_at") or receipt.get("completed_at") or receipt.get("finished_at"))
    return has_terminal_marker and int(receipt.get("exit_code") or 0) == 0 and status in {"", "running"}


def _capsule_manifest_matches_receipt(root: Path, task_id: str, attempt: int, receipt: dict[str, Any], manifest: dict[str, Any]) -> bool:
    """Validate the pinned worker capsule when present.

    Older receipts did not carry a capsule manifest, so absence is accepted for
    backwards compatibility. A present manifest must match the current attempt
    and task packet digest before its receipt can advance task state.
    """

    if not manifest:
        return True
    if not _artifact_matches_attempt(manifest, task_id, attempt):
        return False
    for key in ("run_id", "claim_id"):
        receipt_value = str(receipt.get(key) or "")
        manifest_value = str(manifest.get(key) or "")
        if receipt_value and manifest_value and receipt_value != manifest_value:
            return False
    expected = str(manifest.get("task_packet_sha256") or "")
    if not expected:
        files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
        task_packet = files.get("task_packet") if isinstance(files.get("task_packet"), dict) else {}
        expected = str(task_packet.get("sha256_head") or "")
    if not expected:
        return True
    task_packet_path = run_root(root, task_id, attempt) / "capsule" / "task_packet.json"
    if not task_packet_path.is_file():
        return False
    return sha256_file(task_packet_path) == expected


def reconcile_finished_worker_artifacts(
    root: Path,
    config: dict[str, Any],
    task_ids: list[str],
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Move stuck worker tasks to review when objective evidence has landed."""

    repo = StateRepository(root)
    reconciled: list[dict[str, Any]] = []
    for task_id in task_ids:
        task = repo.get_task(task_id)
        if not isinstance(task, dict):
            continue
        if str(task.get("status") or "") not in RUNNING_STATUSES:
            continue
        if has_evidence(task.get("evidence")) and str(task.get("status") or "") == "review":
            continue
        worker_id = str(task.get("owner") or f"worker-{task_id}")
        evidence = build_startup_evidence(root, worker_id)
        if evidence.get("process_alive"):
            continue
        current = _current_attempt_artifacts(root, task_id, task)
        attempt = int(current.get("attempt") or 1)
        run_receipt = current.get("run_receipt") if isinstance(current.get("run_receipt"), dict) else {}
        sync_back_receipt = current.get("sync_back_receipt") if isinstance(current.get("sync_back_receipt"), dict) else {}
        artifact_manifest = current.get("artifact_manifest") if isinstance(current.get("artifact_manifest"), dict) else {}
        capsule_manifest = current.get("capsule_manifest") if isinstance(current.get("capsule_manifest"), dict) else {}
        if not _artifact_matches_attempt(run_receipt, task_id, attempt):
            continue
        if not _receipt_terminal_for_review(run_receipt):
            continue
        if not _capsule_manifest_matches_receipt(root, task_id, attempt, run_receipt, capsule_manifest):
            continue
        if sync_back_receipt and not _artifact_matches_attempt(sync_back_receipt, task_id, attempt):
            continue
        if artifact_manifest and not _artifact_matches_attempt(artifact_manifest, task_id, attempt):
            continue
        sync_status = str(sync_back_receipt.get("status") or "").strip().lower()
        if sync_back_receipt and sync_status not in {"ok", "skipped", "partial_ok"}:
            continue
        artifact_status = str(artifact_manifest.get("status") or "").strip().lower()
        if artifact_manifest and artifact_status in {"blocked", "failed", "error"}:
            continue
        review_evidence = [
            "autopilot reconciliation: current attempt run receipt is terminal",
            f"autopilot reconciliation: worker_id={safe_name(worker_id)} attempt={attempt}",
            f"autopilot reconciliation: run_status={run_receipt.get('status', '')} sync_back={sync_status or 'missing'}",
        ]
        try:
            repo.mutate_task(
                task_id,
                "review",
                {
                    "evidence": review_evidence,
                    "verify_status": str(task.get("verify_status") or "pending"),
                },
            )
        except ValueError as exc:
            reconciled.append({"task_id": task_id, "status": "error", "error": str(exc)})
            continue
        repo.append_event(
            kind="task",
            source="autopilot-reconciler",
            level="info",
            message=f"task {task_id}: reconciled finished worker artifacts into review",
            task_id=task_id,
        )
        reconciled.append(
            {
                "task_id": task_id,
                "status": "review",
                "worker_id": safe_name(worker_id),
                "attempt": attempt,
            }
        )
    return reconciled


def reconcile_stale_running_tasks(
    root: Path,
    config: dict[str, Any],
    task_ids: list[str] | None = None,
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Release dead active task locks after worker evidence goes stale.

    This is intentionally conservative: a task is only blocked when the worker
    process is not alive, no lease is still active, and neither heartbeat nor
    log activity has moved within the configured stale window.  Tasks that
    already have evidence are promoted to review instead of being blocked.
    """

    repo = StateRepository(root)
    selected = {str(task_id) for task_id in (task_ids or []) if str(task_id)}
    threshold = stale_worker_cleanup_seconds(config)
    if threshold <= 0 and not force:
        return []

    now = datetime.now(tz=UTC)
    reconciled: list[dict[str, Any]] = []
    for task_id, task in sorted(repo.task_map().items()):
        if selected and task_id not in selected:
            continue
        if not isinstance(task, dict):
            continue
        if str(task.get("status") or "") not in RUNNING_STATUSES:
            continue

        owner = str(task.get("owner") or f"worker-{task_id}")
        worker_id = safe_name(owner or f"worker-{task_id}")
        evidence = build_startup_evidence(root, worker_id)

        if evidence.get("process_alive") and not force:
            continue
        if lease_is_active(task.get("lease_expires_at")) and not force:
            continue

        finished = reconcile_finished_worker_artifacts(root, config, [task_id], force=True)
        if finished:
            reconciled.extend(finished)
            continue

        latest_activity = latest_task_worker_activity(task, evidence, None)
        if latest_activity and not force:
            age = (now - latest_activity).total_seconds()
            if age < threshold:
                continue

        if stale_task_should_requeue_after_manual_stop(root, config, task):
            reason = "manual_stop_resume: inactive worker belonged to an interrupted run and can be retried"
            try:
                repo.mutate_task(
                    task_id,
                    "requeue",
                    {
                        "reason": reason,
                        "evidence": [
                            "autopilot stale cleanup: requeued inactive worker after manual stop/terminate",
                            f"autopilot stale cleanup: worker_id={worker_id}",
                        ],
                    },
                )
            except ValueError as exc:
                reconciled.append({"task_id": task_id, "status": "error", "error": str(exc)})
                continue
            repo.append_event(
                kind="task",
                source="autopilot-stale-cleanup",
                level="warning",
                message=f"task {task_id}: requeued inactive worker after manual stop owner={worker_id}",
                task_id=task_id,
            )
            reconciled.append({"task_id": task_id, "status": "ready", "worker_id": worker_id, "reason": reason})
            continue

        reason = stale_task_block_reason(task_id, worker_id, evidence, latest_activity, threshold)
        try:
            repo.mutate_task(task_id, "block", {"reason": reason})
        except ValueError as exc:
            reconciled.append({"task_id": task_id, "status": "error", "error": str(exc)})
            continue
        repo.append_event(
            kind="task",
            source="autopilot-stale-cleanup",
            level="warning",
            message=f"task {task_id}: blocked stale inactive worker owner={worker_id}",
            task_id=task_id,
        )
        reconciled.append(
            {
                "task_id": task_id,
                "status": "blocked",
                "worker_id": worker_id,
                "reason": reason,
                "latest_activity_at": latest_activity.isoformat() if latest_activity else "",
            }
        )
    return reconciled


def stale_worker_cleanup_seconds(config: dict[str, Any]) -> int:
    configured = config_get(config, "autopilot.stale_worker_cleanup_seconds")
    if configured in (None, ""):
        return DEFAULT_STALE_WORKER_CLEANUP_SECONDS
    try:
        return max(0, int(float(configured)))
    except (TypeError, ValueError):
        return DEFAULT_STALE_WORKER_CLEANUP_SECONDS


def candidate_worker_log_path(log_dir: Path, worker_id: str, task_id: str) -> Path | None:
    candidates = [
        log_dir / f"{safe_name(worker_id)}.log",
        log_dir / f"worker-{safe_name(task_id)}.log",
    ]
    for path in candidates:
        if path.exists() and path.is_file():
            return path
    return candidates[0]


def stale_task_should_requeue_after_manual_stop(root: Path, config: dict[str, Any], task: dict[str, Any]) -> bool:
    """Return true when a dead active task is safe to retry after an operator stop.

    A normal stale worker remains blocked so the supervisor notices possible
    lost work.  A task that was already claimed when an operator requested an
    autopilot stop is different: that is an interrupted attempt, not a product
    failure.  Requeueing it gives long runs real breakpoint/resume behavior.
    """

    enabled = config_get(config, "autopilot.requeue_stale_after_manual_stop", True)
    if str(enabled).strip().lower() in {"0", "false", "no", "off"}:
        return False
    claimed_at = parse_iso_datetime(task.get("claimed_at")) or parse_iso_datetime(task.get("heartbeat_at"))
    if claimed_at is None:
        return False
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    stop_times = []
    for path in [state_dir / "autopilot/stop.json", *sorted((state_dir / "autopilot/runs").glob("*.json"))[-20:]]:
        payload = read_json_object(path)
        if not payload:
            continue
        if path.name == "stop.json":
            stop_time = parse_iso_datetime(payload.get("requested_at"))
            if stop_time is not None:
                stop_times.append(stop_time)
            continue
        stop_reason = str(payload.get("stop_reason") or "")
        if stop_reason not in {"manual_terminate", "stop_requested"}:
            continue
        stop_time = parse_iso_datetime(payload.get("stopped_at")) or parse_iso_datetime(payload.get("stop_requested_at"))
        if stop_time is not None:
            stop_times.append(stop_time)
    return any(stop_time >= claimed_at for stop_time in stop_times)


def read_json_object(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def latest_task_worker_activity(
    task: dict[str, Any],
    evidence: dict[str, Any],
    log_path: Path | None,
) -> datetime | None:
    candidates: list[datetime] = []
    for key in ("heartbeat_at", "updated_at", "claimed_at", "evidence_appended_at"):
        parsed = parse_iso_datetime(task.get(key))
        if parsed is not None:
            candidates.append(parsed)
    for key in ("heartbeat_at", "prompt_sent_at"):
        parsed = parse_iso_datetime(evidence.get(key))
        if parsed is not None:
            candidates.append(parsed)
    if log_path is not None:
        try:
            candidates.append(datetime.fromtimestamp(log_path.stat().st_mtime, tz=UTC))
        except OSError:
            pass
    return max(candidates) if candidates else None


def stale_task_block_reason(
    task_id: str,
    worker_id: str,
    evidence: dict[str, Any],
    latest_activity: datetime | None,
    threshold_seconds: int,
) -> str:
    classification = str(evidence.get("classification") or "unknown")
    status = str(evidence.get("status") or "unknown")
    latest = latest_activity.isoformat() if latest_activity else "none"
    return (
        "stale_worker_inactive: active task has no live worker process and no recent "
        f"heartbeat/log activity; task={task_id} worker={worker_id} "
        f"status={status} classification={classification} latest_activity_at={latest} "
        f"threshold_seconds={threshold_seconds}"
    )
