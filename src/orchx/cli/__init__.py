"""Command line supervisor for OrchX."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.cli.output import (
    print_agent_request,
    print_architect_apply_result,
    print_architect_proposal,
    print_architect_run_result,
    print_audit_report,
    print_autopilot_state,
    print_checkpoint_plan,
    print_checkpoint_results,
    print_context_result,
    print_dispatch_wave_plan,
    print_exec_smoke_report,
    print_impact_result,
    print_list,
    print_prep_packet,
    print_planning_state,
    print_query_result,
    print_register_result,
    print_stage_audit,
    print_supervisor_state,
    print_tool_context_summary,
    print_watch_snapshot,
)
from orchx.supervision.audit import build_audit_report
from orchx.config.validation import validate_config
from orchx.planning.architect import (
    apply_architect_proposal,
    draft_architect_proposal,
    run_architect_proposal,
    update_config_sprint_modules,
)
from orchx.planning.mission_registration import (
    apply_mission_registration,
    infer_sprint_from_mission_path,
    parse_sprint_mission_tasks,
    preview_mission_registration,
    resolve_mission_path,
    validate_mission_registration_plan,
)
from orchx.planning.planning_agent import (
    PlanningRunOptions,
    PlanningRunner,
    load_latest_planning_state,
    planning_status,
)
from orchx.supervision.autopilot.options import (
    AutopilotOptions,
    autopilot_run_has_failed_gate,
    run_id_from_now,
)
from orchx.supervision.autopilot.runner import (
    AutopilotRunner,
    load_latest_state,
    pid_is_running,
    request_stop,
    start_detached,
    terminate_latest,
)
from orchx.supervision.checkpoint import (
    build_checkpoint_plan,
    commit_checkpoint_plan,
    load_tasks,
)
from orchx.supervision.supervisor_agent import (
    SupervisorRunOptions,
    SupervisorRunner,
    build_supervisor_checkpoint,
    create_source_backup,
    load_latest_supervisor_state,
    request_supervisor_stop,
    select_task_ids,
    supervisor_status,
)
from orchx.shared.common import (
    autonomous_governance,
    as_list,
    config_get,
    load_config,
    repo_root,
    resolve_path,
    resolve_workspace_roots,
    resolve_workspace_path,
    safe_name,
    tail_lines,
)
from orchx.execution.packets import (
    build_prep_packet,
    build_run_packet,
    collect_audit_logs,
    load_or_refresh_shadow_index,
    resolve_audit_workspace,
    resolve_shadow_index_path,
    shadow_skip_dirs,
    sprint_modules,
)
from orchx.execution.lifecycle import (
    build_startup_evidence,
    observe_worker_log,
    record_worker_lifecycle,
    worker_ready_snapshot,
)
from orchx.tools.mock_agent import MOCK_SCENARIOS, run_mock_agent
from orchx.execution.preflight import (
    build_autonomous_dispatch_preflight_result,
    build_preflight_result,
    codex_allows_no_sandbox,
    inspect_local_codex,
    inspect_remote_codex,
    preflight_modes,
    print_codex_report,
    print_preflight_result,
    run_codex_exec_smoke,
    strict_matches,
)
from orchx.execution.worker_provider import resolve_worker_provider
from orchx.policy.verification_commands import validate_verification_command_ids
from orchx.execution.context_broker import build_context_pack, persist_context_pack, record_context_request
from orchx.knowledge.context_refs import show_ref
from orchx.execution.evidence import evidence_from_log_file
from orchx.execution.isolated_workspace import dependency_mount_settings, isolation_settings
from orchx.planning.lane_plan import LanePlanFilters, build_multilane_plan, format_multilane_plan, select_safe_wave
from orchx.supervision.parallel_safety import effective_worker_parallel, parallel_safety_record
from orchx.knowledge.index import (
    build_knowledge_index,
    default_index_path,
    load_knowledge_index,
    search_knowledge,
    write_knowledge_index,
)
from orchx.supervision.stage_audit import build_stage_audit
from orchx.supervision.landing_audit import build_landing_audit
from orchx.policy.authority import supervisor_authority_context, verify_supervisor_mutation_authority
from orchx.supervision.global_review import (
    adjudicate_finding,
    build_gate_result,
    build_global_review_summary,
    build_implementation_map,
    emit_task_draft,
    list_findings,
    persist_scan,
    run_alignment,
)
from orchx.knowledge.shadow import (
    build_shadow_index,
    context_for_task,
    impact_for_paths,
    query_file,
    write_shadow_index,
)
from orchx.planning.scope_preflight import build_scope_path_preflight
from orchx.state import (
    CLAIMABLE_TASK_STATUSES,
    DONE_DEPENDENCY_STATUSES,
    DONE_VERIFY_STATUSES,
    StateRepository,
    first_scope_conflict,
    has_evidence,
    is_active_task_record,
    normalize_status,
    normalize_write_scope,
)
from orchx.planning.task_cards import find_task_payload
from orchx.tools.registry import (
    describe_tool_spec,
    list_tool_specs,
    run_context_provider,
    search_tool_specs,
    write_context_artifact,
)
from orchx.execution.recovery import apply_recovery, classify_recovery
from orchx.config.workflow_state import WORKFLOW_STATES, load_workflow_state, save_workflow_state


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        return 2
    try:
        return int(args.func(args) or 0)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except (RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


def build_parser() -> argparse.ArgumentParser:
    from orchx.cli.parser import build_parser as build_cli_parser

    return build_cli_parser(globals())


def autopilot_options_from_args(args: argparse.Namespace) -> AutopilotOptions:
    if str(args.verification or "") == "audit-only" and str(args.approval_mode or "") == "auto":
        raise ValueError("audit-only cannot be combined with approval-mode=auto")
    return AutopilotOptions(
        label=args.label,
        sprint=str(args.sprint or ""),
        modules=list(args.module or []),
        task_ids=list(args.task_id or []),
        task_prefixes=list(args.task_prefix or []),
        max_waves=max(1, int(args.max_waves)),
        parallel=max(1, int(args.parallel)),
        budget_hours=max(0.01, float(args.budget_hours)),
        interval_seconds=max(0.0, float(args.interval)),
        allow_no_sandbox=bool(args.allow_no_sandbox),
        skip_preflight=bool(args.skip_preflight),
        remote=bool(args.remote),
        provider=str(getattr(args, "provider", "") or ""),
        stop_on=str(args.stop_on or "critical"),
        git_cadence=str(getattr(args, "git_cadence", "off") or "off"),
        git_cadence_minutes=max(1.0, float(getattr(args, "git_cadence_minutes", 60.0) or 60.0)),
        completion_policy=str(getattr(args, "completion_policy", "stop") or "stop"),
        verification=str(args.verification or "affected-tests"),
        approval_mode=str(args.approval_mode or "hold"),
        command_timeout=max(1.0, float(args.command_timeout)),
        audit_log_lines=max(1, int(args.audit_log_lines)),
        shadow_refresh=str(args.shadow_refresh or "wave"),
        reuse_probe=not bool(args.no_reuse_probe),
        positioning_docs=list(args.positioning_doc or []),
        browser_smoke_commands=list(args.browser_smoke_command or []),
        click_verifier_enabled=not bool(args.no_click_verifier),
        click_verifier_commands=list(args.click_verify_command or []),
        dry_run=bool(args.dry_run),
        run_id=str(getattr(args, "run_id", "") or ""),
    )

def supervisor_options_from_args(args: argparse.Namespace) -> SupervisorRunOptions:
    if str(args.verification or "") == "audit-only" and str(args.approval_mode or "") == "auto":
        raise ValueError("audit-only cannot be combined with approval-mode=auto")
    return SupervisorRunOptions(
        label=args.label,
        sprint=str(args.sprint or ""),
        modules=list(args.module or []),
        task_ids=list(args.task_id or []),
        task_prefixes=list(args.task_prefix or []),
        max_waves=max(1, int(args.max_waves)),
        parallel=max(1, int(args.parallel)),
        budget_hours=max(0.01, float(args.budget_hours)),
        interval_seconds=max(0.0, float(args.interval)),
        allow_no_sandbox=bool(args.allow_no_sandbox),
        skip_preflight=bool(args.skip_preflight),
        remote=bool(args.remote),
        provider=str(getattr(args, "provider", "") or ""),
        stop_on=str(args.stop_on or "critical"),
        git_cadence=str(getattr(args, "git_cadence", "off") or "off"),
        git_cadence_minutes=max(1.0, float(getattr(args, "git_cadence_minutes", 60.0) or 60.0)),
        completion_policy=str(getattr(args, "completion_policy", "stop") or "stop"),
        verification=str(args.verification or "affected-tests"),
        approval_mode=str(args.approval_mode or "hold"),
        command_timeout=max(1.0, float(args.command_timeout)),
        audit_log_lines=max(1, int(args.audit_log_lines)),
        shadow_refresh=str(args.shadow_refresh or "wave"),
        reuse_probe=not bool(args.no_reuse_probe),
        positioning_docs=list(args.positioning_doc or []),
        browser_smoke_commands=list(args.browser_smoke_command or []),
        click_verifier_enabled=not bool(args.no_click_verifier),
        click_verifier_commands=list(args.click_verify_command or []),
        dry_run=bool(args.dry_run),
        run_id=str(getattr(args, "run_id", "") or ""),
        policy_name=str(getattr(args, "policy", "careful") or "careful"),
        auto_checkpoint=bool(getattr(args, "auto_checkpoint", False)),
        auto_backup=bool(getattr(args, "auto_backup", False)),
        checkpoint_message=str(getattr(args, "checkpoint_message", "") or ""),
        main_worktree_verification=str(getattr(args, "main_worktree_verification", "policy") or "policy"),
    )


def planning_options_from_args(args: argparse.Namespace) -> PlanningRunOptions:
    return PlanningRunOptions(
        label=str(args.label or "planning"),
        objective=str(args.objective or ""),
        sprint=str(args.sprint or ""),
        task_ids=list(args.task_id or []),
        task_prefixes=list(args.task_prefix or []),
        modules=list(args.module or []),
        budget_hours=float(args.budget_hours or 1.0),
        max_next_tasks=max(1, int(args.max_next_tasks or 5)),
        run_id=str(args.run_id or ""),
    )


def autopilot_run_argv(args: argparse.Namespace) -> list[str]:
    values: list[str] = [
        "--label",
        str(args.label),
        "--max-waves",
        str(args.max_waves),
        "--parallel",
        str(args.parallel),
        "--budget-hours",
        str(args.budget_hours),
        "--interval",
        str(args.interval),
        "--stop-on",
        str(args.stop_on),
        "--git-cadence",
        str(getattr(args, "git_cadence", "off")),
        "--git-cadence-minutes",
        str(getattr(args, "git_cadence_minutes", 60.0)),
        "--completion-policy",
        str(getattr(args, "completion_policy", "stop")),
        "--verification",
        str(args.verification),
        "--approval-mode",
        str(args.approval_mode),
        "--command-timeout",
        str(args.command_timeout),
        "--audit-log-lines",
        str(args.audit_log_lines),
        "--shadow-refresh",
        str(args.shadow_refresh),
    ]
    if args.sprint:
        values.extend(["--sprint", str(args.sprint)])
    for module in args.module or []:
        values.extend(["--module", str(module)])
    for task_id in args.task_id or []:
        values.extend(["--task-id", str(task_id)])
    for prefix in args.task_prefix or []:
        values.extend(["--task-prefix", str(prefix)])
    if args.allow_no_sandbox:
        values.append("--allow-no-sandbox")
    if args.skip_preflight:
        values.append("--skip-preflight")
    if args.remote:
        values.append("--remote")
    if getattr(args, "provider", ""):
        values.extend(["--provider", str(args.provider)])
    if args.no_reuse_probe:
        values.append("--no-reuse-probe")
    for doc in args.positioning_doc or []:
        values.extend(["--positioning-doc", str(doc)])
    for command in args.browser_smoke_command or []:
        values.extend(["--browser-smoke-command", str(command)])
    for command in args.click_verify_command or []:
        values.extend(["--click-verify-command", str(command)])
    if args.no_click_verifier:
        values.append("--no-click-verifier")
    if args.dry_run:
        values.append("--dry-run")
    return values


def cmd_config(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    if str(getattr(args, "config_action", "show") or "show") == "validate":
        result = {
            **validate_config(config),
            "root": str(root),
            "config_path": str(root / "config.toml"),
        }
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"config: {result['status']} errors={result['error_count']} warnings={result['warning_count']}")
            for item in [*result["errors"], *result["warnings"]]:
                print(f"  {item['path']}: {item['code']} — {item['message']}")
        return 0 if result["status"] == "ok" else 1
    info = {
        "root": str(root),
        "config_path": str(root / "config.toml"),
        "codex": {
            "model": config_get(config, "codex.model", ""),
            "reasoning_effort": config_get(config, "codex.reasoning_effort", ""),
            "trust_level": config_get(config, "codex.trust_level", ""),
        },
        "workspace": {
            "name": config_get(config, "workspace.name", ""),
            "root": str(resolve_path(root, config_get(config, "workspace.root", "."))),
            "target": str(resolve_workspace_path(root, config, "workspace.target")),
            "roots": [str(path) for path in resolve_workspace_roots(root, config)],
        },
        "profile": {
            "id": config_get(config, "profile.id", ""),
            "default_sprint": config_get(config, "profile.default_sprint", 1),
        },
        "missions": {
            "active": str(resolve_path(root, config_get(config, "orchx.missions_dir", "missions"))),
            "self": str(resolve_path(root, config_get(config, "orchx.self_missions_dir", "missions"))),
        },
        "shadow": {
            "index": str(resolve_shadow_index_path(root, config)),
            "max_files": config_get(config, "shadow.max_files", 50_000),
        },
    }
    isolation = isolation_settings(root, config)
    dependency_mounts = dependency_mount_settings(root, config)
    info["dispatch"] = {
        "parallel": dispatch_parallel(config, None),
        "worker_workspace_mode": isolation.mode,
        "isolated_workspace_enabled": isolation.enabled,
        "isolated_workspace_strategy": isolation.strategy,
        "isolated_workspace_root": str(isolation.root),
        "isolated_workspace_keep": isolation.keep,
        "isolated_workspace_exclude": isolation.excludes,
        "dependency_mounts": {
            "enabled": dependency_mounts.enabled,
            "mode": dependency_mounts.mode,
            "mounts": [
                {
                    "name": mount.name,
                    "source": str(mount.source),
                    "target": mount.target,
                    "required": mount.required,
                    "source_base": mount.source_base,
                }
                for mount in dependency_mounts.mounts
            ],
        },
        "allow_shared_worktree_parallel": bool(config_get(config, "dispatch.allow_shared_worktree_parallel", False)),
    }
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(f"root: {info['root']}")
        print(f"config: {info['config_path']}")
        print(f"codex.model: {info['codex']['model']}")
        print(f"codex.reasoning_effort: {info['codex']['reasoning_effort']}")
        print(f"workspace.target: {info['workspace']['target']}")
        print("workspace.roots:")
        for workspace_root in info["workspace"]["roots"]:
            print(f"  - {workspace_root}")
        print(f"missions.active: {info['missions']['active']}")
        print(f"missions.self: {info['missions']['self']}")
        print(f"shadow.index: {info['shadow']['index']}")
        print(f"dispatch.worker_workspace_mode: {info['dispatch']['worker_workspace_mode']}")
        print(f"dispatch.isolated_workspace_enabled: {info['dispatch']['isolated_workspace_enabled']}")
        print(f"dispatch.isolated_workspace_strategy: {info['dispatch']['isolated_workspace_strategy']}")
        print(f"dispatch.dependency_mounts.enabled: {info['dispatch']['dependency_mounts']['enabled']}")
        print(f"dispatch.dependency_mounts.mode: {info['dispatch']['dependency_mounts']['mode']}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    host = args.remote or os.environ.get("ORCHX_REMOTE_HOST") or config_get(config, "remote.host", "")
    local = inspect_local_codex()
    result: dict[str, Any] = {
        "configured": {
            "model": config_get(config, "codex.model", ""),
            "reasoning_effort": config_get(config, "codex.reasoning_effort", ""),
        },
        "local": local,
    }
    exit_code = 0
    if host:
        remote = inspect_remote_codex(host, args.ssh_opt)
        result["remote"] = remote
        if remote.get("exit_code") != 0:
            exit_code = 1
    if args.exec_smoke:
        workspace = resolve_path(root, args.workspace) if args.workspace else resolve_workspace_path(root, config, "workspace.target")
        smoke = run_codex_exec_smoke(workspace.resolve(), config, timeout=max(1.0, args.timeout))
        result["local_exec_smoke"] = smoke
        if not smoke.get("available"):
            exit_code = 1
    if args.strict:
        result["matches"] = strict_matches(result)
        if not result["matches"]:
            exit_code = 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_codex_report("configured", result["configured"])
        print_codex_report("local", local)
        if "remote" in result:
            print_codex_report(f"remote:{host}", result["remote"])
        if "local_exec_smoke" in result:
            print_exec_smoke_report("local_exec_smoke", result["local_exec_smoke"])
    return exit_code


def cmd_preflight(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    workspace = resolve_path(root, args.workspace) if args.workspace else resolve_workspace_path(root, config, "workspace.target")
    workspace = workspace.resolve()
    result = build_preflight_result(
        root,
        config,
        workspace,
        modes=preflight_modes(args.mode),
        allow_no_sandbox=bool(args.allow_no_sandbox or codex_allows_no_sandbox(config)),
        timeout=max(1.0, args.timeout),
        task_id=args.task,
        provider_id=str(getattr(args, "provider", "") or ""),
    )
    exit_code = 0 if result["decision"]["status"] in {"ok", "ok_with_no_sandbox"} else 1
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_preflight_result(result)
    return exit_code


def cmd_status(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    snapshot = StateRepository(root).snapshot(include_logs=False)
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
        return 0

    summary = snapshot.get("summary", {})
    workflow = snapshot.get("workflow", {})
    print(
        "workflow={state} valid={valid} updated_at={updated_at}".format(
            state=workflow.get("state", "idle"),
            valid=workflow.get("valid", True),
            updated_at=workflow.get("updated_at") or "never",
        )
    )
    print(
        "tasks={task_count} workers={worker_count} alerts={alert_count}".format(
            task_count=summary.get("task_count", 0),
            worker_count=summary.get("worker_count", 0),
            alert_count=summary.get("alert_count", 0),
        )
    )
    print("{:<24} {:<16} {:<12} {:<12} {}".format("task", "owner", "status", "verify", "evidence"))
    for task in snapshot.get("tasks", []):
        print(
            "{:<24} {:<16} {:<12} {:<12} {}".format(
                str(task.get("id", ""))[:24],
                str(task.get("owner", ""))[:16],
                str(task.get("status", ""))[:12],
                str(task.get("verify_status", ""))[:12],
                str(task.get("evidence_status", "")),
            )
        )
    return 0


def cmd_workflow_show(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = load_workflow_state(root, config)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(
            "workflow={state} valid={valid} updated_at={updated_at}".format(
                state=state.get("state", "idle"),
                valid=state.get("valid", True),
                updated_at=state.get("updated_at") or "never",
            )
        )
        note = str(state.get("note") or "").strip()
        if note:
            print(f"note: {note}")
    return 0


def cmd_workflow_set(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = save_workflow_state(root, config, args.state, note=args.note, actor=args.actor)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(f"workflow={state['state']} updated_at={state['updated_at']}")
        if state.get("note"):
            print(f"note: {state['note']}")
    return 0




def cmd_watch(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    if args.interval <= 0:
        raise RuntimeError("--interval must be greater than 0")
    if args.max_seconds is not None and args.max_seconds < 0:
        raise RuntimeError("--max-seconds must be 0 or greater")

    repository = StateRepository(root)
    started_at = time.monotonic()
    first_render = True

    while True:
        snapshot = repository.snapshot(include_logs=False)
        if args.json:
            print(json.dumps(snapshot, ensure_ascii=False, indent=2 if args.once else None))
        else:
            if not first_render:
                print()
            print_watch_snapshot(snapshot)
        sys.stdout.flush()

        if args.once:
            return 0

        elapsed = time.monotonic() - started_at
        if args.max_seconds is not None:
            remaining = args.max_seconds - elapsed
            if remaining <= 0:
                return 0
            sleep_for = min(args.interval, remaining)
        else:
            sleep_for = args.interval
        time.sleep(sleep_for)
        first_render = False


def cmd_stage_audit(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    snapshot = StateRepository(root).snapshot(include_logs=False)
    report = build_stage_audit(
        snapshot,
        task_prefixes=list(args.task_prefix or []),
        task_ids=list(args.task_id or []),
        label=args.label,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_stage_audit(report)
    return 0


def cmd_landing_audit(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    include = [part.strip() for part in str(getattr(args, "include", "") or "").split(",") if part.strip()]
    report = build_landing_audit(
        root,
        config,
        sprint=str(getattr(args, "sprint", "") or ""),
        include=include,
        task_ids=list(getattr(args, "task_id", []) or []),
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        summary = report.get("summary") or {}
        print(
            "landing-audit: tasks={tasks} changed={changed} sync_ok={sync_ok} critical={critical} warning={warning}".format(
                tasks=report.get("task_count", 0),
                changed=summary.get("changed_task_count", 0),
                sync_ok=summary.get("sync_back_ok", 0),
                critical=summary.get("critical", 0),
                warning=summary.get("warning", 0),
            )
        )
        for item in (report.get("findings") or [])[:20]:
            print(
                "- {severity} {code} {task}: {message}".format(
                    severity=item.get("severity", ""),
                    code=item.get("code", ""),
                    task=item.get("task_id") or item.get("run_id") or "",
                    message=item.get("message", ""),
                )
            )
    return 0


def cmd_checkpoint_status(args: argparse.Namespace) -> int:
    plan = checkpoint_plan_from_args(args)
    if args.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        print_checkpoint_plan(plan)
    return 0


def cmd_checkpoint_commit(args: argparse.Namespace) -> int:
    plan = checkpoint_plan_from_args(args)
    global_gate = plan.get("global_review") if isinstance(plan.get("global_review"), dict) else {}
    if global_gate.get("blocking"):
        raise RuntimeError("global-review gate is blocking checkpoint commit; inspect `global-review gate --json`")
    uncovered = int(plan.get("summary", {}).get("uncovered_files") or 0)
    active_blocked = int(plan.get("summary", {}).get("active_blocked_files") or 0)
    if (uncovered or active_blocked) and not args.allow_uncovered:
        raise RuntimeError(
            "checkpoint has uncovered or active-task dirty files; inspect with `checkpoint status` "
            "or pass --allow-uncovered to commit only covered files"
        )
    if bool(args.apply):
        authority = verify_supervisor_mutation_authority(
            root=repo_root(args.root),
            action="checkpoint_apply",
            payload={
                "mutation_authority": supervisor_authority_context(
                    repo_root(args.root),
                    actor="supervisor",
                    source="checkpoint-commit",
                )
            },
            actor="supervisor",
        )
        if authority.get("status") == "denied":
            raise PermissionError(
                "permission_denied: supervisor mutation authority required "
                f"for checkpoint_apply ({authority.get('reason', '')})"
            )
        plan["mutation_authority"] = authority
        if global_gate.get("ack_required"):
            acknowledgment = {
                "actor": "supervisor",
                "reason": str(global_gate.get("ack_reason") or "global_review_report_only_warning"),
                "blocking_count": int(global_gate.get("blocking_count") or 0),
                "mode": str(global_gate.get("mode") or ""),
            }
            StateRepository(repo_root(args.root)).append_event(
                kind="global_review",
                source="supervisor",
                level="warning",
                message=(
                    "checkpoint apply acknowledged global-review report_only findings "
                    f"count={acknowledgment['blocking_count']}"
                ),
            )
            plan["global_review_acknowledgment"] = acknowledgment
    results = commit_checkpoint_plan(plan, message=args.message, dry_run=not bool(args.apply))
    payload = {"dry_run": not bool(args.apply), "results": [asdict(result) for result in results], "plan": plan}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_checkpoint_results(payload)
    return 1 if any(result.status in {"failed", "blocked"} for result in results) else 0


def checkpoint_plan_from_args(args: argparse.Namespace) -> dict[str, Any]:
    root = repo_root(args.root)
    config = load_config(root)
    state_dir = str(config_get(config, "orchx.state_dir", "state"))
    tasks = load_tasks(root, state_dir)
    plan = build_checkpoint_plan(
        root,
        config,
        tasks,
        task_ids=list(getattr(args, "task_id", []) or []),
        repo_filter=str(getattr(args, "repo", "") or ""),
    )
    plan["global_review"] = build_gate_result(root, config)
    return plan














def cmd_logs(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    log_dir = resolve_path(root, config_get(config, "logging.dir", "state/logs"))
    if not log_dir.exists():
        raise RuntimeError(f"log directory does not exist: {log_dir}")

    candidates = sorted(log_dir.glob("*.log"))
    if args.name:
        name = safe_name(args.name)
        names = {args.name, name, f"worker-{name}", f"remote-{name}", f"verifier-{name}"}
        candidates = [
            path for path in candidates
            if path.stem in names or path.name in {f"{item}.log" for item in names}
        ]
        if not candidates:
            raise RuntimeError(f"no logs matched: {args.name}")

    for index, path in enumerate(candidates):
        if index:
            print()
        print(f"==> {path} <==")
        for line in tail_lines(path, max(1, args.lines)):
            print(line, end="" if line.endswith("\n") else "\n")
    return 0


def cmd_prep(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    packet = build_prep_packet(
        root,
        config,
        args.task_id,
        role=args.role,
        index_override=args.index,
        tool_context_paths=list(args.tool_context or []),
        inline_tool_contexts=bool(args.inline_tool_contexts),
    )
    if args.json:
        print(json.dumps(packet, ensure_ascii=False, indent=2))
    else:
        print_prep_packet(packet)
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    packet = build_prep_packet(root, config, args.task_id, role="auditor", index_override=args.index)
    workspace = resolve_audit_workspace(packet)
    task = find_task_payload(root, args.task_id)
    logs = collect_audit_logs(root, config, task, max(1, args.lines))
    report = build_audit_report(prep_packet=packet, workspace=workspace, log_records=logs)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_audit_report(report)
    return 0


def cmd_auditor_record(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    report_path = resolve_path(root, args.file)
    if not report_path.exists() or not report_path.is_file():
        raise RuntimeError(f"auditor report file does not exist: {report_path}")
    repository = StateRepository(root)
    updated = repository.record_independent_audit(
        args.task_id,
        report_path=report_path,
        auditor=args.auditor,
        force=bool(args.force),
    )
    if args.json:
        print(json.dumps(updated, ensure_ascii=False, indent=2))
    else:
        audit = updated.get("independent_audit", {})
        print(
            "{task}: independent_audit={status} auditor={auditor} report={report}".format(
                task=args.task_id,
                status=audit.get("status", ""),
                auditor=audit.get("auditor", ""),
                report=audit.get("report_path", ""),
            )
        )
    return 0


def cmd_decision(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    report_path = resolve_path(root, args.auditor_report) if args.auditor_report else None
    repository = StateRepository(root)
    updated = repository.record_supervisor_decision(
        args.task_id,
        decision=args.decision,
        rationale=args.rationale,
        auditor_report=report_path,
    )
    if args.json:
        print(json.dumps(updated, ensure_ascii=False, indent=2))
    else:
        decision = updated.get("supervisor_decision", {})
        print(
            "{task}: supervisor_decision={decision} rationale={rationale}".format(
                task=args.task_id,
                decision=decision.get("decision", ""),
                rationale=decision.get("rationale", ""),
            )
        )
    return 0


def cmd_scope_request(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    repository = StateRepository(root)
    updated = repository.request_scope_expansion(
        args.task_id,
        paths=list(args.path or []),
        reason=args.reason,
        requested_by=args.requester,
    )
    if args.json:
        print(json.dumps(updated, ensure_ascii=False, indent=2))
    else:
        request = updated.get("scope_expansion_request", {})
        print(
            "{task}: scope_request={request_id} status={status} paths={paths}".format(
                task=args.task_id,
                request_id=request.get("id", ""),
                status=request.get("status", ""),
                paths=",".join(request.get("paths", [])),
            )
        )
    return 0


def cmd_scope_decide(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    repository = StateRepository(root)
    updated = repository.decide_scope_expansion(
        args.task_id,
        request_id=args.request_id,
        decision=args.decision,
        rationale=args.rationale,
        decided_by=args.decider,
    )
    if args.json:
        print(json.dumps(updated, ensure_ascii=False, indent=2))
    else:
        request = updated.get("scope_expansion_request", {})
        print(
            "{task}: scope_request={request_id} decision={decision} status={status}".format(
                task=args.task_id,
                request_id=request.get("id", ""),
                decision=request.get("decision", ""),
                status=request.get("status", ""),
            )
        )
    return 0


def cmd_intervention_send(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    item = StateRepository(root).record_intervention(
        task_id=args.task_id,
        message=args.message,
        actor=args.actor,
        target=args.target,
        kind=args.kind,
        response_required=bool(args.response_required),
    )
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(
            "{id}: task={task} target={target} status={status}".format(
                id=item.get("id", ""),
                task=item.get("task_id", ""),
                target=item.get("target", ""),
                status=item.get("status", ""),
            )
        )
    return 0


def cmd_intervention_list(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    items = StateRepository(root).list_interventions(
        task_id=args.task_id,
        target=args.target,
        status=args.status,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps({"interventions": items}, ensure_ascii=False, indent=2))
    else:
        if not items:
            print("no interventions")
            return 0
        for item in items:
            print(
                "{id} task={task} target={target} status={status} response_required={required}".format(
                    id=item.get("id", ""),
                    task=item.get("task_id", ""),
                    target=item.get("target", ""),
                    status=item.get("status", ""),
                    required=item.get("response_required", False),
                )
            )
            print(f"  {item.get('message', '')}")
    return 0


def cmd_intervention_resolve(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    item = StateRepository(root).resolve_intervention(
        args.task_id,
        args.intervention_id,
        actor=args.actor,
        resolution=args.resolution,
    )
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(f"{item.get('id', '')}: status={item.get('status', '')}")
    return 0


def cmd_request_list(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    items = StateRepository(root).list_agent_requests(
        task_id=args.task_id,
        status=args.status,
        request_type=args.type,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps({"agent_requests": items}, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("no agent requests")
        return 0
    for item in items:
        print(
            "{id} type={type} task={task} status={status} target={target}".format(
                id=item.get("id", ""),
                type=item.get("request_type", ""),
                task=item.get("task_id", ""),
                status=item.get("status", ""),
                target=item.get("target_module", ""),
            )
        )
        print(f"  {item.get('summary', '')}")
    return 0


def cmd_request_show(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    item = StateRepository(root).get_agent_request(args.request_id)
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print_agent_request(item)
    return 0


def cmd_request_route(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    item = StateRepository(root).route_agent_request(args.request_id, owner=args.owner, actor=args.actor)
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(f"{item.get('id', '')}: status={item.get('status', '')} owner={item.get('owner', '')}")
    return 0


def cmd_request_answer(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    contract = read_contract_argument(args.contract)
    item = StateRepository(root).answer_agent_request(args.request_id, contract=contract, actor=args.actor)
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(f"{item.get('id', '')}: status={item.get('status', '')} answered_by={item.get('answered_by', '')}")
    return 0


def cmd_request_decide(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    decision = "accept" if args.accept else "reject"
    item = StateRepository(root).decide_agent_request(
        args.request_id,
        decision=decision,
        reason=args.reason,
        actor=args.actor,
    )
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(f"{item.get('id', '')}: status={item.get('status', '')}")
    return 0


def cmd_request_resolve(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    item = StateRepository(root).resolve_agent_request(
        args.request_id,
        resolution=args.resolution,
        actor=args.actor,
    )
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(f"{item.get('id', '')}: status={item.get('status', '')}")
    return 0


def read_contract_argument(value: str) -> str:
    """Read a contract from a path when the argument points to an existing file."""

    path = Path(str(value or "")).expanduser()
    if path.exists() and path.is_file():
        return path.read_text(encoding="utf-8")
    return str(value or "")




def cmd_agent_create(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    item = StateRepository(root).add_worker(
        {
            "name": args.name,
            "role": args.role,
            "task_id": args.task_id,
            "agent_kind": "persistent_lane_agent",
            "domain": args.domain,
            "capabilities": args.capability,
            "context_refs": args.context_ref,
            "workspace_scope": args.workspace_scope,
        }
    )
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(f"{item.get('name', '')}: role={item.get('role', '')} domain={item.get('domain', '')}")
    return 0


def cmd_agent_list(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    items = StateRepository(root).load_custom_workers()
    if args.json:
        print(json.dumps({"agents": items}, ensure_ascii=False, indent=2))
    else:
        if not items:
            print("no registered agents")
            return 0
        for item in items:
            print(
                "{name} role={role} status={status} domain={domain} task={task}".format(
                    name=item.get("name", ""),
                    role=item.get("role", ""),
                    status=item.get("status", ""),
                    domain=item.get("domain", ""),
                    task=item.get("task_id", ""),
                )
            )
    return 0


def cmd_agent_heartbeat(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    item = StateRepository(root).heartbeat_worker(args.name, status=args.status, task_id=args.task_id)
    if args.json:
        print(json.dumps(item, ensure_ascii=False, indent=2))
    else:
        print(f"{item.get('name', '')}: heartbeat_at={item.get('heartbeat_at', '')}")
    return 0


def cmd_agent_remove(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    removed = StateRepository(root).remove_worker(args.name)
    if args.json:
        print(json.dumps({"removed": removed, "name": args.name}, ensure_ascii=False, indent=2))
    else:
        print(f"{args.name}: {'removed' if removed else 'not found'}")
    return 0 if removed else 1


def cmd_worker_observe(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = observe_worker_log(root, args.worker_id, Path(args.log))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        event = result.get("event") or {}
        evidence = result.get("evidence") or {}
        print(
            "{worker}: status={status} classification={classification}".format(
                worker=args.worker_id,
                status=event.get("status", ""),
                classification=evidence.get("classification", ""),
            )
        )
    return 0


def cmd_worker_ready(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = worker_ready_snapshot(root, args.worker_id)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{args.worker_id}: ready={result.get('ready')} status={result.get('status', '')}")
    return 0


def cmd_worker_evidence(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = build_startup_evidence(root, args.worker_id)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{args.worker_id}: classification={result.get('classification', '')}")
    return 0


def cmd_worker_event(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = record_worker_lifecycle(
        root,
        worker_id=args.worker_id,
        status=args.status,
        kind=args.kind,
        task_id=args.task_id,
        detail=args.detail,
        provenance="worker",
        confidence="high",
        payload={
            "command": args.command,
            "cwd": args.cwd,
            "workspace": args.cwd,
            "pid": getattr(args, "pid", ""),
            "log_path": args.log,
            "provider_id": getattr(args, "provider", ""),
            "adapter": getattr(args, "adapter", ""),
            "model": getattr(args, "model", ""),
            "local_provider": getattr(args, "local_provider", ""),
            "provider_role": getattr(args, "provider_role", ""),
            "boundary_grade": getattr(args, "boundary_grade", ""),
            "jail_enabled": getattr(args, "jail_enabled", ""),
            "run_id": getattr(args, "run_id", ""),
            "claim_id": getattr(args, "claim_id", ""),
            "attempt": getattr(args, "attempt", ""),
            "run_receipt": getattr(args, "run_receipt", ""),
            "artifact_manifest": getattr(args, "artifact_manifest", ""),
        },
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{result.get('worker_id', '')}: {result.get('status', '')}")
    return 0


def cmd_recovery_classify(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = classify_recovery(root, args.task_id)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            "{task}: scenario={scenario} auto={auto}".format(
                task=args.task_id,
                scenario=result.get("scenario", ""),
                auto=result.get("auto_recovery_available", False),
            )
        )
    return 0


def cmd_recovery_apply(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = apply_recovery(root, args.task_id, dry_run=bool(args.dry_run))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{args.task_id}: recovery={result.get('scenario', '')} action={result.get('action', '')}")
    return 0


def cmd_mock_agent_run(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = run_mock_agent(root, args.scenario, task_id=args.task_id, worker_id=args.worker_id)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"mock-agent: scenario={result.get('scenario', '')} outcome={result.get('outcome', {}).get('status', '')}")
    return 0


def cmd_knowledge_build(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    index = build_knowledge_index(root, config)
    path = resolve_path(root, args.output) if args.output else default_index_path(root, config)
    write_knowledge_index(index, path)
    result = {"path": str(path), **index}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"knowledge index: {path} documents={index.get('document_count', 0)}")
    return 0


def cmd_knowledge_search(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    path = resolve_path(root, args.index) if args.index else default_index_path(root, config)
    if not path.exists():
        index = build_knowledge_index(root, config)
        write_knowledge_index(index, path)
    else:
        index = load_knowledge_index(path)
    result = search_knowledge(index, args.query, limit=args.limit)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        matches = result.get("matches", [])
        if not matches:
            print("no matches")
            return 0
        for item in matches:
            print(
                "{score:>7} {path} — {title}".format(
                    score=item.get("score", 0),
                    path=item.get("path", ""),
                    title=item.get("title", ""),
                )
            )
            if item.get("preview"):
                print(f"  {item.get('preview')}")
    return 0


def cmd_task(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload: dict[str, Any] = {}
    if args.owner:
        payload["owner"] = args.owner
    if args.reason:
        payload["reason"] = args.reason
    if getattr(args, "delete_path", None):
        payload["delete_paths"] = list(args.delete_path or [])
    if getattr(args, "verify_cmd", None):
        raise RuntimeError("--verify-cmd is not allowed for automatic gates; use --verify-cmd-id")
    if getattr(args, "repair_json", None):
        repair_value = str(args.repair_json or "").strip()
        if repair_value:
            repair_text = resolve_path(root, repair_value[1:]).read_text(encoding="utf-8") if repair_value.startswith("@") else repair_value
            repair_payload = json.loads(repair_text)
            if not isinstance(repair_payload, dict):
                raise RuntimeError("--repair-json must decode to an object")
            payload.update(repair_payload)
    if getattr(args, "blocking_reason", None):
        payload["blocking_reason"] = args.blocking_reason
    if getattr(args, "allowed_path", None):
        payload["allowed_paths"] = list(args.allowed_path or [])
    if getattr(args, "required_pattern", None):
        payload["required_patterns"] = list(args.required_pattern or [])
    if getattr(args, "forbidden_pattern", None):
        payload["forbidden_patterns"] = list(args.forbidden_pattern or [])
    if getattr(args, "verify_cmd_id", None):
        command_ids = list(args.verify_cmd_id or [])
        validate_verification_command_ids(root, config, command_ids)
        payload["verification_command_ids"] = command_ids
    if getattr(args, "scope_expansion_approved_by", None):
        payload["scope_expansion_approved_by"] = args.scope_expansion_approved_by
    if getattr(args, "scope_decision_ref", None):
        payload["scope_decision_ref"] = args.scope_decision_ref
    if getattr(args, "superseded_by", None):
        payload["superseded_by"] = args.superseded_by
    if getattr(args, "override_reason", None):
        payload["supervisor_override"] = {
            "reason": str(args.override_reason or ""),
            "risks": list(getattr(args, "override_risk", []) or []),
            "evidence_refs": list(getattr(args, "override_evidence_ref", []) or []),
            "artifact_refs": list(getattr(args, "override_artifact_ref", []) or []),
        }
    evidence = list(args.evidence or [])
    for log_path in args.evidence_from_log or []:
        resolved = resolve_path(root, log_path)
        evidence.extend(evidence_from_log_file(resolved))
    if evidence:
        payload["evidence"] = evidence

    updated = StateRepository(root).mutate_task(args.task_id, args.action, payload)
    if args.json:
        print(json.dumps(updated, ensure_ascii=False, indent=2))
    else:
        print(
            "{task}: status={status} verify={verify} owner={owner} evidence={evidence}".format(
                task=args.task_id,
                status=updated.get("status", ""),
                verify=updated.get("verify_status", ""),
                owner=updated.get("owner", ""),
                evidence=updated.get("evidence_status", ""),
            )
        )
    return 0


def cmd_lanes(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    filters = LanePlanFilters(
        sprint=str(args.sprint or ""),
        modules=tuple(args.module or ()),
        task_ids=tuple(args.task_id or ()),
        task_prefixes=tuple(args.task_prefix or ()),
        include_all=bool(args.all),
    )
    report = build_multilane_plan(root, config, filters, parallel=dispatch_parallel(config, args.parallel))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_multilane_plan(report))
    return 0


def cmd_register(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    target = str(getattr(args, "target", "") or "").strip()
    explicit_sprint = str(getattr(args, "sprint", "") or "").strip()
    mission_arg = str(getattr(args, "mission", "") or "").strip()
    task_prefix = str(getattr(args, "task_prefix", "") or "").strip()
    dry_run = bool(getattr(args, "dry_run", False))
    no_config_update = bool(getattr(args, "no_config_update", False))

    mission_path: Path | None = None
    sprint = explicit_sprint
    if mission_arg:
        if target and not target.isdigit():
            raise RuntimeError("use either positional mission file or --mission, not both")
        mission_path = resolve_mission_path(root, mission_arg)
        sprint = sprint or target
    elif target and register_target_is_mission(root, target):
        mission_path = resolve_mission_path(root, target)
    elif target:
        sprint = sprint or target

    if mission_path and not sprint:
        sprint = infer_sprint_from_mission_path(mission_path)
    if not sprint:
        sprint = str(config_get(config, "profile.default_sprint", "") or "").strip()
    if not sprint:
        raise RuntimeError("sprint is required; pass a sprint number or mission file")
    if not sprint.isdigit():
        raise RuntimeError(f"sprint must be numeric: {sprint}")

    registration_config = config
    added_to_config: list[str] = []
    would_add_to_config: list[str] = []
    if mission_path:
        mission_tasks = parse_sprint_mission_tasks(root, config, sprint, mission_path=mission_path)
        mission_task_ids = [
            task_id
            for task_id in mission_tasks
            if not task_prefix or task_id.startswith(task_prefix)
        ]
        configured = sprint_modules(config, sprint)
        would_add_to_config = [task_id for task_id in mission_task_ids if task_id not in configured]
        if not no_config_update:
            registration_config = config_with_sprint_modules(config, sprint, mission_task_ids)

    preview = preview_mission_registration(
        root,
        registration_config,
        sprint=sprint,
        task_prefix=task_prefix,
        mission_path=mission_path,
    )
    if mission_path and no_config_update and would_add_to_config and not dry_run:
        raise RuntimeError(
            "mission task id(s) are not configured in sprint_modules: "
            + ", ".join(would_add_to_config)
        )

    result: dict[str, Any]
    if dry_run:
        result = dict(preview)
        result["added_to_config_task_ids"] = []
        result["would_add_to_config_task_ids"] = would_add_to_config
        result["config_updated"] = False
    else:
        if mission_path and not no_config_update:
            validate_mission_registration_plan(preview)
            if would_add_to_config:
                would_add_set = set(would_add_to_config)
                update_config_sprint_modules(root / "config.toml", sprint, [
                    task_id
                    for task_id in (preview.get("configured_task_ids") or [])
                    if task_id in would_add_set
                ])
                added_to_config = list(would_add_to_config)
                config = load_config(root)
            registration_config = config
        result = apply_mission_registration(
            root,
            registration_config,
            sprint=sprint,
            task_prefix=task_prefix,
            mission_path=mission_path,
            configured_added_task_ids=added_to_config,
        )
        result["added_to_config_task_ids"] = added_to_config
        result["would_add_to_config_task_ids"] = would_add_to_config
        result["config_updated"] = bool(added_to_config)

    result["next_command"] = f"orchx lanes --sprint {sprint} --parallel 1"
    if getattr(args, "lanes", False) and not dry_run:
        lanes_config = load_config(root)
        result["lanes"] = build_multilane_plan(
            root,
            lanes_config,
            LanePlanFilters(sprint=sprint),
            parallel=dispatch_parallel(lanes_config, getattr(args, "parallel", None)),
        )

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_register_result(result)
    return 0


def register_target_is_mission(root: Path, target: str) -> bool:
    text = str(target or "").strip()
    if not text:
        return False
    if text.endswith(".md") or "/" in text or "\\" in text:
        return True
    return resolve_mission_path(root, text).is_file()


def config_with_sprint_modules(config: dict[str, Any], sprint: str, task_ids: list[str]) -> dict[str, Any]:
    updated = dict(config)
    raw_sprints = config.get("sprint_modules")
    sprint_map = dict(raw_sprints) if isinstance(raw_sprints, dict) else {}
    key = f"sprint_{sprint}"
    sprint_map[key] = unique_strings([*as_list(sprint_map.get(key, [])), *task_ids])
    updated["sprint_modules"] = sprint_map
    return updated


def unique_strings(values: list[Any]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = str(value or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
    return out


def cmd_architect_draft(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    proposal = draft_architect_proposal(
        root,
        config,
        goal_file=Path(args.goal_file),
        sprint=str(args.sprint),
        label=str(args.label or ""),
    )
    if args.json:
        print(json.dumps(proposal, ensure_ascii=False, indent=2))
    else:
        print_architect_proposal(proposal)
    return 0


def cmd_architect_apply(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    result = apply_architect_proposal(
        root,
        config,
        proposal_id=str(args.proposal_id),
        dry_run=bool(args.dry_run),
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_architect_apply_result(result)
    return 0


def cmd_architect_run(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    result = run_architect_proposal(
        root,
        config,
        proposal_id=str(args.proposal_id),
        dry_run=bool(args.dry_run),
        parallel=dispatch_parallel(config, args.parallel),
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_architect_run_result(result)
    return 0 if result.get("lanes", {}).get("status") not in {"blocked", "error"} else 1








def cmd_dispatch(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    sprint = str(args.sprint or config_get(config, "profile.default_sprint", 1))
    modules = args.module or sprint_modules(config, sprint)
    if not modules:
        raise RuntimeError(f"no modules configured for sprint {sprint}")
    mission_file = dispatch_mission_file(root, config, sprint)
    if mission_file is None:
        missions_dir = resolve_path(root, config_get(config, "orchx.missions_dir", "missions"))
        raise RuntimeError(f"missing mission file for sprint {sprint}: expected {missions_dir}/sprint-{sprint}-*.md")
    parallel = dispatch_parallel(config, args.parallel)
    if not args.no_wave_plan:
        plan = build_dispatch_wave_plan(root, config, modules, parallel=parallel)
        print_dispatch_wave_plan(plan)
        modules = list(plan["selected_modules"])
        if not modules:
            return 1

    provider_override = str(getattr(args, "provider", "") or "").strip()
    if args.remote and provider_override and provider_override != "codex":
        raise RuntimeError("remote worker provider adapters are not supported yet; use local dispatch for non-codex providers")

    script_name = "run-remote-worker.sh" if args.remote else "run-worker.sh"
    script_path = root / "scripts" / script_name
    if not script_path.exists():
        raise RuntimeError(f"missing script: {script_path}")

    commands = [(module, [str(script_path), sprint, module]) for module in modules]
    if args.dry_run:
        for _, command in commands:
            module = command[-1]
            provider = resolve_worker_provider(root, config, task_id=module, override=provider_override)
            print(
                "# provider {provider_id}: {command_label} model={model}".format(
                    provider_id=provider.get("provider_id", ""),
                    command_label=provider.get("command_label", ""),
                    model=provider.get("model", "") or "-",
                )
            )
            prefix = f"ORCHX_WORKER_PROVIDER={shlex.quote(provider_override)} " if provider_override else ""
            print(prefix + shlex.join(command))
        return 0

    env_overrides: dict[str, str] = {}
    if not args.skip_preflight:
        print(
            "preflight start: modules={modules} allow_no_sandbox={allow_no_sandbox} timeout={timeout:g}s".format(
                modules=",".join(modules),
                allow_no_sandbox=bool(args.allow_no_sandbox or codex_allows_no_sandbox(config)),
                timeout=max(1.0, args.preflight_timeout),
            ),
            flush=True,
        )
        preflight = dispatch_preflight(
            root,
            config,
            modules,
            allow_no_sandbox=bool(args.allow_no_sandbox or codex_allows_no_sandbox(config)),
            timeout=max(1.0, args.preflight_timeout),
            provider_id=provider_override,
        )
        if preflight["status"] != "ok":
            for item in preflight.get("results", []):
                if item.get("blocked"):
                    print(f"preflight blocked {item.get('module')}: {item.get('reason')}")
            return 1
        recommended_mode = str(preflight.get("recommended_mode") or "").strip()
        if recommended_mode:
            env_overrides["ORCHX_CODEX_EXECUTION_MODE"] = recommended_mode
            print(f"preflight recommended execution mode: {recommended_mode}")
    if provider_override:
        env_overrides["ORCHX_WORKER_PROVIDER"] = provider_override

    return run_commands(root, config, commands, remote=args.remote, parallel=parallel, env_overrides=env_overrides)


def dispatch_mission_file(root: Path, config: dict[str, Any], sprint: str) -> Path | None:
    missions_dir = resolve_path(root, config_get(config, "orchx.missions_dir", "missions"))
    try:
        matches = sorted(missions_dir.glob(f"sprint-{sprint}-*.md"))
    except OSError:
        return None
    return matches[0] if matches else None


def dispatch_parallel(config: dict[str, Any], value: Any) -> int:
    """Resolve the dispatch concurrency default without making it project-specific."""

    if value is not None:
        return max(1, int(value))
    configured = config_get(config, "dispatch.parallel", None)
    if configured is None:
        configured = config_get(config, "team.default_workers", 1)
    return max(1, int(configured or 1))


def build_dispatch_wave_plan(
    root: Path,
    config: dict[str, Any],
    modules: list[str],
    *,
    parallel: int,
) -> dict[str, Any]:
    """Select the next safe parallel wave from requested modules.

    This compatibility wrapper delegates to the canonical planner in
    `planning.lane_plan`. CLI dispatch must not maintain an independent wave
    planner or it will diverge from `lanes` readiness.
    """

    repository = StateRepository(root)
    tasks = repository.task_map()
    requested = list(dict.fromkeys(modules))
    canonical = select_safe_wave(tasks, requested, config, parallel=parallel)
    deferred = []
    for item in canonical.get("deferred") or []:
        converted = dict(item)
        converted["module"] = converted.pop("task_id", converted.get("module", ""))
        deferred.append(converted)

    return {
        "requested_modules": requested,
        "selected_modules": list(canonical.get("selected_task_ids") or []),
        "deferred": deferred,
        "parallel": canonical.get("parallel"),
        "effective_parallel": canonical.get("effective_parallel"),
        "parallel_safety": canonical.get("parallel_safety"),
        "lane_counts": canonical.get("lane_counts") or {},
        "lane_limits": canonical.get("lane_limits") or {},
        "default_lane_limit": canonical.get("default_lane_limit"),
        "governance_mode": canonical.get("governance_mode"),
    }


def dispatch_lane_limits(config: dict[str, Any]) -> dict[str, int]:
    raw = config_get(config, "dispatch.lane_limits", {})
    if not isinstance(raw, dict):
        return {}
    limits: dict[str, int] = {}
    for key, value in raw.items():
        try:
            limits[str(key)] = max(1, int(value))
        except (TypeError, ValueError):
            continue
    return limits


def task_lane(task: dict[str, Any] | None) -> str:
    if not task:
        return "untracked"
    return str(task.get("lane") or "default").strip() or "default"


def task_conflict_scope(task: dict[str, Any]) -> list[str]:
    conflict_scope = normalize_write_scope(task.get("conflict_scope"))
    return conflict_scope or normalize_write_scope(task.get("write_scope"))


def first_dependency_block(
    module: str,
    task: dict[str, Any],
    tasks: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    for raw_dependency in as_list(task.get("depends_on")):
        dependency = str(raw_dependency or "").strip()
        if not dependency:
            continue
        upstream = tasks.get(dependency)
        if not upstream:
            return {"dependency": dependency, "dependency_status": "missing"}
        upstream_status = normalize_status(str(upstream.get("status", "draft")))
        upstream_verify = str(upstream.get("verify_status") or "unknown")
        if upstream_status not in DONE_DEPENDENCY_STATUSES:
            return {
                "dependency": dependency,
                "dependency_status": upstream_status,
                "dependency_verify_status": upstream_verify,
            }
        if upstream_verify not in DONE_VERIFY_STATUSES:
            return {
                "dependency": dependency,
                "dependency_status": upstream_status,
                "dependency_verify_status": upstream_verify,
            }
        if not has_evidence(upstream.get("evidence")):
            return {
                "dependency": dependency,
                "dependency_status": upstream_status,
                "dependency_verify_status": upstream_verify,
                "dependency_evidence": "missing",
            }
    return None


def first_active_write_scope_conflict(
    module: str,
    write_scope: list[str],
    tasks: dict[str, dict[str, Any]],
    now: datetime,
) -> dict[str, Any] | None:
    if not write_scope:
        return None
    for task_id, task in tasks.items():
        if task_id == module or not is_active_task_record(task, now):
            continue
        other_scope = task_conflict_scope(task)
        conflict = first_scope_conflict(write_scope, other_scope)
        if conflict is not None:
            current_scope, active_scope = conflict
            return {
                "conflict_task": task_id,
                "write_scope": current_scope,
                "conflict_scope": active_scope,
            }
    return None


def first_selected_write_scope_conflict(
    write_scope: list[str],
    selected_scopes: dict[str, list[str]],
) -> dict[str, Any] | None:
    if not write_scope:
        return None
    for task_id, other_scope in selected_scopes.items():
        conflict = first_scope_conflict(write_scope, other_scope)
        if conflict is not None:
            current_scope, active_scope = conflict
            return {
                "conflict_task": task_id,
                "write_scope": current_scope,
                "conflict_scope": active_scope,
            }
    return None




def cmd_autopilot_run(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    options = autopilot_options_from_args(args)
    runner = AutopilotRunner(root, config, options)
    state = runner.run()
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print_autopilot_state(state)
    return 1 if autopilot_run_has_failed_gate(state) else 0


def cmd_autopilot_start(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    run_id = str(args.run_id or "") or run_id_from_now(str(args.label or "autopilot"))
    state = start_detached(root, config, autopilot_run_argv(args), run_id)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print(f"autopilot started: run_id={state.get('run_id', '')} pid={state.get('pid', '')}")
        print(f"log: {state.get('log_path', '')}")
    return 0


def cmd_autopilot_stop(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    if args.terminate:
        payload = terminate_latest(root, config)
    else:
        run_id = str(args.run_id or "")
        if not run_id:
            latest = load_latest_state(root, config)
            run_id = str(latest.get("run_id") or "")
        payload = request_stop(root, config, run_id)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"autopilot stop requested: run_id={payload.get('run_id', '') or '*'}")
        if payload.get("signal"):
            print(f"signal: {payload['signal']}")
    return 0


def cmd_autopilot_status(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = load_latest_state(root, config)
    if not state:
        if args.json:
            print("{}")
        else:
            print("autopilot: no run state found")
        return 0
    state = dict(state)
    state["pid_running"] = pid_is_running(state.get("pid"))
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print_autopilot_state(state)
    return 0


def cmd_autopilot_report(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = load_latest_state(root, config)
    if not state:
        raise RuntimeError("no autopilot run state found")
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    report_path = Path(str(state.get("report_path") or ""))
    if not report_path.is_absolute():
        report_path = (root / report_path).resolve()
    if args.path:
        print(str(report_path))
        return 0
    if not report_path.exists():
        raise RuntimeError(f"autopilot report does not exist yet: {report_path}")
    print(report_path.read_text(encoding="utf-8"), end="")
    return 0


def cmd_global_review_scan(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    implementation_map = build_implementation_map(
        root,
        config,
        profile=str(getattr(args, "profile", "") or ""),
        mode=str(getattr(args, "mode", "incremental") or "incremental"),
        workspace_override=str(getattr(args, "workspace", "") or ""),
    )
    payload = persist_scan(root, config, implementation_map)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        paths = payload.get("paths", {})
        print(
            "global-review scan: profile={profile} routes={routes} tests={tests} unknowns={unknowns}".format(
                profile=implementation_map.get("profile", ""),
                routes=implementation_map.get("route_map", {}).get("count", 0),
                tests=implementation_map.get("test_gate_map", {}).get("test_file_count", 0),
                unknowns=len(implementation_map.get("unknowns") or []),
            )
        )
        print(f"implementation_map: {paths.get('map', '')}")
        print(f"scan_report: {paths.get('report', '')}")
    return 0


def cmd_global_review_align(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = run_alignment(
        root,
        config,
        profile=str(getattr(args, "profile", "") or ""),
        implementation_map_path=resolve_path(root, args.implementation_map),
        ledger_override=str(getattr(args, "ledger", "") or ""),
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        summary = payload.get("alignment", {}).get("summary", {})
        print(
            "global-review align: requirements={requirements} findings={findings} recorded={recorded}".format(
                requirements=summary.get("requirement_count", 0),
                findings=summary.get("finding_count", 0),
                recorded=summary.get("recorded_finding_count", 0),
            )
        )
        print(f"alignment_report: {payload.get('paths', {}).get('report', '')}")
    return 0


def cmd_global_review_findings(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    items = list_findings(
        root,
        config,
        open_only=bool(getattr(args, "open", False)),
        profile=str(getattr(args, "profile", "") or ""),
    )
    if args.json:
        print(json.dumps({"findings": items}, ensure_ascii=False, indent=2))
    else:
        if not items:
            print("no global-review findings")
            return 0
        for item in items:
            print(
                "{id} severity={severity} status={status} requirement={requirement}: {summary}".format(
                    id=item.get("finding_id", ""),
                    severity=item.get("severity", ""),
                    status=item.get("status", ""),
                    requirement=item.get("requirement_id", ""),
                    summary=item.get("summary", ""),
                )
            )
    return 0


def cmd_global_review_adjudicate(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = adjudicate_finding(
        root,
        config,
        str(args.finding_id or ""),
        str(args.decision or ""),
        rationale=str(getattr(args, "rationale", "") or ""),
        evidence_refs=list(getattr(args, "evidence", []) or []),
        artifact_refs=list(getattr(args, "artifact_ref", []) or []),
        actor=str(getattr(args, "actor", "") or "supervisor"),
        authority=supervisor_authority_context(
            root,
            actor=str(getattr(args, "actor", "") or "supervisor"),
            source="global-review-adjudicate",
        ),
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        adjudication = payload.get("adjudication", {})
        print(
            "{finding}: decision={decision} status={status} actor={actor}".format(
                finding=args.finding_id,
                decision=adjudication.get("decision", ""),
                status=adjudication.get("to_status", ""),
                actor=adjudication.get("actor", ""),
            )
        )
    return 0


def cmd_global_review_emit_task(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = emit_task_draft(root, config, str(args.finding_id or ""), dry_run=bool(getattr(args, "dry_run", False)))
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        task = payload.get("task", {})
        print(f"global-review task draft: {task.get('id', '')}")
        print(json.dumps(task, ensure_ascii=False, indent=2))
    return 0


def cmd_global_review_gate(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = build_gate_result(root, config, profile=str(getattr(args, "profile", "") or ""))
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            "global-review gate: status={status} mode={mode} blocking={blocking} unresolved={unresolved}".format(
                status=payload.get("status", ""),
                mode=payload.get("mode", ""),
                blocking=payload.get("blocking", False),
                unresolved=payload.get("unresolved_count", 0),
            )
        )
        for item in payload.get("blocking_findings") or []:
            print(f"- {item.get('finding_id', '')}: {item.get('summary', '')}")
    return 1 if payload.get("blocking") else 0


def cmd_global_review_status(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = build_global_review_summary(root, config, profile=str(getattr(args, "profile", "") or ""))
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        gate = payload.get("gate", {})
        print(
            "global-review status: gate={gate} mode={mode} open={open_counts}".format(
                gate=gate.get("status", ""),
                mode=gate.get("mode", ""),
                open_counts=payload.get("open_finding_counts", {}),
            )
        )
    return 0

def cmd_supervisor_run(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    runner = SupervisorRunner(root, config, supervisor_options_from_args(args))
    state = runner.run()
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print_supervisor_state(state)
    return 0 if state.get("status") == "completed" else 1


def cmd_supervisor_status(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = supervisor_status(root, config)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print_supervisor_state(state)
    return 0


def cmd_supervisor_report(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = load_latest_supervisor_state(root, config)
    if not state:
        raise RuntimeError("no supervisor run state found")
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    report_path = Path(str(state.get("report_path") or ""))
    if not report_path.is_absolute():
        report_path = (root / report_path).resolve()
    if args.path:
        print(str(report_path))
        return 0
    if not report_path.exists():
        raise RuntimeError(f"supervisor report does not exist yet: {report_path}")
    print(report_path.read_text(encoding="utf-8"), end="")
    return 0


def cmd_supervisor_stop(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = request_supervisor_stop(root, config, reason=str(args.reason or "operator_requested"))
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"supervisor stop requested: run_id={payload.get('run_id', '') or '*'}")
        if payload.get("reason"):
            print(f"reason: {payload.get('reason')}")
    return 0


def cmd_supervisor_checkpoint(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    has_selection = bool(args.task_id or args.task_prefix or args.sprint)
    task_ids = (
        select_task_ids(
            root,
            config,
            task_ids=list(args.task_id or []),
            task_prefixes=list(args.task_prefix or []),
            sprint=str(args.sprint or ""),
        )
        if has_selection
        else []
    )
    payload = build_supervisor_checkpoint(
        root,
        config,
        task_ids,
        message=str(args.message or "checkpoint: supervisor verified work"),
        apply=bool(args.apply),
        allow_uncovered=bool(args.allow_uncovered),
        repo_filter=str(args.repo or ""),
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_checkpoint_plan(payload.get("plan") or {})
        if payload.get("results"):
            print_checkpoint_results({"dry_run": not bool(args.apply), "results": payload.get("results") or []})
        if payload.get("reason"):
            print(f"reason: {payload.get('reason')}")
    return 0 if payload.get("status") in {"ready", "dry_run", "committed"} else 1


def cmd_supervisor_audit_acceptance(args: argparse.Namespace) -> int:
    """Dry-run scan of tasks.json for tasks whose verified state would fail pre_approval_check."""

    from orchx.domains.supervision.acceptance_check import audit_existing_tasks
    from orchx.execution.isolated_workspace import load_metadata as load_isolated_metadata

    root = repo_root(args.root)
    tasks = load_tasks(root)
    prefixes = [str(p).strip() for p in (args.task_prefix or []) if str(p).strip()]
    if prefixes:
        tasks = {
            task_id: task
            for task_id, task in tasks.items()
            if any(task_id.startswith(prefix) for prefix in prefixes)
        }
    findings = audit_existing_tasks(
        tasks,
        metadata_loader=lambda task_id: load_isolated_metadata(root, task_id),
        artifact_root=root,
    )
    payload = {
        "status": "ok" if not findings else "blocked",
        "scanned": len(tasks),
        "blocked_count": len(findings),
        "findings": findings,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"audit-acceptance: scanned={payload['scanned']} blocked={payload['blocked_count']}")
        for item in findings:
            print(
                f"- {item['task_id']} status={item['status']} verify={item['verify_status']} reason={item['reason']}"
            )
            for name, detail in (item.get("checks") or {}).items():
                if not detail.get("ok"):
                    print(f"    {name}: {detail.get('reason') or 'blocked'}")
    return 0 if not findings else 1


def cmd_supervisor_audit_shape(args: argparse.Namespace) -> int:
    """Dry-run scan selected tasks through patch-shape and receipt gates."""

    from orchx.execution.worker_receipts import load_bugfix_receipt
    from orchx.supervision.autopilot.runner import (
        load_worker_run_receipt,
        load_worker_sync_back_receipt,
    )
    from orchx.supervision.patch_shape import audit_patch_shape, write_patch_shape_report

    root = repo_root(args.root)
    config = load_config(root)
    tasks = load_tasks(root)
    explicit = [str(item).strip() for item in (args.task_id or []) if str(item).strip()]
    prefixes = [str(item).strip() for item in (args.task_prefix or []) if str(item).strip()]
    if explicit:
        selected = [task_id for task_id in explicit if task_id in tasks]
    elif prefixes:
        selected = [task_id for task_id in sorted(tasks) if any(task_id.startswith(prefix) for prefix in prefixes)]
    else:
        selected = sorted(tasks)

    reports: list[dict[str, Any]] = []
    for task_id in selected:
        task = tasks.get(task_id) or {}
        run_receipt = load_worker_run_receipt(root, task_id, task)
        sync_receipt = load_worker_sync_back_receipt(root, task_id, task)
        bugfix_receipt = load_bugfix_receipt(root, task_id, task)
        report = audit_patch_shape(
            root,
            config,
            task_id,
            task,
            sync_back_receipt=sync_receipt,
            run_receipt=run_receipt,
            bugfix_receipt=bugfix_receipt,
        )
        write_patch_shape_report(root, task_id, task, report)
        reports.append(report)

    blocked = [item for item in reports if item.get("status") == "blocked"]
    payload = {
        "status": "blocked" if blocked else "ok",
        "scanned": len(reports),
        "blocked_count": len(blocked),
        "reports": reports,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"audit-shape: scanned={payload['scanned']} blocked={payload['blocked_count']}")
        for report in reports:
            if report.get("status") not in {"blocked", "warning"}:
                continue
            print(
                "- {task} status={status} critical={critical} warnings={warnings}".format(
                    task=report.get("task_id", ""),
                    status=report.get("status", ""),
                    critical=report.get("critical_count", 0),
                    warnings=report.get("warning_count", 0),
                )
            )
            for finding in (report.get("findings") or [])[:5]:
                print(
                    "    {severity} {category} {path}:{line} {message}".format(
                        severity=finding.get("severity", ""),
                        category=finding.get("category", ""),
                        path=finding.get("path", ""),
                        line=finding.get("line", 0),
                        message=finding.get("message", ""),
                    )
                )
    return 0 if not blocked else 1


def cmd_supervisor_backup(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = create_source_backup(
        root,
        config,
        profile=str(args.profile or ""),
        output_dir=str(args.output_dir or ""),
        source_root=str(args.source_root or ""),
    )
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"backup: {payload.get('status')} {payload.get('path')}")
        print(f"files: {payload.get('file_count')} excluded-path-check={payload.get('excluded_path_check')}")
    return 0 if payload.get("status") == "created" and payload.get("excluded_path_check") == "passed" else 1


def cmd_planning_run(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    runner = PlanningRunner(root, config, planning_options_from_args(args))
    state = runner.run()
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print_planning_state(state)
    return 0


def cmd_planning_status(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = planning_status(root, config)
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print_planning_state(state)
    return 0


def cmd_planning_report(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    state = load_latest_planning_state(root, config)
    if not state:
        raise RuntimeError("no planning run state found")
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return 0
    report_path = Path(str(state.get("report_path") or ""))
    if not report_path.is_absolute():
        report_path = (root / report_path).resolve()
    if args.path:
        print(str(report_path))
        return 0
    if not report_path.exists():
        raise RuntimeError(f"planning report does not exist yet: {report_path}")
    print(report_path.read_text(encoding="utf-8"), end="")
    return 0


def dispatch_preflight(
    root: Path,
    config: dict[str, Any],
    modules: list[str],
    *,
    allow_no_sandbox: bool,
    timeout: float,
    provider_id: str = "",
) -> dict[str, Any]:
    workspace = resolve_workspace_path(root, config, "workspace.target").resolve()
    modes = dispatch_preflight_modes(config, allow_no_sandbox=allow_no_sandbox)
    results = []
    recommended_modes: set[str] = set()
    repository = StateRepository(root)

    for module in modules:
        task = repository.get_task(module)
        task_id = module if task else None
        if task_id and task:
            scope_result = build_scope_path_preflight(root, config, task_id, task)
            if scope_result.get("status") != "ok":
                reason = str(scope_result.get("reason") or "task scope path preflight failed")
                print(f"preflight result {module}: status=scope_blocked recommended=- reason={reason}", flush=True)
                try:
                    repository.mutate_task(task_id, "block", {"reason": f"scope_blocked: {reason}"})
                except ValueError:
                    pass
                results.append(
                    {
                        "module": module,
                        "task_id": task_id,
                        "status": "scope_blocked",
                        "blocked": True,
                        "reason": reason,
                        "recommended_mode": "",
                        "scope_path_preflight": scope_result,
                    }
                )
                continue
        print(f"preflight checking {module}: modes={','.join(modes)}", flush=True)
        result = build_preflight_result(
            root,
            config,
            workspace,
            modes=modes,
            allow_no_sandbox=allow_no_sandbox,
            timeout=timeout,
            task_id=task_id,
            provider_id=provider_id,
        )
        decision = result.get("decision", {})
        status = str(decision.get("status") or "")
        reason = str(decision.get("reason") or "preflight failed")
        recommended = str(decision.get("recommended_mode") or "")
        if recommended:
            recommended_modes.add(recommended)
        blocked = status not in {"ok", "ok_with_no_sandbox", "ok_review_only"}
        print(
            "preflight result {module}: status={status} recommended={recommended} reason={reason}".format(
                module=module,
                status=status or "unknown",
                recommended=recommended or "-",
                reason=reason,
            ),
            flush=True,
        )
        if blocked and task_id:
            try:
                repository.mutate_task(task_id, "block", {"reason": f"infrastructure_blocked: {reason}"})
            except ValueError:
                pass
        results.append(
            {
                "module": module,
                "task_id": task_id or "",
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


def dispatch_preflight_modes(config: dict[str, Any], *, allow_no_sandbox: bool) -> list[str]:
    """Choose Codex probe modes for dispatch without fighting the configured mode."""

    configured = str(config_get(config, "codex.execution_mode", "sandbox") or "sandbox").strip().lower()
    if configured in {"no-sandbox", "nosandbox", "danger-full-access"}:
        return ["no-sandbox"] if allow_no_sandbox else ["sandbox"]
    return ["sandbox", "no-sandbox"] if allow_no_sandbox else ["sandbox"]


def cmd_shadow_build(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    workspace = resolve_path(root, args.workspace) if args.workspace else resolve_workspace_path(root, config, "workspace.target")
    output_path = resolve_shadow_index_path(root, config, args.output)
    skip_dirs = shadow_skip_dirs(config, args.skip_dir)
    max_file_bytes = args.max_file_bytes or int(config_get(config, "shadow.max_file_bytes", 120_000))
    max_files = args.max_files or int(config_get(config, "shadow.max_files", 50_000))

    index = build_shadow_index(
        workspace,
        skip_dirs=skip_dirs,
        max_file_bytes=max_file_bytes,
        max_files=max_files,
    )
    write_shadow_index(index, output_path)
    summary = {
        "index_path": str(output_path),
        "workspace": index.get("workspace", ""),
        "revision": index.get("revision", ""),
        "counts": index.get("counts", {}),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        counts = summary["counts"]
        print(f"shadow_index: {output_path}")
        print(f"workspace: {summary['workspace']}")
        print(f"revision: {summary['revision']}")
        print(
            "files={files} code_files={code_files} edges={edges} tests={tests}".format(
                files=counts.get("files", 0),
                code_files=counts.get("code_files", 0),
                edges=counts.get("edges", 0),
                tests=counts.get("tests", 0),
            )
        )
    return 0


def cmd_shadow_query(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    index = load_or_refresh_shadow_index(root, config, args.index)
    result = query_file(index, args.path)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_query_result(result)
    return 0


def cmd_shadow_impact(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    index = load_or_refresh_shadow_index(root, config, args.index)
    result = impact_for_paths(index, args.paths, depth=args.depth)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_impact_result(result)
    return 0


def cmd_shadow_context(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    index = load_or_refresh_shadow_index(root, config, args.index)
    task = find_task_payload(root, args.task_id)
    result = context_for_task(index, task, role=args.role)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print_context_result(result)
    return 0


def cmd_tool_list(args: argparse.Namespace) -> int:
    tools = list_tool_specs()
    if args.json:
        print(json.dumps({"tools": tools}, ensure_ascii=False, indent=2))
    else:
        for tool in tools:
            available = "available" if tool.get("available") else "unavailable"
            writable = "write" if tool.get("can_write") else "read-only"
            print(f"{tool.get('name', '')}: {available}, {writable}, {tool.get('kind', '')}")
            description = str(tool.get("description") or "").strip()
            if description:
                print(f"  {description}")
    return 0


def cmd_tool_search(args: argparse.Namespace) -> int:
    result = search_tool_specs(args.query, limit=args.limit)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        matches = result.get("matches", [])
        if not matches:
            print("no matches")
            return 0
        for tool in matches:
            print(f"{tool.get('name', '')}: {tool.get('kind', '')} score={tool.get('score', 0)}")
            if tool.get("description"):
                print(f"  {tool.get('description', '')}")
    return 0


def cmd_tool_describe(args: argparse.Namespace) -> int:
    result = describe_tool_spec(args.tool_id)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{result.get('name', '')}: {result.get('kind', '')}")
        print(f"  {result.get('description', '')}")
    return 0


def cmd_tool_run(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = build_tool_context_payload(root, config, args)
    if args.output:
        write_context_artifact(payload, resolve_path(root, args.output))
    if args.json or not args.output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_tool_context_summary(payload, args.output)
    return 0


def cmd_context_build(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = build_tool_context_payload(root, config, args, provider=args.provider)
    if args.output:
        write_context_artifact(payload, resolve_path(root, args.output))
    if args.json or not args.output:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print_tool_context_summary(payload, args.output)
    return 0


def cmd_context_pack(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    payload = build_context_pack(
        root,
        args.task_id,
        role=args.role,
        request_type=args.request_type,
        requested_paths=list(args.path or []),
        reason=args.reason,
        request_id=args.request_id,
    )
    if args.output:
        output = resolve_path(root, args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    elif args.persist:
        persist_context_pack(root, args.task_id, payload, request_id=args.request_id)
    if args.json or not args.output:
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"context pack written: {args.output}")
    return 0


def cmd_context_request(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    result = record_context_request(
        root,
        args.task_id,
        role=args.role,
        request_type=args.request_type,
        requested_paths=list(args.path or []),
        reason=args.reason,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(f"{args.task_id}: context_request={result.get('status', '')} pack={result.get('context_pack', '')}")
    return 0


def cmd_context_show(args: argparse.Namespace) -> int:
    root = repo_root(args.root)
    config = load_config(root)
    payload = show_ref(root, config, args.ref)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"ref: {payload.get('ref', '')}")
        print(f"path: {payload.get('path', '')}")
        print(f"exists: {payload.get('exists', False)}")
        print(f"format: {payload.get('format', '')}")
        if payload.get("summary"):
            print("summary:")
            print(json.dumps(payload.get("summary"), ensure_ascii=False, indent=2))
        elif payload.get("preview"):
            print_list("preview", payload.get("preview", []))
        if payload.get("error"):
            print(f"error: {payload.get('error')}")
    return 0


def build_tool_context_payload(
    root: Path,
    config: dict[str, Any],
    args: argparse.Namespace,
    *,
    provider: str | None = None,
) -> dict[str, Any]:
    workspace = resolve_path(root, args.workspace) if args.workspace else resolve_workspace_path(root, config, "workspace.target")
    return run_context_provider(
        provider or args.provider,
        workspace,
        changed_paths=list(args.changed or []),
        skip_dirs=shadow_skip_dirs(config, list(args.skip_dir or [])),
        max_file_bytes=args.max_file_bytes or int(config_get(config, "shadow.max_file_bytes", 120_000)),
        max_files=args.max_files or int(config_get(config, "shadow.max_files", 50_000)),
        depth=int(args.depth),
    )


def run_commands(
    root: Path,
    config: dict[str, Any],
    commands: list[tuple[str, list[str]]],
    *,
    remote: bool,
    parallel: int,
    env_overrides: dict[str, str] | None = None,
) -> int:
    log_dir = resolve_path(root, config_get(config, "logging.dir", "state/logs"))
    log_dir.mkdir(parents=True, exist_ok=True)
    pending = list(commands)
    running: list[tuple[str, subprocess.Popen[bytes], Any, Path]] = []
    worst_exit = 0
    prefix = "remote" if remote else "worker"
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)

    while pending or running:
        while pending and len(running) < parallel:
            module, command = pending.pop(0)
            log_path = log_dir / f"{prefix}-{safe_name(module)}.log"
            handle = log_path.open("wb")
            print(f"start {module}: {shlex.join(command)}")
            process = subprocess.Popen(command, cwd=root, stdout=handle, stderr=subprocess.STDOUT, env=env)
            running.append((module, process, handle, log_path))

        time.sleep(0.5)
        still_running = []
        for module, process, handle, log_path in running:
            code = process.poll()
            if code is None:
                still_running.append((module, process, handle, log_path))
                continue
            handle.close()
            print(f"finish {module}: exit={code} log={log_path}")
            worst_exit = max(worst_exit, code or 0)
        running = still_running

    return worst_exit
















if __name__ == "__main__":
    raise SystemExit(main())
