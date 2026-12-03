"""Rule-template macro planning for OrchX.

The architect planner is intentionally conservative. It turns a macro goal into
auditable task-card proposals, classifies risk, and only materializes low-risk
or explicitly approved tasks. It does not dispatch workers and it does not
replace the existing lanes/dispatch/autopilot gates.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, resolve_path, resolve_workspace_path, safe_name
from orchx.planning.lane_plan import REQUIRED_TASK_FIELDS, LanePlanFilters, build_multilane_plan
from orchx.state import StateRepository, first_scope_conflict, is_active_task_record, normalize_write_scope


COMMAND_RE = re.compile(
    r"\b(pytest|npm\s+run|npx|pnpm|yarn|go\s+test|cargo\s+test|ruff|mypy|python|uv|make|bash)\b",
    re.I,
)
TEMPLATE_IDS = {
    "mvp-feature",
    "refactor-gate",
    "click-verifier-gate",
    "backend-contract",
    "frontend-surface",
}
HOTSPOT_PATTERNS = (
    "config.toml",
    "state/",
    "src/orchx/cli.py",
    "src/orchx/state.py",
    "src/orchx/autopilot.py",
    "src/orchx/lane_plan.py",
    "wiring.py",
    "registry.py",
    "index.ts",
    "index.tsx",
    "sdk/index",
    "app-sdk/index",
)
HIGH_RISK_TERMS = (
    "auth",
    "billing",
    "permission",
    "security",
    "secret",
    "migration",
    "container",
    "runtime provider",
    "docker",
    "kubernetes",
)
PUBLIC_INTERFACE_TERMS = (
    "api",
    "schema",
    "contract",
    "public interface",
    "sdk",
    "manifest",
    "protocol",
)


@dataclass(frozen=True)
class ArchitectPaths:
    proposals_dir: Path
    reports_dir: Path
    state_dir: Path


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def now_compact() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def architect_paths(root: Path, config: dict[str, Any]) -> ArchitectPaths:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    return ArchitectPaths(
        proposals_dir=state_dir / "architect" / "proposals",
        reports_dir=state_dir / "architect" / "reports",
        state_dir=state_dir,
    )


def draft_architect_proposal(
    root: Path,
    config: dict[str, Any],
    *,
    goal_file: Path,
    sprint: str,
    label: str = "",
) -> dict[str, Any]:
    source = goal_file if goal_file.is_absolute() else (root / goal_file)
    if not source.exists():
        raise RuntimeError(f"goal file does not exist: {source}")
    goal_text = source.read_text(encoding="utf-8")
    sprint_text = str(sprint or "").strip()
    if not sprint_text:
        raise ValueError("sprint is required")

    templates = load_architect_templates(root, config)
    workspace = resolve_workspace_path(root, config, "workspace.target").resolve()
    layout = infer_workspace_layout(root, config, workspace)
    existing_tasks = StateRepository(root).task_map()
    used_ids: set[str] = set()
    items = macro_goal_items(goal_text)
    if not items:
        items = [first_heading_or_label(goal_text, label)]

    proposal_label = label.strip() or first_heading_or_label(goal_text, "architect-plan")
    proposal_id = f"architect-s{sprint_text}-{safe_name(slugify(proposal_label))[:32]}-{now_compact()}"
    generated_tasks = []
    for index, item in enumerate(items, start=1):
        template_id = select_template_id(item)
        template = templates.get(template_id) or templates["mvp-feature"]
        task = task_from_template(
            template,
            item=item,
            sprint=sprint_text,
            index=index,
            layout=layout,
            existing_task_ids=set(existing_tasks) | used_ids,
        )
        refine_task_scope(task, item=item, template_id=template_id, workspace=workspace)
        used_ids.add(task["id"])
        risk = classify_task_risk(
            task,
            template_id=template_id,
            item=item,
            root=root,
            config=config,
            existing_tasks=existing_tasks,
        )
        generated_tasks.append(
            {
                "task_id": task["id"],
                "template_id": template_id,
                "source_item": item,
                "task": task,
                "risk": risk,
                "auto_apply": risk["level"] == "low",
                "approval": {
                    "status": "not_required" if risk["level"] == "low" else "pending",
                    "required": risk["level"] != "low",
                },
            }
        )

    paths = architect_paths(root, config)
    proposal = {
        "proposal_id": proposal_id,
        "status": "draft",
        "created_at": now_iso(),
        "goal_file": str(source.resolve()),
        "label": proposal_label,
        "sprint": sprint_text,
        "workspace": str(workspace),
        "strategy": {
            "planner": "rule_templates_v1",
            "authority": "low_risk_auto_materialize",
            "llm_advisory": False,
        },
        "templates_used": sorted({item["template_id"] for item in generated_tasks}),
        "tasks": generated_tasks,
        "summary": summarize_proposal(generated_tasks),
    }
    write_proposal(root, config, proposal)
    return load_architect_proposal(root, config, proposal_id)


def apply_architect_proposal(
    root: Path,
    config: dict[str, Any],
    *,
    proposal_id: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    proposal = load_architect_proposal(root, config, proposal_id)
    materializable = materializable_items(proposal)
    repository = StateRepository(root)
    existing = repository.task_map()
    conflicts = [item["task_id"] for item in materializable if item["task_id"] in existing]
    if conflicts:
        raise RuntimeError(f"proposal would overwrite existing task id(s): {', '.join(conflicts)}")

    task_ids = [item["task_id"] for item in materializable]
    result = {
        "proposal_id": proposal_id,
        "dry_run": bool(dry_run),
        "sprint": str(proposal.get("sprint") or ""),
        "materializable_task_ids": task_ids,
        "deferred_task_ids": [
            item["task_id"]
            for item in proposal.get("tasks", [])
            if item.get("task_id") not in set(task_ids)
        ],
        "applied_task_ids": [] if dry_run else task_ids,
        "paths": {},
    }
    if dry_run:
        return result
    if not task_ids:
        return result

    with repository._tasks_lock():  # package-internal state mutation
        raw = repository._read_raw_tasks()
        tasks = raw.get("tasks")
        if not isinstance(tasks, dict):
            raise RuntimeError("tasks.json uses an unsupported shape (expected dict)")
        for item in materializable:
            task = dict(item["task"])
            task_id = str(task.pop("id"))
            tasks[task_id] = task
        raw["tasks"] = tasks
        raw["sprint"] = int(proposal["sprint"]) if str(proposal["sprint"]).isdigit() else proposal["sprint"]
        raw["updated_at"] = now_iso()
        repository._write_raw_tasks(raw)

    mission_path = write_architect_mission(root, config, proposal, materializable)
    update_config_sprint_modules(root / "config.toml", str(proposal["sprint"]), task_ids)

    proposal = dict(proposal)
    applied = list(proposal.get("applied", []))
    applied.append({"applied_at": now_iso(), "task_ids": task_ids})
    proposal["applied"] = applied
    proposal["status"] = "applied" if not result["deferred_task_ids"] else "partially_applied"
    write_proposal(root, config, proposal)

    result["paths"] = {
        "mission": str(mission_path),
        "tasks": str(repository.tasks_path),
        "config": str(root / "config.toml"),
    }
    repository.append_event(
        kind="architect",
        source="architect-cli",
        level="info",
        message=f"proposal {proposal_id}: applied {len(task_ids)} task(s) to sprint {proposal['sprint']}",
    )
    return result


def run_architect_proposal(
    root: Path,
    config: dict[str, Any],
    *,
    proposal_id: str,
    dry_run: bool = False,
    parallel: int = 1,
) -> dict[str, Any]:
    apply_result = apply_architect_proposal(root, config, proposal_id=proposal_id, dry_run=dry_run)
    if dry_run or not apply_result["applied_task_ids"]:
        lanes_report = {"status": "skipped", "reason": "dry_run_or_no_applied_tasks"}
    else:
        lanes_report = build_multilane_plan(
            root,
            config,
            LanePlanFilters(task_ids=tuple(apply_result["applied_task_ids"])),
            parallel=max(1, int(parallel or 1)),
        )
    return {
        "proposal_id": proposal_id,
        "dry_run": bool(dry_run),
        "apply": apply_result,
        "lanes": lanes_report,
        "autopilot_candidate": {
            "task_ids": apply_result["applied_task_ids"],
            "command": (
                "PYTHONPATH=src python -m orchx.cli autopilot run "
                + " ".join(f"--task-id {task_id}" for task_id in apply_result["applied_task_ids"])
            )
            if apply_result["applied_task_ids"]
            else "",
        },
    }


def materializable_items(proposal: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for item in proposal.get("tasks", []):
        if not isinstance(item, dict):
            continue
        approval = item.get("approval") if isinstance(item.get("approval"), dict) else {}
        if item.get("auto_apply") is True or approval.get("status") == "approved":
            out.append(item)
    return out


def load_architect_proposal(root: Path, config: dict[str, Any], proposal_id: str) -> dict[str, Any]:
    safe_id = safe_name(str(proposal_id or "").strip())
    if not safe_id:
        raise ValueError("proposal_id is required")
    path = architect_paths(root, config).proposals_dir / f"{safe_id}.json"
    if not path.exists():
        raise RuntimeError(f"proposal not found: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def write_proposal(root: Path, config: dict[str, Any], proposal: dict[str, Any]) -> None:
    paths = architect_paths(root, config)
    paths.proposals_dir.mkdir(parents=True, exist_ok=True)
    paths.reports_dir.mkdir(parents=True, exist_ok=True)
    proposal_id = safe_name(str(proposal["proposal_id"]))
    proposal_path = paths.proposals_dir / f"{proposal_id}.json"
    report_path = paths.reports_dir / f"{proposal_id}.md"
    proposal = dict(proposal)
    proposal["proposal_path"] = str(proposal_path)
    proposal["report_path"] = str(report_path)
    proposal_path.write_text(json.dumps(proposal, ensure_ascii=False, indent=2), encoding="utf-8")
    report_path.write_text(format_architect_report(proposal), encoding="utf-8")


def summarize_proposal(items: list[dict[str, Any]]) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for item in items:
        level = str((item.get("risk") or {}).get("level") or "unknown")
        counts[level] = counts.get(level, 0) + 1
    return {
        "task_count": len(items),
        "auto_apply_count": sum(1 for item in items if item.get("auto_apply") is True),
        "risk_counts": counts,
    }


def format_architect_report(proposal: dict[str, Any]) -> str:
    lines = [
        f"# Architect Proposal: {proposal.get('label', '')}",
        "",
        f"- proposal_id: `{proposal.get('proposal_id', '')}`",
        f"- sprint: `{proposal.get('sprint', '')}`",
        f"- status: `{proposal.get('status', '')}`",
        f"- goal_file: `{proposal.get('goal_file', '')}`",
        "",
        "## Summary",
        "",
        f"- tasks: {proposal.get('summary', {}).get('task_count', 0)}",
        f"- auto_apply: {proposal.get('summary', {}).get('auto_apply_count', 0)}",
        f"- risk_counts: `{json.dumps(proposal.get('summary', {}).get('risk_counts', {}), ensure_ascii=False)}`",
        "",
        "## Tasks",
        "",
    ]
    for item in proposal.get("tasks", []):
        risk = item.get("risk") or {}
        task = item.get("task") or {}
        lines.extend(
            [
                f"### {item.get('task_id', '')}",
                "",
                f"- template: `{item.get('template_id', '')}`",
                f"- risk: `{risk.get('level', '')}`",
                f"- auto_apply: `{bool(item.get('auto_apply'))}`",
                f"- approval: `{(item.get('approval') or {}).get('status', '')}`",
                f"- goal: {task.get('goal', '')}",
                f"- write_scope: `{json.dumps(task.get('write_scope', []), ensure_ascii=False)}`",
                f"- affected_tests: `{json.dumps(task.get('affected_tests', []), ensure_ascii=False)}`",
                f"- risk_reasons: `{json.dumps(risk.get('reasons', []), ensure_ascii=False)}`",
                "",
            ]
        )
    return "\n".join(lines)


def write_architect_mission(
    root: Path,
    config: dict[str, Any],
    proposal: dict[str, Any],
    items: list[dict[str, Any]],
) -> Path:
    missions_dir = resolve_path(root, config_get(config, "orchx.missions_dir", "missions"))
    missions_dir.mkdir(parents=True, exist_ok=True)
    slug = safe_name(slugify(str(proposal.get("label") or "architect-plan")))[:48]
    path = missions_dir / f"sprint-{proposal['sprint']}-architect-{slug}.md"
    lines = [
        f"# Sprint {proposal['sprint']}: Architect Materialized Plan",
        "",
        f"Source proposal: `{proposal['proposal_id']}`",
        f"Goal file: `{proposal.get('goal_file', '')}`",
        "",
        "## Materialized Tasks",
        "",
    ]
    for item in items:
        task = item["task"]
        lines.extend(
            [
                f"### {task['id']}",
                "",
                f"- lane: `{task.get('lane', '')}`",
                f"- goal: {task.get('goal', '')}",
                f"- write_scope: `{json.dumps(task.get('write_scope', []), ensure_ascii=False)}`",
                f"- affected_tests: `{json.dumps(task.get('affected_tests', []), ensure_ascii=False)}`",
                "",
            ]
        )
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def update_config_sprint_modules(config_path: Path, sprint: str, task_ids: list[str]) -> None:
    text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    key = f"sprint_{sprint}"
    existing = extract_sprint_modules(text, key)
    modules = unique([*existing, *task_ids])
    block = format_sprint_modules_block(key, modules)

    pattern = re.compile(rf"(?ms)^{re.escape(key)}\s*=\s*\[[^\]]*\]")
    if pattern.search(text):
        config_path.write_text(pattern.sub(block, text, count=1), encoding="utf-8")
        return

    section = re.search(r"(?m)^\[sprint_modules\]\s*$", text)
    if not section:
        new_text = text.rstrip() + "\n\n[sprint_modules]\n" + block + "\n"
        config_path.write_text(new_text, encoding="utf-8")
        return

    next_section = re.search(r"(?m)^\[[^\]]+\]\s*$", text[section.end() :])
    insert_at = section.end() + next_section.start() if next_section else len(text)
    prefix = text[:insert_at].rstrip()
    suffix = text[insert_at:].lstrip("\n")
    new_text = prefix + "\n" + block + "\n\n" + suffix
    config_path.write_text(new_text, encoding="utf-8")


def extract_sprint_modules(text: str, key: str) -> list[str]:
    match = re.search(rf"(?ms)^{re.escape(key)}\s*=\s*\[([^\]]*)\]", text)
    if not match:
        return []
    return re.findall(r'"([^"]+)"', match.group(1))


def format_sprint_modules_block(key: str, modules: list[str]) -> str:
    if not modules:
        return f"{key} = []"
    values = ",\n".join(f'  "{module}"' for module in modules)
    return f"{key} = [\n{values}\n]"


def macro_goal_items(text: str) -> list[str]:
    items: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        bullet = re.match(r"^[-*]\s+\[?\s*[ xX]?\]?\s*(.+)$", line)
        if bullet:
            item = bullet.group(1).strip()
            if item:
                items.append(item)
    if items:
        return unique(items)
    headings = [line.strip("# ").strip() for line in text.splitlines() if line.startswith("##")]
    return [item for item in headings if item]


def first_heading_or_label(text: str, label: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            value = stripped.strip("# ").strip()
            if value:
                return value
    return str(label or "architect-plan")


def select_template_id(item: str) -> str:
    text = item.lower()
    if any(token in text for token in ("click", "browser", "e2e", "verifier", "playwright")):
        return "click-verifier-gate"
    if any(token in text for token in ("refactor", "split", "consolidate", "bloat", "cleanup")):
        return "refactor-gate"
    if any(token in text for token in ("contract", "schema", "backend", "api", "model", "adapter")):
        return "backend-contract"
    if any(token in text for token in ("frontend", "ui", "surface", "component", "view", "page")):
        return "frontend-surface"
    if any(token in text for token in ("feature", "implement", "build", "create", "add", "support")):
        return "mvp-feature"
    return "mvp-feature"


def task_from_template(
    template: dict[str, Any],
    *,
    item: str,
    sprint: str,
    index: int,
    layout: dict[str, str],
    existing_task_ids: set[str],
) -> dict[str, Any]:
    template_id = str(template.get("id") or "mvp-feature")
    slug = slugify(item)
    task_id = unique_task_id(f"macro-s{sprint}-{template_id}-{slug}"[:96].rstrip("-"), existing_task_ids)
    filled = {key: fill_template_value(value, item=item, layout=layout) for key, value in template.items()}
    task = {
        "id": task_id,
        "title": filled.get("title") or title_from_item(item),
        "lane": filled.get("lane") or template_id,
        "goal": filled.get("goal") or item,
        "depends_on": [],
        "status": "ready",
        "verify_status": "unknown",
        "priority": filled.get("priority") or "P1",
        "owner": f"worker-{task_id}",
        "task_kind": filled.get("task_kind") or default_task_kind(template_id),
        "owner_domain": filled.get("owner_domain") or default_owner_domain(template_id),
        "module_owner": filled.get("module_owner") or default_module_owner(template_id),
        "write_scope": normalize_write_scope(filled.get("write_scope") or []),
        "read_scope": normalize_write_scope(filled.get("read_scope") or []),
        "forbidden_scope": normalize_write_scope(filled.get("forbidden_scope") or []),
        "conflict_scope": normalize_write_scope(filled.get("conflict_scope") or filled.get("write_scope") or []),
        "input_contracts": string_list(filled.get("input_contracts")),
        "output_contracts": string_list(filled.get("output_contracts")),
        "public_interfaces": string_list(filled.get("public_interfaces")),
        "affected_tests": string_list(filled.get("affected_tests")),
        "acceptance": string_list(filled.get("acceptance")),
        "required_evidence": required_evidence_for_template(template_id, filled),
        "detectors": string_list(filled.get("detectors")),
        "scope_expansion_policy": dict(
            filled.get("scope_expansion_policy") if isinstance(filled.get("scope_expansion_policy"), dict) else {}
        )
        or {"mode": "supervisor_decision_required"},
        "visible_write_required": bool(
            filled.get("visible_write_required")
            if filled.get("visible_write_required") is not None
            else template_id in {"frontend-surface", "click-verifier-gate"}
        ),
        "strict_artifact_policy": dict(
            filled.get("strict_artifact_policy") if isinstance(filled.get("strict_artifact_policy"), dict) else {}
        )
        or {"mode": "reject_strict_artifact_overflow"},
        "expected_artifact_kinds": string_list(filled.get("expected_artifact_kinds")),
        "outcome_policy": dict(filled.get("outcome_policy") if isinstance(filled.get("outcome_policy"), dict) else {}),
        "risk": string_list(filled.get("risk")),
        "evidence": [],
        "attempt": 0,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "architect": {
            "source": "rule_templates_v1",
            "template_id": template_id,
            "source_item": item,
            "sequence": index,
        },
    }
    return task


def default_owner_domain(template_id: str) -> str:
    return {
        "click-verifier-gate": "profile.verification",
        "backend-contract": "profile.backend",
        "frontend-surface": "profile.frontend",
        "refactor-gate": "profile.refactor",
        "mvp-feature": "profile.feature",
    }.get(template_id, "profile.feature")


def default_module_owner(template_id: str) -> str:
    return {
        "click-verifier-gate": "profile-verification-owner",
        "backend-contract": "profile-backend-owner",
        "frontend-surface": "profile-frontend-owner",
        "refactor-gate": "profile-refactor-owner",
        "mvp-feature": "profile-feature-owner",
    }.get(template_id, "profile-feature-owner")


def required_evidence_for_template(template_id: str, filled: dict[str, Any]) -> list[str]:
    explicit = string_list(filled.get("required_evidence"))
    if explicit:
        return explicit
    evidence = ["affected_tests"]
    if template_id in {"frontend-surface", "click-verifier-gate"}:
        evidence.append("browser_or_visible_runtime_evidence")
    return evidence


def default_task_kind(template_id: str) -> str:
    if template_id == "click-verifier-gate":
        return "verification"
    if template_id == "backend-contract":
        return "backend-contract"
    if template_id == "frontend-surface":
        return "frontend-surface"
    if template_id == "refactor-gate":
        return "refactor"
    return "feature"


def refine_task_scope(task: dict[str, Any], *, item: str, template_id: str, workspace: Path) -> None:
    """Tighten broad generated scopes when the workspace exposes clear owners.

    Architect templates intentionally start conservative and generic.  Before a
    task is materialized, we can still use project structure as advisory input
    to avoid handing a worker the whole source tree.  The refinement stays
    project-neutral: it only looks for common app/module directories already on
    disk and records what it changed in task metadata.
    """

    if template_id != "frontend-surface":
        return
    original_scope = list(task.get("write_scope") or [])
    if not any(scope.endswith("/src/**") or scope in {"src/**", "ui/src/**", "web/src/**"} for scope in original_scope):
        return
    narrowed = frontend_surface_scope_candidates(workspace, original_scope, item)
    if not narrowed:
        task.setdefault("architect", {})["scope_refinement"] = {
            "status": "unresolved_broad_scope",
            "original_write_scope": original_scope,
            "reason": "No matching frontend owner directory found for macro item.",
        }
        task.setdefault("risk", []).append("broad_source_scope_requires_architect_refinement")
        return
    task["write_scope"] = narrowed
    task["conflict_scope"] = narrowed
    task.setdefault("architect", {})["scope_refinement"] = {
        "status": "narrowed",
        "original_write_scope": original_scope,
        "write_scope": narrowed,
    }


def frontend_surface_scope_candidates(workspace: Path, write_scope: list[str], item: str) -> list[str]:
    item_tokens = tokenize_for_scope_match(item)
    if not item_tokens:
        return []
    roots = frontend_roots_from_write_scope(workspace, write_scope)
    candidates: list[tuple[str, Path]] = []
    for root_name, root_path in roots:
        src = root_path / "src"
        for base in [
            src / "apps" / "builtin",
            src / "apps",
            src / "admin",
            src / "components",
            src / "features",
            src / "modules",
        ]:
            if not base.exists():
                continue
            if base.is_dir() and base.name in {"admin"}:
                candidates.append((f"{root_name}/src/{base.relative_to(src).as_posix()}/**", base))
            for child in sorted(path for path in base.iterdir() if path.is_dir()):
                rel = child.relative_to(root_path).as_posix()
                candidates.append((f"{root_name}/{rel}/**", child))
    matches: list[str] = []
    for scope, path in candidates:
        path_tokens = tokenize_for_scope_match(path.name)
        if item_tokens & path_tokens:
            matches.append(scope)
    return sorted(set(matches))


def frontend_roots_from_write_scope(workspace: Path, write_scope: list[str]) -> list[tuple[str, Path]]:
    roots: list[tuple[str, Path]] = []
    for scope in write_scope:
        normalized = str(scope or "").strip().strip("/")
        marker = "/src/"
        if marker in normalized:
            root_name = normalized.split(marker, 1)[0]
        elif normalized.endswith("/src/**"):
            root_name = normalized[: -len("/src/**")]
        elif normalized == "src/**":
            root_name = "."
        else:
            continue
        root_path = workspace if root_name == "." else workspace / root_name
        if root_path.exists():
            roots.append((root_name, root_path))
    return roots


def tokenize_for_scope_match(value: str) -> set[str]:
    aliases = {
        "application": "app",
        "applications": "app",
        "assistant": "assistant",
        "marketplace": "market",
        "store": "market",
        "settings": "settings",
        "administrator": "admin",
        "administration": "admin",
        "notification": "notifications",
        "notify": "notifications",
        "document": "documents",
        "docs": "documents",
        "sheet": "spreadsheet",
        "sheets": "spreadsheet",
    }
    raw = re.findall(r"[a-zA-Z0-9]+", str(value or "").lower().replace("-", " ").replace("_", " "))
    tokens = {aliases.get(token, token) for token in raw if len(token) >= 3}
    tokens.update(aliases[token] for token in list(tokens) if token in aliases)
    return tokens


def classify_task_risk(
    task: dict[str, Any],
    *,
    template_id: str,
    item: str,
    root: Path,
    config: dict[str, Any],
    existing_tasks: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    reasons: list[str] = []
    level = "low"
    text = " ".join([item, task.get("goal", ""), " ".join(task.get("write_scope", []))]).lower()

    if template_id not in TEMPLATE_IDS:
        reasons.append("unknown_template")
        level = "high"
    if template_id in {"backend-contract", "mvp-feature"}:
        reasons.append(f"{template_id}_requires_supervisor_review")
        level = max_risk(level, "medium")
    if template_id == "refactor-gate":
        reasons.append("refactor_changes_existing_structure")
        level = max_risk(level, "medium")
    if any(term in text for term in HIGH_RISK_TERMS):
        reasons.append("security_runtime_or_infrastructure_term")
        level = "high"
    if any(term in text for term in PUBLIC_INTERFACE_TERMS):
        reasons.append("public_interface_or_contract_change")
        level = max_risk(level, "medium")
    if not task.get("affected_tests") or not any(COMMAND_RE.search(command) for command in task.get("affected_tests", [])):
        reasons.append("missing_runnable_affected_tests")
        level = "high"
    if not task.get("forbidden_scope"):
        reasons.append("missing_forbidden_scope")
        level = "high"
    if write_scope_hits_hotspot(task.get("write_scope", [])):
        reasons.append("write_scope_hits_shared_hotspot")
        level = max_risk(level, "medium")
    refinement = task.get("architect", {}).get("scope_refinement") if isinstance(task.get("architect"), dict) else {}
    if isinstance(refinement, dict) and refinement.get("status") == "unresolved_broad_scope":
        reasons.append("broad_source_scope_requires_architect_refinement")
        level = max_risk(level, "medium")
    profile_kind = str(config_get(config, "profile.kind", "") or "").strip().lower()
    target_is_control_plane = resolve_workspace_path(root, config, "workspace.target").resolve(
        strict=False
    ) == root.resolve(strict=False)
    if (
        control_plane_scope(task.get("write_scope", []))
        and profile_kind not in {"control-plane", "control_plane", "orchx"}
        and not target_is_control_plane
    ):
        reasons.append("orchx_control_plane_scope_in_business_profile")
        level = "high"

    active_conflict = active_write_scope_conflict(task, existing_tasks)
    if active_conflict:
        reasons.append(f"active_write_scope_conflict:{active_conflict}")
        level = "high"

    if not reasons:
        reasons.append("low_risk_template_with_tests_and_isolated_scope")
    return {"level": level, "reasons": reasons}


def max_risk(left: str, right: str) -> str:
    order = {"low": 0, "medium": 1, "high": 2}
    return left if order[left] >= order[right] else right


def write_scope_hits_hotspot(scopes: list[str]) -> bool:
    lowered = [scope.lower().strip("/") for scope in normalize_write_scope(scopes)]
    return any(any(pattern in scope for pattern in HOTSPOT_PATTERNS) for scope in lowered)


def control_plane_scope(scopes: list[str]) -> bool:
    return any(
        scope.startswith(("src/orchx/", "tests/", "scripts/", "templates/", "config.toml"))
        for scope in normalize_write_scope(scopes)
    )


def active_write_scope_conflict(task: dict[str, Any], existing_tasks: dict[str, dict[str, Any]]) -> str:
    now = datetime.now(tz=UTC)
    write_scope = normalize_write_scope(task.get("write_scope"))
    for other_id, other in existing_tasks.items():
        if not is_active_task_record(other, now):
            continue
        conflict = first_scope_conflict(write_scope, normalize_write_scope(other.get("write_scope")))
        if conflict is not None:
            return str(other_id)
    return ""


def load_architect_templates(root: Path, config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    templates_dir = resolve_path(root, config_get(config, "orchx.templates_dir", "templates")) / "architect"
    templates = default_templates()
    if not templates_dir.exists():
        return templates
    for path in sorted(templates_dir.glob("*.yaml")):
        payload = parse_simple_yaml(path.read_text(encoding="utf-8"))
        template_id = str(payload.get("id") or path.stem)
        if template_id:
            payload["id"] = template_id
            templates[template_id] = payload
    return templates


def default_templates() -> dict[str, dict[str, Any]]:
    return {
        "click-verifier-gate": {
            "id": "click-verifier-gate",
            "title": "Click verifier gate for {item}",
            "lane": "verification-click-gate",
            "task_kind": "verification",
            "goal": "Verify {item} with browser/static evidence without changing product behavior.",
            "write_scope": ["{click_verifier}"],
            "forbidden_scope": ["{backend_root}/**", "{frontend_root}/src/**"],
            "input_contracts": ["Existing user-facing behavior and task acceptance."],
            "output_contracts": ["Click/static report records observed behavior and failure classification."],
            "affected_tests": ["bash scripts/run-click-verifier.sh"],
            "acceptance": ["Browser/static verifier passes and records evidence for {item}."],
            "expected_artifact_kinds": ["test"],
            "outcome_policy": {
                "primary_artifact_kinds": ["test"],
                "supporting_artifact_kinds": ["docs", "state", "generated"],
                "docs_only_allowed": False,
                "require_behavior_evidence": True,
                "mode": "strict",
            },
        },
        "frontend-surface": {
            "id": "frontend-surface",
            "title": "Frontend surface for {item}",
            "lane": "frontend-surface",
            "task_kind": "frontend-surface",
            "goal": "Implement the frontend surface for {item} using existing app-facing contracts.",
            "write_scope": ["{frontend_root}/src/**"],
            "forbidden_scope": ["{backend_root}/**", "{frontend_root}/src/**/internal/**"],
            "input_contracts": ["Existing frontend services, SDK facades, and public UI state."],
            "output_contracts": ["User-facing UI consumes existing contracts without private backend coupling."],
            "affected_tests": [
                "cd {frontend_root} && npm run check:boundary",
                "cd {frontend_root} && npx tsc --noEmit --pretty false",
                "cd {frontend_root} && npm run build",
            ],
            "acceptance": ["Frontend build/type/boundary gates pass for {item}."],
            "expected_artifact_kinds": ["source"],
            "outcome_policy": {
                "primary_artifact_kinds": ["source"],
                "supporting_artifact_kinds": ["docs", "state", "generated"],
                "docs_only_allowed": False,
                "require_behavior_evidence": True,
                "mode": "strict",
            },
        },
        "backend-contract": {
            "id": "backend-contract",
            "title": "Backend contract for {item}",
            "lane": "backend-contract",
            "task_kind": "backend-contract",
            "goal": "Add or tighten backend contract behavior for {item} without adding app-specific branches.",
            "write_scope": ["{backend_root}/contracts/**", "{backend_root}/tests/**"],
            "forbidden_scope": ["{frontend_root}/**", "{backend_root}/infra/**"],
            "input_contracts": ["Existing backend contract and domain boundaries."],
            "output_contracts": ["Contract behavior is explicit, tested, and backward-compatible unless stated."],
            "affected_tests": ["cd {backend_root} && pytest -q"],
            "acceptance": ["Backend tests pass and contract changes have focused coverage."],
            "expected_artifact_kinds": ["contract", "test"],
            "outcome_policy": {
                "primary_artifact_kinds": ["contract", "test"],
                "supporting_artifact_kinds": ["docs", "state", "generated"],
                "docs_only_allowed": False,
                "require_behavior_evidence": True,
                "mode": "strict",
            },
        },
        "refactor-gate": {
            "id": "refactor-gate",
            "title": "Refactor gate for {item}",
            "lane": "refactor-gate",
            "task_kind": "refactor",
            "goal": "Consolidate {item} without changing observable behavior.",
            "write_scope": ["{source_root}/**", "tests/**"],
            "forbidden_scope": ["config.toml", "state/**"],
            "input_contracts": ["Current public behavior and tests are the source of truth."],
            "output_contracts": ["No behavior change except documented cleanup."],
            "affected_tests": ["pytest -q"],
            "acceptance": ["Existing tests pass and diff removes duplication or clarifies ownership."],
            "expected_artifact_kinds": ["source", "test"],
            "outcome_policy": {
                "primary_artifact_kinds": ["source", "test"],
                "supporting_artifact_kinds": ["docs", "state", "generated"],
                "docs_only_allowed": False,
                "require_behavior_evidence": True,
                "mode": "strict",
            },
        },
        "mvp-feature": {
            "id": "mvp-feature",
            "title": "MVP feature slice for {item}",
            "lane": "feature",
            "task_kind": "feature",
            "goal": "Implement a bounded MVP feature slice for {item}.",
            "write_scope": ["{source_root}/**", "tests/**"],
            "forbidden_scope": ["config.toml", "state/**", ".env*"],
            "input_contracts": ["Current product plan and existing public contracts."],
            "output_contracts": ["Feature slice has tests and does not introduce a second truth source."],
            "affected_tests": ["pytest -q"],
            "acceptance": ["Focused and full verification pass for {item}."],
            "expected_artifact_kinds": ["source", "test"],
            "outcome_policy": {
                "primary_artifact_kinds": ["source", "test"],
                "supporting_artifact_kinds": ["docs", "state", "generated"],
                "docs_only_allowed": False,
                "require_behavior_evidence": True,
                "mode": "strict",
            },
        },
    }


def parse_simple_yaml(text: str) -> dict[str, Any]:
    data: dict[str, Any] = {}
    current_key = ""
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw.startswith(" ") and ":" in raw:
            key, value = raw.split(":", 1)
            current_key = key.strip()
            value = value.strip()
            if value:
                data[current_key] = strip_quotes(value)
            else:
                data[current_key] = []
            continue
        if current_key and raw.startswith("  - "):
            data.setdefault(current_key, [])
            if not isinstance(data[current_key], list):
                raise ValueError(f"invalid template YAML: key {current_key} has scalar and list values")
            data[current_key].append(strip_quotes(raw[4:].strip()))
    return data


def strip_quotes(value: str) -> str:
    if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
        return value[1:-1]
    return value


def infer_workspace_layout(root: Path, config: dict[str, Any], workspace: Path) -> dict[str, str]:
    workspace_dir = relative_or_absolute(workspace, root)
    names = [path.name for path in workspace.iterdir() if path.is_dir()] if workspace.exists() else []
    configured_roots = config_get(config, "workspace.roots", [])
    if isinstance(configured_roots, list):
        names = unique([*(str(item).strip("/") for item in configured_roots if str(item).strip()), *names])
    backend = first_existing_name(workspace, names, ("backend", "server", "api")) or first_name(names) or "."
    frontend = first_existing_name(workspace, names, ("frontend", "ui"))
    if not frontend:
        frontend = first_existing_name(workspace, [name for name in names if name != backend], ("web",))
    frontend = frontend or (first_name([name for name in names if name != backend]) or first_name(names) or ".")
    source = "src" if (workspace / "src").exists() else (backend if backend != "." else ".")
    click = "scripts/click-verifier.mjs"
    if frontend != "." and (workspace / frontend / "scripts" / "click-verifier.mjs").exists():
        click = f"{frontend}/scripts/click-verifier.mjs"
    elif not (workspace / click).exists():
        click = "scripts/**"
    return {
        "workspace_dir": workspace_dir,
        "backend_root": backend,
        "frontend_root": frontend,
        "source_root": source,
        "click_verifier": click,
    }


def first_existing_name(workspace: Path, names: list[str], tokens: tuple[str, ...]) -> str:
    for name in names:
        lowered = name.lower()
        if any(token in lowered for token in tokens) and (workspace / name).exists():
            return name
    return ""


def first_name(names: list[str]) -> str:
    return names[0] if names else ""


def fill_template_value(value: Any, *, item: str, layout: dict[str, str]) -> Any:
    if isinstance(value, list):
        return [fill_template_value(item_value, item=item, layout=layout) for item_value in value]
    if isinstance(value, str):
        values = {"item": item, **layout}
        out = value
        for key, replacement in values.items():
            out = out.replace("{" + key + "}", replacement)
        return normalize_scope_string(out)
    return value


def normalize_scope_string(value: str) -> str:
    return value.replace("//", "/").replace("/./", "/").strip()


def string_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value if str(item).strip()]
    if value is None:
        return []
    text = str(value).strip()
    return [text] if text else []


def unique(values: list[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def title_from_item(item: str) -> str:
    return item[:80].strip().capitalize()


def slugify(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9]+", "-", value.lower()).strip("-")
    return text or "task"


def unique_task_id(base: str, existing: set[str]) -> str:
    value = safe_name(base).strip("._-") or "architect-task"
    candidate = value
    index = 2
    while candidate in existing:
        candidate = f"{value}-{index}"
        index += 1
    return candidate


def relative_or_absolute(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve()))
    except ValueError:
        return str(path.resolve())
