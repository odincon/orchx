"""Worker-level live timeline models for the OrchX monitor."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, resolve_workspace_path, safe_name
from orchx.execution.lifecycle import load_worker_events
from orchx.state.models import TaskRecord
from orchx.prompts.contracts import PROMPT_PROGRESS_EXAMPLE_SIGNATURES, progress_example_signature
from orchx.state import StateRepository, parse_iso_datetime
from orchx.state.helpers import read_tail_lines


ORCHX_EVENT_RE = re.compile(r"ORCHX_EVENT\s+({.*})")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
MAX_LOG_LINES = 5000
MAX_WRITE_ITEMS = 120
MAX_TRACE_EVENTS = 500
DEFAULT_REQUIRED_PROGRESS_PHASES = ("analysis", "implementation", "verification", "completion")
TERMINAL_COMMAND_STATUSES = {"passed", "failed", "skipped", "ok", "success"}
NON_TERMINAL_COMMAND_STATUSES = {"running", "started", "pending"}


def config_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


def build_worker_timeline(
    repository: StateRepository,
    worker_id: str,
    *,
    log_lines: int = 240,
    include_hidden_thinking: bool = False,
) -> dict[str, Any] | None:
    """Build the initial worker live drawer payload.

    The payload is deliberately scoped to one worker.  It exposes only
    monitor-safe paths, log tails, lifecycle rows, write metadata, and task
    evidence.  It does not expose full file contents.
    """

    context = resolve_worker_context(repository, worker_id)
    if context is None:
        return None

    log_name = resolve_worker_log_name(repository, context)
    log_payload = read_worker_log(repository, log_name, lines=log_lines, retain_all=True)
    task = context.get("task")
    lifecycle = load_worker_events(repository.root_dir, worker_id=context["worker_id"], limit=200)
    all_log_lines = log_payload.get("all_lines")
    if isinstance(all_log_lines, list) and all_log_lines:
        progress = parse_progress_events(all_log_lines, start_line=1)
    else:
        progress = parse_progress_events(log_payload.get("tail", []), start_line=log_payload.get("start_line", 1))
    progress = stamp_progress_events(progress, str(log_payload.get("updated_at") or ""))
    trace = read_worker_trace(
        repository,
        context["worker_id"],
        event_limit=MAX_TRACE_EVENTS,
        include_hidden_thinking=include_hidden_thinking,
    )
    writes = build_write_snapshot(repository, task) if isinstance(task, TaskRecord) else []
    evidence = build_evidence_snapshot(repository, task) if isinstance(task, TaskRecord) else {}
    payload = {
        "generated_at": now_iso(),
        "worker": context["worker"],
        "task": compact_task_for_worker(task),
        "log": log_payload,
        "lifecycle": sorted(lifecycle, key=lambda item: int(item.get("seq") or 0)),
        "progress": progress,
        "trace": trace,
        "writes": writes,
        "evidence": evidence,
        "stream_state": worker_stream_state(context),
    }
    payload["revision"] = revision(payload)
    return payload


def build_worker_delta(
    repository: StateRepository,
    worker_id: str,
    previous: dict[str, Any] | None,
    *,
    include_hidden_thinking: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return stream delta plus new state for one worker."""

    context = resolve_worker_context(repository, worker_id)
    if context is None:
        return None, previous

    first_tick = previous is None
    previous = previous or {}
    log_name = resolve_worker_log_name(repository, context)
    log_state = previous.get("log") if isinstance(previous.get("log"), dict) else {}
    current_log = read_worker_log(repository, log_name, lines=MAX_LOG_LINES, retain_all=True)
    current_trace = read_worker_trace(
        repository,
        context["worker_id"],
        event_limit=MAX_TRACE_EVENTS,
        include_hidden_thinking=include_hidden_thinking,
    )
    previous_total = int(log_state.get("total_lines") or current_log.get("total_lines") or 0) if first_tick else int(log_state.get("total_lines") or 0)
    new_lines = current_log.get("all_lines", [])[previous_total:]
    new_log_events = [
        {
            "kind": "log",
            "line_no": previous_total + index + 1,
            "text": line,
            "worker_id": context["worker_id"],
            "timestamp": current_log.get("updated_at", ""),
        }
        for index, line in enumerate(new_lines)
    ]
    new_progress = stamp_progress_events(parse_progress_events(new_lines, start_line=previous_total + 1), str(current_log.get("updated_at") or ""))

    task = context.get("task")
    current_writes = build_write_snapshot(repository, task) if isinstance(task, TaskRecord) else []
    previous_writes = current_writes if first_tick else (previous.get("writes") if isinstance(previous.get("writes"), list) else [])
    write_events = diff_write_snapshots(previous_writes, current_writes)

    lifecycle = load_worker_events(repository.root_dir, worker_id=context["worker_id"], limit=200)
    current_seq = max([int(item.get("seq") or 0) for item in lifecycle] or [0])
    previous_seq = current_seq if first_tick else int(previous.get("lifecycle_seq") or 0)
    lifecycle_events = [
        {**item, "kind": "lifecycle", "lifecycle_kind": str(item.get("kind") or "lifecycle")}
        for item in sorted(lifecycle, key=lambda row: int(row.get("seq") or 0))
        if int(item.get("seq") or 0) > previous_seq
    ]
    trace_state = previous.get("trace") if isinstance(previous.get("trace"), dict) else {}
    previous_trace_total = int(trace_state.get("total_events") or current_trace.get("total_events") or 0) if first_tick else int(trace_state.get("total_events") or 0)
    current_trace_events = current_trace.get("events") if isinstance(current_trace.get("events"), list) else []
    new_trace_events = [
        {"kind": "trace", **event}
        for event in current_trace_events
        if int(event.get("seq") or 0) > previous_trace_total
    ]
    evidence = build_evidence_snapshot(repository, task) if isinstance(task, TaskRecord) else {}
    evidence_revision = revision(evidence)
    evidence_event = None
    if not first_tick and evidence_revision != str(previous.get("evidence_revision") or ""):
        evidence_event = {"kind": "evidence", "payload": evidence, "timestamp": now_iso()}

    snapshot_event = {
        "kind": "snapshot",
        "worker": context["worker"],
        "task": compact_task_for_worker(task),
        "log": compact_log_for_stream(current_log),
        "trace": compact_trace_for_stream(current_trace),
        "writes": current_writes,
        "evidence": evidence,
        "stream_state": worker_stream_state(context),
        "timestamp": now_iso(),
    }
    state = {
        "log": {
            "name": current_log.get("name", ""),
            "total_lines": current_log.get("total_lines", 0),
            "updated_at": current_log.get("updated_at", ""),
        },
        "trace": {
            "total_events": int(current_trace.get("total_events") or 0),
            "updated_at": str(current_trace.get("updated_at") or ""),
            "revision": str(current_trace.get("revision") or ""),
        },
        "writes": current_writes,
        "lifecycle_seq": current_seq,
        "evidence_revision": evidence_revision,
    }
    state["revision"] = revision(state)
    events: list[dict[str, Any]] = []
    if first_tick or str(previous.get("revision") or "") != state["revision"]:
        events.append(snapshot_event)
    events.extend(lifecycle_events)
    events.extend(new_log_events)
    events.extend(new_trace_events)
    events.extend({"kind": "progress", **item} for item in new_progress)
    events.extend({"kind": "write", **item} for item in write_events)
    if evidence_event:
        events.append(evidence_event)
    delta = {
        "generated_at": now_iso(),
        "worker_id": context["worker_id"],
        "events": events,
        "state": state,
        "revision": revision(state),
    }
    return delta, state


def build_task_progress_gate(
    repository: StateRepository,
    task: TaskRecord,
    *,
    required_phases: list[str] | tuple[str, ...] | None = None,
    require_terminal_command: bool = True,
) -> dict[str, Any]:
    """Summarize structured worker progress without reading raw worker logs."""

    phases_required = [str(item).strip().lower() for item in (required_phases or DEFAULT_REQUIRED_PROGRESS_PHASES) if str(item).strip()]
    worker_id = safe_name(task.owner or task.claimed_by or f"worker-{task.id}")
    lifecycle = [
        event
        for event in load_worker_events(repository.root_dir, worker_id=worker_id, limit=200)
        if str(event.get("task_id") or "") in {"", task.id}
    ]
    progress = [event for event in lifecycle if str(event.get("kind") or "") == "progress"]
    commands = [event for event in lifecycle if str(event.get("kind") or "") == "command"]
    phases_present = sorted(
        {
            str((event.get("payload") if isinstance(event.get("payload"), dict) else {}).get("phase") or event.get("phase") or "").strip().lower()
            for event in progress
            if str((event.get("payload") if isinstance(event.get("payload"), dict) else {}).get("phase") or event.get("phase") or "").strip()
        }
    )
    missing_phases = [phase for phase in phases_required if phase not in phases_present]
    command_summary = summarize_command_events(commands)
    terminal_commands = [
        item for item in command_summary if set(item.get("statuses") or []) & TERMINAL_COMMAND_STATUSES
    ]
    unterminated_commands = [
        item
        for item in command_summary
        if set(item.get("statuses") or []) & NON_TERMINAL_COMMAND_STATUSES
        and not (set(item.get("statuses") or []) & TERMINAL_COMMAND_STATUSES)
    ]
    findings: list[dict[str, Any]] = []
    if not lifecycle:
        return {
            "status": "skipped",
            "reason": "structured_progress_missing",
            "log_name": "",
            "log_total_lines": 0,
            "diagnostic_logs_only": True,
            "required_phases": phases_required,
            "phases_present": [],
            "missing_phases": phases_required,
            "command_summary": [],
            "terminal_commands": [],
            "findings": [
                {
                    "severity": "info",
                    "code": "structured_progress_missing",
                    "message": "No structured worker progress events were available for progress gate.",
                }
            ],
            "event_count": 0,
        }
    if missing_phases:
        findings.append(
            {
                "severity": "warning",
                "code": "missing_progress_phases",
                "message": "Structured worker progress is missing required public phases.",
                "missing_phases": missing_phases,
            }
        )
    if require_terminal_command and not terminal_commands:
        findings.append(
            {
                "severity": "warning",
                "code": "missing_terminal_command",
                "message": "Structured worker progress has no command marker with a terminal passed/failed/skipped status.",
            }
        )
    if unterminated_commands:
        findings.append(
            {
                "severity": "warning",
                "code": "unterminated_command",
                "message": "Structured worker progress has command markers that never reached a terminal status.",
                "commands": [item.get("cmd") for item in unterminated_commands],
            }
        )
    status = "ok" if not findings else "warning"
    return {
        "status": status,
        "log_name": "",
        "log_total_lines": 0,
        "diagnostic_logs_only": True,
        "required_phases": phases_required,
        "phases_present": phases_present,
        "missing_phases": missing_phases,
        "progress_event_count": len(progress),
        "command_event_count": len(commands),
        "terminal_command_count": len(terminal_commands),
        "unterminated_commands": unterminated_commands,
        "commands": command_summary,
        "findings": findings,
        "evidence": progress_gate_evidence(
            status,
            phases_present,
            missing_phases,
            command_summary,
            {"name": "", "total_lines": 0},
        ),
    }


def summarize_command_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_cmd: dict[str, dict[str, Any]] = {}
    for event in events:
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        cmd = str(payload.get("cmd") or event.get("summary") or "").strip()
        if not cmd:
            cmd = "<unknown>"
        status = str(payload.get("status") or event.get("phase") or "").strip().lower()
        entry = by_cmd.setdefault(cmd, {"cmd": cmd, "statuses": [], "last_status": "", "line_numbers": []})
        if status and status not in entry["statuses"]:
            entry["statuses"].append(status)
        if status:
            entry["last_status"] = status
        entry["line_numbers"].append(int(event.get("line_no") or 0))
        if "exit" in payload:
            entry["exit"] = payload.get("exit")
    return list(by_cmd.values())


def progress_gate_evidence(
    status: str,
    phases_present: list[str],
    missing_phases: list[str],
    commands: list[dict[str, Any]],
    log_payload: dict[str, Any],
) -> str:
    command_bits = []
    for command in commands[:4]:
        statuses = ",".join(str(item) for item in command.get("statuses") or []) or "unknown"
        command_bits.append(f"{command.get('cmd', '')} [{statuses}]")
    return (
        "autopilot progress gate: status={status}; phases={phases}; missing={missing}; "
        "commands={commands}; log={log} lines={lines}"
    ).format(
        status=status,
        phases=",".join(phases_present) or "none",
        missing=",".join(missing_phases) or "none",
        commands="; ".join(command_bits) or "none",
        log=log_payload.get("name", ""),
        lines=log_payload.get("total_lines", 0),
    )


def resolve_worker_context(repository: StateRepository, worker_id: str) -> dict[str, Any] | None:
    requested = safe_name(worker_id)
    if not requested:
        return None
    snapshot = repository.snapshot(include_logs=False)
    brief = repository.load_brief()
    tasks = repository.load_tasks(brief)
    tasks_by_id = {task.id: task for task in tasks}
    workers = snapshot.get("workers", [])
    for worker in workers:
        if not isinstance(worker, dict):
            continue
        name = safe_name(str(worker.get("name") or ""))
        if name != requested:
            continue
        task_id = str(worker.get("task_id") or "")
        task = tasks_by_id.get(task_id)
        return {"worker_id": name, "worker": compact_worker(worker), "task": task}

    # Some historical logs exist for workers not present in the current worker
    # read model.  Allow read-only inspection when an exact safe log exists.
    fallback_log = repository.log_dir / (requested if requested.endswith(".log") else f"{requested}.log")
    if fallback_log.exists() and fallback_log.is_file():
        display_name = requested[:-4] if requested.endswith(".log") else requested
        return {
            "worker_id": display_name,
            "worker": {"name": display_name, "status": "historical", "task_id": "", "log_name": fallback_log.name},
            "task": None,
        }
    trace_dir = repository.state_dir / "traces" / requested
    if trace_dir.exists() and trace_dir.is_dir():
        return {
            "worker_id": requested,
            "worker": {"name": requested, "status": "historical", "task_id": "", "log_name": ""},
            "task": None,
        }
    return None


def compact_worker(worker: dict[str, Any]) -> dict[str, Any]:
    name = safe_name(str(worker.get("name") or ""))
    return {
        "name": name,
        "role": str(worker.get("role") or ""),
        "status": str(worker.get("status") or ""),
        "task_id": str(worker.get("task_id") or ""),
        "heartbeat_at": str(worker.get("heartbeat_at") or ""),
        "updated_at": str(worker.get("updated_at") or ""),
        "branch": str(worker.get("branch") or ""),
        "worker_host": str(worker.get("worker_host") or ""),
        "provider_id": str(worker.get("provider_id") or ""),
        "adapter": str(worker.get("adapter") or ""),
        "model": str(worker.get("model") or ""),
        "boundary_grade": str(worker.get("boundary_grade") or ""),
        "jail_enabled": str(worker.get("jail_enabled") or ""),
        "run_receipt": str(worker.get("run_receipt") or ""),
        "artifact_manifest": str(worker.get("artifact_manifest") or ""),
    }


def compact_task_for_worker(task: TaskRecord | None) -> dict[str, Any]:
    if task is None:
        return {}
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "verify_status": task.verify_status,
        "owner": task.owner,
        "write_scope": list(task.write_scope),
        "affected_tests": list(task.affected_tests),
    }


def resolve_worker_log_name(repository: StateRepository, context: dict[str, Any]) -> str:
    worker = context.get("worker") if isinstance(context.get("worker"), dict) else {}
    worker_id = safe_name(str(context.get("worker_id") or ""))
    candidates: list[str] = []
    log_name = safe_name(str(worker.get("log_name") or ""))
    if log_name:
        candidates.append(f"{log_name}.log" if not log_name.endswith(".log") else log_name)
    if worker_id:
        candidates.append(f"{worker_id}.log")
    task = context.get("task")
    if isinstance(task, TaskRecord):
        owner = safe_name(task.owner)
        if owner:
            candidates.append(f"{owner}.log")
        if task.id:
            candidates.append(f"worker-{safe_name(task.id)}.log")

    for event in load_worker_events(repository.root_dir, worker_id=worker_id, limit=50):
        payload = event.get("payload") if isinstance(event.get("payload"), dict) else {}
        raw = str(payload.get("log_path") or payload.get("log") or "")
        if raw:
            candidates.append(Path(raw).name)

    for candidate in candidates:
        safe = Path(candidate).name
        if safe and (repository.log_dir / safe).is_file():
            return safe
    return f"{worker_id}.log"


def read_worker_log(repository: StateRepository, log_name: str, *, lines: int, retain_all: bool = False) -> dict[str, Any]:
    safe = Path(str(log_name or "")).name
    if not safe or "/" in safe or "\\" in safe or ".." in safe:
        safe = ""
    path = repository.log_dir / safe if safe else Path()
    if not safe or not path.exists() or not path.is_file():
        return {
            "name": safe,
            "updated_at": "",
            "total_lines": 0,
            "start_line": 1,
            "tail": [],
            "all_lines": [],
        }
    requested = max(1, min(int(lines), MAX_LOG_LINES))
    if retain_all:
        all_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        tail = all_lines[-requested:]
        total_lines = len(all_lines)
        start_line = max(1, total_lines - requested + 1)
    else:
        tail = read_tail_lines(path, requested)
        all_lines = tail
        total_lines = len(tail)
        start_line = 1
    return {
        "name": safe,
        "updated_at": file_mtime_iso(path),
        "total_lines": total_lines,
        "start_line": start_line,
        "tail": tail,
        "all_lines": all_lines,
        "full_log_retained": retain_all,
        "view_truncated": total_lines > requested,
    }


def parse_progress_events(lines: list[str], *, start_line: int = 1) -> list[dict[str, Any]]:
    events = []
    previous_non_empty = ""
    for offset, line in enumerate(lines):
        stripped_line = strip_log_line(str(line))
        if not stripped_line.startswith("ORCHX_EVENT "):
            if stripped_line:
                previous_non_empty = stripped_line
            continue
        match = ORCHX_EVENT_RE.search(stripped_line)
        if not match:
            if stripped_line:
                previous_non_empty = stripped_line
            continue
        try:
            payload = json.loads(match.group(1))
        except json.JSONDecodeError:
            payload = {"kind": "invalid", "summary": str(line)}
        if not isinstance(payload, dict):
            payload = {"kind": "invalid", "summary": str(payload)}
        if is_prompt_example_progress(payload, previous_non_empty):
            if stripped_line:
                previous_non_empty = stripped_line
            continue
        events.append(
            {
                "line_no": start_line + offset,
                "event_kind": str(payload.get("kind") or "progress"),
                "kind": str(payload.get("kind") or "progress"),
                "phase": str(payload.get("phase") or payload.get("status") or ""),
                "summary": str(payload.get("summary") or payload.get("reason") or payload.get("cmd") or ""),
                "payload": payload,
            }
        )
        if stripped_line:
            previous_non_empty = stripped_line
    return events


def is_prompt_example_progress(payload: dict[str, Any], previous_non_empty: str) -> bool:
    """Ignore literal ORCHX_EVENT examples that appear inside worker prompts."""

    previous = str(previous_non_empty or "").lower()
    if previous in {"codex", "assistant"}:
        return False
    return progress_example_signature(payload) in PROMPT_PROGRESS_EXAMPLE_SIGNATURES


def strip_log_line(line: str) -> str:
    return ANSI_RE.sub("", line).strip()


def compact_log_for_stream(log_payload: dict[str, Any]) -> dict[str, Any]:
    tail = log_payload.get("tail") if isinstance(log_payload.get("tail"), list) else []
    return {
        "name": str(log_payload.get("name") or ""),
        "updated_at": str(log_payload.get("updated_at") or ""),
        "total_lines": int(log_payload.get("total_lines") or 0),
        "start_line": int(log_payload.get("start_line") or 1),
        "tail": tail[-240:],
        "full_log_retained": bool(log_payload.get("full_log_retained")),
        "view_truncated": bool(log_payload.get("view_truncated")),
    }


def read_worker_trace(
    repository: StateRepository,
    worker_id: str,
    *,
    event_limit: int,
    include_hidden_thinking: bool = False,
) -> dict[str, Any]:
    safe_worker = safe_name(worker_id)
    trace_dir = repository.state_dir / "traces" / safe_worker
    preview_allowed = config_bool(config_get(repository.config, "trace.allow_hidden_payload_preview", False), default=False)
    raw_recording_enabled = config_bool(config_get(repository.config, "trace.record_raw_events", True), default=True)
    if not safe_worker or not trace_dir.exists() or not trace_dir.is_dir():
        return {
            "worker_id": safe_worker,
            "trace_dir": display_state_path(repository, trace_dir),
            "files": [],
            "events": [],
            "event_counts": {},
            "total_events": 0,
            "view_truncated": False,
            "full_trace_retained": False,
            "include_hidden_thinking": bool(include_hidden_thinking),
            "hidden_payload_preview_allowed": preview_allowed,
            "raw_event_recording_enabled": raw_recording_enabled,
            "hidden_payload_events": 0,
            "hidden_payload_redacted": False,
            "updated_at": "",
        }

    metadata = read_json_file(trace_dir / "metadata.json")
    files = sorted(trace_dir.glob("*.jsonl"), key=lambda item: item.stat().st_mtime if item.exists() else 0)
    rows: list[dict[str, Any]] = []
    event_counts: dict[str, int] = {}
    seq = 0
    updated_at = ""
    file_summaries: list[dict[str, Any]] = []
    hidden_payload_events = 0
    for path in files:
        file_updated_at = file_mtime_iso(path)
        if file_updated_at > updated_at:
            updated_at = file_updated_at
        line_count = 0
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = []
        for line in lines:
            if not line.strip():
                continue
            line_count += 1
            seq += 1
            event = parse_trace_line(
                line,
                seq=seq,
                source_file=path.name,
                include_hidden_thinking=include_hidden_thinking,
            )
            event_type = str(event.get("event_type") or "raw")
            event_counts[event_type] = event_counts.get(event_type, 0) + 1
            if event.get("hidden_payload_available"):
                hidden_payload_events += 1
            rows.append(event)
        file_summaries.append(
            {
                "name": path.name,
                "path": display_state_path(repository, path),
                "line_count": line_count,
                "updated_at": file_updated_at,
            }
        )
    limit = max(1, min(int(event_limit), MAX_TRACE_EVENTS))
    visible = rows[-limit:]
    return {
        "worker_id": safe_worker,
        "trace_dir": display_state_path(repository, trace_dir),
        "metadata": metadata,
        "files": file_summaries,
        "events": visible,
        "event_counts": event_counts,
        "total_events": len(rows),
        "view_truncated": len(rows) > len(visible),
        "full_trace_retained": True,
        "include_hidden_thinking": bool(include_hidden_thinking),
        "hidden_payload_preview_allowed": preview_allowed,
        "raw_event_recording_enabled": raw_recording_enabled,
        "hidden_payload_events": hidden_payload_events,
        "hidden_payload_redacted": bool(hidden_payload_events and not include_hidden_thinking),
        "updated_at": updated_at,
        "revision": revision({"files": file_summaries, "total_events": len(rows), "updated_at": updated_at}),
    }


def parse_trace_line(
    line: str,
    *,
    seq: int,
    source_file: str,
    include_hidden_thinking: bool = False,
) -> dict[str, Any]:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        payload = {"event_type": "raw", "payload": {"text": line}}
    if not isinstance(payload, dict):
        payload = {"event_type": "raw", "payload": {"value": payload}}
    event_type = str(payload.get("event_type") or "raw")
    event_payload = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    hidden_payload_available = trace_payload_has_hidden(event_payload)
    display_payload = event_payload if include_hidden_thinking else redact_hidden_trace_payload(event_payload)
    text = trace_event_text(event_type, display_payload)
    return {
        "seq": seq,
        "source_file": source_file,
        "timestamp": str(payload.get("ts") or ""),
        "event_type": event_type,
        "summary": text[:500],
        "payload_preview": compact_json(display_payload, max_chars=3000),
        "hidden_payload_available": hidden_payload_available,
        "hidden_payload_redacted": bool(hidden_payload_available and not include_hidden_thinking),
    }


def trace_payload_has_hidden(value: Any) -> bool:
    if isinstance(value, list):
        return any(trace_payload_has_hidden(item) for item in value)
    if not isinstance(value, dict):
        return False
    item_type = str(value.get("type") or "").strip().lower()
    if item_type in {"thinking", "thinking_delta"}:
        return True
    for key, child in value.items():
        lowered = str(key).strip().lower()
        if lowered in {"thinking", "signature"}:
            return True
        if trace_payload_has_hidden(child):
            return True
    return False


def redact_hidden_trace_payload(value: Any) -> Any:
    if isinstance(value, list):
        return [redact_hidden_trace_payload(item) for item in value]
    if not isinstance(value, dict):
        return value
    item_type = str(value.get("type") or "").strip().lower()
    if item_type in {"thinking", "thinking_delta"}:
        return redacted_hidden_marker(value)
    redacted: dict[str, Any] = {}
    for key, child in value.items():
        lowered = str(key).strip().lower()
        if lowered in {"thinking", "signature"}:
            redacted[key] = redacted_text_marker(child)
        else:
            redacted[key] = redact_hidden_trace_payload(child)
    return redacted


def redacted_hidden_marker(value: dict[str, Any]) -> dict[str, Any]:
    text = ""
    for key in ("thinking", "text", "content"):
        child = value.get(key)
        if isinstance(child, str):
            text += child
    marker = {
        "type": str(value.get("type") or "thinking"),
        "redacted": True,
        "redaction_reason": "hidden_trace_payload",
        "char_count": len(text),
    }
    if "id" in value:
        marker["id"] = str(value.get("id") or "")
    return marker


def redacted_text_marker(value: Any) -> dict[str, Any]:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return {
        "redacted": True,
        "redaction_reason": "hidden_trace_payload",
        "char_count": len(text),
    }


def trace_event_text(event_type: str, payload: dict[str, Any]) -> str:
    if event_type in {"agent_message", "reasoning"}:
        return str(payload.get("text") or payload.get("content") or "")
    if event_type == "tool_call":
        tool = str(payload.get("tool") or "")
        status = str(payload.get("status") or "")
        args = payload.get("args") if isinstance(payload.get("args"), dict) else payload.get("args")
        return " ".join(part for part in [tool, status, compact_json(args, max_chars=400)] if part)
    if event_type == "tool_result":
        return compact_json(payload.get("result") or payload, max_chars=500)
    if event_type == "turn_completed":
        status = str(payload.get("status") or "")
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        return status or compact_json(usage or payload, max_chars=500)
    if event_type == "error":
        return compact_json(payload, max_chars=500)
    return compact_json(payload, max_chars=500)


def compact_json(value: Any, *, max_chars: int) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) > max_chars:
        return text[: max_chars - 1] + "…"
    return text


def compact_trace_for_stream(trace_payload: dict[str, Any]) -> dict[str, Any]:
    events = trace_payload.get("events") if isinstance(trace_payload.get("events"), list) else []
    return {
        "worker_id": str(trace_payload.get("worker_id") or ""),
        "trace_dir": str(trace_payload.get("trace_dir") or ""),
        "files": trace_payload.get("files") if isinstance(trace_payload.get("files"), list) else [],
        "events": events[-80:],
        "event_counts": trace_payload.get("event_counts") if isinstance(trace_payload.get("event_counts"), dict) else {},
        "total_events": int(trace_payload.get("total_events") or 0),
        "view_truncated": bool(trace_payload.get("view_truncated")),
        "full_trace_retained": bool(trace_payload.get("full_trace_retained")),
        "include_hidden_thinking": bool(trace_payload.get("include_hidden_thinking")),
        "hidden_payload_events": int(trace_payload.get("hidden_payload_events") or 0),
        "hidden_payload_redacted": bool(trace_payload.get("hidden_payload_redacted")),
        "updated_at": str(trace_payload.get("updated_at") or ""),
        "revision": str(trace_payload.get("revision") or ""),
    }


def read_json_file(path: Path) -> dict[str, Any]:
    if not path.exists() or not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def display_state_path(repository: StateRepository, path: Path) -> str:
    try:
        return str(path.resolve(strict=False).relative_to(repository.root_dir.resolve()))
    except ValueError:
        return path.name


def build_write_snapshot(repository: StateRepository, task: TaskRecord) -> list[dict[str, Any]]:
    workspace = resolve_workspace_path(repository.root_dir, repository.config, "workspace.target")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    started_at = task_started_at(task)
    for path in repository.iter_write_scope_paths(task.write_scope):
        if len(items) >= MAX_WRITE_ITEMS:
            break
        try:
            resolved = path.resolve(strict=False)
        except OSError:
            resolved = path
        display = display_path(resolved, workspace)
        if display in seen:
            continue
        seen.add(display)
        exists = resolved.exists()
        stat = resolved.stat() if exists else None
        mtime = datetime.fromtimestamp(stat.st_mtime, tz=UTC) if stat else None
        items.append(
            {
                "path": display,
                "exists": exists,
                "is_dir": bool(resolved.is_dir()) if exists else False,
                "size": int(stat.st_size) if stat else 0,
                "mtime": mtime.isoformat() if mtime else "",
                "changed_in_task": bool(started_at and mtime and mtime >= started_at),
            }
        )
    return items


def diff_write_snapshots(previous: list[dict[str, Any]], current: list[dict[str, Any]]) -> list[dict[str, Any]]:
    previous_by_path = {str(item.get("path") or ""): item for item in previous if isinstance(item, dict)}
    current_by_path = {str(item.get("path") or ""): item for item in current if isinstance(item, dict)}
    events = []
    for path, item in current_by_path.items():
        before = previous_by_path.get(path)
        if before is None:
            status = "created" if item.get("exists") else "unchanged"
        elif bool(before.get("exists")) and not bool(item.get("exists")):
            status = "deleted"
        elif before.get("mtime") != item.get("mtime") or before.get("size") != item.get("size"):
            status = "modified"
        else:
            status = "unchanged"
        if status != "unchanged":
            events.append({"status": status, **item})
    for path, before in previous_by_path.items():
        if path not in current_by_path and before.get("exists"):
            events.append({"status": "deleted", **before, "exists": False})
    return events


def build_evidence_snapshot(repository: StateRepository, task: TaskRecord | None) -> dict[str, Any]:
    if task is None:
        return {}
    attempt = max(1, int(task.attempt or 1))
    run_receipt = read_json_artifact(repository.root_dir / "state" / "runs" / safe_name(task.id) / str(attempt) / "run_receipt.json")
    sync_receipt = read_json_artifact(repository.root_dir / "state" / "runs" / safe_name(task.id) / str(attempt) / "sync_back_receipt.json")
    bugfix_receipt = read_json_artifact(repository.root_dir / "state" / "runs" / safe_name(task.id) / str(attempt) / "bugfix_receipt.json")
    patch_shape_report = read_json_artifact(repository.root_dir / "state" / "runs" / safe_name(task.id) / str(attempt) / "patch_shape_report.json")
    artifact_manifest = read_json_artifact(repository.root_dir / "state" / "evidence" / safe_name(task.id) / str(attempt) / "artifact_manifest.json")
    return {
        "task_id": task.id,
        "status": task.status,
        "verify_status": task.verify_status,
        "evidence_status": task.evidence_status,
        "evidence": task.evidence[-12:],
        "affected_tests": task.affected_tests,
        "blocked_reason": task.blocked_reason or "",
        "updated_at": task.updated_at or "",
        "run_receipt": run_receipt,
        "sync_back_receipt": sync_receipt,
        "bugfix_receipt": bugfix_receipt,
        "patch_shape_report": patch_shape_report,
        "artifact_manifest": artifact_manifest,
    }


def read_json_artifact(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"path": str(path), "status": "missing"}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"path": str(path), "status": "error", "error": f"{exc.__class__.__name__}: {exc}"}
    if not isinstance(payload, dict):
        return {"path": str(path), "status": "error", "error": "json_not_object"}
    boundary = payload.get("boundary") if isinstance(payload.get("boundary"), dict) else {}
    provider = payload.get("provider") if isinstance(payload.get("provider"), dict) else {}
    artifacts = payload.get("artifacts") if isinstance(payload.get("artifacts"), list) else []
    return {
        "path": str(path),
        "status": str(payload.get("status") or ""),
        "blocked_reason": str(payload.get("blocked_reason") or payload.get("reason") or ""),
        "exit_code": payload.get("exit_code"),
        "provider_id": str(provider.get("provider_id") or ""),
        "adapter": str(provider.get("adapter") or ""),
        "model": str(provider.get("model") or ""),
        "local_provider": str(provider.get("local_provider") or ""),
        "provider_role": str(provider.get("role") or ""),
        "boundary_grade": str(boundary.get("boundary_grade") or ""),
        "jail_enabled": bool(boundary.get("jail_enabled")),
        "can_sync_back": boundary.get("can_sync_back"),
        "context_pack": str(payload.get("context_pack") or ""),
        "run_artifact_manifest": str(payload.get("artifact_manifest") or ""),
        "artifact_count": int(payload.get("artifact_count") or len(artifacts) or 0),
        "changed_count": int(payload.get("changed_count") or 0),
        "critical_count": int(payload.get("critical_count") or 0),
        "warning_count": int(payload.get("warning_count") or 0),
        "bugfix_receipt_status": str(payload.get("bugfix_receipt_status") or ""),
        "findings": payload.get("findings")[:8] if isinstance(payload.get("findings"), list) else [],
        "missing_fields": payload.get("missing_fields") if isinstance(payload.get("missing_fields"), list) else [],
    }


def display_path(path: Path, workspace: Path) -> str:
    try:
        return str(path.relative_to(workspace))
    except ValueError:
        return str(path)


def file_mtime_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
    except OSError:
        return ""


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def stamp_progress_events(events: list[dict[str, Any]], timestamp: str) -> list[dict[str, Any]]:
    if not timestamp:
        return events
    return [{**event, "timestamp": event.get("timestamp") or timestamp} for event in events]


def task_started_at(task: TaskRecord) -> datetime | None:
    return (
        parse_iso_datetime(task.claimed_at)
        or parse_iso_datetime(task.heartbeat_at)
        or parse_iso_datetime(task.updated_at)
    )


def worker_stream_state(context: dict[str, Any]) -> dict[str, Any]:
    worker = context.get("worker") if isinstance(context.get("worker"), dict) else {}
    status = str(worker.get("status") or "")
    return {
        "connection_kind": "sse",
        "worker_active": status in {"claimed", "in_progress", "running"},
        "worker_terminal": status in {"blocked", "failed", "rejected", "verified", "merged"},
        "full_log_retained": True,
    }


def revision(payload: Any) -> str:
    stable = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]
