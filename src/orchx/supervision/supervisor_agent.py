"""Native Supervisor Agent orchestration for OrchX.

The supervisor agent is a policy and evidence layer above autopilot.  It does
not execute task work itself; it runs existing autopilot waves, summarizes
zero-trust evidence, optionally verifies the main worktree, and exposes safe
checkpoint/backup helpers for verified task output.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tarfile
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from uuid import uuid4

from orchx.config.workspace_map import discover_git_roots
from orchx.domains.supervision.acceptance_check import (
    task_is_browser_evidence_contract,
    task_requires_browser_evidence as acceptance_task_requires_browser_evidence,
)
from orchx.domains.supervision.waves import selected_verification_commands
from orchx.shared.common import as_list, config_get, resolve_path, resolve_workspace_path, safe_name
from orchx.state import StateRepository, has_evidence
from orchx.supervision.autopilot.control import load_latest_state as load_latest_autopilot_state
from orchx.supervision.autopilot.control import pid_is_running, request_stop
from orchx.supervision.autopilot.options import AutopilotOptions, now_iso, run_id_from_now
from orchx.supervision.autopilot.runner import AutopilotRunner
from orchx.supervision.autopilot.runtime import verification_env
from orchx.supervision.checkpoint import build_checkpoint_plan, commit_checkpoint_plan, load_tasks
from orchx.supervision.global_review import build_gate_result
from orchx.supervision.requirement_alignment import build_requirement_alignment_advisory
from orchx.domains.supervision.review import compact_command_output


SCREENSHOT_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}
REPORT_SUFFIXES = {".json", ".md", ".html", ".zip", ".trace"}
BACKUP_EXCLUDED_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "target",
    "coverage",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".e2e",
    ".logs",
    "logs",
    "tmp",
}
BACKUP_EXCLUDED_SUFFIXES = {
    ".tar",
    ".tar.gz",
    ".tgz",
    ".zip",
    ".db",
    ".db-shm",
    ".db-wal",
    ".sqlite",
    ".sqlite-shm",
    ".sqlite-wal",
    ".sqlite3",
    ".sqlite3-shm",
    ".sqlite3-wal",
}
PATH_RE = re.compile(r"(?P<path>(?:~|/|[A-Za-z0-9_.-])[\w@./:+~=-]*\.(?:png|jpe?g|webp|json|md|html|zip|trace))")


@dataclass(frozen=True, slots=True)
class SupervisorPolicy:
    """Decision policy for one supervisor run."""

    name: str = "careful"
    max_hours: float = 1.0
    parallel: int = 1
    stop_on: str = "critical"
    accept_blocked: bool = False
    require_browser_screenshots: bool = True
    main_worktree_verification: bool = True
    auto_checkpoint: bool = False
    auto_backup: bool = False
    allow_uncovered_checkpoint: bool = False
    checkpoint_apply: bool = False
    backup_profile: str = ""


@dataclass(frozen=True, slots=True)
class SupervisorRunOptions:
    """User-facing supervisor run options."""

    label: str = "supervisor"
    sprint: str = ""
    modules: list[str] = field(default_factory=list)
    task_ids: list[str] = field(default_factory=list)
    task_prefixes: list[str] = field(default_factory=list)
    max_waves: int = 1
    parallel: int = 1
    budget_hours: float = 1.0
    interval_seconds: float = 10.0
    allow_no_sandbox: bool = False
    skip_preflight: bool = False
    remote: bool = False
    provider: str = ""
    stop_on: str = "critical"
    git_cadence: str = "off"
    git_cadence_minutes: float = 60.0
    completion_policy: str = "stop"
    verification: str = "affected-tests"
    approval_mode: str = "hold"
    command_timeout: float = 600.0
    audit_log_lines: int = 120
    shadow_refresh: str = "wave"
    reuse_probe: bool = True
    positioning_docs: list[str] = field(default_factory=list)
    browser_smoke_commands: list[str] = field(default_factory=list)
    click_verifier_enabled: bool = True
    click_verifier_commands: list[str] = field(default_factory=list)
    dry_run: bool = False
    run_id: str = ""
    policy_name: str = "careful"
    auto_checkpoint: bool = False
    auto_backup: bool = False
    checkpoint_message: str = ""
    main_worktree_verification: str = "policy"


def resolve_supervisor_policy(
    name: str = "careful",
    *,
    budget_hours: float | None = None,
    parallel: int | None = None,
    stop_on: str | None = None,
    auto_checkpoint: bool | None = None,
    auto_backup: bool | None = None,
    main_worktree_verification: str = "policy",
    backup_profile: str = "",
) -> SupervisorPolicy:
    """Resolve a named policy with explicit CLI/API overrides."""

    normalized = str(name or "careful").strip().lower()
    presets: dict[str, SupervisorPolicy] = {
        "careful": SupervisorPolicy(name="careful", max_hours=1.0, parallel=1, stop_on="critical"),
        "balanced": SupervisorPolicy(name="balanced", max_hours=4.0, parallel=2, stop_on="critical"),
        "aggressive": SupervisorPolicy(name="aggressive", max_hours=8.0, parallel=3, stop_on="failure"),
    }
    base = presets.get(normalized)
    if base is None:
        raise ValueError(f"unknown supervisor policy: {name}")

    verification = base.main_worktree_verification
    if main_worktree_verification in {"on", "true", "1"}:
        verification = True
    elif main_worktree_verification in {"off", "false", "0"}:
        verification = False

    return SupervisorPolicy(
        name=base.name,
        max_hours=max(0.01, float(budget_hours if budget_hours is not None else base.max_hours)),
        parallel=max(1, int(parallel if parallel is not None else base.parallel)),
        stop_on=str(stop_on or base.stop_on),
        accept_blocked=base.accept_blocked,
        require_browser_screenshots=base.require_browser_screenshots,
        main_worktree_verification=verification,
        auto_checkpoint=bool(base.auto_checkpoint if auto_checkpoint is None else auto_checkpoint),
        auto_backup=bool(base.auto_backup if auto_backup is None else auto_backup),
        allow_uncovered_checkpoint=base.allow_uncovered_checkpoint,
        checkpoint_apply=base.checkpoint_apply,
        backup_profile=str(backup_profile or ""),
    )


class SupervisorRunner:
    """Run autopilot under a stricter supervisor policy envelope."""

    def __init__(self, root: Path, config: dict[str, Any], options: SupervisorRunOptions) -> None:
        self.root = root.resolve()
        self.config = config
        self.options = options
        self.repository = StateRepository(self.root)
        self.state_dir = resolve_path(self.root, config_get(config, "orchx.state_dir", "state"))
        self.supervisor_dir = self.state_dir / "supervisor"
        self.runs_dir = self.supervisor_dir / "runs"
        self.reports_dir = self.supervisor_dir / "reports"
        self.run_id = options.run_id or run_id_from_now(options.label or "supervisor")
        self.state_path = self.runs_dir / f"{self.run_id}.json"
        self.report_path = self.reports_dir / f"{self.run_id}.md"
        self.latest_path = self.supervisor_dir / "latest.json"
        self.policy = resolve_supervisor_policy(
            options.policy_name,
            budget_hours=options.budget_hours,
            parallel=options.parallel,
            stop_on=options.stop_on,
            auto_checkpoint=options.auto_checkpoint,
            auto_backup=options.auto_backup,
            main_worktree_verification=options.main_worktree_verification,
        )
        self.state: dict[str, Any] = {
            "run_id": self.run_id,
            "label": options.label,
            "status": "starting",
            "phase": "taskcard_check",
            "started_at": now_iso(),
            "updated_at": now_iso(),
            "pid": os.getpid(),
            "root": str(self.root),
            "policy": asdict(self.policy),
            "longrun": {
                "git_cadence": str(options.git_cadence or "off"),
                "git_cadence_minutes": max(1.0, float(options.git_cadence_minutes or 60.0)),
                "completion_policy": str(options.completion_policy or "stop"),
            },
            "task_ids": [],
            "autopilot": {},
            "taskcard_check": {},
            "evidence_digest": {},
            "main_worktree_verification": {},
            "checkpoint": {},
            "backup": {},
            "requirement_alignment_advisory": build_requirement_alignment_advisory(config),
            "stop_reason": "",
            "report_path": str(self.report_path),
        }

    def run(self) -> dict[str, Any]:
        interrupted_reason = ""
        old_sigterm = signal.getsignal(signal.SIGTERM)
        old_sigint = signal.getsignal(signal.SIGINT)

        def _handle_signal(signum: int, _frame: Any) -> None:
            nonlocal interrupted_reason
            interrupted_reason = f"signal_{signum}"
            raise KeyboardInterrupt(interrupted_reason)

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        try:
            return self._run_once()
        except KeyboardInterrupt:
            self._finalize("stop_requested" if self._should_stop() else interrupted_reason or "interrupted", status="stopped")
            self._write_report()
            return dict(self.state)
        except Exception as exc:  # noqa: BLE001 - unattended supervisor must record terminal truth
            self._finalize(f"{type(exc).__name__}: {exc}", status="failed")
            self._write_report()
            raise
        finally:
            signal.signal(signal.SIGTERM, old_sigterm)
            signal.signal(signal.SIGINT, old_sigint)
            if str(self.state.get("status") or "") in {"starting", "running"}:
                self._finalize(interrupted_reason or "runner_exited_without_terminal_state", status="stopped")
                self._write_report()

    def _run_once(self) -> dict[str, Any]:
        self._ensure_dirs()
        self._save()
        selected = select_task_ids(
            self.root,
            self.config,
            task_ids=self.options.task_ids,
            task_prefixes=self.options.task_prefixes,
            sprint=self.options.sprint,
            modules=self.options.modules,
        )
        self.state["task_ids"] = selected
        self.state["taskcard_check"] = build_taskcard_check(self.repository, selected)
        self.state["phase"] = "autopilot"
        self.state["status"] = "running"
        self._save()
        if self._should_stop():
            self._finalize("stop_requested", status="stopped")
            self._write_report()
            return dict(self.state)

        autopilot_state = AutopilotRunner(
            self.root,
            self.config,
            self._autopilot_options(),
        ).run()
        selected = [str(item) for item in autopilot_state.get("task_ids") or selected]
        self.state["task_ids"] = selected
        self.state["autopilot"] = summarize_autopilot_state(autopilot_state)
        self.state["phase"] = "evidence_digest"
        self._save()

        tasks = load_tasks(self.root, str(self.state_dir))
        digest = build_evidence_digest(self.root, self.config, tasks, selected, autopilot_state)
        self.state["evidence_digest"] = digest
        self.state["phase"] = "main_worktree_verification"
        self._save()

        verification = (
            run_main_worktree_verification(
                self.root,
                self.config,
                tasks,
                selected,
                timeout=self.options.command_timeout,
                should_stop=self._should_stop,
            )
            if self.policy.main_worktree_verification and not self.options.dry_run
            else {"status": "skipped", "reason": "disabled_by_policy_or_dry_run", "commands": []}
        )
        self.state["main_worktree_verification"] = verification
        self.state["phase"] = "checkpoint"
        self._save()
        if self._should_stop():
            self._finalize("stop_requested", status="stopped")
            self._write_report()
            return dict(self.state)

        checkpoint = build_supervisor_checkpoint(
            self.root,
            self.config,
            selected,
            message=self.options.checkpoint_message or f"checkpoint: supervisor {self.run_id}",
            apply=self.policy.auto_checkpoint and self.policy.checkpoint_apply,
            allow_uncovered=self.policy.allow_uncovered_checkpoint,
        )
        self.state["checkpoint"] = checkpoint
        self.state["phase"] = "backup"
        self._save()

        if self.policy.auto_backup and checkpoint.get("status") in {"ready", "dry_run", "committed"}:
            self.state["backup"] = create_source_backup(self.root, self.config, profile=self.policy.backup_profile)
        else:
            self.state["backup"] = {"status": "skipped", "reason": "auto_backup_disabled"}

        self.state["phase"] = "finished"
        self.state["status"] = supervisor_completion_status(self.policy, autopilot_state, digest, verification)
        self.state["stop_reason"] = supervisor_stop_reason(autopilot_state, digest, verification)
        self.state["finished_at"] = now_iso()
        self.state["pid_running"] = False
        self.state.pop("active_wave", None)
        self._save()
        self._write_report()
        return dict(self.state)

    def _should_stop(self) -> bool:
        stop_path = self.supervisor_dir / "stop.json"
        try:
            payload = json.loads(stop_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict):
            return False
        target_run = str(payload.get("run_id") or "")
        if target_run and target_run != self.run_id:
            return False
        requested_at = str(payload.get("requested_at") or "")
        started_at = str(self.state.get("started_at") or "")
        if requested_at and started_at and requested_at < started_at:
            return False
        if not payload.get("consumed_at"):
            payload["consumed_at"] = now_iso()
            payload["consumed_by"] = self.run_id
            try:
                stop_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
        return str(payload.get("status") or "") == "stop_requested"

    def _finalize(self, reason: str, *, status: str) -> None:
        terminal_at = now_iso()
        self.state["status"] = status
        self.state["phase"] = "finished" if status in {"completed", "failed"} else str(self.state.get("phase") or "stopped")
        self.state["stop_reason"] = str(reason or self.state.get("stop_reason") or status)
        self.state["finished_at"] = terminal_at
        if status == "stopped":
            self.state["stopped_at"] = terminal_at
            self.state["stop_request_id"] = self._latest_stop_request_id()
        self.state["pid_running"] = False
        self.state.pop("active_wave", None)
        self._save()

    def _latest_stop_request_id(self) -> str:
        try:
            payload = json.loads((self.supervisor_dir / "stop.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return ""
        return str(payload.get("request_id") or "") if isinstance(payload, dict) else ""

    def _autopilot_options(self) -> AutopilotOptions:
        return AutopilotOptions(
            label=f"autopilot-for-{self.run_id}",
            sprint=self.options.sprint,
            modules=list(self.options.modules),
            task_ids=list(self.options.task_ids),
            task_prefixes=list(self.options.task_prefixes),
            max_waves=max(1, int(self.options.max_waves)),
            parallel=max(1, int(self.policy.parallel)),
            budget_hours=max(0.01, float(self.policy.max_hours)),
            interval_seconds=max(0.0, float(self.options.interval_seconds)),
            allow_no_sandbox=bool(self.options.allow_no_sandbox),
            skip_preflight=bool(self.options.skip_preflight),
            remote=bool(self.options.remote),
            provider=str(self.options.provider or ""),
            stop_on=self.policy.stop_on,
            git_cadence=str(self.options.git_cadence or "off"),
            git_cadence_minutes=max(1.0, float(self.options.git_cadence_minutes or 60.0)),
            completion_policy=str(self.options.completion_policy or "stop"),
            verification=self.options.verification,
            approval_mode=self.options.approval_mode,
            command_timeout=max(1.0, float(self.options.command_timeout)),
            audit_log_lines=max(1, int(self.options.audit_log_lines)),
            shadow_refresh=self.options.shadow_refresh,
            reuse_probe=bool(self.options.reuse_probe),
            positioning_docs=list(self.options.positioning_docs),
            browser_smoke_commands=list(self.options.browser_smoke_commands),
            click_verifier_enabled=bool(self.options.click_verifier_enabled),
            click_verifier_commands=list(self.options.click_verifier_commands),
            dry_run=bool(self.options.dry_run),
        )

    def _ensure_dirs(self) -> None:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)

    def _save(self) -> None:
        self.state["updated_at"] = now_iso()
        self.state_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        self.latest_path.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")

    def _write_report(self) -> None:
        self.report_path.write_text(render_supervisor_report(self.state), encoding="utf-8")


def select_task_ids(
    root: Path,
    config: dict[str, Any],
    *,
    task_ids: list[str] | tuple[str, ...] = (),
    task_prefixes: list[str] | tuple[str, ...] = (),
    sprint: str = "",
    modules: list[str] | tuple[str, ...] = (),
) -> list[str]:
    """Resolve explicit ids, sprint modules, and prefixes against tasks.json."""

    tasks = load_tasks(root)
    selected: list[str] = []
    for value in list(task_ids) + list(modules):
        text = str(value or "").strip()
        if text and text not in selected:
            selected.append(text)
    sprint_key = f"sprint_{sprint}" if sprint else ""
    sprint_values = config_get(config, f"sprint_modules.{sprint_key}", []) if sprint_key else []
    for value in as_list(sprint_values):
        if value in tasks and value not in selected:
            selected.append(value)
    for prefix in task_prefixes:
        text = str(prefix or "").strip()
        if not text:
            continue
        for task_id in sorted(tasks):
            if task_id.startswith(text) and task_id not in selected:
                selected.append(task_id)
    if not selected:
        selected = [
            task_id
            for task_id, task in tasks.items()
            if str(task.get("status") or "") in {"ready", "pending", "review", "in_progress", "claimed"}
        ]
    return selected


def build_taskcard_check(repository: StateRepository, task_ids: list[str]) -> dict[str, Any]:
    findings: list[dict[str, str]] = []
    for task_id in task_ids:
        task = repository.get_task(task_id)
        if not task:
            findings.append({"task_id": task_id, "severity": "critical", "message": "task not found"})
            continue
        if not as_list(task.get("write_scope")):
            findings.append({"task_id": task_id, "severity": "critical", "message": "missing write_scope"})
        if not as_list(task.get("acceptance")):
            findings.append({"task_id": task_id, "severity": "warning", "message": "missing acceptance"})
    return {
        "status": "ok" if not [item for item in findings if item["severity"] == "critical"] else "failed",
        "task_count": len(task_ids),
        "findings": findings,
    }


def build_evidence_digest(
    root: Path,
    config: dict[str, Any],
    tasks: dict[str, dict[str, Any]],
    task_ids: list[str],
    autopilot_state: dict[str, Any],
) -> dict[str, Any]:
    artifacts: list[dict[str, Any]] = []
    changed_paths = changed_paths_from_autopilot(autopilot_state)
    recursive_artifacts = artifact_refs_from_object(autopilot_state)
    artifacts.extend(recursive_artifacts)

    task_results = []
    for task_id in task_ids:
        task = tasks.get(task_id, {})
        task_artifacts = artifact_refs_from_object(task)
        artifacts.extend(task_artifacts)
        evidence = normalize_evidence(task.get("evidence"))
        status = str(task.get("status") or "")
        verify = str(task.get("verify_status") or "")
        blocked_reason = str(task.get("blocked_reason") or task.get("changes_requested_reason") or "")
        task_changed_paths = changed_paths.get(task_id, [])
        task_results.append(
            {
                "task_id": task_id,
                "status": status,
                "verify_status": verify,
                "has_evidence": has_evidence(task.get("evidence")),
                "evidence_count": len(evidence),
                "has_command_evidence": has_command_evidence(evidence),
                "has_screenshot": bool([item for item in task_artifacts if item.get("kind") == "screenshot"]),
                "has_report": bool([item for item in task_artifacts if item.get("kind") in {"report", "trace"}]),
                "changed_paths": task_changed_paths,
                "blocked_reason": blocked_reason,
                "completion_ok": task_completion_ok(task),
                "browser_evidence_required": task_requires_browser_evidence(task_id, task),
            }
        )

    deduped = dedupe_artifacts(root, artifacts)
    return {
        "status": "ok" if all(item["completion_ok"] for item in task_results) else "incomplete",
        "generated_at": now_iso(),
        "summary": {
            "task_count": len(task_results),
            "completed_tasks": sum(1 for item in task_results if item["completion_ok"]),
            "artifact_count": len(deduped),
            "screenshot_count": sum(1 for item in deduped if item["kind"] == "screenshot"),
            "report_count": sum(1 for item in deduped if item["kind"] in {"report", "trace"}),
            "changed_path_count": sum(len(item["changed_paths"]) for item in task_results),
        },
        "tasks": task_results,
        "artifacts": deduped[:200],
    }


def run_main_worktree_verification(
    root: Path,
    config: dict[str, Any],
    tasks: dict[str, dict[str, Any]],
    task_ids: list[str],
    *,
    timeout: float = 600.0,
    should_stop: Any | None = None,
) -> dict[str, Any]:
    workspace = resolve_workspace_path(root, config, "workspace.target")
    commands: list[str] = []
    for task_id in task_ids:
        task = tasks.get(task_id, {})
        if not task_completion_ok(task):
            continue
        for command in selected_verification_commands(task.get("affected_tests") or []):
            if command not in commands:
                commands.append(command)
    results: list[dict[str, Any]] = []
    for command in commands:
        if should_stop is not None:
            try:
                if should_stop():
                    results.append({"command": command, "exit_code": 130, "output_tail": "stop requested before verification command"})
                    break
            except Exception:
                pass
        completed = subprocess.run(
            command,
            cwd=workspace,
            shell=True,
            text=True,
            capture_output=True,
            timeout=max(1.0, float(timeout)),
            check=False,
            env=verification_env(root),
        )
        results.append(
            {
                "command": command,
                "exit_code": completed.returncode,
                "output_tail": compact_command_output(completed.stdout, completed.stderr),
            }
        )
    if not results:
        return {"status": "skipped", "reason": "no_runnable_affected_tests", "commands": []}
    return {
        "status": "ok" if all(int(item.get("exit_code") or 0) == 0 for item in results) else "failed",
        "commands": results,
    }


def build_supervisor_checkpoint(
    root: Path,
    config: dict[str, Any],
    task_ids: list[str],
    *,
    message: str,
    apply: bool = False,
    allow_uncovered: bool = False,
    repo_filter: str = "",
) -> dict[str, Any]:
    plan = build_checkpoint_plan(root, config, load_tasks(root), task_ids=task_ids, repo_filter=repo_filter)
    global_gate = build_gate_result(root, config)
    plan["global_review"] = global_gate
    summary = plan.get("summary") or {}
    ready = bool(summary.get("checkpoint_ready")) or bool(allow_uncovered and int(summary.get("covered_files") or 0) > 0)
    payload: dict[str, Any] = {
        "status": "ready" if ready else "blocked",
        "apply": bool(apply),
        "allow_uncovered": bool(allow_uncovered),
        "message": message,
        "plan": plan,
        "results": [],
    }
    if global_gate.get("blocking"):
        payload["status"] = "blocked"
        payload["reason"] = "global-review gate is blocking checkpoint"
        return payload
    if not ready:
        payload["reason"] = "checkpoint plan has uncovered or active-blocked files"
        return payload
    if apply and global_gate.get("ack_required"):
        acknowledgment = {
            "actor": "supervisor",
            "reason": str(global_gate.get("ack_reason") or "global_review_report_only_warning"),
            "blocking_count": int(global_gate.get("blocking_count") or 0),
            "mode": str(global_gate.get("mode") or ""),
        }
        StateRepository(root).append_event(
            kind="global_review",
            source="supervisor",
            level="warning",
            message=(
                "supervisor checkpoint acknowledged global-review report_only findings "
                f"count={acknowledgment['blocking_count']}"
            ),
        )
        plan["global_review_acknowledgment"] = acknowledgment
    results = commit_checkpoint_plan(plan, message=message, dry_run=not apply)
    payload["results"] = [asdict(item) for item in results]
    if apply:
        payload["status"] = "committed" if all(item.status == "committed" for item in results) else "failed"
    else:
        payload["status"] = "dry_run"
    return payload


def create_source_backup(
    root: Path,
    config: dict[str, Any],
    *,
    profile: str = "",
    output_dir: str = "",
    source_root: str = "",
) -> dict[str, Any]:
    source = resolve_path(root, source_root) if source_root else resolve_path(root, config_get(config, "workspace.root", "."))
    source = source.resolve()
    if not source.exists():
        raise ValueError(f"backup source does not exist: {source}")
    backup_root = resolve_path(root, output_dir or "state/backups")
    backup_root.mkdir(parents=True, exist_ok=True)
    profile_id = safe_name(profile or str(config_get(config, "profile.id", "") or source.name))
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup_path = backup_root / f"{profile_id}-source-cold-backup-{stamp}.tar.gz"
    base = source.parent
    file_count = 0
    with tarfile.open(backup_path, "w:gz") as tar:
        for path in sorted(source.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(source)
            if backup_path_should_exclude(rel):
                continue
            tar.add(path, arcname=str(path.relative_to(base)))
            file_count += 1
    return {
        "status": "created",
        "path": str(backup_path),
        "source_root": str(source),
        "file_count": file_count,
        "size_bytes": backup_path.stat().st_size,
        "excluded_path_check": backup_excluded_path_check(backup_path),
    }


def backup_path_should_exclude(rel: Path) -> bool:
    parts = [part for part in rel.parts if part]
    lowered = [part.lower() for part in parts]
    if any(part in BACKUP_EXCLUDED_DIR_NAMES for part in lowered):
        return True
    joined = PurePosixPath(*lowered).as_posix() if lowered else ""
    if "storage/internal" in joined or "storage/system/media" in joined or "storage/tmp" in joined:
        return True
    name = rel.name.lower()
    return any(name.endswith(suffix) for suffix in BACKUP_EXCLUDED_SUFFIXES)


def backup_excluded_path_check(backup_path: Path) -> str:
    with tarfile.open(backup_path, "r:gz") as tar:
        for member in tar.getmembers():
            if backup_path_should_exclude(Path(member.name)):
                return "failed"
    return "passed"


def load_latest_supervisor_state(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    path = resolve_path(root, config_get(config, "orchx.state_dir", "state")) / "supervisor/latest.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def request_supervisor_stop(root: Path, config: dict[str, Any], *, reason: str = "") -> dict[str, Any]:
    state = load_latest_supervisor_state(root, config)
    task_ids = [str(item) for item in state.get("task_ids") or []]
    payload = {
        "status": "stop_requested",
        "request_id": f"supervisor-stop-{uuid4().hex[:12]}",
        "run_id": str(state.get("run_id") or ""),
        "target_pid": state.get("pid"),
        "task_ids": task_ids,
        "attempts": {},
        "reason": str(reason or "operator_requested"),
        "requested_at": now_iso(),
        "requestor_pid": os.getpid(),
        "consumed_at": "",
    }
    tasks = StateRepository(root).task_map()
    for task_id in task_ids:
        task = tasks.get(task_id) if isinstance(tasks.get(task_id), dict) else {}
        payload["attempts"][task_id] = task.get("attempt", "")
    stop_path = resolve_path(root, config_get(config, "orchx.state_dir", "state")) / "supervisor/stop.json"
    stop_path.parent.mkdir(parents=True, exist_ok=True)
    stop_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    autopilot = state.get("autopilot") if isinstance(state.get("autopilot"), dict) else {}
    autopilot_run_id = str(autopilot.get("run_id") or "")
    if autopilot_run_id:
        payload["autopilot_stop"] = request_stop(root, config, autopilot_run_id)
    else:
        latest = load_latest_autopilot_state(root, config)
        if latest.get("run_id"):
            payload["autopilot_stop"] = request_stop(root, config, str(latest.get("run_id") or ""))
    return payload


def supervisor_status(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    state = load_latest_supervisor_state(root, config)
    if not state:
        return {"running": False, "status": "none"}
    pid_running = pid_is_running(state.get("pid"))
    raw_status = str(state.get("status") or "")
    running = pid_running and raw_status in {"starting", "running"}
    if raw_status in {"starting", "running"} and not pid_running:
        terminal_at = now_iso()
        state["status"] = "stopped"
        state["pid_running"] = False
        state["stale_reason"] = "pid_not_running"
        state["finished_at"] = state.get("finished_at") or terminal_at
        state["stopped_at"] = state.get("stopped_at") or terminal_at
        state["updated_at"] = terminal_at
        supervisor_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state")) / "supervisor"
        run_id = str(state.get("run_id") or "")
        try:
            (supervisor_dir / "latest.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            if run_id:
                (supervisor_dir / "runs" / f"{run_id}.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass
    return {**state, "running": bool(running), "pid_running": pid_running}


def summarize_autopilot_state(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "run_id": str(state.get("run_id") or ""),
        "status": str(state.get("status") or ""),
        "stop_reason": str(state.get("stop_reason") or ""),
        "started_at": str(state.get("started_at") or ""),
        "updated_at": str(state.get("updated_at") or ""),
        "report_path": str(state.get("report_path") or ""),
        "task_ids": [str(item) for item in state.get("task_ids") or []],
        "waves": len(state.get("waves") or []),
    }


def supervisor_completion_status(
    policy: SupervisorPolicy,
    autopilot_state: dict[str, Any],
    digest: dict[str, Any],
    verification: dict[str, Any],
) -> str:
    if str(autopilot_state.get("status") or "") == "failed":
        return "failed"
    if str(digest.get("status") or "") != "ok":
        return "needs_attention"
    if str(verification.get("status") or "") == "failed":
        return "needs_attention"
    if not policy.accept_blocked:
        for task in digest.get("tasks") or []:
            if str(task.get("status") or "") == "blocked" or str(task.get("verify_status") or "").startswith("blocked"):
                return "needs_attention"
    if policy.require_browser_screenshots:
        for task in digest.get("tasks") or []:
            if task.get("browser_evidence_required") and not (task.get("has_screenshot") or task.get("has_report")):
                return "needs_attention"
    return "completed"


def supervisor_stop_reason(autopilot_state: dict[str, Any], digest: dict[str, Any], verification: dict[str, Any]) -> str:
    autopilot_reason = str(autopilot_state.get("stop_reason") or "").strip()
    details: list[str] = []
    if str(verification.get("status") or "") == "failed":
        details.append("main_worktree_verification_failed")
    if str(digest.get("status") or "") != "ok":
        details.append("evidence_incomplete")
    if autopilot_reason and autopilot_reason != "completed":
        return ":".join([autopilot_reason, *details]) if details else autopilot_reason
    if details:
        return details[0]
    return autopilot_reason or "completed"


def render_supervisor_report(state: dict[str, Any]) -> str:
    digest = state.get("evidence_digest") if isinstance(state.get("evidence_digest"), dict) else {}
    summary = digest.get("summary") if isinstance(digest.get("summary"), dict) else {}
    longrun = state.get("longrun") if isinstance(state.get("longrun"), dict) else {}
    lines = [
        f"# Supervisor Run `{state.get('run_id', '')}`",
        "",
        f"- status: `{state.get('status', '')}`",
        f"- phase: `{state.get('phase', '')}`",
        f"- stop_reason: `{state.get('stop_reason', '')}`",
        f"- policy: `{(state.get('policy') or {}).get('name', '')}` stop_on=`{(state.get('policy') or {}).get('stop_on', '')}`",
        f"- longrun: git_cadence=`{longrun.get('git_cadence', 'off')}` completion_policy=`{longrun.get('completion_policy', 'stop')}`",
        f"- tasks: `{len(state.get('task_ids') or [])}`",
        f"- artifacts: `{summary.get('artifact_count', 0)}` screenshots=`{summary.get('screenshot_count', 0)}` reports=`{summary.get('report_count', 0)}`",
        "",
        "## Tasks",
        "",
    ]
    for task in digest.get("tasks") or []:
        lines.append(
            "- `{task}` status=`{status}` verify=`{verify}` evidence=`{evidence}` command=`{command}` screenshot=`{screenshot}` changed=`{changed}`".format(
                task=task.get("task_id", ""),
                status=task.get("status", ""),
                verify=task.get("verify_status", ""),
                evidence=task.get("has_evidence", False),
                command=task.get("has_command_evidence", False),
                screenshot=task.get("has_screenshot", False),
                changed=len(task.get("changed_paths") or []),
            )
        )
    lines.extend(["", "## Main Worktree Verification", ""])
    verification = state.get("main_worktree_verification") if isinstance(state.get("main_worktree_verification"), dict) else {}
    lines.append(f"- status: `{verification.get('status', '')}` reason: `{verification.get('reason', '')}`")
    for item in verification.get("commands") or []:
        if isinstance(item, dict):
            lines.append(f"- `{item.get('command', '')}` exit=`{item.get('exit_code', '')}`")
    lines.extend(["", "## Checkpoint", ""])
    checkpoint = state.get("checkpoint") if isinstance(state.get("checkpoint"), dict) else {}
    checkpoint_summary = ((checkpoint.get("plan") or {}).get("summary") or {}) if isinstance(checkpoint.get("plan"), dict) else {}
    lines.append(
        "- status: `{}` covered=`{}` uncovered=`{}` active=`{}`".format(
            checkpoint.get("status", ""),
            checkpoint_summary.get("covered_files", 0),
            checkpoint_summary.get("uncovered_files", 0),
            checkpoint_summary.get("active_blocked_files", 0),
        )
    )
    advisory = state.get("requirement_alignment_advisory") if isinstance(state.get("requirement_alignment_advisory"), dict) else {}
    lines.extend(["", "## Requirement Alignment Advisory", ""])
    lines.append(
        "- status: `{}` mode: `{}` blocking: `{}` provider: `{}`".format(
            advisory.get("status", "advisory"),
            advisory.get("mode", "static_checklist"),
            advisory.get("blocking", False),
            advisory.get("provider_id", ""),
        )
    )
    for item in advisory.get("checklist") or []:
        lines.append(f"- {item}")
    style = advisory.get("engineering_style") if isinstance(advisory.get("engineering_style"), dict) else {}
    if style.get("enabled", True):
        lines.extend(["", "## Engineering Style Advisory", ""])
        lines.append(f"- source: `{style.get('source', '')}` blocking: `{style.get('blocking', False)}`")
        for item in style.get("principles") or []:
            if isinstance(item, dict):
                lines.append(f"- `{item.get('id', '')}` {item.get('reminder', '')}")
            else:
                lines.append(f"- {item}")
        for item in (style.get("checklist") or [])[:4]:
            lines.append(f"- check: {item}")
    backup = state.get("backup") if isinstance(state.get("backup"), dict) else {}
    lines.extend(["", "## Backup", "", f"- status: `{backup.get('status', '')}` path: `{backup.get('path', '')}`"])
    return "\n".join(lines) + "\n"


def task_completion_ok(task: dict[str, Any]) -> bool:
    return (
        str(task.get("status") or "") in {"verified", "merged"}
        and str(task.get("verify_status") or "") in {"verified", "pass"}
        and has_evidence(task.get("evidence"))
    )


def task_requires_browser_evidence(task_id: str, task: dict[str, Any]) -> bool:
    if task_is_browser_evidence_contract(task):
        return False
    if acceptance_task_requires_browser_evidence(task):
        return True
    text = " ".join(
        [
            task_id,
            str(task.get("lane") or ""),
            str(task.get("goal") or ""),
            " ".join(as_list(task.get("acceptance"))),
            " ".join(as_list(task.get("affected_tests"))),
        ]
    ).lower()
    return any(token in text for token in ("browser", "click", "screenshot", "playwright", "headed", "ui gate"))


def normalize_evidence(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    return []


def has_command_evidence(evidence: list[str]) -> bool:
    text = "\n".join(evidence).lower()
    return any(token in text for token in ("pytest", "npm run", "node --check", "npx", "pnpm", "yarn", "exit 0", "passed", "通过"))


def artifact_refs_from_object(value: Any) -> list[dict[str, Any]]:
    artifacts: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for item in value.values():
            artifacts.extend(artifact_refs_from_object(item))
    elif isinstance(value, list):
        for item in value:
            artifacts.extend(artifact_refs_from_object(item))
    elif isinstance(value, str):
        for match in PATH_RE.finditer(value):
            artifacts.append(artifact_from_path(match.group("path")))
    return artifacts


def artifact_from_path(path: str) -> dict[str, Any]:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in SCREENSHOT_SUFFIXES:
        kind = "screenshot"
    elif suffix == ".trace":
        kind = "trace"
    elif suffix in REPORT_SUFFIXES:
        kind = "report"
    else:
        kind = "artifact"
    return {"kind": kind, "path": path, "status": "referenced"}


def dedupe_artifacts(root: Path, artifacts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set()
    out = []
    for artifact in artifacts:
        path = str(artifact.get("path") or "").strip()
        kind = str(artifact.get("kind") or "artifact")
        if not path:
            continue
        key = (kind, path)
        if key in seen:
            continue
        seen.add(key)
        exists = artifact_path_exists(root, path)
        out.append({**artifact, "exists": exists})
    return out


def artifact_path_exists(root: Path, path_text: str) -> bool:
    path = Path(path_text).expanduser()
    if not path.is_absolute():
        path = root / path
    try:
        return path.exists()
    except OSError:
        return False


def changed_paths_from_autopilot(state: dict[str, Any]) -> dict[str, list[str]]:
    changed: dict[str, list[str]] = {}
    for wave in state.get("waves") or []:
        if not isinstance(wave, dict):
            continue
        delta = wave.get("write_scope_delta") if isinstance(wave.get("write_scope_delta"), dict) else {}
        tasks = delta.get("tasks") if isinstance(delta.get("tasks"), dict) else {}
        for task_id, task_delta in tasks.items():
            if not isinstance(task_delta, dict):
                continue
            for item in task_delta.get("changes") or []:
                if not isinstance(item, dict):
                    continue
                path = str(item.get("path") or "")
                if path and path not in changed.setdefault(str(task_id), []):
                    changed[str(task_id)].append(path)
    return changed
