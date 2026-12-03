"""Worker lifecycle state and startup evidence for OrchX.

The lifecycle layer is intentionally transport-agnostic.  It records what the
supervisor can prove about a worker session without treating tmux panes, Codex
logs, or remote shells as the source of truth.
"""

from __future__ import annotations

import hashlib
import fcntl
import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import resolve_workspace_path, safe_name, tail_lines
from orchx.state import StateRepository, normalize_write_scope


LIFECYCLE_STATUSES = {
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
}
READY_STATUSES = {"ready_for_prompt", "prompt_sent", "prompt_accepted", "running", "finished"}
TERMINAL_STATUSES = {"finished", "stale_finish", "failed", "blocked"}
STARTUP_CLASSIFICATIONS = {
    "trust_required",
    "tool_permission_required",
    "prompt_misdelivery",
    "prompt_acceptance_timeout",
    "transport_dead",
    "worker_crashed",
    "unknown",
}

TRUST_RE = re.compile(r"\b(trust|trusted\s+workspace|do\s+you\s+trust)\b", re.I)
PERMISSION_RE = re.compile(r"\b(permission|approval\s+required|allow\s+this|approve)\b", re.I)
PROMPT_ACCEPTED_RE = re.compile(
    r"\b(prompt\s+accepted|task\s+received|starting\s+work|analysis|thinking|running)\b",
    re.I,
)
PROMPT_MISDELIVERY_RE = re.compile(
    r"(command\s+not\s+found|syntax\s+error|bash: .*: No such file|zsh: .*not found|sent to shell)",
    re.I,
)
CRASH_RE = re.compile(r"\b(segmentation fault|panic|traceback|worker crashed|codex cli exited)\b", re.I)
FINISHED_RE = re.compile(r"(✅\s*Worker\s+完成|worker\s+completed|worker\s+finished|已释放锁)", re.I)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class LifecycleEvent:
    event_id: str
    seq: int
    kind: str
    worker_id: str
    status: str
    timestamp: str
    task_id: str = ""
    run_id: str = ""
    claim_id: str = ""
    attempt: str = ""
    provenance: str = "worker"
    confidence: str = "medium"
    detail: str = ""
    fingerprint: str = ""
    dedupe_key: str = ""
    payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "seq": self.seq,
            "kind": self.kind,
            "worker_id": self.worker_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "claim_id": self.claim_id,
            "attempt": self.attempt,
            "status": self.status,
            "provenance": self.provenance,
            "confidence": self.confidence,
            "detail": self.detail,
            "timestamp": self.timestamp,
            "fingerprint": self.fingerprint,
            "dedupe_key": self.dedupe_key,
            "payload": self.payload or {},
        }


def normalize_lifecycle_status(status: str) -> str:
    value = str(status or "").strip().lower().replace("-", "_")
    if value not in LIFECYCLE_STATUSES:
        raise ValueError(f"unknown worker lifecycle status: {status}")
    return value


def worker_events_path(root: Path) -> Path:
    return StateRepository(root).state_dir / "worker-events.jsonl"


def load_worker_events(root: Path, *, worker_id: str = "", limit: int = 200) -> list[dict[str, Any]]:
    path = worker_events_path(root)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        if worker_id and str(payload.get("worker_id") or "") != worker_id:
            continue
        rows.append(payload)
    rows.sort(key=lambda item: int(item.get("seq") or 0), reverse=True)
    return rows[: max(1, int(limit))]


def record_worker_lifecycle(
    root: Path,
    *,
    worker_id: str,
    status: str,
    kind: str = "lifecycle",
    task_id: str = "",
    provenance: str = "worker",
    confidence: str = "medium",
    detail: str = "",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Append a structured worker lifecycle event and upsert worker state."""

    worker = safe_name(worker_id)
    if not worker:
        raise ValueError("worker_id is required")
    normalized_status = normalize_lifecycle_status(status)
    repo = StateRepository(root)
    payload = dict(payload or {})
    task = repo.get_task(task_id) if task_id else None
    task = task if isinstance(task, dict) else {}
    run_id = str(payload.get("run_id") or task.get("run_id") or "")
    claim_id = str(payload.get("claim_id") or task.get("claim_id") or "")
    attempt = str(payload.get("attempt") or task.get("attempt") or "")
    if run_id:
        payload["run_id"] = run_id
    if claim_id:
        payload["claim_id"] = claim_id
    if attempt:
        payload["attempt"] = attempt
    path = repo.state_dir / "worker-events.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    timestamp = now_iso()
    event: dict[str, Any]
    with lock_path.open("a+", encoding="utf-8") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        seq = next_worker_event_seq(path)
        body = {
            "kind": kind,
            "worker_id": worker,
            "task_id": str(task_id or ""),
            "run_id": run_id,
            "claim_id": claim_id,
            "attempt": attempt,
            "status": normalized_status,
            "provenance": str(provenance or "worker"),
            "confidence": normalize_confidence(confidence),
            "detail": str(detail or ""),
            "timestamp": timestamp,
            "payload": payload,
        }
        fingerprint = event_fingerprint(body)
        event = LifecycleEvent(
            event_id=f"we-{seq:06d}-{fingerprint[:10]}",
            seq=seq,
            fingerprint=fingerprint,
            dedupe_key=dedupe_key(body),
            **body,
        ).to_dict()
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    upsert_worker_record(repo, worker, normalized_status, task_id=str(task_id or ""), payload=payload)
    repo.append_event(
        kind="worker_lifecycle",
        source=worker,
        level="info" if normalized_status not in {"failed", "blocked"} else "warning",
        message=f"{worker}: {normalized_status}",
    )
    return event


def next_worker_event_seq(path: Path) -> int:
    if not path.exists():
        return 1
    count = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.strip():
            count += 1
    return count + 1


def event_fingerprint(payload: dict[str, Any]) -> str:
    stable = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def dedupe_key(payload: dict[str, Any]) -> str:
    parts = [
        str(payload.get("worker_id") or ""),
        str(payload.get("task_id") or ""),
        str(payload.get("run_id") or ""),
        str(payload.get("claim_id") or ""),
        str(payload.get("attempt") or ""),
        str(payload.get("kind") or ""),
        str(payload.get("status") or ""),
        str(payload.get("detail") or ""),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


def normalize_confidence(value: str) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in {"high", "medium", "low"} else "medium"


def upsert_worker_record(
    repo: StateRepository,
    worker_id: str,
    status: str,
    *,
    task_id: str = "",
    payload: dict[str, Any],
) -> None:
    workers = repo.load_custom_workers()
    timestamp = now_iso()
    found = False
    for worker in workers:
        if str(worker.get("name") or "") != worker_id:
            continue
        worker["status"] = status
        worker["updated_at"] = timestamp
        worker["heartbeat_at"] = timestamp
        worker["agent_kind"] = worker.get("agent_kind") or "worker_lifecycle"
        worker["lifecycle_status"] = status
        if task_id:
            worker["task_id"] = task_id
        for key in (
            "command",
            "cwd",
            "prompt_sent_at",
            "prompt_accepted_at",
            "log_path",
            "provider_id",
            "adapter",
            "model",
            "local_provider",
            "provider_role",
            "boundary_grade",
            "jail_enabled",
            "run_id",
            "claim_id",
            "attempt",
            "run_receipt",
            "artifact_manifest",
        ):
            if key in payload and payload[key]:
                worker[key] = payload[key]
        found = True
        break
    if not found:
        entry: dict[str, Any] = {
            "name": worker_id,
            "role": "executor",
            "task_id": task_id or "--",
            "status": status,
            "verify_status": "unknown",
            "pid": payload.get("pid"),
            "agent_kind": "worker_lifecycle",
            "lifecycle_status": status,
            "added_at": timestamp,
            "updated_at": timestamp,
            "heartbeat_at": timestamp,
        }
        for key in (
            "command",
            "cwd",
            "prompt_sent_at",
            "prompt_accepted_at",
            "log_path",
            "provider_id",
            "adapter",
            "model",
            "local_provider",
            "provider_role",
            "boundary_grade",
            "jail_enabled",
            "run_id",
            "claim_id",
            "attempt",
            "run_receipt",
            "artifact_manifest",
        ):
            if payload.get(key):
                entry[key] = payload[key]
        workers.append(entry)
    repo._save_custom_workers(workers)


def latest_worker_record(root: Path, worker_id: str) -> dict[str, Any] | None:
    name = safe_name(worker_id)
    for worker in StateRepository(root).load_custom_workers():
        if str(worker.get("name") or "") == name:
            return worker
    return None


def observe_worker_log(root: Path, worker_id: str, log_path: Path) -> dict[str, Any]:
    """Classify a worker log snapshot and record the strongest lifecycle signal."""

    path = log_path if log_path.is_absolute() else root / log_path
    lines = tail_lines(path, 120) if path.exists() else []
    text = "\n".join(lines)
    status = "prompt_accepted"
    confidence = "medium"
    detail = "worker log observed"
    if TRUST_RE.search(text):
        status = "trust_required"
        confidence = "high"
        detail = "trust prompt detected in worker log"
    elif PERMISSION_RE.search(text):
        status = "tool_permission_required"
        confidence = "high"
        detail = "tool permission prompt detected in worker log"
    elif PROMPT_MISDELIVERY_RE.search(text):
        status = "failed"
        confidence = "high"
        detail = "prompt misdelivery signature detected"
    elif CRASH_RE.search(text):
        status = "failed"
        confidence = "high"
        detail = "worker crash signature detected"
    elif FINISHED_RE.search(text):
        status = "finished"
        confidence = "high"
        detail = "worker completion signal detected"
    elif PROMPT_ACCEPTED_RE.search(text):
        status = "prompt_accepted"
        confidence = "high"
        detail = "prompt acceptance signal detected"
    event = record_worker_lifecycle(
        root,
        worker_id=worker_id,
        status=status,
        kind="worker_observed",
        confidence=confidence,
        detail=detail,
        payload={
            "log_path": str(path),
            "log_tail": lines[-20:],
            "prompt_accepted_at": now_iso() if status == "prompt_accepted" else "",
        },
    )
    return {"event": event, "evidence": build_startup_evidence(root, worker_id, log_path=path)}


def build_startup_evidence(root: Path, worker_id: str, *, log_path: Path | None = None) -> dict[str, Any]:
    worker = latest_worker_record(root, worker_id) or {}
    raw_log_path = str(log_path or worker.get("log_path") or "").strip()
    path = Path(raw_log_path) if raw_log_path else None
    if path is not None and not path.is_absolute():
        path = root / path
    task_id = str(worker.get("task_id") or "").strip()
    pid = coerce_int(worker.get("pid")) or live_lock_pid(root, task_id)
    process_alive = process_is_alive(pid)
    prompt_sent_at = str(worker.get("prompt_sent_at") or "")
    heartbeat_at = str(worker.get("heartbeat_at") or "")
    status = str(worker.get("lifecycle_status") or worker.get("status") or "unknown")
    prompt_accepted = bool(worker.get("prompt_accepted_at")) or status in {
        "prompt_accepted",
        "running",
        "finished",
        "stale_finish",
    }
    trust = status == "trust_required"
    permission = status == "tool_permission_required"
    artifacts = write_scope_artifact_snapshot(root, worker)
    elapsed = elapsed_seconds(prompt_sent_at or str(worker.get("added_at") or ""))
    classification = classify_startup(
        status=status,
        log_text="",
        process_alive=process_alive,
        prompt_sent_at=prompt_sent_at,
        elapsed_seconds=elapsed,
        prompt_accepted=prompt_accepted,
        trust_prompt_detected=trust,
        permission_prompt_detected=permission,
    )
    return {
        "worker_id": safe_name(worker_id),
        "worker_command": str(worker.get("command") or ""),
        "cwd": str(worker.get("cwd") or ""),
        "workspace": str(worker.get("workspace") or ""),
        "prompt_sent_at": prompt_sent_at,
        "prompt_accepted": prompt_accepted,
        "heartbeat_at": heartbeat_at,
        "log_path": str(path) if path is not None else "",
        "log_tail": [],
        "log_diagnostic_only": True,
        "process_alive": process_alive,
        "pid": pid,
        "trust_prompt_detected": trust,
        "permission_prompt_detected": permission,
        "elapsed_seconds": elapsed,
        "classification": classification,
        "status": status,
        "write_scope_artifacts": artifacts,
    }


def classify_startup(
    *,
    status: str,
    log_text: str,
    process_alive: bool,
    prompt_sent_at: str,
    elapsed_seconds: int,
    prompt_accepted: bool,
    trust_prompt_detected: bool,
    permission_prompt_detected: bool,
) -> str:
    if trust_prompt_detected or status == "trust_required":
        return "trust_required"
    if permission_prompt_detected or status == "tool_permission_required":
        return "tool_permission_required"
    if PROMPT_MISDELIVERY_RE.search(log_text):
        return "prompt_misdelivery"
    if CRASH_RE.search(log_text) or (status in {"spawning", "prompt_sent", "running"} and not process_alive and log_text):
        return "worker_crashed"
    if prompt_sent_at and not prompt_accepted and elapsed_seconds >= 60:
        return "prompt_acceptance_timeout"
    if not process_alive and not log_text:
        return "transport_dead"
    return "unknown"


def worker_ready_snapshot(root: Path, worker_id: str) -> dict[str, Any]:
    worker = latest_worker_record(root, worker_id) or {}
    status = str(worker.get("lifecycle_status") or worker.get("status") or "")
    latest_events = load_worker_events(root, worker_id=safe_name(worker_id), limit=5)
    return {
        "worker_id": safe_name(worker_id),
        "ready": status in READY_STATUSES,
        "status": status or "unknown",
        "terminal": status in TERMINAL_STATUSES,
        "latest_events": latest_events,
    }


def write_scope_artifact_snapshot(root: Path, worker: dict[str, Any]) -> dict[str, Any]:
    repo = StateRepository(root)
    task_id = str(worker.get("task_id") or "").strip()
    task = repo.get_task(task_id) if task_id and task_id != "--" else None
    if not task:
        return {"available": False, "reason": "no_task_record", "paths": []}
    workspace = resolve_workspace_path(root, repo.config, "workspace.target")
    paths = []
    existing_count = 0
    for item in normalize_write_scope(task.get("write_scope"))[:50]:
        path = Path(item).expanduser()
        resolved = path if path.is_absolute() else (workspace / path).resolve(strict=False)
        exists = resolved.exists()
        if exists:
            existing_count += 1
        paths.append(
            {
                "path": item,
                "absolute_path": str(resolved),
                "exists": exists,
                "is_file": resolved.is_file() if exists else False,
                "updated_at": file_mtime_iso(resolved) if exists else "",
            }
        )
    return {
        "available": True,
        "task_id": task_id,
        "existing_count": existing_count,
        "paths": paths,
    }


def process_is_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def live_lock_pid(root: Path, task_id: str) -> int | None:
    if not task_id or task_id == "--":
        return None
    lock_path = StateRepository(root).state_dir / "locks" / f"{safe_name(task_id)}.lock"
    try:
        pid = coerce_int(lock_path.read_text(encoding="utf-8").strip())
    except OSError:
        return None
    return pid if process_is_alive(pid) else None


def file_mtime_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat(timespec="seconds")
    except OSError:
        return ""


def coerce_int(value: Any) -> int | None:
    try:
        if value in (None, ""):
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def elapsed_seconds(timestamp: str) -> int:
    if not timestamp:
        return 0
    try:
        then = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return 0
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return max(0, int((datetime.now(UTC) - then).total_seconds()))
