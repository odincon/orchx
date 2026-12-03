"""Native Planning Agent for product and execution tradeoff records.

The planning agent is deliberately separate from Supervisor and workers.  It is
allowed to read control-plane task state and user-facing objectives, but it does
not approve tasks, launch workers, or mutate task records.  Its output is an
auditable decision record that can be reviewed before registering new work.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import as_list, config_get, resolve_path, safe_name
from orchx.state import StateRepository, has_evidence


DONE_STATUSES = {"verified", "merged"}
DONE_VERIFY_STATUSES = {"verified", "pass"}
ACTIVE_STATUSES = {"running", "claimed", "in_progress"}
READY_STATUSES = {"ready", "pending"}
REVIEW_STATUSES = {"review"}
BLOCKED_STATUSES = {"blocked", "failed", "changes_requested"}


@dataclass(frozen=True, slots=True)
class PlanningRunOptions:
    """User-facing options for one planning record."""

    label: str = "planning"
    objective: str = ""
    sprint: str = ""
    task_ids: list[str] = field(default_factory=list)
    task_prefixes: list[str] = field(default_factory=list)
    modules: list[str] = field(default_factory=list)
    budget_hours: float = 1.0
    max_next_tasks: int = 5
    run_id: str = ""


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()


def run_id_from_now(label: str = "planning") -> str:
    stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{safe_name(label or 'planning')}-{stamp}"


class PlanningRunner:
    """Build an auditable planning decision record without mutating tasks."""

    def __init__(self, root: Path, config: dict[str, Any], options: PlanningRunOptions) -> None:
        self.root = root.resolve()
        self.config = config
        self.options = options
        self.repository = StateRepository(self.root)
        self.state_dir = resolve_path(self.root, config_get(config, "orchx.state_dir", "state"))
        self.planning_dir = self.state_dir / "planning"
        self.runs_dir = self.planning_dir / "runs"
        self.reports_dir = self.planning_dir / "reports"
        self.run_id = options.run_id or run_id_from_now(options.label)
        self.state_path = self.runs_dir / f"{self.run_id}.json"
        self.report_path = self.reports_dir / f"{self.run_id}.md"
        self.latest_path = self.planning_dir / "latest.json"

    def run(self) -> dict[str, Any]:
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        tasks = self.repository.task_map()
        selected_ids = select_planning_task_ids(
            tasks,
            config=self.config,
            task_ids=self.options.task_ids,
            task_prefixes=self.options.task_prefixes,
            sprint=self.options.sprint,
            modules=self.options.modules,
        )
        selected = {
            task_id: attach_patch_shape_report(self.root, task_id, tasks.get(task_id, {}))
            for task_id in selected_ids
        }
        payload = build_planning_record(
            selected,
            all_tasks=tasks,
            options=self.options,
            run_id=self.run_id,
            report_path=self.report_path,
        )
        self.state_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.latest_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self.report_path.write_text(render_planning_report(payload), encoding="utf-8")
        return payload


def select_planning_task_ids(
    tasks: dict[str, dict[str, Any]],
    *,
    config: dict[str, Any],
    task_ids: list[str] | tuple[str, ...] = (),
    task_prefixes: list[str] | tuple[str, ...] = (),
    sprint: str = "",
    modules: list[str] | tuple[str, ...] = (),
) -> list[str]:
    selected: list[str] = []
    for value in list(task_ids) + list(modules):
        text = str(value or "").strip()
        if text and text in tasks and text not in selected:
            selected.append(text)
    sprint_key = f"sprint_{sprint}" if sprint else ""
    for value in as_list(config_get(config, f"sprint_modules.{sprint_key}", []) if sprint_key else []):
        text = str(value or "").strip()
        if text in tasks and text not in selected:
            selected.append(text)
    for prefix in task_prefixes:
        text = str(prefix or "").strip()
        if not text:
            continue
        for task_id in sorted(tasks):
            if task_id.startswith(text) and task_id not in selected:
                selected.append(task_id)
    if selected:
        return selected
    return [
        task_id
        for task_id, task in sorted(tasks.items())
        if not task_done(task) or str(task.get("priority") or "").upper() in {"P0", "P1"}
    ]


def build_planning_record(
    tasks: dict[str, dict[str, Any]],
    *,
    all_tasks: dict[str, dict[str, Any]],
    options: PlanningRunOptions,
    run_id: str,
    report_path: Path,
) -> dict[str, Any]:
    task_items = [planning_task_item(task_id, task, objective=options.objective) for task_id, task in sorted(tasks.items())]
    buckets = bucket_counts(task_items)
    next_wave = next_wave_candidates(task_items, limit=max(1, int(options.max_next_tasks)))
    risk_register = planning_risks(task_items)
    decisions = planning_decisions(task_items, objective=options.objective, budget_hours=options.budget_hours)
    stop_rules = [
        "Stop dispatch if a blocker affects the user-visible objective path.",
        "Do not accept blocked evidence as functional success.",
        "Do not close source-behavior work with docs-only evidence.",
        "Escalate write_scope expansion instead of letting workers infer ownership.",
    ]
    payload = {
        "run_id": run_id,
        "label": options.label,
        "status": "completed",
        "agent": "planning",
        "role": "user_proxy_strategy",
        "generated_at": now_iso(),
        "pid": os.getpid(),
        "objective": options.objective,
        "budget_hours": max(0.0, float(options.budget_hours)),
        "report_path": str(report_path),
        "scope": {
            "selected_task_count": len(task_items),
            "total_task_count": len(all_tasks),
            "selection": {
                "sprint": options.sprint,
                "task_ids": list(options.task_ids),
                "task_prefixes": list(options.task_prefixes),
                "modules": list(options.modules),
            },
        },
        "summary": {
            **buckets,
            "next_wave_count": len(next_wave),
            "risk_count": len(risk_register),
        },
        "decisions": decisions,
        "next_wave": next_wave,
        "risk_register": risk_register,
        "stop_rules": stop_rules,
        "do_not_do": [
            "Do not broaden architecture while selected P0/P1 paths are blocked.",
            "Do not let workers read raw control-plane history when a bounded context pack is enough.",
            "Do not submit checkpoint or backup until Supervisor has accepted verified evidence.",
        ],
        "task_digest": task_items,
    }
    payload["recommendation"] = top_level_recommendation(payload)
    return payload


def planning_task_item(task_id: str, task: dict[str, Any], *, objective: str = "") -> dict[str, Any]:
    status = str(task.get("status") or "")
    verify = str(task.get("verify_status") or "")
    priority = str(task.get("priority") or "").upper()
    evidence = as_list(task.get("evidence"))
    blocked_reason = str(task.get("blocked_reason") or task.get("changes_requested_reason") or "")
    evidence_text = "\n".join(evidence).lower()
    patch_shape = task.get("_orchx_patch_shape") if isinstance(task.get("_orchx_patch_shape"), dict) else {}
    patch_shape_blocked = (
        str(patch_shape.get("status") or "") == "blocked"
        or int(patch_shape.get("critical_count") or 0) > 0
        or ("patch_shape" in evidence_text and ("blocked" in evidence_text or "critical" in evidence_text))
    )
    return {
        "task_id": task_id,
        "title": str(task.get("title") or ""),
        "priority": priority,
        "lane": str(task.get("lane") or ""),
        "status": status,
        "verify_status": verify,
        "category": task_category(task),
        "score": task_priority_score(task_id, task, objective=objective),
        "has_evidence": has_evidence(task.get("evidence")),
        "evidence_count": len(evidence),
        "blocked_reason": blocked_reason,
        "patch_shape_risk": patch_shape_blocked,
        "patch_shape_status": str(patch_shape.get("status") or ""),
        "patch_shape_critical_count": int(patch_shape.get("critical_count") or 0),
        "write_scope_count": len(as_list(task.get("write_scope"))),
        "acceptance_count": len(as_list(task.get("acceptance"))),
        "depends_on": as_list(task.get("depends_on")),
    }


def task_done(task: dict[str, Any]) -> bool:
    return str(task.get("status") or "") in DONE_STATUSES and str(task.get("verify_status") or "") in DONE_VERIFY_STATUSES


def attach_patch_shape_report(root: Path, task_id: str, task: dict[str, Any]) -> dict[str, Any]:
    payload = dict(task or {})
    try:
        attempt = max(1, int(payload.get("attempt") or 1))
    except (TypeError, ValueError):
        attempt = 1
    path = root / "state" / "runs" / safe_name(task_id) / str(attempt) / "patch_shape_report.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        report = {}
    if isinstance(report, dict) and report:
        payload["_orchx_patch_shape"] = {
            "status": str(report.get("status") or ""),
            "critical_count": int(report.get("critical_count") or 0),
            "warning_count": int(report.get("warning_count") or 0),
        }
    return payload


def task_category(task: dict[str, Any]) -> str:
    status = str(task.get("status") or "")
    verify = str(task.get("verify_status") or "")
    if task_done(task):
        return "done"
    if status in BLOCKED_STATUSES or verify.startswith("blocked"):
        return "blocked"
    if status in ACTIVE_STATUSES:
        return "active"
    if status in REVIEW_STATUSES:
        return "needs_supervisor_review"
    if status in READY_STATUSES:
        return "ready_for_worker"
    return "unknown"


def task_priority_score(task_id: str, task: dict[str, Any], *, objective: str = "") -> int:
    score = 0
    priority = str(task.get("priority") or "").upper()
    score += {"P0": 100, "P1": 70, "P2": 40, "P3": 20}.get(priority, 10)
    category = task_category(task)
    score += {"blocked": 35, "needs_supervisor_review": 25, "ready_for_worker": 20, "active": 10}.get(category, 0)
    haystack = " ".join(
        [
            task_id,
            str(task.get("title") or ""),
            str(task.get("goal") or ""),
            str(task.get("lane") or ""),
            " ".join(as_list(task.get("acceptance"))),
        ]
    ).lower()
    for token in objective.lower().split():
        if len(token) >= 3 and token in haystack:
            score += 5
    return score


def bucket_counts(items: list[dict[str, Any]]) -> dict[str, int]:
    buckets = {
        "done": 0,
        "blocked": 0,
        "active": 0,
        "needs_supervisor_review": 0,
        "ready_for_worker": 0,
        "unknown": 0,
    }
    for item in items:
        category = str(item.get("category") or "unknown")
        buckets[category if category in buckets else "unknown"] += 1
    return buckets


def next_wave_candidates(items: list[dict[str, Any]], *, limit: int) -> list[dict[str, Any]]:
    candidates = [
        item
        for item in items
        if item.get("category") in {"blocked", "needs_supervisor_review", "ready_for_worker"}
    ]
    candidates.sort(key=lambda item: (int(item.get("score") or 0), item.get("task_id", "")), reverse=True)
    return [
        {
            "task_id": item["task_id"],
            "category": item["category"],
            "priority": item["priority"],
            "score": item["score"],
            "action": action_for_category(str(item.get("category") or "")),
            "reason": reason_for_candidate(item),
        }
        for item in candidates[:limit]
    ]


def action_for_category(category: str) -> str:
    return {
        "blocked": "resolve_or_rescope_blocker",
        "needs_supervisor_review": "supervisor_review_evidence",
        "ready_for_worker": "dispatch_worker_after_preflight",
    }.get(category, "inspect")


def reason_for_candidate(item: dict[str, Any]) -> str:
    if item.get("category") == "blocked":
        return str(item.get("blocked_reason") or "blocked task is on selected path")
    if item.get("category") == "needs_supervisor_review":
        return "review task before launching more workers"
    if item.get("category") == "ready_for_worker":
        return "ready task can be scheduled after dependency and boundary checks"
    return "requires inspection"


def planning_risks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    risks: list[dict[str, Any]] = []
    for item in items:
        if item["category"] == "blocked":
            risks.append(
                {
                    "severity": "high",
                    "task_id": item["task_id"],
                    "kind": "blocked_path",
                    "summary": item.get("blocked_reason") or "blocked task selected for planning",
                }
            )
        if item["category"] == "needs_supervisor_review" and not item.get("has_evidence"):
            risks.append(
                {
                    "severity": "medium",
                    "task_id": item["task_id"],
                    "kind": "review_without_evidence",
                    "summary": "review task has no evidence; worker self-report cannot be accepted",
                }
            )
        if item.get("write_scope_count") == 0 and item["category"] != "done":
            risks.append(
                {
                    "severity": "medium",
                    "task_id": item["task_id"],
                    "kind": "missing_write_scope",
                    "summary": "task cannot be safely dispatched without write_scope",
                }
            )
        if item.get("patch_shape_risk"):
            risks.append(
                {
                    "severity": "high",
                    "task_id": item["task_id"],
                    "kind": "patch_shape_gate",
                    "summary": "recent evidence includes patch-shape critical/blocking findings",
                }
            )
    return risks


def planning_decisions(items: list[dict[str, Any]], *, objective: str, budget_hours: float) -> list[dict[str, Any]]:
    buckets = bucket_counts(items)
    decisions: list[dict[str, Any]] = []
    if buckets["blocked"]:
        decisions.append(
            {
                "decision": "stabilize_before_expand",
                "rationale": "selected path has blockers; expanding scope would hide user-visible failure modes",
            }
        )
    if buckets["needs_supervisor_review"]:
        decisions.append(
            {
                "decision": "review_before_dispatch",
                "rationale": "review tasks may already contain usable work or evidence gaps; settle them before new waves",
            }
        )
    if budget_hours <= 2:
        decisions.append(
            {
                "decision": "narrow_wave",
                "rationale": "short budget favors one focused wave and explicit stop rules",
            }
        )
    if objective:
        decisions.append({"decision": "optimize_for_objective", "rationale": objective})
    if not decisions:
        decisions.append({"decision": "continue_small_wave", "rationale": "no selected blocker dominates the plan"})
    return decisions


def top_level_recommendation(payload: dict[str, Any]) -> dict[str, Any]:
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    if int(summary.get("blocked") or 0):
        path = "resolve_blockers"
    elif int(summary.get("needs_supervisor_review") or 0):
        path = "review_evidence"
    elif int(summary.get("ready_for_worker") or 0):
        path = "dispatch_small_wave"
    else:
        path = "hold_or_register_next_task"
    return {
        "path": path,
        "next_action": {
            "resolve_blockers": "Address blocked selected tasks or explicitly rescope them before worker dispatch.",
            "review_evidence": "Run Supervisor review over pending review tasks before launching another wave.",
            "dispatch_small_wave": "Dispatch the top ready task set with strict evidence and receipt gates.",
            "hold_or_register_next_task": "No selected executable work remains; register a bounded next task if needed.",
        }[path],
    }


def render_planning_report(payload: dict[str, Any]) -> str:
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    recommendation = payload.get("recommendation") if isinstance(payload.get("recommendation"), dict) else {}
    lines = [
        f"# Planning Run `{payload.get('run_id', '')}`",
        "",
        f"- status: `{payload.get('status', '')}`",
        f"- objective: {payload.get('objective', '') or '(none)'}",
        f"- recommendation: `{recommendation.get('path', '')}`",
        f"- selected tasks: `{(payload.get('scope') or {}).get('selected_task_count', 0)}`",
        f"- buckets: blocked=`{summary.get('blocked', 0)}` review=`{summary.get('needs_supervisor_review', 0)}` ready=`{summary.get('ready_for_worker', 0)}` done=`{summary.get('done', 0)}`",
        "",
        "## Decisions",
        "",
    ]
    for decision in payload.get("decisions") or []:
        lines.append(f"- `{decision.get('decision', '')}`: {decision.get('rationale', '')}")
    lines.extend(["", "## Next Wave", ""])
    for item in payload.get("next_wave") or []:
        lines.append(
            "- `{task}` action=`{action}` category=`{category}` reason={reason}".format(
                task=item.get("task_id", ""),
                action=item.get("action", ""),
                category=item.get("category", ""),
                reason=item.get("reason", ""),
            )
        )
    lines.extend(["", "## Risks", ""])
    for risk in payload.get("risk_register") or []:
        lines.append(f"- `{risk.get('severity', '')}` `{risk.get('task_id', '')}` {risk.get('kind', '')}: {risk.get('summary', '')}")
    lines.extend(["", "## Stop Rules", ""])
    for rule in payload.get("stop_rules") or []:
        lines.append(f"- {rule}")
    return "\n".join(lines) + "\n"


def load_latest_planning_state(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    path = resolve_path(root, config_get(config, "orchx.state_dir", "state")) / "planning/latest.json"
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def planning_status(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    state = load_latest_planning_state(root, config)
    if not state:
        return {"status": "none", "running": False}
    return {**state, "running": False}
