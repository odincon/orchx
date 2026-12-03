"""CLI-level unattended supervisor loop for OrchX.

This module is intentionally project-neutral. It reads task cards and config,
dispatches ordinary OrchX workers, audits review tasks, records supervisor
evidence, and writes a resumable run report under ``state/autopilot``.
"""

from __future__ import annotations

import json
import os
import re
import signal
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from orchx.supervision.audit import build_audit_report
from orchx.supervision.autopilot.gates import (
    build_verification_preflight,
    build_reuse_probe,
    git_snapshot,
    positioning_snapshot,
    refresh_shadow_index,
    run_browser_smoke_commands,
    run_click_verifier_agent,
)
from orchx.shared.common import autonomous_governance, config_get, resolve_path, resolve_workspace_path, safe_name
from orchx.supervision.autopilot.control import (
    load_latest_state,
    pid_is_running,
    request_stop,
    start_detached,
    terminate_latest,
    write_autopilot_state,
)
from orchx.supervision.autopilot.options import (
    AutopilotOptions,
    DEFAULT_MAX_SAME_REASON_CHANGES,
    DONE_STATUSES,
    READY_STATUSES,
    REVIEW_STATUSES,
    RUNNING_STATUSES,
    autopilot_run_has_failed_gate,
    now_iso,
    run_id_from_now,
)
from orchx.planning.mission_bundle import ensure_sprint_mission
from orchx.planning.lane_plan import select_safe_wave
from orchx.execution.packets import collect_audit_logs, resolve_audit_workspace, sprint_modules
from orchx.supervision.parallel_safety import effective_worker_parallel, parallel_safety_record
from orchx.execution.preflight import (
    build_autonomous_dispatch_preflight_result,
    build_preflight_result,
    codex_allows_no_sandbox,
)
from orchx.execution.worker_provider import resolve_worker_provider
from orchx.execution.worker_receipts import load_bugfix_receipt
from orchx.planning.scope_preflight import build_scope_path_preflight
from orchx.supervision.patch_shape import audit_patch_shape, write_patch_shape_report
from orchx.supervision.stage_audit import build_stage_audit
from orchx.supervision.change_request_repair import run_change_request_repair_gate, task_in_change_request_repair_mode
from orchx.state import DONE_DEPENDENCY_STATUSES, DONE_VERIFY_STATUSES, StateRepository, has_evidence
from orchx.execution.worker_stream import build_task_progress_gate
from orchx.domains.supervision.dependencies import (
    dependency_block_reason,
    dependency_blocker_is_terminal,
    dependency_blockers,
)
from orchx.domains.supervision.outcomes import build_task_outcome_gate, outcome_gate_failure_reason
from orchx.domains.supervision.acceptance_check import (
    pre_approval_check,
    task_is_docs_only,
    task_requires_browser_evidence,
)
from orchx.domains.supervision.review import (
    audit_is_critical,
    audit_reason,
    compact_audit,
    compact_command_output,
    complete_review,
    config_flag,
    new_review_record,
    normalize_review_reason,
    progress_gate_failure_reason,
    ReviewDecision,
    structural_audit_block_reason,
    verification_preflight_reason,
)
from orchx.execution.isolated_workspace import load_metadata as load_isolated_metadata
from orchx.execution.run_capsule import current_attempt, evidence_root, run_root
from orchx.domains.supervision.stop_summary import (
    render_stop_summary_markdown,
    stop_next_action,
    stop_summary_command_outcomes,
    stop_summary_outcome_gates,
    stop_summary_write_attribution,
)
from orchx.domains.supervision.waves import (
    as_list,
    diff_write_scope_snapshot,
    selected_verification_commands,
    write_scope_snapshot_for_task,
)
from orchx.planning.task_cards import find_task_payload
from orchx.supervision.checkpoint import build_checkpoint_plan
from orchx.supervision.autopilot.report import render_report
from orchx.supervision.autopilot.runtime import (
    click_verifier_env,
    dispatch_preflight_modes,
    reconcile_finished_worker_artifacts,
    reconcile_stale_running_tasks,
    run_worker_commands,
    verification_env,
)


def _load_json_or_blocked(path: Path, *, missing_ok: bool = True, blocked_reason: str = "json_invalid") -> dict[str, Any] | None:
    if not path.exists():
        return None if missing_ok else {"status": "blocked", "blocked_reason": "missing", "path": str(path)}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"status": "blocked", "blocked_reason": f"{blocked_reason}:{exc.__class__.__name__}", "path": str(path)}
    return payload if isinstance(payload, dict) else {"status": "blocked", "blocked_reason": "json_not_object", "path": str(path)}


def run_with_timeout(callback: Any, timeout_seconds: float) -> Any:
    """Run one probe with a POSIX deadline in the supervisor process."""

    timeout = max(0.1, float(timeout_seconds))
    try:
        previous = signal.getsignal(signal.SIGALRM)

        def alarm_handler(_signum: int, _frame: Any) -> None:
            raise TimeoutError(f"probe exceeded {timeout:g}s")

        signal.signal(signal.SIGALRM, alarm_handler)
        signal.setitimer(signal.ITIMER_REAL, timeout)
    except (AttributeError, ValueError):
        return callback()
    try:
        return callback()
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def load_worker_run_receipt(root: Path, task_id: str, task: dict[str, Any]) -> dict[str, Any] | None:
    attempt = current_attempt(task)
    return _load_json_or_blocked(run_root(root, task_id, attempt) / "run_receipt.json", blocked_reason="run_receipt_invalid")


def load_worker_artifact_manifest(root: Path, task_id: str, task: dict[str, Any]) -> dict[str, Any] | None:
    attempt = current_attempt(task)
    return _load_json_or_blocked(
        evidence_root(root, task_id, attempt) / "artifact_manifest.json",
        blocked_reason="artifact_manifest_invalid",
    )


def load_worker_sync_back_receipt(root: Path, task_id: str, task: dict[str, Any]) -> dict[str, Any] | None:
    attempt = current_attempt(task)
    return _load_json_or_blocked(
        run_root(root, task_id, attempt) / "sync_back_receipt.json",
        blocked_reason="sync_back_receipt_invalid",
    )


def task_is_planning_only(task: dict[str, Any]) -> bool:
    """Return true for generated planning records that must not consume workers."""

    dispatch_policy = str(task.get("dispatch_policy") or "").strip().lower()
    return bool(task.get("planning_only")) or dispatch_policy in {"planning-only", "planning_only", "manual-only"}


class AutopilotRunner:
    """Run a bounded supervisor loop that survives UI disconnects."""

    def __init__(self, root: Path, config: dict[str, Any], options: AutopilotOptions) -> None:
        self.root = root
        self.config = config
        self.options = options
        self.repository = StateRepository(root)
        self.state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
        self.autopilot_dir = self.state_dir / "autopilot"
        self.runs_dir = self.autopilot_dir / "runs"
        self.reports_dir = self.autopilot_dir / "reports"
        self.stop_summaries_dir = self.autopilot_dir / "stop-summaries"
        self.run_id = options.run_id or run_id_from_now(options.label)
        self.artifact_dir = self.runs_dir / self.run_id
        self.log_dir = resolve_path(root, config_get(config, "logging.dir", "state/logs"))
        self.workspace = resolve_workspace_path(root, config, "workspace.target")
        configured_browser_smoke = config_get(config, "autopilot.browser_smoke_commands", [])
        self.browser_smoke_commands = list(options.browser_smoke_commands)
        if not self.browser_smoke_commands and isinstance(configured_browser_smoke, list):
            self.browser_smoke_commands = [str(item) for item in configured_browser_smoke if str(item).strip()]
        click_config = config_get(config, "autopilot.click_verifier", {})
        click_config = click_config if isinstance(click_config, dict) else {}
        configured_click_commands = click_config.get("commands", [])
        self.click_verifier_enabled = bool(options.click_verifier_enabled and click_config.get("enabled", True))
        self.click_verifier_name = str(click_config.get("agent") or "browser-click-verifier")
        self.click_verifier_account = click_config.get("test_account", {})
        if not isinstance(self.click_verifier_account, dict):
            self.click_verifier_account = {}
        self.click_verifier_env_file = str(click_config.get("env_file") or "")
        self.click_verifier_max_retries = max(0, int(click_config.get("max_retries", 0) or 0))
        self.click_verifier_retry_delay_seconds = max(
            0.0,
            float(click_config.get("retry_delay_seconds", 0.0) or 0.0),
        )
        configured_preflight_urls = click_config.get("preflight_urls", [])
        self.click_verifier_preflight_urls = (
            [str(item) for item in configured_preflight_urls if str(item).strip()]
            if isinstance(configured_preflight_urls, list)
            else []
        )
        self.click_verifier_preflight_timeout_seconds = max(
            0.0,
            float(click_config.get("preflight_timeout_seconds", 30.0) or 0.0),
        )
        self.click_verifier_preflight_interval_seconds = max(
            0.01,
            float(click_config.get("preflight_interval_seconds", 1.0) or 1.0),
        )
        self.click_verifier_commands = list(options.click_verifier_commands)
        if not self.click_verifier_commands and isinstance(configured_click_commands, list):
            self.click_verifier_commands = [str(item) for item in configured_click_commands if str(item).strip()]
        self.state_path = self.runs_dir / f"{self.run_id}.json"
        self.report_path = self.reports_dir / f"{self.run_id}.md"
        self.latest_path = self.autopilot_dir / "latest.json"
        self.stop_path = self.autopilot_dir / "stop.json"
        self.started_monotonic = time.monotonic()
        self.signal_stop_requested = False
        self.signal_stop_reason = ""
        self.last_git_cycle_monotonic = 0.0
        self.state: dict[str, Any] = {
            "run_id": self.run_id,
            "label": options.label,
            "status": "starting",
            "started_at": now_iso(),
            "updated_at": now_iso(),
            "pid": os.getpid(),
            "root": str(root),
            "workspace": str(self.workspace),
            "sprint": options.sprint,
            "modules": [],
            "task_ids": [],
            "max_waves": max(1, int(options.max_waves)),
            "parallel": max(1, int(options.parallel)),
            "budget_hours": max(0.01, float(options.budget_hours)),
            "longrun": {
                "git_cadence": str(options.git_cadence or "off"),
                "git_cadence_minutes": max(1.0, float(options.git_cadence_minutes or 60.0)),
                "completion_policy": str(options.completion_policy or "stop"),
            },
            "verification": options.verification,
            "approval_mode": options.approval_mode,
            "shadow_refresh": options.shadow_refresh,
            "reuse_probe": bool(options.reuse_probe),
            "positioning_docs": [],
            "browser_smoke_commands": list(self.browser_smoke_commands),
            "click_verifier": {
                "enabled": self.click_verifier_enabled,
                "agent": self.click_verifier_name,
                "commands": list(self.click_verifier_commands),
                "env_file": self.click_verifier_env_file,
                "max_retries": self.click_verifier_max_retries,
                "retry_delay_seconds": self.click_verifier_retry_delay_seconds,
                "preflight_urls": list(self.click_verifier_preflight_urls),
                "preflight_timeout_seconds": self.click_verifier_preflight_timeout_seconds,
                "preflight_interval_seconds": self.click_verifier_preflight_interval_seconds,
            },
            "dry_run": bool(options.dry_run),
            "waves": [],
            "git_cycles": [],
            "stop_reason": "",
            "report_path": str(self.report_path),
        }

    # ── Main Loop ─────────────────────────────────────────────────

    def run(self) -> dict[str, Any]:
        self._ensure_dirs()
        interrupted_reason = ""
        old_sigterm = signal.getsignal(signal.SIGTERM)
        old_sigint = signal.getsignal(signal.SIGINT)

        def _handle_signal(signum: int, _frame: Any) -> None:
            nonlocal interrupted_reason
            interrupted_reason = f"signal_{signum}"
            self.signal_stop_requested = True
            self.signal_stop_reason = interrupted_reason

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)
        task_ids = self._select_task_ids()
        self.state["task_ids"] = task_ids
        self.state["modules"] = list(self.options.modules or task_ids)
        self.state["positioning_docs"] = positioning_snapshot(self.root, self.config, self.options.positioning_docs)
        self.state["status"] = "running"
        self._save_state()
        self.repository.append_event(
            kind="autopilot",
            source="autopilot-cli",
            level="info",
            message=f"autopilot run {self.run_id} started for {len(task_ids)} task(s)",
        )

        try:
            if not task_ids:
                self._stop("no_tasks_selected")
            else:
                for wave_index in range(1, max(1, int(self.options.max_waves)) + 1):
                    if self._should_stop():
                        self._stop("stop_requested")
                        break
                    if self._budget_exhausted():
                        self._stop("budget_exhausted")
                        break
                    wave = self._run_wave(wave_index, task_ids)
                    reason = self._wave_stop_reason(wave, task_ids)
                    if reason:
                        self._stop(reason)
                        break
                    time.sleep(max(0.0, float(self.options.interval_seconds)))
                else:
                    self._stop("max_waves_reached")
        except Exception as exc:  # noqa: BLE001 - unattended loop must record failure
            self.state["status"] = "failed"
            self.state["stop_reason"] = f"{type(exc).__name__}: {exc}"
            self.state["finished_at"] = now_iso()
            self.state["pid_running"] = False
            self.state.pop("active_wave", None)
            self.state["updated_at"] = now_iso()
            self._save_state()
            self._write_report()
            raise
        finally:
            signal.signal(signal.SIGTERM, old_sigterm)
            signal.signal(signal.SIGINT, old_sigint)
            if self.state.get("status") == "running":
                self.state["status"] = "stopped"
                self.state["stop_reason"] = interrupted_reason or "runner_exited_without_stop"
                self.state["finished_at"] = now_iso()
                self.state["stopped_at"] = self.state["finished_at"]
                self.state["pid_running"] = False
                self.state.pop("active_wave", None)
                self._save_state()

        self._write_report()
        self.repository.append_event(
            kind="autopilot",
            source="autopilot-cli",
            level="success" if self.state["status"] == "completed" else "warning",
            message=f"autopilot run {self.run_id} stopped: {self.state.get('stop_reason', '')}",
        )
        return dict(self.state)

    def _run_wave(self, wave_index: int, task_ids: list[str]) -> dict[str, Any]:
        wave: dict[str, Any] = {
            "wave": wave_index,
            "started_at": now_iso(),
            "dispatch": {},
            "git_before": git_snapshot(self.workspace, label=f"wave-{wave_index}-before"),
            "write_scope_before": {},
            "shadow": {},
            "reuse_probes": [],
            "dependency_gate": {},
            "dependency_blocks_applied": [],
            "verification_preflight": {},
            "browser_smoke": [],
            "click_verifier": {},
            "reviews": [],
            "outcome_gate": {},
            "stage_audit": {},
            "write_scope_delta": {},
            "git_after": {},
            "git_cycle": {},
            "stale_cleanup": [],
            "completed_at": "",
        }
        self._update_active_wave(wave)
        if not self.options.dry_run:
            wave["stale_cleanup"] = self._reconcile_stale_running_tasks()
            wave["scope_decisions"] = self._supervisor_scope_decisions(task_ids)
            self._update_active_wave(wave)
        if self.options.shadow_refresh == "wave":
            wave["shadow"] = refresh_shadow_index(self.root, self.config)
        else:
            wave["shadow"] = {"status": "skipped", "mode": self.options.shadow_refresh}
        self._update_active_wave(wave)

        if self.options.reuse_probe:
            wave["reuse_probes"] = self._build_reuse_probes(task_ids)
        self._update_active_wave(wave)

        dependency_gate = self._dependency_gate(task_ids)
        wave["dependency_gate"] = dependency_gate
        if not self.options.dry_run:
            wave["dependency_blocks_applied"] = self._block_terminal_dependency_tasks(dependency_gate)
            if wave["dependency_blocks_applied"]:
                dependency_gate = self._dependency_gate(task_ids)
                wave["dependency_gate"] = dependency_gate
        ready = list(dependency_gate.get("ready_task_ids") or [])
        verification_preflight = self._verification_preflight(ready)
        wave["verification_preflight"] = verification_preflight
        blocked_by_verification = set(verification_preflight.get("blocked_task_ids") or [])
        if blocked_by_verification:
            ready = [task_id for task_id in ready if task_id not in blocked_by_verification]
        backfill = self._backfill_ready_task_ids(
            selected_task_ids=task_ids,
            ready_task_ids=ready,
            blocked_by_verification=blocked_by_verification,
        )
        if backfill:
            self._append_selected_task_ids(task_ids, backfill)
            ready.extend(backfill)
            dependency_gate["backfill_task_ids"] = backfill
            dependency_gate["ready_task_ids"] = ready
            dependency_gate["backfill_reason"] = "selected tasks were dependency-blocked; filled wave with other ready work"
            wave["dependency_gate"] = dependency_gate
            self._update_active_wave(wave)
        wave["write_scope_before"] = self._write_scope_snapshot(ready)
        self._update_active_wave(wave)
        if ready:
            wave["dispatch"] = {"status": "running", "task_ids": list(ready), "started_at": now_iso()}
            self._update_active_wave(wave)
            wave["dispatch"] = self._dispatch(ready)
        else:
            if blocked_by_verification:
                reason = "verification_preflight_blocked"
            else:
                reason = "dependencies_not_satisfied" if dependency_gate.get("blocked") else "no_ready_tasks"
            wave["dispatch"] = {"status": "skipped", "reason": reason, "task_ids": []}
        self._update_active_wave(wave)

        wave["write_scope_delta"] = diff_write_scope_snapshot(
            wave.get("write_scope_before") or {},
            self._write_scope_snapshot(ready),
        )
        wave["outcome_gate"] = self._wave_outcome_gate(wave["write_scope_delta"])
        self._update_active_wave(wave)

        wave_dispatch_status = str((wave.get("dispatch") or {}).get("status") or "ok")
        for task_id in self._review_task_ids(task_ids):
            review = self._review_task(
                task_id,
                write_scope_delta=wave.get("write_scope_delta") or {},
                dispatch_status=wave_dispatch_status,
            )
            wave["reviews"].append(review)
            if review.get("outcome_gate"):
                wave.setdefault("outcome_gate", {}).setdefault("tasks", {})[task_id] = review["outcome_gate"]
            self._update_active_wave(wave)

        if self.options.dry_run:
            wave["browser_smoke"] = [
                {"status": "skipped", "reason": "dry_run", "commands": list(self.browser_smoke_commands)}
            ]
        elif self._should_stop():
            wave["browser_smoke"] = [
                {"status": "skipped", "reason": "stop_requested", "commands": list(self.browser_smoke_commands)}
            ]
        elif self.browser_smoke_commands:
            wave["browser_smoke"] = run_browser_smoke_commands(
                self.workspace,
                self.browser_smoke_commands,
                timeout=max(1.0, float(self.options.command_timeout)),
                env=verification_env(self.root),
            )
        self._update_active_wave(wave)

        if self.options.dry_run:
            wave["click_verifier"] = {
                "agent": self.click_verifier_name,
                "status": "skipped",
                "reason": "dry_run",
                "commands": list(self.click_verifier_commands),
            }
        elif self._should_stop():
            wave["click_verifier"] = {
                "agent": self.click_verifier_name,
                "status": "skipped",
                "reason": "stop_requested",
                "commands": list(self.click_verifier_commands),
            }
        elif self.click_verifier_enabled and self.click_verifier_commands:
            wave["click_verifier"] = run_click_verifier_agent(
                self.workspace,
                self.click_verifier_commands,
                timeout=max(1.0, float(self.options.command_timeout)),
                env=click_verifier_env(self.root, self.workspace, self.click_verifier_env_file),
                agent_name=self.click_verifier_name,
                test_account=self.click_verifier_account,
                max_retries=self.click_verifier_max_retries,
                retry_delay_seconds=self.click_verifier_retry_delay_seconds,
                preflight_urls=self.click_verifier_preflight_urls,
                preflight_timeout_seconds=self.click_verifier_preflight_timeout_seconds,
                preflight_interval_seconds=self.click_verifier_preflight_interval_seconds,
            )
        else:
            wave["click_verifier"] = {
                "agent": self.click_verifier_name,
                "status": "skipped",
                "reason": "disabled_or_no_commands",
                "commands": list(self.click_verifier_commands),
            }
        self._update_active_wave(wave)

        snapshot = self.repository.snapshot(include_logs=False)
        wave["stage_audit"] = build_stage_audit(
            snapshot,
            task_ids=task_ids,
            label=self.options.label or self.run_id,
        )
        if not wave.get("write_scope_delta"):
            wave["write_scope_delta"] = diff_write_scope_snapshot(
                wave.get("write_scope_before") or {},
                self._write_scope_snapshot(ready),
            )
        wave["git_after"] = git_snapshot(self.workspace, label=f"wave-{wave_index}-after")
        wave["git_cycle"] = self._maybe_record_git_cycle(wave, task_ids)
        wave["completed_at"] = now_iso()
        self._store_wave(wave, active=False)
        return wave

    def _maybe_record_git_cycle(self, wave: dict[str, Any], task_ids: list[str]) -> dict[str, Any]:
        """Record a safe checkpoint plan according to the long-run git cadence.

        This intentionally does not commit.  Actual commit/apply remains behind
        the explicit checkpoint flow so unattended runs cannot guess ownership of
        unrelated dirty files.
        """

        longrun = self.state.get("longrun") if isinstance(self.state.get("longrun"), dict) else {}
        cadence = str(longrun.get("git_cadence") or "off")
        if cadence == "off":
            return {"status": "skipped", "reason": "git_cadence_off"}
        due_reason = ""
        if cadence == "per-task":
            dispatched = (wave.get("dispatch") or {}).get("task_ids") or []
            reviewed = [item.get("task_id") for item in wave.get("reviews") or [] if isinstance(item, dict)]
            if not dispatched and not reviewed:
                return {"status": "skipped", "reason": "no_task_activity", "cadence": cadence}
            due_reason = "task_activity"
        elif cadence == "timed":
            minutes = max(1.0, float(longrun.get("git_cadence_minutes") or 60.0))
            elapsed = time.monotonic() - self.last_git_cycle_monotonic if self.last_git_cycle_monotonic else None
            if elapsed is not None and elapsed < minutes * 60:
                return {
                    "status": "skipped",
                    "reason": "not_due",
                    "cadence": cadence,
                    "seconds_until_due": max(0.0, minutes * 60 - elapsed),
                }
            due_reason = "time_interval"
        else:
            return {"status": "skipped", "reason": f"unsupported_git_cadence:{cadence}", "cadence": cadence}

        try:
            plan = build_checkpoint_plan(self.root, self.config, self.repository.task_map(), task_ids=task_ids)
            summary = plan.get("summary") if isinstance(plan.get("summary"), dict) else {}
            result = {
                "status": "planned",
                "cadence": cadence,
                "reason": due_reason,
                "wave": wave.get("wave"),
                "generated_at": now_iso(),
                "apply": False,
                "task_ids": list(task_ids),
                "summary": summary,
                "repository_count": len(plan.get("repositories") or []),
            }
        except Exception as exc:  # noqa: BLE001 - cadence evidence must not kill unattended runs
            result = {
                "status": "error",
                "cadence": cadence,
                "reason": due_reason,
                "wave": wave.get("wave"),
                "generated_at": now_iso(),
                "error": f"{type(exc).__name__}: {exc}",
            }
        self.last_git_cycle_monotonic = time.monotonic()
        cycles = self.state.setdefault("git_cycles", [])
        if isinstance(cycles, list):
            cycles.append(result)
            self.state["git_cycles"] = cycles[-20:]
        return result

    def _build_reuse_probes(self, task_ids: list[str]) -> list[dict[str, Any]]:
        records = self._task_records(task_ids)
        probes = []
        timeout = max(
            0.1,
            float(config_get(self.config, "autopilot.reuse_probe_timeout_seconds", 20)),
        )
        for task_id, task in records.items():
            started = time.monotonic()
            self.repository.append_event(
                kind="reuse_probe",
                source="autopilot",
                level="info",
                message=f"task {task_id}: reuse probe started timeout={timeout:g}s",
                task_id=task_id,
            )
            try:
                probes.append(
                    run_with_timeout(
                        lambda: build_reuse_probe(
                            self.root,
                            self.config,
                            task_id,
                            task,
                            output_dir=self.artifact_dir,
                        ),
                        timeout,
                    )
                )
                self.repository.append_event(
                    kind="reuse_probe",
                    source="autopilot",
                    level="info",
                    message=f"task {task_id}: reuse probe completed elapsed={time.monotonic() - started:.3f}s",
                    task_id=task_id,
                )
            except TimeoutError as exc:
                probes.append(
                    {
                        "task_id": task_id,
                        "status": "timeout",
                        "timeout_seconds": timeout,
                        "error": str(exc),
                    }
                )
                self.repository.append_event(
                    kind="reuse_probe",
                    source="autopilot",
                    level="warning",
                    message=f"task {task_id}: reuse probe timed out after {timeout:g}s",
                    task_id=task_id,
                )
            except Exception as exc:  # noqa: BLE001 - gate must report, not crash the run
                probes.append({"task_id": task_id, "status": "error", "error": f"{type(exc).__name__}: {exc}"})
        return probes

    def _verification_preflight(self, task_ids: list[str]) -> dict[str, Any]:
        enabled = config_get(self.config, "autopilot.verification_preflight.enabled", True)
        if enabled is False or str(enabled).strip().lower() in {"0", "false", "no", "off"}:
            return {"status": "skipped", "reason": "disabled", "blocked_task_ids": [], "items": []}
        records = self._task_records(task_ids)
        result = build_verification_preflight(self.workspace, records)
        if result.get("status") == "blocked" and not self.options.dry_run:
            for task_id in result.get("blocked_task_ids") or []:
                reason = verification_preflight_reason(result, task_id)
                try:
                    self.repository.mutate_task(task_id, "block", {"reason": f"verification_preflight_blocked: {reason}"})
                except ValueError:
                    pass
        return result

    # ── Selection ─────────────────────────────────────────────────

    def _select_task_ids(self) -> list[str]:
        raw = self.repository.task_map()

        selected: list[str] = []
        for task_id in self.options.task_ids:
            if task_id in raw and task_id not in selected:
                selected.append(task_id)
        for prefix in self.options.task_prefixes:
            for task_id in sorted(raw):
                if task_id.startswith(prefix) and task_id not in selected:
                    selected.append(task_id)

        modules = list(self.options.modules)
        if not modules and not selected:
            sprint = self.options.sprint or str(config_get(self.config, "profile.default_sprint", ""))
            modules = sprint_modules(self.config, sprint) if sprint else []
            if sprint and not self.state.get("sprint"):
                self.state["sprint"] = sprint
        for module in modules:
            if module in raw and module not in selected:
                selected.append(module)

        if not selected:
            for task_id, task in sorted(raw.items()):
                if str(task.get("status") or "") in READY_STATUSES | REVIEW_STATUSES and task_id not in selected:
                    selected.append(task_id)
        return selected

    def _task_records(self, task_ids: list[str]) -> dict[str, dict[str, Any]]:
        raw = self.repository.task_map()
        return {task_id: raw.get(task_id, {}) for task_id in task_ids if isinstance(raw.get(task_id), dict)}

    def _ready_task_ids(self, task_ids: list[str]) -> list[str]:
        return list(self._dependency_gate(task_ids).get("ready_task_ids") or [])

    def _dependency_gate(self, task_ids: list[str]) -> dict[str, Any]:
        records = self._task_records(task_ids)
        all_tasks = self.repository.task_map()
        ready: list[str] = []
        blocked: list[dict[str, Any]] = []
        planning_only: list[str] = []
        for task_id, task in records.items():
            if str(task.get("status") or "draft") not in READY_STATUSES:
                continue
            if task_is_planning_only(task):
                planning_only.append(task_id)
                continue
            blockers = dependency_blockers(
                task,
                all_tasks,
                done_dependency_statuses=DONE_DEPENDENCY_STATUSES,
                done_verify_statuses=DONE_VERIFY_STATUSES,
                has_evidence=has_evidence,
            )
            if blockers:
                blocked.append({"task_id": task_id, "blocked_by": blockers})
                continue
            ready.append(task_id)
        return {
            "ready_task_ids": ready,
            "blocked": blocked,
            "blocked_count": len(blocked),
            "planning_only_task_ids": planning_only,
            "planning_only_count": len(planning_only),
        }

    def _block_terminal_dependency_tasks(self, dependency_gate: dict[str, Any]) -> list[dict[str, Any]]:
        applied: list[dict[str, Any]] = []
        for item in dependency_gate.get("blocked") or []:
            if not isinstance(item, dict):
                continue
            task_id = str(item.get("task_id") or "")
            blockers = item.get("blocked_by") if isinstance(item.get("blocked_by"), list) else []
            terminal = [blocker for blocker in blockers if dependency_blocker_is_terminal(blocker)]
            if not task_id or not terminal:
                continue
            reason = dependency_block_reason(task_id, terminal)
            try:
                self._block_task(task_id, reason, [f"autopilot dependency gate: {reason}"])
            except ValueError:
                continue
            applied.append({"task_id": task_id, "reason": reason, "blocked_by": terminal})
        return applied

    def _supervisor_scope_decisions(self, task_ids: list[str]) -> list[dict[str, Any]]:
        """Approve structured sync-back expansion requests without human context review."""

        decisions: list[dict[str, Any]] = []
        for task_id in task_ids:
            task = self.repository.get_task(task_id) or {}
            for request in task.get("scope_expansion_requests") or []:
                if not isinstance(request, dict) or str(request.get("status") or "") != "pending":
                    continue
                details = request.get("details") if isinstance(request.get("details"), dict) else {}
                if str(details.get("source") or "") != "isolated_sync_back":
                    continue
                if details.get("forbidden_hits"):
                    decisions.append(
                        {
                            "task_id": task_id,
                            "request_id": str(request.get("id") or ""),
                            "decision": "defer",
                            "reason": "forbidden_hits_present",
                            "forbidden_hits": details.get("forbidden_hits"),
                        }
                    )
                    continue
                request_id = str(request.get("id") or "")
                try:
                    updated = self.repository.decide_scope_expansion(
                        task_id,
                        request_id=request_id,
                        decision="approve",
                        rationale=(
                            "autopilot supervisor approved structured isolated sync-back expansion; "
                            "worker already produced changed paths and no forbidden scope was hit"
                        ),
                        decided_by="autopilot-supervisor",
                    )
                    self.repository.mutate_task(
                        task_id,
                        "append_evidence",
                        {
                            "evidence": [
                                (
                                    "autopilot supervisor approved sync-back scope expansion "
                                    f"{request_id}: {', '.join(updated.get('scope_expansion_request', {}).get('paths') or [])}"
                                )
                            ]
                        },
                    )
                    refreshed = self.repository.get_task(task_id) or {}
                    if str(refreshed.get("status") or "") in {"blocked", "failed", "rejected"}:
                        self.repository.mutate_task(task_id, "unblock", {})
                    decisions.append(
                        {
                            "task_id": task_id,
                            "request_id": request_id,
                            "decision": "approve",
                            "paths": updated.get("scope_expansion_request", {}).get("paths") or [],
                            "status_after": str((self.repository.get_task(task_id) or {}).get("status") or ""),
                        }
                    )
                except ValueError as exc:
                    decisions.append(
                        {
                            "task_id": task_id,
                            "request_id": request_id,
                            "decision": "blocked",
                            "reason": str(exc),
                        }
                    )
        if decisions:
            self.repository.append_event(
                kind="scope",
                source="autopilot-supervisor",
                level="info",
                message=f"autopilot supervisor processed {len(decisions)} scope expansion decision(s)",
            )
        return decisions

    def _backfill_ready_task_ids(
        self,
        *,
        selected_task_ids: list[str],
        ready_task_ids: list[str],
        blocked_by_verification: set[str],
    ) -> list[str]:
        """Find additional ready work when the selected set is dependency-blocked.

        Long-running autopilot should keep making progress when one selected task
        is waiting on a dependency.  The backfill pool is still bounded by the
        active sprint/modules and task DAG; this does not let autopilot invent
        unrelated work.
        """

        enabled = config_get(self.config, "autopilot.backfill_ready_when_blocked", True)
        if enabled is False or str(enabled).strip().lower() in {"0", "false", "no", "off"}:
            return []
        selected = {item for item in selected_task_ids if item}
        all_tasks = self.repository.task_map()
        selected_gate = self._dependency_gate(list(selected))
        if not selected_gate.get("blocked"):
            return []
        capacity = max(0, effective_worker_parallel(self.config, max(1, int(self.options.parallel))) - len(ready_task_ids))
        if capacity <= 0:
            return []
        pool = self._backfill_candidate_pool(selected_task_ids)
        candidates = [
            task_id
            for task_id in pool
            if task_id not in selected
            and task_id not in blocked_by_verification
            and isinstance(all_tasks.get(task_id), dict)
            and str(all_tasks[task_id].get("status") or "") in READY_STATUSES
        ]
        if not candidates:
            return []
        gate = self._dependency_gate(candidates)
        ready = [task_id for task_id in gate.get("ready_task_ids") or [] if task_id not in selected]
        return ready[:capacity]

    def _backfill_candidate_pool(self, selected_task_ids: list[str]) -> list[str]:
        sprint = self._worker_sprint(selected_task_ids)
        pool: list[str] = []
        if sprint:
            pool.extend(sprint_modules(self.config, sprint))
        if self.options.modules:
            pool.extend(self.options.modules)
        if self.options.task_prefixes:
            for task_id in sorted(self.repository.task_map()):
                if any(task_id.startswith(prefix) for prefix in self.options.task_prefixes):
                    pool.append(task_id)
        seen: set[str] = set()
        ordered: list[str] = []
        for task_id in pool:
            item = str(task_id or "").strip()
            if item and item not in seen:
                seen.add(item)
                ordered.append(item)
        return ordered

    def _append_selected_task_ids(self, task_ids: list[str], extra: list[str]) -> None:
        changed = False
        for task_id in extra:
            if task_id not in task_ids:
                task_ids.append(task_id)
                changed = True
        if changed:
            self.state["task_ids"] = list(task_ids)
            modules = list(self.state.get("modules") or [])
            for task_id in extra:
                if task_id not in modules:
                    modules.append(task_id)
            self.state["modules"] = modules
            self._save_state()

    def _write_scope_snapshot(self, task_ids: list[str]) -> dict[str, Any]:
        records = self._task_records(task_ids)
        tasks: dict[str, Any] = {}
        for task_id, task in records.items():
            tasks[task_id] = write_scope_snapshot_for_task(self.repository, task)
        return {
            "captured_at": now_iso(),
            "task_count": len(tasks),
            "tasks": tasks,
        }

    def _review_task_ids(self, task_ids: list[str]) -> list[str]:
        records = self._task_records(task_ids)
        live_locks = self.repository.read_lock_map()
        return [
            task_id
            for task_id, task in records.items()
            if str(task.get("status") or "") in REVIEW_STATUSES
            and task_id not in live_locks
            and str(task.get("owner") or "") not in live_locks
        ]

    # ── Dispatch ──────────────────────────────────────────────────

    def _dispatch(self, task_ids: list[str]) -> dict[str, Any]:
        provider_override = str(self.options.provider or "").strip()
        if self.options.remote and provider_override and provider_override != "codex":
            return {"status": "blocked", "reason": "remote_non_codex_provider_unsupported", "task_ids": task_ids}

        script_name = "run-remote-worker.sh" if self.options.remote else "run-worker.sh"
        script_path = self.root / "scripts" / script_name
        if not script_path.exists():
            return {"status": "blocked", "reason": f"missing script: {script_path}", "task_ids": task_ids}

        requested_parallel = max(1, int(self.options.parallel))
        effective_parallel = effective_worker_parallel(self.config, requested_parallel)
        parallel_safety = parallel_safety_record(self.config, requested_parallel)
        candidate_task_ids = list(task_ids)
        wave_plan = select_safe_wave(
            self.repository.task_map(),
            candidate_task_ids,
            self.config,
            parallel=requested_parallel,
        )
        selected_task_ids = [str(item) for item in wave_plan.get("selected_task_ids") or []]
        deferred_task_ids = [
            str(item.get("task_id") or "")
            for item in wave_plan.get("deferred") or []
            if isinstance(item, dict) and str(item.get("task_id") or "")
        ]

        preflight: dict[str, Any] = {"status": "skipped", "recommended_mode": ""}
        preflight_blocked_task_ids: list[str] = []
        env_overrides: dict[str, str] = {}
        # Resolve an explicit provider once and carry it through preflight and
        # launch.  Skipping preflight must not silently discard the override.
        if provider_override:
            env_overrides["ORCHX_WORKER_PROVIDER"] = provider_override
        if not self.options.skip_preflight:
            preflight_attempts: list[dict[str, Any]] = []
            seen_blocked: set[str] = set()
            while selected_task_ids:
                preflight = self._dispatch_preflight(selected_task_ids)
                preflight_attempts.append(preflight)
                blocked_this_attempt = [
                    str(item.get("task_id") or "")
                    for item in preflight.get("results") or []
                    if isinstance(item, dict) and item.get("blocked") and str(item.get("task_id") or "")
                ]
                if preflight.get("status") == "ok" or not blocked_this_attempt:
                    break
                for task_id in blocked_this_attempt:
                    if task_id not in seen_blocked:
                        seen_blocked.add(task_id)
                        preflight_blocked_task_ids.append(task_id)
                candidate_task_ids = [task_id for task_id in candidate_task_ids if task_id not in seen_blocked]
                wave_plan = select_safe_wave(
                    self.repository.task_map(),
                    candidate_task_ids,
                    self.config,
                    parallel=requested_parallel,
                )
                selected_task_ids = [str(item) for item in wave_plan.get("selected_task_ids") or []]
                deferred_task_ids = [
                    str(item.get("task_id") or "")
                    for item in wave_plan.get("deferred") or []
                    if isinstance(item, dict) and str(item.get("task_id") or "")
                ]
            if preflight_blocked_task_ids:
                preflight = {
                    **preflight,
                    "status": "partial_ok" if selected_task_ids and preflight.get("status") == "ok" else str(preflight.get("status") or "blocked"),
                    "blocked_task_ids": list(preflight_blocked_task_ids),
                    "attempts": preflight_attempts,
                }
            if not selected_task_ids:
                return {
                    "status": "blocked",
                    "reason": "preflight_failed",
                    "task_ids": selected_task_ids,
                    "deferred_task_ids": deferred_task_ids,
                    "preflight_blocked_task_ids": preflight_blocked_task_ids,
                    "parallel_safety": parallel_safety,
                    "wave_plan": wave_plan,
                    "preflight": preflight,
                }
            if preflight.get("status") not in {"ok", "partial_ok"}:
                return {
                    "status": "blocked",
                    "reason": "preflight_failed",
                    "task_ids": selected_task_ids,
                    "deferred_task_ids": deferred_task_ids,
                    "preflight_blocked_task_ids": preflight_blocked_task_ids,
                    "parallel_safety": parallel_safety,
                    "wave_plan": wave_plan,
                    "preflight": preflight,
                }
            recommended = str(preflight.get("recommended_mode") or "")
            if recommended:
                env_overrides["ORCHX_CODEX_EXECUTION_MODE"] = recommended

        sprint = self._worker_sprint(selected_task_ids)
        if not sprint:
            return {
                "status": "blocked",
                "reason": "missing_or_ambiguous_sprint",
                "task_ids": selected_task_ids,
                "deferred_task_ids": deferred_task_ids,
                "preflight_blocked_task_ids": preflight_blocked_task_ids,
                "parallel_safety": parallel_safety,
                "wave_plan": wave_plan,
                "preflight": preflight,
            }
        auto_create_mission = bool(config_get(self.config, "autopilot.auto_create_missing_mission", True))
        mission_guard = ensure_sprint_mission(
            self.root,
            self.config,
            sprint,
            self._task_records(selected_task_ids),
            selected_task_ids,
            create=auto_create_mission,
            dry_run=bool(self.options.dry_run),
            source=f"autopilot:{self.run_id}",
        )
        if mission_guard.get("blocked"):
            return {
                "status": "blocked",
                "reason": "missing_sprint_mission",
                "task_ids": selected_task_ids,
                "deferred_task_ids": deferred_task_ids,
                "preflight_blocked_task_ids": preflight_blocked_task_ids,
                "parallel_safety": parallel_safety,
                "wave_plan": wave_plan,
                "preflight": preflight,
                "mission_guard": mission_guard,
            }
        if mission_guard.get("created"):
            self.repository.append_event(
                kind="mission",
                source="autopilot-cli",
                level="info",
                message=(
                    f"auto-created sprint {sprint} mission scaffold "
                    f"for {len(selected_task_ids)} selected task(s)"
                ),
            )
        commands = [(task_id, [str(script_path), sprint, task_id]) for task_id in selected_task_ids]
        if self.options.dry_run:
            provider_commands = []
            for task_id, _ in commands:
                provider = resolve_worker_provider(
                    self.root,
                    self.config,
                    task_id=task_id,
                    override=str(self.options.provider or ""),
                )
                provider_commands.append(
                    {
                        "task_id": task_id,
                        "provider": provider.get("provider_id", ""),
                        "command_label": provider.get("command_label", ""),
                    }
                )
            return {
                "status": "dry_run",
                "task_ids": selected_task_ids,
                "deferred_task_ids": deferred_task_ids,
                "preflight_blocked_task_ids": preflight_blocked_task_ids,
                "commands": [shlex.join(command) for _, command in commands],
                "provider_commands": provider_commands,
                "parallel_safety": parallel_safety,
                "wave_plan": wave_plan,
                "preflight": preflight,
                "mission_guard": mission_guard,
            }

        def poll_workers() -> None:
            self._reconcile_finished_worker_artifacts(selected_task_ids)
            self._save_state()

        exit_code = run_worker_commands(
            self.root,
            self.config,
            commands,
            remote=self.options.remote,
            parallel=effective_parallel,
            env_overrides=env_overrides,
            on_poll=poll_workers,
            should_stop=self._should_stop,
            run_id=self.run_id,
        )
        reconciled = self._reconcile_finished_worker_artifacts(selected_task_ids, force=True)
        stale_cleanup = self._reconcile_stale_running_tasks(selected_task_ids)
        return {
            "status": "ok" if exit_code == 0 else "worker_failed",
            "exit_code": exit_code,
            "task_ids": selected_task_ids,
            "deferred_task_ids": deferred_task_ids,
            "preflight_blocked_task_ids": preflight_blocked_task_ids,
            "parallel_safety": parallel_safety,
            "wave_plan": wave_plan,
            "preflight": preflight,
            "mission_guard": mission_guard,
            "reconciled_tasks": reconciled,
            "stale_cleanup": stale_cleanup,
        }

    def _worker_sprint(self, task_ids: list[str] | None = None) -> str:
        sprint = str(self.state.get("sprint") or self.options.sprint or "")
        if not sprint:
            sprint = self._infer_sprint_from_tasks(task_ids or [])
        if not sprint:
            sprint = str(config_get(self.config, "profile.default_sprint", "") or "")
        if sprint and not self.state.get("sprint"):
            self.state["sprint"] = sprint
        return sprint

    def _infer_sprint_from_tasks(self, task_ids: list[str]) -> str:
        """Infer the worker sprint from sprint_modules for explicit task dispatch.

        ``profile.default_sprint`` is only a fallback. When a task card belongs to
        a configured sprint, that sprint is the safer source of truth because
        unattended runs often target a single later-sprint task.
        """

        selected = {str(task_id).strip() for task_id in task_ids if str(task_id).strip()}
        if not selected:
            return ""
        sprint_config = config_get(self.config, "sprint_modules", {})
        if not isinstance(sprint_config, dict):
            return ""
        matches: list[str] = []
        for key in sorted(sprint_config):
            if not str(key).startswith("sprint_"):
                continue
            sprint = str(key).removeprefix("sprint_")
            modules = {str(module).strip() for module in sprint_modules(self.config, sprint)}
            if selected & modules:
                matches.append(sprint)
        return matches[0] if len(matches) == 1 else ""

    def _dispatch_preflight(self, task_ids: list[str]) -> dict[str, Any]:
        modes = dispatch_preflight_modes(
            self.config,
            allow_no_sandbox=bool(self.options.allow_no_sandbox or codex_allows_no_sandbox(self.config)),
        )
        if autonomous_governance(self.config):
            result = build_autonomous_dispatch_preflight_result(
                self.root,
                self.config,
                self.workspace.resolve(),
                provider_id=str(self.options.provider or ""),
            )
            decision = result.get("decision", {})
            status = str(decision.get("status") or "")
            reason = str(decision.get("reason") or "preflight failed")
            recommended = str(decision.get("recommended_mode") or "")
            blocked = status not in {"ok", "ok_with_no_sandbox"}
            results = [
                {
                    "task_id": task_id,
                    "status": status,
                    "blocked": blocked,
                    "reason": reason,
                    "recommended_mode": recommended,
                    "preflight_scope": "provider_workspace_once",
                }
                for task_id in task_ids
            ]
            if blocked:
                for task_id in task_ids:
                    try:
                        self.repository.mutate_task(task_id, "block", {"reason": f"infrastructure_blocked: {reason}"})
                    except ValueError:
                        pass
                return {
                    "status": "infrastructure_blocked",
                    "results": results,
                    "recommended_mode": recommended,
                    "governance_mode": "autonomous",
                    "provider_preflight": result,
                }
            return {
                "status": "ok",
                "results": results,
                "recommended_mode": recommended,
                "governance_mode": "autonomous",
                "provider_preflight": result,
            }
        results = []
        recommended_modes: set[str] = set()
        for task_id in task_ids:
            task = self.repository.get_task(task_id)
            if task:
                scope_result = build_scope_path_preflight(self.root, self.config, task_id, task)
                if scope_result.get("status") != "ok":
                    reason = str(scope_result.get("reason") or "task scope path preflight failed")
                    try:
                        self.repository.mutate_task(task_id, "block", {"reason": f"scope_blocked: {reason}"})
                    except ValueError:
                        pass
                    results.append(
                        {
                            "task_id": task_id,
                            "status": "scope_blocked",
                            "blocked": True,
                            "reason": reason,
                            "recommended_mode": "",
                            "scope_path_preflight": scope_result,
                        }
                    )
                    continue
            result = build_preflight_result(
                self.root,
                self.config,
                self.workspace.resolve(),
                modes=modes,
                allow_no_sandbox=bool(self.options.allow_no_sandbox or codex_allows_no_sandbox(self.config)),
                timeout=90.0,
                task_id=task_id,
                provider_id=str(self.options.provider or ""),
            )
            decision = result.get("decision", {})
            status = str(decision.get("status") or "")
            reason = str(decision.get("reason") or "preflight failed")
            recommended = str(decision.get("recommended_mode") or "")
            if recommended:
                recommended_modes.add(recommended)
            blocked = status not in {"ok", "ok_with_no_sandbox"}
            if blocked:
                try:
                    self.repository.mutate_task(task_id, "block", {"reason": f"infrastructure_blocked: {reason}"})
                except ValueError:
                    pass
            results.append(
                {
                    "task_id": task_id,
                    "status": status,
                    "blocked": blocked,
                    "reason": reason,
                    "recommended_mode": recommended,
                }
            )
        if any(item["blocked"] for item in results):
            return {"status": "infrastructure_blocked", "results": results, "recommended_mode": ""}
        if "no-sandbox" in recommended_modes:
            recommended_mode = "no-sandbox"
        elif "sandbox" in recommended_modes:
            recommended_mode = "sandbox"
        else:
            recommended_mode = ""
        return {"status": "ok", "results": results, "recommended_mode": recommended_mode}

    # ── Review / Decision ─────────────────────────────────────────

    def _review_task(
        self,
        task_id: str,
        *,
        write_scope_delta: dict[str, Any] | None = None,
        dispatch_status: str = "ok",
    ) -> dict[str, Any]:
        review = new_review_record(task_id)
        task_snapshot = self.repository.get_task(task_id) or {}
        if task_in_change_request_repair_mode(task_snapshot):
            sync_back_receipt = load_worker_sync_back_receipt(self.root, task_id, task_snapshot)
            repair_gate = run_change_request_repair_gate(
                self.root,
                self.config,
                task_id,
                task_snapshot,
                sync_back_receipt=sync_back_receipt,
            )
            review["change_request_repair_gate"] = repair_gate
            if repair_gate.get("status") != "ok":
                current = self.repository.get_task(task_id) or {}
                blocked = str(current.get("verify_status") or "") == "control_plane_blocked"
                action = "block" if blocked else "request_changes"
                review["decision_source"] = "change_request_repair_gate"
                review["decision_action"] = action
                review["decision_evidence_count"] = 1
                return complete_review(
                    review,
                    decision=action,
                    reason=str(repair_gate.get("failed_reason") or "change_request_repair_gate_failed"),
                )
            task_snapshot = self.repository.get_task(task_id) or task_snapshot

        audit = self._audit_task(task_id)
        review["audit"] = compact_audit(audit)
        if audit_is_critical(audit):
            reason = audit_reason(audit)
            structural_block = structural_audit_block_reason(audit)
            if structural_block:
                decision = ReviewDecision.block(
                    source="audit",
                    reason=structural_block,
                    evidence=[f"autopilot audit: {reason}"],
                )
            else:
                decision = ReviewDecision.request_changes(
                    source="audit",
                    reason=reason,
                    evidence=[f"autopilot audit: {reason}"],
                )
            return self._apply_review_decision(task_id, review, decision)

        evidence: list[str] = [
            "autopilot audit: critical=0 warnings={warning} evidence_gaps=0 advice={advice}".format(
                warning=(audit.get("summary") or {}).get("warning", 0),
                advice=audit.get("decision_advice", ""),
            )
        ]
        progress_gate = self._progress_gate(task_id)
        review["progress_gate"] = progress_gate
        if progress_gate.get("status") not in {"", "skipped", "ok"}:
            evidence.append(str(progress_gate.get("evidence") or "autopilot progress gate: warning"))
            if self._progress_gate_mode() in {"strict", "block"}:
                reason = progress_gate_failure_reason(progress_gate)
                decision = ReviewDecision.request_changes(source="progress_gate", reason=reason, evidence=evidence)
                return self._apply_review_decision(task_id, review, decision)
        if self.options.verification == "affected-tests":
            verification = self._run_affected_tests(task_id)
            review["verification"] = verification
            evidence.extend(item["evidence"] for item in verification)
            failed = [item for item in verification if int(item.get("exit_code") or 0) != 0]
            if failed:
                reason = "verification failed: " + "; ".join(str(item.get("command")) for item in failed[:3])
                decision = ReviewDecision.request_changes(source="verification", reason=reason, evidence=evidence)
                return self._apply_review_decision(task_id, review, decision)

        outcome_gate = self._outcome_gate(task_id, write_scope_delta or {}, review.get("verification") or [], progress_gate)
        review["outcome_gate"] = outcome_gate
        if outcome_gate.get("status") not in {"", "skipped", "ok"}:
            evidence.append(str(outcome_gate.get("evidence") or "autopilot outcome gate: warning"))
            if self._outcome_gate_mode(task_id) in {"strict", "block"}:
                reason = outcome_gate_failure_reason(outcome_gate)
                decision = ReviewDecision.request_changes(source="outcome_gate", reason=reason, evidence=evidence)
                return self._apply_review_decision(task_id, review, decision)

        task_snapshot = self.repository.get_task(task_id) or {}
        existing_evidence_value = task_snapshot.get("evidence")
        existing_evidence = (
            list(existing_evidence_value)
            if isinstance(existing_evidence_value, list)
            else ([str(existing_evidence_value)] if existing_evidence_value else [])
        )
        combined_evidence = existing_evidence + list(evidence)
        try:
            metadata = load_isolated_metadata(self.root, task_id)
        except Exception:  # noqa: BLE001 - metadata reads must not break review
            metadata = {"enabled": False, "reason": "metadata_unavailable"}
        run_receipt = load_worker_run_receipt(self.root, task_id, task_snapshot)
        sync_back_receipt = load_worker_sync_back_receipt(self.root, task_id, task_snapshot)
        artifact_manifest = load_worker_artifact_manifest(self.root, task_id, task_snapshot)
        bugfix_receipt = load_bugfix_receipt(self.root, task_id, task_snapshot)
        patch_shape_report = audit_patch_shape(
            self.root,
            self.config,
            task_id,
            task_snapshot,
            sync_back_receipt=sync_back_receipt,
            run_receipt=run_receipt,
            bugfix_receipt=bugfix_receipt,
        )
        write_patch_shape_report(self.root, task_id, task_snapshot, patch_shape_report)
        review["patch_shape"] = patch_shape_report
        pre_approval = pre_approval_check(
            task_snapshot,
            evidence=combined_evidence,
            metadata=metadata,
            dispatch_status=dispatch_status,
            artifact_root=self.root,
            run_receipt=run_receipt,
            require_run_receipt=not task_is_docs_only(task_snapshot),
            artifact_manifest=artifact_manifest,
            require_artifact_manifest=task_requires_browser_evidence(task_snapshot),
            patch_shape_report=patch_shape_report,
        )
        review["pre_approval"] = pre_approval
        evidence.extend(pre_approval.get("evidence") or [])
        if pre_approval.get("status") != "ok":
            decision = ReviewDecision.request_changes(
                source="pre_approval",
                reason=str(pre_approval.get("reason") or "pre_approval_blocked"),
                evidence=evidence,
            )
            return self._apply_review_decision(task_id, review, decision)

        if self.options.verification == "audit-only" or self.options.approval_mode != "auto":
            decision = ReviewDecision.hold(
                source="review_gate",
                reason="awaiting_supervisor_approval",
                evidence=evidence + ["autopilot recommendation: clean review held for Supervisor approval"],
            )
        else:
            decision = ReviewDecision.approve(
                source="review_gate",
                evidence=evidence + ["autopilot approval: audit and configured verification passed"],
            )
        return self._apply_review_decision(task_id, review, decision)

    def _apply_review_decision(self, task_id: str, review: dict[str, Any], decision: ReviewDecision) -> dict[str, Any]:
        review["decision_source"] = decision.source
        review["decision_action"] = decision.action
        review["decision_evidence_count"] = len(decision.evidence)
        if self.options.dry_run:
            return complete_review(review, decision=decision.dry_run_label(), reason=decision.reason)
        if decision.action == "approve":
            try:
                self.repository.mutate_task(task_id, "approve", {"evidence": decision.evidence_list()})
                return complete_review(review, decision="approve", reason=decision.reason)
            except ValueError as exc:
                return complete_review(review, decision="wait", reason=str(exc))
        if decision.action == "request_changes":
            repair_payload: dict[str, Any] = {}
            patch_shape = review.get("patch_shape") if isinstance(review.get("patch_shape"), dict) else {}
            if patch_shape.get("status") == "blocked":
                repair_payload["repair_checks"] = [{"kind": "patch_shape_clean"}]
            applied = self._request_changes(
                task_id,
                decision.reason,
                decision.evidence_list(),
                repair_payload=repair_payload,
            )
            return complete_review(review, decision=applied, reason=decision.reason)
        if decision.action == "block":
            self._block_task(task_id, decision.reason, decision.evidence_list())
            return complete_review(review, decision="block", reason=decision.reason)
        if decision.action == "hold":
            try:
                self.repository.mutate_task(task_id, "append_evidence", {"evidence": decision.evidence_list()})
            except ValueError:
                pass
            return complete_review(review, decision="hold", reason=decision.reason)
        return complete_review(review, decision="wait", reason=decision.reason)

    def _progress_gate(self, task_id: str) -> dict[str, Any]:
        if not self._progress_gate_enabled():
            return {"status": "skipped", "reason": "disabled"}
        task = self._task_record(task_id)
        if task is None:
            return {"status": "skipped", "reason": "task_not_found"}
        configured = config_get(self.config, "autopilot.progress_gate.required_phases", [])
        required = [str(item) for item in configured] if isinstance(configured, list) and configured else None
        require_command = config_flag(config_get(self.config, "autopilot.progress_gate.require_terminal_command", True), True)
        return build_task_progress_gate(
            self.repository,
            task,
            required_phases=required,
            require_terminal_command=require_command,
        )

    def _progress_gate_enabled(self) -> bool:
        return config_flag(config_get(self.config, "autopilot.progress_gate.enabled", True), True)

    def _progress_gate_mode(self) -> str:
        mode = str(config_get(self.config, "autopilot.progress_gate.mode", "warn") or "warn").strip().lower()
        return mode if mode in {"warn", "strict", "block"} else "warn"

    def _wave_outcome_gate(self, write_scope_delta: dict[str, Any]) -> dict[str, Any]:
        if not self._outcome_gate_enabled():
            return {"status": "skipped", "reason": "disabled", "tasks": {}}
        tasks: dict[str, Any] = {}
        for task_id in sorted((write_scope_delta.get("tasks") or {}).keys()):
            gate = self._outcome_gate(task_id, write_scope_delta, [], {})
            if gate.get("status") != "skipped":
                tasks[task_id] = gate
        warnings = [task_id for task_id, gate in tasks.items() if gate.get("status") == "warning"]
        return {
            "status": "warning" if warnings else "ok",
            "mode": self._outcome_gate_mode(),
            "warning_task_ids": warnings,
            "tasks": tasks,
        }

    def _outcome_gate(
        self,
        task_id: str,
        write_scope_delta: dict[str, Any],
        verification: list[dict[str, Any]],
        progress_gate: dict[str, Any],
    ) -> dict[str, Any]:
        if not self._outcome_gate_enabled():
            return {"status": "skipped", "reason": "disabled"}
        task = self.repository.get_task(task_id) or {}
        if not isinstance(task, dict):
            return {"status": "skipped", "reason": "task_not_found"}
        return build_task_outcome_gate(
            self.config,
            task_id,
            task,
            write_scope_delta,
            verification=verification,
            progress_gate=progress_gate,
        )

    def _outcome_gate_enabled(self) -> bool:
        return config_flag(config_get(self.config, "autopilot.outcome_gate.enabled", True), True)

    def _outcome_gate_mode(self, task_id: str | None = None) -> str:
        mode = ""
        if task_id:
            task = self.repository.get_task(task_id) or {}
            task_policy = task.get("outcome_policy") if isinstance(task.get("outcome_policy"), dict) else {}
            mode = str(task_policy.get("mode") or task_policy.get("enforcement") or "").strip().lower()
        if not mode:
            mode = str(config_get(self.config, "autopilot.outcome_gate.mode", "warn") or "warn").strip().lower()
        return mode if mode in {"warn", "strict", "block"} else "warn"

    def _task_record(self, task_id: str):
        for task in self.repository.load_tasks():
            if task.id == task_id:
                return task
        return None

    def _audit_task(self, task_id: str) -> dict[str, Any]:
        packet = self._prep_auditor_packet(task_id)
        workspace = resolve_audit_workspace(packet)
        task = find_task_payload(self.root, task_id)
        include_logs = str(config_get(self.config, "autopilot.audit.include_worker_logs", "false")).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        logs = (
            collect_audit_logs(self.root, self.config, task, max(1, int(self.options.audit_log_lines)))
            if include_logs
            else []
        )
        return build_audit_report(prep_packet=packet, workspace=workspace, log_records=logs)

    def _prep_auditor_packet(self, task_id: str) -> dict[str, Any]:
        from orchx.execution.packets import build_prep_packet

        return build_prep_packet(self.root, self.config, task_id, role="auditor")

    def _run_affected_tests(self, task_id: str) -> list[dict[str, Any]]:
        task = self.repository.get_task(task_id) or {}
        commands = selected_verification_commands(task.get("affected_tests") or [])
        results: list[dict[str, Any]] = []
        for command in commands:
            if self._should_stop():
                results.append(
                    {
                        "command": command,
                        "exit_code": 130,
                        "output_tail": "stop requested before affected test command",
                        "evidence": f"autopilot verification: {command} skipped because stop was requested",
                    }
                )
                break
            completed = subprocess.run(
                command,
                cwd=self.workspace,
                shell=True,
                text=True,
                capture_output=True,
                timeout=max(1.0, float(self.options.command_timeout)),
                check=False,
                env=verification_env(self.root),
            )
            output = compact_command_output(completed.stdout, completed.stderr)
            results.append(
                {
                    "command": command,
                    "exit_code": completed.returncode,
                    "output_tail": output,
                    "evidence": f"autopilot verification: {command} -> exit {completed.returncode}; {output}",
                }
            )
        if not results:
            results.append(
                {
                    "command": "",
                    "exit_code": 0,
                    "output_tail": "no runnable affected_tests command selected",
                    "evidence": "autopilot verification: no runnable affected_tests command selected; audit-only gate applied",
                }
            )
        return results

    def _request_changes(
        self,
        task_id: str,
        reason: str,
        evidence: list[str],
        *,
        repair_payload: dict[str, Any] | None = None,
    ) -> str:
        if self._retry_fuse_should_block(task_id, reason):
            fused_reason = (
                "retry_fuse: repeated review failure reason; supervisor/architect decision required: "
                f"{reason}"
            )
            self._block_task(task_id, fused_reason, evidence + [f"autopilot retry fuse: {fused_reason}"])
            return "block"
        try:
            self.repository.mutate_task(task_id, "append_evidence", {"evidence": evidence})
        except ValueError:
            pass
        self.repository.mutate_task(task_id, "request_changes", {"reason": reason, **(repair_payload or {})})
        return "request_changes"

    def _block_task(self, task_id: str, reason: str, evidence: list[str]) -> None:
        try:
            self.repository.mutate_task(task_id, "append_evidence", {"evidence": evidence})
        except ValueError:
            pass
        self.repository.mutate_task(task_id, "block", {"reason": reason})

    def _retry_fuse_should_block(self, task_id: str, reason: str) -> bool:
        max_same_reason = int(
            config_get(self.config, "autopilot.retry_fuse.max_same_reason_changes", DEFAULT_MAX_SAME_REASON_CHANGES)
            or DEFAULT_MAX_SAME_REASON_CHANGES
        )
        if max_same_reason <= 0:
            return False
        task = self.repository.get_task(task_id) or {}
        normalized = normalize_review_reason(reason)
        consecutive = 0
        for attempt in reversed(task.get("attempts") or []):
            if not isinstance(attempt, dict):
                continue
            if str(attempt.get("status") or "") != "changes_requested":
                break
            if normalize_review_reason(str(attempt.get("changes_requested_reason") or "")) != normalized:
                break
            consecutive += 1
        return consecutive >= max(1, max_same_reason - 1)

    # ── Stop / Report ─────────────────────────────────────────────

    def _wave_stop_reason(self, wave: dict[str, Any], task_ids: list[str]) -> str:
        if any(self._review_is_stop(review) for review in wave.get("reviews") or []):
            return "critical_review_failure"
        if any(review.get("decision") == "hold" for review in wave.get("reviews") or []):
            return "awaiting_supervisor_approval"
        dispatch = wave.get("dispatch") or {}
        if dispatch.get("status") in {"blocked", "worker_failed"} and self.options.stop_on in {"critical", "failure"}:
            return str(dispatch.get("status"))
        if (
            dispatch.get("reason") == "dependencies_not_satisfied"
            and not wave.get("reviews")
            and self.options.stop_on in {"critical", "failure"}
        ):
            return "dependencies_not_satisfied"
        browser_smoke = wave.get("browser_smoke") or []
        browser_smoke_failed = bool(browser_smoke and any(int(item.get("exit_code") or 0) != 0 for item in browser_smoke))
        if browser_smoke_failed and self.options.stop_on in {"critical", "failure"}:
            return "browser_smoke_failed"
        click_verifier = wave.get("click_verifier") or {}
        click_verifier_failed = click_verifier.get("status") == "failed"
        if click_verifier_failed and self.options.stop_on in {"critical", "failure"}:
            return "click_verifier_failed"
        records = self._task_records(task_ids)
        soft_gate_failed = self.options.stop_on == "none" and (browser_smoke_failed or click_verifier_failed)
        if records and not soft_gate_failed and all(str(task.get("status") or "") in DONE_STATUSES for task in records.values()):
            return "all_tasks_verified"
        blocked = [task for task in records.values() if str(task.get("status") or "") in {"blocked", "failed", "rejected"}]
        if blocked and self.options.stop_on in {"critical", "failure"}:
            return "blocked_or_rejected_task"
        if blocked and self.options.stop_on != "none" and not any(
            str(task.get("status") or "") in READY_STATUSES | REVIEW_STATUSES | RUNNING_STATUSES
            for task in records.values()
        ):
            return "blocked_or_rejected_task"
        return ""

    def _review_is_stop(self, review: dict[str, Any]) -> bool:
        return self.options.stop_on == "critical" and review.get("decision") == "request_changes"

    def _should_stop(self) -> bool:
        if self.signal_stop_requested:
            return True
        if not self.stop_path.exists():
            return False
        try:
            payload = json.loads(self.stop_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return True
        target = str(payload.get("run_id") or "")
        if target and target != self.run_id:
            return False
        requested_at = str(payload.get("requested_at") or "")
        started_at = str(self.state.get("started_at") or "")
        if requested_at and started_at and requested_at < started_at:
            return False
        if not payload.get("consumed_at"):
            payload["consumed_at"] = now_iso()
            payload["consumed_by"] = self.run_id
            try:
                self.stop_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError:
                pass
        return str(payload.get("status") or "") == "stop_requested"

    def _budget_exhausted(self) -> bool:
        return (time.monotonic() - self.started_monotonic) >= max(1.0, float(self.options.budget_hours) * 3600.0)

    def _stop(self, reason: str) -> None:
        if self.state.get("status") == "running":
            self.state["status"] = "completed" if reason == "all_tasks_verified" else "stopped"
        self.state["stop_reason"] = reason
        finished_at = now_iso()
        self.state["finished_at"] = finished_at
        if self.state.get("status") != "completed":
            self.state["stopped_at"] = finished_at
        self.state["pid_running"] = False
        self.state.pop("active_wave", None)
        stop_summary = self._build_stop_summary(reason)
        stop_summary["longrun"] = dict(self.state.get("longrun") or {})
        stop_summary.update(self._write_stop_summary_artifacts(stop_summary))
        self.state["stop_summary"] = stop_summary
        self.state["stop_summary_path"] = stop_summary.get("markdown_path", "")
        self.state["completion_policy_result"] = self._record_completion_policy_result(reason, stop_summary)
        self.state["updated_at"] = finished_at
        self._save_state()

    def _build_stop_summary(self, reason: str) -> dict[str, Any]:
        snapshot = self.repository.snapshot(include_logs=False)
        task_ids = [str(item) for item in self.state.get("task_ids") or []]
        task_map = {
            str(task.get("id") or task.get("task_id") or ""): task
            for task in snapshot.get("tasks", [])
            if isinstance(task, dict)
        }
        selected = [task_map[task_id] for task_id in task_ids if task_id in task_map]
        blocked = [
            {
                "task_id": str(task.get("id") or task.get("task_id") or ""),
                "status": str(task.get("status") or ""),
                "verify_status": str(task.get("verify_status") or ""),
                "blocked_reason": str(task.get("blocked_reason") or task.get("changes_requested_reason") or ""),
            }
            for task in selected
            if str(task.get("status") or "") in {"blocked", "rejected", "ready"}
            and str(task.get("verify_status") or "") in {"changes_requested", "failing", "pending", "unknown"}
        ]
        latest_wave = (self.state.get("waves") or [{}])[-1] if isinstance(self.state.get("waves"), list) else {}
        dispatch = latest_wave.get("dispatch") if isinstance(latest_wave, dict) else {}
        dependency_gate = latest_wave.get("dependency_gate") if isinstance(latest_wave, dict) else {}
        stage_audit = latest_wave.get("stage_audit") if isinstance(latest_wave, dict) else {}
        active_workers = [
            {
                "name": str(worker.get("name") or ""),
                "task_id": str(worker.get("task_id") or ""),
                "status": str(worker.get("status") or ""),
                "heartbeat_at": str(worker.get("heartbeat_at") or ""),
            }
            for worker in snapshot.get("workers", [])
            if isinstance(worker, dict) and str(worker.get("status") or "") in RUNNING_STATUSES
        ][:20]
        unresolved_interventions = self.repository.list_interventions(status="open", limit=20)
        unresolved_agent_requests = [
            item
            for item in self.repository.list_agent_requests(status="", limit=40)
            if str(item.get("status") or "") in {"open", "routed", "answered"}
        ][:20]
        outcome_gate_summary = stop_summary_outcome_gates(self.state.get("waves") or [])
        return {
            "reason": reason,
            "generated_at": now_iso(),
            "task_count": len(selected),
            "verified_count": sum(1 for task in selected if str(task.get("status") or "") in DONE_STATUSES),
            "blocked_or_pending": blocked[:20],
            "active_workers": active_workers,
            "unresolved_interventions": [
                {"id": item.get("id", ""), "task_id": item.get("task_id", ""), "message": item.get("message", "")}
                for item in unresolved_interventions
            ],
            "unresolved_agent_requests": [
                {
                    "request_id": item.get("request_id", ""),
                    "task_id": item.get("task_id", ""),
                    "request_type": item.get("request_type", ""),
                    "status": item.get("status", ""),
                    "summary": item.get("summary", ""),
                }
                for item in unresolved_agent_requests
            ],
            "last_dispatch_status": str((dispatch or {}).get("status") or ""),
            "last_dispatch_reason": str((dispatch or {}).get("reason") or ""),
            "dependency_blocked_count": int((dependency_gate or {}).get("blocked_count") or 0),
            "command_outcomes": stop_summary_command_outcomes(self.state.get("waves") or []),
            "changed_file_attribution": stop_summary_write_attribution(self.state.get("waves") or []),
            "outcome_gate_summary": outcome_gate_summary,
            "stage_audit_summary": stage_audit.get("summary", {}) if isinstance(stage_audit.get("summary"), dict) else {},
            "stage_audit_recommendation": (stage_audit.get("recommendation") or {}).get("path", "") if isinstance(stage_audit.get("recommendation"), dict) else "",
            "next_action": stop_next_action(reason, blocked, dependency_gate or {}, outcome_gate_summary),
        }

    def _ensure_dirs(self) -> None:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        self.stop_summaries_dir.mkdir(parents=True, exist_ok=True)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def _write_stop_summary_artifacts(self, summary: dict[str, Any]) -> dict[str, str]:
        self.stop_summaries_dir.mkdir(parents=True, exist_ok=True)
        json_path = self.stop_summaries_dir / f"{self.run_id}.json"
        markdown_path = self.stop_summaries_dir / f"{self.run_id}.md"
        json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        markdown_path.write_text(render_stop_summary_markdown(summary), encoding="utf-8")
        return {"json_path": str(json_path), "markdown_path": str(markdown_path)}

    def _record_completion_policy_result(self, reason: str, summary: dict[str, Any]) -> dict[str, Any]:
        """Record post-task-card policy without hiding the actual stop reason."""

        longrun = self.state.get("longrun") if isinstance(self.state.get("longrun"), dict) else {}
        policy = str(longrun.get("completion_policy") or "stop")
        result: dict[str, Any] = {
            "policy": policy,
            "status": "skipped",
            "reason": reason,
            "created_task_ids": [],
        }
        if self.options.dry_run:
            result["detail"] = "dry_run: completion policy preview did not mutate task state"
            return result
        if policy == "stop":
            result["detail"] = "completion_policy=stop"
            return result
        residual = [
            item
            for item in summary.get("blocked_or_pending") or []
            if isinstance(item, dict) and str(item.get("task_id") or "")
        ]
        if policy == "residual-tasks":
            if not residual:
                result["detail"] = "no blocked or pending residual items found"
                return result
            created = self._materialize_residual_task_cards(residual)
            result.update({"status": "created" if created else "skipped", "created_task_ids": created})
            return result
        if policy == "continue-project":
            created = self._materialize_continuation_seed_task(summary)
            result.update({"status": "created" if created else "skipped", "created_task_ids": created})
            return result
        result["status"] = "unsupported"
        result["detail"] = f"unsupported completion_policy={policy}"
        return result

    def _selected_task_prefix(self) -> str:
        prefixes = [str(item) for item in (self.options.task_prefixes or []) if str(item).strip()]
        if prefixes:
            return prefixes[0].rstrip("-")
        for task_id in self.state.get("task_ids") or []:
            match = re.match(r"^(.+?-s\d+)(?:-|$)", str(task_id or ""))
            if match:
                return match.group(1)
        return safe_name(self.options.label or "orchx")

    def _unique_generated_task_id(self, tasks: dict[str, Any], base: str) -> str:
        candidate = safe_name(base)[:96]
        if candidate not in tasks:
            return candidate
        for index in range(2, 1000):
            next_candidate = f"{candidate}-{index}"
            if next_candidate not in tasks:
                return next_candidate
        raise RuntimeError(f"unable to allocate generated task id for {candidate}")

    def _materialize_residual_task_cards(self, residual: list[dict[str, Any]]) -> list[str]:
        prefix = self._selected_task_prefix()
        created: list[str] = []
        with self.repository._tasks_lock():
            raw = self.repository._read_raw_tasks()
            tasks = raw.get("tasks")
            if not isinstance(tasks, dict):
                return []
            for item in residual[:20]:
                source_task_id = str(item.get("task_id") or "").strip()
                reason = str(item.get("blocked_reason") or item.get("verify_status") or "residual issue").strip()
                task_id = self._unique_generated_task_id(tasks, f"{prefix}-residual-{source_task_id}")
                tasks[task_id] = {
                    "title": f"Residual follow-up for {source_task_id}",
                    "status": "ready",
                    "verify_status": "unknown",
                    "priority": "P1",
                    "owner": f"worker-{task_id}",
                    "goal": f"Resolve residual issue from {source_task_id}: {reason}",
                    "depends_on": [],
                    "write_scope": [],
                    "read_scope": [source_task_id],
                    "acceptance": [
                        "Root cause is investigated against current code and evidence, not inferred from the stop summary alone.",
                        "Fix is implemented only inside explicitly declared write_scope, or the task is rescopied before work.",
                        "Browser/headless evidence and command output are attached when user-visible behavior is affected.",
                    ],
                    "evidence": [
                        f"autopilot completion_policy=residual-tasks generated from run {self.run_id}",
                        f"source_task={source_task_id} reason={reason}",
                    ],
                    "created_by": "autopilot-completion-policy",
                    "source_run_id": self.run_id,
                    "source_task_id": source_task_id,
                }
                created.append(task_id)
            self.repository._write_raw_tasks(raw)
        if created:
            self.repository.append_event(
                kind="autopilot",
                source="autopilot-cli",
                level="info",
                message=f"completion policy created residual task card(s): {', '.join(created)}",
            )
        return created

    def _materialize_continuation_seed_task(self, summary: dict[str, Any]) -> list[str]:
        prefix = self._selected_task_prefix()
        task_id = ""
        with self.repository._tasks_lock():
            raw = self.repository._read_raw_tasks()
            tasks = raw.get("tasks")
            if not isinstance(tasks, dict):
                return []
            task_id = self._unique_generated_task_id(tasks, f"{prefix}-project-positioning-continuation")
            tasks[task_id] = {
                "title": "Project-positioning continuation seed",
                "status": "ready",
                "verify_status": "unknown",
                "priority": "P1",
                "owner": f"worker-{task_id}",
                "dispatch_policy": "planning-only",
                "planning_only": True,
                "lane": "planning",
                "goal": (
                    "Read the current project positioning/context, the latest stop summary, and current task state; "
                    "draft bounded next task cards that continue the project without relying on human source review."
                ),
                "depends_on": [],
                "write_scope": ["profiles/**/missions/**", "state/tasks.json"],
                "conflict_scope": ["profiles/**/missions/**", "state/tasks.json"],
                "read_scope": [
                    "config.toml",
                    "profiles/**/context.md",
                    str(summary.get("markdown_path") or summary.get("json_path") or "state/autopilot/stop-summaries/**"),
                ],
                "forbidden_scope": [
                    "projects/**",
                    "state/workspaces/**",
                    "state/runs/**",
                    "state/logs/**",
                    "**/.env*",
                    "**/node_modules/**",
                    "**/.venv/**",
                ],
                "input_contracts": [
                    "latest autopilot stop summary",
                    "current task state snapshot",
                    "project positioning context",
                ],
                "output_contracts": [
                    "bounded task cards or mission updates only",
                    "no business source changes from the seed task itself",
                ],
                "affected_tests": [],
                "acceptance": [
                    "New task cards are bounded, have explicit write_scope/read_scope, and do not reverse-depend on UI-only behavior.",
                    "The continuation plan cites current project positioning and the latest stop summary.",
                    "No business code is changed by this seed task except through subsequently generated bounded task cards.",
                    "This seed is planning-only and must not be dispatched as a worker implementation task.",
                ],
                "evidence": [
                    f"autopilot completion_policy=continue-project generated from run {self.run_id}",
                    f"stop_reason={summary.get('reason', '')} next_action={summary.get('next_action', '')}",
                ],
                "created_by": "autopilot-completion-policy",
                "source_run_id": self.run_id,
            }
            self.repository._write_raw_tasks(raw)
        self.repository.append_event(
            kind="autopilot",
            source="autopilot-cli",
            level="info",
            message=f"completion policy created continuation seed task card: {task_id}",
        )
        return [task_id]

    def _save_state(self) -> None:
        self.state["updated_at"] = now_iso()
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.state_path)
        latest_tmp = self.latest_path.with_suffix(".json.tmp")
        latest_tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=2), encoding="utf-8")
        latest_tmp.replace(self.latest_path)

    def _update_active_wave(self, wave: dict[str, Any]) -> None:
        self._store_wave(wave, active=True)

    def _store_wave(self, wave: dict[str, Any], *, active: bool) -> None:
        waves = self.state.setdefault("waves", [])
        wave_number = wave.get("wave")
        replaced = False
        for index, item in enumerate(list(waves)):
            if isinstance(item, dict) and item.get("wave") == wave_number:
                waves[index] = wave
                replaced = True
                break
        if not replaced:
            waves.append(wave)
        if active:
            self.state["active_wave"] = wave
        else:
            self.state.pop("active_wave", None)
        self._save_state()

    def _reconcile_finished_worker_artifacts(self, task_ids: list[str], *, force: bool = False) -> list[dict[str, Any]]:
        return reconcile_finished_worker_artifacts(self.root, self.config, task_ids, force=force)

    def _reconcile_stale_running_tasks(self, task_ids: list[str] | None = None, *, force: bool = False) -> list[dict[str, Any]]:
        return reconcile_stale_running_tasks(self.root, self.config, task_ids, force=force)

    def _write_report(self) -> None:
        text = render_report(self.state)
        self.report_path.write_text(text, encoding="utf-8")
        self.state["report_path"] = str(self.report_path)
        self._save_state()
