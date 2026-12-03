from __future__ import annotations

from typing import Any

from orchx.planning.lane_plan import format_multilane_plan


def print_exec_smoke_report(label: str, info: dict[str, Any]) -> None:
    print(f"[{label}]")
    for key in ("available", "workspace", "classification", "elapsed_seconds", "exit_code", "timed_out", "detail"):
        if key in info and info[key] not in {None, ""}:
            print(f"  {key}: {info[key]}")

def print_checkpoint_plan(plan: dict[str, Any]) -> None:
    summary = plan.get("summary", {})
    print(
        "checkpoint: repos={repos} dirty={dirty} changed={changed} covered={covered} active={active} uncovered={uncovered} ready={ready}".format(
            repos=summary.get("repositories", 0),
            dirty=summary.get("dirty_repositories", 0),
            changed=summary.get("changed_files", 0),
            covered=summary.get("covered_files", 0),
            active=summary.get("active_blocked_files", 0),
            uncovered=summary.get("uncovered_files", 0),
            ready=summary.get("checkpoint_ready", False),
        )
    )
    print(f"workspace: {plan.get('workspace', '')}")
    for repo in plan.get("repositories", []):
        print(
            "repo {name}: changed={changed} covered={covered} active={active} uncovered={uncovered} ready={ready}".format(
                name=repo.get("relative_path", ""),
                changed=repo.get("changed_count", 0),
                covered=len(repo.get("covered", [])),
                active=len(repo.get("active_blocked", [])),
                uncovered=len(repo.get("uncovered", [])),
                ready=repo.get("checkpoint_ready", False),
            )
        )
        print_checkpoint_entries("covered", repo.get("covered", []))
        print_checkpoint_entries("active", repo.get("active_blocked", []))
        print_checkpoint_entries("uncovered", repo.get("uncovered", []))

def print_checkpoint_entries(label: str, entries: list[dict[str, Any]]) -> None:
    if not entries:
        return
    print(f"  {label}:")
    for entry in entries[:20]:
        tasks = ",".join(entry.get("task_ids", [])) or "-"
        active = ",".join(entry.get("active_task_ids", []))
        suffix = f" active={active}" if active else ""
        print(f"    {entry.get('status', ''):>2} {entry.get('repo_path', '')} [{tasks}]{suffix}")
    if len(entries) > 20:
        print(f"    ... {len(entries) - 20} more")

def print_checkpoint_results(payload: dict[str, Any]) -> None:
    mode = "dry-run" if payload.get("dry_run") else "apply"
    print(f"checkpoint {mode}:")
    for result in payload.get("results", []):
        print(
            "- {status}: {repo} files={count} commit={commit}".format(
                status=result.get("status", ""),
                repo=result.get("repo", ""),
                count=len(result.get("files", [])),
                commit=result.get("commit", ""),
            )
        )
        message = str(result.get("stderr") or result.get("stdout") or "").strip()
        if message:
            print(f"  {message.splitlines()[0]}")

def print_stage_audit(report: dict[str, Any]) -> None:
    summary = report.get("summary", {})
    recommendation = report.get("recommendation", {})
    label = report.get("label") or "stage"
    print(
        "{label}: tasks={tasks} verified={verified} recommendation={path}".format(
            label=label,
            tasks=summary.get("task_count", 0),
            verified=summary.get("verified_with_evidence", 0),
            path=recommendation.get("path", ""),
        )
    )
    flags = report.get("risks", {}).get("flags", [])
    if flags:
        print("risks:")
        for flag in flags:
            print(f"- {flag.get('severity', '')}: {flag.get('category', '')}: {flag.get('message', '')}")
    hotspots = report.get("hotspots", [])
    if hotspots:
        print("hotspots:")
        for item in hotspots[:8]:
            print(f"- {item.get('path', '')}: {item.get('count', 0)}")
    for reason in recommendation.get("rationale", []):
        print(f"next: {reason}")

def print_autopilot_state(state: dict[str, Any]) -> None:
    print(
        "autopilot: run_id={run_id} status={status} reason={reason}".format(
            run_id=state.get("run_id", ""),
            status=state.get("status", ""),
            reason=state.get("stop_reason", ""),
        )
    )
    if "pid" in state:
        running = state.get("pid_running")
        suffix = "" if running is None else f" running={bool(running)}"
        print(f"pid: {state.get('pid')}{suffix}")
    if state.get("report_path"):
        print(f"report: {state.get('report_path')}")
    task_ids = state.get("task_ids") or []
    if task_ids:
        print("tasks:")
        for task_id in task_ids:
            print(f"  - {task_id}")
    waves = state.get("waves") or []
    if waves:
        print("waves:")
        for wave in waves:
            dispatch = wave.get("dispatch") or {}
            reviews = wave.get("reviews") or []
            print(
                "  - wave {wave}: dispatch={dispatch} reviews={reviews}".format(
                    wave=wave.get("wave", ""),
                    dispatch=dispatch.get("status", ""),
                    reviews=len(reviews),
                )
            )

def print_supervisor_state(state: dict[str, Any]) -> None:
    print(
        "supervisor: run_id={run_id} status={status} phase={phase} reason={reason}".format(
            run_id=state.get("run_id", ""),
            status=state.get("status", ""),
            phase=state.get("phase", ""),
            reason=state.get("stop_reason", ""),
        )
    )
    if "pid" in state:
        running = state.get("pid_running")
        suffix = "" if running is None else f" running={bool(running)}"
        print(f"pid: {state.get('pid')}{suffix}")
    if state.get("report_path"):
        print(f"report: {state.get('report_path')}")
    policy = state.get("policy") if isinstance(state.get("policy"), dict) else {}
    if policy:
        print(
            "policy: {name} parallel={parallel} stop_on={stop_on} main_verify={main_verify}".format(
                name=policy.get("name", ""),
                parallel=policy.get("parallel", ""),
                stop_on=policy.get("stop_on", ""),
                main_verify=policy.get("main_worktree_verification", ""),
            )
        )
    digest = state.get("evidence_digest") if isinstance(state.get("evidence_digest"), dict) else {}
    summary = digest.get("summary") if isinstance(digest.get("summary"), dict) else {}
    if summary:
        print(
            "evidence: tasks={tasks} artifacts={artifacts} screenshots={screenshots} reports={reports}".format(
                tasks=summary.get("task_count", 0),
                artifacts=summary.get("artifact_count", 0),
                screenshots=summary.get("screenshot_count", 0),
                reports=summary.get("report_count", 0),
            )
        )
    tasks = state.get("task_ids") or []
    if tasks:
        print("tasks:")
        for task_id in tasks:
            print(f"  - {task_id}")

def print_planning_state(state: dict[str, Any]) -> None:
    print(
        "planning: run_id={run_id} status={status} recommendation={recommendation}".format(
            run_id=state.get("run_id", ""),
            status=state.get("status", ""),
            recommendation=(state.get("recommendation") or {}).get("path", ""),
        )
    )
    if state.get("report_path"):
        print(f"report: {state.get('report_path')}")
    if state.get("objective"):
        print(f"objective: {state.get('objective')}")
    summary = state.get("summary") if isinstance(state.get("summary"), dict) else {}
    if summary:
        print(
            "summary: selected={selected} blocked={blocked} review={review} ready={ready} done={done}".format(
                selected=(state.get("scope") or {}).get("selected_task_count", 0),
                blocked=summary.get("blocked", 0),
                review=summary.get("needs_supervisor_review", 0),
                ready=summary.get("ready_for_worker", 0),
                done=summary.get("done", 0),
            )
        )
    next_wave = state.get("next_wave") or []
    if next_wave:
        print("next_wave:")
        for item in next_wave[:8]:
            print(
                "  - {task}: {action} ({category})".format(
                    task=item.get("task_id", ""),
                    action=item.get("action", ""),
                    category=item.get("category", ""),
                )
            )

def print_watch_snapshot(snapshot: dict[str, Any]) -> None:
    summary = snapshot.get("summary", {})
    print(
        "generated_at={generated_at} tasks={task_count} workers={worker_count} alerts={alert_count}".format(
            generated_at=snapshot.get("generated_at", ""),
            task_count=summary.get("task_count", 0),
            worker_count=summary.get("worker_count", 0),
            alert_count=summary.get("alert_count", 0),
        )
    )
    print("{:<24} {:<16} {:<12} {:<14} {}".format("task", "owner", "status", "verify_status", "evidence_status"))
    for task in snapshot.get("tasks", []):
        print(
            "{:<24} {:<16} {:<12} {:<14} {}".format(
                str(task.get("id", ""))[:24],
                str(task.get("owner", ""))[:16],
                str(task.get("status", ""))[:12],
                str(task.get("verify_status", ""))[:14],
                str(task.get("evidence_status", "")),
            )
        )

def print_agent_request(item: dict[str, Any]) -> None:
    print(f"{item.get('id', '')}: {item.get('request_type', '')} status={item.get('status', '')}")
    print(f"  task: {item.get('task_id', '')}")
    print(f"  worker: {item.get('worker_id', '')}")
    print(f"  target: {item.get('target_module', '')}")
    print(f"  summary: {item.get('summary', '')}")
    reason = str(item.get("reason") or "")
    if reason:
        print(f"  reason: {reason}")
    owner_response = str(item.get("owner_response") or "")
    if owner_response:
        print("  owner_response:")
        for line in owner_response.splitlines():
            print(f"    {line}")

def print_architect_proposal(proposal: dict[str, Any]) -> None:
    summary = proposal.get("summary") or {}
    print(
        "architect proposal: id={proposal_id} sprint={sprint} tasks={tasks} auto_apply={auto}".format(
            proposal_id=proposal.get("proposal_id", ""),
            sprint=proposal.get("sprint", ""),
            tasks=summary.get("task_count", 0),
            auto=summary.get("auto_apply_count", 0),
        )
    )
    print(f"proposal: {proposal.get('proposal_path', '')}")
    print(f"report: {proposal.get('report_path', '')}")
    for item in proposal.get("tasks", []):
        risk = item.get("risk") or {}
        print(
            "- {task}: template={template} risk={risk} auto_apply={auto} approval={approval}".format(
                task=item.get("task_id", ""),
                template=item.get("template_id", ""),
                risk=risk.get("level", ""),
                auto=bool(item.get("auto_apply")),
                approval=(item.get("approval") or {}).get("status", ""),
            )
        )
        reasons = risk.get("reasons") or []
        if reasons:
            print(f"  reasons: {', '.join(str(reason) for reason in reasons)}")

def print_architect_apply_result(result: dict[str, Any]) -> None:
    mode = "dry-run" if result.get("dry_run") else "apply"
    print(
        "architect {mode}: proposal={proposal} sprint={sprint} materializable={materializable} deferred={deferred}".format(
            mode=mode,
            proposal=result.get("proposal_id", ""),
            sprint=result.get("sprint", ""),
            materializable=len(result.get("materializable_task_ids") or []),
            deferred=len(result.get("deferred_task_ids") or []),
        )
    )
    if result.get("materializable_task_ids"):
        print("materializable:")
        for task_id in result.get("materializable_task_ids", []):
            print(f"  - {task_id}")
    if result.get("deferred_task_ids"):
        print("deferred:")
        for task_id in result.get("deferred_task_ids", []):
            print(f"  - {task_id}")
    for label, path in (result.get("paths") or {}).items():
        print(f"{label}: {path}")

def print_architect_run_result(result: dict[str, Any]) -> None:
    print_architect_apply_result(result.get("apply") or {})
    lanes = result.get("lanes") or {}
    print(f"lanes: {lanes.get('status', 'unknown')}")
    if lanes and lanes.get("status") != "skipped":
        print(format_multilane_plan(lanes))
    command = (result.get("autopilot_candidate") or {}).get("command", "")
    if command:
        print(f"autopilot candidate: {command}")

def print_register_result(result: dict[str, Any]) -> None:
    mode = "dry-run" if result.get("dry_run") else "apply"
    print(
        "register {mode}: sprint={sprint} source={source} status={status}".format(
            mode=mode,
            sprint=result.get("sprint", ""),
            source=result.get("mission_source") or "configured sprint_modules",
            status=result.get("status", ""),
        )
    )
    print("added_to_config: " + (", ".join(result.get("added_to_config_task_ids") or []) or "-"))
    if result.get("dry_run") and result.get("would_add_to_config_task_ids"):
        print("would_add_to_config: " + ", ".join(result.get("would_add_to_config_task_ids") or []))
    print("applied: " + (", ".join(result.get("applied_task_ids") or []) or "-"))
    print("existing: " + (", ".join(result.get("existing_task_ids") or []) or "-"))
    print("missing_from_mission: " + (", ".join(result.get("missing_from_mission") or []) or "-"))
    print("unconfigured: " + (", ".join(result.get("unconfigured_mission_task_ids") or []) or "-"))
    next_command = result.get("next_command") or ""
    if next_command:
        print(f"next: {next_command}")
    lanes = result.get("lanes")
    if lanes:
        print("lanes:")
        print(format_multilane_plan(lanes))

def print_dispatch_wave_plan(plan: dict[str, Any]) -> None:
    selected = list(plan.get("selected_modules") or [])
    deferred = list(plan.get("deferred") or [])
    print(
        "dispatch wave plan: selected={selected} deferred={deferred} parallel={parallel}".format(
            selected=",".join(selected) or "-",
            deferred=len(deferred),
            parallel=plan.get("parallel", ""),
        )
    )
    for item in deferred:
        module = item.get("module", "")
        reason = item.get("reason", "")
        detail = ", ".join(
            f"{key}={value}"
            for key, value in item.items()
            if key not in {"module", "reason"} and value not in {None, ""}
        )
        print(f"defer {module}: {reason}{(' ' + detail) if detail else ''}")

def print_query_result(result: dict[str, Any]) -> None:
    print(f"path: {result.get('path', '')}")
    print(f"found: {result.get('found', False)}")
    risk = result.get("risk", {})
    if risk:
        print(
            "risk: fan_in={fan_in} fan_out={fan_out} score={risk_score} high_coupling={high_coupling}".format(
                fan_in=risk.get("fan_in", 0),
                fan_out=risk.get("fan_out", 0),
                risk_score=risk.get("risk_score", 0),
                high_coupling=risk.get("high_coupling", False),
            )
        )
    print_list("imports", result.get("imports", []))
    print_list("imported_by", result.get("imported_by", []))
    print_list("affected_tests", result.get("affected_tests", []))

def print_impact_result(result: dict[str, Any]) -> None:
    print(f"shadow_revision: {result.get('shadow_revision', '')}")
    print(f"depth: {result.get('depth', 0)}")
    print_list("changed", result.get("changed", []))
    print_list("impact_set", result.get("impact_set", []))
    print_list("affected_tests", result.get("affected_tests", []))

def print_context_result(result: dict[str, Any]) -> None:
    print(f"task_id: {result.get('task_id', '')}")
    print(f"role: {result.get('role', '')}")
    print(f"shadow_revision: {result.get('shadow_revision', '')}")
    print_list("write_scope", result.get("write_scope", []))
    print_list("read_scope", result.get("read_scope", []))
    print_list("impact_set", result.get("impact_set", []))
    print_list("affected_tests", result.get("affected_tests", []))
    print_list("notes", result.get("notes", []))

def print_tool_context_summary(payload: dict[str, Any], output: str) -> None:
    shadow = payload.get("shadow", {})
    counts = shadow.get("counts", {}) if isinstance(shadow, dict) else {}
    print(f"context_artifact: {output}")
    print(f"provider: {payload.get('provider', '')}")
    print(f"workspace: {payload.get('workspace', '')}")
    print(f"revision: {shadow.get('revision', '') if isinstance(shadow, dict) else ''}")
    print(
        "files={files} code_files={code_files} edges={edges} tests={tests}".format(
            files=counts.get("files", 0),
            code_files=counts.get("code_files", 0),
            edges=counts.get("edges", 0),
            tests=counts.get("tests", 0),
        )
    )
    print_list("impact_set", payload.get("impact_set", []))
    print_list("suggested_tests", payload.get("suggested_tests", []))

def print_prep_packet(packet: dict[str, Any]) -> None:
    task = packet.get("task", {})
    boundary = packet.get("boundary", {})
    shadow = packet.get("shadow", {})
    tools = packet.get("tools", {})
    references = packet.get("references", {})
    governance = packet.get("governance", {})
    verification = packet.get("verification", {})
    print(f"task_id: {packet.get('task_id', '')}")
    print(f"role: {packet.get('role', '')}")
    print(f"status: {task.get('status', '')} verify={task.get('verify_status', '')}")
    print(f"shadow: available={shadow.get('available', False)} revision={shadow.get('revision', '')}")
    print(f"tool_contexts: {len(tools.get('contexts', []) if isinstance(tools, dict) else [])}")
    reuse_probe = tools.get("reuse_probe", {}) if isinstance(tools, dict) else {}
    print(f"reuse_probe: available={bool(reuse_probe.get('available'))}")
    print(f"context_refs: {len(references.get('context_refs', []) if isinstance(references, dict) else [])}")
    expansion = governance.get("write_scope_expansion", {}) if isinstance(governance, dict) else {}
    print(f"pending_scope_expansions: {len(expansion.get('pending_requests', []) if isinstance(expansion, dict) else [])}")
    if shadow.get("error"):
        print(f"shadow_error: {shadow.get('error')}")
    print_list("write_scope", boundary.get("write_scope", []))
    print_list("read_scope", boundary.get("read_scope", []))
    print_list("forbidden_scope", boundary.get("forbidden_scope", []))
    print_list("input_contracts", boundary.get("input_contracts", []))
    print_list("output_contracts", boundary.get("output_contracts", []))
    print_list("affected_tests", verification.get("affected_tests", []))
    print_list("agent_rules", packet.get("agent_rules", []))

def print_audit_report(report: dict[str, Any]) -> None:
    print(f"task_id: {report.get('task_id', '')}")
    print(f"decision_advice: {report.get('decision_advice', '')}")
    summary = report.get("summary", {})
    print(
        "findings: critical={critical} warning={warning} info={info}".format(
            critical=summary.get("critical", 0),
            warning=summary.get("warning", 0),
            info=summary.get("info", 0),
        )
    )
    for label, key in (
        ("macro_alignment", "macro_alignment"),
        ("contract_boundary", "contract_boundary_findings"),
        ("cohesion_coupling", "cohesion_coupling_findings"),
        ("conditional_complexity", "conditional_complexity_findings"),
        ("test_integrity", "test_integrity_findings"),
        ("evidence_gaps", "evidence_gaps"),
    ):
        findings = report.get(key, [])
        if not findings:
            continue
        print(f"{label}:")
        for item in findings:
            print(f"  - [{item.get('severity', 'info')}] {item.get('message', '')}")
    print_list("questions_for_supervisor", report.get("questions_for_supervisor", []))

def print_list(label: str, values: Any) -> None:
    items = [str(item) for item in values] if isinstance(values, list) else []
    if not items:
        print(f"{label}: -")
        return
    print(f"{label}:")
    for item in items:
        print(f"  - {item}")
