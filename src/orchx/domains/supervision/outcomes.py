"""Artifact classification and mission outcome gates for OrchX.

The gate is intentionally semantic rather than count-based.  A documentation
mission may legitimately land only Markdown, while a source-behavior mission
should not be declared complete from supporting docs alone.
"""

from __future__ import annotations

from collections import Counter
from pathlib import PurePosixPath
from typing import Any

from orchx.shared.common import as_list, config_get
from .contracts import OutcomeGateContract, OutcomePolicyContract


DEFAULT_SUPPORTING_KINDS = {"docs", "state", "generated"}
DEFAULT_PRIMARY_KINDS = {"source", "test", "config", "contract", "asset"}
TEST_COMMAND_PATTERNS = (
    "pytest",
    "npm run",
    "npx",
    "pnpm",
    "yarn",
    "go test",
    "cargo test",
    "ruff",
    "mypy",
    "make",
)
SOURCE_SUFFIXES = {
    ".c",
    ".cc",
    ".cpp",
    ".cs",
    ".css",
    ".go",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".mjs",
    ".php",
    ".py",
    ".rb",
    ".rs",
    ".scss",
    ".sh",
    ".sql",
    ".svelte",
    ".swift",
    ".ts",
    ".tsx",
    ".vue",
}
SOURCE_SCOPE_MARKERS = {
    "src",
    "lib",
    "app",
    "apps",
    "backend",
    "frontend",
    "ui",
    "server",
    "components",
    "services",
}
SOURCE_TASK_KINDS = {
    "implementation",
    "feature",
    "frontend-surface",
    "backend-contract",
    "refactor",
    "source",
}
DOC_TASK_KINDS = {"doc", "docs", "documentation", "analysis", "gate-doc"}
DOC_SUFFIXES = {".adoc", ".md", ".mdx", ".rst", ".txt"}
CONFIG_SUFFIXES = {
    ".cfg",
    ".conf",
    ".ini",
    ".json",
    ".lock",
    ".toml",
    ".yaml",
    ".yml",
}
ASSET_SUFFIXES = {
    ".avif",
    ".gif",
    ".ico",
    ".jpeg",
    ".jpg",
    ".mp3",
    ".mp4",
    ".ogg",
    ".png",
    ".svg",
    ".webp",
    ".woff",
    ".woff2",
}


def classify_artifact_path(path: str) -> str:
    """Classify a changed path into a coarse, project-neutral artifact kind."""

    normalized = str(path or "").replace("\\", "/").strip("/")
    if not normalized:
        return "unknown"
    parts = [part.lower() for part in PurePosixPath(normalized).parts]
    name = parts[-1] if parts else normalized.lower()
    suffix = PurePosixPath(normalized).suffix.lower()
    joined = "/".join(parts)

    if any(part in {"test", "tests", "__tests__", "spec", "specs"} for part in parts) or name.endswith(
        (".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.tsx", ".spec.js")
    ):
        return "test"
    if parts[0] in {"docs", "doc", "documentation"} or suffix in DOC_SUFFIXES:
        return "docs"
    if parts[0] in {"contracts", "schemas", "schema"} or "contract" in name or "schema" in name:
        return "contract"
    if parts[0] in {"state", ".orchx", ".github"} or "/state/" in f"/{joined}/":
        return "state"
    if any(part in {"dist", "build", "coverage", "generated", "__generated__"} for part in parts):
        return "generated"
    if name in {
        "package.json",
        "pyproject.toml",
        "tsconfig.json",
        "vite.config.ts",
        "webpack.config.js",
        "rollup.config.js",
        "dockerfile",
        "makefile",
    } or suffix in CONFIG_SUFFIXES:
        return "config"
    if suffix in ASSET_SUFFIXES:
        return "asset"
    if any(part in SOURCE_SCOPE_MARKERS for part in parts) or suffix in SOURCE_SUFFIXES:
        return "source"
    return "unknown"


def build_outcome_policy(config: dict[str, Any], task: dict[str, Any]) -> OutcomePolicyContract:
    """Resolve the outcome policy from task fields, config, then write scope inference."""

    gate_config = config_get(config, "autopilot.outcome_gate", {})
    gate_config = gate_config if isinstance(gate_config, dict) else {}
    task_policy = task.get("outcome_policy") if isinstance(task.get("outcome_policy"), dict) else {}
    explicit_primary = as_list(task.get("expected_artifact_kinds")) or as_list(task_policy.get("primary_artifact_kinds"))
    configured_primary = as_list(gate_config.get("primary_artifact_kinds"))
    primary = explicit_primary or configured_primary or infer_primary_kinds_from_task(task)
    supporting = as_list(task_policy.get("supporting_artifact_kinds")) or as_list(gate_config.get("supporting_artifact_kinds"))
    if not supporting:
        supporting = sorted(DEFAULT_SUPPORTING_KINDS)
    docs_only_allowed = config_bool(
        task_policy.get("docs_only_allowed", gate_config.get("docs_only_allowed")),
        default="docs" in set(primary) and not (set(primary) - {"docs", "state", "generated"}),
    )
    require_behavior_evidence = config_bool(
        task_policy.get("require_behavior_evidence", gate_config.get("require_behavior_evidence")),
        default=bool(set(primary) & {"source", "test", "contract", "config"}),
    )
    return {
        "primary_artifact_kinds": sorted(set(str(item) for item in primary if str(item).strip())),
        "supporting_artifact_kinds": sorted(set(str(item) for item in supporting if str(item).strip())),
        "docs_only_allowed": docs_only_allowed,
        "require_behavior_evidence": require_behavior_evidence,
        "mode": str(task_policy.get("mode") or gate_config.get("mode") or "").strip().lower(),
    }


def infer_primary_kinds_from_write_scope(task: dict[str, Any]) -> list[str]:
    kinds = [classify_artifact_path(path) for path in as_list(task.get("write_scope"))]
    primary = sorted({kind for kind in kinds if kind in DEFAULT_PRIMARY_KINDS or kind == "docs"})
    return primary or []


def infer_primary_kinds_from_task(task: dict[str, Any]) -> list[str]:
    """Infer expected artifact kinds without relying on exact file paths.

    Macro task cards often carry glob scopes such as ``frontend/src/**``.  The
    path classifier can now recognize those, but the task intent is still the
    better signal for auto-generated cards.  This keeps source-behavior tasks
    from being verified through documentation-only changes while still allowing
    explicit documentation tasks to land docs.
    """

    task_kind = str(task.get("task_kind") or task.get("kind") or "").strip().lower()
    lane = str(task.get("lane") or "").strip().lower()
    if task_kind in DOC_TASK_KINDS or lane in DOC_TASK_KINDS:
        return ["docs"]
    if task_kind in SOURCE_TASK_KINDS or lane in SOURCE_TASK_KINDS:
        if "contract" in {task_kind, lane}:
            return ["contract", "test"]
        return ["source"]
    return infer_primary_kinds_from_write_scope(task)


def build_task_outcome_gate(
    config: dict[str, Any],
    task_id: str,
    task: dict[str, Any],
    write_scope_delta: dict[str, Any],
    *,
    verification: list[dict[str, Any]] | None = None,
    progress_gate: dict[str, Any] | None = None,
) -> OutcomeGateContract:
    """Evaluate whether a task's artifacts match its declared/inferred outcome."""

    if not config_bool(config_get(config, "autopilot.outcome_gate.enabled", True), True):
        return {"status": "skipped", "reason": "disabled"}

    task_delta = task_delta_for(write_scope_delta, task_id)
    changes = [item for item in task_delta.get("changes") or [] if isinstance(item, dict)]
    changed_paths = [str(item.get("path") or "") for item in changes if str(item.get("path") or "")]
    kind_counts = Counter(classify_artifact_path(path) for path in changed_paths)
    policy = build_outcome_policy(config, task)
    primary = set(policy.get("primary_artifact_kinds") or [])
    supporting = set(policy.get("supporting_artifact_kinds") or [])
    observed = set(kind_counts)
    primary_hits = sorted(observed & primary)
    supporting_only = bool(changes) and bool(observed) and observed <= supporting
    docs_only = bool(changes) and observed <= {"docs", "state", "generated"}
    behavior_evidence = has_behavior_evidence(verification or [], progress_gate or {})

    findings: list[dict[str, str]] = []
    if not changes:
        findings.append(
            {
                "code": "no_write_delta",
                "message": "No write-scope artifact changed in this wave, so task outcome movement is unproven.",
            }
        )
    if primary and changes and not primary_hits:
        findings.append(
            {
                "code": "missing_primary_artifact",
                "message": (
                    "Changed artifacts are supporting-only for this task outcome; "
                    f"expected one of {', '.join(sorted(primary))}."
                ),
            }
        )
    if docs_only and not policy.get("docs_only_allowed"):
        findings.append(
            {
                "code": "docs_only_not_allowed",
                "message": "Only documentation/supporting artifacts changed, but this task requires product/source outcome evidence.",
            }
        )
    if policy.get("require_behavior_evidence") and not behavior_evidence:
        findings.append(
            {
                "code": "missing_behavior_evidence",
                "message": "No terminal command or verifier result proves the behavioral outcome.",
            }
        )

    status = "ok" if not findings else "warning"
    return {
        "status": status,
        "task_id": task_id,
        "policy": policy,
        "changed_count": len(changes),
        "changed_paths": changed_paths[:80],
        "artifact_kinds": dict(sorted(kind_counts.items())),
        "primary_hits": primary_hits,
        "supporting_only": supporting_only,
        "docs_only": docs_only,
        "behavior_evidence": behavior_evidence,
        "findings": findings,
        "evidence": outcome_gate_evidence(status, policy, kind_counts, findings, behavior_evidence),
    }


def task_delta_for(write_scope_delta: dict[str, Any], task_id: str) -> dict[str, Any]:
    tasks = write_scope_delta.get("tasks") if isinstance(write_scope_delta.get("tasks"), dict) else {}
    payload = tasks.get(task_id)
    return payload if isinstance(payload, dict) else {"changed_count": 0, "changes": []}


def has_behavior_evidence(verification: list[dict[str, Any]], progress_gate: dict[str, Any]) -> bool:
    for item in verification:
        if not isinstance(item, dict):
            continue
        command = str(item.get("command") or "").lower()
        if command and int(item.get("exit_code") or 0) == 0:
            return True
    for command in progress_gate.get("commands") or []:
        if not isinstance(command, dict):
            continue
        statuses = {str(item).lower() for item in command.get("statuses") or []}
        if statuses & {"passed", "success", "succeeded", "ok"}:
            return True
        if str(command.get("exit") or "") == "0":
            return True
    return False


def outcome_gate_evidence(
    status: str,
    policy: dict[str, Any],
    kind_counts: Counter[str],
    findings: list[dict[str, str]],
    behavior_evidence: bool,
) -> str:
    kinds = ", ".join(f"{kind}={count}" for kind, count in sorted(kind_counts.items())) or "none"
    primary = ", ".join(policy.get("primary_artifact_kinds") or []) or "inferred-none"
    finding_text = "; ".join(item.get("code", "") for item in findings) or "none"
    return (
        "autopilot outcome gate: "
        f"status={status} primary={primary} artifact_kinds={kinds} "
        f"behavior_evidence={str(behavior_evidence).lower()} findings={finding_text}"
    )


def outcome_gate_failure_reason(gate: dict[str, Any]) -> str:
    messages: list[str] = []
    for finding in gate.get("findings") or []:
        if isinstance(finding, dict):
            messages.append(str(finding.get("message") or finding.get("code") or "outcome gate finding"))
    if not messages:
        messages.append("task artifacts do not prove mission outcome movement")
    return "outcome_gate_failed: " + "; ".join(messages[:3])


def config_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default
