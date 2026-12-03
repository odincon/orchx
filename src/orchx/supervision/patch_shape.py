"""Provider-neutral patch-shape and architecture-boundary audit."""

from __future__ import annotations

import fnmatch
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any

from orchx.domains.supervision.acceptance_check import task_acceptance_text, task_is_docs_only
from orchx.execution.run_capsule import current_attempt, run_root, write_json
from orchx.execution.worker_receipts import validate_bugfix_receipt
from orchx.shared.common import as_list, config_get, resolve_workspace_path, safe_name


DEFAULT_PROVIDER_BRAND_ALLOWED_GLOBS = (
    "src/orchx/execution/worker_provider.py",
    "src/orchx/execution/boundary.py",
    "src/orchx/execution/preflight.py",
    "src/orchx/runtime/*tee.py",
    "tests/**",
)
DEFAULT_PRIVATE_SURFACE_ALLOWED_GLOBS = (
    "src/orchx/supervision/patch_shape.py",
    "src/orchx/execution/context_broker.py",
    "src/orchx/execution/boundary.py",
    "src/orchx/execution/preflight.py",
    "tests/**",
)
PRIVATE_SURFACE_TOKENS = (
    "C:\\Users\\",
    ".claude",
    ".codex",
    ".ssh",
    "state/tasks.json",
)
POSIX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_.-])(/home/[A-Za-z0-9_.-]+(?:/[^\s\"'`),;]*)?)")
BUGFIX_TASK_TOKENS = (
    "bug",
    "broken",
    "fix",
    "regression",
    "recovery",
    "repair",
    "回归",
    "修复",
    "恢复",
    "故障",
    "补丁",
)
SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts", ".tsx", ".sh", ".rs", ".go", ".java", ".kt", ".css"}
BRANCH_TOKENS = ("if ", "elif ", "else:", "case ", "match ", "switch", " == ", " != ", ".startswith", " in ")


def config_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _patch_config(config: dict[str, Any]) -> dict[str, Any]:
    value = config_get(config, "supervisor.patch_shape", {})
    return value if isinstance(value, dict) else {}


def patch_shape_enabled(config: dict[str, Any]) -> bool:
    return config_bool(_patch_config(config).get("enabled"), True)


def block_on_critical(config: dict[str, Any]) -> bool:
    return config_bool(_patch_config(config).get("block_on_critical"), True)


def configured_globs(config: dict[str, Any], key: str, default: tuple[str, ...]) -> list[str]:
    value = _patch_config(config).get(key)
    if isinstance(value, list):
        return [str(item) for item in value if str(item or "").strip()]
    return list(default)


def business_terms(config: dict[str, Any]) -> list[str]:
    return [str(item).strip() for item in as_list(_patch_config(config).get("business_terms_deny")) if str(item).strip()]


def provider_terms(config: dict[str, Any]) -> list[str]:
    providers = config_get(config, "worker.providers", {})
    terms: list[str] = []
    if isinstance(providers, dict):
        for provider_id, provider in providers.items():
            for value in (provider_id, provider.get("adapter") if isinstance(provider, dict) else ""):
                text = str(value or "").strip().lower()
                if text and text not in terms:
                    terms.append(text)
    default_provider = str(config_get(config, "worker.default_provider", "") or "").strip().lower()
    if default_provider and default_provider not in terms:
        terms.append(default_provider)
    return terms


def glob_allowed(path: str, patterns: list[str]) -> bool:
    normalized = path.replace("\\", "/")
    return any(fnmatch.fnmatch(normalized, pattern) for pattern in patterns)


def changed_paths_from_receipt(receipt: dict[str, Any] | None) -> list[str]:
    if not isinstance(receipt, dict):
        return []
    paths: list[str] = []
    for item in receipt.get("changed") or []:
        if isinstance(item, dict):
            text = str(item.get("path") or "").strip()
            if text and text not in paths:
                paths.append(text)
    for item in as_list(receipt.get("changed_paths")):
        if item not in paths:
            paths.append(item)
    return paths


def task_requires_bugfix_receipt(task: dict[str, Any]) -> bool:
    if task_is_docs_only(task):
        return False
    haystack = " ".join(
        [
            str(task.get("id") or ""),
            str(task.get("task_id") or ""),
            str(task.get("title") or ""),
            str(task.get("lane") or ""),
            task_acceptance_text(task),
        ]
    ).lower()
    return any(token in haystack for token in BUGFIX_TASK_TOKENS)


def resolve_changed_file(root: Path, config: dict[str, Any], rel_path: str) -> Path:
    raw = Path(str(rel_path))
    if raw.is_absolute():
        return raw
    root_candidate = (root / raw).resolve(strict=False)
    if root_candidate.exists():
        return root_candidate
    workspace = resolve_workspace_path(root, config, "workspace.target")
    return (workspace / raw).resolve(strict=False)


def display_changed_path(root: Path, config: dict[str, Any], path: Path, original: str) -> str:
    for base in (root, resolve_workspace_path(root, config, "workspace.target")):
        try:
            return path.relative_to(base).as_posix()
        except ValueError:
            continue
    return original


def make_finding(
    severity: str,
    category: str,
    *,
    path: str = "",
    line: int = 0,
    message: str,
    evidence: str = "",
) -> dict[str, Any]:
    return {
        "severity": severity,
        "category": category,
        "path": path,
        "line": line,
        "message": message,
        "evidence": evidence[:500],
    }


def _line_has_provider_branch(line: str, terms: list[str]) -> bool:
    lowered = line.lower()
    return any(term in lowered for term in terms) and any(token in lowered for token in BRANCH_TOKENS)


def _source_lines(path: Path) -> list[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def private_surface_token(value: str) -> str:
    """Return a real host-private token, ignoring product-virtual home paths."""

    actual_home = Path.home().resolve(strict=False).as_posix()
    sanitized = value
    for match in POSIX_HOME_RE.finditer(value):
        candidate = match.group(1).rstrip(".,:;")
        if candidate == actual_home or candidate.startswith(actual_home + "/"):
            return actual_home
        # `/home/user/...` is a common product-virtual Files path.  Do not let
        # suffixes such as `.ssh` turn it into a host leak finding.
        sanitized = sanitized.replace(match.group(1), "<virtual-home-path>")
    lowered = sanitized.lower()
    for token in PRIVATE_SURFACE_TOKENS:
        if token.lower() in lowered:
            return token
    return ""


def audit_source_file(
    root: Path,
    config: dict[str, Any],
    rel_path: str,
    *,
    provider_names: list[str],
    business_names: list[str],
) -> list[dict[str, Any]]:
    path = resolve_changed_file(root, config, rel_path)
    display = display_changed_path(root, config, path, rel_path)
    suffix = PurePosixPath(display).suffix.lower()
    if not path.is_file():
        return []
    findings: list[dict[str, Any]] = []
    provider_allowed = glob_allowed(display, configured_globs(config, "provider_brand_allowed_globs", DEFAULT_PROVIDER_BRAND_ALLOWED_GLOBS))
    private_allowed = glob_allowed(display, configured_globs(config, "private_surface_allowed_globs", DEFAULT_PRIVATE_SURFACE_ALLOWED_GLOBS))
    in_core = display.startswith("src/orchx/")
    for line_no, line in enumerate(_source_lines(path), start=1):
        stripped = line.strip()
        if provider_names and in_core and suffix in SOURCE_SUFFIXES and not provider_allowed and _line_has_provider_branch(line, provider_names):
            findings.append(
                make_finding(
                    "critical",
                    "provider_brand_branch_in_core",
                    path=display,
                    line=line_no,
                    message="Provider-specific branch appeared outside the adapter/boundary layer.",
                    evidence=stripped,
                )
            )
        if business_names and in_core:
            lowered = line.lower()
            for term in business_names:
                if term.lower() in lowered:
                    findings.append(
                        make_finding(
                            "critical",
                            "business_term_in_core",
                            path=display,
                            line=line_no,
                            message="Profile/business term appeared in OrchX core code.",
                            evidence=stripped,
                        )
                    )
                    break
        if not private_allowed:
            token = private_surface_token(line)
            if token:
                findings.append(
                    make_finding(
                        "critical",
                        "private_surface_leak",
                        path=display,
                        line=line_no,
                        message="Host/control-plane private surface leaked into changed source.",
                        evidence=stripped,
                    )
                )
    return findings


def scan_worker_receipt_payload(payload: dict[str, Any] | None, *, label: str) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    findings: list[dict[str, Any]] = []
    token = private_surface_token(text)
    if token:
        findings.append(
            make_finding(
                "critical",
                "private_surface_leak",
                path=label,
                message="Worker-provided receipt references a host/control-plane private surface.",
                evidence=token,
            )
        )
    return findings


def audit_patch_shape(
    root: Path,
    config: dict[str, Any],
    task_id: str,
    task: dict[str, Any],
    *,
    sync_back_receipt: dict[str, Any] | None = None,
    run_receipt: dict[str, Any] | None = None,
    bugfix_receipt: dict[str, Any] | None = None,
    changed_paths: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    if not patch_shape_enabled(config):
        return {"status": "skipped", "reason": "disabled", "findings": [], "critical_count": 0, "warning_count": 0}

    paths = list(dict.fromkeys([*as_list(changed_paths), *changed_paths_from_receipt(sync_back_receipt)]))
    findings: list[dict[str, Any]] = []
    providers = provider_terms(config)
    business = business_terms(config)
    for rel_path in paths:
        findings.extend(audit_source_file(root, config, rel_path, provider_names=providers, business_names=business))

    receipt_payload = bugfix_receipt.get("receipt") if isinstance(bugfix_receipt, dict) else {}
    findings.extend(scan_worker_receipt_payload(receipt_payload if isinstance(receipt_payload, dict) else {}, label="bugfix_receipt"))

    needs_bugfix_receipt = task_requires_bugfix_receipt(task)
    receipt_validation = validate_bugfix_receipt(receipt_payload if isinstance(receipt_payload, dict) else {})
    if needs_bugfix_receipt and receipt_validation.get("status") != "ok":
        findings.append(
            make_finding(
                "critical",
                "bugfix_receipt_missing_or_invalid",
                message="Bug/regression/recovery task lacks a complete ORCHX_BUGFIX_RECEIPT.",
                evidence=str(receipt_validation.get("missing_fields") or receipt_validation.get("reason") or ""),
            )
        )

    if needs_bugfix_receipt and receipt_validation.get("status") != "ok":
        source_branch_paths = []
        for rel_path in paths:
            path = resolve_changed_file(root, config, rel_path)
            display = display_changed_path(root, config, path, rel_path)
            if PurePosixPath(display).suffix.lower() not in SOURCE_SUFFIXES:
                continue
            text = "\n".join(_source_lines(path)).lower()
            if sum(text.count(token) for token in BRANCH_TOKENS) >= 2:
                source_branch_paths.append(display)
        if source_branch_paths:
            findings.append(
                make_finding(
                    "warning",
                    "branching_patch_without_receipt",
                    path=source_branch_paths[0],
                    message="Changed source contains branching shape but no complete root-cause receipt.",
                    evidence=", ".join(source_branch_paths[:5]),
                )
            )

    critical_count = sum(1 for item in findings if item.get("severity") == "critical")
    warning_count = sum(1 for item in findings if item.get("severity") == "warning")
    status = "blocked" if critical_count and block_on_critical(config) else "warning" if findings else "ok"
    return {
        "task_id": task_id,
        "attempt": current_attempt(task),
        "status": status,
        "reason": "patch_shape_critical" if status == "blocked" else "",
        "critical_count": critical_count,
        "warning_count": warning_count,
        "changed_paths": paths,
        "bugfix_receipt_status": receipt_validation.get("status"),
        "bugfix_receipt_required": needs_bugfix_receipt,
        "findings": findings,
    }


def write_patch_shape_report(root: Path, task_id: str, task: dict[str, Any], report: dict[str, Any]) -> Path:
    path = run_root(root, task_id, current_attempt(task)) / "patch_shape_report.json"
    write_json(path, report)
    return path


def load_patch_shape_report(root: Path, task_id: str, task: dict[str, Any] | None = None) -> dict[str, Any] | None:
    payload = task if isinstance(task, dict) else {"attempt": 1}
    path = run_root(root, task_id, current_attempt(payload)) / "patch_shape_report.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "blocked", "reason": "patch_shape_report_invalid", "path": str(path)}
    return data if isinstance(data, dict) else {"status": "blocked", "reason": "patch_shape_report_not_object", "path": str(path)}
