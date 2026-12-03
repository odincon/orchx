"""Lightweight HTTP and SSE server for the OrchX dashboard."""

from __future__ import annotations

import argparse
import hmac
import json
import mimetypes
import os
import re
import shlex
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from orchx.monitoring.actions import normalize_task_action, resolve_intervention_by_id
from orchx.monitoring.auth import is_loopback_host, monitor_auth_required, request_token
from orchx.monitoring.projects import ProjectContext, build_project_contexts
from orchx.monitoring.sse import (
    serve_board_stream as stream_board_snapshots,
    serve_snapshot_stream,
    serve_worker_stream as stream_worker_events,
)
from orchx.shared.common import config_get, safe_name
from orchx.shared.redaction import mask_sensitive_value, normalize_sensitive_patterns
from orchx.planning.architect import draft_architect_proposal, write_proposal
from orchx.planning.mission_registration import apply_mission_registration, preview_mission_registration
from orchx.supervision.autopilot.control import load_latest_state, pid_is_running
from orchx.supervision.autopilot.options import run_id_from_now
from orchx.supervision.supervisor_agent import (
    build_supervisor_checkpoint,
    create_source_backup,
    load_latest_supervisor_state,
    request_supervisor_stop,
    select_task_ids,
    supervisor_status,
)
from orchx.monitoring.project_launchpad import (
    apply_inspection_to_proposal,
    create_goal_file,
    create_managed_project,
    inspect_workspace,
    list_local_directory,
)
from orchx.monitoring.provider_settings import apply_provider_settings
from orchx.monitoring.launch_preferences import load_launch_preferences, save_launch_preferences
from orchx.state import StateRepository
from orchx.policy.authority import supervisor_authority_context
from orchx.supervision.process_registry import ProcessRegistry
from orchx.monitoring.view_models import build_board_snapshot, build_provider_catalog, build_worker_audit_snapshot
from orchx.execution.worker_stream import build_worker_timeline
from orchx.execution.worker_provider import materialize_provider
from orchx.supervision.landing_audit import build_landing_audit, summarize_landing_audit
from orchx.supervision.global_review import build_global_review_summary


SAFE_AUTOPILOT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
SAFE_STOP_ON = {"critical", "failure", "none"}
SAFE_GIT_CADENCE = {"off", "per-task", "timed"}
SAFE_COMPLETION_POLICY = {"stop", "residual-tasks", "continue-project"}
SPRINT_TASK_PREFIX = re.compile(r"^(.+?-s\d+)(?:-|$)")


def include_hidden_thinking(parsed: Any, config: dict[str, Any]) -> bool:
    """Return true only when the monitor request explicitly asks for raw trace preview."""

    qs = parse_qs(parsed.query or "")
    values = (qs.get("include_hidden_thinking") or qs.get("include_hidden") or [""])[0]
    requested = str(values).strip().lower() in {"1", "true", "yes", "on", "raw"}
    allowed = str(config_get(config, "trace.allow_hidden_payload_preview", False)).strip().lower() in {"1", "true", "yes", "on", "enabled"}
    return bool(requested and allowed)


def truthy_query_value(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "all"}


def debug_scope_requested(parsed: Any) -> bool:
    qs = parse_qs(parsed.query or "")
    if str((qs.get("scope") or [""])[0]).strip().lower() == "all":
        return True
    return any(truthy_query_value((qs.get(key) or [""])[0]) for key in ("debug", "diagnostic", "supervisor_view"))


def tail_text(text: str, limit: int = 4000) -> str:
    value = str(text or "")
    if len(value) <= limit:
        return value
    return value[-limit:]


def bounded_int(value: Any, *, default: int, minimum: int, maximum: int, field: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    if number < minimum or number > maximum:
        raise ValueError(f"{field} must be between {minimum} and {maximum}")
    return number


def bounded_float(value: Any, *, default: float, minimum: float, maximum: float, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    if number < minimum or number > maximum:
        raise ValueError(f"{field} must be between {minimum:g} and {maximum:g}")
    return number


def parse_longrun_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse long-run policy fields shared by monitor launch endpoints."""

    git_cadence = str(payload.get("git_cadence") or "off").strip().lower()
    if git_cadence not in SAFE_GIT_CADENCE:
        raise ValueError("git_cadence must be one of off, per-task, timed")
    git_cadence_minutes = bounded_float(
        payload.get("git_cadence_minutes"),
        default=60.0,
        minimum=1.0,
        maximum=1440.0,
        field="git_cadence_minutes",
    )
    completion_policy = str(payload.get("completion_policy") or "stop").strip().lower()
    if completion_policy not in SAFE_COMPLETION_POLICY:
        raise ValueError("completion_policy must be one of stop, residual-tasks, continue-project")
    return {
        "git_cadence": git_cadence,
        "git_cadence_minutes": git_cadence_minutes,
        "completion_policy": completion_policy,
    }


def parse_launch_max_waves(payload: dict[str, Any], *, budget_hours: float) -> int:
    """Return a monitor-safe wave ceiling.

    The CLI default is intentionally small for one-shot local commands.  A
    monitor-initiated long run is budget-governed, so the UI must pass an
    explicit high ceiling instead of silently stopping after one wave.
    """

    if "max_waves" in payload:
        return bounded_int(payload.get("max_waves"), default=1, minimum=1, maximum=10000, field="max_waves")
    return min(10000, max(24, int(max(0.1, budget_hours) * 360)))


def parse_launch_provider(payload: dict[str, Any], config: dict[str, Any]) -> str:
    """Return an explicit provider id; empty/default means use config worker.default_provider."""

    provider = str(payload.get("provider") or "").strip()
    if provider == "default":
        provider = ""
    providers = config_get(config, "worker.providers", {})
    if provider:
        if not SAFE_AUTOPILOT_ID.match(provider):
            raise ValueError("provider contains unsupported characters")
        if isinstance(providers, dict) and provider not in providers:
            try:
                materialize_provider(config, provider, {})
            except ValueError as exc:
                raise ValueError(f"unknown provider: {provider}") from exc
            except TypeError as exc:
                raise ValueError(f"invalid provider: {provider}") from exc
    return provider


def legacy_scope_request(repository: StateRepository, request_id: str) -> dict[str, Any] | None:
    """Resolve a scope expansion read-model id back to its task-local request."""

    wanted = str(request_id or "").strip()
    if not wanted:
        return None
    for item in repository.scope_expansion_agent_requests(status="", request_type="scope_expansion_request"):
        if str(item.get("id") or item.get("request_id") or "") == wanted:
            return item
    return None


def configured_sprint_tasks(config: dict[str, Any]) -> list[dict[str, str]]:
    """Return task ids declared in [sprint_modules] without requiring tasks.json registration."""

    sprint_modules = config_get(config, "sprint_modules", {})
    if not isinstance(sprint_modules, dict):
        return []
    records: list[dict[str, str]] = []
    for sprint_key, values in sorted(sprint_modules.items()):
        if not isinstance(values, list):
            continue
        sprint = str(sprint_key).replace("sprint_", "", 1)
        for value in values:
            task_id = str(value or "").strip()
            if task_id:
                records.append({"id": task_id, "sprint": sprint, "source": f"config.toml:{sprint_key}"})
    return records


def launch_prefix_for(task_id: str) -> str:
    """Infer a useful launch prefix such as product-s156 from a task id."""

    match = SPRINT_TASK_PREFIX.match(task_id)
    return match.group(1) if match else task_id


def sprint_for_task_id(task_id: str) -> str:
    match = re.search(r"-s(\d+)(?:-|$)", str(task_id or ""))
    return match.group(1) if match else ""


def sprint_from_task_values(values: Any) -> str:
    """Infer a sprint number from task ids, modules, or launch prefixes."""

    if not isinstance(values, list):
        return ""
    for value in values:
        sprint = sprint_for_task_id(str(value or ""))
        if sprint:
            return sprint
    return ""


def resolve_launch_active_sprint(context: "ProjectContext", snapshot: dict[str, Any]) -> tuple[str, str]:
    """Return the sprint used by launch options and the source that selected it."""

    supervisor_state = load_latest_supervisor_state(context.root, context.repository.config)
    supervisor_sprint = str(supervisor_state.get("sprint") or "").strip()
    supervisor_sprint = supervisor_sprint or sprint_from_task_values(supervisor_state.get("task_ids"))
    if supervisor_sprint:
        return supervisor_sprint, "current-supervisor"

    latest_run = load_latest_state(context.root, context.repository.config)
    run_sprint = str(latest_run.get("sprint") or "").strip() if latest_run else ""
    if not run_sprint and latest_run:
        run_sprint = (
            sprint_from_task_values(latest_run.get("task_ids"))
            or sprint_from_task_values(latest_run.get("modules"))
            or sprint_from_task_values(latest_run.get("task_prefixes"))
        )
    if run_sprint:
        return run_sprint, "current-run"

    profile = snapshot.get("project", {}).get("profile", {}) if isinstance(snapshot.get("project"), dict) else {}
    profile_sprint = str(profile.get("active_sprint") or profile.get("default_sprint") or "").strip()
    if profile_sprint:
        return profile_sprint, "profile"
    return "", "all"


def build_autopilot_launch_options(context: "ProjectContext") -> dict[str, Any]:
    """Build the task/provider catalog consumed by the monitor launch form."""

    snapshot = context.repository.snapshot(include_logs=False)
    active_sprint, active_sprint_source = resolve_launch_active_sprint(context, snapshot)
    tasks = context.repository.load_tasks()
    registered_ids = {task.id for task in tasks}
    options: list[dict[str, Any]] = []
    for task in tasks:
        options.append(
            {
                "id": task.id,
                "title": task.title,
                "status": task.status,
                "verify_status": task.verify_status,
                "registered": True,
                "source": "state/tasks.json",
                "prefix": launch_prefix_for(task.id),
                "sprint": sprint_for_task_id(task.id),
            }
        )
    for item in configured_sprint_tasks(context.repository.config):
        if item["id"] in registered_ids:
            continue
        options.append(
            {
                "id": item["id"],
                "title": item["id"].replace("-", " "),
                "status": "missing",
                "verify_status": "unknown",
                "registered": False,
                "source": item["source"],
                "sprint": item["sprint"],
                "prefix": launch_prefix_for(item["id"]),
            }
        )

    prefix_map: dict[str, dict[str, Any]] = {}
    for item in options:
        prefix = str(item.get("prefix") or item["id"])
        record = prefix_map.setdefault(
            prefix,
            {
                "prefix": prefix,
                "sprint": str(item.get("sprint") or sprint_for_task_id(prefix)),
                "registered_count": 0,
                "configured_only_count": 0,
                "task_count": 0,
                "example_task_id": item["id"],
            },
        )
        record["task_count"] += 1
        if item.get("registered"):
            record["registered_count"] += 1
        else:
            record["configured_only_count"] += 1

    provider_catalog = build_provider_catalog(context.repository)
    providers = provider_catalog.get("providers", [])
    preferences = load_launch_preferences(context.root, context.repository.config, project_id=str(getattr(context, "project_id", "") or ""))
    scoped_options = [item for item in options if active_sprint and str(item.get("sprint") or "") == active_sprint]
    if not scoped_options:
        scoped_options = list(options)
    scoped_ids = {item["id"] for item in scoped_options}
    historical_options = [item for item in options if item["id"] not in scoped_ids]
    scoped_prefixes = [item for item in prefix_map.values() if any(option.get("prefix") == item["prefix"] for option in scoped_options)]
    scoped_prefix_keys = {item["prefix"] for item in scoped_prefixes}
    historical_prefixes = [item for item in prefix_map.values() if item["prefix"] not in scoped_prefix_keys]
    return {
        "providers": providers,
        "worker": provider_catalog.get("worker", {}),
        "local_models": provider_catalog.get("local_models", {}),
        "trace": provider_catalog.get("trace", {}),
        "active_sprint": active_sprint,
        "active_sprint_source": active_sprint_source,
        "tasks": sorted(scoped_options, key=lambda item: (not item.get("registered", False), item["id"])),
        "prefixes": sorted(scoped_prefixes, key=lambda item: item["prefix"]),
        "historical_tasks": sorted(historical_options, key=lambda item: (str(item.get("sprint") or ""), item["id"])),
        "historical_prefixes": sorted(historical_prefixes, key=lambda item: item["prefix"]),
        "recommended_prefixes": sorted(scoped_prefixes, key=lambda item: item["prefix"]),
        "launch_preferences": preferences.get("launch_preferences", {}),
        "preferences_source": preferences.get("source", "defaults"),
        "preferences_updated_at": preferences.get("updated_at", ""),
        "summary": {
            "registered_task_count": len(registered_ids),
            "configured_task_count": len(configured_sprint_tasks(context.repository.config)),
            "configured_only_count": sum(1 for item in options if not item.get("registered")),
            "scoped_task_count": len(scoped_options),
            "historical_task_count": len(historical_options),
        },
    }


class OrchXRequestHandler(SimpleHTTPRequestHandler):
    """Serve static assets plus OrchX monitor APIs."""

    repository: StateRepository
    projects: dict[str, "ProjectContext"]
    default_project_id: str
    planner: PlanningAssistant
    dispatcher: OrchXDispatcher
    supervisor: AutoSupervisor
    refresh_seconds: int
    bind_host: str
    monitor_token: str
    auth_required: str
    control_enabled: bool

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path.startswith("/api/") and not self.authorize_api_request(parsed):
            return

        # ── API routes ──
        if path == "/api/local/fs/list":
            if not self.is_loopback_request():
                self.write_json_error("Local filesystem browsing is only available from loopback.", status=HTTPStatus.FORBIDDEN)
                return
            qs = parse_qs(parsed.query or "")
            try:
                listing = list_local_directory(str((qs.get("path") or [""])[0]))
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            self.write_json({"ok": True, "listing": listing})
            return
        if path == "/api/projects":
            self.write_json({
                "ok": True,
                "default_project_id": self.default_project_id,
                "projects": [item.to_dict() for item in self.projects.values()],
                "capabilities": {
                    "local_fs": self.is_loopback_request(),
                    "project_create": self.is_loopback_request(),
                },
            })
            return
        if path == "/api/board":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            qs = parse_qs(parsed.query or "")
            include_historical = truthy_query_value((qs.get("include_historical") or [""])[0])
            self.write_json({"ok": True, "board": self.board_snapshot(context, include_historical=include_historical)})
            return
        if path == "/api/board/stream":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.serve_board_stream(context)
            return
        if path == "/api/overview":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.write_json(context.repository.snapshot(include_logs=self.diagnostic_logs_allowed(parsed)))
            return
        if path == "/api/global-review":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            qs = parse_qs(parsed.query or "")
            profile = str((qs.get("profile") or [""])[0]).strip()
            self.write_json(
                {
                    "ok": True,
                    "global_review": build_global_review_summary(
                        context.root,
                        context.repository.config,
                        profile=profile,
                    ),
                }
            )
            return
        if path == "/api/brief":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.write_json({"generated_at": context.repository.snapshot(include_logs=False)["generated_at"], "brief": context.repository.load_brief()})
            return
        if path == "/api/tasks":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            if debug_scope_requested(parsed):
                snapshot = context.repository.snapshot(include_logs=False)
                self.write_json(
                    context.repository.attach_snapshot_contract(
                        {"generated_at": snapshot["generated_at"], "tasks": snapshot["tasks"]},
                        scope="all",
                    )
                )
            else:
                board = self.board_snapshot(context, include_historical=False)
                tasks = [
                    task
                    for column in (board.get("task_columns") or {}).values()
                    for task in (column if isinstance(column, list) else [])
                ]
                self.write_json(
                    context.repository.attach_snapshot_contract(
                        {"generated_at": board.get("generated_at", ""), "tasks": tasks},
                        scope="current",
                    )
                )
            return
        if path == "/api/workers/audit":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.write_json({"ok": True, "audit": build_worker_audit_snapshot(context.repository)})
            return
        if path == "/api/autopilot/launch-options":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.write_json({"ok": True, **build_autopilot_launch_options(context)})
            return
        if path == "/api/landing-audit":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            qs = parse_qs(parsed.query or "")
            sprint = str((qs.get("sprint") or [""])[0]).strip()
            include = [part.strip() for value in qs.get("include", []) for part in str(value).split(",") if part.strip()]
            task_ids = [str(item).strip() for item in qs.get("task_id", []) if str(item).strip()]
            if not sprint and not include and not task_ids:
                board = self.board_snapshot(context)
                focus = board.get("risk_scope") if isinstance(board.get("risk_scope"), dict) else {}
                sprint = str(focus.get("sprint") or "")
                task_ids = [str(item) for item in focus.get("task_ids") or []]
            audit = build_landing_audit(context.root, context.repository.config, sprint=sprint, include=include, task_ids=task_ids)
            self.write_json({"ok": True, "landing_audit": audit})
            return
        if path == "/api/providers":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.write_json({"ok": True, **build_provider_catalog(context.repository)})
            return
        if path.startswith("/api/workers/"):
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            remainder = path[len("/api/workers/"):].strip("/")
            parts = remainder.split("/", 1)
            if len(parts) == 2 and parts[0] and parts[1] == "timeline":
                if not self.diagnostic_logs_allowed(parsed):
                    self.write_json_error("Worker raw timeline requires diagnostic=1 and loopback or authenticated supervisor access.", status=HTTPStatus.FORBIDDEN)
                    return
                hidden = include_hidden_thinking(parsed, context.repository.config)
                timeline = build_worker_timeline(context.repository, parts[0], include_hidden_thinking=hidden)
                if timeline is None:
                    self.write_json_error(f"Worker '{parts[0]}' not found", status=HTTPStatus.NOT_FOUND)
                    return
                self.write_json({"ok": True, "timeline": timeline})
                return
            if len(parts) == 2 and parts[0] and parts[1] == "stream":
                if not self.diagnostic_logs_allowed(parsed):
                    self.write_json_error("Worker raw stream requires diagnostic=1 and loopback or authenticated supervisor access.", status=HTTPStatus.FORBIDDEN)
                    return
                hidden = include_hidden_thinking(parsed, context.repository.config)
                if build_worker_timeline(context.repository, parts[0], log_lines=1, include_hidden_thinking=hidden) is None:
                    self.write_json_error(f"Worker '{parts[0]}' not found", status=HTTPStatus.NOT_FOUND)
                    return
                self.serve_worker_stream(context, parts[0], include_hidden_thinking=hidden)
                return
            self.write_json_error("Worker endpoint not found", status=HTTPStatus.NOT_FOUND)
            return
        if path == "/api/events":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            if debug_scope_requested(parsed):
                snapshot = context.repository.snapshot(include_logs=False)
                self.write_json(
                    context.repository.attach_snapshot_contract(
                        {"generated_at": snapshot["generated_at"], "events": snapshot["events"]},
                        scope="all",
                    )
                )
            else:
                board = self.board_snapshot(context, include_historical=False)
                self.write_json(
                    context.repository.attach_snapshot_contract(
                        {
                            "generated_at": board.get("generated_at", ""),
                            "events": board.get("recent_events", []),
                        },
                        scope="current",
                    )
                )
            return
        if path == "/api/requests":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            qs = parse_qs(parsed.query or "")
            status = str((qs.get("status") or ["open"])[0])
            task_id = str((qs.get("task_id") or [""])[0])
            request_type = str((qs.get("type") or [""])[0])
            requests = context.repository.list_agent_requests(
                status=status,
                task_id=task_id,
                request_type=request_type,
                limit=100,
            )
            self.write_json({"ok": True, "agent_requests": requests})
            return
        if path.startswith("/api/tasks/"):
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            task_id = path[len("/api/tasks/"):].strip("/")
            if task_id and "/" not in task_id:
                task = context.repository.get_task(task_id)
                if task is None:
                    self.write_json_error(f"Task '{task_id}' not found", status=HTTPStatus.NOT_FOUND)
                    return
                self.write_json({"ok": True, "task": task})
                return
        if path.startswith("/api/runs/") and path.endswith("/processes"):
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            run_id = path[len("/api/runs/") : -len("/processes")].strip("/")
            if not run_id or not SAFE_AUTOPILOT_ID.fullmatch(run_id):
                self.write_json_error("invalid run_id", status=HTTPStatus.BAD_REQUEST)
                return
            registry = ProcessRegistry(context.repository.state_dir, run_id)
            self.write_json({"ok": True, **registry.public_state()})
            return
        if path.startswith("/api/logs/"):
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            if not self.diagnostic_logs_allowed(parsed):
                self.write_json_error("Raw logs require diagnostic=1 and loopback or authenticated supervisor access.", status=HTTPStatus.FORBIDDEN)
                return
            name = path[len("/api/logs/"):].strip("/")
            if name and "/" not in name:
                qs = parse_qs(parsed.query or "")
                try:
                    lines = int((qs.get("lines") or ["200"])[0])
                except (TypeError, ValueError):
                    lines = 200
                try:
                    result = context.repository.tail_log(name, lines=lines)
                except ValueError as exc:
                    self.write_json_error(str(exc), status=HTTPStatus.NOT_FOUND)
                    return
                self.write_json({"ok": True, **result})
                return
        if path.startswith("/api/mailbox/"):
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            name = path[len("/api/mailbox/"):].strip("/")
            if name and "/" not in name:
                try:
                    entries = context.repository.read_worker_mailbox(name)
                except ValueError as exc:
                    self.write_json_error(str(exc))
                    return
                self.write_json({"ok": True, "name": name, "entries": entries})
                return
        if path == "/api/autopilot":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.write_json({"ok": True, **context.supervisor.status()})
            return
        if path == "/api/supervisor":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.write_json({"ok": True, **supervisor_status(context.root, context.repository.config)})
            return
        if path == "/health":
            self.write_json({"ok": True, "generated_at": self.repository.snapshot(include_logs=False)["generated_at"]})
            return
        if path == "/api/stream":
            context = self.project_context_or_error(parsed)
            if context is None:
                return
            self.serve_stream(context)
            return

        # ── Static files: serve React build from web/dist/ ──
        self.serve_spa(path)

    def do_HEAD(self) -> None:  # noqa: N802
        """Serve static file headers from the same SPA root as GET."""

        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/health":
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path.startswith("/api/"):
            self.send_error(HTTPStatus.METHOD_NOT_ALLOWED, "Method Not Allowed")
            return
        self.serve_spa(path, include_body=False)

    def serve_spa(self, path: str, *, include_body: bool = True) -> None:
        """Serve React SPA — try exact file in dist/, fallback to index.html."""

        dist_dir = self.repository.web_dir / "dist"
        if not dist_dir.exists():
            # Fallback: try legacy web/ files directly
            dist_dir = self.repository.web_dir

        # Strip leading slash and try to find the file
        relative = path.lstrip("/")
        if not relative:
            relative = "index.html"

        candidate = (dist_dir / relative).resolve()
        dist_resolved = dist_dir.resolve()

        # Security: ensure the path is within dist_dir
        if str(candidate).startswith(str(dist_resolved)) and candidate.exists() and candidate.is_file():
            self._send_file(candidate, include_body=include_body)
            return

        # SPA fallback: serve index.html for any unknown route
        index = dist_dir / "index.html"
        if index.exists():
            self._send_file(index, include_body=include_body)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def _send_file(self, path: Path, *, include_body: bool = True) -> None:
        """Send a file with proper content type."""

        payload = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if include_body:
            self.wfile.write(payload)

    def do_POST(self) -> None:  # noqa: N802
        """Handle lightweight manager actions."""

        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/") and not self.authorize_api_request(parsed):
            return
        if parsed.path.startswith("/api/") and not self.post_action_allowed(parsed.path):
            self.write_json_error("This action is not available from the LAN monitor surface.", status=HTTPStatus.FORBIDDEN)
            return

        if parsed.path == "/api/projects/inspect":
            if not self.is_loopback_request():
                self.write_json_error("Workspace inspection is only available from loopback.", status=HTTPStatus.FORBIDDEN)
                return
            payload = self.read_json_body() or {}
            try:
                inspection = inspect_workspace(str(payload.get("workspace_path") or ""))
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            self.write_json({"ok": True, "inspection": inspection})
            return

        if parsed.path == "/api/projects":
            if not self.is_loopback_request():
                self.write_json_error("Project creation is only available from loopback.", status=HTTPStatus.FORBIDDEN)
                return
            payload = self.read_json_body() or {}
            try:
                result = create_managed_project(
                    self.repository.root_dir,
                    self.repository.config,
                    workspace_path=str(payload.get("workspace_path") or ""),
                    label=str(payload.get("label") or ""),
                    project_id=str(payload.get("project_id") or ""),
                )
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            project = result["project"]
            self.projects = self.__class__.projects = build_project_contexts(self.repository.root_dir)[0]
            context = self.projects.get(str(project["id"]))
            self.write_json({
                "ok": True,
                "created": result["created"],
                "project": project,
                "inspection": result["inspection"],
                "projects": [item.to_dict() for item in self.projects.values()],
                "board": self.board_snapshot(context) if context else None,
            })
            return

        if parsed.path.startswith("/api/projects/"):
            remainder = parsed.path[len("/api/projects/"):].strip("/")
            parts = remainder.split("/", 2)
            if len(parts) == 3 and parts[1] == "architect" and parts[2] == "draft":
                if not self.is_loopback_request():
                    self.write_json_error("Architect draft creation is only available from loopback.", status=HTTPStatus.FORBIDDEN)
                    return
                context = self.projects.get(parts[0])
                if context is None:
                    self.write_json_error(f"Unknown monitor project: {parts[0]}", status=HTTPStatus.NOT_FOUND)
                    return
                payload = self.read_json_body() or {}
                objective = str(payload.get("objective") or "").strip()
                if not objective:
                    self.write_json_error("objective is required")
                    return
                try:
                    inspection = inspect_workspace(str(payload.get("workspace_path") or context.repository.workspace_root_dir()))
                    project_id = str(context.to_dict().get("profile_id") or context.project_id)
                    goal_file = create_goal_file(context.root, project_id, objective=objective, inspection=inspection)
                    sprint = str(payload.get("sprint") or config_get(context.repository.config, "profile.default_sprint", 1))
                    proposal = draft_architect_proposal(
                        context.root,
                        context.repository.config,
                        goal_file=goal_file,
                        sprint=sprint,
                        label=objective,
                    )
                    proposal = apply_inspection_to_proposal(proposal, inspection)
                    write_proposal(context.root, context.repository.config, proposal)
                except (RuntimeError, ValueError) as exc:
                    self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                    return
                context.repository.append_event(
                    kind="architect",
                    source="lan-ui",
                    level="info",
                    message=f"drafted architect proposal {proposal.get('proposal_id', '')}",
                )
                self.write_json({
                    "ok": True,
                    "proposal": proposal,
                    "inspection": inspection,
                    "goal_file": str(goal_file),
                    "board": self.board_snapshot(context),
                })
                return

        context = self.project_context_or_error(parsed)
        if context is None:
            return
        repository = context.repository
        planner = context.planner
        dispatcher = context.dispatcher
        supervisor = context.supervisor

        if parsed.path.startswith("/api/interventions/"):
            remainder = parsed.path[len("/api/interventions/"):].strip("/")
            parts = remainder.split("/", 1)
            if len(parts) == 2 and parts[0] and parts[1] == "resolve":
                payload = self.read_json_body() or {}
                try:
                    item = resolve_intervention_by_id(
                        repository,
                        parts[0],
                        actor="lan-ui",
                        resolution=str(payload.get("resolution") or "resolved from LAN board"),
                    )
                except ValueError as exc:
                    self.write_json_error(str(exc), status=HTTPStatus.NOT_FOUND)
                    return
                repository.append_event(
                    kind="lan-ui",
                    source="lan-ui",
                    level="info",
                    message=f"lan-ui resolve intervention {parts[0]} task={item.get('task_id', '')}",
                )
                self.write_json({"ok": True, "intervention": item, "board": self.board_snapshot(context)})
                return

        if parsed.path.startswith("/api/requests/"):
            remainder = parsed.path[len("/api/requests/"):].strip("/")
            parts = remainder.split("/", 1)
            if len(parts) == 2 and parts[0] and parts[1]:
                payload = self.read_json_body() or {}
                request_id, action = parts[0], parts[1].replace("-", "_")
                try:
                    legacy_scope = legacy_scope_request(repository, request_id)
                    if legacy_scope and action in {"accept", "reject"}:
                        item = repository.decide_scope_expansion(
                            str(legacy_scope.get("task_id") or ""),
                            request_id=str(legacy_scope.get("legacy_scope_request_id") or ""),
                            decision="approve" if action == "accept" else "reject",
                            rationale=str(payload.get("reason") or f"{action}ed from LAN board"),
                            decided_by="lan-ui",
                        ).get("scope_expansion_request", {})
                        item = {
                            **legacy_scope,
                            "status": "accepted" if action == "accept" else "rejected",
                            "scope_expansion_request": item,
                            "supervisor_decision": item.get("decision", ""),
                            "updated_at": item.get("decided_at") or legacy_scope.get("updated_at"),
                        }
                    elif action == "route":
                        item = repository.route_agent_request(
                            request_id,
                            owner=str(payload.get("owner") or ""),
                            actor="lan-ui",
                        )
                    elif action == "answer":
                        item = repository.answer_agent_request(
                            request_id,
                            contract=str(payload.get("contract") or ""),
                            actor="lan-ui",
                        )
                    elif action == "accept":
                        item = repository.decide_agent_request(
                            request_id,
                            decision="accept",
                            reason=str(payload.get("reason") or "accepted from LAN board"),
                            actor="lan-ui",
                        )
                    elif action == "reject":
                        item = repository.decide_agent_request(
                            request_id,
                            decision="reject",
                            reason=str(payload.get("reason") or "rejected from LAN board"),
                            actor="lan-ui",
                        )
                    elif action == "resolve":
                        item = repository.resolve_agent_request(
                            request_id,
                            resolution=str(payload.get("resolution") or "resolved from LAN board"),
                            actor="lan-ui",
                        )
                    else:
                        self.write_json_error("Unsupported request action", status=HTTPStatus.NOT_FOUND)
                        return
                except ValueError as exc:
                    self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                    return
                repository.append_event(
                    kind="lan-ui",
                    source="lan-ui",
                    level="info",
                    message=f"lan-ui {action} agent_request={request_id}",
                )
                self.write_json({"ok": True, "agent_request": item, "board": self.board_snapshot(context)})
                return

        if parsed.path == "/api/brief":
            payload = self.read_json_body()
            if payload is None:
                self.send_error(HTTPStatus.BAD_REQUEST, "Expected JSON body")
                return
            saved = repository.save_brief(payload)
            snapshot = repository.snapshot(include_logs=False)
            dispatch = None
            if saved.get("status") == "queued":
                profile = snapshot.get("project", {}).get("profile", {})
                sprint = int(profile.get("active_sprint") or profile.get("default_sprint") or 1)
                try:
                    dispatch = dispatcher.launch(sprint)
                    state = dispatch.get("state", "started")
                    if state == "already_running":
                        repository.append_event(
                            kind="dispatch",
                            source="manager",
                            level="info",
                            message=f"OrchX session already running for sprint {sprint}.",
                        )
                    else:
                        repository.append_event(
                            kind="dispatch",
                            source="manager",
                            level="success",
                            message=f"Started OrchX orchestration for sprint {sprint}.",
                        )
                except RuntimeError as exc:
                    dispatch = {
                        "ok": False,
                        "state": "failed",
                        "sprint": sprint,
                        "error": str(exc),
                    }
                    repository.append_event(
                        kind="dispatch",
                        source="manager",
                        level="warning",
                        message=f"Failed to start OrchX orchestration for sprint {sprint}: {exc}",
                    )
                snapshot = repository.snapshot(include_logs=False)
            self.write_json({"snapshot": snapshot, "dispatch": dispatch})
            return

        if parsed.path == "/api/workers":
            payload = self.read_json_body()
            if payload is None:
                self.send_error(HTTPStatus.BAD_REQUEST, "Expected JSON body")
                return
            try:
                entry = repository.add_worker(payload)
                self.write_json({"ok": True, "worker": entry})
            except ValueError as exc:
                self.write_json_error(str(exc))
            return

        if parsed.path == "/api/assistant/plan":
            payload = self.read_json_body()
            if payload is None:
                self.send_error(HTTPStatus.BAD_REQUEST, "Expected JSON body")
                return

            message = str(payload.get("message", "")).strip()
            if not message:
                self.write_json_error("Message is required")
                return

            history = payload.get("history", [])
            if not isinstance(history, list):
                history = []
            brief = payload.get("brief", {})
            if not isinstance(brief, dict):
                brief = {}

            repository.append_event(
                kind="assistant",
                source="manager",
                level="info",
                message="Requested planning help from Codex assistant.",
            )
            try:
                result = planner.plan(
                    message=message,
                    history=history,
                    brief=brief,
                    snapshot=repository.snapshot(include_logs=False),
                )
            except RuntimeError as exc:
                repository.append_event(
                    kind="assistant",
                    source="manager",
                    level="warning",
                    message=f"Assistant planning failed: {exc}",
                )
                self.write_json_error(str(exc), status=HTTPStatus.BAD_GATEWAY)
                return

            brief_update = result.get("brief_update", {})
            if isinstance(brief_update, dict) and "project_path" in brief_update:
                brief_update["project_path"] = repository.normalize_project_path(brief_update.get("project_path"))
                result["brief_update"] = brief_update

            repository.append_event(
                kind="assistant",
                source="manager",
                level="success",
                message="Assistant returned a brief draft and task outline.",
            )
            self.write_json({"ok": True, "result": result})
            return

        if parsed.path == "/api/exec":
            payload = self.read_json_body()
            if payload is None:
                self.send_error(HTTPStatus.BAD_REQUEST, "Expected JSON body")
                return
            command = str(payload.get("command", "")).strip()
            if not command:
                self.write_json_error("command is required")
                return
            # Only allow commands that start with whitelisted prefixes
            allowed_prefixes = ("bash scripts/", "bash ./scripts/")
            if not any(command.startswith(p) for p in allowed_prefixes):
                self.write_json_error("Only scripts/ commands are allowed")
                return
            repository.append_event(
                kind="exec",
                source="manager",
                level="info",
                message=f"Executing: {command}",
            )
            try:
                result = subprocess.run(
                    ["bash", "-c", command],
                    cwd=str(repository.root_dir),
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                repository.append_event(
                    kind="exec",
                    source="manager",
                    level="success" if result.returncode == 0 else "warning",
                    message=f"Exit {result.returncode}: {command}",
                )
                self.write_json({
                    "ok": result.returncode == 0,
                    "exit_code": result.returncode,
                    "stdout": result.stdout[-2000:] if result.stdout else "",
                    "stderr": result.stderr[-2000:] if result.stderr else "",
                })
            except subprocess.TimeoutExpired:
                repository.append_event(
                    kind="exec", source="manager", level="warning",
                    message=f"Command timed out: {command}",
                )
                self.write_json_error("Command timed out (30s)")
            except OSError as exc:
                self.write_json_error(str(exc))
            return

        # /api/autopilot, /api/autopilot/start, /api/autopilot/stop
        if parsed.path == "/api/autopilot":
            payload = self.read_json_body() or {}
            try:
                status = supervisor.update_policy(payload)
            except ValueError as exc:
                self.write_json_error(str(exc))
                return
            self.write_json({"ok": True, **status})
            return
        if parsed.path == "/api/autopilot/start":
            status = supervisor.start()
            self.write_json({"ok": True, **status})
            return
        if parsed.path == "/api/autopilot/stop":
            status = supervisor.stop()
            self.write_json({"ok": True, **status})
            return
        if parsed.path == "/api/autopilot/launch":
            payload = self.read_json_body() or {}
            try:
                result = self.launch_autopilot_cli(context, payload)
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            self.write_json({
                "ok": result.get("exit_code") == 0,
                "launch": result,
                "board": self.board_snapshot(context),
            })
            return
        if parsed.path == "/api/supervisor/launch":
            payload = self.read_json_body() or {}
            try:
                result = self.launch_supervisor_cli(context, payload)
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            self.write_json({
                "ok": result.get("exit_code") == 0 or result.get("status") == "starting",
                "launch": result,
                "board": self.board_snapshot(context),
            })
            return
        if parsed.path == "/api/autopilot/register-mission":
            payload = self.read_json_body() or {}
            try:
                result = self.register_mission_tasks(context, payload)
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            self.write_json({
                "ok": result.get("status") not in {"failed"},
                "registration": result,
                "board": self.board_snapshot(context),
            })
            return
        if parsed.path == "/api/providers/settings":
            payload = self.read_json_body() or {}
            try:
                result = apply_provider_settings(context.root, context.repository.config, payload)
                context.repository.config = context.repository.load_config()
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            context.repository.append_event(
                kind="provider",
                source="lan-ui",
                level="info",
                message=f"provider settings updated changed={len(result.get('changed_keys', []))}",
            )
            self.write_json({
                "ok": True,
                "settings": result,
                **build_provider_catalog(context.repository),
                "board": self.board_snapshot(context),
            })
            return
        if parsed.path == "/api/monitor/launch-preferences":
            payload = self.read_json_body() or {}
            try:
                result = save_launch_preferences(context.root, context.repository.config, payload, project_id=context.project_id)
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            context.repository.append_event(
                kind="monitor",
                source="lan-ui",
                level="info",
                message=f"launch preferences updated changed={len(result.get('changed_keys', []))}",
            )
            self.write_json({
                "ok": True,
                "launch_preferences": result.get("launch_preferences", {}),
                "preferences_source": result.get("source", ""),
                "preferences_updated_at": result.get("updated_at", ""),
                "changed_keys": result.get("changed_keys", []),
            })
            return

        # /api/supervisor, /api/supervisor/stop, /api/supervisor/checkpoint, /api/supervisor/backup
        if parsed.path == "/api/supervisor/stop":
            payload = self.read_json_body() or {}
            result = request_supervisor_stop(
                context.root,
                context.repository.config,
                reason=str(payload.get("reason") or "lan-ui requested stop"),
            )
            self.write_json({"ok": True, **result, "board": self.board_snapshot(context)})
            return
        if parsed.path == "/api/supervisor/checkpoint":
            payload = self.read_json_body() or {}
            task_ids = []
            if payload.get("task_ids") or payload.get("task_prefixes") or payload.get("sprint"):
                task_ids = select_task_ids(
                    context.root,
                    context.repository.config,
                    task_ids=[str(item) for item in (payload.get("task_ids") or [])],
                    task_prefixes=[str(item) for item in (payload.get("task_prefixes") or [])],
                    sprint=str(payload.get("sprint") or ""),
                )
            result = build_supervisor_checkpoint(
                context.root,
                context.repository.config,
                task_ids,
                message=str(payload.get("message") or "checkpoint: supervisor verified work"),
                apply=bool(payload.get("apply")),
                allow_uncovered=bool(payload.get("allow_uncovered")),
                repo_filter=str(payload.get("repo") or ""),
            )
            self.write_json({"ok": result.get("status") not in {"failed"}, "checkpoint": result, "board": self.board_snapshot(context)})
            return
        if parsed.path == "/api/supervisor/backup":
            payload = self.read_json_body() or {}
            try:
                result = create_source_backup(
                    context.root,
                    context.repository.config,
                    profile=str(payload.get("profile") or ""),
                    output_dir=str(payload.get("output_dir") or ""),
                    source_root=str(payload.get("source_root") or ""),
                )
            except ValueError as exc:
                self.write_json_error(str(exc))
                return
            self.write_json({"ok": True, "backup": result, "board": self.board_snapshot(context)})
            return

        # /api/sprint/activate
        if parsed.path == "/api/sprint/activate":
            payload = self.read_json_body() or {}
            try:
                sprint = int(payload.get("sprint"))
            except (TypeError, ValueError):
                self.write_json_error("sprint must be an integer")
                return
            try:
                active = repository.set_active_sprint(sprint)
            except ValueError as exc:
                self.write_json_error(str(exc))
                return
            snapshot = repository.snapshot(include_logs=False)
            self.write_json({"ok": True, "active_sprint": active, "snapshot": snapshot})
            return

        # Typed supervisor decisions supersede the legacy action-shaped API.
        if parsed.path.startswith("/api/tasks/") and parsed.path.endswith("/decisions"):
            task_id = parsed.path[len("/api/tasks/") : -len("/decisions")].strip("/")
            if not task_id or "/" in task_id:
                self.write_json_error("invalid task id", status=HTTPStatus.BAD_REQUEST)
                return
            payload = self.read_json_body() or {}
            decision = normalize_task_action(str(payload.get("decision") or ""))
            if decision not in {"approve", "request_changes", "reject"}:
                self.write_json_error(
                    "decision must be approve, request_changes, or reject",
                    status=HTTPStatus.BAD_REQUEST,
                )
                return
            redaction_patterns = normalize_sensitive_patterns(
                config_get(repository.config, "trace.redact_patterns", [])
            )
            mutation_payload = mask_sensitive_value(dict(payload), redaction_patterns)
            mutation_payload.pop("decision", None)
            mutation_payload.pop("actor", None)
            mutation_payload.pop("decided_by", None)
            mutation_payload["actor"] = "lan-ui"
            mutation_payload["mutation_authority"] = supervisor_authority_context(
                repository.root_dir,
                actor="lan-ui-supervisor",
                source="monitor-decision",
            )
            try:
                updated = repository.mutate_task(task_id, decision, mutation_payload)
            except (PermissionError, ValueError) as exc:
                self.write_json_error(str(exc), status=HTTPStatus.CONFLICT)
                return
            attempt = max(1, int(updated.get("attempt") or 1))
            evidence_ids = [
                str(item)
                for item in payload.get("evidence_ids") or []
                if str(item or "").strip()
            ]
            receipt = {
                "task_id": task_id,
                "attempt": attempt,
                "decision": decision,
                "actor": "lan-ui",
                "decided_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "evidence_ids": evidence_ids,
            }
            reason = str(payload.get("reason") or "").strip()
            if reason:
                receipt["reason"] = reason
            receipt = mask_sensitive_value(
                receipt,
                redaction_patterns,
            )
            receipt_path = (
                repository.state_dir
                / "runs"
                / safe_name(task_id)
                / str(attempt)
                / "approval_receipt.json"
            )
            receipt_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = receipt_path.with_suffix(".json.tmp")
            tmp_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, receipt_path)
            repository.append_event(
                kind="decision",
                source="lan-ui",
                level="info",
                message=f"decision={decision} task={task_id} attempt={attempt}",
                task_id=task_id,
            )
            self.write_json(
                {
                    "ok": True,
                    "task": updated,
                    "approval_receipt": receipt,
                    "board": self.board_snapshot(context),
                }
            )
            return

        if parsed.path.startswith("/api/runs/") and parsed.path.endswith("/stop"):
            run_id = parsed.path[len("/api/runs/") : -len("/stop")].strip("/")
            if not run_id or not SAFE_AUTOPILOT_ID.fullmatch(run_id):
                self.write_json_error("invalid run_id", status=HTTPStatus.BAD_REQUEST)
                return
            payload = self.read_json_body() or {}
            try:
                grace_seconds = bounded_float(
                    payload.get("grace_seconds"),
                    default=5.0,
                    minimum=0.0,
                    maximum=30.0,
                    field="grace_seconds",
                )
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            request_id = f"stop-{uuid.uuid4().hex[:16]}"
            receipt = ProcessRegistry(repository.state_dir, run_id).terminate(
                request_id=request_id,
                grace_seconds=grace_seconds,
                reason=str(payload.get("reason") or "lan-ui requested run stop"),
            )
            survivors = receipt.get("survivors") or []
            repository.append_event(
                kind="run_stop",
                source="lan-ui",
                level="warning" if survivors else "info",
                message=f"run={run_id} stop request={request_id} survivors={len(survivors)}",
            )
            response = {"ok": not survivors, "stop_receipt": receipt}
            if survivors:
                self.write_json(response, status=HTTPStatus.CONFLICT)
            else:
                self.write_json(response)
            return

        # /api/tasks/<id>/<action>
        if parsed.path.startswith("/api/tasks/"):
            remainder = parsed.path[len("/api/tasks/"):].strip("/")
            parts = remainder.split("/", 1)
            if len(parts) == 2 and parts[0] and parts[1]:
                task_id, action = parts[0], normalize_task_action(parts[1])
                payload = self.read_json_body() or {}
                try:
                    updated = repository.mutate_task(task_id, action, payload)
                    repository.append_event(
                        kind="lan-ui",
                        source="lan-ui",
                        level="info",
                        message=f"lan-ui {action} task={task_id}",
                        task_id=task_id,
                    )
                    self.write_json(
                        {
                            "ok": True,
                            "task": updated,
                            "board": self.board_snapshot(context),
                            "deprecated": True,
                            "replacement": f"/api/tasks/{task_id}/decisions",
                        }
                    )
                except ValueError as exc:
                    self.write_json_error(str(exc))
                return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_PUT(self) -> None:  # noqa: N802
        """Handle structured monitor settings updates."""

        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/") and not self.authorize_api_request(parsed):
            return
        if parsed.path.startswith("/api/") and not self.post_action_allowed(parsed.path):
            self.write_json_error("This action is not available from the LAN monitor surface.", status=HTTPStatus.FORBIDDEN)
            return
        context = self.project_context_or_error(parsed)
        if context is None:
            return
        if parsed.path == "/api/monitor/launch-preferences":
            payload = self.read_json_body() or {}
            try:
                result = save_launch_preferences(context.root, context.repository.config, payload, project_id=context.project_id)
            except ValueError as exc:
                self.write_json_error(str(exc), status=HTTPStatus.BAD_REQUEST)
                return
            context.repository.append_event(
                kind="monitor",
                source="lan-ui",
                level="info",
                message=f"launch preferences updated changed={len(result.get('changed_keys', []))}",
            )
            self.write_json({
                "ok": True,
                "launch_preferences": result.get("launch_preferences", {}),
                "preferences_source": result.get("source", ""),
                "preferences_updated_at": result.get("updated_at", ""),
                "changed_keys": result.get("changed_keys", []),
            })
            return
        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def do_DELETE(self) -> None:  # noqa: N802
        """Handle DELETE requests."""

        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/") and not self.authorize_api_request(parsed):
            return
        if parsed.path.startswith("/api/") and not is_loopback_host(self.bind_host):
            self.write_json_error("DELETE actions are not available from the LAN monitor surface.", status=HTTPStatus.FORBIDDEN)
            return
        context = self.project_context_or_error(parsed)
        if context is None:
            return

        if parsed.path == "/api/workers":
            payload = self.read_json_body()
            name = (payload or {}).get("name", "") if payload else ""
            if not name:
                self.write_json_error("Worker name is required")
                return
            removed = context.repository.remove_worker(str(name))
            if removed:
                self.write_json({"ok": True, "removed": name})
            else:
                self.write_json_error(f"Worker '{name}' not found")
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not Found")

    def serve_static(self, relative_path: str) -> None:
        """Serve files from the local web/ directory."""

        path = (self.repository.web_dir / relative_path).resolve()
        if not path.exists() or not str(path).startswith(str(self.repository.web_dir.resolve())):
            self.send_error(HTTPStatus.NOT_FOUND, "File not found")
            return

        payload = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def write_json(
        self,
        payload: dict[str, object],
        *,
        status: HTTPStatus = HTTPStatus.OK,
    ) -> None:
        """Send a JSON response."""

        patterns: list[str] = []
        for context in self.projects.values():
            patterns.extend(
                normalize_sensitive_patterns(
                    config_get(context.repository.config, "trace.redact_patterns", [])
                )
            )
        safe_payload = mask_sensitive_value(payload, tuple(dict.fromkeys(patterns)))
        encoded = json.dumps(safe_payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            return

    def write_json_error(self, message: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST) -> None:
        """Send a JSON error response."""

        payload = {"ok": False, "error": message}
        self.write_json(payload, status=status)

    def read_json_body(self) -> dict[str, object] | None:
        """Read a JSON request body."""

        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return None
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def project_context_or_error(self, parsed) -> "ProjectContext | None":
        """Return the selected project context for this request."""

        query = parse_qs(parsed.query or "")
        requested = str((query.get("project") or [""])[0]).strip()
        project_id = requested or self.default_project_id
        context = self.projects.get(project_id)
        if context is None:
            self.write_json_error(f"Unknown monitor project: {project_id}", status=HTTPStatus.NOT_FOUND)
            return None
        return context

    def board_snapshot(self, context: "ProjectContext", *, include_historical: bool = False) -> dict[str, object]:
        """Return the compact LAN board model."""

        try:
            autopilot = context.supervisor.status()
        except Exception as exc:  # noqa: BLE001 - monitor must remain readable
            autopilot = {"running": False, "last_error": f"{type(exc).__name__}: {exc}"}
        autopilot = dict(autopilot)
        latest_run = load_latest_state(context.root, context.repository.config)
        if latest_run:
            pid_running = pid_is_running(latest_run.get("pid"))
            run_status = str(latest_run.get("status") or "")
            cli_running = pid_running and run_status in {"starting", "running"}
            autopilot["cli_run"] = {
                "run_id": str(latest_run.get("run_id") or ""),
                "status": run_status,
                "pid": latest_run.get("pid"),
                "pid_running": pid_running,
                "started_at": str(latest_run.get("started_at") or ""),
                "updated_at": str(latest_run.get("updated_at") or ""),
                "stop_reason": str(latest_run.get("stop_reason") or ""),
                "log_path": str(latest_run.get("log_path") or ""),
                "sprint": str(latest_run.get("sprint") or ""),
                "task_ids": [str(item) for item in latest_run.get("task_ids") or []],
                "modules": [str(item) for item in latest_run.get("modules") or []],
                "task_prefixes": [str(item) for item in latest_run.get("task_prefixes") or []],
                "longrun": latest_run.get("longrun") if isinstance(latest_run.get("longrun"), dict) else {},
                "parallel": latest_run.get("parallel"),
                "waves": latest_run.get("waves") if isinstance(latest_run.get("waves"), list) else [],
            }
            autopilot["running"] = bool(autopilot.get("running")) or cli_running
            if latest_run.get("updated_at"):
                autopilot["last_tick"] = str(latest_run.get("updated_at") or "")
        board = build_board_snapshot(
            context.repository,
            autopilot=autopilot,
            supervisor=supervisor_status(context.root, context.repository.config),
            include_historical=include_historical,
        )
        focus = board.get("risk_scope") if isinstance(board.get("risk_scope"), dict) else {}
        try:
            audit = build_landing_audit(
                context.root,
                context.repository.config,
                sprint=str(focus.get("sprint") or ""),
                task_ids=[str(item) for item in focus.get("task_ids") or []],
            )
            board["landing_audit_summary"] = summarize_landing_audit(audit)
        except Exception as exc:  # noqa: BLE001 - board should survive audit failures
            board["landing_audit_summary"] = {
                "task_count": 0,
                "critical": 0,
                "warning": 0,
                "changed_task_count": 0,
                "sync_back_ok": 0,
                "error": f"{type(exc).__name__}: {exc}",
            }
        board["project_selector"] = {
            "current_project_id": context.project_id,
            "default_project_id": self.default_project_id,
            "projects": [item.to_dict() for item in self.projects.values()],
        }
        return board

    def diagnostic_logs_allowed(self, parsed: Any) -> bool:
        """Return true for explicit raw-log access by owner or authenticated supervisor."""

        if not debug_scope_requested(parsed):
            return False
        if self.is_loopback_request():
            return True
        return monitor_auth_required(self.bind_host, self.auth_required) and bool(self.monitor_token)

    def authorize_api_request(self, parsed) -> bool:
        """Authorize monitor API requests when LAN auth is required."""

        if not monitor_auth_required(self.bind_host, self.auth_required):
            return True
        expected = self.monitor_token
        if not expected:
            self.write_json_error("ORCHX_MONITOR_TOKEN is required when monitor auth is enabled.", status=HTTPStatus.UNAUTHORIZED)
            return False
        provided = request_token(self.headers, parsed)
        if provided and hmac.compare_digest(provided, expected):
            return True
        self.write_json_error("Monitor token required.", status=HTTPStatus.UNAUTHORIZED)
        return False

    def post_action_allowed(self, path: str) -> bool:
        """Restrict LAN-exposed mutations to supervisor-safe actions."""

        if self.is_loopback_request():
            return True
        if not self.control_enabled:
            return False
        if path == "/api/autopilot/stop":
            return True
        if path == "/api/autopilot/launch":
            return True
        if path == "/api/supervisor/launch":
            return True
        if path == "/api/autopilot/register-mission":
            return True
        if path == "/api/providers/settings":
            return True
        if path == "/api/monitor/launch-preferences":
            return True
        if path in {"/api/supervisor/stop", "/api/supervisor/checkpoint", "/api/supervisor/backup"}:
            return True
        if path.startswith("/api/interventions/") and path.endswith("/resolve"):
            return True
        if path.startswith("/api/requests/"):
            parts = path[len("/api/requests/"):].strip("/").split("/", 1)
            if len(parts) == 2:
                return parts[1] in {"accept", "reject", "resolve", "route", "answer"}
        if path.startswith("/api/tasks/"):
            parts = path[len("/api/tasks/"):].strip("/").split("/", 1)
            if len(parts) == 2:
                if parts[1] == "decisions":
                    return True
                return normalize_task_action(parts[1]) in {
                    "approve",
                    "authorize_delete",
                    "merge",
                    "reject",
                    "request_changes",
                }
        if path.startswith("/api/runs/") and path.endswith("/stop"):
            run_id = path[len("/api/runs/") : -len("/stop")].strip("/")
            return bool(run_id and SAFE_AUTOPILOT_ID.fullmatch(run_id))
        return False

    def launch_autopilot_cli(self, context: "ProjectContext", payload: dict[str, Any]) -> dict[str, Any]:
        """Launch a bounded autopilot CLI run from structured monitor fields."""

        if not isinstance(payload, dict):
            raise ValueError("Expected JSON object")
        task_prefix = str(payload.get("task_prefix") or "").strip()
        if not task_prefix:
            raise ValueError("task_prefix is required")
        if not SAFE_AUTOPILOT_ID.match(task_prefix):
            raise ValueError("task_prefix contains unsupported characters")
        registered_task_ids = [task.id for task in context.repository.load_tasks()]
        matched_task_ids = [task_id for task_id in registered_task_ids if task_id.startswith(task_prefix)]
        if not matched_task_ids:
            configured_matches = [
                item["id"]
                for item in configured_sprint_tasks(context.repository.config)
                if item["id"].startswith(task_prefix)
            ]
            if configured_matches:
                raise ValueError(
                    f"no registered task matches task_prefix: {task_prefix}; "
                    f"config.toml declares {len(configured_matches)} matching module(s), "
                    "but state/tasks.json has not registered them yet"
                )
            raise ValueError(f"no registered task matches task_prefix: {task_prefix}")

        provider = parse_launch_provider(payload, context.repository.config)

        parallel = bounded_int(payload.get("parallel"), default=1, minimum=1, maximum=4, field="parallel")
        budget_hours = bounded_float(payload.get("budget_hours"), default=3.0, minimum=0.1, maximum=24.0, field="budget_hours")
        max_waves = parse_launch_max_waves(payload, budget_hours=budget_hours)
        stop_on = str(payload.get("stop_on") or "failure").strip().lower()
        if stop_on not in SAFE_STOP_ON:
            raise ValueError("stop_on must be one of critical, failure, none")
        longrun = parse_longrun_settings(payload)
        dry_run = bool(payload.get("dry_run", True))

        command = [
            sys.executable,
            "-m",
            "orchx.cli",
            "--root",
            str(context.root),
            "autopilot",
            "run" if dry_run else "start",
            "--task-prefix",
            task_prefix,
            "--max-waves",
            str(max_waves),
            "--parallel",
            str(parallel),
            "--budget-hours",
            f"{budget_hours:g}",
            "--stop-on",
            stop_on,
            "--git-cadence",
            longrun["git_cadence"],
            "--git-cadence-minutes",
            f"{longrun['git_cadence_minutes']:g}",
            "--completion-policy",
            longrun["completion_policy"],
        ]
        if provider:
            command.extend(["--provider", provider])
        if dry_run:
            command.extend(["--dry-run", "--json"])
        else:
            command.append("--json")

        context.repository.append_event(
            kind="autopilot",
            source="lan-ui",
            level="info",
            message=(
                f"lan-ui {'dry-run' if dry_run else 'start'} autopilot "
                f"task_prefix={task_prefix} provider={provider or 'default'} "
                f"parallel={parallel} stop_on={stop_on} "
                f"git_cadence={longrun['git_cadence']} completion_policy={longrun['completion_policy']} "
                f"matched={len(matched_task_ids)}"
            ),
        )
        env = dict(os.environ)
        src_path = str((context.root / "src").resolve())
        env["PYTHONPATH"] = src_path if not env.get("PYTHONPATH") else f"{src_path}{os.pathsep}{env['PYTHONPATH']}"
        if dry_run:
            return {
                "status": "ok",
                "dry_run": True,
                "task_prefix": task_prefix,
                "matched_task_count": len(matched_task_ids),
                "matched_task_ids": matched_task_ids[:20],
                "provider": provider,
                "parallel": parallel,
                "budget_hours": budget_hours,
                "max_waves": max_waves,
                "stop_on": stop_on,
                **longrun,
                "exit_code": 0,
                "command_label": shlex.join(command),
                "stdout": "monitor dry-run planned; command not executed",
                "stderr": "",
            }
        try:
            completed = subprocess.run(
                command,
                cwd=str(context.root),
                env=env,
                text=True,
                capture_output=True,
                timeout=45,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout if isinstance(exc.stdout, str) else ""
            stderr = exc.stderr if isinstance(exc.stderr, str) else ""
            context.repository.append_event(
                kind="autopilot",
                source="lan-ui",
                level="warning",
                message=f"lan-ui autopilot launch timed out task_prefix={task_prefix}",
            )
            return {
                "status": "timeout",
                "dry_run": dry_run,
                "task_prefix": task_prefix,
                "matched_task_count": len(matched_task_ids),
                "matched_task_ids": matched_task_ids[:20],
                "provider": provider,
                "parallel": parallel,
                "budget_hours": budget_hours,
                "max_waves": max_waves,
                "stop_on": stop_on,
                **longrun,
                "exit_code": None,
                "command_label": shlex.join(command),
                "stdout": tail_text(stdout),
                "stderr": tail_text(stderr),
            }

        level = "success" if completed.returncode == 0 else "warning"
        context.repository.append_event(
            kind="autopilot",
            source="lan-ui",
            level=level,
            message=f"lan-ui autopilot launch exit={completed.returncode} task_prefix={task_prefix}",
        )
        return {
            "status": "ok" if completed.returncode == 0 else "failed",
            "dry_run": dry_run,
            "task_prefix": task_prefix,
            "matched_task_count": len(matched_task_ids),
            "matched_task_ids": matched_task_ids[:20],
            "provider": provider,
            "parallel": parallel,
            "budget_hours": budget_hours,
            "max_waves": max_waves,
            "stop_on": stop_on,
            **longrun,
            "exit_code": completed.returncode,
            "command_label": shlex.join(command),
            "stdout": tail_text(completed.stdout or ""),
            "stderr": tail_text(completed.stderr or ""),
        }

    def launch_supervisor_cli(self, context: "ProjectContext", payload: dict[str, Any]) -> dict[str, Any]:
        """Launch the zero-trust supervisor wrapper from structured monitor fields."""

        if not isinstance(payload, dict):
            raise ValueError("Expected JSON object")
        task_prefix = str(payload.get("task_prefix") or "").strip()
        if not task_prefix:
            raise ValueError("task_prefix is required")
        if not SAFE_AUTOPILOT_ID.match(task_prefix):
            raise ValueError("task_prefix contains unsupported characters")
        registered_task_ids = [task.id for task in context.repository.load_tasks()]
        matched_task_ids = [task_id for task_id in registered_task_ids if task_id.startswith(task_prefix)]
        if not matched_task_ids:
            raise ValueError(f"no registered task matches task_prefix: {task_prefix}")

        provider = parse_launch_provider(payload, context.repository.config)

        parallel = bounded_int(payload.get("parallel"), default=1, minimum=1, maximum=4, field="parallel")
        budget_hours = bounded_float(payload.get("budget_hours"), default=3.0, minimum=0.1, maximum=24.0, field="budget_hours")
        max_waves = parse_launch_max_waves(payload, budget_hours=budget_hours)
        stop_on = str(payload.get("stop_on") or "failure").strip().lower()
        if stop_on not in SAFE_STOP_ON:
            raise ValueError("stop_on must be one of critical, failure, none")
        longrun = parse_longrun_settings(payload)
        dry_run = bool(payload.get("dry_run", True))
        run_id = run_id_from_now("supervisor")

        command = [
            sys.executable,
            "-m",
            "orchx.cli",
            "--root",
            str(context.root),
            "supervisor",
            "run",
            "--run-id",
            run_id,
            "--task-prefix",
            task_prefix,
            "--max-waves",
            str(max_waves),
            "--parallel",
            str(parallel),
            "--budget-hours",
            f"{budget_hours:g}",
            "--stop-on",
            stop_on,
            "--git-cadence",
            longrun["git_cadence"],
            "--git-cadence-minutes",
            f"{longrun['git_cadence_minutes']:g}",
            "--completion-policy",
            longrun["completion_policy"],
            "--policy",
            str(payload.get("policy") or "careful"),
        ]
        if provider:
            command.extend(["--provider", provider])
        if dry_run:
            command.extend(["--dry-run", "--json"])
        else:
            command.append("--json")

        context.repository.append_event(
            kind="supervisor",
            source="lan-ui",
            level="info",
            message=(
                f"lan-ui {'dry-run' if dry_run else 'start'} supervisor "
                f"task_prefix={task_prefix} provider={provider or 'default'} "
                f"parallel={parallel} stop_on={stop_on} "
                f"git_cadence={longrun['git_cadence']} completion_policy={longrun['completion_policy']} "
                f"matched={len(matched_task_ids)}"
            ),
        )
        env = dict(os.environ)
        src_path = str((context.root / "src").resolve())
        env["PYTHONPATH"] = src_path if not env.get("PYTHONPATH") else f"{src_path}{os.pathsep}{env['PYTHONPATH']}"
        if dry_run:
            return {
                "status": "ok",
                "mode": "supervisor",
                "dry_run": True,
                "run_id": run_id,
                "task_prefix": task_prefix,
                "matched_task_count": len(matched_task_ids),
                "matched_task_ids": matched_task_ids[:20],
                "provider": provider,
                "parallel": parallel,
                "budget_hours": budget_hours,
                "max_waves": max_waves,
                "stop_on": stop_on,
                **longrun,
                "exit_code": 0,
                "command_label": shlex.join(command),
                "stdout": "monitor dry-run planned; command not executed",
                "stderr": "",
            }

        log_dir = context.repository.log_dir
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / f"supervisor-{run_id}.log"
        with log_path.open("ab") as handle:
            process = subprocess.Popen(
                command,
                cwd=str(context.root),
                env=env,
                stdout=handle,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        return {
            "status": "starting",
            "mode": "supervisor",
            "dry_run": False,
            "run_id": run_id,
            "pid": process.pid,
            "log_path": str(log_path),
            "task_prefix": task_prefix,
            "matched_task_count": len(matched_task_ids),
            "matched_task_ids": matched_task_ids[:20],
            "provider": provider,
            "parallel": parallel,
            "budget_hours": budget_hours,
            "max_waves": max_waves,
            "stop_on": stop_on,
            **longrun,
            "exit_code": 0,
            "command_label": shlex.join(command),
            "stdout": "",
            "stderr": "",
        }

    def register_mission_tasks(self, context: "ProjectContext", payload: dict[str, Any]) -> dict[str, Any]:
        """Preview or apply mission task registration from the monitor UI."""

        if not isinstance(payload, dict):
            raise ValueError("Expected JSON object")
        task_prefix = str(payload.get("task_prefix") or "").strip()
        sprint = str(payload.get("sprint") or "").strip()
        if not sprint and task_prefix:
            match = re.search(r"-s(\d+)(?:-|$)", task_prefix)
            sprint = match.group(1) if match else ""
        if not sprint:
            raise ValueError("sprint or task_prefix with sprint marker is required")
        if not sprint.isdigit():
            raise ValueError("sprint must be numeric")
        if task_prefix and not SAFE_AUTOPILOT_ID.match(task_prefix):
            raise ValueError("task_prefix contains unsupported characters")
        dry_run = bool(payload.get("dry_run", True))
        if dry_run:
            result = preview_mission_registration(
                context.root,
                context.repository.config,
                sprint=sprint,
                task_prefix=task_prefix,
            )
        else:
            result = apply_mission_registration(
                context.root,
                context.repository.config,
                sprint=sprint,
                task_prefix=task_prefix,
            )
        context.repository.append_event(
            kind="task",
            source="lan-ui",
            level="info",
            message=(
                f"mission registration {'dry-run' if dry_run else 'apply'} "
                f"sprint={sprint} task_prefix={task_prefix or '*'} "
                f"registerable={result.get('counts', {}).get('registerable', 0)}"
            ),
        )
        return result

    def is_loopback_request(self) -> bool:
        """Return true when the browser connected from the local machine."""

        try:
            return is_loopback_host(str(self.client_address[0]))
        except (AttributeError, IndexError, TypeError):
            return is_loopback_host(self.bind_host)

    def serve_board_stream(self, context: "ProjectContext") -> None:
        """Stream compact board snapshots via SSE."""
        stream_board_snapshots(self, context)

    def serve_worker_stream(self, context: "ProjectContext", worker_id: str, *, include_hidden_thinking: bool = False) -> None:
        """Stream one worker's lifecycle, log, progress, write, and evidence events."""
        stream_worker_events(self, context, worker_id, include_hidden_thinking=include_hidden_thinking)

    def serve_stream(self, context: "ProjectContext") -> None:
        """Stream snapshots to the browser via SSE."""
        serve_snapshot_stream(self, context)

    def log_message(self, format: str, *args: object) -> None:
        """Keep request logs concise."""

        print(f"[monitor] {self.address_string()} {format % args}")
































def build_parser() -> argparse.ArgumentParser:
    """Create the CLI parser."""

    parser = argparse.ArgumentParser(description="Run the OrchX live monitor.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host.")
    parser.add_argument("--port", default=8765, type=int, help="Bind port.")
    parser.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parents[2]),
        help="Path to the OrchX project root.",
    )
    parser.add_argument(
        "--refresh-seconds",
        default=2,
        type=int,
        help="Snapshot push interval for SSE clients.",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Run the HTTP server."""

    parser = build_parser()
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    projects, default_project_id = build_project_contexts(root)
    if not projects:
        raise RuntimeError(f"No monitor projects found under {root}")
    repository = projects[default_project_id].repository
    OrchXRequestHandler.projects = projects
    OrchXRequestHandler.default_project_id = default_project_id
    OrchXRequestHandler.repository = repository
    OrchXRequestHandler.planner = projects[default_project_id].planner
    OrchXRequestHandler.dispatcher = projects[default_project_id].dispatcher
    OrchXRequestHandler.supervisor = projects[default_project_id].supervisor
    OrchXRequestHandler.refresh_seconds = args.refresh_seconds
    OrchXRequestHandler.bind_host = args.host
    OrchXRequestHandler.monitor_token = os.environ.get("ORCHX_MONITOR_TOKEN", "")
    OrchXRequestHandler.auth_required = str(config_get(repository.config, "monitor.auth_required", "auto"))
    OrchXRequestHandler.control_enabled = bool(config_get(repository.config, "monitor.control_enabled", True))

    server = ThreadingHTTPServer((args.host, args.port), OrchXRequestHandler)
    print(f"OrchX monitor listening on http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping OrchX monitor...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
