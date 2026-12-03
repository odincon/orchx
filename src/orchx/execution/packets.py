"""Agent packet and task-context helpers for OrchX."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import (
    as_list,
    autonomous_governance,
    config_get,
    governance_mode,
    normalize_json_list,
    resolve_path,
    resolve_workspace_path,
    resolve_workspace_roots,
    safe_name,
)
from orchx.execution.failure_packet import latest_task_failure_packets
from orchx.execution.path_refs import PathRefError, path_ref_values, resolve_path_ref
from orchx.knowledge.context_refs import load_acceptance_refs, load_context_refs
from orchx.knowledge.shadow import context_for_task
from orchx.planning.scope_preflight import resolve_scope_item
from orchx.state import StateRepository
from orchx.planning.task_cards import find_task_payload
from orchx.prompts.registry import prompt_id_for_role
from orchx.prompts.renderer import prompt_packet_evidence
from orchx.supervision.change_request_repair import build_change_request_repair_context
from orchx.config.workspace_map import workspace_repo_map
from orchx.execution.packet_support import (
    collect_audit_logs,
    load_or_refresh_shadow_index,
    resolve_audit_workspace,
    resolve_shadow_index_path,
    shadow_skip_dirs,
    sprint_modules,
)
from orchx.execution.run_packet import build_run_packet
from orchx.execution.scope_hints import scope_expansion_candidate_hints


def build_prep_packet(
    root: Path,
    config: dict[str, Any],
    task_id: str,
    *,
    role: str,
    index_override: str | None = None,
    tool_context_paths: list[str] | None = None,
    inline_tool_contexts: bool = False,
) -> dict[str, Any]:
    task = find_task_payload(root, task_id)
    task_tool_context_paths = as_list(task.get("tool_contexts"))
    task_context_refs = as_list(task.get("context_refs"))
    task_acceptance_refs = as_list(task.get("acceptance_refs"))
    all_tool_context_paths = unique_preserve_order([*task_tool_context_paths, *(tool_context_paths or [])])
    index_path = resolve_shadow_index_path(root, config, index_override)
    shadow_context: dict[str, Any] = {}
    shadow_error = ""
    shadow_revision = ""

    try:
        index = load_or_refresh_shadow_index(root, config, index_override)
        shadow_context = context_for_task(index, task, role=role)
        shadow_revision = str(shadow_context.get("shadow_revision") or index.get("revision") or "")
    except RuntimeError as exc:
        shadow_error = str(exc)

    write_scope = list_from_task_or_shadow(task, shadow_context, "write_scope")
    repair_context = build_change_request_repair_context(root, config, task) if role == "executor" else {}
    execution_mode = str(repair_context.get("mode") or "standard")
    effective_write_scope = as_list(repair_context.get("allowed_paths")) if repair_context else write_scope
    autonomous = autonomous_governance(config)
    conflict_scope = (
        effective_write_scope
        if repair_context
        else as_list(task.get("conflict_scope")) if autonomous else as_list(task.get("conflict_scope")) or list(write_scope)
    )
    write_scope_resolution = [resolve_scope_item(root, config, "write_scope", value, task=task) for value in effective_write_scope]
    read_scope = unique_path_values(
        [*path_ref_values(task.get("read_scope")), *path_ref_values(shadow_context.get("read_scope"))]
    )
    read_scope_resolution = resolve_read_scope_entries(root, config, read_scope)
    forbidden_scope = as_list(task.get("forbidden_scope"))
    expansion_hints = scope_expansion_candidate_hints(
        task_id,
        read_scope=read_scope,
        write_scope=write_scope,
        forbidden_scope=forbidden_scope,
    )
    impact_set = as_list(shadow_context.get("impact_set"))
    original_acceptance = as_list(task.get("acceptance"))
    original_affected_tests = sorted(set(as_list(task.get("affected_tests")) + as_list(shadow_context.get("affected_tests"))))
    affected_tests = [] if repair_context else original_affected_tests
    attempt_history = normalize_attempt_history(task.get("attempts"))
    attempt_number = int_or_none(task.get("attempt"))
    current_attempt = current_attempt_record(attempt_history, attempt_number)
    change_requests = normalize_change_request_history(task.get("change_requests"))
    retry = retry_context(task, current_attempt, change_requests)
    failure_packets = latest_task_failure_packets(root, task_id, limit=3)
    repository = StateRepository(root)
    interventions = repository.list_interventions(task_id=task_id, status="open", limit=20)
    agent_requests = repository.list_agent_requests(task_id=task_id, status="", limit=20)
    contract_registry = load_contract_registry(root, config, task)

    packet = {
        "task_id": task_id,
        "role": role,
        "generated_at": datetime.now(UTC).isoformat(),
        "paths": control_plane_paths(root, config, index_path),
        "workspace": {
            "target": str(resolve_workspace_path(root, config, "workspace.target")),
            "repo_map": workspace_repo_map(resolve_workspace_path(root, config, "workspace.target")),
        },
        "task": {
            "id": task_id,
            "execution_mode": execution_mode,
            "title": str(task.get("title") or ""),
            "status": str(task.get("status") or ""),
            "verify_status": str(task.get("verify_status") or ""),
            "priority": str(task.get("priority") or "P2"),
            "goal": (
                str(repair_context.get("blocking_reason") or "Satisfy the open change-request repair contract.")
                if repair_context
                else str(task.get("goal") or "")
            ),
            "depends_on": as_list(task.get("depends_on")),
            "acceptance": (
                [
                    "The change-request repair gate passes in the target worktree.",
                    "Only allowed repair paths are changed unless Supervisor approves scope expansion.",
                    "Current-attempt evidence includes repair gate output and changed paths.",
                ]
                if repair_context
                else original_acceptance
            ),
            "original_task_background": {
                "goal": str(task.get("goal") or ""),
                "acceptance": original_acceptance,
                "affected_tests": original_affected_tests,
            }
            if repair_context
            else {},
            "repair": repair_context,
            "risk": as_list(task.get("risk")),
            "evidence": normalize_json_list(task.get("evidence")),
            "attempt": attempt_number,
            "current_attempt": current_attempt,
            "attempts": attempt_history,
            "current_attempt_evidence": normalize_json_list((current_attempt or {}).get("evidence")),
            "change_requests": change_requests,
            "retry": retry,
            "latest_failure_packet": failure_packets[-1] if failure_packets else {},
            "failure_packets": failure_packets,
            "interventions": compact_interventions(interventions),
        },
        "run_packet": build_run_packet(root, config, task_id),
        "boundary": {
            "mode": "contract_bounded_black_box",
            "governance_mode": governance_mode(config),
            "strict_write_scope": not autonomous,
            "write_scope": effective_write_scope,
            "conflict_scope": conflict_scope,
            "conflict_scope_note": (
                "In repair mode this is the CR allowed-path envelope. Otherwise this is the "
                "planner/runtime reservation scope; implementation exploration is isolated, "
                "and merge/closure is scope-gated."
            ),
            "write_scope_resolution": write_scope_resolution,
            "read_scope": read_scope,
            "read_scope_resolution": read_scope_resolution,
            "forbidden_scope": forbidden_scope,
            "input_contracts": as_list(task.get("input_contracts")),
            "output_contracts": as_list(task.get("output_contracts")),
            "required_contracts": as_list(task.get("required_contracts")),
            "provided_contracts": as_list(task.get("provided_contracts")),
            "public_interfaces": as_list(task.get("public_interfaces")),
            "side_effects": as_list(task.get("side_effects")),
        },
        "shadow": {
            "available": bool(shadow_context),
            "index_path": str(index_path),
            "revision": shadow_revision,
            "context": shadow_context,
            "impact_set": impact_set,
            "error": shadow_error,
        },
        "tools": {
            "contexts": load_tool_contexts(root, all_tool_context_paths, inline=inline_tool_contexts),
            "reuse_probe": load_latest_reuse_probe(root, config, task_id),
            "context_mode": "inline" if inline_tool_contexts else "summary",
            "advisory_only": True,
            "can_expand_write_scope": False,
            "can_request_write_scope_expansion": True,
            "usage": [
                "Tool contexts are advisory and do not expand write_scope.",
                "Default prep output includes compact summaries to control token cost.",
                "Use prep --inline-tool-contexts or context show <path-or-ref> --json when a worker needs the full artifact.",
            ],
        },
        "references": {
            "context_refs": load_context_refs(root, config, task_context_refs),
            "acceptance_refs": load_acceptance_refs(root, config, task_acceptance_refs),
            "usage": [
                "Use refs as reusable context; do not paste large packs into every task card.",
                "Inspect full context with: python -m orchx.cli context show <ref> --json",
                "Refs are advisory and do not expand write_scope.",
            ],
        },
        "governance": {
            "agent_requests": {
                "open_or_recent": compact_agent_requests(agent_requests),
                "protocol": [
                    "Use ORCHX_REQUEST for import/export/contract/dependency/ambiguity hand-raises.",
                    "Do not edit another module's internals to satisfy your own task; request an import/export contract.",
                    "Contract requests are coordination records only; they do not expand write_scope.",
                ],
            },
            "write_scope_expansion": {
                "allowed": not bool(repair_context),
                "pending_requests": pending_scope_expansion_requests(task),
                "candidate_hints": expansion_hints,
                "protocol": [
                    "Work inside the isolated workspace and complete the real implementation.",
                    "Do not touch forbidden_scope. Forbidden hits remain hard blocks.",
                    "candidate_hints are advisory candidates; final review/supervisor decides envelope changes.",
                    "If real implementation touches paths outside boundary.write_scope, report the paths and rationale in your final response.",
                    "Sync-back can land legal write_scope changes and create a scope_expansion_request/failure_packet for out-of-envelope changes.",
                    "Only final review/supervisor approval can expand the merge envelope or approve out-of-envelope changes.",
                ],
            },
            "change_request_repair": {
                "active": bool(repair_context),
                "context": repair_context,
                "protocol": [
                    "When active, the open change request is the next worker entrypoint.",
                    "Do not rerun the full mission as a substitute for the CR repair gate.",
                    "Worker prose cannot mark a change request answered or resolved.",
                    "The target-worktree repair gate, followed by Supervisor approval, closes the CR.",
                ],
            },
            "live_intervention": {
                "open_count": len(interventions),
                "protocol": [
                    "Treat task.interventions as latest supervisor input for this task.",
                    "If response_required is true, address it explicitly in review evidence.",
                    "Interventions are advisory and do not expand write_scope or approve mutations.",
                ],
            },
        },
        "verification": {
            "affected_tests": affected_tests,
            "acceptance": packet_task_acceptance(repair_context, original_acceptance),
            "evidence_required": evidence_required_for(role),
            "retry_required": retry_evidence_required_for(role) if retry.get("is_retry") else [],
            "failure_packets": failure_packets,
            "repair_command_ids": as_list(repair_context.get("verification_command_ids")),
        },
        "contract_registry": contract_registry,
        "agent_rules": agent_rules_for(role),
    }
    packet["prompt"] = prompt_packet_evidence(prompt_id_for_role(role), packet)
    return packet


def load_tool_contexts(root: Path, paths: list[str], *, inline: bool = False) -> list[dict[str, Any]]:
    contexts = []
    for item in paths:
        path = resolve_path(root, item)
        if not path.exists() or not path.is_file():
            raise RuntimeError(f"tool context file does not exist: {path}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"tool context file is invalid JSON: {path}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"tool context file must contain a JSON object: {path}")
        if not inline:
            contexts.append(compact_tool_context(path, payload))
            continue
        impact = payload.get("impact", {})
        if not isinstance(impact, dict):
            impact = {}
        contexts.append(
            {
                "path": str(path),
                "mode": "inline",
                "bytes": path.stat().st_size,
                "sha256": sha256_file(path),
                "provider": str(payload.get("provider") or ""),
                "version": str(payload.get("version") or ""),
                "workspace": str(payload.get("workspace") or ""),
                "permissions": payload.get("permissions", {}),
                "shadow": payload.get("shadow", {}),
                "modules": normalize_json_list(payload.get("modules")),
                "dependency_context": normalize_json_list(
                    payload.get("dependency_context") or impact.get("dependency_context")
                ),
                "impact_set": as_list(payload.get("impact_set")),
                "suggested_read_scope": as_list(payload.get("suggested_read_scope")),
                "suggested_tests": as_list(payload.get("suggested_tests")),
                "large_files": normalize_json_list(payload.get("large_files")),
                "duplicate_risks": normalize_json_list(payload.get("duplicate_risks")),
                "agent_guidance": as_list(payload.get("agent_guidance")),
            }
        )
    return contexts


def load_latest_reuse_probe(root: Path, config: dict[str, Any], task_id: str) -> dict[str, Any]:
    """Load the latest autopilot reuse probe summary for a task, if present."""

    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    latest_path = state_dir / "autopilot" / "latest.json"
    if not latest_path.exists():
        return {"available": False}
    try:
        latest = json.loads(latest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"available": False, "error": "latest autopilot state is unreadable"}
    artifact_path = ""
    for wave in reversed(normalize_json_list(latest.get("waves"))):
        if not isinstance(wave, dict):
            continue
        for probe in normalize_json_list(wave.get("reuse_probes")):
            if not isinstance(probe, dict) or str(probe.get("task_id") or "") != task_id:
                continue
            artifact_path = str(probe.get("artifact_path") or "")
            break
        if artifact_path:
            break
    if not artifact_path:
        return {"available": False}
    path = Path(artifact_path)
    if not path.is_absolute():
        path = (root / path).resolve()
    if not path.exists() or not path.is_file():
        return {"available": False, "artifact_path": str(path), "error": "reuse probe artifact is missing"}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"available": False, "artifact_path": str(path), "error": "reuse probe artifact is invalid JSON"}
    if not isinstance(payload, dict):
        return {"available": False, "artifact_path": str(path), "error": "reuse probe artifact is not an object"}
    candidates = payload.get("reuse_candidates", {})
    if not isinstance(candidates, dict):
        candidates = {}
    return {
        "available": True,
        "artifact_path": str(path),
        "sha256": sha256_file(path),
        "shadow_revision": str((payload.get("shadow") or {}).get("revision") or ""),
        "query": payload.get("query", {}),
        "candidate_counts": {
            "dependency_neighbors": len(normalize_json_list(candidates.get("dependency_neighbors"))),
            "impact_set": len(as_list(candidates.get("impact_set"))),
            "affected_tests": len(as_list(candidates.get("affected_tests"))),
            "lexical_matches": len(normalize_json_list(candidates.get("lexical_matches"))),
            "public_surface_candidates": len(normalize_json_list(candidates.get("public_surface_candidates"))),
        },
        "preview": {
            "preferred_boundary": candidates.get("preferred_boundary", {}),
            "dependency_neighbors": normalize_json_list(candidates.get("dependency_neighbors"))[:8],
            "lexical_matches": normalize_json_list(candidates.get("lexical_matches"))[:8],
            "public_surface_candidates": normalize_json_list(candidates.get("public_surface_candidates"))[:8],
            "module_boundaries": candidates.get("module_boundaries", {}),
        },
        "agent_guidance": as_list(payload.get("agent_guidance")),
    }


def compact_tool_context(path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    impact = payload.get("impact", {})
    if not isinstance(impact, dict):
        impact = {}
    shadow = payload.get("shadow", {})
    if not isinstance(shadow, dict):
        shadow = {}
    counts = shadow.get("counts", {})
    if not isinstance(counts, dict):
        counts = {}

    modules = normalize_json_list(payload.get("modules"))
    dependency_context = normalize_json_list(payload.get("dependency_context") or impact.get("dependency_context"))
    impact_set = as_list(payload.get("impact_set"))
    suggested_read_scope = as_list(payload.get("suggested_read_scope"))
    suggested_tests = as_list(payload.get("suggested_tests"))
    large_files = normalize_json_list(payload.get("large_files"))
    duplicate_risks = normalize_json_list(payload.get("duplicate_risks"))

    return {
        "path": str(path),
        "mode": "summary",
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
        "provider": str(payload.get("provider") or ""),
        "version": str(payload.get("version") or ""),
        "workspace": str(payload.get("workspace") or ""),
        "permissions": payload.get("permissions", {}),
        "shadow": {
            "revision": str(shadow.get("revision") or ""),
            "counts": counts,
        },
        "summary": {
            "module_count": len(modules),
            "dependency_context_count": len(dependency_context),
            "impact_count": len(impact_set),
            "suggested_read_scope_count": len(suggested_read_scope),
            "suggested_test_count": len(suggested_tests),
            "large_file_count": len(large_files),
            "duplicate_risk_count": len(duplicate_risks),
        },
        "modules_preview": modules[:12],
        "dependency_context_preview": dependency_context[:12],
        "impact_preview": impact_set[:20],
        "suggested_read_scope_preview": suggested_read_scope[:20],
        "suggested_tests_preview": suggested_tests[:20],
        "large_files_preview": large_files[:8],
        "duplicate_risks_preview": duplicate_risks[:8],
        "agent_guidance": as_list(payload.get("agent_guidance"))[:12],
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def control_plane_paths(root: Path, config: dict[str, Any], index_path: Path) -> dict[str, Any]:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    profile_dir = resolve_path(root, config_get(config, "profile.dir", "profiles/default"))
    return {
        "orchx_root": str(root.resolve()),
        "config": str((root / "config.toml").resolve()),
        "state_dir": str(state_dir),
        "tasks_file": str(state_dir / "tasks.json"),
        "events_file": str(state_dir / "events.jsonl"),
        "workspace_root": str(resolve_path(root, config_get(config, "workspace.root", "."))),
        "workspace_target": str(resolve_workspace_path(root, config, "workspace.target")),
        "workspace_roots": [str(path) for path in resolve_workspace_roots(root, config)],
        "profile_dir": str(profile_dir),
        "shadow_index": str(index_path),
    }


def pending_scope_expansion_requests(task: dict[str, Any]) -> list[dict[str, Any]]:
    requests = []
    for item in normalize_json_list(task.get("scope_expansion_requests")):
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "") != "pending":
            continue
        requests.append(
            {
                "id": str(item.get("id") or ""),
                "requested_by": str(item.get("requested_by") or ""),
                "paths": as_list(item.get("paths")),
                "reason": str(item.get("reason") or ""),
                "requested_at": str(item.get("requested_at") or ""),
            }
        )
    return requests


def unique_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        out.append(normalized)
    return out


def unique_path_values(values: list[Any]) -> list[Any]:
    out: list[Any] = []
    seen: set[str] = set()
    for value in values:
        key = json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, dict) else str(value)
        if key and key not in seen:
            seen.add(key)
            out.append(value)
    return out


def resolve_read_scope_entries(root: Path, config: dict[str, Any], values: list[Any]) -> list[dict[str, Any]]:
    entries = []
    for value in values:
        raw = str(value.get("path") if isinstance(value, dict) else value or "").strip()
        if not raw:
            continue
        try:
            absolute_path, ref = resolve_path_ref(root, config, value)
            base = ref["base"]
        except PathRefError as exc:
            entries.append(
                {
                    "path": raw,
                    "base": str(value.get("base") if isinstance(value, dict) else "workspace"),
                    "absolute_path": "",
                    "exists": False,
                    "error": str(exc),
                }
            )
            continue
        entries.append(
            {
                "path": raw,
                "base": base,
                "absolute_path": str(absolute_path),
                "exists": absolute_path.exists(),
            }
        )
    return entries


def list_from_task_or_shadow(task: dict[str, Any], shadow_context: dict[str, Any], key: str) -> list[str]:
    values = as_list(task.get(key))
    if values:
        return values
    return as_list(shadow_context.get(key))


def evidence_required_for(role: str) -> list[str]:
    common = [
        "changed files or explicit no-change rationale",
        "commands run with exit status",
        "artifact, report, screenshot, or trace paths when applicable",
        "browser evidence stored under ORCHX_EVIDENCE_DIR/artifacts/browser/<task_id>/ with matching screenshot and input transcript names",
        "known gaps or unverified affected areas",
    ]
    if role == "architect":
        return [
            "task split rationale",
            "dependencies and write_scope/read_scope/forbidden_scope boundaries",
            "acceptance criteria, rejection conditions, and contract assumptions",
            "browser/UI click-input-screenshot evidence requirements when applicable",
        ]
    if role == "executor":
        return common + [
            "implementation summary tied to acceptance criteria",
            "structured blocked_reason when execution cannot proceed",
            "main/shared workspace sync status, or explicit isolated workspace limitation",
        ]
    if role == "verifier":
        return common + [
            "contract checks",
            "affected test results",
            "write_scope and forbidden_scope boundary check",
            "browser screenshot/report and real click/input evidence for UI tasks",
        ]
    if role == "click_verifier":
        return common + [
            "browser console and network 4xx/5xx summary",
            "click path exercised",
            "screenshot or trace artifact path",
            "test account used without exposing secrets",
        ]
    if role == "auditor":
        return common + [
            "macro intent alignment",
            "contract boundary assessment",
            "conditional complexity assessment",
            "cohesion/coupling assessment",
        ]
    return common + ["approve/reject/wait decision rationale"]


def packet_task_acceptance(repair_context: dict[str, Any], original_acceptance: list[str]) -> list[str]:
    if not repair_context:
        return original_acceptance
    return [
        "change_request_repair_gate passes in the target worktree",
        "repair output is limited to change_request.allowed_paths",
        "required_patterns are present and forbidden_patterns are absent",
        "verification_command_ids complete successfully",
    ]


def retry_evidence_required_for(role: str) -> list[str]:
    if role == "executor":
        return [
            "point-by-point response to task.retry.reason",
            "new evidence from the current attempt, not only previous attempt logs",
            "explicit note if the requested change is intentionally rejected with rationale",
        ]
    if role in {"verifier", "supervisor", "auditor", "click_verifier"}:
        return [
            "confirm whether the latest change request was directly addressed",
            "distinguish current-attempt evidence from stale previous-attempt evidence",
        ]
    return ["address the latest change request explicitly"]


def agent_rules_for(role: str) -> list[str]:
    rules = {
        "architect": [
            "Split by stable module contracts, not by arbitrary file count.",
            "Prefer narrow write_scope and explicit input/output contracts.",
            "Flag high-coupling files before parallel dispatch.",
            "Include dependencies, read_scope/write_scope/forbidden_scope, acceptance criteria, evidence, and rejection conditions.",
            "Require browser click/input screenshots and console/network evidence for UI tasks.",
            "Prefer public facades or shared contracts over private cross-app imports.",
            "Do not insert higher-level orchestration names or business-specific supervisor language into project task cards.",
        ],
        "executor": [
            "If task.execution_mode is change_request_repair, treat task.repair as the only current objective.",
            "In change_request_repair mode, do not use broad task tests or narrative completion to close the CR.",
            "If the CR lacks patterns or verification command ids, produce a repair plan and changed paths; do not claim the CR is fixed.",
            "Treat the module as a black box behind its declared public interfaces.",
            "Stay inside write_scope; submit a scope expansion request before touching any extra file.",
            "Align goal, write_scope, forbidden_scope, and acceptance criteria before editing.",
            "Use read_scope and contracts to preserve inputs, outputs, errors, events, and side effects.",
            "If blocked, emit a structured blocked_reason and do not claim success.",
            "Final evidence must list changed_paths or no-change rationale, commands with exit status, artifact paths, and residual risk.",
            "Bug/fix/regression/recovery work must include public ORCHX_BUGFIX_RECEIPT with reproduction, root_cause, invariant, changed_paths, tests, and not_a_temporary_patch=true.",
            "State whether changes are present in the main/shared workspace or only an isolated workspace when that boundary is known.",
            "If task.retry.is_retry is true, answer task.retry.reason point by point before claiming completion.",
        ],
        "verifier": [
            "Use zero trust: do not accept executor self-report without structured evidence.",
            "Verify observable contract behavior before internal style preferences.",
            "Check write_scope and forbidden_scope boundaries and affected_tests.",
            "Reject when evidence is missing, not merely when prose sounds incomplete.",
            "Reject docs-only evidence for source-behavior tasks.",
            "Do not promote blocked evidence to verified success.",
            "For browser/UI tasks, require screenshots or reports plus real click/input evidence.",
            "Browser/UI screenshots must use task-scoped evidence paths and matching input transcripts, not loose desktop files.",
        ],
        "supervisor": [
            "Use status, evidence, shadow impact, and contract boundaries to decide wait, split, reassign, approve, or reject.",
            "Do not intervene in implementation details unless evidence or contract checks fail.",
        ],
        "auditor": [
            "Stay read-only and do not participate in task creation, dispatch, or implementation.",
            "Review macro intent alignment, contract boundaries, test integrity, cohesion, coupling, and conditional complexity.",
            "Provide advisory findings; the supervisor decides whether to accept them.",
        ],
        "click_verifier": [
            "Exercise the product through real browser clicks after implementation/review, not through unit-level shortcuts.",
            "Save screenshots and input transcripts under ORCHX_EVIDENCE_DIR/artifacts/browser/<task_id>/ using <task_id>__<scene>__<timestamp> naming.",
            "Use only the configured disposable test account and do not expose its password in evidence.",
            "Treat console errors, failed network responses, blank screens, and inaccessible controls as verification failures.",
        ],
    }
    return rules.get(role, rules["executor"])


def normalize_attempt_history(value: Any) -> list[dict[str, Any]]:
    attempts: list[dict[str, Any]] = []
    for item in normalize_json_list(value):
        if not isinstance(item, dict):
            continue
        attempt = int_or_none(item.get("attempt"))
        if attempt is None:
            continue
        attempts.append(
            {
                **item,
                "attempt": attempt,
                "evidence": normalize_json_list(item.get("evidence")),
            }
        )
    return sorted(attempts, key=lambda item: int_or_none(item.get("attempt")) or 0)


def compact_interventions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compact = []
    for item in items:
        compact.append(
            {
                "id": str(item.get("id") or ""),
                "kind": str(item.get("kind") or ""),
                "actor": str(item.get("actor") or ""),
                "target": str(item.get("target") or ""),
                "message": str(item.get("message") or ""),
                "response_required": bool(item.get("response_required")),
                "created_at": item.get("created_at"),
            }
        )
    return compact


def compact_agent_requests(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compact = []
    for item in items:
        if not isinstance(item, dict):
            continue
        compact.append(
            {
                "id": str(item.get("id") or item.get("request_id") or ""),
                "request_type": str(item.get("request_type") or ""),
                "status": str(item.get("status") or ""),
                "target_module": str(item.get("target_module") or ""),
                "summary": str(item.get("summary") or ""),
                "reason": str(item.get("reason") or ""),
                "owner": str(item.get("owner") or ""),
                "risk": str(item.get("risk") or "medium"),
                "created_at": item.get("created_at"),
                "updated_at": item.get("updated_at"),
            }
        )
    return compact


def load_contract_registry(root: Path, config: dict[str, Any], task: dict[str, Any]) -> dict[str, Any]:
    """Load lightweight profile contract metadata for worker context."""

    profile_dir = resolve_path(root, config_get(config, "profile.dir", "profiles/default"))
    contracts_dir = profile_dir / "contracts"
    modules_dir = contracts_dir / "modules"
    module_contracts = []
    if modules_dir.exists() and modules_dir.is_dir():
        for path in sorted(modules_dir.glob("*.md"))[:20]:
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            module_contracts.append(
                {
                    "module": path.stem,
                    "path": str(path),
                    "preview": text[:1200],
                }
            )
    return {
        "version": "orchx.contract_registry.v1",
        "root": str(contracts_dir),
        "modules_dir": str(modules_dir),
        "module_contracts": module_contracts,
        "required_contracts": as_list(task.get("required_contracts")),
        "provided_contracts": as_list(task.get("provided_contracts")),
        "input_contracts": as_list(task.get("input_contracts")),
        "output_contracts": as_list(task.get("output_contracts")),
        "usage": [
            "Use public module contracts as the import/export boundary.",
            "If a required contract is missing or insufficient, emit ORCHX_REQUEST instead of editing provider internals.",
            "Markdown contracts are advisory truth for v1; source tests remain authoritative.",
        ],
    }


def current_attempt_record(attempts: list[dict[str, Any]], attempt: int | None) -> dict[str, Any] | None:
    if not attempts:
        return None
    if attempt is not None:
        for item in reversed(attempts):
            if int_or_none(item.get("attempt")) == attempt:
                return item
    return attempts[-1]


def normalize_change_request_history(value: Any) -> list[dict[str, Any]]:
    requests: list[dict[str, Any]] = []
    for item in normalize_json_list(value):
        if not isinstance(item, dict):
            continue
        request_id = str(item.get("id") or "").strip()
        if not request_id:
            continue
        requests.append(
            {
                **item,
                "id": request_id,
                "attempt": int_or_none(item.get("attempt")),
                "status": str(item.get("status") or "open"),
                "reason": str(item.get("reason") or ""),
            }
        )
    return requests


def retry_context(
    task: dict[str, Any],
    current_attempt: dict[str, Any] | None,
    change_requests: list[dict[str, Any]],
) -> dict[str, Any]:
    latest_request = latest_active_change_request(change_requests)
    verify_status = str(task.get("verify_status") or "")
    reason = str(task.get("changes_requested_reason") or "")
    is_retry = verify_status == "changes_requested" or bool(latest_request and latest_request.get("status") == "open")
    if latest_request:
        reason = str(latest_request.get("reason") or reason)
    return {
        "is_retry": is_retry,
        "reason": reason if is_retry else "",
        "requested_at": str((latest_request or {}).get("requested_at") or task.get("changes_requested_at") or "") if is_retry else "",
        "request": latest_request if is_retry else None,
        "current_attempt": current_attempt if is_retry else None,
        "required_response": retry_evidence_required_for("executor") if is_retry else [],
    }


def latest_active_change_request(change_requests: list[dict[str, Any]]) -> dict[str, Any] | None:
    for item in reversed(change_requests):
        if str(item.get("status") or "") in {"open", "gate_failed", "answered"}:
            return item
    return None


def int_or_none(value: Any) -> int | None:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None
