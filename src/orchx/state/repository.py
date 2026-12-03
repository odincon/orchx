"""State loading, manager brief storage, and snapshot assembly for OrchX."""

from __future__ import annotations

import json
import os
import re
import hashlib
import fcntl
from contextlib import contextmanager
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import tomllib

from orchx.shared.common import config_get, resolve_workspace_path, safe_name
from orchx.domains.state.agent_requests import (
    AGENT_REQUEST_OPEN_STATUSES,
    AGENT_REQUEST_PENDING_REVIEW_STATUSES,
    AgentRequestStore,
)
from orchx.domains.state.events import EventStore
from orchx.policy.approval import (
    build_supervisor_override,
    evaluate_approval_gate,
    normalize_override_payload,
    task_schema_v2_missing_fields,
)
from orchx.policy.authority import authority_public_receipt, verify_supervisor_mutation_authority
from orchx.policy.detectors import detector_status_for_task
from orchx.policy.verification_commands import validate_verification_command_ids
from orchx.state.models import EventRecord, LogRecord, TaskRecord, WorkerRecord
from orchx.state.statuses import (
    CLAIMABLE_TASK_STATUSES,
    CLOSED_TASK_STATUSES,
    DONE_DEPENDENCY_STATUSES,
    DONE_VERIFY_STATUSES,
    READY_TASK_STATUSES,
    RUNNING_TASK_STATUSES,
    SCOPE_RESERVED_TASK_STATUSES,
    normalize_status,
)
from orchx.config.workflow_state import load_workflow_state
from orchx.state.workers import WorkerStateMixin
from orchx.state.governance import GovernanceStateMixin
from orchx.state.project import ProjectStateMixin
from orchx.state.brief import BriefStateMixin
from orchx.state.helpers import *  # noqa: F401,F403


def typed_evidence_ref(item: Any, *, timestamp: str, source: str) -> dict[str, Any] | None:
    """Normalize legacy evidence values into typed refs without dropping history."""

    if isinstance(item, dict):
        ref = dict(item)
        ref.setdefault("type", "evidence")
    elif isinstance(item, str):
        value = item.strip()
        if not value:
            return None
        ref_type = "command" if command_like_evidence(value) else "note"
        ref = {"type": ref_type, "value": value}
    elif item is None:
        return None
    else:
        ref = {"type": "value", "value": item}
    ref.setdefault("source", source)
    ref.setdefault("recorded_at", timestamp)
    return ref


def read_json_file_if_dict(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def runtime_attempt_for_record(record: dict[str, Any]) -> int:
    attempt = coerce_int(record.get("attempt"))
    if attempt is not None:
        return attempt
    current_attempt = latest_attempt(normalize_attempts(record.get("attempts")))
    value = coerce_int((current_attempt or {}).get("attempt"))
    return value or 1


def enrich_runtime_gate_artifacts(root: Path, task_id: str, record: dict[str, Any]) -> dict[str, Any]:
    """Attach current-attempt runtime receipts for mechanical gate evaluation."""

    enriched = dict(record)
    attempt = runtime_attempt_for_record(enriched)
    safe_task = safe_name(task_id)
    run_receipt = read_json_file_if_dict(root / "state" / "runs" / safe_task / str(attempt) / "run_receipt.json")
    sync_receipt = read_json_file_if_dict(root / "state" / "runs" / safe_task / str(attempt) / "sync_back_receipt.json")
    artifact_manifest = read_json_file_if_dict(root / "state" / "evidence" / safe_task / str(attempt) / "artifact_manifest.json")
    if run_receipt:
        enriched["run_receipt"] = run_receipt
    if sync_receipt:
        enriched["sync_back_receipt"] = sync_receipt
    if artifact_manifest:
        enriched["artifact_manifest"] = artifact_manifest
    return enriched


def raw_task_schema_version(item: dict[str, Any]) -> int:
    value = item.get("schema_version", item.get("task_schema_version", 1))
    try:
        return int(value or 1)
    except (TypeError, ValueError):
        return 1


def raw_status_from_possible_dict(value: Any) -> str:
    if isinstance(value, dict):
        return str(value.get("status") or "").strip()
    if isinstance(value, str):
        return value.strip()
    return ""


def raw_task_manifest_status(item: dict[str, Any]) -> str:
    for key in ("artifact_manifest", "manifest_status"):
        status = raw_status_from_possible_dict(item.get(key))
        if status:
            return status
    return "missing"


def raw_task_sync_back_status(item: dict[str, Any]) -> str:
    for key in ("sync_back_receipt", "sync_back_status"):
        status = raw_status_from_possible_dict(item.get(key))
        if status:
            return status
    return "missing"


def latest_supervisor_override(item: dict[str, Any]) -> dict[str, Any]:
    history = item.get("supervisor_overrides")
    if isinstance(history, list):
        for entry in reversed(history):
            if isinstance(entry, dict):
                return entry
    override = item.get("supervisor_override")
    return override if isinstance(override, dict) else {}


def command_like_evidence(value: str) -> bool:
    text = value.strip().lower()
    return any(token in text for token in ("pytest", "npm ", "pnpm ", "yarn ", "python", "exit ", "passed", "failed"))


def append_unique_evidence_refs(existing: Any, additions: Any, *, timestamp: str, source: str) -> list[dict[str, Any]]:
    refs = [dict(item) for item in ensure_list(existing) if isinstance(item, dict)]
    seen = {json.dumps(item, ensure_ascii=False, sort_keys=True, default=str) for item in refs}
    for item in ensure_list(additions):
        ref = typed_evidence_ref(item, timestamp=timestamp, source=source)
        if ref is None:
            continue
        key = json.dumps(ref, ensure_ascii=False, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        refs.append(ref)
    return refs


def scope_request_timing(details: dict[str, Any] | None) -> str:
    if isinstance(details, dict):
        value = str(details.get("request_timing") or "").strip()
        if value in {"pre_requested", "post_facto_detected"}:
            return value
    return "pre_requested"


def actor_is_autopilot(value: str) -> bool:
    return "autopilot" in str(value or "").strip().lower()


def revision_stable_value(value: Any) -> Any:
    """Remove observation timestamps that change without persisted state."""

    if isinstance(value, dict):
        return {
            key: revision_stable_value(item)
            for key, item in value.items()
            if key
            not in {
                "generated_at",
                "captured_at",
                "state_revision",
                "ledger_integrity",
                "scope",
            }
        }
    if isinstance(value, list):
        return [revision_stable_value(item) for item in value]
    return value


@dataclass(frozen=True)
class StateReadIndex:
    """One-snapshot view of file-backed state.

    Building this index is the only place a monitor snapshot may parse
    tasks.json or scan request/intervention directories.
    """

    raw_tasks_document: dict[str, Any]
    task_map: dict[str, dict[str, Any]]
    interventions: list[dict[str, Any]]
    interventions_by_task: dict[str, list[dict[str, Any]]]
    agent_requests: list[dict[str, Any]]
    agent_requests_by_task: dict[str, list[dict[str, Any]]]
    mailbox_counts: dict[str, int]


class StateRepository(ProjectStateMixin, BriefStateMixin, WorkerStateMixin, GovernanceStateMixin):
    """Loads runtime state and persists the manager-facing project brief."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir
        self.config_path = root_dir / "config.toml"
        self.config = self.load_config()
        self.state_dir = self.resolve_orchx_path(self.config.get("orchx", {}).get("state_dir", "state"))
        self.missions_dir = self.resolve_orchx_path(self.config.get("orchx", {}).get("missions_dir", "missions"))
        self.web_dir = self.resolve_orchx_path(self.config.get("orchx", {}).get("web_dir", "web"))
        self.log_dir = self.resolve_orchx_path(self.config.get("logging", {}).get("dir", "state/logs"))
        self.tasks_path = self.state_dir / "tasks.json"
        self.tasks_lock_path = self.state_dir / "tasks.lock"
        self.events_path = self.state_dir / "events.jsonl"
        self.brief_path = self.state_dir / "brief.json"
        self.workers_path = self.state_dir / "workers.json"
        self.interventions_dir = self.state_dir / "interventions"
        self.agent_requests_dir = self.state_dir / "agent-requests"
        self.agent_request_events_path = self.state_dir / "agent-request-events.jsonl"
        self.event_store = EventStore(
            state_dir=self.state_dir,
            events_path=self.events_path,
            max_event_lines=self.MAX_EVENT_LINES,
        )
        self.agent_request_store = AgentRequestStore(
            state_dir=self.state_dir,
            agent_requests_dir=self.agent_requests_dir,
            agent_request_events_path=self.agent_request_events_path,
            log_dir=self.log_dir,
            task_map=self.task_map,
            append_event=self.append_event,
        )

    def snapshot(self, *, include_logs: bool = True) -> dict[str, Any]:
        """Build a full snapshot for API and SSE consumers."""

        read_index = self.build_read_index()
        brief = self.load_brief()
        project = self.load_project_metadata(brief)
        tasks = self.load_tasks(brief, read_index=read_index)
        workers = self.build_workers(tasks)
        logs = self.load_logs() if include_logs else []
        agent_requests = read_index.agent_requests[:100]
        events = self.load_events(tasks, logs)
        alerts = self.build_alerts(tasks, agent_requests=read_index.agent_requests)
        summary = self.build_summary(tasks, workers, alerts)
        manager = self.build_manager_view(brief, tasks, alerts, project)
        workflow = load_workflow_state(self.root_dir, self.config)

        snapshot = {
            "generated_at": now_iso(),
            "project": project,
            "workflow": workflow,
            "manager": manager,
            "summary": summary,
            "tasks": [task.to_dict() for task in tasks],
            "workers": [worker.to_dict() for worker in workers],
            "alerts": alerts,
            "agent_requests": agent_requests,
            "events": [event.to_dict() for event in events],
            "logs": [log.to_dict() for log in logs],
        }
        return self.attach_snapshot_contract(snapshot, scope="project")

    def attach_snapshot_contract(
        self,
        payload: dict[str, Any],
        *,
        scope: str,
    ) -> dict[str, Any]:
        """Attach the monitor revision, ledger receipt, and explicit scope."""

        enriched = dict(payload)
        ledger_integrity = self.event_store.integrity()
        revision_payload = revision_stable_value(enriched)
        revision_payload["ledger"] = {
            "status": ledger_integrity.get("status"),
            "event_count": ledger_integrity.get("event_count"),
            "last_seq": ledger_integrity.get("last_seq"),
            "last_chain_hash": ledger_integrity.get("last_chain_hash"),
        }
        stable = json.dumps(
            revision_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        enriched["state_revision"] = hashlib.sha256(stable.encode("utf-8")).hexdigest()
        enriched["ledger_integrity"] = ledger_integrity
        enriched["scope"] = str(scope or "project")
        return enriched

    def build_read_index(self) -> StateReadIndex:
        raw = self._read_raw_tasks()
        raw_value = raw.get("tasks", {})
        if isinstance(raw_value, dict):
            task_map = {
                str(task_id): {"id": str(task_id), **item}
                for task_id, item in raw_value.items()
                if isinstance(item, dict)
            }
        elif isinstance(raw_value, list):
            task_map = {
                str(item.get("id") or item.get("task_id")): dict(item)
                for item in raw_value
                if isinstance(item, dict) and str(item.get("id") or item.get("task_id") or "").strip()
            }
        else:
            task_map = {}

        interventions = self.list_interventions(status="", limit=100_000)
        interventions_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in interventions:
            interventions_by_task[str(item.get("task_id") or "")].append(item)

        agent_requests = self.agent_request_store.list(
            status="",
            limit=100_000,
            include_scope_expansions=False,
        )
        agent_requests.extend(
            self.agent_request_store.scope_expansion_read_models(
                status="",
                tasks=task_map,
            )
        )
        agent_requests.sort(
            key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""),
            reverse=True,
        )
        agent_requests_by_task: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in agent_requests:
            agent_requests_by_task[str(item.get("task_id") or "")].append(item)

        mailbox_counts: dict[str, int] = {}
        mailbox_dir = self.state_dir / "mailbox"
        if mailbox_dir.exists():
            for child in mailbox_dir.iterdir():
                if child.is_dir():
                    count = len(list(child.glob("fix-*.md")))
                    if count:
                        mailbox_counts[child.name] = mailbox_counts.get(child.name, 0) + count
        for item in interventions:
            if str(item.get("status") or "") != "open":
                continue
            for key in {str(item.get("task_id") or ""), str(item.get("target") or "")}:
                if key:
                    mailbox_counts[key] = mailbox_counts.get(key, 0) + 1
        for item in agent_requests:
            if str(item.get("status") or "") not in AGENT_REQUEST_OPEN_STATUSES | AGENT_REQUEST_PENDING_REVIEW_STATUSES:
                continue
            task = task_map.get(str(item.get("task_id") or ""))
            if task is not None and self.raw_task_is_closed_for_agent_requests(task):
                continue
            for key in {str(item.get("task_id") or ""), str(item.get("worker_id") or "")}:
                if key:
                    mailbox_counts[key] = mailbox_counts.get(key, 0) + 1

        return StateReadIndex(
            raw_tasks_document=raw,
            task_map=task_map,
            interventions=interventions,
            interventions_by_task=dict(interventions_by_task),
            agent_requests=agent_requests,
            agent_requests_by_task=dict(agent_requests_by_task),
            mailbox_counts=mailbox_counts,
        )

    def load_tasks(
        self,
        brief: dict[str, Any] | None = None,
        *,
        read_index: StateReadIndex | None = None,
    ) -> list[TaskRecord]:
        """Load normalized task cards from state/tasks.json."""

        brief = brief or self.load_brief()
        read_index = read_index or self.build_read_index()
        lock_map = self.read_lock_map()
        mailbox_map = read_index.mailbox_counts

        if not read_index.task_map and not self.tasks_path.exists():
            return self.demo_tasks(lock_map, mailbox_map, brief)

        raw = read_index.raw_tasks_document
        raw_tasks = raw.get("tasks", {})
        normalized_tasks: list[TaskRecord] = []

        if isinstance(raw_tasks, list):
            iterable = raw_tasks
        elif isinstance(raw_tasks, dict):
            iterable = [{"id": task_id, **data} for task_id, data in raw_tasks.items()]
        else:
            iterable = []

        for item in iterable:
            task_id = str(item.get("id") or item.get("task_id") or item.get("module") or "unknown-task")
            owner = str(item.get("owner") or item.get("worker") or infer_owner(task_id))
            status = normalize_status(str(item.get("status", "draft")))
            verify_status = str(item.get("verify_status", "unknown"))
            evidence = ensure_list(item.get("evidence"))
            metadata = normalize_remote_metadata(item, evidence)
            attempts = normalize_attempts(item.get("attempts"))
            current_attempt = latest_attempt(attempts, metadata.get("attempt"))
            change_requests = normalize_change_requests(item.get("change_requests"))
            is_locked = task_id in lock_map or owner in lock_map
            worker_pid = coerce_int(item.get("worker_pid")) or lock_map.get(task_id) or lock_map.get(owner)
            open_interventions = [
                entry
                for entry in read_index.interventions_by_task.get(task_id, [])
                if str(entry.get("status") or "") == "open"
            ][:100]
            open_agent_requests = read_index.agent_requests_by_task.get(task_id, [])[:100]
            gate_record = enrich_runtime_gate_artifacts(self.root_dir, task_id, item)
            detector_status = detector_status_for_task(gate_record)
            gate_record["detector_status"] = detector_status
            mechanical_gate = evaluate_approval_gate(
                gate_record,
                open_interventions=open_interventions,
                open_agent_requests=open_agent_requests,
            ).to_dict()
            blocking_interventions = [
                blocker
                for blocker in mechanical_gate.get("blockers", [])
                if isinstance(blocker, dict) and blocker.get("kind") == "blocking_intervention"
            ]
            normalized_tasks.append(
                TaskRecord(
                    id=task_id,
                    title=str(item.get("title") or humanize_task_id(task_id)),
                    owner=owner,
                    status=status,
                    verify_status=verify_status,
                    schema_version=raw_task_schema_version(item),
                    task_kind=str(item.get("task_kind") or ""),
                    lane=str(item.get("lane") or ""),
                    owner_domain=str(item.get("owner_domain") or ""),
                    module_owner=str(item.get("module_owner") or ""),
                    priority=str(item.get("priority", "P2")),
                    goal=str(item.get("goal", "")),
                    updated_at=item.get("updated_at") or item.get("verified_at") or raw.get("started_at"),
                    blocked_reason=item.get("blocked_reason"),
                    depends_on=ensure_list(item.get("depends_on")),
                    write_scope=ensure_list(item.get("write_scope")),
                    conflict_scope=ensure_list(item.get("conflict_scope")),
                    read_scope=ensure_list(item.get("read_scope")),
                    input_contracts=ensure_list(item.get("input_contracts")),
                    output_contracts=ensure_list(item.get("output_contracts")),
                    required_contracts=ensure_list(item.get("required_contracts")),
                    provided_contracts=ensure_list(item.get("provided_contracts")),
                    public_interfaces=ensure_list(item.get("public_interfaces")),
                    forbidden_scope=ensure_list(item.get("forbidden_scope")),
                    side_effects=ensure_list(item.get("side_effects")),
                    shadow_revision=optional_str(item.get("shadow_revision")),
                    dependency_context=ensure_list(item.get("dependency_context")),
                    impact_set=ensure_list(item.get("impact_set")),
                    affected_tests=ensure_list(item.get("affected_tests")),
                    required_evidence=ensure_list(item.get("required_evidence")),
                    detectors=ensure_list(item.get("detectors")),
                    scope_expansion_policy=item.get("scope_expansion_policy") if isinstance(item.get("scope_expansion_policy"), dict) else {},
                    visible_write_required=bool(item.get("visible_write_required", False)),
                    strict_artifact_policy=item.get("strict_artifact_policy") if isinstance(item.get("strict_artifact_policy"), dict) else {},
                    forbidden_edges=ensure_list(item.get("forbidden_edges")),
                    acceptance=ensure_list(item.get("acceptance")),
                    risk=ensure_list(item.get("risk")),
                    evidence=evidence,
                    attempts=attempts,
                    current_attempt=current_attempt,
                    change_requests=change_requests,
                    open_change_request=open_change_request(change_requests),
                    scope_expansion_requests=ensure_list(item.get("scope_expansion_requests")),
                    pending_scope_expansion_count=count_pending_scope_expansions(item),
                    **metadata,
                    mechanical_gate=mechanical_gate,
                    manifest_status=raw_task_manifest_status(gate_record),
                    blocking_interventions=blocking_interventions,
                    detector_status=detector_status,
                    supervisor_override=latest_supervisor_override(item),
                    mutation_authority=item.get("mutation_authority") if isinstance(item.get("mutation_authority"), dict) else {},
                    sync_back_status=raw_task_sync_back_status(gate_record),
                    mailbox_count=mailbox_map.get(task_id, mailbox_map.get(owner, 0)),
                    is_locked=is_locked,
                    worker_pid=worker_pid,
                )
            )

        if not normalized_tasks:
            return self.demo_tasks(lock_map, mailbox_map, brief)

        return sorted(normalized_tasks, key=task_sort_key)


    # ── Custom worker management ──






    def load_logs(self, lines_per_file: int = 4) -> list[LogRecord]:
        """Read the tail of monitor-relevant log files."""

        log_dir = self.log_dir
        if not log_dir.exists():
            return []

        log_records: list[LogRecord] = []
        for path in sorted(log_dir.glob("*.log")):
            lines = read_tail_lines(path, lines_per_file)
            log_records.append(
                LogRecord(
                    name=path.name,
                    updated_at=file_mtime_iso(path),
                    tail=lines[-lines_per_file:],
                )
            )
        return sorted(log_records, key=lambda item: item.updated_at or "", reverse=True)

    def load_events(self, tasks: list[TaskRecord], logs: list[LogRecord], limit: int = 24) -> list[EventRecord]:
        """Load explicit events or synthesize them from task and log state."""

        if self.events_path.exists():
            events: list[EventRecord] = []
            for line in read_tail_lines(self.events_path, max(limit * 4, limit)):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                events.append(
                    EventRecord(
                        kind=str(payload.get("kind", "event")),
                        source=str(payload.get("source", "orchx")),
                        message=str(payload.get("message", "")),
                        timestamp=payload.get("timestamp"),
                        level=str(payload.get("level", "info")),
                        event_id=optional_str(payload.get("event_id")),
                        seq=coerce_int(payload.get("seq")),
                        worker_id=optional_str(payload.get("worker_id")),
                        task_id=optional_str(payload.get("task_id")),
                        provenance=optional_str(payload.get("provenance")),
                        confidence=optional_str(payload.get("confidence")),
                        fingerprint=optional_str(payload.get("fingerprint")),
                        dedupe_key=optional_str(payload.get("dedupe_key")),
                    )
                )
            events.sort(key=lambda item: item.timestamp or "", reverse=True)
            return events[:limit]

        events: list[EventRecord] = []
        for task in tasks:
            message = f"{task.title} -> {task.status}"
            if task.verify_status not in {"unknown", ""}:
                message += f" / verify: {task.verify_status}"
            events.append(
                EventRecord(
                    kind="task",
                    source=task.owner,
                    message=message,
                    timestamp=task.updated_at,
                    level=severity_for_task(task.status, task.verify_status),
                )
            )

        for log in logs:
            if log.tail:
                events.append(
                    EventRecord(
                        kind="log",
                        source=log.name,
                        message=log.tail[-1],
                        timestamp=log.updated_at,
                        level="info",
                    )
                )

        events = [event for event in events if event.timestamp or event.message]
        events.sort(key=lambda item: item.timestamp or "", reverse=True)
        return events[:limit]

    def build_alerts(
        self,
        tasks: list[TaskRecord],
        *,
        agent_requests: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Build high-signal alerts for blocked, failed, or risky tasks."""

        alerts: list[dict[str, Any]] = []
        task_by_id = {task.id: task for task in tasks}
        now = datetime.now(tz=UTC)
        no_write_threshold = self.no_write_heartbeat_notice_seconds()
        finalization_threshold = self.worker_finalization_notice_seconds()
        for task in tasks:
            if task.status in {"blocked", "failed", "rejected"}:
                alerts.append(
                    {
                        "level": "critical",
                        "task_id": task.id,
                        "title": task.title,
                        "message": task.blocked_reason or f"Task entered {task.status}.",
                    }
                )
            elif task.verify_status == "fail":
                alerts.append(
                    {
                        "level": "warning",
                        "task_id": task.id,
                        "title": task.title,
                        "message": "Verifier reported a failing check.",
                    }
                )
            elif task.mailbox_count > 0:
                alerts.append(
                    {
                        "level": "notice",
                        "task_id": task.id,
                        "title": task.title,
                        "message": f"{task.mailbox_count} follow-up requests waiting in mailbox.",
                    }
                )
            evidence_state_alert = self.build_evidence_state_mismatch_alert(task)
            if evidence_state_alert:
                alerts.append(evidence_state_alert)
            if task.pending_scope_expansion_count > 0:
                alerts.append(
                    {
                        "level": "notice",
                        "task_id": task.id,
                        "title": task.title,
                        "message": f"{task.pending_scope_expansion_count} write_scope expansion request(s) need supervisor decision.",
                    }
                )
            no_write_alert = self.build_no_write_heartbeat_alert(task, now, no_write_threshold)
            if no_write_alert:
                alerts.append(no_write_alert)
            finalization_alert = self.build_worker_finalization_alert(
                task,
                now,
                finalization_threshold,
            )
            if finalization_alert:
                alerts.append(finalization_alert)
            artifact_alert = self.build_write_scope_artifact_pending_review_alert(
                task,
                now,
                finalization_threshold,
            )
            if artifact_alert:
                alerts.append(artifact_alert)
        requests = (
            agent_requests[:20]
            if agent_requests is not None
            else self.list_agent_requests(status="", limit=20)
        )
        for request in requests:
            request_task = task_by_id.get(str(request.get("task_id") or ""))
            if request_task is not None and self.task_is_closed_for_agent_requests(request_task):
                continue
            request_status = str(request.get("status") or "")
            if request_status not in AGENT_REQUEST_OPEN_STATUSES | AGENT_REQUEST_PENDING_REVIEW_STATUSES:
                continue
            alerts.append(
                {
                    "level": "notice" if request_status in AGENT_REQUEST_OPEN_STATUSES else "warning",
                    "task_id": str(request.get("task_id") or ""),
                    "title": str(request.get("summary") or request.get("request_type") or "Agent request"),
                    "message": (
                        f"{request.get('request_type', 'agent_request')} "
                        f"{request.get('id', '')} is {request_status}."
                    ),
                    "category": "agent_request",
                    "request_id": str(request.get("id") or request.get("request_id") or ""),
                    "request_type": str(request.get("request_type") or ""),
                    "status": request_status,
                }
            )
        return alerts[:10]

    def build_evidence_state_mismatch_alert(self, task: TaskRecord) -> dict[str, Any] | None:
        """Warn when evidence exists but task lifecycle never reached review."""

        if task.status not in {"draft", "ready"}:
            return None
        if task.verify_status == "changes_requested":
            return None
        if not has_evidence(task.evidence):
            return None
        return {
            "level": "warning",
            "task_id": task.id,
            "title": task.title,
            "message": (
                "Evidence is present but the task is still draft/ready; "
                "check worker claim/start/review lifecycle before approving."
            ),
            "advisory": False,
            "category": "evidence_state_mismatch",
            "status": task.status,
            "verify_status": task.verify_status,
        }

    def no_write_heartbeat_notice_seconds(self) -> int:
        """Return the weak-reminder threshold for live workers with no file writes."""

        configured = coerce_int(config_get(self.config, "supervision.no_write_heartbeat_notice_seconds"))
        if configured is None:
            return DEFAULT_NO_WRITE_HEARTBEAT_NOTICE_SECONDS
        return max(configured, 0)

    def worker_finalization_notice_seconds(self) -> int:
        """Return the weak-reminder threshold for live workers with log progress but no review evidence."""

        configured = coerce_int(config_get(self.config, "supervision.worker_finalization_notice_seconds"))
        if configured is None:
            return DEFAULT_WORKER_FINALIZATION_NOTICE_SECONDS
        return max(configured, 0)

    def build_no_write_heartbeat_alert(
        self,
        task: TaskRecord,
        now: datetime,
        threshold_seconds: int,
    ) -> dict[str, Any] | None:
        """Notice when a live worker keeps heartbeating but has not touched write_scope."""

        if threshold_seconds <= 0 or task.status not in ACTIVE_TASK_STATUSES:
            return None

        heartbeat_at = parse_iso_datetime(task.heartbeat_at)
        if heartbeat_at is None:
            return None

        # Ignore stale heartbeat metadata; other lock/lease logic handles dead workers.
        if (now - heartbeat_at).total_seconds() > max(threshold_seconds, 120):
            return None

        started_at = parse_iso_datetime(task.updated_at) or parse_iso_datetime(task.claimed_at)
        if started_at is None:
            return None

        latest_write = self.latest_write_scope_mtime(task)
        last_progress = max(value for value in (started_at, latest_write) if value is not None)
        quiet_seconds = (heartbeat_at - last_progress).total_seconds()
        if quiet_seconds < threshold_seconds:
            return None

        quiet_minutes = max(int(quiet_seconds // 60), 1)
        return {
            "level": "notice",
            "task_id": task.id,
            "title": task.title,
            "message": (
                f"Heartbeat is live but no write_scope file changed for about {quiet_minutes}m; "
                "observe before intervening."
            ),
            "advisory": True,
            "category": "heartbeat_no_write",
            "heartbeat_at": heartbeat_at.isoformat(),
            "last_write_scope_change_at": latest_write.isoformat() if latest_write else None,
            "threshold_seconds": threshold_seconds,
        }

    def build_worker_finalization_alert(
        self,
        task: TaskRecord,
        now: datetime,
        threshold_seconds: int,
    ) -> dict[str, Any] | None:
        """Notice when a live worker is logging but has not recorded review evidence."""

        if threshold_seconds <= 0 or task.status not in ACTIVE_TASK_STATUSES:
            return None
        if has_evidence(task.evidence):
            return None

        heartbeat_at = parse_iso_datetime(task.heartbeat_at)
        if heartbeat_at is None:
            return None
        if (now - heartbeat_at).total_seconds() > max(threshold_seconds, 120):
            return None

        started_at = parse_iso_datetime(task.updated_at) or parse_iso_datetime(task.claimed_at)
        if started_at is None:
            return None

        latest_log = self.latest_worker_log_mtime(task)
        if latest_log is None or latest_log <= started_at:
            return None

        elapsed_seconds = (latest_log - started_at).total_seconds()
        if elapsed_seconds < threshold_seconds:
            return None

        elapsed_minutes = max(int(elapsed_seconds // 60), 1)
        return {
            "level": "notice",
            "task_id": task.id,
            "title": task.title,
            "message": (
                f"Worker log has progressed for about {elapsed_minutes}m but the task "
                "has not reached review or recorded evidence; observe finalization before intervening."
            ),
            "advisory": True,
            "category": "worker_finalization_stalled",
            "heartbeat_at": heartbeat_at.isoformat(),
            "last_worker_log_at": latest_log.isoformat(),
            "threshold_seconds": threshold_seconds,
        }

    def build_write_scope_artifact_pending_review_alert(
        self,
        task: TaskRecord,
        now: datetime,
        threshold_seconds: int,
    ) -> dict[str, Any] | None:
        """Notice when write_scope artifacts exist but no review/evidence has landed."""

        if threshold_seconds <= 0 or task.status not in ACTIVE_TASK_STATUSES:
            return None
        if has_evidence(task.evidence):
            return None
        heartbeat_at = parse_iso_datetime(task.heartbeat_at)
        if heartbeat_at is None:
            return None
        if (now - heartbeat_at).total_seconds() > max(threshold_seconds, 120):
            return None

        started_at = parse_iso_datetime(task.updated_at) or parse_iso_datetime(task.claimed_at)
        latest_write = self.latest_write_scope_mtime(task)
        if started_at is None or latest_write is None or latest_write <= started_at:
            return None

        elapsed_seconds = (heartbeat_at - latest_write).total_seconds()
        if elapsed_seconds < threshold_seconds:
            return None

        elapsed_minutes = max(int(elapsed_seconds // 60), 1)
        return {
            "level": "notice",
            "task_id": task.id,
            "title": task.title,
            "message": (
                f"write_scope artifact changed about {elapsed_minutes}m ago but the task "
                "has not reached review or recorded evidence; likely waiting for worker finalization."
            ),
            "advisory": True,
            "category": "write_scope_artifact_pending_review",
            "heartbeat_at": heartbeat_at.isoformat(),
            "last_write_scope_change_at": latest_write.isoformat(),
            "threshold_seconds": threshold_seconds,
        }

    def latest_worker_log_mtime(self, task: TaskRecord) -> datetime | None:
        """Return the newest likely worker log mtime for a task."""

        names = {
            task.id,
            task.owner,
            task.claimed_by or "",
            f"worker-{task.id}",
            f"worker-{task.owner}" if task.owner else "",
            f"remote-{task.id}",
        }
        candidates: list[Path] = []
        seen: set[Path] = set()
        for name in names:
            normalized = safe_name(str(name or ""))
            if not normalized:
                continue
            for path in (
                self.log_dir / f"{normalized}.log",
                self.log_dir / f"worker-{normalized}.log",
                self.log_dir / f"remote-{normalized}.log",
            ):
                if path not in seen:
                    candidates.append(path)
                    seen.add(path)

        latest: datetime | None = None
        for path in candidates:
            try:
                if not path.exists() or not path.is_file():
                    continue
                timestamp = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            except OSError:
                continue
            if latest is None or timestamp > latest:
                latest = timestamp
        return latest

    def latest_write_scope_mtime(self, task: TaskRecord) -> datetime | None:
        """Return the newest mtime under a task's write_scope, capped for cheap alerts."""

        latest: datetime | None = None
        scanned = 0
        for path in self.iter_write_scope_paths(task.write_scope):
            if scanned >= MAX_WRITE_SCOPE_MTIME_PATHS:
                break
            scanned += 1
            try:
                if not path.exists() or not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            timestamp = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
            if latest is None or timestamp > latest:
                latest = timestamp
        return latest

    def iter_write_scope_paths(self, write_scope: list[str]):
        """Yield concrete files/directories matching write_scope entries."""

        for item in normalize_write_scope(write_scope):
            raw = item.strip()
            if not raw:
                continue
            base, pattern = self.resolve_write_scope_pattern(raw)
            if has_glob_pattern(pattern):
                candidates = base.glob(pattern)
            else:
                candidates = [base / pattern]
            for path in candidates:
                if should_skip_mtime_path(path):
                    continue
                if path.is_dir():
                    yield path
                    for child in path.rglob("*"):
                        if should_skip_mtime_path(child):
                            continue
                        if child.is_file():
                            yield child
                else:
                    yield path

    def resolve_write_scope_pattern(self, raw: str) -> tuple[Path, str]:
        """Resolve write_scope patterns against OrchX root or workspace target."""

        path = Path(raw).expanduser()
        if path.is_absolute():
            return Path(path.anchor or "/"), str(path.relative_to(path.anchor or "/"))

        normalized = raw.replace("\\", "/").lstrip("./")
        workspace_target = resolve_workspace_path(self.root_dir, self.config, "workspace.target")
        workspace_candidate = (workspace_target / raw).resolve(strict=False)
        root_candidate = (self.root_dir / raw).resolve(strict=False)

        if is_control_plane_relative_path(normalized):
            return self.root_dir, raw
        if workspace_candidate.exists() or has_glob_pattern(raw):
            return workspace_target, raw
        if root_candidate.exists():
            return self.root_dir, raw
        return workspace_target, raw

    def build_summary(
        self,
        tasks: list[TaskRecord],
        workers: list[WorkerRecord],
        alerts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Aggregate a dashboard-friendly summary."""

        status_counter = Counter(task.status for task in tasks)
        verify_counter = Counter(task.verify_status for task in tasks)
        pending_fixes = sum(task.mailbox_count for task in tasks)
        active_workers = sum(1 for worker in workers if worker.status in {"claimed", "in_progress", "running"})
        total_workers = len(workers)
        idle_workers = sum(1 for worker in workers if worker.status in {"idle", "draft", "ready"})

        return {
            "task_count": len(tasks),
            "total_workers": total_workers,
            "active_workers": active_workers,
            "idle_workers": idle_workers,
            "pending_fixes": pending_fixes,
            "status_counts": dict(status_counter),
            "verify_counts": dict(verify_counter),
            "alert_count": len(alerts),
            "healthy": not any(task.status in {"blocked", "failed", "rejected"} for task in tasks),
        }

    def is_process_running(self, pid: int | None) -> bool:
        """Check whether a persisted worker PID still exists."""

        if not pid or pid <= 0:
            return False

        try:
            os.kill(pid, 0)
        except OSError:
            return False
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            return True
        fields = stat.split()
        return len(fields) < 3 or fields[2] != "Z"
        return True

    def build_manager_view(
        self,
        brief: dict[str, Any],
        tasks: list[TaskRecord],
        alerts: list[dict[str, Any]],
        project: dict[str, Any],
    ) -> dict[str, Any]:
        """Build the user-facing execution manager view."""

        focus = extract_focus_points(brief.get("requirements") or brief.get("objective"))
        review_count = sum(1 for task in tasks if task.status in {"review", "verified"})
        project_label = brief.get("project_name") or path_label(brief.get("project_path")) or "当前项目"
        project_path = brief.get("project_path") or project.get("workspace_target") or "尚未指定项目路径"
        objective = brief.get("objective") or "还没有写目标，OrchX 暂时只能停留在待命状态。"
        queued = brief.get("status") == "queued"
        active = any(task.status in {"claimed", "in_progress"} for task in tasks)
        profile = project.get("profile", {})
        profile_name = str(profile.get("name") or "默认执行画像")
        active_sprint = coerce_int(profile.get("active_sprint")) or 1
        current_mission = profile.get("current_mission") or {}
        current_mission_label = str(current_mission.get("name") or f"sprint-{active_sprint}")

        narrative = (
            f"我会先按「{profile_name}」这套执行画像理解 {project_label} 在 {project_path} 的现状，"
            f"再把目标拆成可并行的任务卡，最后用 verifier 做回归验收。"
        )

        next_actions: list[str] = []
        if not brief.get("project_path"):
            next_actions.append("先填项目路径，让 OrchX 知道从哪里接手。")
        if not brief.get("objective") and not brief.get("requirements"):
            next_actions.append("把你真正想要的结果写进需求区，不要只给一个方向词。")
        if brief.get("project_path") and (brief.get("objective") or brief.get("requirements")) and not queued:
            next_actions.append("内容够用了，点击“交给 OrchX”把 brief 排入执行。")
        if queued and not active:
            next_actions.append("当前 brief 已排队，下一步应该生成正式 task cards 并启动 worker。")
        if review_count > 0:
            next_actions.append(f"现在有 {review_count} 个事项进入 review/verified，可优先盯这些结果。")
        if alerts:
            next_actions.append("系统里已经出现阻塞或风险，先看右侧提醒再决定是否继续并行。")

        if not next_actions:
            next_actions.append("当前状态健康，可以继续补充边界、优先级和交付标准。")

        # ── Settings: primary (always visible) + advanced (collapsed) ──
        settings_primary = [
            {
                "label": "执行画像",
                "value": profile_name,
                "note": profile.get("description") or "决定 OrchX 用哪套任务语境理解项目。",
            },
            {
                "label": "当前 Sprint",
                "value": f"Sprint {active_sprint} · {current_mission_label}",
                "note": f"共 {profile.get('mission_count', 0)} 份 mission 文件。",
            },
            {
                "label": "任务来源",
                "value": humanize_task_source(str(profile.get("task_source") or "missions")),
            },
            {
                "label": "默认项目路径",
                "value": path_label(project.get("workspace_target")) or "未配置",
                "note": "委派表单里的项目路径会覆盖此默认值。",
            },
        ]
        settings_advanced = [
            {
                "label": "Profile 目录",
                "value": profile.get("dir") or "未配置",
                "mono": True,
            },
            {
                "label": "Missions 目录",
                "value": profile.get("missions_dir") or "未配置",
                "mono": True,
            },
            {
                "label": "Prompt 上下文",
                "value": profile.get("prompt_context_path") or "未配置",
                "mono": True,
            },
            {
                "label": "完整项目路径",
                "value": project.get("workspace_target") or "未配置",
                "mono": True,
            },
        ]
        settings = settings_primary  # backwards compat — the UI can read both

        # ── Pipeline: derive status from real task distribution ──
        task_statuses = Counter(task.status for task in tasks)
        total = len(tasks) or 1  # avoid div-by-zero
        has_tasks = len(tasks) > 0
        done_count = sum(task_statuses.get(s, 0) for s in ("verified", "merged"))
        active_count = sum(task_statuses.get(s, 0) for s in ("claimed", "in_progress", "running"))
        review_in_plan = sum(task_statuses.get(s, 0) for s in ("review", "verified"))

        # Phase 1: understand project
        phase1_done = has_tasks or queued
        # Phase 2: task decomposition
        phase2_done = has_tasks
        # Phase 3: parallel execution
        phase3_progress = round(((active_count + done_count + review_in_plan) / total) * 100) if has_tasks else 0
        # Phase 4: verification
        phase4_progress = round((done_count / total) * 100) if has_tasks else 0

        plan = [
            {
                "title": "理解项目",
                "owner": "architect",
                "status": "verified" if phase1_done else ("ready" if brief.get("project_path") else "draft"),
                "summary": f"读取 {project_path} 的结构、边界和上下文。",
                "progress": 100 if phase1_done else 0,
            },
            {
                "title": "拆任务与排优先级",
                "owner": "architect",
                "status": "verified" if phase2_done else ("in_progress" if queued else "draft"),
                "summary": f"已生成 {len(tasks)} 个任务卡。" if has_tasks else "把需求切成可并行的任务卡。",
                "progress": 100 if phase2_done else (50 if queued else 0),
            },
            {
                "title": "并行执行",
                "owner": "executor",
                "status": "in_progress" if active else ("ready" if queued and has_tasks else "draft"),
                "summary": f"{active_count} 个执行中，{done_count} 个已完成。" if has_tasks else "等待任务分配。",
                "progress": phase3_progress,
            },
            {
                "title": "验收与汇报",
                "owner": "verifier",
                "status": "in_progress" if review_count else ("ready" if done_count > 0 else "draft"),
                "summary": f"{review_count} 个待审，{done_count} 个已验证。" if has_tasks else "等待执行结果。",
                "progress": phase4_progress,
            },
        ]

        commands = [
            {"label": "启动工作台", "command": "bash scripts/start-dashboard.sh"},
            {"label": "查看状态", "command": "bash scripts/status.sh"},
            {"label": "启动编排", "command": f"bash scripts/launch-team.sh {active_sprint}"},
        ]

        return {
            "brief": brief,
            "narrative": narrative,
            "focus": focus,
            "next_actions": next_actions[:4],
            "plan": plan,
            "commands": commands,
            "review_count": review_count,
            "project_label": project_label,
            "objective": objective,
            "settings": settings,
            "settings_advanced": settings_advanced,
        }

    def read_lock_map(self) -> dict[str, int]:
        """Read worker lock pids from state/locks."""

        lock_dir = self.state_dir / "locks"
        if not lock_dir.exists():
            return {}

        results: dict[str, int] = {}
        for path in lock_dir.glob("*.lock"):
            raw = path.read_text(encoding="utf-8", errors="replace").strip()
            if raw.isdigit():
                pid = int(raw)
                if self.is_process_running(pid):
                    results[path.stem] = pid
        return results

    def read_mailbox_counts(self) -> dict[str, int]:
        """Count fix requests waiting for each task or worker."""

        counts: dict[str, int] = {}
        mailbox_dir = self.state_dir / "mailbox"
        if mailbox_dir.exists():
            for child in mailbox_dir.iterdir():
                if child.is_dir():
                    count = len(list(child.glob("fix-*.md")))
                    if count:
                        counts[child.name] = counts.get(child.name, 0) + count
        for intervention in self.list_interventions(status="open", limit=10_000):
            keys = {str(intervention.get("task_id") or ""), str(intervention.get("target") or "")}
            for key in keys:
                if key:
                    counts[key] = counts.get(key, 0) + 1
        task_map = self.task_map()
        for request in self.list_agent_requests(status="", limit=10_000):
            if str(request.get("status") or "") not in AGENT_REQUEST_OPEN_STATUSES | AGENT_REQUEST_PENDING_REVIEW_STATUSES:
                continue
            task = task_map.get(str(request.get("task_id") or ""))
            if task is not None and self.raw_task_is_closed_for_agent_requests(task):
                continue
            keys = {str(request.get("task_id") or ""), str(request.get("worker_id") or "")}
            for key in keys:
                if key:
                    counts[key] = counts.get(key, 0) + 1
        return counts

    @staticmethod
    def task_is_closed_for_agent_requests(task: TaskRecord) -> bool:
        """Return true when advisory request counts should ignore a task."""

        return task.status in CLOSED_TASK_STATUSES or task.verify_status in CLOSED_TASK_STATUSES

    @staticmethod
    def raw_task_is_closed_for_agent_requests(task: dict[str, Any]) -> bool:
        """Dict-shaped companion for task_is_closed_for_agent_requests."""

        return (
            str(task.get("status") or "") in CLOSED_TASK_STATUSES
            or str(task.get("verify_status") or "") in CLOSED_TASK_STATUSES
        )

    # Legacy compatibility knob. state/events.jsonl is the append-only ledger.
    MAX_EVENT_LINES = 200

    # ── Task mutations (UI-driven supervisor actions) ──────────────

    #: allowed transitions: action -> (target_status, allowed_from_statuses or None)
    _TASK_ACTIONS = {
        "claim":    ("claimed",  CLAIMABLE_TASK_STATUSES),
        "start":    ("in_progress", ACTIVE_TASK_STATUSES),
        "review":   ("review",   ACTIVE_TASK_STATUSES | {"review", "verified", "merged"}),
        "append_evidence": (None, None),
        "request_changes": ("ready", {"review"}),
        "heartbeat": (None,      ACTIVE_TASK_STATUSES),
        "approve":  ("verified", {"review"}),
        "merge":    ("merged", {"verified"}),
        "authorize_delete": (None, None),
        "reject":   ("rejected", None),
        "block":    ("blocked",  None),
        "unblock":  ("ready",    {"blocked", "failed", "rejected"}),
        "requeue":  ("ready",    ACTIVE_TASK_STATUSES | {"blocked"}),
        "supersede": ("superseded", None),
        "reassign": (None,       None),  # does not change status, only owner
    }

    def _read_raw_tasks(self) -> dict[str, Any]:
        """Read raw tasks.json (preserves the original dict/list container)."""

        if not self.tasks_path.exists():
            return {"tasks": {}}
        try:
            with self.tasks_path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return {"tasks": {}}
        if not isinstance(data, dict):
            return {"tasks": {}}
        data.setdefault("tasks", {})
        return data

    def _write_raw_tasks(self, data: dict[str, Any]) -> None:
        """Persist tasks.json atomically."""

        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.tasks_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.tasks_path)

    @contextmanager
    def _tasks_lock(self):
        """Serialize task read-modify-write operations across local processes."""

        self.state_dir.mkdir(parents=True, exist_ok=True)
        with self.tasks_lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """Return the raw task record for ``task_id`` or ``None`` if not found."""

        raw = self._read_raw_tasks().get("tasks", {})
        if isinstance(raw, dict):
            item = raw.get(task_id)
            if not isinstance(item, dict):
                return None
            return {"id": task_id, **item}
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict) and str(entry.get("id") or entry.get("task_id")) == task_id:
                    return dict(entry)
        return None

    def task_map(self) -> dict[str, dict[str, Any]]:
        """Return raw task records keyed by id for supervisor-side planning."""

        raw = self._read_raw_tasks().get("tasks", {})
        if isinstance(raw, dict):
            return {
                str(task_id): {"id": str(task_id), **item}
                for task_id, item in raw.items()
                if isinstance(item, dict)
            }
        if isinstance(raw, list):
            out: dict[str, dict[str, Any]] = {}
            for entry in raw:
                if not isinstance(entry, dict):
                    continue
                task_id = str(entry.get("id") or entry.get("task_id") or "")
                if task_id:
                    out[task_id] = dict(entry)
            return out
        return {}


    def _append_typed_evidence_refs(
        self,
        record: dict[str, Any],
        evidence: Any,
        *,
        timestamp: str,
        source: str,
    ) -> None:
        refs = append_unique_evidence_refs(record.get("evidence_refs"), evidence, timestamp=timestamp, source=source)
        if refs:
            record["evidence_refs"] = refs


    def request_scope_expansion(
        self,
        task_id: str,
        *,
        paths: list[str],
        reason: str,
        requested_by: str,
        details: dict[str, Any] | None = None,
        _locked: bool = False,
    ) -> dict[str, Any]:
        """Record a write-scope expansion request with explicit timing."""

        if not _locked:
            with self._tasks_lock():
                return self.request_scope_expansion(
                    task_id,
                    paths=paths,
                    reason=reason,
                    requested_by=requested_by,
                    details=details,
                    _locked=True,
                )

        normalized_paths = normalize_write_scope(paths)
        if not normalized_paths:
            raise ValueError("at least one requested path is required")
        reason = str(reason or "").strip()
        if not reason:
            raise ValueError("reason is required")

        raw = self._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("tasks.json uses an unsupported shape (expected dict)")
        if task_id not in tasks:
            raise ValueError(f"Task '{task_id}' not found")

        record = dict(tasks[task_id])
        timestamp = now_iso()
        request_id = f"scope-{now_compact()}-{len(ensure_list(record.get('scope_expansion_requests'))) + 1}"
        request = {
            "id": request_id,
            "status": "pending",
            "paths": normalized_paths,
            "reason": reason,
            "requested_by": str(requested_by or record.get("owner") or "worker").strip() or "worker",
            "requested_at": timestamp,
            "request_timing": scope_request_timing(details),
            "advisory_only": True,
            "can_mutate_write_scope": False,
        }
        if isinstance(details, dict) and details:
            request["details"] = details
        requests = ensure_list(record.get("scope_expansion_requests"))
        requests.append(request)
        record["scope_expansion_requests"] = requests
        record["updated_at"] = timestamp
        tasks[task_id] = record
        raw["tasks"] = tasks
        self._write_raw_tasks(raw)
        self.append_event(
            kind="scope",
            source=request["requested_by"],
            level="notice",
            message=f"task {task_id}: scope expansion requested id={request_id}",
            task_id=task_id,
        )
        return {"id": task_id, **record, "scope_expansion_request": request}

    def record_failure_packet(
        self,
        task_id: str,
        packet: dict[str, Any],
        *,
        _locked: bool = False,
    ) -> dict[str, Any]:
        """Attach a structured failure packet and typed evidence reference."""

        if not _locked:
            with self._tasks_lock():
                return self.record_failure_packet(task_id, packet, _locked=True)

        if not isinstance(packet, dict) or not packet:
            raise ValueError("failure packet is required")

        raw = self._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("tasks.json uses an unsupported shape (expected dict)")
        if task_id not in tasks:
            raise ValueError(f"Task '{task_id}' not found")

        record = dict(tasks[task_id])
        normalized = dict(packet)
        normalized["task_id"] = task_id
        normalized.setdefault("recorded_at", now_iso())
        packets = [item for item in ensure_list(record.get("failure_packets")) if isinstance(item, dict)]
        packets.append(normalized)
        record["failure_packets"] = packets[-20:]
        record["latest_failure_packet"] = normalized
        self._append_typed_evidence_refs(
            record,
            [
                {
                    "type": "failure_packet",
                    "path": str(normalized.get("path") or normalized.get("record_path") or ""),
                    "content_hash": str(normalized.get("content_hash") or normalized.get("evidence_hash") or ""),
                    "failure_class": str(normalized.get("failure_class") or ""),
                    "reason": str(normalized.get("reason") or ""),
                }
            ],
            timestamp=str(normalized["recorded_at"]),
            source="failure_packet",
        )
        record["updated_at"] = now_iso()
        tasks[task_id] = record
        raw["tasks"] = tasks
        self._write_raw_tasks(raw)
        self.append_event(
            kind="failure_packet",
            source="worker",
            level="warning",
            message=(
                f"task {task_id}: failure_packet class={normalized.get('failure_class', '')} "
                f"reason={normalized.get('reason', '')}"
            ),
        )
        return {"id": task_id, **record, "failure_packet": normalized}

    def decide_scope_expansion(
        self,
        task_id: str,
        *,
        request_id: str,
        decision: str,
        rationale: str,
        decided_by: str,
        _locked: bool = False,
    ) -> dict[str, Any]:
        """Approve or reject a pending write-scope expansion request."""

        if not _locked:
            with self._tasks_lock():
                return self.decide_scope_expansion(
                    task_id,
                    request_id=request_id,
                    decision=decision,
                    rationale=rationale,
                    decided_by=decided_by,
                    _locked=True,
                )

        decision = str(decision or "").strip()
        if decision not in {"approve", "reject"}:
            raise ValueError("decision must be approve or reject")
        rationale = str(rationale or "").strip()
        if not rationale:
            raise ValueError("rationale is required")

        raw = self._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("tasks.json uses an unsupported shape (expected dict)")
        if task_id not in tasks:
            raise ValueError(f"Task '{task_id}' not found")

        record = dict(tasks[task_id])
        requests = ensure_list(record.get("scope_expansion_requests"))
        request_index = find_scope_request_index(requests, request_id)
        if request_index is None:
            raise ValueError(f"scope expansion request '{request_id}' not found")
        request = dict(requests[request_index])
        if str(request.get("status") or "") != "pending":
            raise ValueError(f"scope expansion request '{request_id}' is already {request.get('status')}")

        timestamp = now_iso()
        authority = verify_supervisor_mutation_authority(
            self.root_dir,
            "scope_decide",
            {},
            actor=str(decided_by or "supervisor"),
        )
        if authority.get("status") == "denied":
            self.append_event(
                kind="mutation_authority",
                source=str(authority.get("role") or authority.get("actor") or "unknown"),
                level="warning",
                message=(
                    f"task {task_id}: permission_denied action=scope_decide "
                    f"reason={authority.get('reason', '')}"
                ),
                task_id=task_id,
            )
            raise PermissionError(
                "permission_denied: supervisor mutation authority required "
                f"for scope_decide ({authority.get('reason', '')})"
            )
        details = request.get("details") if isinstance(request.get("details"), dict) else {}
        request_timing = str(request.get("request_timing") or "") or scope_request_timing(details)
        if decision == "approve" and request_timing == "post_facto_detected" and actor_is_autopilot(decided_by):
            raise ValueError(
                f"scope expansion request '{request_id}' is post_facto_detected; "
                "autopilot cannot final-approve it"
            )
        request["status"] = "approved" if decision == "approve" else "rejected"
        request["decision"] = decision
        request["rationale"] = rationale
        request["decided_by"] = str(decided_by or "supervisor")
        request["decided_at"] = timestamp
        request["request_timing"] = request_timing
        request["mutation_authority"] = authority_public_receipt(authority)
        request["can_mutate_write_scope"] = decision == "approve"

        if decision == "approve":
            requested_paths = normalize_write_scope(request.get("paths"))
            forbidden_scope = normalize_write_scope(record.get("forbidden_scope"))
            conflict = first_scope_conflict(requested_paths, forbidden_scope)
            if conflict is not None:
                requested, forbidden = conflict
                raise ValueError(
                    f"Cannot approve scope expansion '{request_id}': requested path "
                    f"'{requested}' conflicts with forbidden_scope '{forbidden}'"
                )
            record["write_scope"] = append_unique_list(record.get("write_scope"), requested_paths)

        requests[request_index] = request
        record["scope_expansion_requests"] = requests
        record["updated_at"] = timestamp
        tasks[task_id] = record
        raw["tasks"] = tasks
        self._write_raw_tasks(raw)
        self.append_event(
            kind="scope",
            source="supervisor",
            level="info",
            message=f"task {task_id}: scope expansion {decision} id={request_id}",
            task_id=task_id,
        )
        return {"id": task_id, **record, "scope_expansion_request": request}





    # ── Sprint / mailbox / logs (Phase 3) ──────────────────────────



    # ── Interventions / live hand-raise channel ─────────────────────




    # ── Agent requests / contract handshakes ───────────────────────














    def mutate_task(
        self,
        task_id: str,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Apply a supervisor action to a task and persist.

        Returns the updated task record. Raises ``ValueError`` on invalid input.
        """

        payload = dict(payload or {})
        if not payload.pop("_orchx_locked", False):
            locked_payload = dict(payload)
            locked_payload["_orchx_locked"] = True
            with self._tasks_lock():
                return self.mutate_task(task_id, action, locked_payload)

        if action not in self._TASK_ACTIONS:
            raise ValueError(f"Unknown action '{action}'")

        raw = self._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("tasks.json uses an unsupported shape (expected dict)")

        if task_id not in tasks:
            raise ValueError(f"Task '{task_id}' not found")

        record = dict(tasks[task_id])

        target_status, allowed_from = self._TASK_ACTIONS[action]
        current_status = normalize_status(str(record.get("status", "draft")))
        timestamp = now_iso()

        authority = verify_supervisor_mutation_authority(
            self.root_dir,
            action,
            payload,
            actor=str(payload.get("actor") or payload.get("decided_by") or "supervisor"),
        )
        if authority.get("status") == "denied":
            self.append_event(
                kind="mutation_authority",
                source=str(authority.get("role") or authority.get("actor") or "unknown"),
                level="warning",
                message=(
                    f"task {task_id}: permission_denied action={action} "
                    f"reason={authority.get('reason', '')}"
                ),
                task_id=task_id,
            )
            raise PermissionError(
                "permission_denied: supervisor mutation authority required "
                f"for {action} ({authority.get('reason', '')})"
            )
        if authority.get("status") == "ok":
            payload["mutation_authority"] = authority_public_receipt(authority)

        if allowed_from is not None and current_status not in allowed_from:
            raise ValueError(
                f"Cannot {action} from status '{current_status}' "
                f"(allowed: {sorted(allowed_from)})"
            )

        message_parts: list[str] = [f"task {task_id}: {action}"]

        if action == "claim":
            validate_dependencies_satisfied(task_id, record, tasks)
            validate_write_scope_available(task_id, record, tasks)
            owner = str(payload.get("owner") or record.get("owner") or "").strip()
            if not owner:
                raise ValueError("owner is required to claim a task")
            claim_payload = payload.get("claim")
            if claim_payload is not None:
                record["claim"] = claim_payload
            record["owner"] = owner
            record["status"] = target_status  # claimed
            record["claim_id"] = (
                optional_str(payload.get("claim_id"))
                or claim_payload_str(claim_payload, "claim_id")
                or f"{task_id}:{timestamp}"
            )
            record["claimed_by"] = (
                optional_str(payload.get("claimed_by"))
                or claim_payload_str(claim_payload, "worker_id")
                or owner
            )
            record["claimed_at"] = optional_str(payload.get("claimed_at")) or timestamp
            payload_attempt = coerce_int(payload.get("attempt"))
            record["attempt"] = payload_attempt if payload_attempt is not None else (coerce_int(record.get("attempt")) or 0) + 1
            update_runtime_metadata(record, payload)
            if "run_id" not in payload:
                claim_run_id = claim_payload_str(claim_payload, "run_id")
                if claim_run_id:
                    record["run_id"] = claim_run_id
            if "worker_endpoint" not in payload:
                claim_endpoint = claim_payload_str(claim_payload, "endpoint")
                if claim_endpoint:
                    record["worker_endpoint"] = claim_endpoint
            ensure_attempt_record(record, timestamp, status="claimed")
            repair_request = record_repair_attempt_for_active_cr(record, timestamp)
            if repair_request:
                message_parts.append(f"repair_cr={repair_request.get('id', '')}")
            message_parts.append(f"owner={owner}")
            message_parts.append(f"claim_id={record['claim_id']}")

        elif action == "start":
            record["status"] = target_status  # in_progress
            if not optional_str(record.get("claimed_by")):
                record["claimed_by"] = optional_str(payload.get("claimed_by")) or optional_str(record.get("owner"))
            update_runtime_metadata(record, payload, default_heartbeat_at=timestamp)
            update_attempt_record(record, timestamp, status="in_progress", started_at=timestamp)
            if optional_str(record.get("run_id")):
                message_parts.append(f"run_id={record['run_id']}")

        elif action == "review":
            if "evidence" in payload:
                record["evidence"] = append_unique_list(record.get("evidence"), payload.get("evidence"))
                self._append_typed_evidence_refs(record, payload.get("evidence"), timestamp=timestamp, source="task_review")
            require_task_evidence(record, action)
            if current_status in {"verified", "merged"}:
                record["status"] = current_status
                record["verify_status"] = optional_str(record.get("verify_status")) or "verified"
            else:
                record["status"] = target_status  # review
                verify_status = optional_str(payload.get("verify_status")) or optional_str(record.get("verify_status"))
                record["verify_status"] = "pending" if verify_status in {None, "unknown", "changes_requested"} else verify_status
            record["evidence_status"] = "present"
            update_runtime_metadata(record, payload)
            if current_status in {"verified", "merged"}:
                update_attempt_record(record, timestamp, evidence=payload.get("evidence"))
                message_parts.append(f"already={current_status}")
            else:
                update_attempt_record(
                    record,
                    timestamp,
                    status="review",
                    reviewed_at=timestamp,
                    evidence=payload.get("evidence"),
                )
            message_parts.append("evidence=present")

        elif action == "append_evidence":
            if not has_evidence(payload.get("evidence")):
                raise ValueError("evidence is required to append_evidence")
            record["evidence"] = append_unique_list(record.get("evidence"), payload.get("evidence"))
            self._append_typed_evidence_refs(record, payload.get("evidence"), timestamp=timestamp, source="append_evidence")
            record["evidence_status"] = "present"
            record["evidence_appended_at"] = timestamp
            update_runtime_metadata(record, payload)
            update_attempt_record(record, timestamp, evidence=payload.get("evidence"))
            message_parts.append("evidence=present")

        elif action == "request_changes":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            record["status"] = target_status  # ready
            record["verify_status"] = "changes_requested"
            reason = str(payload.get("reason", "")).strip()
            validate_verification_command_ids(
                self.root_dir,
                self.config,
                [str(item) for item in ensure_list(payload.get("verification_command_ids")) if str(item or "").strip()],
            )
            if reason:
                record["changes_requested_reason"] = reason
                message_parts.append(f"reason={reason}")
            record["changes_requested_at"] = timestamp
            update_runtime_metadata(record, payload)
            record_change_request(record, timestamp, reason, payload)
            update_attempt_record(
                record,
                timestamp,
                status="changes_requested",
                changes_requested_at=timestamp,
                changes_requested_reason=reason,
            )

        elif action == "heartbeat":
            update_runtime_metadata(record, payload, default_heartbeat_at=timestamp)
            message_parts.append(f"heartbeat_at={record.get('heartbeat_at')}")

        elif action == "reassign":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            owner = str(payload.get("owner", "")).strip()
            if not owner:
                raise ValueError("owner is required to reassign")
            record["owner"] = owner
            message_parts.append(f"owner={owner}")

        elif action == "authorize_delete":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            paths = [
                str(item).strip().replace("\\", "/").lstrip("/")
                for item in ensure_list(payload.get("paths") or payload.get("delete_paths"))
                if str(item or "").strip()
            ]
            if not paths or any(path in {".", "*"} or ".." in Path(path).parts for path in paths):
                raise ValueError("authorize_delete requires exact safe paths")
            attempt = coerce_int(record.get("attempt")) or 1
            authorizations = [
                item
                for item in ensure_list(record.get("delete_authorizations"))
                if isinstance(item, dict)
            ]
            authorization = {
                "id": "delete-" + hashlib.sha256(
                    f"{task_id}:{attempt}:{timestamp}:{','.join(sorted(set(paths)))}".encode("utf-8")
                ).hexdigest()[:16],
                "task_id": task_id,
                "attempt": attempt,
                "paths": sorted(set(paths)),
                "decision": "authorize",
                "actor": str(payload.get("actor") or "supervisor"),
                "authorized_at": timestamp,
            }
            authorizations.append(authorization)
            record["delete_authorizations"] = authorizations[-20:]
            message_parts.append(f"authorization_id={authorization['id']}")
            message_parts.append(f"paths={len(authorization['paths'])}")

        elif action == "approve":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            if "evidence" in payload:
                record["evidence"] = append_unique_list(record.get("evidence"), payload.get("evidence"))
                self._append_typed_evidence_refs(record, payload.get("evidence"), timestamp=timestamp, source="task_approve")
            require_task_evidence(record, action)
            open_interventions = self.list_interventions(task_id=task_id, status="open", limit=100)
            open_agent_requests = self.list_agent_requests(task_id=task_id, status="", limit=100)
            gate_record = enrich_runtime_gate_artifacts(self.root_dir, task_id, record)
            gate_record["detector_status"] = detector_status_for_task(gate_record)
            gate = evaluate_approval_gate(
                gate_record,
                open_interventions=open_interventions,
                open_agent_requests=open_agent_requests,
            )
            override_payload = normalize_override_payload(
                payload.get("supervisor_override") if "supervisor_override" in payload else payload.get("override")
            )
            if gate.blockers:
                if gate.non_overridable_blockers:
                    record["mechanical_gate"] = gate.to_dict()
                    raise ValueError(
                        "approval honesty gate blocked: "
                        + "; ".join(
                            str(item.get("reason") or item.get("kind") or item)
                            for item in gate.non_overridable_blockers
                        )
                    )
                if not override_payload:
                    record["mechanical_gate"] = gate.to_dict()
                    raise ValueError(
                        "approval gate blocked: "
                        + "; ".join(str(item.get("kind") or item) for item in gate.blockers)
                    )
                override = build_supervisor_override(
                    task_id,
                    actor=str(payload.get("actor") or payload.get("decided_by") or "supervisor"),
                    payload=override_payload,
                    gate=gate,
                    root=self.root_dir,
                    record=record,
                ).to_dict()
                overrides = [item for item in ensure_list(record.get("supervisor_overrides")) if isinstance(item, dict)]
                overrides.append(override)
                record["supervisor_overrides"] = overrides[-20:]
                record["supervisor_override"] = override
                record["mechanical_gate"] = {**gate.to_dict(), "status": "overridden", "override_id": override["id"]}
                message_parts.append(f"override_id={override['id']}")
            else:
                record["mechanical_gate"] = gate.to_dict()
            record["status"] = target_status  # verified
            record["verify_status"] = "verified"
            record["verified_at"] = timestamp
            record["evidence_status"] = "present"
            update_attempt_record(record, timestamp, status="verified", verified_at=timestamp, evidence=payload.get("evidence"))
            mark_open_change_request(record, status="resolved", timestamp=timestamp)

        elif action == "merge":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            require_task_evidence(record, action)
            record["status"] = target_status
            record["verify_status"] = "verified"
            record["merged_at"] = timestamp
            record["merged_by"] = str(payload.get("actor") or "integrator")
            update_attempt_record(record, timestamp, status="merged", merged_at=timestamp)

        elif action == "reject":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            record["status"] = target_status  # rejected
            record["verify_status"] = "failing"
            reason = str(payload.get("reason", "")).strip()
            if reason:
                record["blocked_reason"] = reason
                message_parts.append(f"reason={reason}")
            update_attempt_record(record, timestamp, status="rejected", rejected_at=timestamp, rejection_reason=reason)

        elif action == "block":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            record["status"] = target_status  # blocked
            record["verify_status"] = optional_str(payload.get("verify_status")) or "blocked"
            reason = str(payload.get("reason", "")).strip()
            if reason:
                record["blocked_reason"] = reason
                message_parts.append(f"reason={reason}")
            update_attempt_record(record, timestamp, status="blocked", blocked_at=timestamp, blocked_reason=reason)

        elif action == "unblock":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            record["status"] = target_status  # ready
            if optional_str(record.get("verify_status")) != "verified":
                record["verify_status"] = "unknown"
            record.pop("blocked_reason", None)

        elif action == "requeue":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            record["status"] = target_status  # ready
            requested_verify = optional_str(payload.get("verify_status"))
            current_verify = optional_str(record.get("verify_status"))
            record["verify_status"] = (
                requested_verify
                if requested_verify not in {None, "verified", "pass"}
                else current_verify
                if current_verify not in {None, "verified", "pass"}
                else "unknown"
            )
            reason = str(payload.get("reason", "")).strip()
            if reason:
                record["requeued_reason"] = reason
                message_parts.append(f"reason={reason}")
            if "evidence" in payload:
                record["evidence"] = append_unique_list(record.get("evidence"), payload.get("evidence"))
                self._append_typed_evidence_refs(record, payload.get("evidence"), timestamp=timestamp, source="task_requeue")
                record["evidence_status"] = "present"
            record.pop("blocked_reason", None)
            record.pop("lease_expires_at", None)
            record["requeued_at"] = timestamp
            update_runtime_metadata(record, payload)
            update_attempt_record(record, timestamp, status="requeued", requeued_at=timestamp, requeued_reason=reason)

        elif action == "supersede":
            record["mutation_authority"] = authority_public_receipt(payload.get("mutation_authority") or {})
            reason = str(payload.get("reason", "")).strip()
            if not reason:
                raise ValueError("reason is required to supersede a task")
            evidence = payload.get("evidence")
            if not has_evidence(evidence):
                raise ValueError("evidence is required to supersede a task")
            record["status"] = target_status  # superseded
            record["verify_status"] = "superseded"
            record["superseded_reason"] = reason
            record["closed_at"] = timestamp
            if optional_str(payload.get("superseded_by")):
                record["superseded_by"] = optional_str(payload.get("superseded_by"))
            record["evidence"] = append_unique_list(record.get("evidence"), evidence)
            self._append_typed_evidence_refs(record, evidence, timestamp=timestamp, source="task_supersede")
            record["evidence_status"] = "present"
            update_attempt_record(
                record,
                timestamp,
                status="superseded",
                closed_at=timestamp,
                superseded_reason=reason,
                evidence=evidence,
            )
            message_parts.append(f"reason={reason}")

        if action != "heartbeat":
            record["updated_at"] = timestamp

        tasks[task_id] = record
        raw["tasks"] = tasks
        self._write_raw_tasks(raw)

        self.append_event(
            kind="task",
            source="supervisor",
            level="info",
            message=" ".join(message_parts),
            task_id=task_id,
        )

        return {"id": task_id, **record}

    def append_event(
        self,
        kind: str,
        source: str,
        message: str,
        level: str = "info",
        *,
        worker_id: str = "",
        task_id: str = "",
        provenance: str = "",
        confidence: str = "",
        fingerprint: str = "",
        dedupe_key: str = "",
    ) -> None:
        """Append an audit event to the canonical append-only state/events.jsonl ledger."""

        self.event_store.max_event_lines = max(1, int(self.MAX_EVENT_LINES))
        self.event_store.append(
            kind=kind,
            source=source,
            message=message,
            level=level,
            worker_id=worker_id,
            task_id=task_id,
            provenance=provenance,
            confidence=confidence,
            fingerprint=fingerprint,
            dedupe_key=dedupe_key,
        )

    def _maybe_rotate_events(self) -> None:
        """Compatibility hook; the canonical event ledger is append-only."""

        self.event_store.max_event_lines = max(1, int(self.MAX_EVENT_LINES))
        self.event_store.maybe_rotate()

    def demo_tasks(
        self,
        lock_map: dict[str, int],
        mailbox_map: dict[str, int],
        brief: dict[str, Any],
    ) -> list[TaskRecord]:
        """Provide brief-aware demo task cards when runtime state is missing."""

        now = now_iso()
        project_label = brief.get("project_name") or path_label(brief.get("project_path")) or "当前项目"
        project_path = brief.get("project_path") or "待填写项目路径"
        objective = brief.get("objective") or "等待你补充业务目标"
        requirements = extract_focus_points(brief.get("requirements") or brief.get("objective"), limit=2)
        queued = brief.get("status") == "queued"

        demo = [
            TaskRecord(
                id="manager-intake",
                title=f"{project_label} 项目接管",
                owner="architect",
                status="review" if queued else "ready",
                verify_status="pass" if queued else "unknown",
                priority="P0",
                goal=f"先阅读 {project_path}，确认目标是：{objective}",
                updated_at=now,
                acceptance=[
                    "识别项目边界和关键模块",
                    "列出第一批 task cards 与 owner proposal",
                ],
                write_scope=["state/brief.json", "state/tasks.json"],
                evidence=["brief captured from manager"],
                evidence_status="present",
                mailbox_count=mailbox_map.get("architect", 0),
                is_locked="architect" in lock_map,
                worker_pid=lock_map.get("architect"),
            ),
            TaskRecord(
                id="execution-track-1",
                title=requirements[0] if requirements else "核心实现链路",
                owner="executor-1",
                status="in_progress" if queued else "draft",
                verify_status="pending" if queued else "unknown",
                priority="P1",
                goal="围绕最核心的交付目标形成第一条实现路径。",
                updated_at=now,
                acceptance=[
                    "完成核心路径实现",
                    "提交最小验证证据",
                ],
                write_scope=["<to-be-assigned>"],
                risk=["需要在正式 task card 后细化写入边界"],
                mailbox_count=mailbox_map.get("executor-1", 0),
                is_locked="executor-1" in lock_map,
                worker_pid=lock_map.get("executor-1"),
            ),
            TaskRecord(
                id="verification-loop",
                title=requirements[1] if len(requirements) > 1 else "回归验证与集成检查",
                owner="verifier",
                status="ready" if queued else "draft",
                verify_status="unknown",
                priority="P1",
                goal="在你看到结果前先确认没有假完成、断链或越界写入。",
                updated_at=now,
                acceptance=[
                    "检查真实链路而不是只看 mock",
                    "把风险回报给 manager",
                ],
                write_scope=["state/mailbox/", "state/events.jsonl"],
                mailbox_count=mailbox_map.get("verifier", 0),
                is_locked="verifier" in lock_map,
                worker_pid=lock_map.get("verifier"),
            ),
        ]
        return demo

    def load_config(self) -> dict[str, Any]:
        """Load config.toml or return an empty dict."""

        if not self.config_path.exists():
            return {}
        with self.config_path.open("rb") as handle:
            return tomllib.load(handle)

    def resolve_orchx_path(self, value: str | None) -> Path:
        """Resolve a path relative to the OrchX project root."""

        raw = str(value or "").strip()
        if not raw:
            return self.root_dir
        path = Path(raw)
        if path.is_absolute():
            return path
        return self.root_dir / path
