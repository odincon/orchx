"""Built-in read-only structured audit helpers for OrchX task outcomes."""

from __future__ import annotations

import ast
import fnmatch
import re
from pathlib import Path
from typing import Any

from orchx.shared.common import as_list


TEST_COMMAND_RE = re.compile(
    r"\b("
    r"pytest|mypy|ruff|"
    r"npm\s+(?:test|run\s+[\w:-]+)|"
    r"npx\s+[\w@./:-]+|"
    r"pnpm\s+(?:test|run\s+[\w:-]+|exec\s+[\w@./:-]+)|"
    r"yarn\s+(?:test|[\w:-]+)|"
    r"go\s+test|cargo\s+test|"
    r"python3?\s+-m\s+(?:py_compile|pytest|unittest|ruff|mypy)|"
    r"node\s+--check|"
    r"bash\s+(?:-n\s+)?[\w./:-]+\.sh"
    r")\b",
    re.I,
)
FAILURE_RE = re.compile(r"\b(failed|failure|traceback|exception|error|not\s+found|exit[ =:]?[1-9])\b", re.I)
RUNTIME_FAILURE_RE = re.compile(
    r"("
    r"\b(?:ERROR|CRITICAL|FATAL)\b|"
    r"\bError:\s+|"
    r"(?i:\bTraceback\b|"
    r"\b\w*Exception\b|"
    r"\bexit(?:ed)?[ =:]?[1-9]\b|"
    r"\bexit_code[ =:]?[1-9]\b|"
    r"\bcommand\b.*\bfailed\b|"
    r"\bfailed\s+(?:with|because|after|during|to)\b)"
    r")"
)
MISSING_EXECUTABLE_RE = re.compile(r"(?:\bsh:\s*\d+:\s*)?[\w@./:-]+:\s+not\s+found\b", re.I)
MISSING_NPM_SCRIPT_RE = re.compile(r"\bmissing\s+(?:script|executable)\b", re.I)
BASELINE_CONTEXT_RE = re.compile(r"\bbaseline\b|\bevidence[-\s]?only\b|\brecord(?:ing|s)?\b|基线|现状|证据", re.I)
TOOLING_LIMITATION_CONTEXT_RE = re.compile(
    r"\b("
    r"node_modules\s+(?:is\s+)?missing|"
    r"dependencies?\s+(?:are\s+)?(?:absent|missing|unavailable)|"
    r"(?:jest|tsc|typescript|type[-\s]?check|test)\s+(?:tooling|commands?|executables?)\s+"
    r"(?:is\s+|are\s+)?(?:unavailable|missing|absent|cannot\s+run)|"
    r"tooling\s+(?:is\s+)?(?:unavailable|missing|absent)"
    r")\b|依赖缺失|工具不可用|缺少依赖",
    re.I,
)
COMMAND_RESULT_RE = re.compile(
    r"\b(exit\s*0|passed|pass|ok|succeeded|success|0\s+violations|通过|成功|✅)\b",
    re.I,
)
WORKAROUND_RE = re.compile(r"\b(hack|workaround|temporary|temp|legacy|special|hotfix|compat|just for|bypass)\b", re.I)
NON_ACTIONABLE_FAILURE_PATTERNS = [
    re.compile(r"codex_core::session: failed to record rollout items", re.I),
    re.compile(r"codex_core::file_watcher: failed to unwatch .*No watch was found", re.I),
    re.compile(r"codex_core_plugins::manager: failed to warm featured plugin ids cache .*status 403", re.I),
    re.compile(r"\baudit\b.*(?:\bfalse[-_\s]?positive\b|\bnon[-_\s]?actionable\b|误报)", re.I),
    re.compile(r"(?:\bfalse[-_\s]?positive\b|\bnon[-_\s]?actionable\b|误报).*\baudit\b", re.I),
    re.compile(r"\borchx audit\b.*(?:\bcritical\s*[=:]\s*0\b|\b0\s+critical\b)", re.I),
    re.compile(r"\bautopilot audit:\s+audit critical finding:\s+recent logs contain failure/error indicators", re.I),
    re.compile(r"\battempt\s+\d+\s+addresses\s+the\s+change\s+request\b.*\bfailure/error indicators\b", re.I),
    re.compile(r"\battempt\s+\d+\s+evidence\s+only\b.*\b(?:failed|exit[ =:]?[1-9])\b", re.I),
    re.compile(r"\bprior\s+attempt\b.*\b(?:failed|failure|error|exit[ =:]?[1-9])\b", re.I),
    re.compile(r"\bhistorical\s+failures?\b.*\bcurrent[-_\s]?attempt\s+command\s+results\b", re.I),
    re.compile(r"\bhistorical\s+failure\s+wording\b.*\bshould\s+not\s+become\s+current\s+critical\b", re.I),
    re.compile(r"\bcurrent[-_\s]?attempt\s+retry\s+evidence\b.*\bprior\s+failed\b", re.I),
    re.compile(r"\bfailed\s+command\s+marker\b.*\baddressed\b", re.I),
    re.compile(r"\bfailed\s+command\s+marker\b.*\bprior\s+attempt\b", re.I),
    re.compile(r"\bsprint\s+\d+\b.*\bfailed\s+marker\b.*\bglob\s+expansion\b", re.I),
    re.compile(r"\bprompt\s+text\b.*\bhistorical\s+failure\s+wording\b.*\bcurrent\s+critical\s+findings\b", re.I),
    re.compile(r"\bthat\s+command\s+failed\s+because\b.*\bglob\s+expanded\b", re.I),
    re.compile(r"\bdo\s+not\s+describe\b.*\bcurrent\s+failed\b.*\bcommand\b", re.I),
    re.compile(r"\bcurrent[-_\s]?attempt\b.*\bphrases\s+such\s+as\b.*\b(?:failed|failure|error|critical)\b", re.I),
    re.compile(
        r"^\s*[-+]?\|.*\b(?:historical|prior|evidence[-\s]?only)\b.*\b(?:failed|failure|error|exit[ =:]?[1-9])\b",
        re.I,
    ),
    re.compile(r"\bfinding\s+is\s+accepted\s+as\s+a\s+valid\s+audit\s+signal\b.*\b(?:failure|error|failed|exception)\b", re.I),
    re.compile(r"\baudit\s+finding\b.*\bfailed\s+command\s+marker\b", re.I),
    re.compile(r"\bexpected\s+exit[ =:]?[1-9]\b", re.I),
    re.compile(r"\bthen\s+exit[ =:]?[1-9]\b", re.I),
    re.compile(r"\bsetError\s*\(", re.I),
    re.compile(r"\bstatus[-_\s]?fetch[-_\s]?failure\b", re.I),
    re.compile(r"\b(?:failed_requests|external_request_failures|console_errors|page_errors)\b\s*[:=]\s*(?:\[\]|\{\}|\d*\b0\b)", re.I),
    re.compile(r'"(?:failed_requests|external_request_failures|console_errors|page_errors)"\s*:\s*\[\s*\]', re.I),
    re.compile(r'"error"\s*:\s*""', re.I),
    re.compile(
        r"\b(?:first|initial)\s+run\s+failed\b.*\bafter\b.*\b(?:ok|passed|green|exit\s*0)\b",
        re.I,
    ),
]
DIFF_METADATA_RE = re.compile(r"^\s*(?:diff --git|index\s+[0-9a-f]+\b|@@\s|(?:---|\+\+\+)\s)")
PATCH_CODE_LINE_RE = re.compile(
    r"^\s*[+-]\s*(?://|/\*|\*|return\b|assert\b|raise\b|class\b|def\b|const\b|let\b|var\b|import\b|export\b|type\b|interface\b|function\b|async\b|try\b|catch\b|if\b|else\b|\}|\{|[\"'[{(]|\.\.\.[A-Za-z_$][\w$]*|[A-Za-z_$][\w$]*\??\s*[:,=]|[A-Za-z_$][\w$]*\s*\(|\.[A-Za-z_$][\w$]*\s*\()"
)
SOURCE_CODE_LINE_RE = re.compile(
    r"^\s*(?:\d+\s+)?(?:assert\b|raise\b|class\b|def\b|async\s+def\b|from\s+\S+\s+import\b|import\s+\S+|with\b|for\b|if\b|elif\b|else:|except\b|finally:|try:|return\b)"
)


def build_audit_report(
    *,
    prep_packet: dict[str, Any],
    workspace: Path | None = None,
    log_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a cheap structured audit report without mutating OrchX state."""

    workspace = workspace.resolve() if workspace else None
    log_records = log_records or []
    task = prep_packet.get("task", {})
    boundary = prep_packet.get("boundary", {})
    shadow = prep_packet.get("shadow", {})
    verification = prep_packet.get("verification", {})
    all_evidence = normalize_evidence(task.get("evidence"))
    current_attempt_evidence = normalize_evidence(task.get("current_attempt_evidence"))
    evidence = current_attempt_evidence or all_evidence

    macro_alignment = audit_macro_alignment(task, evidence)
    contract_boundary = audit_contract_boundary(boundary)
    cohesion_coupling = audit_cohesion_coupling(boundary, shadow)
    conditional_complexity = audit_conditional_complexity(boundary, workspace)
    test_integrity = audit_test_integrity(task, verification, evidence, log_records)
    evidence_gaps = audit_evidence_gaps(task, verification, evidence, log_records)
    questions = build_questions(
        macro_alignment
        + contract_boundary
        + cohesion_coupling
        + conditional_complexity
        + test_integrity
        + evidence_gaps
    )

    findings = (
        macro_alignment
        + contract_boundary
        + cohesion_coupling
        + conditional_complexity
        + test_integrity
        + evidence_gaps
    )

    return {
        "task_id": prep_packet.get("task_id", ""),
        "role": "structured_audit",
        "scope": "builtin_evidence_linter",
        "advisory_only": True,
        "can_mutate_status": False,
        "decision_advice": decision_advice(findings, task),
        "summary": summarize_findings(findings),
        "macro_alignment": macro_alignment,
        "contract_boundary_findings": contract_boundary,
        "cohesion_coupling_findings": cohesion_coupling,
        "conditional_complexity_findings": conditional_complexity,
        "test_integrity_findings": test_integrity,
        "evidence_gaps": evidence_gaps,
        "questions_for_supervisor": questions,
        "inputs": {
            "task_status": task.get("status", ""),
            "verify_status": task.get("verify_status", ""),
            "write_scope": boundary.get("write_scope", []),
            "read_scope": boundary.get("read_scope", []),
            "affected_tests": verification.get("affected_tests", []),
            "evidence_count": len(evidence),
            "all_evidence_count": len(all_evidence),
            "current_attempt_evidence_count": len(current_attempt_evidence),
            "attempt": task.get("attempt"),
            "retry": task.get("retry", {}),
            "log_count": len(log_records),
            "shadow_available": bool(shadow.get("available")),
            "shadow_revision": shadow.get("revision", ""),
        },
    }


def audit_macro_alignment(task: dict[str, Any], evidence: list[str]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    acceptance = as_list(task.get("acceptance"))
    goal = str(task.get("goal") or "").strip()
    status = str(task.get("status") or "").strip()

    if not goal:
        findings.append(finding("warning", "macro_alignment", "Task has no explicit goal, so outcome alignment is hard to audit."))
    if not acceptance:
        findings.append(finding("warning", "macro_alignment", "Task has no acceptance criteria."))
    if status in {"review", "verified", "merged"} and not evidence:
        findings.append(finding("critical", "macro_alignment", "Task is in a review/completed state without evidence."))
    if acceptance and evidence:
        evidence_text = "\n".join(evidence).lower()
        uncovered = [item for item in acceptance if not acceptance_has_evidence(item, evidence_text)]
        if len(uncovered) == len(acceptance):
            findings.append(
                finding(
                    "warning",
                    "macro_alignment",
                    "Evidence does not appear to reference any acceptance criteria directly.",
                    {"acceptance_count": len(acceptance)},
                )
            )
    return findings


def audit_contract_boundary(boundary: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    write_scope = as_list(boundary.get("write_scope"))
    input_contracts = as_list(boundary.get("input_contracts"))
    output_contracts = as_list(boundary.get("output_contracts"))
    public_interfaces = as_list(boundary.get("public_interfaces"))
    forbidden_scope = as_list(boundary.get("forbidden_scope"))

    if not write_scope:
        findings.append(finding("critical", "contract_boundary", "No write_scope is declared."))
    if code_like_scope(write_scope) and not (input_contracts or output_contracts or public_interfaces):
        findings.append(
            finding(
                "warning",
                "contract_boundary",
                "Code write_scope has no input_contracts, output_contracts, or public_interfaces; the black-box boundary is implicit.",
            )
        )
    for write_path in write_scope:
        for forbidden_path in forbidden_scope:
            severity = scope_boundary_severity(write_path, forbidden_path)
            if severity:
                findings.append(
                    finding(
                        severity,
                        "contract_boundary",
                        scope_boundary_message(severity),
                        {"write_scope": write_path, "forbidden_scope": forbidden_path},
                    )
                )
    return findings


def audit_cohesion_coupling(boundary: dict[str, Any], shadow: dict[str, Any]) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    write_scope = as_list(boundary.get("write_scope"))
    impact_set = as_list(shadow.get("impact_set"))
    owners = {scope_owner(path) for path in write_scope if path}

    if len(owners) > 3:
        findings.append(
            finding(
                "warning",
                "cohesion_coupling",
                "write_scope spans many top-level areas; consider splitting or tightening module boundaries.",
                {"owners": sorted(owners)},
            )
        )
    if len(impact_set) > max(6, len(write_scope) * 3):
        findings.append(
            finding(
                "warning",
                "cohesion_coupling",
                "Shadow impact set is broad relative to write_scope.",
                {"impact_count": len(impact_set), "write_scope_count": len(write_scope)},
            )
        )
    high_risk = []
    context = shadow.get("context", {})
    for item in context.get("dependency_context", []) if isinstance(context, dict) else []:
        node = item.get("node") or {}
        if node.get("high_coupling") or float(node.get("risk_score") or 0) >= 0.65:
            high_risk.append(node.get("path"))
    if high_risk:
        findings.append(
            finding(
                "warning",
                "cohesion_coupling",
                "write_scope includes high-coupling files.",
                {"paths": [path for path in high_risk if path]},
            )
        )
    return findings


def audit_conditional_complexity(boundary: dict[str, Any], workspace: Path | None) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if workspace is None:
        return findings

    for rel_path in as_list(boundary.get("write_scope")):
        path = safe_workspace_path(workspace, rel_path)
        if path is None or not path.exists() or path.is_dir() or not is_code_file(path):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        metrics = conditional_metrics(path, text)
        if metrics["count"] >= 15 or metrics["density_per_100_lines"] >= 8 or metrics["max_nesting"] >= 4:
            findings.append(
                finding(
                    "warning",
                    "conditional_complexity",
                    "High conditional complexity in write_scope; verify branches represent domain rules rather than patch-specific exceptions.",
                    metrics | {"path": rel_path},
                )
            )
        if WORKAROUND_RE.search(text):
            findings.append(
                finding(
                    "warning",
                    "conditional_complexity",
                    "File contains workaround/special-case language; audit whether this is a durable domain rule.",
                    {"path": rel_path},
                )
            )
    return findings


def audit_test_integrity(
    task: dict[str, Any],
    verification: dict[str, Any],
    evidence: list[str],
    log_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    affected_tests = as_list(verification.get("affected_tests"))
    evidence_text = "\n".join(evidence)
    log_text = "\n".join(line for record in log_records for line in as_list(record.get("tail")))

    if affected_tests and not has_reproducible_command(evidence_text, log_text):
        findings.append(
            finding(
                "warning",
                "test_integrity",
                "Affected tests exist but evidence does not show a test/type-check command.",
                {"affected_tests": affected_tests},
            )
        )
    missing_mentions = [test for test in affected_tests if test not in evidence_text]
    if affected_tests and len(missing_mentions) == len(affected_tests) and TEST_COMMAND_RE.search(evidence_text):
        findings.append(
            finding(
                "info",
                "test_integrity",
                "Evidence includes test commands but does not name the affected tests.",
                {"affected_tests": affected_tests},
            )
        )
    expected_patterns = expected_failure_patterns(task)
    failure_lines = actionable_failure_lines(log_text)
    expected_failure_lines, unexpected_failure_lines = split_expected_failure_lines(failure_lines, expected_patterns)
    inferred_expected_lines, unexpected_failure_lines = split_inferred_baseline_failure_lines(
        task,
        evidence_text,
        unexpected_failure_lines,
    )
    expected_failure_lines.extend(inferred_expected_lines)
    if unexpected_failure_lines:
        findings.append(
            finding(
                "critical",
                "test_integrity",
                "Recent logs contain failure/error indicators.",
                {"matches": unexpected_failure_lines[:5]},
            )
        )
    if expected_failure_lines:
        findings.append(
            finding(
                "info",
                "expected_baseline_failure",
                "Failure/error indicators matched this task's expected failure baseline.",
                {
                    "matches": expected_failure_lines[:5],
                    "expected_failure_patterns": expected_patterns[:10],
                    "inferred_expected_missing_runtime_count": len(inferred_expected_lines),
                },
            )
        )
    ignored_lines = ignored_failure_lines(log_text)
    if ignored_lines:
        findings.append(
            finding(
                "info",
                "infrastructure_notice",
                "Ignored non-actionable failure/error log indicators.",
                {"matches": ignored_lines[:5]},
            )
        )
    return findings


def audit_evidence_gaps(
    task: dict[str, Any],
    verification: dict[str, Any],
    evidence: list[str],
    log_records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    status = str(task.get("status") or "")
    if status in {"review", "verified", "merged"} and not evidence:
        findings.append(finding("critical", "evidence", "No evidence is present for a task that claims review/completion."))
    log_text = "\n".join(line for record in log_records for line in as_list(record.get("tail")))
    if evidence and not has_reproducible_command("\n".join(evidence), log_text):
        findings.append(finding("warning", "evidence", "Evidence lacks an explicit reproducible verification command."))
    if verification.get("affected_tests") and not evidence:
        findings.append(finding("critical", "evidence", "Affected tests were identified but no test evidence was recorded."))
    if not log_records:
        findings.append(finding("info", "evidence", "No matching worker logs were found for this task."))
    return findings


def decision_advice(findings: list[dict[str, Any]], task: dict[str, Any]) -> str:
    severities = {item.get("severity") for item in findings}
    status = str(task.get("status") or "")
    if "critical" in severities:
        return "rework"
    if "warning" in severities:
        return "approve_with_risk" if status in {"review", "verified", "merged"} else "split_followup"
    if status in {"review", "verified", "merged"}:
        return "approve"
    return "observe"


def summarize_findings(findings: list[dict[str, Any]]) -> dict[str, int]:
    summary = {"critical": 0, "warning": 0, "info": 0}
    for item in findings:
        severity = str(item.get("severity") or "info")
        summary[severity] = summary.get(severity, 0) + 1
    return summary


def build_questions(findings: list[dict[str, Any]]) -> list[str]:
    questions: list[str] = []
    categories = {item.get("category") for item in findings}
    if "contract_boundary" in categories:
        questions.append("Do the declared inputs, outputs, and public interfaces fully describe the module boundary?")
    if "conditional_complexity" in categories:
        questions.append("Are new conditionals durable domain rules, or are they patch-specific branches that should be refactored?")
    if "test_integrity" in categories or "evidence" in categories:
        questions.append("Can a third party reproduce the claimed result from the recorded evidence?")
    return questions[:5]


def conditional_metrics(path: Path, text: str) -> dict[str, Any]:
    lines = max(1, len(text.splitlines()))
    if path.suffix == ".py":
        try:
            tree = ast.parse(text)
        except SyntaxError:
            count = len(re.findall(r"\bif\b|\belif\b|\belse\b", text))
            return {
                "count": count,
                "max_nesting": 0,
                "density_per_100_lines": round(count * 100 / lines, 2),
            }
        count = sum(isinstance(node, (ast.If, ast.IfExp, ast.Match)) for node in ast.walk(tree))
        return {
            "count": int(count),
            "max_nesting": max_if_nesting(tree),
            "density_per_100_lines": round(count * 100 / lines, 2),
        }

    count = len(re.findall(r"\bif\s*\(|\belse\b|\bswitch\s*\(|\bcase\b", text))
    return {
        "count": count,
        "max_nesting": 0,
        "density_per_100_lines": round(count * 100 / lines, 2),
    }


def max_if_nesting(tree: ast.AST) -> int:
    def visit(node: ast.AST, depth: int) -> int:
        next_depth = depth + 1 if isinstance(node, (ast.If, ast.IfExp, ast.Match)) else depth
        child_depths = [visit(child, next_depth) for child in ast.iter_child_nodes(node)]
        return max([next_depth, *child_depths])

    return visit(tree, 0)


def finding(severity: str, category: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"severity": severity, "category": category, "message": message}
    if details:
        payload["details"] = details
    return payload


def normalize_evidence(value: Any) -> list[str]:
    if value is None:
        return []
    raw_values = value if isinstance(value, list) else [value]
    out = []
    for item in raw_values:
        if isinstance(item, str):
            text = item.strip()
        else:
            text = repr(item)
        if text:
            out.append(text)
    return out


def actionable_failure_lines(log_text: str) -> list[str]:
    lines: list[str] = []
    for line in log_text.splitlines():
        if not FAILURE_RE.search(line):
            continue
        if any(pattern.search(line) for pattern in NON_ACTIONABLE_FAILURE_PATTERNS):
            continue
        if not (RUNTIME_FAILURE_RE.search(line) or MISSING_EXECUTABLE_RE.search(line) or MISSING_NPM_SCRIPT_RE.search(line)):
            continue
        if is_patch_or_diff_line(line):
            continue
        lines.append(line)
    return lines


def expected_failure_patterns(task: dict[str, Any]) -> list[str]:
    raw: list[Any] = []
    for key in ("expected_failures", "expected_failure_patterns"):
        raw.extend(as_list(task.get(key)))
    audit_policy = task.get("audit_policy")
    if isinstance(audit_policy, dict):
        raw.extend(as_list(audit_policy.get("expected_failures")))
        raw.extend(as_list(audit_policy.get("expected_failure_patterns")))
    patterns = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in patterns:
            patterns.append(text)
    return patterns


def split_expected_failure_lines(lines: list[str], patterns: list[str]) -> tuple[list[str], list[str]]:
    if not patterns:
        return [], lines
    compiled = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern, re.I))
        except re.error:
            compiled.append(re.compile(re.escape(pattern), re.I))
    expected = []
    unexpected = []
    for line in lines:
        if any(pattern.search(line) for pattern in compiled):
            expected.append(line)
        else:
            unexpected.append(line)
    return expected, unexpected


def split_inferred_baseline_failure_lines(
    task: dict[str, Any],
    evidence_text: str,
    lines: list[str],
) -> tuple[list[str], list[str]]:
    """Downgrade narrow missing-runtime failures for explicit baseline tasks.

    Baseline/dogfood tasks often record the current state of a target project.
    In that mode, missing local executables such as `tsc` or `jest` are useful
    evidence, not an automatic implementation failure.  Keep the inference
    deliberately narrow so real runtime exceptions still remain critical.
    """

    if not task_has_baseline_context(task, evidence_text):
        return [], lines
    expected: list[str] = []
    unexpected: list[str] = []
    for line in lines:
        if MISSING_EXECUTABLE_RE.search(line) or MISSING_NPM_SCRIPT_RE.search(line):
            expected.append(line)
        else:
            unexpected.append(line)
    return expected, unexpected


def task_has_baseline_context(task: dict[str, Any], evidence_text: str) -> bool:
    fields = [
        task.get("id"),
        task.get("title"),
        task.get("goal"),
        task.get("description"),
        task.get("acceptance"),
        task.get("risk"),
        task.get("input_contracts"),
        task.get("output_contracts"),
        evidence_text,
    ]
    joined = "\n".join(" ".join(as_list(item)) if isinstance(item, list) else str(item or "") for item in fields)
    return bool(BASELINE_CONTEXT_RE.search(joined) or TOOLING_LIMITATION_CONTEXT_RE.search(joined))


def ignored_failure_lines(log_text: str) -> list[str]:
    lines: list[str] = []
    for line in log_text.splitlines():
        if not FAILURE_RE.search(line):
            continue
        if any(pattern.search(line) for pattern in NON_ACTIONABLE_FAILURE_PATTERNS):
            lines.append(line)
    return lines


def has_reproducible_command(evidence_text: str, log_text: str = "") -> bool:
    """Return true when evidence or worker logs contain a concrete verification command.

    Worker logs include both the prompt packet and the final answer. To avoid treating
    task-card affected_tests as proof, log-only matches must include a pass/exit marker.
    """

    if TEST_COMMAND_RE.search(evidence_text):
        return True
    for line in log_text.splitlines():
        if TEST_COMMAND_RE.search(line) and COMMAND_RESULT_RE.search(line):
            return True
    return False


def is_patch_or_diff_line(line: str) -> bool:
    """Avoid treating code shown inside worker diffs as runtime failure logs."""

    stripped = line.strip()
    if not stripped:
        return False
    return bool(
        DIFF_METADATA_RE.search(stripped)
        or PATCH_CODE_LINE_RE.search(stripped)
        or SOURCE_CODE_LINE_RE.search(stripped)
    )


def acceptance_has_evidence(acceptance: str, evidence_text: str) -> bool:
    tokens = [token.lower() for token in re.findall(r"[A-Za-z0-9_./:-]{4,}", acceptance)]
    return any(token in evidence_text for token in tokens[:8])


def code_like_scope(paths: list[str]) -> bool:
    return any(Path(path).suffix in {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java"} for path in paths)


def scopes_overlap(left: str, right: str) -> bool:
    left = left.strip().strip("/")
    right = right.strip().strip("/")
    return left == right or left.startswith(f"{right}/") or right.startswith(f"{left}/")


def scope_boundary_severity(write_path: str, forbidden_path: str) -> str:
    """Classify a declared write/forbidden scope relationship.

    ``forbidden_scope`` is a negative constraint inside or outside the declared
    write boundary.  A broad write scope that contains a narrower forbidden
    sub-scope is common for large modules and should warn, not trap workers in
    impossible retries.  It is critical only when the declared write target is
    itself inside the forbidden scope or exactly equals it.
    """

    write_path = write_path.strip().strip("/")
    forbidden_path = forbidden_path.strip().strip("/")
    if not write_path or not forbidden_path:
        return ""
    if write_path == forbidden_path:
        return "critical"
    if scope_matches(write_path, forbidden_path) or write_path.startswith(f"{forbidden_path}/"):
        return "critical"
    if scope_matches(forbidden_path, write_path) or forbidden_path.startswith(f"{write_path}/"):
        return "warning"
    if scopes_overlap(write_path, forbidden_path):
        return "critical"
    return ""


def scope_matches(path: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(path.strip().strip("/"), pattern.strip().strip("/"))


def scope_boundary_message(severity: str) -> str:
    if severity == "critical":
        return "write_scope overlaps forbidden_scope."
    return "write_scope contains a forbidden sub-scope; enforce the exclusion during review."


def scope_owner(path: str) -> str:
    parts = path.strip("/").split("/")
    return parts[0] if parts and parts[0] else "root"


def safe_workspace_path(workspace: Path, rel_path: str) -> Path | None:
    candidate = (workspace / rel_path).resolve()
    try:
        candidate.relative_to(workspace)
    except ValueError:
        return None
    return candidate


def is_code_file(path: Path) -> bool:
    return path.suffix in {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".rb", ".php", ".cu", ".cuh", ".sh"}
