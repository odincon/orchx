"""Supervisor governance, interventions, and agent-request state mixins."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from orchx.state.helpers import (
    append_unique_list,
    ensure_list,
    file_mtime_iso,
    find_scope_request_index,
    first_scope_conflict,
    infer_owner,
    normalize_write_scope,
    now_compact,
    now_iso,
    safe_event_name,
)


class GovernanceStateMixin:
    def record_independent_audit(
        self,
        task_id: str,
        *,
        report_path: Path,
        auditor: str,
        force: bool = False,
        _locked: bool = False,
    ) -> dict[str, Any]:
        """Record one third-party auditor report without changing task status."""

        if not _locked:
            with self._tasks_lock():
                return self.record_independent_audit(
                    task_id,
                    report_path=report_path,
                    auditor=auditor,
                    force=force,
                    _locked=True,
                )

        raw = self._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("tasks.json uses an unsupported shape (expected dict)")
        if task_id not in tasks:
            raise ValueError(f"Task '{task_id}' not found")

        record = dict(tasks[task_id])
        existing = record.get("independent_audit")
        if isinstance(existing, dict) and existing.get("status") == "reported" and not force:
            raise ValueError("independent auditor report already exists; use --force to replace it")

        source = report_path.resolve()
        content = source.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        audits_dir = self.state_dir / "audits"
        audits_dir.mkdir(parents=True, exist_ok=True)
        suffix = source.suffix or ".txt"
        destination = audits_dir / f"{safe_event_name(task_id)}-independent-{now_compact()}{suffix}"
        destination.write_bytes(content)

        audit_record = {
            "status": "reported",
            "auditor": str(auditor or "independent-auditor"),
            "report_path": str(destination),
            "source_path": str(source),
            "sha256": digest,
            "recorded_at": now_iso(),
            "advisory_only": True,
            "can_mutate_status": False,
        }
        record["independent_audit"] = audit_record
        tasks[task_id] = record
        raw["tasks"] = tasks
        self._write_raw_tasks(raw)
        self.append_event(
            kind="audit",
            source="auditor",
            level="info",
            message=f"task {task_id}: independent auditor report recorded advisory_only=true",
            task_id=task_id,
        )
        return {"id": task_id, **record}

    def record_supervisor_decision(
        self,
        task_id: str,
        *,
        decision: str,
        rationale: str,
        auditor_report: Path | None = None,
        _locked: bool = False,
    ) -> dict[str, Any]:
        """Record a supervisor decision without bypassing task state transitions."""

        if not _locked:
            with self._tasks_lock():
                return self.record_supervisor_decision(
                    task_id,
                    decision=decision,
                    rationale=rationale,
                    auditor_report=auditor_report,
                    _locked=True,
                )

        raw = self._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise ValueError("tasks.json uses an unsupported shape (expected dict)")
        if task_id not in tasks:
            raise ValueError(f"Task '{task_id}' not found")

        rationale = str(rationale or "").strip()
        if not rationale:
            raise ValueError("rationale is required")

        record = dict(tasks[task_id])
        decision_record = {
            "decision": str(decision),
            "rationale": rationale,
            "recorded_at": now_iso(),
            "auditor_report": str(auditor_report.resolve()) if auditor_report else "",
            "status_after_decision": str(record.get("status") or ""),
            "verify_status_after_decision": str(record.get("verify_status") or ""),
            "note": "This records supervisor judgment only; approve/reject status changes must use task actions.",
        }
        history = record.get("supervisor_decisions")
        if not isinstance(history, list):
            history = []
        history.append(decision_record)
        record["supervisor_decisions"] = history
        record["supervisor_decision"] = decision_record
        record["updated_at"] = now_iso()
        tasks[task_id] = record
        raw["tasks"] = tasks
        self._write_raw_tasks(raw)
        self.append_event(
            kind="decision",
            source="supervisor",
            level="info",
            message=f"task {task_id}: supervisor decision={decision}",
            task_id=task_id,
        )
        return {"id": task_id, **record}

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
        """Record a worker request to expand write_scope without granting it."""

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
        """Attach a structured failure packet without mutating task status.

        Failure packets are retry/review context. They are not an approval,
        rejection, or scope expansion by themselves.
        """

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
            task_id=task_id,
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
        request["status"] = "approved" if decision == "approve" else "rejected"
        request["decision"] = decision
        request["rationale"] = rationale
        request["decided_by"] = str(decided_by or "supervisor")
        request["decided_at"] = timestamp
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

    def set_active_sprint(self, sprint: int) -> int:
        """Write ``sprint`` into tasks.json so ``detect_active_sprint`` picks it up."""

        if not isinstance(sprint, int) or sprint < 1:
            raise ValueError(f"Invalid sprint: {sprint!r}")
        with self._tasks_lock():
            data = self._read_raw_tasks()
            data["sprint"] = sprint
            self._write_raw_tasks(data)
        self.append_event(
            kind="sprint",
            source="supervisor",
            level="info",
            message=f"Active sprint set to {sprint}.",
        )
        return sprint

    def read_worker_mailbox(self, name: str, limit: int = 20) -> list[dict[str, Any]]:
        """Return the ``fix-*.md`` entries for a task/worker mailbox."""

        if not name or "/" in name or ".." in name:
            raise ValueError("Invalid mailbox name")
        mailbox_dir = self.state_dir / "mailbox" / name
        if not mailbox_dir.exists() or not mailbox_dir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        paths = sorted(mailbox_dir.glob("fix-*.md"), reverse=True)[: max(1, int(limit))]
        for path in paths:
            try:
                body = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                body = ""
            entries.append(
                {
                    "name": path.name,
                    "updated_at": file_mtime_iso(path),
                    "body": body,
                }
            )
        return entries

    def record_intervention(
        self,
        *,
        task_id: str,
        message: str,
        actor: str = "supervisor",
        target: str = "",
        kind: str = "supervisor_message",
        response_required: bool = False,
        question: str = "",
        reason: str = "",
        options: list[str] | None = None,
        risk: str = "low",
        worker_id: str = "",
        supervisor_decision: str = "",
        resume_instruction: str = "",
    ) -> dict[str, Any]:
        """Record a live supervisor message for a running or future agent.

        Interventions are advisory input to the worker. They never approve
        write-scope expansion, task verification, or status changes by
        themselves.
        """

        normalized_task = safe_event_name(task_id)
        if not normalized_task:
            raise ValueError("task_id is required")
        body = str(message or "").strip()
        if not body:
            raise ValueError("message is required")

        task = self.get_task(task_id)
        resolved_target = str(target or (task or {}).get("owner") or infer_owner(task_id)).strip()
        intervention_id = f"iv-{now_compact()}-{safe_event_name(actor or 'supervisor')}"
        payload = {
            "id": intervention_id,
            "task_id": str(task_id),
            "worker_id": str(worker_id or resolved_target),
            "target": resolved_target,
            "kind": str(kind or "supervisor_message"),
            "actor": str(actor or "supervisor"),
            "message": body,
            "question": str(question or body),
            "reason": str(reason or ""),
            "options": [str(item) for item in (options or []) if str(item).strip()],
            "risk": str(risk or "low"),
            "status": "open",
            "response_required": bool(response_required),
            "delivery_status": "pending",
            "provider_ack_status": "pending" if response_required else "not_required",
            "delivery_channel": "",
            "delivered_at": None,
            "acknowledged_at": None,
            "supervisor_decision": str(supervisor_decision or ""),
            "resume_instruction": str(resume_instruction or ""),
            "created_at": now_iso(),
            "resolved_at": None,
            "resolved_by": None,
            "resolution": "",
            "advisory_only": True,
            "can_mutate_task_status": False,
        }
        directory = self.interventions_dir / normalized_task
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{intervention_id}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.append_event(
            kind="intervention",
            source=payload["actor"],
            level="notice" if response_required else "info",
            message=f"task {task_id}: intervention {intervention_id} target={resolved_target}",
            task_id=task_id,
        )
        return {**payload, "path": str(path)}

    def mark_intervention_delivery(
        self,
        task_id: str,
        intervention_id: str,
        *,
        provider: str,
        channel: str,
        status: str = "delivered",
        error: str = "",
    ) -> dict[str, Any]:
        path = self.interventions_dir / safe_event_name(task_id) / f"{safe_event_name(intervention_id)}.json"
        payload = self._load_intervention(path, intervention_id)
        attempts = payload.get("delivery_attempts") if isinstance(payload.get("delivery_attempts"), list) else []
        attempts.append(
            {
                "provider": str(provider or ""),
                "channel": str(channel or ""),
                "status": str(status or "failed"),
                "at": now_iso(),
                "error": str(error or ""),
            }
        )
        payload["delivery_attempts"] = attempts
        payload["delivery_status"] = str(status or "failed")
        payload["delivery_channel"] = str(channel or "")
        if status == "delivered":
            payload["delivered_at"] = now_iso()
        if error:
            payload["delivery_error"] = str(error)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.append_event(
            kind="intervention",
            source="intervention-delivery",
            level="info" if status == "delivered" else "warning",
            message=f"task {task_id}: intervention {intervention_id} delivery={status} channel={channel}",
            task_id=task_id,
        )
        return {**payload, "path": str(path)}

    def acknowledge_intervention(
        self,
        task_id: str,
        intervention_id: str,
        *,
        actor: str = "worker-provider",
        response_ref: str = "",
    ) -> dict[str, Any]:
        path = self.interventions_dir / safe_event_name(task_id) / f"{safe_event_name(intervention_id)}.json"
        payload = self._load_intervention(path, intervention_id)
        if str(payload.get("delivery_status") or "") != "delivered":
            raise ValueError(f"intervention was not delivered: {intervention_id}")
        payload["provider_ack_status"] = "acknowledged"
        payload["acknowledged_at"] = now_iso()
        payload["acknowledged_by"] = str(actor or "worker-provider")
        payload["response_ref"] = str(response_ref or "")
        payload["status"] = "acknowledged"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.append_event(
            kind="intervention",
            source=payload["acknowledged_by"],
            level="info",
            message=f"task {task_id}: intervention {intervention_id} acknowledged",
            task_id=task_id,
        )
        return {**payload, "path": str(path)}

    def _load_intervention(self, path: Path, intervention_id: str) -> dict[str, Any]:
        if not path.exists():
            raise ValueError(f"intervention not found: {intervention_id}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"intervention is invalid JSON: {intervention_id}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"intervention is invalid: {intervention_id}")
        return payload

    def list_interventions(
        self,
        *,
        task_id: str = "",
        target: str = "",
        status: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List recorded interventions, newest first."""

        if not self.interventions_dir.exists():
            return []
        if task_id:
            task_dir = self.interventions_dir / safe_event_name(task_id)
            paths = sorted(task_dir.glob("iv-*.json"), reverse=True) if task_dir.exists() else []
        else:
            paths = sorted(self.interventions_dir.glob("*/iv-*.json"), reverse=True)

        out: list[dict[str, Any]] = []
        for path in paths:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if target and str(payload.get("target") or "") != target:
                continue
            if status and str(payload.get("status") or "") != status:
                continue
            out.append({**payload, "path": str(path)})
            if len(out) >= max(1, int(limit)):
                break
        return out

    def resolve_intervention(
        self,
        task_id: str,
        intervention_id: str,
        *,
        actor: str = "supervisor",
        resolution: str = "",
    ) -> dict[str, Any]:
        """Mark one intervention as resolved."""

        path = self.interventions_dir / safe_event_name(task_id) / f"{safe_event_name(intervention_id)}.json"
        payload = self._load_intervention(path, intervention_id)
        payload["status"] = "resolved"
        payload["resolved_at"] = now_iso()
        payload["resolved_by"] = str(actor or "supervisor")
        payload["resolution"] = str(resolution or "")
        payload["supervisor_decision"] = str(resolution or payload.get("supervisor_decision") or "")
        payload["resume_instruction"] = str(resolution or payload.get("resume_instruction") or "")
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.append_event(
            kind="intervention",
            source=payload["resolved_by"],
            level="info",
            message=f"task {task_id}: intervention {intervention_id} resolved",
            task_id=task_id,
        )
        return {**payload, "path": str(path)}

    def record_agent_request(
        self,
        *,
        task_id: str,
        worker_id: str = "",
        request_type: str,
        target_module: str = "",
        summary: str,
        reason: str = "",
        requested_contract: Any = None,
        affected_interfaces: list[str] | None = None,
        risk: str = "medium",
        status: str = "open",
        source_fingerprint: str = "",
        source: str = "worker",
    ) -> dict[str, Any]:
        """Record one structured worker hand-raise request."""

        return self.agent_request_store.record(
            task_id=task_id,
            worker_id=worker_id,
            request_type=request_type,
            target_module=target_module,
            summary=summary,
            reason=reason,
            requested_contract=requested_contract,
            affected_interfaces=affected_interfaces,
            risk=risk,
            status=status,
            source_fingerprint=source_fingerprint,
            source=source,
        )

    def list_agent_requests(
        self,
        *,
        task_id: str = "",
        status: str = "open",
        request_type: str = "",
        limit: int = 50,
        include_scope_expansions: bool = True,
    ) -> list[dict[str, Any]]:
        """List persisted agent requests plus optional scope-expansion read models."""

        return self.agent_request_store.list(
            task_id=task_id,
            status=status,
            request_type=request_type,
            limit=limit,
            include_scope_expansions=include_scope_expansions,
        )

    def get_agent_request(self, request_id: str) -> dict[str, Any]:
        """Return one agent request by id."""

        return self.agent_request_store.get(request_id)

    def route_agent_request(self, request_id: str, *, owner: str, actor: str = "supervisor") -> dict[str, Any]:
        """Route an open request to an owner task or module lane."""

        return self.agent_request_store.route(request_id, owner=owner, actor=actor)

    def answer_agent_request(self, request_id: str, *, contract: str, actor: str = "provider") -> dict[str, Any]:
        """Record a provider response/export contract for a request."""

        return self.agent_request_store.answer(request_id, contract=contract, actor=actor)

    def decide_agent_request(
        self,
        request_id: str,
        *,
        decision: str,
        reason: str,
        actor: str = "supervisor",
    ) -> dict[str, Any]:
        """Accept or reject an answered/open request without mutating task state."""

        return self.agent_request_store.decide(request_id, decision=decision, reason=reason, actor=actor)

    def resolve_agent_request(self, request_id: str, *, resolution: str = "", actor: str = "supervisor") -> dict[str, Any]:
        """Mark a request resolved after the consumer/provider handshake is complete."""

        return self.agent_request_store.resolve(request_id, resolution=resolution, actor=actor)

    def update_agent_request(
        self,
        request_id: str,
        *,
        status: str,
        updates: dict[str, Any],
        action: str,
    ) -> dict[str, Any]:
        """Update one persisted request."""

        return self.agent_request_store.update(request_id, status=status, updates=updates, action=action)

    def find_agent_request_by_fingerprint(self, fingerprint: str) -> dict[str, Any] | None:
        """Return an existing request with the same source fingerprint."""

        return self.agent_request_store.find_by_fingerprint(fingerprint)

    def ingest_agent_request_markers_from_logs(self, *, max_lines_per_log: int = 400) -> list[dict[str, Any]]:
        """Ingest ORCHX_REQUEST JSON markers from worker logs.

        This keeps monitor refreshes and worker drawers able to surface
        structured hand-raise requests even when the launcher did not process
        them in real time.
        """

        return self.agent_request_store.ingest_markers_from_logs(max_lines_per_log=max_lines_per_log)

    def append_agent_request_event(self, request: dict[str, Any], *, action: str) -> None:
        """Append agent-request specific and global monitor events."""

        self.agent_request_store.append_request_event(request, action=action)

    def scope_expansion_agent_requests(
        self,
        *,
        task_id: str = "",
        status: str = "",
        request_type: str = "",
    ) -> list[dict[str, Any]]:
        """Expose legacy scope expansion requests through the agent-request read model."""

        return self.agent_request_store.scope_expansion_read_models(
            task_id=task_id,
            status=status,
            request_type=request_type,
        )

    def tail_log(self, name: str, lines: int = 200) -> dict[str, Any]:
        """Return the tail of a log file in :attr:`log_dir`."""

        if not name or "/" in name or ".." in name or "\\" in name:
            raise ValueError("Invalid log name")
        path = self.log_dir / name
        if not path.exists() or not path.is_file():
            raise ValueError(f"Log '{name}' not found")
        all_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        requested = max(1, min(int(lines), 5000))
        return {
            "name": name,
            "updated_at": file_mtime_iso(path),
            "total_lines": len(all_lines),
            "tail": all_lines[-requested:],
        }
