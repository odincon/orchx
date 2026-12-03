"""Worker read models and custom worker state for OrchX."""

from __future__ import annotations

import json
from typing import Any

from orchx.state.helpers import (
    coerce_int,
    ensure_list,
    infer_role,
    normalize_evidence_status,
    now_iso,
    optional_str,
)
from orchx.state.models import TaskRecord, WorkerRecord


def effective_worker_status(task: TaskRecord) -> str:
    """Prefer the live task lock over a stale persisted lifecycle state."""

    if task.is_locked and task.worker_pid and task.status not in {"verified", "merged", "superseded"}:
        return "in_progress"
    return task.status


class WorkerStateMixin:
    def build_workers(self, tasks: list[TaskRecord]) -> list[WorkerRecord]:
        """Turn task cards into worker cards for the dashboard, merged with custom and default workers."""

        task_workers = [
            WorkerRecord(
                name=task.owner,
                task_id=task.id,
                status=effective_worker_status(task),
                pid=task.worker_pid,
                updated_at=task.updated_at,
                verify_status=task.verify_status,
                mailbox_count=task.mailbox_count,
                is_locked=task.is_locked,
                is_custom=False,
                role=infer_role(task.owner),
                claim_id=task.claim_id,
                claimed_by=task.claimed_by,
                claimed_at=task.claimed_at,
                lease_expires_at=task.lease_expires_at,
                heartbeat_at=task.heartbeat_at,
                run_id=task.run_id,
                attempt=task.attempt,
                worker_host=task.worker_host,
                worker_endpoint=task.worker_endpoint,
                branch=task.branch,
                head_sha=task.head_sha,
                evidence_status=task.evidence_status,
            )
            for task in tasks
        ]

        known_names = {w.name for w in task_workers}
        task_workers_by_name = {w.name: w for w in task_workers}

        # Merge in manually-added custom workers
        custom = self.load_custom_workers()
        for cw in custom:
            if cw["name"] in task_workers_by_name:
                worker = task_workers_by_name[cw["name"]]
                for key in ("provider_id", "adapter", "model", "local_provider", "provider_role", "command"):
                    value = optional_str(cw.get(key))
                    if value:
                        setattr(worker, key, value)
                continue
            if cw["name"] not in known_names:
                task_workers.append(
                    WorkerRecord(
                        name=cw["name"],
                        task_id=cw.get("task_id", "—"),
                        status=cw.get("status", "idle"),
                        pid=coerce_int(cw.get("pid")),
                        updated_at=cw.get("added_at"),
                        verify_status=cw.get("verify_status", "unknown"),
                        mailbox_count=0,
                        is_locked=False,
                        is_custom=True,
                        role=str(cw.get("role", "executor")),
                        claim_id=optional_str(cw.get("claim_id")),
                        claimed_by=optional_str(cw.get("claimed_by")),
                        claimed_at=optional_str(cw.get("claimed_at")),
                        lease_expires_at=optional_str(cw.get("lease_expires_at")),
                        heartbeat_at=optional_str(cw.get("heartbeat_at")),
                        run_id=optional_str(cw.get("run_id")),
                        attempt=coerce_int(cw.get("attempt")),
                        worker_host=optional_str(cw.get("worker_host")),
                        worker_endpoint=optional_str(cw.get("worker_endpoint")),
                        branch=optional_str(cw.get("branch")),
                        head_sha=optional_str(cw.get("head_sha")),
                        evidence_status=normalize_evidence_status(cw.get("evidence_status"), cw.get("evidence")),
                        agent_kind=optional_str(cw.get("agent_kind")),
                        domain=optional_str(cw.get("domain")),
                        capabilities=ensure_list(cw.get("capabilities")),
                        workspace_scope=ensure_list(cw.get("workspace_scope")),
                        provider_id=optional_str(cw.get("provider_id")),
                        adapter=optional_str(cw.get("adapter")),
                        model=optional_str(cw.get("model")),
                        local_provider=optional_str(cw.get("local_provider")),
                        provider_role=optional_str(cw.get("provider_role")),
                        command=optional_str(cw.get("command")),
                    )
                )
                known_names.add(cw["name"])

        # Fill default worker slots from config so the dashboard is never empty
        default_count = max(int(self.config.get("team", {}).get("default_workers", 0)), 0)
        default_roles = [
            ("architect", "architect"),
            *((f"executor-{i}", "executor") for i in range(1, max(default_count, 1))),
            ("verifier", "verifier"),
        ]
        for slot_name, slot_role in default_roles:
            if slot_name not in known_names:
                task_workers.append(
                    WorkerRecord(
                        name=slot_name,
                        task_id="—",
                        status="idle",
                        pid=None,
                        updated_at=None,
                        verify_status="unknown",
                        mailbox_count=0,
                        is_locked=False,
                        is_custom=False,
                        role=slot_role,
                    )
                )
                known_names.add(slot_name)

        return task_workers

    def load_custom_workers(self) -> list[dict[str, Any]]:
        """Load the manually-managed worker list from state/workers.json."""

        if not self.workers_path.exists():
            return []
        try:
            with self.workers_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, list) else []
        except (OSError, json.JSONDecodeError):
            return []

    def _save_custom_workers(self, workers: list[dict[str, Any]]) -> None:
        """Persist the custom worker list."""

        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.workers_path.write_text(
            json.dumps(workers, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def add_worker(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Add a custom worker entry. Returns the new worker dict."""

        name = str(payload.get("name", "")).strip()
        if not name:
            raise ValueError("Worker name is required")

        workers = self.load_custom_workers()
        # Prevent duplicates
        if any(w["name"] == name for w in workers):
            raise ValueError(f"Worker '{name}' already exists")

        role = str(payload.get("role", "executor")).strip()
        entry: dict[str, Any] = {
            "name": name,
            "role": role,
            "task_id": str(payload.get("task_id", "--")),
            "status": "idle",
            "verify_status": "unknown",
            "pid": None,
            "added_at": now_iso(),
        }
        for key in (
            "agent_kind",
            "domain",
            "lease_expires_at",
            "heartbeat_at",
            "context_refs",
            "capabilities",
            "workspace_scope",
        ):
            if key in payload:
                entry[key] = payload[key]
        workers.append(entry)
        self._save_custom_workers(workers)

        self.append_event(
            kind="worker",
            source="manager",
            level="info",
            message=f"Added worker: {name} (role={role})",
        )
        return entry

    def remove_worker(self, name: str) -> bool:
        """Remove a custom worker by name. Returns True if found and removed."""

        workers = self.load_custom_workers()
        before = len(workers)
        workers = [w for w in workers if w["name"] != name]
        if len(workers) == before:
            return False

        self._save_custom_workers(workers)
        self.append_event(
            kind="worker",
            source="manager",
            level="info",
            message=f"Removed worker: {name}",
        )
        return True

    def heartbeat_worker(self, name: str, *, status: str = "", task_id: str = "") -> dict[str, Any]:
        """Refresh a manually-managed long-lived worker/agent lease."""

        workers = self.load_custom_workers()
        for worker in workers:
            if worker.get("name") != name:
                continue
            timestamp = now_iso()
            worker["heartbeat_at"] = timestamp
            worker["updated_at"] = timestamp
            if status:
                worker["status"] = status
            if task_id:
                worker["task_id"] = task_id
            self._save_custom_workers(workers)
            self.append_event(
                kind="worker",
                source=name,
                level="info",
                message=f"Heartbeat worker: {name}",
            )
            return dict(worker)
        raise ValueError(f"Worker '{name}' not found")
