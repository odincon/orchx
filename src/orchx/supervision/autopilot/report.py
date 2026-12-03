"""Markdown report rendering for OrchX autopilot runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def render_report(state: dict[str, Any]) -> str:
    longrun = state.get("longrun") if isinstance(state.get("longrun"), dict) else {}
    lines = [
        f"# OrchX Autopilot Report: {state.get('label') or state.get('run_id')}",
        "",
        "## Summary",
        "",
        f"- run_id: `{state.get('run_id', '')}`",
        f"- status: `{state.get('status', '')}`",
        f"- stop_reason: `{state.get('stop_reason', '')}`",
        f"- started_at: `{state.get('started_at', '')}`",
        f"- updated_at: `{state.get('updated_at', '')}`",
        f"- workspace: `{state.get('workspace', '')}`",
        f"- verification: `{state.get('verification', '')}`",
        f"- git_cadence: `{longrun.get('git_cadence', 'off')}` minutes=`{longrun.get('git_cadence_minutes', '')}`",
        f"- completion_policy: `{longrun.get('completion_policy', 'stop')}`",
        f"- shadow_refresh: `{state.get('shadow_refresh', '')}`",
        f"- reuse_probe: `{state.get('reuse_probe', '')}`",
        f"- dry_run: `{state.get('dry_run', False)}`",
        "",
        "## Stop Summary",
        "",
    ]
    stop_summary = state.get("stop_summary") if isinstance(state.get("stop_summary"), dict) else {}
    if stop_summary:
        lines.extend(
            [
                f"- next_action: {stop_summary.get('next_action', '')}",
                "- task_count: `{tasks}` verified=`{verified}` dependency_blocked=`{blocked}`".format(
                    tasks=stop_summary.get("task_count", 0),
                    verified=stop_summary.get("verified_count", 0),
                    blocked=stop_summary.get("dependency_blocked_count", 0),
                ),
                "- last_dispatch: status=`{status}` reason=`{reason}`".format(
                    status=stop_summary.get("last_dispatch_status", ""),
                    reason=stop_summary.get("last_dispatch_reason", ""),
                ),
                "",
            ]
        )
    else:
        lines.extend(["- unavailable", ""])
    lines.extend(["## Tasks", ""])
    for task_id in state.get("task_ids") or []:
        lines.append(f"- `{task_id}`")
    if not state.get("task_ids"):
        lines.append("- none")
    positioning = state.get("positioning_docs") or {}
    docs = positioning.get("docs") if isinstance(positioning, dict) else []
    if docs:
        lines.extend(["", "## Positioning Docs", ""])
        for doc in docs:
            if not isinstance(doc, dict):
                continue
            lines.append(
                "- `{path}` exists=`{exists}` sha=`{sha}`".format(
                    path=doc.get("path", ""),
                    exists=doc.get("exists", False),
                    sha=doc.get("sha256", ""),
                )
            )
    lines.extend(["", "## Waves", ""])
    for wave in state.get("waves") or []:
        dispatch = wave.get("dispatch") or {}
        stage = wave.get("stage_audit") or {}
        shadow = wave.get("shadow") or {}
        recommendation = (stage.get("recommendation") or {}).get("path", "")
        shadow_counts = shadow.get("counts") if isinstance(shadow.get("counts"), dict) else {}
        stage_summary = stage.get("summary") if isinstance(stage.get("summary"), dict) else {}
        lines.extend(
            [
                f"### Wave {wave.get('wave')}",
                "",
                f"- dispatch: `{dispatch.get('status', '')}`",
                "- shadow: `{status}` revision=`{revision}` files=`{files}` code=`{code}` edges=`{edges}` tests=`{tests}`".format(
                    status=shadow.get("status", ""),
                    revision=shadow.get("revision", ""),
                    files=shadow_counts.get("files", ""),
                    code=shadow_counts.get("code_files", ""),
                    edges=shadow_counts.get("edges", ""),
                    tests=shadow_counts.get("tests", ""),
                ),
                "- stage: tasks=`{tasks}` verified=`{verified}` evidence_gaps=`{gaps}` unverified=`{unverified}`".format(
                    tasks=stage_summary.get("task_count", ""),
                    verified=stage_summary.get("verified_with_evidence", ""),
                    gaps=stage_summary.get("evidence_gap_count", ""),
                    unverified=stage_summary.get("unverified_count", ""),
                ),
                f"- stage recommendation: `{recommendation}`",
                "",
            ]
        )
        lines.extend(git_snapshot_report_lines("Git Before", wave.get("git_before") or {}))
        lines.extend(git_snapshot_report_lines("Git After", wave.get("git_after") or {}))
        lines.extend(git_cycle_report_lines(wave.get("git_cycle") or {}))
        lines.extend(write_scope_delta_report_lines(wave.get("write_scope_delta") or {}))
        lines.extend(reuse_probe_report_lines(wave.get("reuse_probes") or []))
        lines.extend(browser_smoke_report_lines(wave.get("browser_smoke") or []))
        lines.extend(click_verifier_report_lines(wave.get("click_verifier") or {}))
        lines.extend(stage_risk_report_lines(stage))
        for review in wave.get("reviews") or []:
            lines.append(
                "- review `{task}`: decision=`{decision}` reason=`{reason}`".format(
                    task=review.get("task_id", ""),
                    decision=review.get("decision", ""),
                    reason=review.get("reason", ""),
                )
            )
            audit = review.get("audit") if isinstance(review.get("audit"), dict) else {}
            summary = audit.get("summary") if isinstance(audit.get("summary"), dict) else {}
            if audit:
                lines.append(
                    "  - audit: advice=`{advice}` critical=`{critical}` warning=`{warning}` evidence_gaps=`{gaps}` infra_notices=`{infra}`".format(
                        advice=audit.get("decision_advice", ""),
                        critical=summary.get("critical", 0),
                        warning=summary.get("warning", 0),
                        gaps=audit.get("evidence_gap_count", 0),
                        infra=audit.get("infrastructure_notice_count", 0),
                    )
                )
            progress_gate = review.get("progress_gate") if isinstance(review.get("progress_gate"), dict) else {}
            if progress_gate:
                lines.append(
                    "  - progress_gate: status=`{status}` phases=`{phases}` missing=`{missing}` commands=`{commands}`".format(
                        status=progress_gate.get("status", ""),
                        phases=", ".join(progress_gate.get("phases_present") or []) or "none",
                        missing=", ".join(progress_gate.get("missing_phases") or []) or "none",
                        commands=progress_gate.get("command_event_count", 0),
                    )
                )
            outcome_gate = review.get("outcome_gate") if isinstance(review.get("outcome_gate"), dict) else {}
            if outcome_gate:
                kinds = outcome_gate.get("artifact_kinds") if isinstance(outcome_gate.get("artifact_kinds"), dict) else {}
                kind_text = ", ".join(f"{key}={value}" for key, value in sorted(kinds.items())) or "none"
                policy = outcome_gate.get("policy") if isinstance(outcome_gate.get("policy"), dict) else {}
                lines.append(
                    "  - outcome_gate: status=`{status}` primary=`{primary}` changed=`{changed}` kinds=`{kinds}` behavior=`{behavior}`".format(
                        status=outcome_gate.get("status", ""),
                        primary=", ".join(policy.get("primary_artifact_kinds") or []) or "none",
                        changed=outcome_gate.get("changed_count", 0),
                        kinds=kind_text,
                        behavior=outcome_gate.get("behavior_evidence", False),
                    )
                )
            for verification in review.get("verification") or []:
                if not isinstance(verification, dict):
                    continue
                lines.append(
                    "  - verification: `{command}` exit=`{exit_code}`".format(
                        command=verification.get("command", ""),
                        exit_code=verification.get("exit_code", ""),
                    )
                )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def git_snapshot_report_lines(title: str, snapshot: dict[str, Any]) -> list[str]:
    lines = [f"#### {title}", ""]
    if not snapshot:
        return lines + ["- unavailable", ""]
    if snapshot.get("status") != "ok":
        return lines + [f"- `{snapshot.get('status', '')}`: {snapshot.get('reason', '')}", ""]
    lines.append(
        "- repositories=`{repos}` dirty=`{dirty}` changed=`{changed}` captured_at=`{captured}`".format(
            repos=len(snapshot.get("repositories") or []),
            dirty=snapshot.get("dirty", False),
            changed=snapshot.get("changed_count", 0),
            captured=snapshot.get("captured_at", ""),
        )
    )
    for repo in snapshot.get("repositories") or []:
        if not isinstance(repo, dict):
            continue
        counts = repo.get("counts") if isinstance(repo.get("counts"), dict) else {}
        lines.append(
            "- `{root}` branch=`{branch}` head=`{head}` changed=`{changed}` staged=`{staged}` unstaged=`{unstaged}` untracked=`{untracked}`".format(
                root=repo.get("root", ""),
                branch=repo.get("branch", ""),
                head=repo.get("head", ""),
                changed=repo.get("changed_count", 0),
                staged=counts.get("staged", 0),
                unstaged=counts.get("unstaged", 0),
                untracked=counts.get("untracked", 0),
            )
        )
        for item in (repo.get("changed_files") or [])[:8]:
            if isinstance(item, dict):
                lines.append(f"  - `{item.get('status', '')}` {item.get('path', '')}")
    lines.append("")
    return lines


def git_cycle_report_lines(cycle: dict[str, Any]) -> list[str]:
    lines = ["#### Git Cycle", ""]
    if not cycle:
        return lines + ["- unavailable", ""]
    summary = cycle.get("summary") if isinstance(cycle.get("summary"), dict) else {}
    lines.append(
        "- status=`{status}` cadence=`{cadence}` reason=`{reason}` apply=`{apply}`".format(
            status=cycle.get("status", ""),
            cadence=cycle.get("cadence", ""),
            reason=cycle.get("reason", ""),
            apply=cycle.get("apply", False),
        )
    )
    if summary:
        lines.append(
            "- repositories=`{repos}` changed=`{changed}` covered=`{covered}` uncovered=`{uncovered}` active_blocked=`{active}` ready=`{ready}`".format(
                repos=summary.get("repositories", 0),
                changed=summary.get("changed_files", 0),
                covered=summary.get("covered_files", 0),
                uncovered=summary.get("uncovered_files", 0),
                active=summary.get("active_blocked_files", 0),
                ready=summary.get("checkpoint_ready", False),
            )
        )
    if cycle.get("error"):
        lines.append(f"- error: {cycle.get('error')}")
    lines.append("")
    return lines


def write_scope_delta_report_lines(delta: dict[str, Any]) -> list[str]:
    lines = ["#### Write Scope Delta", ""]
    if not delta:
        return lines + ["- unavailable", ""]
    lines.append(
        "- changed_tasks=`{changed}` task_count=`{tasks}` captured_at=`{captured}`".format(
            changed=delta.get("changed_task_count", 0),
            tasks=delta.get("task_count", 0),
            captured=delta.get("captured_at", ""),
        )
    )
    tasks = delta.get("tasks") if isinstance(delta.get("tasks"), dict) else {}
    for task_id, payload in tasks.items():
        if not isinstance(payload, dict):
            continue
        changes = payload.get("changes") if isinstance(payload.get("changes"), list) else []
        if not changes:
            lines.append(f"- `{task_id}`: no write_scope mtime/size changes observed")
            continue
        rendered = []
        for item in changes[:5]:
            if not isinstance(item, dict):
                continue
            rendered.append("{status} {path}".format(status=item.get("status", ""), path=item.get("path", "")))
        lines.append("- `{task}`: {changes}".format(task=task_id, changes="; ".join(rendered)))
    lines.append("")
    return lines


def reuse_probe_report_lines(probes: list[Any]) -> list[str]:
    lines = ["#### Reuse Probes", ""]
    if not probes:
        return lines + ["- none", ""]
    for probe in probes:
        if not isinstance(probe, dict):
            continue
        counts = probe.get("candidate_counts") if isinstance(probe.get("candidate_counts"), dict) else {}
        lines.append(
            "- `{task}` status=`{status}` artifact=`{artifact}` dependency=`{dep}` impact=`{impact}` tests=`{tests}` lexical=`{lexical}` public=`{public}`".format(
                task=probe.get("task_id", ""),
                status=probe.get("status", ""),
                artifact=probe.get("artifact_path", ""),
                dep=counts.get("dependency_neighbors", 0),
                impact=counts.get("impact_set", 0),
                tests=counts.get("affected_tests", 0),
                lexical=counts.get("lexical_matches", 0),
                public=counts.get("public_surface_candidates", 0),
            )
        )
        artifact = load_reuse_probe_artifact(str(probe.get("artifact_path") or ""))
        if artifact:
            candidates = artifact.get("reuse_candidates") if isinstance(artifact.get("reuse_candidates"), dict) else {}
            preferred = candidates.get("preferred_boundary") if isinstance(candidates.get("preferred_boundary"), dict) else {}
            if preferred:
                lines.append(
                    "  - preferred owners=`{owners}` layers=`{layers}`".format(
                        owners=", ".join(preferred.get("owners") or []) or "none",
                        layers=", ".join(preferred.get("layers") or []) or "none",
                    )
                )
            public = candidates.get("public_surface_candidates") if isinstance(candidates.get("public_surface_candidates"), list) else []
            lexical = candidates.get("lexical_matches") if isinstance(candidates.get("lexical_matches"), list) else []
            for item in public[:5]:
                if isinstance(item, dict):
                    lines.append(
                        "  - public `{path}` score=`{score}` owner=`{owner}` same_owner=`{same}`".format(
                            path=item.get("path", ""),
                            score=item.get("score", 0),
                            owner=item.get("owner", ""),
                            same=item.get("same_owner", False),
                        )
                    )
            if not public and lexical:
                for item in lexical[:3]:
                    if isinstance(item, dict):
                        lines.append(
                            "  - lexical `{path}` score=`{score}` owner=`{owner}` tokens=`{tokens}`".format(
                                path=item.get("path", ""),
                                score=item.get("score", 0),
                                owner=item.get("owner", ""),
                                tokens=", ".join(str(token) for token in (item.get("tokens") or [])[:4]),
                            )
                        )
    lines.append("")
    return lines


def load_reuse_probe_artifact(path_text: str) -> dict[str, Any]:
    if not path_text:
        return {}
    path = Path(path_text)
    try:
        if not path.exists() or not path.is_file():
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def browser_smoke_report_lines(results: list[Any]) -> list[str]:
    lines = ["#### Browser Smoke", ""]
    if not results:
        return lines + ["- none", ""]
    for item in results:
        if not isinstance(item, dict):
            continue
        lines.append(
            "- `{command}` exit=`{exit_code}` output=`{output}`".format(
                command=item.get("command", ""),
                exit_code=item.get("exit_code", ""),
                output=item.get("output_tail", ""),
            )
        )
    lines.append("")
    return lines


def click_verifier_report_lines(payload: dict[str, Any]) -> list[str]:
    lines = ["#### Click Verifier Agent", ""]
    if not payload:
        return lines + ["- unavailable", ""]
    account = payload.get("test_account") if isinstance(payload.get("test_account"), dict) else {}
    lines.append(
        "- agent=`{agent}` status=`{status}` account=`{account}` password_set=`{password_set}`".format(
            agent=payload.get("agent", ""),
            status=payload.get("status", ""),
            account=account.get("email", ""),
            password_set=account.get("password_set", False),
        )
    )
    preflight = payload.get("preflight") if isinstance(payload.get("preflight"), list) else []
    if payload.get("preflight_urls"):
        lines.append(
            "- preflight_urls=`{count}` timeout=`{timeout}`s interval=`{interval}`s".format(
                count=len(payload.get("preflight_urls") or []),
                timeout=payload.get("preflight_timeout_seconds", ""),
                interval=payload.get("preflight_interval_seconds", ""),
            )
        )
    for item in preflight:
        if isinstance(item, dict):
            lines.append(
                "- preflight `{url}` ok=`{ok}` attempts=`{attempts}` error=`{error}`".format(
                    url=item.get("url", ""),
                    ok=item.get("ok", ""),
                    attempts=item.get("attempts", ""),
                    error=item.get("error", ""),
                )
            )
    for item in payload.get("results") or []:
        if isinstance(item, dict):
            lines.append(
                "- `{command}` exit=`{exit_code}` output=`{output}`".format(
                    command=item.get("command", ""),
                    exit_code=item.get("exit_code", ""),
                    output=item.get("output_tail", ""),
                )
            )
    if payload.get("reason"):
        lines.append(f"- reason: {payload.get('reason')}")
    attempts = payload.get("attempts") if isinstance(payload.get("attempts"), list) else []
    if attempts:
        lines.append(
            "- attempts=`{attempts}` retries_used=`{retries}` max_retries=`{max_retries}`".format(
                attempts=len(attempts),
                retries=payload.get("retry_count", 0),
                max_retries=payload.get("max_retries", 0),
            )
        )
        for attempt in attempts:
            if not isinstance(attempt, dict):
                continue
            lines.append(
                "- attempt `{attempt}` status=`{status}`".format(
                    attempt=attempt.get("attempt", ""),
                    status=attempt.get("status", ""),
                )
            )
    lines.append("")
    return lines


def stage_risk_report_lines(stage: dict[str, Any]) -> list[str]:
    lines = ["#### Stage Risks", ""]
    risks = stage.get("risks") if isinstance(stage.get("risks"), dict) else {}
    flags = risks.get("flags") if isinstance(risks.get("flags"), list) else []
    if not flags:
        lines.extend(["- none", ""])
        return lines
    for flag in flags:
        if not isinstance(flag, dict):
            continue
        lines.append(
            "- `{severity}` `{category}`: {message}".format(
                severity=flag.get("severity", ""),
                category=flag.get("category", ""),
                message=flag.get("message", ""),
            )
        )
    lines.append("")
    return lines
