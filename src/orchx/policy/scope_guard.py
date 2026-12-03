"""Scope and artifact classification used by guarded sync-back."""

from __future__ import annotations

from typing import Any


STRICT_ARTIFACT_PREFIXES = (
    "state/evidence/",
    "state/logs/",
    "state/runs/",
    "state/events",
    "state/interventions/",
    "state/agent-requests/",
    "state/provider-homes/",
    "state/workspaces/",
    "policies/owner.yaml",
    "policies/module-deps.yaml",
    "owner.yaml",
    "module-deps.yaml",
)

STRICT_ARTIFACT_CONTAINS = (
    "/evidence/",
    "/artifacts/",
    "/playwright-report/",
    "/test-results/",
)

STRICT_ARTIFACT_SUFFIXES = (
    ".trace",
    ".har",
)

STRICT_TEST_PREFIXES = (
    "tests/",
    "test/",
    "spec/",
    "e2e/",
    "playwright/",
)

GATE_PATH_TOKENS = (
    "pytest.ini",
    "pyproject.toml",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "tox.ini",
    ".github/workflows/",
)


def normalize_rel_path(path: Any) -> str:
    text = str(path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = text.lstrip("/")
    while "//" in text:
        text = text.replace("//", "/")
    return text


def classify_path(path: Any) -> str:
    """Return a broad, project-neutral artifact class for a relative path."""

    rel = normalize_rel_path(path)
    lower = rel.lower()
    if not rel:
        return "unknown"
    if lower.startswith(STRICT_ARTIFACT_PREFIXES) or any(token in lower for token in STRICT_ARTIFACT_CONTAINS):
        return "evidence"
    if lower.endswith(STRICT_ARTIFACT_SUFFIXES):
        return "evidence"
    test_suffixes = (
        ".test.py",
        ".spec.py",
        ".test.js",
        ".spec.js",
        ".test.mjs",
        ".spec.mjs",
        ".test.cjs",
        ".spec.cjs",
        ".test.ts",
        ".spec.ts",
        ".test.tsx",
        ".spec.tsx",
        ".test.jsx",
        ".spec.jsx",
    )
    if lower.startswith(STRICT_TEST_PREFIXES) or "/tests/" in lower or lower.endswith(test_suffixes):
        return "test"
    if any(token in lower for token in GATE_PATH_TOKENS):
        return "gate"
    if lower.startswith(("docs/", "documentation/")) or lower.endswith((".md", ".rst")):
        return "docs"
    if lower.startswith(("config/", "configs/")) or lower.endswith((".toml", ".yaml", ".yml", ".json")):
        return "config"
    return "source"


def is_strict_artifact_path(path: Any) -> bool:
    return classify_path(path) in {"evidence", "test", "gate"} or normalize_rel_path(path) in {
        "policies/owner.yaml",
        "policies/module-deps.yaml",
        "owner.yaml",
        "module-deps.yaml",
    }


def split_strict_artifact_violations(violations: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    strict: list[dict[str, Any]] = []
    ordinary: list[dict[str, Any]] = []
    for item in violations:
        rel = normalize_rel_path(item.get("path") if isinstance(item, dict) else "")
        enriched = dict(item)
        enriched["artifact_class"] = classify_path(rel)
        if is_strict_artifact_path(rel):
            strict.append(enriched)
        else:
            ordinary.append(enriched)
    return strict, ordinary


def strict_artifact_delete_changes(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    blocked: list[dict[str, Any]] = []
    for item in changes:
        if not isinstance(item, dict):
            continue
        if str(item.get("action") or "") != "delete":
            continue
        rel = normalize_rel_path(item.get("path"))
        if is_strict_artifact_path(rel):
            blocked.append({**item, "artifact_class": classify_path(rel)})
    return blocked
