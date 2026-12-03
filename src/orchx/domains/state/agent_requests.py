"""Agent request / contract-handshake persistence.

This module owns the structured "hand raise" read/write model.  It stays
project-neutral and receives task/event access through callbacks so the broader
``StateRepository`` does not have to keep this logic inline.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable


AGENT_REQUEST_TYPES = {
    "import_request",
    "export_request",
    "contract_change_request",
    "scope_expansion_request",
    "dependency_blocked",
    "ambiguity_request",
    "integration_conflict",
}
AGENT_REQUEST_OPEN_STATUSES = {"open", "routed"}
AGENT_REQUEST_PENDING_REVIEW_STATUSES = {"answered"}
AGENT_REQUEST_TERMINAL_STATUSES = {"accepted", "rejected", "superseded", "resolved"}
ORCHX_REQUEST_RE = re.compile(r"^\s*ORCHX_REQUEST\s+({.*})\s*$")


class AgentRequestStore:
    """Persist and query structured agent hand-raise requests."""

    def __init__(
        self,
        *,
        state_dir: Path,
        agent_requests_dir: Path,
        agent_request_events_path: Path,
        log_dir: Path,
        task_map: Callable[[], dict[str, dict[str, Any]]],
        append_event: Callable[..., None],
    ) -> None:
        self.state_dir = state_dir
        self.agent_requests_dir = agent_requests_dir
        self.agent_request_events_path = agent_request_events_path
        self.log_dir = log_dir
        self.task_map = task_map
        self.append_event = append_event

    def record(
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
        normalized_type = str(request_type or "").strip()
        if normalized_type not in AGENT_REQUEST_TYPES:
            raise ValueError(f"request_type must be one of: {', '.join(sorted(AGENT_REQUEST_TYPES))}")
        normalized_task = str(task_id or "").strip()
        if not normalized_task:
            raise ValueError("task_id is required")
        summary_text = str(summary or "").strip()
        if not summary_text:
            raise ValueError("summary is required")
        normalized_status = str(status or "open").strip()
        valid_statuses = AGENT_REQUEST_OPEN_STATUSES | AGENT_REQUEST_PENDING_REVIEW_STATUSES | AGENT_REQUEST_TERMINAL_STATUSES
        if normalized_status not in valid_statuses:
            raise ValueError("status is invalid")

        self.agent_requests_dir.mkdir(parents=True, exist_ok=True)
        fingerprint = source_fingerprint or agent_request_fingerprint(
            {
                "task_id": normalized_task,
                "worker_id": worker_id,
                "request_type": normalized_type,
                "target_module": target_module,
                "summary": summary_text,
                "reason": reason,
                "requested_contract": requested_contract,
                "affected_interfaces": affected_interfaces or [],
            }
        )
        existing = self.find_by_fingerprint(fingerprint)
        if existing is not None:
            return existing

        request_id = f"ar-{now_compact()}-{safe_event_name(normalized_type)}-{fingerprint[:8]}"
        timestamp = now_iso()
        payload = {
            "id": request_id,
            "request_id": request_id,
            "task_id": normalized_task,
            "worker_id": str(worker_id or infer_owner(normalized_task)),
            "request_type": normalized_type,
            "target_module": str(target_module or ""),
            "summary": summary_text,
            "reason": str(reason or ""),
            "requested_contract": requested_contract if requested_contract is not None else {},
            "affected_interfaces": [str(item) for item in (affected_interfaces or []) if str(item).strip()],
            "risk": str(risk or "medium"),
            "status": normalized_status,
            "owner_response": "",
            "owner": "",
            "supervisor_decision": "",
            "created_at": timestamp,
            "updated_at": timestamp,
            "resolved_at": None,
            "source": str(source or "worker"),
            "source_fingerprint": fingerprint,
            "advisory_only": True,
            "can_mutate_task_status": False,
            "can_expand_write_scope": False,
        }
        path = self.agent_requests_dir / f"{request_id}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.append_request_event(payload, action="created")
        return {**payload, "path": str(path)}

    def list(
        self,
        *,
        task_id: str = "",
        status: str = "open",
        request_type: str = "",
        limit: int = 50,
        include_scope_expansions: bool = True,
    ) -> list[dict[str, Any]]:
        paths = sorted(self.agent_requests_dir.glob("ar-*.json"), reverse=True) if self.agent_requests_dir.exists() else []
        out: list[dict[str, Any]] = []
        for path in paths:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(payload, dict):
                continue
            if task_id and str(payload.get("task_id") or "") != task_id:
                continue
            if status and str(payload.get("status") or "") != status:
                continue
            if request_type and str(payload.get("request_type") or "") != request_type:
                continue
            out.append({**payload, "path": str(path)})

        if include_scope_expansions:
            out.extend(self.scope_expansion_read_models(task_id=task_id, status=status, request_type=request_type))

        out.sort(key=lambda item: str(item.get("updated_at") or item.get("created_at") or ""), reverse=True)
        return out[: max(1, int(limit))]

    def get(self, request_id: str) -> dict[str, Any]:
        wanted = str(request_id or "").strip()
        if not wanted:
            raise ValueError("request_id is required")
        for item in self.list(status="", limit=10_000, include_scope_expansions=False):
            if str(item.get("id") or item.get("request_id") or "") == wanted:
                return item
        raise ValueError(f"agent request not found: {wanted}")

    def route(self, request_id: str, *, owner: str, actor: str = "supervisor") -> dict[str, Any]:
        owner_text = str(owner or "").strip()
        if not owner_text:
            raise ValueError("owner is required")
        return self.update(
            request_id,
            status="routed",
            updates={"owner": owner_text, "routed_by": str(actor or "supervisor"), "routed_at": now_iso()},
            action="routed",
        )

    def answer(self, request_id: str, *, contract: str, actor: str = "provider") -> dict[str, Any]:
        contract_text = str(contract or "").strip()
        if not contract_text:
            raise ValueError("contract is required")
        return self.update(
            request_id,
            status="answered",
            updates={"owner_response": contract_text, "answered_by": str(actor or "provider"), "answered_at": now_iso()},
            action="answered",
        )

    def decide(self, request_id: str, *, decision: str, reason: str, actor: str = "supervisor") -> dict[str, Any]:
        normalized = str(decision or "").strip()
        if normalized not in {"accept", "reject"}:
            raise ValueError("decision must be accept or reject")
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ValueError("reason is required")
        status = "accepted" if normalized == "accept" else "rejected"
        return self.update(
            request_id,
            status=status,
            updates={
                "supervisor_decision": {
                    "decision": normalized,
                    "reason": reason_text,
                    "decided_by": str(actor or "supervisor"),
                    "decided_at": now_iso(),
                },
            },
            action=status,
        )

    def resolve(self, request_id: str, *, resolution: str = "", actor: str = "supervisor") -> dict[str, Any]:
        return self.update(
            request_id,
            status="resolved",
            updates={"resolved_by": str(actor or "supervisor"), "resolution": str(resolution or ""), "resolved_at": now_iso()},
            action="resolved",
        )

    def update(self, request_id: str, *, status: str, updates: dict[str, Any], action: str) -> dict[str, Any]:
        current = self.get(request_id)
        path = Path(str(current.get("path") or ""))
        if not path.exists():
            raise ValueError(f"agent request cannot be updated through this path: {request_id}")
        payload = dict(current)
        payload.pop("path", None)
        payload["status"] = status
        payload["updated_at"] = now_iso()
        payload.update(updates)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.append_request_event(payload, action=action)
        return {**payload, "path": str(path)}

    def find_by_fingerprint(self, fingerprint: str) -> dict[str, Any] | None:
        wanted = str(fingerprint or "").strip()
        if not wanted or not self.agent_requests_dir.exists():
            return None
        for path in self.agent_requests_dir.glob("ar-*.json"):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict) and str(payload.get("source_fingerprint") or "") == wanted:
                return {**payload, "path": str(path)}
        return None

    def ingest_markers_from_logs(self, *, max_lines_per_log: int = 400) -> list[dict[str, Any]]:
        if not self.log_dir.exists():
            return []
        tasks = self.task_map()
        by_owner = {str(task.get("owner") or ""): task_id for task_id, task in tasks.items()}
        created: list[dict[str, Any]] = []
        for path in sorted(self.log_dir.glob("worker-*.log")):
            worker_id = path.stem
            task_id = by_owner.get(worker_id)
            if not task_id and worker_id.startswith("worker-"):
                task_id = worker_id[len("worker-"):]
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            start_line = max(1, len(lines) - max(1, int(max_lines_per_log)) + 1)
            in_fenced_block = False
            for prior_line in lines[: start_line - 1]:
                if prior_line.lstrip().startswith("```"):
                    in_fenced_block = not in_fenced_block
            for offset, line in enumerate(lines[start_line - 1 :], start=start_line):
                if line.lstrip().startswith("```"):
                    in_fenced_block = not in_fenced_block
                    continue
                if in_fenced_block:
                    continue
                match = ORCHX_REQUEST_RE.search(line)
                if not match:
                    continue
                try:
                    payload = json.loads(match.group(1))
                except json.JSONDecodeError:
                    continue
                if not isinstance(payload, dict):
                    continue
                marker_task = str(payload.get("task_id") or task_id or "").strip()
                if not marker_task:
                    continue
                fingerprint = agent_request_fingerprint({"source_path": str(path), "line_no": offset, "payload": payload})
                try:
                    created.append(
                        self.record(
                            task_id=marker_task,
                            worker_id=str(payload.get("worker_id") or worker_id),
                            request_type=str(payload.get("request_type") or ""),
                            target_module=str(payload.get("target_module") or ""),
                            summary=str(payload.get("summary") or ""),
                            reason=str(payload.get("reason") or ""),
                            requested_contract=payload.get("requested_contract") or {},
                            affected_interfaces=[str(item) for item in ensure_list(payload.get("affected_interfaces"))],
                            risk=str(payload.get("risk") or "medium"),
                            source_fingerprint=fingerprint,
                            source=f"log:{path.name}:{offset}",
                        )
                    )
                except ValueError:
                    continue
        return created

    def append_request_event(self, request: dict[str, Any], *, action: str) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        event = {
            "timestamp": now_iso(),
            "action": action,
            "request_id": str(request.get("id") or request.get("request_id") or ""),
            "task_id": str(request.get("task_id") or ""),
            "worker_id": str(request.get("worker_id") or ""),
            "request_type": str(request.get("request_type") or ""),
            "status": str(request.get("status") or ""),
            "summary": str(request.get("summary") or ""),
        }
        with self.agent_request_events_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        self.append_event(
            kind="agent_request",
            source=event["worker_id"] or "agent",
            level="notice" if event["status"] in AGENT_REQUEST_OPEN_STATUSES else "info",
            message=(
                f"{event['request_type']} {event['request_id']} "
                f"task={event['task_id']} status={event['status']}: {event['summary']}"
            ),
            worker_id=event["worker_id"],
            task_id=event["task_id"],
            provenance="worker" if action == "created" else "supervisor",
            confidence="high",
            dedupe_key=f"agent_request:{event['request_id']}:{action}",
        )

    def scope_expansion_read_models(
        self,
        *,
        task_id: str = "",
        status: str = "",
        request_type: str = "",
        tasks: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if request_type and request_type != "scope_expansion_request":
            return []
        out: list[dict[str, Any]] = []
        for current_task_id, task in (tasks if tasks is not None else self.task_map()).items():
            if task_id and current_task_id != task_id:
                continue
            for item in ensure_list(task.get("scope_expansion_requests")):
                if not isinstance(item, dict):
                    continue
                mapped_status = scope_agent_request_status(str(item.get("status") or "pending"))
                if status and mapped_status != status:
                    continue
                request_id = f"agent-{current_task_id}-{item.get('id', '')}"
                out.append(
                    {
                        "id": request_id,
                        "request_id": request_id,
                        "legacy_scope_request_id": str(item.get("id") or ""),
                        "task_id": current_task_id,
                        "worker_id": str(item.get("requested_by") or task.get("owner") or infer_owner(current_task_id)),
                        "request_type": "scope_expansion_request",
                        "target_module": "",
                        "summary": "Request write_scope expansion",
                        "reason": str(item.get("reason") or ""),
                        "requested_contract": {
                            "paths": ensure_list(item.get("paths")),
                            "details": item.get("details") if isinstance(item.get("details"), dict) else {},
                        },
                        "affected_interfaces": ensure_list(item.get("paths")),
                        "risk": "high",
                        "status": mapped_status,
                        "owner_response": "",
                        "owner": "supervisor",
                        "supervisor_decision": item.get("decision") or "",
                        "created_at": str(item.get("requested_at") or ""),
                        "updated_at": str(item.get("decided_at") or item.get("requested_at") or ""),
                        "resolved_at": str(item.get("decided_at") or "") or None,
                        "legacy_source": "scope_expansion_request",
                        "advisory_only": True,
                        "can_mutate_task_status": False,
                        "can_expand_write_scope": False,
                    }
                )
        return out


def agent_request_fingerprint(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def scope_agent_request_status(status: str) -> str:
    value = str(status or "").strip()
    if value == "pending":
        return "open"
    if value == "approved":
        return "accepted"
    if value == "rejected":
        return "rejected"
    return value or "open"


def ensure_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def infer_owner(task_id: str) -> str:
    return f"worker-{task_id}"


def safe_event_name(value: str) -> str:
    out = []
    for char in str(value or ""):
        if char.isalnum() or char in {"-", "_", "."}:
            out.append(char)
        else:
            out.append("-")
    text = "".join(out).strip(".-_")
    return text or "event"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def now_compact() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
