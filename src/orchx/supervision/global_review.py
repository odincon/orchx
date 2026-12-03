"""Global read-only governance review for OrchX profiles.

Cartographer and Global Alignment Warden are advisory control-plane roles.  This
module writes only global-review artifacts and ledgers; it never mutates task
state, scope approvals, or evidence manifests.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import subprocess
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.policy.authority import authority_public_receipt, verify_supervisor_mutation_authority
from orchx.policy.detectors import normalize_detector_names
from orchx.policy.owners import load_owner_policy, module_for_path, owner_for_path, parse_restricted_yaml
from orchx.shared.common import config_get, resolve_path, resolve_workspace_path, safe_name


GLOBAL_REVIEW_STATE_DIR = "state/global-review"
DEFAULT_BLOCK_SEVERITIES = ("critical",)
VALID_REVIEW_MODES = {"report_only", "gate"}
VALID_SEVERITIES = {"critical", "high", "medium", "low", "info"}
UNRESOLVED_FINDING_STATUSES = {"open", "accepted", "task_emitted", "in_progress", "fixed_pending_verification"}
CLOSED_FINDING_STATUSES = {"resolved", "waived", "false_positive", "superseded"}
ADJUDICATION_TO_STATUS = {
    "accept": "accepted",
    "waive": "waived",
    "false_positive": "false_positive",
    "supersede": "superseded",
}
ALLOWED_TRANSITIONS = {
    "open": {"accepted", "waived", "false_positive", "superseded"},
    "accepted": {"task_emitted", "waived", "false_positive", "superseded", "resolved"},
    "task_emitted": {"in_progress", "waived", "superseded", "resolved"},
    "in_progress": {"fixed_pending_verification", "superseded", "resolved"},
    "fixed_pending_verification": {"resolved", "superseded"},
}
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".cache",
    ".next",
    ".pytest_cache",
    ".ruff_cache",
    ".turbo",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    "coverage",
    "out",
    "target",
}
SKIP_FILE_NAMES = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "tsconfig.tsbuildinfo"}
SKIP_REL_PREFIXES = ("state/global-review/",)
TEXT_SUFFIXES = {
    ".cfg",
    ".css",
    ".html",
    ".js",
    ".json",
    ".jsx",
    ".md",
    ".mjs",
    ".py",
    ".toml",
    ".ts",
    ".tsx",
    ".txt",
    ".yaml",
    ".yml",
}
ROUTE_HINTS = (
    "/api/",
    "/app/",
    "/pages/",
    "/routes/",
    "/controllers/",
    "/handlers/",
    "/server/",
)
TEST_CONFIG_NAMES = {
    "jest.config.js",
    "jest.config.ts",
    "package.json",
    "playwright.config.js",
    "playwright.config.ts",
    "pyproject.toml",
    "pytest.ini",
    "tox.ini",
    "vitest.config.js",
    "vitest.config.ts",
}
EVIDENCE_TERMS = {
    "acceptance",
    "artifact",
    "browser",
    "click",
    "detector",
    "evidence",
    "input",
    "manifest",
    "playwright",
    "pytest",
    "screenshot",
    "trace",
}


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def payload_sha256(payload: dict[str, Any]) -> str:
    value = {key: item for key, item in payload.items() if key != "sha256"}
    return sha256_text(canonical_json(value))


def bool_config(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on", "enabled"}


def normalize_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        raw = value
    elif isinstance(value, tuple | set):
        raw = list(value)
    else:
        raw = [value]
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def clean_rel(value: Any) -> str:
    return str(value or "").strip().replace("\\", "/").strip("/")


def global_review_config(config: dict[str, Any]) -> dict[str, Any]:
    mode = str(config_get(config, "global_review.mode", "report_only") or "report_only").strip().lower()
    if mode not in VALID_REVIEW_MODES:
        mode = "report_only"
    block_on = normalize_list(config_get(config, "global_review.block_checkpoint_on", list(DEFAULT_BLOCK_SEVERITIES)))
    block_on = [item.lower() for item in block_on if item.lower() in VALID_SEVERITIES]
    return {
        "enabled": bool_config(config_get(config, "global_review.enabled", True), default=True),
        "mode": mode,
        "state_dir": str(config_get(config, "global_review.state_dir", GLOBAL_REVIEW_STATE_DIR) or GLOBAL_REVIEW_STATE_DIR),
        "block_checkpoint_on": block_on or list(DEFAULT_BLOCK_SEVERITIES),
        "require_fresh_run_for_checkpoint": bool_config(
            config_get(config, "global_review.require_fresh_run_for_checkpoint", True),
            default=True,
        ),
        "cartographer": {
            "provider": str(config_get(config, "global_review.cartographer.provider", "") or ""),
            "reasoning_effort": str(config_get(config, "global_review.cartographer.reasoning_effort", "low") or "low"),
            "incremental": bool_config(config_get(config, "global_review.cartographer.incremental", True), default=True),
            "max_context_level": str(config_get(config, "global_review.cartographer.max_context_level", "L2") or "L2"),
        },
        "warden": {
            "provider": str(config_get(config, "global_review.warden.provider", "") or ""),
            "reasoning_effort": str(config_get(config, "global_review.warden.reasoning_effort", "high") or "high"),
            "max_context_level": str(config_get(config, "global_review.warden.max_context_level", "L3") or "L3"),
        },
    }


def global_review_state_dir(root: Path, config: dict[str, Any]) -> Path:
    return resolve_path(root, global_review_config(config)["state_dir"])


def profile_context(
    root: Path,
    config: dict[str, Any],
    *,
    profile: str = "",
    workspace_override: str = "",
    ledger_override: str = "",
) -> dict[str, Any]:
    profile_id = str(profile or config_get(config, "profile.id", "default") or "default").strip()
    configured_id = str(config_get(config, "profile.id", "") or "").strip()
    if profile_id == configured_id:
        profile_dir = resolve_path(root, config_get(config, "profile.dir", f"profiles/{profile_id}"))
        workspace = resolve_workspace_path(root, config, "workspace.target")
    else:
        profile_dir = resolve_path(root, f"profiles/{profile_id}")
        project_dir = root / "projects" / profile_id
        workspace = project_dir.resolve() if project_dir.exists() else profile_dir
    if workspace_override:
        workspace = Path(workspace_override).expanduser().resolve()
    ledger_path = resolve_path(root, ledger_override) if ledger_override else profile_dir / "requirements" / "requirement-ledger.yaml"
    return {
        "profile": profile_id,
        "configured_profile": configured_id,
        "profile_dir": profile_dir,
        "workspace": workspace,
        "ledger_path": ledger_path,
    }


def run_id(prefix: str) -> str:
    stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%SZ")
    return f"{safe_name(prefix)}-{stamp}"


def iter_workspace_files(workspace: Path, *, limit: int = 5000) -> tuple[list[Path], dict[str, Any]]:
    files: list[Path] = []
    skipped_by_limit = 0
    if not workspace.exists():
        return [], {"workspace_exists": False, "limit": limit, "skipped_by_limit": 0}
    for path in workspace.rglob("*"):
        rel_parts = path.relative_to(workspace).parts
        rel_path = path.relative_to(workspace).as_posix()
        if any(rel_path.startswith(prefix) for prefix in SKIP_REL_PREFIXES):
            continue
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        if not path.is_file():
            continue
        if path.name in SKIP_FILE_NAMES:
            continue
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in TEST_CONFIG_NAMES:
            continue
        if len(files) >= limit:
            skipped_by_limit += 1
            continue
        files.append(path)
    return files, {"workspace_exists": True, "limit": limit, "skipped_by_limit": skipped_by_limit}


def git_snapshot(path: Path) -> dict[str, Any]:
    def run_git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(path), *args],
            text=True,
            capture_output=True,
            check=False,
        )

    top = run_git("rev-parse", "--show-toplevel")
    if top.returncode != 0:
        return {"path": str(path), "available": False, "reason": "not_a_git_repository"}
    repo_root = Path((top.stdout or "").strip()).resolve()
    head = run_git("rev-parse", "HEAD")
    branch = run_git("branch", "--show-current")
    status = run_git("status", "--short")
    status_lines = [line for line in (status.stdout or "").splitlines() if line.strip()]
    return {
        "path": str(repo_root),
        "available": True,
        "head": (head.stdout or "").strip() if head.returncode == 0 else "",
        "branch": (branch.stdout or "").strip() if branch.returncode == 0 else "",
        "dirty": bool(status_lines),
        "dirty_count": len(status_lines),
    }


def rel_to(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return str(path)


def route_entries(files: list[Path], workspace: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for path in files:
        rel = "/" + rel_to(path, workspace)
        lower = rel.lower()
        name = path.name.lower()
        if any(hint in lower for hint in ROUTE_HINTS) or name in {"app.py", "urls.py", "server.py"}:
            entries.append({"path": rel.strip("/"), "kind": route_kind(rel), "language": path.suffix.lower().lstrip(".")})
    return entries[:500]


def route_kind(rel: str) -> str:
    lower = rel.lower()
    if "/api/" in lower:
        return "api"
    if "/pages/" in lower or "/app/" in lower:
        return "ui_route"
    if "/controllers/" in lower:
        return "controller"
    if "/handlers/" in lower:
        return "handler"
    return "route_candidate"


def owner_bridge_map(root: Path, workspace: Path, files: list[Path]) -> dict[str, Any]:
    policy = load_owner_policy(root)
    module_counts: Counter[str] = Counter()
    owner_counts: Counter[str] = Counter()
    examples: list[dict[str, str]] = []
    for path in files:
        rel = rel_to(path, root)
        workspace_rel = rel_to(path, workspace)
        module = module_for_path(policy, rel)
        owner = owner_for_path(policy, rel)
        module_counts[module or "unmapped"] += 1
        owner_counts[owner or "unmapped"] += 1
        if len(examples) < 100 and (module or owner):
            examples.append({"path": workspace_rel, "module": module, "owner": owner})
    return {
        "module_counts": dict(sorted(module_counts.items())),
        "owner_counts": dict(sorted(owner_counts.items())),
        "examples": examples,
    }


def test_gate_map(files: list[Path], workspace: Path) -> dict[str, Any]:
    configs: list[dict[str, Any]] = []
    test_files: list[str] = []
    commands: list[str] = []
    for path in files:
        rel = rel_to(path, workspace)
        lower = rel.lower()
        if path.name in TEST_CONFIG_NAMES:
            configs.append({"path": rel, "name": path.name})
        if is_test_file(path):
            test_files.append(rel)
        if path.name == "package.json":
            commands.extend(package_json_test_commands(path))
        elif path.name == "pyproject.toml":
            commands.append("python -m pytest")
        elif path.name == "pytest.ini":
            commands.append("pytest")
    return {
        "configs": configs[:100],
        "test_file_count": len(test_files),
        "sample_test_files": test_files[:100],
        "commands": list(dict.fromkeys(commands))[:100],
    }


def is_test_file(path: Path) -> bool:
    name = path.name.lower()
    rel = path.as_posix().lower()
    return (
        name.startswith("test_")
        or name.endswith(".test.ts")
        or name.endswith(".test.tsx")
        or name.endswith(".test.js")
        or name.endswith(".spec.ts")
        or name.endswith(".spec.tsx")
        or "/tests/" in rel
        or "/__tests__/" in rel
    )


def package_json_test_commands(path: Path) -> list[str]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    scripts = payload.get("scripts") if isinstance(payload, dict) else {}
    if not isinstance(scripts, dict):
        return []
    commands = []
    for name, command in sorted(scripts.items()):
        lower = str(name).lower()
        if any(token in lower for token in ("test", "lint", "type", "check", "e2e", "smoke")):
            commands.append(f"npm run {name}")
            if command:
                commands.append(str(command))
    return commands


def evidence_policy_map(files: list[Path], workspace: Path) -> dict[str, Any]:
    files_with_terms: list[dict[str, Any]] = []
    term_counts: Counter[str] = Counter()
    for path in files:
        if path.suffix.lower() not in {".md", ".json", ".yaml", ".yml", ".toml"}:
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            continue
        matched = sorted(term for term in EVIDENCE_TERMS if term in text)
        if not matched:
            continue
        for term in matched:
            term_counts[term] += 1
        if len(files_with_terms) < 100:
            files_with_terms.append({"path": rel_to(path, workspace), "terms": matched})
    return {
        "term_counts": dict(sorted(term_counts.items())),
        "files": files_with_terms,
        "detectors": sorted(term for term in term_counts if term in {"detector", "browser", "screenshot", "trace"}),
    }


def task_card_schema_map(root: Path) -> dict[str, Any]:
    tasks_path = root / "state" / "tasks.json"
    if not tasks_path.exists():
        return {"tasks_path": str(tasks_path), "status": "missing", "task_count": 0, "missing_v2_count": 0}
    try:
        payload = json.loads(tasks_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"tasks_path": str(tasks_path), "status": "invalid", "error": str(exc), "task_count": 0, "missing_v2_count": 0}
    raw_tasks = payload.get("tasks") if isinstance(payload, dict) else {}
    if isinstance(raw_tasks, dict):
        items = raw_tasks.items()
    elif isinstance(raw_tasks, list):
        items = [(str(item.get("id") or index), item) for index, item in enumerate(raw_tasks) if isinstance(item, dict)]
    else:
        items = []
    missing_v2: list[str] = []
    detector_counts: Counter[str] = Counter()
    for task_id, task in items:
        version = int(task.get("schema_version") or task.get("task_schema_version") or 1)
        if version < 2:
            missing_v2.append(str(task_id))
        for detector in normalize_detector_names(task.get("detectors")):
            detector_counts[detector] += 1
    return {
        "tasks_path": str(tasks_path),
        "status": "ok",
        "task_count": len(list(raw_tasks if isinstance(raw_tasks, list) else raw_tasks.keys())) if raw_tasks else 0,
        "missing_v2_count": len(missing_v2),
        "missing_v2_sample": missing_v2[:50],
        "detector_counts": dict(sorted(detector_counts.items())),
    }


def build_implementation_map(
    root: Path,
    config: dict[str, Any],
    *,
    profile: str = "",
    mode: str = "incremental",
    workspace_override: str = "",
) -> dict[str, Any]:
    ctx = profile_context(root, config, profile=profile, workspace_override=workspace_override)
    review_config = global_review_config(config)
    workspace = Path(ctx["workspace"])
    files, scan_limits = iter_workspace_files(workspace)
    routes = route_entries(files, workspace)
    tests = test_gate_map(files, workspace)
    evidence = evidence_policy_map(files, workspace)
    unknowns: list[dict[str, Any]] = []
    if not Path(ctx["ledger_path"]).exists():
        unknowns.append({"kind": "requirement_ledger_missing", "path": str(ctx["ledger_path"])})
    if not tests.get("commands") and int(tests.get("test_file_count") or 0) == 0:
        unknowns.append({"kind": "test_gate_missing", "message": "no obvious test command or test files found"})
    if not workspace.exists():
        unknowns.append({"kind": "workspace_missing", "path": str(workspace)})
    if scan_limits.get("skipped_by_limit"):
        unknowns.append({"kind": "scan_limit_reached", "skipped_by_limit": scan_limits.get("skipped_by_limit")})
    git = git_snapshot(workspace)
    if not git.get("available"):
        unknowns.append({"kind": "git_head_unavailable", "reason": git.get("reason", "")})

    payload: dict[str, Any] = {
        "run_id": run_id(f"cartographer-{ctx['profile']}"),
        "generated_at": now_iso(),
        "producer_role": "cartographer",
        "profile": ctx["profile"],
        "profile_dir": str(ctx["profile_dir"]),
        "workspace": str(workspace),
        "mode": str(mode or "incremental"),
        "git_heads": [git],
        "model_summary": {
            "status": "skipped",
            "reason": "deterministic_scan_only",
            "provider": review_config["cartographer"].get("provider", ""),
        },
        "route_map": {"count": len(routes), "entries": routes},
        "owner_bridge_map": owner_bridge_map(root, workspace, files),
        "test_gate_map": tests,
        "evidence_policy_map": evidence,
        "task_card_schema": task_card_schema_map(root),
        "scan_limits": scan_limits,
        "unknowns": unknowns,
    }
    payload["sha256"] = payload_sha256(payload)
    return payload


def write_scan_report(implementation_map: dict[str, Any]) -> str:
    route_count = implementation_map.get("route_map", {}).get("count", 0)
    test_count = implementation_map.get("test_gate_map", {}).get("test_file_count", 0)
    commands = implementation_map.get("test_gate_map", {}).get("commands") or []
    unknowns = implementation_map.get("unknowns") or []
    lines = [
        f"# Cartographer Scan: {implementation_map.get('profile', '')}",
        "",
        f"- run_id: `{implementation_map.get('run_id', '')}`",
        f"- workspace: `{implementation_map.get('workspace', '')}`",
        f"- implementation_map_sha256: `{implementation_map.get('sha256', '')}`",
        f"- route_candidates: {route_count}",
        f"- test_files: {test_count}",
        f"- test_commands: {len(commands)}",
        f"- unknowns: {len(unknowns)}",
        "",
        "## Test Commands",
        "",
    ]
    lines.extend([f"- `{command}`" for command in commands[:20]] or ["- none detected"])
    lines.extend(["", "## Unknowns", ""])
    lines.extend([f"- {item.get('kind', 'unknown')}: {item.get('path') or item.get('message') or item.get('reason') or ''}" for item in unknowns] or ["- none"])
    return "\n".join(lines) + "\n"


def persist_scan(root: Path, config: dict[str, Any], implementation_map: dict[str, Any]) -> dict[str, Any]:
    state_dir = global_review_state_dir(root, config)
    run_dir = state_dir / "maps" / safe_name(str(implementation_map["run_id"]))
    run_dir.mkdir(parents=True, exist_ok=True)
    map_path = run_dir / "implementation_map.json"
    report_path = run_dir / "scan_report.md"
    map_path.write_text(json.dumps(implementation_map, ensure_ascii=False, indent=2), encoding="utf-8")
    report_path.write_text(write_scan_report(implementation_map), encoding="utf-8")
    manifest = {
        "run_id": implementation_map["run_id"],
        "producer_role": "cartographer",
        "generated_at": now_iso(),
        "profile": implementation_map.get("profile", ""),
        "workspace": implementation_map.get("workspace", ""),
        "artifacts": [
            {"kind": "implementation_map", "path": str(map_path), "sha256": sha256_file(map_path)},
            {"kind": "scan_report", "path": str(report_path), "sha256": sha256_file(report_path)},
        ],
        "implementation_map_sha256": implementation_map.get("sha256", ""),
    }
    manifest_path = run_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"implementation_map": implementation_map, "paths": {"run_dir": str(run_dir), "map": str(map_path), "report": str(report_path), "manifest": str(manifest_path)}, "manifest": manifest}


def parse_yaml_or_json(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    try:
        import yaml  # type: ignore

        return yaml.safe_load(text)
    except Exception:
        return parse_simple_requirement_yaml(text)


def parse_simple_requirement_yaml(text: str) -> dict[str, Any]:
    """Parse a tiny requirement-ledger YAML subset without adding dependencies."""

    requirements: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    current_list_key = ""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped == "requirements:":
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent <= 2 and stripped.startswith("- "):
            body = stripped[2:].strip()
            if current:
                requirements.append(current)
            current = {}
            current_list_key = ""
            if ":" in body:
                key, value = body.split(":", 1)
                current[key.strip()] = parse_scalar(value)
            continue
        if current is not None and indent > 2 and stripped.startswith("- "):
            body = stripped[2:].strip()
            if current_list_key:
                current.setdefault(current_list_key, []).append(parse_scalar(body))
            continue
        if current is None:
            continue
        if ":" in stripped:
            key, value = stripped.split(":", 1)
            key = key.strip()
            value = value.strip()
            if value:
                current[key] = parse_scalar(value)
                current_list_key = ""
            else:
                current[key] = []
                current_list_key = key
    if current:
        requirements.append(current)
    return {"requirements": requirements} if requirements else parse_restricted_yaml(text)


def parse_scalar(value: str) -> Any:
    value = value.strip().strip("'\"")
    if value in {"[]", ""}:
        return []
    if value.startswith("[") and value.endswith("]"):
        return [part.strip().strip("'\"") for part in value[1:-1].split(",") if part.strip()]
    if value.lower() in {"true", "false"}:
        return value.lower() == "true"
    return value


def load_requirement_ledger(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ValueError(f"requirement ledger does not exist: {path}")
    payload = parse_yaml_or_json(path)
    requirements = payload.get("requirements") if isinstance(payload, dict) else payload
    if not isinstance(requirements, list):
        raise ValueError("requirement ledger must contain a requirements list")
    normalized = []
    errors: list[str] = []
    required = {"requirement_id", "title", "source", "invariant", "severity", "owners", "acceptance_surfaces", "expected_evidence", "tags"}
    for index, item in enumerate(requirements):
        if not isinstance(item, dict):
            errors.append(f"requirements[{index}] must be an object")
            continue
        missing = sorted(key for key in required if key not in item)
        if missing:
            errors.append(f"{item.get('requirement_id') or index}: missing {','.join(missing)}")
            continue
        severity = str(item.get("severity") or "medium").strip().lower()
        if severity not in VALID_SEVERITIES:
            errors.append(f"{item.get('requirement_id')}: invalid severity {severity}")
            continue
        normalized.append(
            {
                "requirement_id": str(item.get("requirement_id") or "").strip(),
                "title": str(item.get("title") or "").strip(),
                "source": str(item.get("source") or "").strip(),
                "invariant": str(item.get("invariant") or "").strip(),
                "severity": severity,
                "owners": normalize_list(item.get("owners")),
                "acceptance_surfaces": normalize_list(item.get("acceptance_surfaces")),
                "expected_evidence": normalize_list(item.get("expected_evidence")),
                "tags": normalize_list(item.get("tags")),
            }
        )
    if errors:
        raise ValueError("requirement ledger invalid: " + "; ".join(errors))
    return {"path": str(path), "sha256": sha256_file(path), "requirements": normalized}


def load_implementation_map(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("implementation map must be a JSON object")
    expected = str(payload.get("sha256") or "")
    actual = payload_sha256(payload)
    if expected != actual:
        raise ValueError(f"implementation map hash mismatch: expected {expected or '<missing>'}, actual {actual}")
    return payload


def all_map_text(implementation_map: dict[str, Any]) -> str:
    return canonical_json(
        {
            "routes": implementation_map.get("route_map", {}),
            "tests": implementation_map.get("test_gate_map", {}),
            "evidence": implementation_map.get("evidence_policy_map", {}),
            "tasks": implementation_map.get("task_card_schema", {}),
        }
    ).lower()


def requirement_tokens(requirement: dict[str, Any]) -> list[str]:
    text = f"{requirement.get('title', '')} {requirement.get('invariant', '')} {' '.join(requirement.get('tags') or [])}"
    tokens = [item.lower() for item in re.findall(r"[A-Za-z][A-Za-z0-9_-]{3,}", text)]
    return list(dict.fromkeys(tokens))[:20]


def align_requirement(requirement: dict[str, Any], implementation_map: dict[str, Any]) -> dict[str, Any]:
    haystack = all_map_text(implementation_map)
    surfaces = normalize_list(requirement.get("acceptance_surfaces"))
    evidence = normalize_list(requirement.get("expected_evidence"))
    matched_surfaces = [surface for surface in surfaces if surface.lower() in haystack or fnmatch.fnmatch(haystack, f"*{surface.lower()}*")]
    if not matched_surfaces and not surfaces:
        matched_surfaces = [token for token in requirement_tokens(requirement) if token in haystack]
    evidence_matches = [item for item in evidence if item.lower() in haystack]
    if not matched_surfaces:
        status = "unmapped"
    elif evidence and not evidence_matches:
        status = "evidence_gap"
    else:
        status = "aligned"
    return {
        "requirement_id": requirement["requirement_id"],
        "status": status,
        "severity": requirement["severity"],
        "matched_surfaces": matched_surfaces,
        "expected_evidence": evidence,
        "evidence_matches": evidence_matches,
    }


def finding_for_alignment(
    requirement: dict[str, Any],
    alignment: dict[str, Any],
    implementation_map: dict[str, Any],
    *,
    map_path: Path,
    ledger_sha256: str = "",
) -> dict[str, Any] | None:
    status = str(alignment.get("status") or "")
    if status == "aligned":
        return None
    finding_type = "requirement_unmapped" if status == "unmapped" else "evidence_policy_gap"
    fingerprint = sha256_text(
        canonical_json(
            {
                "type": finding_type,
                "profile": implementation_map.get("profile", ""),
                "requirement_id": requirement["requirement_id"],
                "title": requirement.get("title", ""),
                "invariant": requirement.get("invariant", ""),
                "surfaces": requirement.get("acceptance_surfaces", []),
                "evidence": requirement.get("expected_evidence", []),
                "ledger_sha256": ledger_sha256,
            }
        )
    )
    summary = (
        f"Requirement {requirement['requirement_id']} has no mapped implementation surface"
        if finding_type == "requirement_unmapped"
        else f"Requirement {requirement['requirement_id']} has mapped surface but missing expected evidence policy"
    )
    return {
        "finding_id": "GA-" + fingerprint[:12].upper(),
        "fingerprint": fingerprint,
        "run_id": implementation_map.get("run_id", ""),
        "profile": implementation_map.get("profile", ""),
        "status": "open",
        "severity": requirement["severity"],
        "type": finding_type,
        "requirement_id": requirement["requirement_id"],
        "implementation_map_sha256": implementation_map.get("sha256", ""),
        "summary": summary,
        "evidence": [
            {"kind": "implementation_map", "path": str(map_path), "sha256": implementation_map.get("sha256", "")},
            {"kind": "alignment_status", "status": status, "matched_surfaces": alignment.get("matched_surfaces", [])},
        ],
        "why_missed": "global requirement was not fully represented in the current implementation/test/evidence map",
        "recommended_action": "Supervisor should accept, waive, false-positive, or supersede this finding; accepted findings can emit a follow-up task card.",
        "suggested_write_scope": normalize_list(requirement.get("acceptance_surfaces")),
        "linked_tasks": [],
        "created_at": now_iso(),
    }


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    items: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            items.append(payload)
    return items


def append_jsonl(path: Path, item: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")


def findings_path(state_dir: Path) -> Path:
    return state_dir / "findings" / "findings.jsonl"


def adjudications_path(state_dir: Path) -> Path:
    return state_dir / "adjudications" / "adjudications.jsonl"


def effective_findings(state_dir: Path) -> list[dict[str, Any]]:
    findings = [dict(item) for item in read_jsonl(findings_path(state_dir))]
    by_id = {str(item.get("finding_id") or ""): item for item in findings}
    for adjudication in read_jsonl(adjudications_path(state_dir)):
        finding_id = str(adjudication.get("finding_id") or "")
        item = by_id.get(finding_id)
        if not item:
            continue
        item["status"] = str(adjudication.get("to_status") or item.get("status") or "open")
        item["last_adjudication"] = adjudication
    return sorted(by_id.values(), key=lambda item: str(item.get("created_at") or item.get("finding_id") or ""))


def record_new_findings(state_dir: Path, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    existing = effective_findings(state_dir)
    existing_fingerprints = {str(item.get("fingerprint") or "") for item in existing}
    recorded: list[dict[str, Any]] = []
    for item in candidates:
        if str(item.get("fingerprint") or "") in existing_fingerprints:
            duplicate = dict(item)
            duplicate["record_status"] = "duplicate"
            recorded.append(duplicate)
            continue
        append_jsonl(findings_path(state_dir), item)
        existing_fingerprints.add(str(item.get("fingerprint") or ""))
        recorded_item = dict(item)
        recorded_item["record_status"] = "recorded"
        recorded.append(recorded_item)
    return recorded


def build_alignment_report(payload: dict[str, Any]) -> str:
    summary = payload.get("summary") or {}
    lines = [
        f"# Global Alignment Warden: {payload.get('profile', '')}",
        "",
        f"- run_id: `{payload.get('run_id', '')}`",
        f"- implementation_map_sha256: `{payload.get('implementation_map_sha256', '')}`",
        f"- requirements: {summary.get('requirement_count', 0)}",
        f"- findings: {summary.get('finding_count', 0)}",
        f"- recorded_findings: {summary.get('recorded_finding_count', 0)}",
        "",
        "## Findings",
        "",
    ]
    findings = payload.get("findings") or []
    if not findings:
        lines.append("- none")
    for item in findings[:50]:
        lines.append(f"- {item.get('severity', '')} {item.get('finding_id', '')}: {item.get('summary', '')}")
    return "\n".join(lines) + "\n"


def run_alignment(
    root: Path,
    config: dict[str, Any],
    *,
    profile: str = "",
    implementation_map_path: Path,
    ledger_override: str = "",
) -> dict[str, Any]:
    implementation_map = load_implementation_map(implementation_map_path)
    ctx = profile_context(root, config, profile=profile or str(implementation_map.get("profile") or ""), ledger_override=ledger_override)
    ledger = load_requirement_ledger(Path(ctx["ledger_path"]))
    matrix = [align_requirement(requirement, implementation_map) for requirement in ledger["requirements"]]
    candidates: list[dict[str, Any]] = []
    for requirement, alignment in zip(ledger["requirements"], matrix, strict=True):
        item = finding_for_alignment(
            requirement,
            alignment,
            implementation_map,
            map_path=implementation_map_path,
            ledger_sha256=str(ledger.get("sha256") or ""),
        )
        if item is not None:
            candidates.append(item)
    state_dir = global_review_state_dir(root, config)
    recorded = record_new_findings(state_dir, candidates)
    run = {
        "run_id": run_id(f"warden-{ctx['profile']}"),
        "generated_at": now_iso(),
        "producer_role": "global_alignment_warden",
        "profile": ctx["profile"],
        "ledger_path": str(ctx["ledger_path"]),
        "ledger_sha256": ledger["sha256"],
        "implementation_map_path": str(implementation_map_path),
        "implementation_map_sha256": implementation_map.get("sha256", ""),
        "model_summary": {
            "status": "skipped",
            "reason": "deterministic_alignment_only",
            "provider": global_review_config(config)["warden"].get("provider", ""),
        },
        "alignment_matrix": matrix,
        "findings": recorded,
        "summary": {
            "requirement_count": len(ledger["requirements"]),
            "finding_count": len(candidates),
            "recorded_finding_count": sum(1 for item in recorded if item.get("record_status") == "recorded"),
            "duplicate_finding_count": sum(1 for item in recorded if item.get("record_status") == "duplicate"),
        },
    }
    return persist_alignment(root, config, run)


def persist_alignment(root: Path, config: dict[str, Any], run: dict[str, Any]) -> dict[str, Any]:
    state_dir = global_review_state_dir(root, config)
    run_dir = state_dir / "alignments" / safe_name(str(run["run_id"]))
    run_dir.mkdir(parents=True, exist_ok=True)
    matrix_path = run_dir / "alignment_matrix.json"
    findings_run_path = run_dir / "findings.jsonl"
    report_path = run_dir / "alignment_report.md"
    manifest_path = run_dir / "manifest.json"
    matrix_path.write_text(json.dumps(run["alignment_matrix"], ensure_ascii=False, indent=2), encoding="utf-8")
    with findings_run_path.open("w", encoding="utf-8") as handle:
        for item in run["findings"]:
            handle.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
    report_path.write_text(build_alignment_report(run), encoding="utf-8")
    manifest = {
        "run_id": run["run_id"],
        "producer_role": "global_alignment_warden",
        "generated_at": now_iso(),
        "profile": run.get("profile", ""),
        "implementation_map_sha256": run.get("implementation_map_sha256", ""),
        "ledger_sha256": run.get("ledger_sha256", ""),
        "artifacts": [
            {"kind": "alignment_matrix", "path": str(matrix_path), "sha256": sha256_file(matrix_path)},
            {"kind": "findings", "path": str(findings_run_path), "sha256": sha256_file(findings_run_path)},
            {"kind": "alignment_report", "path": str(report_path), "sha256": sha256_file(report_path)},
        ],
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "alignment": {key: value for key, value in run.items() if key not in {"alignment_matrix", "findings"}},
        "alignment_matrix": run["alignment_matrix"],
        "findings": run["findings"],
        "paths": {
            "run_dir": str(run_dir),
            "matrix": str(matrix_path),
            "findings": str(findings_run_path),
            "report": str(report_path),
            "manifest": str(manifest_path),
        },
        "manifest": manifest,
    }


def list_findings(
    root: Path,
    config: dict[str, Any],
    *,
    open_only: bool = False,
    profile: str = "",
) -> list[dict[str, Any]]:
    state_dir = global_review_state_dir(root, config)
    findings = effective_findings(state_dir)
    if profile:
        findings = [item for item in findings if str(item.get("profile") or "") in {"", profile}]
    if open_only:
        findings = [item for item in findings if str(item.get("status") or "open") in UNRESOLVED_FINDING_STATUSES]
    return findings


def adjudicate_finding(
    root: Path,
    config: dict[str, Any],
    finding_id: str,
    decision: str,
    *,
    rationale: str,
    evidence_refs: list[str] | None = None,
    artifact_refs: list[str] | None = None,
    actor: str = "supervisor",
    authority: dict[str, Any] | None = None,
) -> dict[str, Any]:
    authority_result = verify_supervisor_mutation_authority(
        root,
        "global_review_adjudicate",
        {"mutation_authority": authority} if isinstance(authority, dict) else {},
        actor=actor,
    )
    if authority_result.get("status") == "denied":
        raise PermissionError(
            "permission_denied: supervisor mutation authority required "
            f"for global_review_adjudicate ({authority_result.get('reason', '')})"
        )
    state_dir = global_review_state_dir(root, config)
    findings = {str(item.get("finding_id") or ""): item for item in effective_findings(state_dir)}
    finding = findings.get(finding_id)
    if not finding:
        raise ValueError(f"unknown global-review finding: {finding_id}")
    from_status = str(finding.get("status") or "open")
    to_status = ADJUDICATION_TO_STATUS.get(decision)
    if not to_status:
        raise ValueError(f"unsupported adjudication decision: {decision}")
    if to_status not in ALLOWED_TRANSITIONS.get(from_status, set()):
        raise ValueError(f"invalid finding status transition: {from_status} -> {to_status}")
    item = {
        "adjudication_id": "ADJ-" + sha256_text(f"{finding_id}:{decision}:{now_iso()}")[:12].upper(),
        "finding_id": finding_id,
        "decision": decision,
        "from_status": from_status,
        "to_status": to_status,
        "actor": actor or "supervisor",
        "rationale": str(rationale or "").strip(),
        "evidence_refs": normalize_list(evidence_refs),
        "artifact_refs": normalize_list(artifact_refs),
        "recorded_at": now_iso(),
        "finding_summary": finding.get("summary", ""),
        "implementation_map_sha256": finding.get("implementation_map_sha256", ""),
        "mutation_authority": authority_public_receipt(authority_result),
    }
    if not item["rationale"]:
        raise ValueError("adjudication rationale is required")
    append_jsonl(adjudications_path(state_dir), item)
    updated = dict(finding)
    updated["status"] = to_status
    updated["last_adjudication"] = item
    return {"adjudication": item, "finding": updated}


def emit_task_draft(root: Path, config: dict[str, Any], finding_id: str, *, dry_run: bool = True) -> dict[str, Any]:
    state_dir = global_review_state_dir(root, config)
    findings = {str(item.get("finding_id") or ""): item for item in effective_findings(state_dir)}
    finding = findings.get(finding_id)
    if not finding:
        raise ValueError(f"unknown global-review finding: {finding_id}")
    if str(finding.get("status") or "") != "accepted":
        raise ValueError("only Supervisor-accepted findings can emit task drafts")
    if not dry_run:
        raise ValueError("global-review emit-task currently supports --dry-run only")
    suffix = safe_name(finding_id.lower())
    write_scope = normalize_list(finding.get("suggested_write_scope"))
    task = {
        "schema_version": 2,
        "id": f"global-review-{suffix}",
        "title": f"Resolve {finding_id}: {finding.get('summary', '')}",
        "task_kind": "global_review_followup",
        "lane": "governance",
        "owner_domain": "global-review",
        "module_owner": "orchx-supervision-owner",
        "goal": finding.get("summary", ""),
        "owner": "unassigned",
        "depends_on": [],
        "write_scope": write_scope,
        "conflict_scope": list(write_scope),
        "read_scope": normalize_list(finding.get("suggested_write_scope")),
        "forbidden_scope": ["state/global-review/**"],
        "acceptance": [finding.get("recommended_action", "resolve accepted global-review finding")],
        "required_evidence": ["Supervisor adjudication reference", "verification command output", "artifact hash reference"],
        "affected_tests": [],
        "detectors": ["no-worker-self-report"],
        "scope_expansion_policy": {"mode": "supervisor_decision_required"},
        "visible_write_required": False,
        "strict_artifact_policy": {"state/global-review/**": "read_only"},
        "risk": [f"global_review_finding:{finding_id}", f"severity:{finding.get('severity', '')}"],
        "status": "draft",
    }
    return {"dry_run": True, "finding": finding, "task": task}


def latest_manifest(state_dir: Path, group: str) -> dict[str, Any]:
    base = state_dir / group
    if not base.exists():
        return {}
    candidates = sorted(base.glob("*/manifest.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not candidates:
        return {}
    try:
        return json.loads(candidates[0].read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def artifact_path_from_manifest(manifest: dict[str, Any], kind: str) -> Path | None:
    for artifact in manifest.get("artifacts") or []:
        if not isinstance(artifact, dict):
            continue
        if str(artifact.get("kind") or "") != kind:
            continue
        path = Path(str(artifact.get("path") or "")).expanduser()
        return path if path.exists() else None
    return None


def freshness_status(latest_scan: dict[str, Any], latest_alignment: dict[str, Any]) -> dict[str, Any]:
    blockers: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if not latest_scan:
        blockers.append({"kind": "fresh_scan_missing", "message": "no Cartographer scan manifest is available"})
    else:
        map_path = artifact_path_from_manifest(latest_scan, "implementation_map")
        if not map_path:
            blockers.append({"kind": "fresh_scan_map_missing", "message": "latest scan manifest does not reference an existing implementation map"})
        else:
            try:
                implementation_map = load_implementation_map(map_path)
            except (OSError, ValueError, json.JSONDecodeError) as exc:
                blockers.append({"kind": "fresh_scan_hash_invalid", "message": str(exc)})
            else:
                scanned_git = (implementation_map.get("git_heads") or [{}])[0]
                workspace = Path(str(implementation_map.get("workspace") or "")).expanduser()
                current_git = git_snapshot(workspace) if workspace else {"available": False, "reason": "workspace_missing"}
                if scanned_git.get("available") and current_git.get("available"):
                    if str(scanned_git.get("head") or "") != str(current_git.get("head") or ""):
                        blockers.append(
                            {
                                "kind": "fresh_scan_head_stale",
                                "message": "workspace git head changed after latest Cartographer scan",
                                "scan_head": scanned_git.get("head", ""),
                                "current_head": current_git.get("head", ""),
                            }
                        )
                    if bool(scanned_git.get("dirty")) != bool(current_git.get("dirty")) or int(scanned_git.get("dirty_count") or 0) != int(current_git.get("dirty_count") or 0):
                        blockers.append(
                            {
                                "kind": "fresh_scan_dirty_stale",
                                "message": "workspace dirty state changed after latest Cartographer scan",
                                "scan_dirty_count": int(scanned_git.get("dirty_count") or 0),
                                "current_dirty_count": int(current_git.get("dirty_count") or 0),
                            }
                        )
                elif not current_git.get("available"):
                    warnings.append({"kind": "fresh_scan_git_unavailable", "message": str(current_git.get("reason") or "git unavailable")})
    if not latest_alignment:
        blockers.append({"kind": "fresh_alignment_missing", "message": "no Global Alignment Warden run manifest is available"})
    elif latest_scan and str(latest_alignment.get("implementation_map_sha256") or "") != str(latest_scan.get("implementation_map_sha256") or ""):
        blockers.append(
            {
                "kind": "fresh_alignment_stale",
                "message": "latest Warden alignment does not consume the latest Cartographer map",
                "alignment_map_sha256": latest_alignment.get("implementation_map_sha256", ""),
                "latest_map_sha256": latest_scan.get("implementation_map_sha256", ""),
            }
        )
    status = "fail" if blockers else "warn" if warnings else "pass"
    return {"status": status, "blockers": blockers, "warnings": warnings}


def build_gate_result(root: Path, config: dict[str, Any], *, profile: str = "") -> dict[str, Any]:
    review_config = global_review_config(config)
    state_dir = global_review_state_dir(root, config)
    latest_scan = latest_manifest(state_dir, "maps")
    latest_alignment = latest_manifest(state_dir, "alignments")
    unresolved = list_findings(root, config, open_only=True, profile=profile)
    block_on = set(review_config["block_checkpoint_on"])
    blocking_findings = [
        item for item in unresolved if str(item.get("severity") or "").lower() in block_on
    ]
    freshness = freshness_status(latest_scan, latest_alignment) if review_config["require_fresh_run_for_checkpoint"] else {"status": "not_required", "blockers": [], "warnings": []}
    mode = review_config["mode"]
    enabled = bool(review_config["enabled"])
    report_only_ack_required = bool(enabled and mode == "report_only" and blocking_findings)
    freshness_blockers = freshness.get("blockers") or []
    blocking = bool(enabled and mode == "gate" and (blocking_findings or freshness_blockers))
    if not enabled:
        status = "disabled"
    elif blocking:
        status = "fail"
    elif unresolved or freshness.get("status") in {"fail", "warn"}:
        status = "warn"
    else:
        status = "pass"
    return {
        "enabled": enabled,
        "mode": mode,
        "status": status,
        "blocking": blocking,
        "ack_required": report_only_ack_required,
        "ack_reason": "report_only_open_block_severity_findings" if report_only_ack_required else "",
        "reason": "global_review_gate_failed" if blocking_findings else "global_review_freshness_failed" if freshness_blockers else "",
        "block_checkpoint_on": sorted(block_on),
        "unresolved_count": len(unresolved),
        "blocking_count": len(blocking_findings),
        "blocking_findings": blocking_findings,
        "freshness": freshness,
        "latest_scan": latest_scan,
        "latest_alignment": latest_alignment,
    }


def build_global_review_summary(root: Path, config: dict[str, Any], *, profile: str = "") -> dict[str, Any]:
    state_dir = global_review_state_dir(root, config)
    findings = list_findings(root, config, open_only=False, profile=profile)
    unresolved = [item for item in findings if str(item.get("status") or "open") in UNRESOLVED_FINDING_STATUSES]
    counts_by_severity: Counter[str] = Counter(str(item.get("severity") or "unknown") for item in unresolved)
    adjudications = read_jsonl(adjudications_path(state_dir))
    return {
        "ok": True,
        "state_dir": str(state_dir),
        "config": global_review_config(config),
        "latest_scan": latest_manifest(state_dir, "maps"),
        "latest_alignment": latest_manifest(state_dir, "alignments"),
        "open_finding_counts": dict(sorted(counts_by_severity.items())),
        "open_findings": unresolved[:100],
        "finding_count": len(findings),
        "adjudication_count": len(adjudications),
        "latest_adjudications": adjudications[-20:],
        "gate": build_gate_result(root, config, profile=profile),
    }
