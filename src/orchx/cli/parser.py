"""Argument parser construction for the OrchX CLI."""

from __future__ import annotations

import argparse
from typing import Any


def add_autopilot_run_options(parser: argparse.ArgumentParser) -> None:
    """Attach project-neutral unattended supervisor options."""

    parser.add_argument("--label", default="autopilot", help="Human-readable run label.")
    parser.add_argument("--sprint", default="", help="Sprint number to read from config sprint_modules.")
    parser.add_argument("--module", action="append", default=[], help="Task/module id to include. Repeatable.")
    parser.add_argument("--task-id", action="append", default=[], help="Explicit task id to include. Repeatable.")
    parser.add_argument("--task-prefix", action="append", default=[], help="Task id prefix to include. Repeatable.")
    parser.add_argument("--max-waves", type=int, default=1, help="Maximum dispatch/review waves.")
    parser.add_argument("--parallel", type=int, default=1, help="Maximum concurrent workers per wave.")
    parser.add_argument("--budget-hours", type=float, default=1.0, help="Wall-clock budget before stopping.")
    parser.add_argument("--interval", type=float, default=10.0, help="Seconds to wait between waves.")
    parser.add_argument("--allow-no-sandbox", action="store_true", help="Allow trusted no-sandbox fallback.")
    parser.add_argument("--skip-preflight", action="store_true", help="Skip worker dispatch preflight.")
    parser.add_argument("--remote", action="store_true", help="Use scripts/run-remote-worker.sh.")
    parser.add_argument("--provider", default="", help="Worker provider id for local dispatch.")
    parser.add_argument(
        "--stop-on",
        choices=["critical", "failure", "none"],
        default="critical",
        help="Stop policy after failed review or dispatch.",
    )
    parser.add_argument(
        "--git-cadence",
        choices=["off", "per-task", "timed"],
        default="off",
        help="Git checkpoint planning cadence for long runs; records safe plans and never commits by itself.",
    )
    parser.add_argument(
        "--git-cadence-minutes",
        type=float,
        default=60.0,
        help="Minutes between timed git checkpoint policy ticks.",
    )
    parser.add_argument(
        "--completion-policy",
        choices=["stop", "residual-tasks", "continue-project"],
        default="stop",
        help="Policy after the selected task cards are exhausted.",
    )
    parser.add_argument(
        "--verification",
        choices=["affected-tests", "audit-only"],
        default="affected-tests",
        help="Supervisor verification mode for review tasks.",
    )
    parser.add_argument(
        "--approval-mode",
        choices=["hold", "auto"],
        default="hold",
        help="Hold clean reviews for an explicit Supervisor decision, or auto-approve affected-tests only.",
    )
    parser.add_argument("--command-timeout", type=float, default=600.0, help="Timeout for each affected_tests command.")
    parser.add_argument("--audit-log-lines", type=int, default=120, help="Worker log tail lines for built-in audit.")
    parser.add_argument(
        "--shadow-refresh",
        choices=["wave", "off"],
        default="wave",
        help="Refresh the shadow index before each wave.",
    )
    parser.add_argument("--no-reuse-probe", action="store_true", help="Disable reuse-first advisory probes.")
    parser.add_argument(
        "--positioning-doc",
        action="append",
        default=[],
        help="Project positioning document to include in alignment context. Repeatable.",
    )
    parser.add_argument(
        "--browser-smoke-command",
        action="append",
        default=[],
        help="Headless browser or real UI smoke command to run per wave. Repeatable.",
    )
    parser.add_argument(
        "--click-verify-command",
        action="append",
        default=[],
        help="Dedicated browser-click verifier agent command to run after each wave. Repeatable.",
    )
    parser.add_argument("--no-click-verifier", action="store_true", help="Disable configured click verifier agent.")
    parser.add_argument("--dry-run", action="store_true", help="Plan waves without launching workers.")


def build_parser(callbacks: dict[str, Any]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orchx",
        description="Supervise OrchX agents from the command line.",
    )
    parser.add_argument(
        "--root",
        default=".",
        help="OrchX repository root. Defaults to the current directory.",
    )
    subparsers = parser.add_subparsers(dest="command")

    config_parser = subparsers.add_parser("config", help="Show effective OrchX config.")
    config_parser.add_argument("config_action", nargs="?", choices=["show", "validate"], default="show")
    config_parser.add_argument("--json", action="store_true", help="Print JSON.")
    config_parser.set_defaults(func=callbacks["cmd_config"])

    register_parser = subparsers.add_parser(
        "register",
        aliases=["reg"],
        help="Register mission task cards into state/tasks.json.",
    )
    register_parser.add_argument(
        "target",
        nargs="?",
        help="Sprint number or mission markdown file. Defaults to profile.default_sprint.",
    )
    register_parser.add_argument("--sprint", default="", help="Sprint number. Overrides mission filename inference.")
    register_parser.add_argument("--mission", default="", help="Mission markdown file to register.")
    register_parser.add_argument("--task-prefix", default="", help="Only register task ids with this prefix.")
    register_parser.add_argument("--dry-run", action="store_true", help="Preview without writing config, tasks, or events.")
    register_parser.add_argument(
        "--no-config-update",
        action="store_true",
        help="Do not add mission-file task ids to config.toml sprint_modules.",
    )
    register_parser.add_argument("--json", action="store_true", help="Print JSON.")
    register_parser.add_argument("--lanes", action="store_true", help="Include a read-only lanes readiness report.")
    register_parser.add_argument(
        "--parallel",
        type=int,
        default=None,
        help="Prospective worker parallelism for --lanes. Defaults to dispatch parallel config.",
    )
    register_parser.set_defaults(func=callbacks["cmd_register"])

    doctor_parser = subparsers.add_parser("doctor", help="Check local or remote Codex setup.")
    doctor_parser.add_argument("--remote", help="SSH host to inspect.")
    doctor_parser.add_argument(
        "--ssh-opt",
        action="append",
        default=[],
        help="Extra ssh option, for example: -o StrictHostKeyChecking=no",
    )
    doctor_parser.add_argument(
        "--strict",
        action="store_true",
        help="Return non-zero when inspected Codex settings do not match config.toml.",
    )
    doctor_parser.add_argument(
        "--exec-smoke",
        action="store_true",
        help="Run a real local codex exec prompt and require the expected token.",
    )
    doctor_parser.add_argument("--workspace", help="Workspace for --exec-smoke. Defaults to config workspace.target.")
    doctor_parser.add_argument("--timeout", type=float, default=90.0, help="Timeout for --exec-smoke in seconds.")
    doctor_parser.add_argument("--json", action="store_true", help="Print JSON.")
    doctor_parser.set_defaults(func=callbacks["cmd_doctor"])

    preflight_parser = subparsers.add_parser("preflight", help="Probe worker provider execution and workspace write modes.")
    preflight_parser.add_argument("--workspace", help="Workspace path. Defaults to config workspace.target.")
    preflight_parser.add_argument("--task", help="Task id used for task-level write_scope probing.")
    preflight_parser.add_argument("--provider", default="", help="Worker provider id to probe. Defaults to task/config resolution.")
    preflight_parser.add_argument(
        "--mode",
        choices=["sandbox", "no-sandbox", "both"],
        default="sandbox",
        help="Codex execution mode to probe. no-sandbox requires --allow-no-sandbox unless config allows it.",
    )
    preflight_parser.add_argument(
        "--allow-no-sandbox",
        action="store_true",
        help="Permit a no-sandbox probe for trusted local workspaces.",
    )
    preflight_parser.add_argument("--timeout", type=float, default=90.0, help="Codex probe timeout in seconds.")
    preflight_parser.add_argument("--json", action="store_true", help="Print JSON.")
    preflight_parser.set_defaults(func=callbacks["cmd_preflight"])

    status_parser = subparsers.add_parser("status", help="Show current task status.")
    status_parser.add_argument("--json", action="store_true", help="Print full snapshot JSON.")
    status_parser.set_defaults(func=callbacks["cmd_status"])

    workflow_parser = subparsers.add_parser("workflow", help="Show or set the supervisor workflow state.")
    workflow_subparsers = workflow_parser.add_subparsers(dest="workflow_command")
    workflow_show = workflow_subparsers.add_parser("show", help="Show current workflow state.")
    workflow_show.add_argument("--json", action="store_true", help="Print JSON.")
    workflow_show.set_defaults(func=callbacks["cmd_workflow_show"])
    workflow_set = workflow_subparsers.add_parser("set", help="Set current workflow state.")
    workflow_set.add_argument("state", choices=sorted(callbacks["WORKFLOW_STATES"]), help="Workflow state.")
    workflow_set.add_argument("--note", default="", help="Short supervisor note.")
    workflow_set.add_argument("--actor", default="supervisor", help="State transition actor.")
    workflow_set.add_argument("--json", action="store_true", help="Print JSON.")
    workflow_set.set_defaults(func=callbacks["cmd_workflow_set"])

    watch_parser = subparsers.add_parser("watch", help="Poll and print current task status.")
    watch_parser.add_argument("--once", action="store_true", help="Print one snapshot and exit.")
    watch_parser.add_argument("--json", action="store_true", help="Print snapshot JSON.")
    watch_parser.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds.")
    watch_parser.add_argument("--max-seconds", type=float, help="Maximum time to watch before exiting.")
    watch_parser.set_defaults(func=callbacks["cmd_watch"])

    stage_audit_parser = subparsers.add_parser("stage-audit", help="Audit a set of tasks as one stage.")
    stage_audit_parser.add_argument("--label", default="", help="Human-readable stage label.")
    stage_audit_parser.add_argument(
        "--task-prefix",
        action="append",
        default=[],
        help="Task id prefix to include. Repeatable.",
    )
    stage_audit_parser.add_argument(
        "--task-id",
        action="append",
        default=[],
        help="Explicit task id to include. Repeatable.",
    )
    stage_audit_parser.add_argument("--json", action="store_true", help="Print JSON.")
    stage_audit_parser.set_defaults(func=callbacks["cmd_stage_audit"])

    landing_audit_parser = subparsers.add_parser("landing-audit", help="Audit landed task changes, sync-back receipts, and evidence.")
    landing_audit_parser.add_argument("--sprint", default="", help="Sprint number to include, for example 160.")
    landing_audit_parser.add_argument(
        "--include",
        default="",
        help="Comma-separated extra sprint numbers to include, for example 156,158,159.",
    )
    landing_audit_parser.add_argument("--task-id", action="append", default=[], help="Explicit task id to include. Repeatable.")
    landing_audit_parser.add_argument("--json", action="store_true", help="Print JSON.")
    landing_audit_parser.set_defaults(func=callbacks["cmd_landing_audit"])

    global_review_parser = subparsers.add_parser("global-review", help="Run global read-only Cartographer/Warden review.")
    global_review_subparsers = global_review_parser.add_subparsers(dest="global_review_command")

    global_review_scan = global_review_subparsers.add_parser("scan", help="Run the Cartographer implementation scan.")
    global_review_scan.add_argument("--profile", default="", help="Profile id. Defaults to config profile.id.")
    global_review_scan.add_argument(
        "--mode",
        choices=["incremental", "full"],
        default="incremental",
        help="Scan mode label. The MVP scanner is deterministic and read-only in both modes.",
    )
    global_review_scan.add_argument("--workspace", default="", help="Optional workspace path override for read-only gray scans.")
    global_review_scan.add_argument("--json", action="store_true", help="Print JSON.")
    global_review_scan.set_defaults(func=callbacks["cmd_global_review_scan"])

    global_review_align = global_review_subparsers.add_parser("align", help="Run Global Alignment Warden against an implementation map.")
    global_review_align.add_argument("--profile", default="", help="Profile id. Defaults to implementation map profile/config profile.id.")
    global_review_align.add_argument("--implementation-map", required=True, help="Path to implementation_map.json.")
    global_review_align.add_argument("--ledger", default="", help="Optional requirement-ledger.yaml path override.")
    global_review_align.add_argument("--json", action="store_true", help="Print JSON.")
    global_review_align.set_defaults(func=callbacks["cmd_global_review_align"])

    global_review_findings = global_review_subparsers.add_parser("findings", help="List Global Alignment Warden findings.")
    global_review_findings.add_argument("--profile", default="", help="Profile id filter.")
    global_review_findings.add_argument("--open", action="store_true", help="Show unresolved findings only.")
    global_review_findings.add_argument("--json", action="store_true", help="Print JSON.")
    global_review_findings.set_defaults(func=callbacks["cmd_global_review_findings"])

    global_review_adjudicate = global_review_subparsers.add_parser("adjudicate", help="Record a Supervisor adjudication for a global finding.")
    global_review_adjudicate.add_argument("finding_id", help="Finding id, for example GA-1234ABCD.")
    global_review_adjudicate.add_argument("decision", choices=["accept", "waive", "false_positive", "supersede"], help="Supervisor decision.")
    global_review_adjudicate.add_argument("--rationale", required=True, help="Supervisor rationale.")
    global_review_adjudicate.add_argument("--evidence", action="append", default=[], help="Evidence reference. Repeatable.")
    global_review_adjudicate.add_argument("--artifact-ref", action="append", default=[], help="Artifact/hash reference. Repeatable.")
    global_review_adjudicate.add_argument("--actor", default="supervisor", help="Decision actor.")
    global_review_adjudicate.add_argument("--json", action="store_true", help="Print JSON.")
    global_review_adjudicate.set_defaults(func=callbacks["cmd_global_review_adjudicate"])

    global_review_emit_task = global_review_subparsers.add_parser("emit-task", help="Render a task-card draft for an accepted global finding.")
    global_review_emit_task.add_argument("finding_id", help="Finding id.")
    global_review_emit_task.add_argument("--dry-run", action="store_true", default=True, help="Print the task-card draft without writing state. This is the MVP default.")
    global_review_emit_task.add_argument("--json", action="store_true", help="Print JSON.")
    global_review_emit_task.set_defaults(func=callbacks["cmd_global_review_emit_task"])

    global_review_gate = global_review_subparsers.add_parser("gate", help="Evaluate global-review checkpoint gate status.")
    global_review_gate.add_argument("--profile", default="", help="Profile id filter.")
    global_review_gate.add_argument("--json", action="store_true", help="Print JSON.")
    global_review_gate.set_defaults(func=callbacks["cmd_global_review_gate"])

    global_review_status = global_review_subparsers.add_parser("status", help="Show the latest global-review summary.")
    global_review_status.add_argument("--profile", default="", help="Profile id filter.")
    global_review_status.add_argument("--json", action="store_true", help="Print JSON.")
    global_review_status.set_defaults(func=callbacks["cmd_global_review_status"])

    checkpoint_parser = subparsers.add_parser(
        "checkpoint",
        help="Plan or create git checkpoints for verified task changes.",
    )
    checkpoint_subparsers = checkpoint_parser.add_subparsers(dest="checkpoint_command")

    checkpoint_status = checkpoint_subparsers.add_parser(
        "status",
        help="Show dirty files mapped to verified task write_scope.",
    )
    checkpoint_status.add_argument("--task-id", action="append", default=[], help="Verified task id to include. Repeatable.")
    checkpoint_status.add_argument("--repo", default="", help="Repository relative path or absolute root to inspect.")
    checkpoint_status.add_argument("--json", action="store_true", help="Print JSON.")
    checkpoint_status.set_defaults(func=callbacks["cmd_checkpoint_status"])

    checkpoint_commit = checkpoint_subparsers.add_parser(
        "commit",
        help="Commit covered verified-task files per repository.",
    )
    checkpoint_commit.add_argument("--task-id", action="append", default=[], help="Verified task id to include. Repeatable.")
    checkpoint_commit.add_argument("--repo", default="", help="Repository relative path or absolute root to commit.")
    checkpoint_commit.add_argument("--message", required=True, help="Git commit message.")
    checkpoint_commit.add_argument("--apply", action="store_true", help="Actually create commits. Defaults to dry-run.")
    checkpoint_commit.add_argument(
        "--allow-uncovered",
        action="store_true",
        help="Allow committing covered files while uncovered dirty files remain.",
    )
    checkpoint_commit.add_argument("--json", action="store_true", help="Print JSON.")
    checkpoint_commit.set_defaults(func=callbacks["cmd_checkpoint_commit"])

    prep_parser = subparsers.add_parser("prep", help="Build a contract-bounded agent packet for a task.")
    prep_parser.add_argument("task_id", help="Task id from state/tasks.json.")
    prep_parser.add_argument(
        "--role",
        choices=["architect", "executor", "verifier", "supervisor", "auditor", "click_verifier"],
        default="executor",
        help="Agent role receiving the packet.",
    )
    prep_parser.add_argument("--index", help="Shadow index path. Defaults to config shadow.root/shadow.index_file.")
    prep_parser.add_argument(
        "--tool-context",
        action="append",
        default=[],
        help="External tool/context JSON artifact to include in the agent packet. Repeatable.",
    )
    prep_parser.add_argument(
        "--inline-tool-contexts",
        action="store_true",
        help="Inline full tool/context JSON artifacts instead of compact summaries.",
    )
    prep_parser.add_argument("--json", action="store_true", help="Print JSON.")
    prep_parser.set_defaults(func=callbacks["cmd_prep"])

    audit_parser = subparsers.add_parser("audit", help="Run the built-in read-only structured audit for a task.")
    audit_parser.add_argument("task_id", help="Task id from state/tasks.json.")
    audit_parser.add_argument("--index", help="Shadow index path. Defaults to config shadow.root/shadow.index_file.")
    audit_parser.add_argument("--lines", type=int, default=80, help="Worker log tail lines to inspect.")
    audit_parser.add_argument("--json", action="store_true", help="Print JSON.")
    audit_parser.set_defaults(func=callbacks["cmd_audit"])

    auditor_parser = subparsers.add_parser("auditor", help="Record one independent auditor advisory report.")
    auditor_parser.add_argument("task_id", help="Task id from state/tasks.json.")
    auditor_parser.add_argument("--file", required=True, help="Auditor report file to record.")
    auditor_parser.add_argument("--auditor", default="independent-auditor", help="Auditor name.")
    auditor_parser.add_argument("--force", action="store_true", help="Replace an existing independent auditor report.")
    auditor_parser.add_argument("--json", action="store_true", help="Print JSON.")
    auditor_parser.set_defaults(func=callbacks["cmd_auditor_record"])

    decision_parser = subparsers.add_parser("decision", help="Record an explicit supervisor decision.")
    decision_parser.add_argument("task_id", help="Task id from state/tasks.json.")
    decision_parser.add_argument(
        "decision",
        choices=[
            "accept_auditor",
            "reject_auditor",
            "request_evidence",
            "forward_to_executor",
            "approve",
            "merge",
            "authorize_delete",
            "reject",
            "wait",
            "split_followup",
        ],
        help="Supervisor decision to record. This records rationale; task status changes still go through task actions.",
    )
    decision_parser.add_argument("--rationale", required=True, help="Concrete supervisor rationale.")
    decision_parser.add_argument("--auditor-report", help="Path to the advisory report this decision addresses.")
    decision_parser.add_argument("--json", action="store_true", help="Print JSON.")
    decision_parser.set_defaults(func=callbacks["cmd_decision"])

    scope_parser = subparsers.add_parser("scope", help="Request or decide write_scope expansion.")
    scope_subparsers = scope_parser.add_subparsers(dest="scope_command")

    scope_request = scope_subparsers.add_parser("request", help="Record a worker request for extra write_scope.")
    scope_request.add_argument("task_id", help="Task id from state/tasks.json.")
    scope_request.add_argument("--path", action="append", default=[], required=True, help="Requested path. Repeatable.")
    scope_request.add_argument("--reason", required=True, help="Why this extra path is required.")
    scope_request.add_argument("--requester", default="", help="Worker or agent requesting the expansion.")
    scope_request.add_argument("--json", action="store_true", help="Print JSON.")
    scope_request.set_defaults(func=callbacks["cmd_scope_request"])

    scope_decide = scope_subparsers.add_parser("decide", help="Approve or reject a pending scope expansion request.")
    scope_decide.add_argument("task_id", help="Task id from state/tasks.json.")
    scope_decide.add_argument("request_id", help="Request id or 1-based ordinal.")
    scope_decide.add_argument("decision", choices=["approve", "reject"], help="Supervisor decision.")
    scope_decide.add_argument("--rationale", required=True, help="Concrete supervisor rationale.")
    scope_decide.add_argument("--decider", default="supervisor", help="Supervisor identity.")
    scope_decide.add_argument("--json", action="store_true", help="Print JSON.")
    scope_decide.set_defaults(func=callbacks["cmd_scope_decide"])

    intervention_parser = subparsers.add_parser(
        "intervention",
        help="Send, list, or resolve live supervisor interventions for workers.",
    )
    intervention_subparsers = intervention_parser.add_subparsers(dest="intervention_command")
    intervention_send = intervention_subparsers.add_parser("send", help="Send a live message to a task/agent.")
    intervention_send.add_argument("task_id", help="Task id receiving the intervention.")
    intervention_send.add_argument("--message", required=True, help="Message to inject into the worker context.")
    intervention_send.add_argument("--actor", default="supervisor", help="Actor sending the intervention.")
    intervention_send.add_argument("--target", default="", help="Optional worker/agent target. Defaults to task owner.")
    intervention_send.add_argument("--kind", default="supervisor_message", help="Intervention kind.")
    intervention_send.add_argument("--response-required", action="store_true", help="Require explicit worker response evidence.")
    intervention_send.add_argument("--json", action="store_true", help="Print JSON.")
    intervention_send.set_defaults(func=callbacks["cmd_intervention_send"])

    intervention_list = intervention_subparsers.add_parser("list", help="List interventions.")
    intervention_list.add_argument("--task-id", default="", help="Filter by task id.")
    intervention_list.add_argument("--target", default="", help="Filter by target worker/agent.")
    intervention_list.add_argument("--status", default="open", help="Filter status. Use empty string for all.")
    intervention_list.add_argument("--limit", type=int, default=20, help="Maximum entries.")
    intervention_list.add_argument("--json", action="store_true", help="Print JSON.")
    intervention_list.set_defaults(func=callbacks["cmd_intervention_list"])

    intervention_resolve = intervention_subparsers.add_parser("resolve", help="Resolve one intervention.")
    intervention_resolve.add_argument("task_id", help="Task id.")
    intervention_resolve.add_argument("intervention_id", help="Intervention id.")
    intervention_resolve.add_argument("--actor", default="supervisor", help="Actor resolving the intervention.")
    intervention_resolve.add_argument("--resolution", default="", help="Resolution note.")
    intervention_resolve.add_argument("--json", action="store_true", help="Print JSON.")
    intervention_resolve.set_defaults(func=callbacks["cmd_intervention_resolve"])

    request_parser = subparsers.add_parser(
        "request",
        help="Manage structured agent hand-raise contract requests.",
    )
    request_subparsers = request_parser.add_subparsers(dest="request_command")
    request_list = request_subparsers.add_parser("list", help="List agent requests.")
    request_list.add_argument("--task-id", default="", help="Filter by task id.")
    request_list.add_argument("--status", default="open", help="Filter status. Use empty string for all.")
    request_list.add_argument("--type", default="", help="Filter request_type.")
    request_list.add_argument("--limit", type=int, default=50, help="Maximum entries.")
    request_list.add_argument("--json", action="store_true", help="Print JSON.")
    request_list.set_defaults(func=callbacks["cmd_request_list"])

    request_show = request_subparsers.add_parser("show", help="Show one agent request.")
    request_show.add_argument("request_id", help="Agent request id.")
    request_show.add_argument("--json", action="store_true", help="Print JSON.")
    request_show.set_defaults(func=callbacks["cmd_request_show"])

    request_route = request_subparsers.add_parser("route", help="Route a request to an owner task/lane.")
    request_route.add_argument("request_id", help="Agent request id.")
    request_route.add_argument("--owner", required=True, help="Task id, module, or lane that owns the response.")
    request_route.add_argument("--actor", default="supervisor", help="Routing actor.")
    request_route.add_argument("--json", action="store_true", help="Print JSON.")
    request_route.set_defaults(func=callbacks["cmd_request_route"])

    request_answer = request_subparsers.add_parser("answer", help="Record a provider response/export contract.")
    request_answer.add_argument("request_id", help="Agent request id.")
    request_answer.add_argument("--contract", required=True, help="Contract text or path to a contract file.")
    request_answer.add_argument("--actor", default="provider", help="Provider actor.")
    request_answer.add_argument("--json", action="store_true", help="Print JSON.")
    request_answer.set_defaults(func=callbacks["cmd_request_answer"])

    request_decide = request_subparsers.add_parser("decide", help="Accept or reject a request.")
    request_decide.add_argument("request_id", help="Agent request id.")
    decision_group = request_decide.add_mutually_exclusive_group(required=True)
    decision_group.add_argument("--accept", action="store_true", help="Accept the request/contract.")
    decision_group.add_argument("--reject", action="store_true", help="Reject the request/contract.")
    request_decide.add_argument("--reason", required=True, help="Supervisor rationale.")
    request_decide.add_argument("--actor", default="supervisor", help="Decision actor.")
    request_decide.add_argument("--json", action="store_true", help="Print JSON.")
    request_decide.set_defaults(func=callbacks["cmd_request_decide"])

    request_resolve = request_subparsers.add_parser("resolve", help="Resolve one request.")
    request_resolve.add_argument("request_id", help="Agent request id.")
    request_resolve.add_argument("--resolution", default="", help="Resolution note.")
    request_resolve.add_argument("--actor", default="supervisor", help="Resolving actor.")
    request_resolve.add_argument("--json", action="store_true", help="Print JSON.")
    request_resolve.set_defaults(func=callbacks["cmd_request_resolve"])

    agent_parser = subparsers.add_parser(
        "agent",
        help="Manage long-lived named agents and leases.",
    )
    agent_subparsers = agent_parser.add_subparsers(dest="agent_command")
    agent_create = agent_subparsers.add_parser("create", help="Register a long-lived named agent.")
    agent_create.add_argument("name", help="Agent name.")
    agent_create.add_argument("--role", default="executor", help="Agent role.")
    agent_create.add_argument("--domain", default="", help="Stable responsibility domain.")
    agent_create.add_argument("--task-id", default="--", help="Current task id, if any.")
    agent_create.add_argument("--capability", action="append", default=[], help="Capability label. Repeatable.")
    agent_create.add_argument("--context-ref", action="append", default=[], help="Reusable context ref. Repeatable.")
    agent_create.add_argument("--workspace-scope", action="append", default=[], help="Workspace scope owned by this agent. Repeatable.")
    agent_create.add_argument("--json", action="store_true", help="Print JSON.")
    agent_create.set_defaults(func=callbacks["cmd_agent_create"])

    agent_list = agent_subparsers.add_parser("list", help="List registered agents/workers.")
    agent_list.add_argument("--json", action="store_true", help="Print JSON.")
    agent_list.set_defaults(func=callbacks["cmd_agent_list"])

    agent_heartbeat = agent_subparsers.add_parser("heartbeat", help="Refresh an agent heartbeat.")
    agent_heartbeat.add_argument("name", help="Agent name.")
    agent_heartbeat.add_argument("--status", default="", help="Optional status update.")
    agent_heartbeat.add_argument("--task-id", default="", help="Optional task assignment update.")
    agent_heartbeat.add_argument("--json", action="store_true", help="Print JSON.")
    agent_heartbeat.set_defaults(func=callbacks["cmd_agent_heartbeat"])

    agent_remove = agent_subparsers.add_parser("remove", help="Remove a registered agent/worker.")
    agent_remove.add_argument("name", help="Agent name.")
    agent_remove.add_argument("--json", action="store_true", help="Print JSON.")
    agent_remove.set_defaults(func=callbacks["cmd_agent_remove"])

    worker_parser = subparsers.add_parser("worker", help="Observe worker lifecycle and startup evidence.")
    worker_subparsers = worker_parser.add_subparsers(dest="worker_command")
    worker_observe = worker_subparsers.add_parser("observe", help="Observe a worker log and record lifecycle evidence.")
    worker_observe.add_argument("worker_id", help="Worker id.")
    worker_observe.add_argument("--log", required=True, help="Worker log path.")
    worker_observe.add_argument("--json", action="store_true", help="Print JSON.")
    worker_observe.set_defaults(func=callbacks["cmd_worker_observe"])

    worker_ready = worker_subparsers.add_parser("ready", help="Show worker ready-handshake status.")
    worker_ready.add_argument("worker_id", help="Worker id.")
    worker_ready.add_argument("--json", action="store_true", help="Print JSON.")
    worker_ready.set_defaults(func=callbacks["cmd_worker_ready"])

    worker_evidence = worker_subparsers.add_parser("evidence", help="Show worker startup evidence bundle.")
    worker_evidence.add_argument("worker_id", help="Worker id.")
    worker_evidence.add_argument("--json", action="store_true", help="Print JSON.")
    worker_evidence.set_defaults(func=callbacks["cmd_worker_evidence"])

    worker_event = worker_subparsers.add_parser("event", help="Record a lifecycle event from a launcher.")
    worker_event.add_argument("worker_id", help="Worker id.")
    worker_event.add_argument("--status", required=True, help="Lifecycle status.")
    worker_event.add_argument("--task-id", default="", help="Related task id.")
    worker_event.add_argument("--kind", default="lifecycle", help="Event kind.")
    worker_event.add_argument("--detail", default="", help="Detail string.")
    worker_event.add_argument("--command", default="", help="Worker command, if known.")
    worker_event.add_argument("--cwd", default="", help="Worker cwd/workspace, if known.")
    worker_event.add_argument("--pid", default="", help="Worker launcher pid, if known.")
    worker_event.add_argument("--log", default="", help="Worker log path, if known.")
    worker_event.add_argument("--provider", default="", help="Worker provider id, if known.")
    worker_event.add_argument("--adapter", default="", help="Worker provider adapter, if known.")
    worker_event.add_argument("--model", default="", help="Worker model, if known.")
    worker_event.add_argument("--local-provider", default="", help="Local OSS provider, if known.")
    worker_event.add_argument("--provider-role", default="", help="Resolved provider role, if known.")
    worker_event.add_argument("--boundary-grade", default="", help="Worker filesystem boundary grade, if known.")
    worker_event.add_argument("--jail-enabled", default="", help="Whether a provider-neutral jail was enabled.")
    worker_event.add_argument("--run-id", default="", help="Current OrchX run id, if known.")
    worker_event.add_argument("--claim-id", default="", help="Current task claim id, if known.")
    worker_event.add_argument("--attempt", default="", help="Current task attempt, if known.")
    worker_event.add_argument("--run-receipt", default="", help="Worker run receipt path, if known.")
    worker_event.add_argument("--artifact-manifest", default="", help="Worker artifact manifest path, if known.")
    worker_event.add_argument("--json", action="store_true", help="Print JSON.")
    worker_event.set_defaults(func=callbacks["cmd_worker_event"])

    recovery_parser = subparsers.add_parser("recovery", help="Classify and apply worker recovery recipes.")
    recovery_subparsers = recovery_parser.add_subparsers(dest="recovery_command")
    recovery_classify = recovery_subparsers.add_parser("classify", help="Classify recovery scenario for a task.")
    recovery_classify.add_argument("task_id", help="Task id.")
    recovery_classify.add_argument("--json", action="store_true", help="Print JSON.")
    recovery_classify.set_defaults(func=callbacks["cmd_recovery_classify"])

    recovery_apply = recovery_subparsers.add_parser("apply", help="Apply or preview one recovery attempt.")
    recovery_apply.add_argument("task_id", help="Task id.")
    recovery_apply.add_argument("--dry-run", action="store_true", help="Only print the planned recovery.")
    recovery_apply.add_argument("--json", action="store_true", help="Print JSON.")
    recovery_apply.set_defaults(func=callbacks["cmd_recovery_apply"])

    mock_parser = subparsers.add_parser("mock-agent", help="Run deterministic mock worker scenarios.")
    mock_subparsers = mock_parser.add_subparsers(dest="mock_agent_command")
    mock_run = mock_subparsers.add_parser("run", help="Run one mock-agent scenario.")
    mock_run.add_argument("scenario", choices=sorted(callbacks["MOCK_SCENARIOS"]), help="Mock scenario.")
    mock_run.add_argument("--task-id", default="mock-task", help="Related task id.")
    mock_run.add_argument("--worker-id", default="", help="Worker id. Defaults to mock-<task-id>.")
    mock_run.add_argument("--json", action="store_true", help="Print JSON.")
    mock_run.set_defaults(func=callbacks["cmd_mock_agent_run"])

    knowledge_parser = subparsers.add_parser("knowledge", help="Build and search supervisor knowledge index.")
    knowledge_subparsers = knowledge_parser.add_subparsers(dest="knowledge_command")
    knowledge_build = knowledge_subparsers.add_parser("build", help="Build knowledge index.")
    knowledge_build.add_argument("--output", default="", help="Index path. Defaults to state/knowledge/index.json.")
    knowledge_build.add_argument("--json", action="store_true", help="Print JSON.")
    knowledge_build.set_defaults(func=callbacks["cmd_knowledge_build"])

    knowledge_search = knowledge_subparsers.add_parser("search", help="Search knowledge index.")
    knowledge_search.add_argument("query", help="Search query.")
    knowledge_search.add_argument("--index", default="", help="Index path. Defaults to state/knowledge/index.json.")
    knowledge_search.add_argument("--limit", type=int, default=8, help="Maximum matches.")
    knowledge_search.add_argument("--json", action="store_true", help="Print JSON.")
    knowledge_search.set_defaults(func=callbacks["cmd_knowledge_search"])

    logs_parser = subparsers.add_parser("logs", help="Show worker logs.")
    logs_parser.add_argument("name", nargs="?", help="Log name or module, for example: state.")
    logs_parser.add_argument("--lines", type=int, default=80, help="Number of tail lines to print.")
    logs_parser.set_defaults(func=callbacks["cmd_logs"])

    task_parser = subparsers.add_parser("task", help="Mutate a task through the StateRepository state machine.")
    task_parser.add_argument("task_id")
    task_parser.add_argument(
        "action",
        choices=[
            "claim",
            "start",
            "review",
            "append_evidence",
            "request_changes",
            "heartbeat",
            "approve",
            "reject",
            "block",
            "unblock",
            "supersede",
            "reassign",
        ],
    )
    task_parser.add_argument("--owner", help="Owner for claim or reassign.")
    task_parser.add_argument("--reason", help="Reason for reject, block, or supersede.")
    task_parser.add_argument("--delete-path", action="append", default=[], help="Exact path authorized for deletion in this attempt. Repeatable.")
    task_parser.add_argument("--blocking-reason", help="Structured change-request blocking reason.")
    task_parser.add_argument("--allowed-path", action="append", default=[], help="Allowed repair path for request_changes. Repeatable.")
    task_parser.add_argument("--required-pattern", action="append", default=[], help="Required repair pattern. Repeatable.")
    task_parser.add_argument("--forbidden-pattern", action="append", default=[], help="Forbidden repair pattern. Repeatable.")
    task_parser.add_argument("--verify-cmd-id", action="append", default=[], help="Verification command registry id. Repeatable.")
    task_parser.add_argument("--verify-cmd", action="append", default=[], help=argparse.SUPPRESS)
    task_parser.add_argument("--repair-json", default="", help="JSON object with structured change-request fields.")
    task_parser.add_argument("--scope-expansion-approved-by", default="", help="Supervisor approval actor for CR paths outside write_scope.")
    task_parser.add_argument("--scope-decision-ref", default="", help="Scope decision reference for CR paths outside write_scope.")
    task_parser.add_argument("--superseded-by", help="Replacement task id or stage reference for superseded tasks.")
    task_parser.add_argument("--override-reason", default="", help="Supervisor override reason for approval gate blockers.")
    task_parser.add_argument("--override-risk", action="append", default=[], help="Supervisor override risk. Repeatable.")
    task_parser.add_argument("--override-evidence-ref", action="append", default=[], help="Current-attempt override evidence ref. Repeatable.")
    task_parser.add_argument("--override-artifact-ref", action="append", default=[], help="Current-attempt override artifact ref. Repeatable.")
    task_parser.add_argument("--evidence", action="append", default=[], help="Evidence item. Repeatable.")
    task_parser.add_argument(
        "--evidence-from-log",
        action="append",
        default=[],
        help="Extract verification evidence from a worker log file. Repeatable.",
    )
    task_parser.add_argument("--json", action="store_true", help="Print JSON.")
    task_parser.set_defaults(func=callbacks["cmd_task"])

    lanes_parser = subparsers.add_parser("lanes", help="Inspect multi-lane task readiness without launching workers.")
    lanes_parser.add_argument("--sprint", default="", help="Sprint number to inspect. Defaults to profile.default_sprint.")
    lanes_parser.add_argument("--module", action="append", default=[], help="Task/module id to include. Repeatable.")
    lanes_parser.add_argument("--task-id", action="append", default=[], help="Explicit task id to include. Repeatable.")
    lanes_parser.add_argument("--task-prefix", action="append", default=[], help="Task id prefix to include. Repeatable.")
    lanes_parser.add_argument("--all", action="store_true", help="Inspect all task cards instead of the configured sprint.")
    lanes_parser.add_argument(
        "--parallel",
        type=int,
        default=None,
        help="Prospective worker parallelism. Defaults to dispatch parallel config.",
    )
    lanes_parser.add_argument("--json", action="store_true", help="Print JSON.")
    lanes_parser.set_defaults(func=callbacks["cmd_lanes"])

    dispatch_parser = subparsers.add_parser("dispatch", help="Launch local or remote workers.")
    dispatch_parser.add_argument("--sprint", default=None, help="Sprint number. Defaults to profile.default_sprint.")
    dispatch_parser.add_argument(
        "--module",
        action="append",
        default=[],
        help="Module to dispatch. Repeat to dispatch multiple modules.",
    )
    dispatch_parser.add_argument("--remote", action="store_true", help="Use scripts/run-remote-worker.sh.")
    dispatch_parser.add_argument("--provider", default="", help="Worker provider id for local dispatch.")
    dispatch_parser.add_argument(
        "--parallel",
        type=int,
        default=None,
        help="Maximum concurrent workers. Defaults to [dispatch].parallel or [team].default_workers.",
    )
    dispatch_parser.add_argument(
        "--no-wave-plan",
        action="store_true",
        help="Disable supervisor-side dependency/write_scope wave planning before launch.",
    )
    dispatch_parser.add_argument("--dry-run", action="store_true", help="Print commands without running them.")
    dispatch_parser.add_argument("--skip-preflight", action="store_true", help="Skip dispatch preflight gate.")
    dispatch_parser.add_argument("--preflight-timeout", type=float, default=90.0, help="Codex preflight timeout in seconds.")
    dispatch_parser.add_argument(
        "--allow-no-sandbox",
        action="store_true",
        help="Allow trusted no-sandbox fallback when sandbox is unavailable.",
    )
    dispatch_parser.set_defaults(func=callbacks["cmd_dispatch"])

    autopilot_parser = subparsers.add_parser("autopilot", help="Run unattended supervisor waves.")
    autopilot_subparsers = autopilot_parser.add_subparsers(dest="autopilot_command")

    autopilot_run = autopilot_subparsers.add_parser("run", help="Run autopilot in the foreground.")
    add_autopilot_run_options(autopilot_run)
    autopilot_run.add_argument("--run-id", default="", help=argparse.SUPPRESS)
    autopilot_run.add_argument("--json", action="store_true", help="Print JSON summary.")
    autopilot_run.set_defaults(func=callbacks["cmd_autopilot_run"])

    autopilot_start = autopilot_subparsers.add_parser("start", help="Start autopilot as a detached background process.")
    add_autopilot_run_options(autopilot_start)
    autopilot_start.add_argument("--run-id", default="", help="Run id. Defaults to label + timestamp.")
    autopilot_start.add_argument("--json", action="store_true", help="Print JSON summary.")
    autopilot_start.set_defaults(func=callbacks["cmd_autopilot_start"])

    autopilot_stop = autopilot_subparsers.add_parser("stop", help="Request the latest autopilot run to stop.")
    autopilot_stop.add_argument("--run-id", default="", help="Specific run id to stop. Defaults to latest.")
    autopilot_stop.add_argument("--terminate", action="store_true", help="Also send SIGTERM to the latest PID.")
    autopilot_stop.add_argument("--json", action="store_true", help="Print JSON summary.")
    autopilot_stop.set_defaults(func=callbacks["cmd_autopilot_stop"])

    autopilot_status = autopilot_subparsers.add_parser("status", help="Show latest autopilot status.")
    autopilot_status.add_argument("--json", action="store_true", help="Print JSON.")
    autopilot_status.set_defaults(func=callbacks["cmd_autopilot_status"])

    autopilot_report = autopilot_subparsers.add_parser("report", help="Show latest autopilot report.")
    autopilot_report.add_argument("--json", action="store_true", help="Print latest state JSON.")
    autopilot_report.add_argument("--path", action="store_true", help="Only print the report path.")
    autopilot_report.set_defaults(func=callbacks["cmd_autopilot_report"])

    supervisor_parser = subparsers.add_parser("supervisor", help="Run the zero-trust Supervisor Agent wrapper.")
    supervisor_subparsers = supervisor_parser.add_subparsers(dest="supervisor_command")

    supervisor_run = supervisor_subparsers.add_parser("run", help="Run supervised autopilot in the foreground.")
    add_autopilot_run_options(supervisor_run)
    supervisor_run.add_argument("--run-id", default="", help="Run id. Defaults to label + timestamp.")
    supervisor_run.add_argument(
        "--policy",
        choices=["careful", "balanced", "aggressive"],
        default="careful",
        help="Supervisor decision policy.",
    )
    supervisor_run.add_argument("--auto-checkpoint", action="store_true", help="Run checkpoint step after verified work.")
    supervisor_run.add_argument("--auto-backup", action="store_true", help="Create a source-only cold backup after checkpoint.")
    supervisor_run.add_argument("--checkpoint-message", default="", help="Checkpoint commit message when apply is enabled.")
    supervisor_run.add_argument(
        "--main-worktree-verification",
        choices=["policy", "on", "off"],
        default="policy",
        help="Override policy main-worktree verification.",
    )
    supervisor_run.add_argument("--json", action="store_true", help="Print JSON summary.")
    supervisor_run.set_defaults(func=callbacks["cmd_supervisor_run"])

    supervisor_status = supervisor_subparsers.add_parser("status", help="Show latest supervisor status.")
    supervisor_status.add_argument("--json", action="store_true", help="Print JSON.")
    supervisor_status.set_defaults(func=callbacks["cmd_supervisor_status"])

    supervisor_report = supervisor_subparsers.add_parser("report", help="Show latest supervisor report.")
    supervisor_report.add_argument("--json", action="store_true", help="Print latest state JSON.")
    supervisor_report.add_argument("--path", action="store_true", help="Only print the report path.")
    supervisor_report.set_defaults(func=callbacks["cmd_supervisor_report"])

    supervisor_stop = supervisor_subparsers.add_parser("stop", help="Request the latest supervisor/autopilot run to stop.")
    supervisor_stop.add_argument("--reason", default="operator_requested", help="Stop reason to record.")
    supervisor_stop.add_argument("--json", action="store_true", help="Print JSON summary.")
    supervisor_stop.set_defaults(func=callbacks["cmd_supervisor_stop"])

    supervisor_checkpoint = supervisor_subparsers.add_parser("checkpoint", help="Plan or apply verified-task checkpoint.")
    supervisor_checkpoint.add_argument("--task-id", action="append", default=[], help="Verified task id to include. Repeatable.")
    supervisor_checkpoint.add_argument("--task-prefix", action="append", default=[], help="Task id prefix to include. Repeatable.")
    supervisor_checkpoint.add_argument("--sprint", default="", help="Sprint number to read from config sprint_modules.")
    supervisor_checkpoint.add_argument("--repo", default="", help="Repository relative path or absolute root to inspect.")
    supervisor_checkpoint.add_argument("--message", default="checkpoint: supervisor verified work", help="Git commit message.")
    supervisor_checkpoint.add_argument("--apply", action="store_true", help="Actually create commits. Defaults to dry-run.")
    supervisor_checkpoint.add_argument("--allow-uncovered", action="store_true", help="Allow covered files while uncovered dirty files remain.")
    supervisor_checkpoint.add_argument("--json", action="store_true", help="Print JSON.")
    supervisor_checkpoint.set_defaults(func=callbacks["cmd_supervisor_checkpoint"])

    supervisor_audit = supervisor_subparsers.add_parser(
        "audit-acceptance",
        help="Dry-run scan tasks.json for verified tasks that would fail the autopilot pre-approval check.",
    )
    supervisor_audit.add_argument(
        "--task-prefix",
        action="append",
        default=[],
        help="Limit audit to tasks whose id starts with this prefix. Repeatable.",
    )
    supervisor_audit.add_argument("--json", action="store_true", help="Print JSON.")
    supervisor_audit.set_defaults(func=callbacks["cmd_supervisor_audit_acceptance"])

    supervisor_audit_shape = supervisor_subparsers.add_parser(
        "audit-shape",
        help="Audit worker patch shape, receipts, and architecture boundary before approval.",
    )
    supervisor_audit_shape.add_argument("--task-id", action="append", default=[], help="Task id to audit. Repeatable.")
    supervisor_audit_shape.add_argument(
        "--task-prefix",
        action="append",
        default=[],
        help="Limit audit to tasks whose id starts with this prefix. Repeatable.",
    )
    supervisor_audit_shape.add_argument("--json", action="store_true", help="Print JSON.")
    supervisor_audit_shape.set_defaults(func=callbacks["cmd_supervisor_audit_shape"])

    supervisor_backup = supervisor_subparsers.add_parser("backup", help="Create a source-only cold backup.")
    supervisor_backup.add_argument("--profile", default="", help="Backup profile id. Defaults to profile.id or source dir.")
    supervisor_backup.add_argument("--source-root", default="", help="Source root relative to OrchX root. Defaults to workspace.root.")
    supervisor_backup.add_argument("--output-dir", default="", help="Backup output dir. Defaults to state/backups.")
    supervisor_backup.add_argument("--json", action="store_true", help="Print JSON.")
    supervisor_backup.set_defaults(func=callbacks["cmd_supervisor_backup"])

    planning_parser = subparsers.add_parser("planning", help="Run the user-proxy Planning Agent.")
    planning_subparsers = planning_parser.add_subparsers(dest="planning_command")

    planning_run = planning_subparsers.add_parser("run", help="Create a read-only planning decision record.")
    planning_run.add_argument("--label", default="planning", help="Human-readable planning run label.")
    planning_run.add_argument("--objective", default="", help="User-facing objective or product constraint.")
    planning_run.add_argument("--sprint", default="", help="Sprint number to read from config sprint_modules.")
    planning_run.add_argument("--module", action="append", default=[], help="Task/module id to include. Repeatable.")
    planning_run.add_argument("--task-id", action="append", default=[], help="Explicit task id to include. Repeatable.")
    planning_run.add_argument("--task-prefix", action="append", default=[], help="Task id prefix to include. Repeatable.")
    planning_run.add_argument("--budget-hours", type=float, default=1.0, help="Planning budget constraint for recommendations.")
    planning_run.add_argument("--max-next-tasks", type=int, default=5, help="Maximum recommended next-wave tasks.")
    planning_run.add_argument("--run-id", default="", help="Run id. Defaults to label + timestamp.")
    planning_run.add_argument("--json", action="store_true", help="Print JSON summary.")
    planning_run.set_defaults(func=callbacks["cmd_planning_run"])

    planning_status = planning_subparsers.add_parser("status", help="Show latest planning status.")
    planning_status.add_argument("--json", action="store_true", help="Print JSON.")
    planning_status.set_defaults(func=callbacks["cmd_planning_status"])

    planning_report = planning_subparsers.add_parser("report", help="Show latest planning report.")
    planning_report.add_argument("--json", action="store_true", help="Print latest state JSON.")
    planning_report.add_argument("--path", action="store_true", help="Only print the report path.")
    planning_report.set_defaults(func=callbacks["cmd_planning_report"])

    architect_parser = subparsers.add_parser(
        "architect",
        help="Draft and materialize macro goal task-card proposals.",
    )
    architect_subparsers = architect_parser.add_subparsers(dest="architect_command")

    architect_draft = architect_subparsers.add_parser(
        "draft",
        help="Generate an auditable proposal from a macro goal file.",
    )
    architect_draft.add_argument("--goal-file", required=True, help="Macro goal markdown file.")
    architect_draft.add_argument("--sprint", required=True, help="Sprint number for generated task cards.")
    architect_draft.add_argument("--label", default="", help="Optional proposal label.")
    architect_draft.add_argument("--json", action="store_true", help="Print JSON.")
    architect_draft.set_defaults(func=callbacks["cmd_architect_draft"])

    architect_apply = architect_subparsers.add_parser(
        "apply",
        help="Materialize low-risk or approved proposal tasks into OrchX state.",
    )
    architect_apply.add_argument("proposal_id", help="Proposal id from architect draft.")
    architect_apply.add_argument("--dry-run", action="store_true", help="Show what would be materialized.")
    architect_apply.add_argument("--json", action="store_true", help="Print JSON.")
    architect_apply.set_defaults(func=callbacks["cmd_architect_apply"])

    architect_run = architect_subparsers.add_parser(
        "run",
        help="Apply a proposal and run lanes readiness for materialized tasks.",
    )
    architect_run.add_argument("proposal_id", help="Proposal id from architect draft.")
    architect_run.add_argument("--dry-run", action="store_true", help="Show apply/lanes intent without mutation.")
    architect_run.add_argument(
        "--parallel",
        type=int,
        default=None,
        help="Prospective worker parallelism. Defaults to dispatch parallel config.",
    )
    architect_run.add_argument("--json", action="store_true", help="Print JSON.")
    architect_run.set_defaults(func=callbacks["cmd_architect_run"])

    shadow_parser = subparsers.add_parser("shadow", help="Build and query the workspace shadow index.")
    shadow_subparsers = shadow_parser.add_subparsers(dest="shadow_command")

    shadow_build = shadow_subparsers.add_parser("build", help="Build the lightweight dependency index.")
    shadow_build.add_argument("--workspace", help="Workspace path. Defaults to config workspace.target.")
    shadow_build.add_argument("--output", help="Index path. Defaults to config shadow.root/shadow.index_file.")
    shadow_build.add_argument("--skip-dir", action="append", default=[], help="Additional directory name to skip.")
    shadow_build.add_argument("--max-file-bytes", type=int, default=None, help="Maximum bytes read per source file.")
    shadow_build.add_argument("--max-files", type=int, default=None, help="Maximum number of files to index.")
    shadow_build.add_argument("--json", action="store_true", help="Print JSON summary.")
    shadow_build.set_defaults(func=callbacks["cmd_shadow_build"])

    shadow_query = shadow_subparsers.add_parser("query", help="Show dependencies for one file.")
    shadow_query.add_argument("path", help="File path to inspect.")
    shadow_query.add_argument("--index", help="Index path. Defaults to config shadow.root/shadow.index_file.")
    shadow_query.add_argument("--json", action="store_true", help="Print JSON.")
    shadow_query.set_defaults(func=callbacks["cmd_shadow_query"])

    shadow_impact = shadow_subparsers.add_parser("impact", help="Show dependency impact for changed files.")
    shadow_impact.add_argument("paths", nargs="+", help="Changed file paths.")
    shadow_impact.add_argument("--index", help="Index path. Defaults to config shadow.root/shadow.index_file.")
    shadow_impact.add_argument("--depth", type=int, default=1, help="Dependency traversal depth.")
    shadow_impact.add_argument("--json", action="store_true", help="Print JSON.")
    shadow_impact.set_defaults(func=callbacks["cmd_shadow_impact"])

    shadow_context = shadow_subparsers.add_parser("context", help="Build a role-oriented context packet for a task.")
    shadow_context.add_argument("task_id", help="Task id from state/tasks.json.")
    shadow_context.add_argument(
        "--role",
        choices=["architect", "executor", "verifier", "supervisor", "auditor"],
        default="executor",
        help="Agent role receiving the context.",
    )
    shadow_context.add_argument("--index", help="Index path. Defaults to config shadow.root/shadow.index_file.")
    shadow_context.add_argument("--json", action="store_true", help="Print JSON.")
    shadow_context.set_defaults(func=callbacks["cmd_shadow_context"])

    tool_parser = subparsers.add_parser("tool", help="List and run advisory external-tool providers.")
    tool_subparsers = tool_parser.add_subparsers(dest="tool_command")

    tool_list = tool_subparsers.add_parser("list", help="List registered advisory tools.")
    tool_list.add_argument("--json", action="store_true", help="Print JSON.")
    tool_list.set_defaults(func=callbacks["cmd_tool_list"])

    tool_search = tool_subparsers.add_parser("search", help="Search registered OrchX tools and capabilities.")
    tool_search.add_argument("query", help="Search query.")
    tool_search.add_argument("--limit", type=int, default=8, help="Maximum matches.")
    tool_search.add_argument("--json", action="store_true", help="Print JSON.")
    tool_search.set_defaults(func=callbacks["cmd_tool_search"])

    tool_describe = tool_subparsers.add_parser("describe", help="Describe one registered tool.")
    tool_describe.add_argument("tool_id", help="Tool id/name.")
    tool_describe.add_argument("--json", action="store_true", help="Print JSON.")
    tool_describe.set_defaults(func=callbacks["cmd_tool_describe"])

    tool_run = tool_subparsers.add_parser("run", help="Run a registered advisory context provider.")
    tool_run.add_argument("provider", help="Provider name, for example: orchx-shadow.")
    tool_run.add_argument("--workspace", help="Workspace path. Defaults to config workspace.target.")
    tool_run.add_argument("--changed", action="append", default=[], help="Changed path for impact context. Repeatable.")
    tool_run.add_argument("--skip-dir", action="append", default=[], help="Additional directory name to skip.")
    tool_run.add_argument("--max-file-bytes", type=int, default=None, help="Maximum bytes read per source file.")
    tool_run.add_argument("--max-files", type=int, default=None, help="Maximum number of files to index.")
    tool_run.add_argument("--depth", type=int, default=1, help="Dependency traversal depth for changed paths.")
    tool_run.add_argument("--output", help="Optional JSON artifact path to write.")
    tool_run.add_argument("--json", action="store_true", help="Print JSON.")
    tool_run.set_defaults(func=callbacks["cmd_tool_run"])

    context_parser = subparsers.add_parser("context", help="Build unified context artifacts from advisory providers.")
    context_subparsers = context_parser.add_subparsers(dest="context_command")

    context_build = context_subparsers.add_parser("build", help="Build a provider context artifact.")
    context_build.add_argument("--provider", default="orchx-shadow", help="Provider name. Defaults to orchx-shadow.")
    context_build.add_argument("--workspace", help="Workspace path. Defaults to config workspace.target.")
    context_build.add_argument("--changed", action="append", default=[], help="Changed path for impact context. Repeatable.")
    context_build.add_argument("--skip-dir", action="append", default=[], help="Additional directory name to skip.")
    context_build.add_argument("--max-file-bytes", type=int, default=None, help="Maximum bytes read per source file.")
    context_build.add_argument("--max-files", type=int, default=None, help="Maximum number of files to index.")
    context_build.add_argument("--depth", type=int, default=1, help="Dependency traversal depth for changed paths.")
    context_build.add_argument("--output", help="Optional JSON artifact path to write.")
    context_build.add_argument("--json", action="store_true", help="Print JSON.")
    context_build.set_defaults(func=callbacks["cmd_context_build"])

    context_pack = context_subparsers.add_parser("pack", help="Build a bounded worker context pack for one task.")
    context_pack.add_argument("task_id", help="Task id from state/tasks.json.")
    context_pack.add_argument("--role", default="executor", help="Role receiving the context pack.")
    context_pack.add_argument("--request-type", default="initial", help="Context request type label.")
    context_pack.add_argument("--request-id", default="initial", help="Context pack id for persisted files.")
    context_pack.add_argument("--reason", default="", help="Why the context pack is needed.")
    context_pack.add_argument("--path", action="append", default=[], help="Requested workspace path or glob. Repeatable.")
    context_pack.add_argument("--output", help="Optional output path for the context pack JSON.")
    context_pack.add_argument("--persist", action="store_true", help="Persist under the task run capsule.")
    context_pack.add_argument("--json", action="store_true", help="Print JSON.")
    context_pack.set_defaults(func=callbacks["cmd_context_pack"])

    context_request = context_subparsers.add_parser("request", help="Record a bounded context request and generated pack.")
    context_request.add_argument("task_id", help="Task id from state/tasks.json.")
    context_request.add_argument("--role", default="executor", help="Role requesting extra context.")
    context_request.add_argument("--request-type", default="dependency_context", help="Context request type label.")
    context_request.add_argument("--reason", required=True, help="Why this extra context is needed.")
    context_request.add_argument("--path", action="append", default=[], help="Requested workspace path or glob. Repeatable.")
    context_request.add_argument("--json", action="store_true", help="Print JSON.")
    context_request.set_defaults(func=callbacks["cmd_context_request"])

    context_show = context_subparsers.add_parser("show", help="Show a reusable context or acceptance ref.")
    context_show.add_argument("ref", help="Reference such as ctx:name, accept:name, or a file path.")
    context_show.add_argument("--json", action="store_true", help="Print JSON.")
    context_show.set_defaults(func=callbacks["cmd_context_show"])

    return parser
