"""Lightweight workspace shadow index for OrchX agents.

The shadow index is a derived, rebuildable map of files and dependency edges.
It is intentionally JSON-first and dependency-free so supervisors and workers
can consume the same context with zero external dependencies.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import posixpath
import re
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable


SHADOW_VERSION = "0.1-orchx-shadow"

DEFAULT_SKIP_DIRS = {
    ".git",
    ".hg",
    ".mypy_cache",
    ".orchx_shadow",
    ".pytest_cache",
    ".ruff_cache",
    ".svn",
    ".tox",
    ".venv",
    ".vscode",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "site-packages",
    "state/shadow",
    "target",
    "venv",
}

CODE_EXTS = {
    ".astro",
    ".c",
    ".cc",
    ".cpp",
    ".cs",
    ".cts",
    ".cu",
    ".cuh",
    ".cxx",
    ".go",
    ".h",
    ".hh",
    ".hpp",
    ".hxx",
    ".java",
    ".js",
    ".jsx",
    ".kt",
    ".kts",
    ".mjs",
    ".mts",
    ".php",
    ".py",
    ".rb",
    ".rs",
    ".sh",
    ".svelte",
    ".swift",
    ".ts",
    ".tsx",
    ".vue",
}

INDEX_EXTS = CODE_EXTS | {
    ".css",
    ".env",
    ".html",
    ".json",
    ".md",
    ".scss",
    ".toml",
    ".yaml",
    ".yml",
}

TEST_PARTS = {"__tests__", "spec", "specs", "test", "tests"}
ALIAS_PREFIXES = ("@/", "~/", "src/")
PROJECT_PREFIXES = ("app/", "components/", "internal/", "lib/", "pages/", "pkg/", "src/", "tests/", "web/")

JS_IMPORT_PATTERNS = [
    re.compile(r"\bimport\s+(?:[^'\"]+?\s+from\s+)?[\"']([^\"']+)[\"']"),
    re.compile(r"\bexport\s+[^'\"]*?\s+from\s+[\"']([^\"']+)[\"']"),
    re.compile(r"\brequire\(\s*[\"']([^\"']+)[\"']\s*\)"),
    re.compile(r"\bimport\(\s*[\"']([^\"']+)[\"']\s*\)"),
]


def build_shadow_index(
    workspace: Path,
    *,
    skip_dirs: Iterable[str] | None = None,
    max_file_bytes: int = 120_000,
    max_files: int = 50_000,
) -> dict[str, Any]:
    """Build a JSON-serializable dependency index for a workspace."""

    workspace = workspace.expanduser().resolve()
    if not workspace.exists():
        raise RuntimeError(f"workspace does not exist: {workspace}")
    if not workspace.is_dir():
        raise RuntimeError(f"workspace is not a directory: {workspace}")

    skip = normalize_skip_dirs(skip_dirs)
    files = scan_index_files(workspace, skip, max_files=max_files)
    file_set = {item["path"] for item in files}
    code_files = [item for item in files if Path(item["path"]).suffix.lower() in CODE_EXTS]

    imports: dict[str, list[str]] = {}
    for item in code_files:
        rel_path = item["path"]
        text = read_text_prefix(workspace / rel_path, max_file_bytes)
        sources = extract_import_sources(text, rel_path)
        resolved = []
        for source in sources:
            target = resolve_import_path(source, rel_path, file_set)
            if target and target not in resolved:
                resolved.append(target)
        imports[rel_path] = resolved

    imported_by = reverse_graph(imports, file_set)
    affected_tests = build_affected_tests(file_set, imports, imported_by)
    nodes = build_nodes(files, imports, imported_by)
    edges = [
        {"from": source, "to": target, "type": "import"}
        for source, targets in sorted(imports.items())
        for target in targets
    ]

    revision = compute_revision(workspace, files)
    return {
        "version": SHADOW_VERSION,
        "workspace": str(workspace),
        "generated_at": now_iso(),
        "revision": revision,
        "skip_dirs": sorted(skip),
        "counts": {
            "files": len(files),
            "code_files": len(code_files),
            "edges": len(edges),
            "tests": sum(1 for item in files if is_test_path(item["path"])),
        },
        "nodes": nodes,
        "edges": edges,
        "imports": {key: sorted(value) for key, value in sorted(imports.items())},
        "imported_by": {key: sorted(value) for key, value in sorted(imported_by.items())},
        "affected_tests": affected_tests,
        "risk": {
            node["path"]: {
                "fan_in": node["fan_in"],
                "fan_out": node["fan_out"],
                "risk_score": node["risk_score"],
                "high_coupling": node["high_coupling"],
            }
            for node in nodes
        },
    }


def write_shadow_index(index: dict[str, Any], output_path: Path) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(index, ensure_ascii=False, indent=2)
    tmp_path = output_path.with_name(f".{output_path.name}.tmp")
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(output_path)


def load_shadow_index(index_path: Path) -> dict[str, Any]:
    if not index_path.exists():
        raise RuntimeError(f"shadow index does not exist: {index_path}")
    try:
        payload = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"shadow index is invalid JSON: {index_path}") from exc
    if not isinstance(payload, dict) or payload.get("version") != SHADOW_VERSION:
        raise RuntimeError(f"unsupported shadow index format: {index_path}")
    return payload


def query_file(index: dict[str, Any], path: str) -> dict[str, Any]:
    rel_path = normalize_input_path(index, path)
    node = node_map(index).get(rel_path)
    imports = list(index.get("imports", {}).get(rel_path, []))
    imported_by = list(index.get("imported_by", {}).get(rel_path, []))
    neighbors = sorted(set(imports + imported_by))
    return {
        "path": rel_path,
        "found": node is not None,
        "shadow_revision": index.get("revision", ""),
        "node": node,
        "imports": imports,
        "imported_by": imported_by,
        "neighbors": neighbors,
        "affected_tests": list(index.get("affected_tests", {}).get(rel_path, [])),
        "risk": index.get("risk", {}).get(rel_path, {}),
    }


def impact_for_paths(index: dict[str, Any], paths: Iterable[str], *, depth: int = 1) -> dict[str, Any]:
    normalized = [normalize_input_path(index, path) for path in paths]
    changed = sorted({path for path in normalized if path})
    imports = index.get("imports", {})
    imported_by = index.get("imported_by", {})
    max_depth = max(0, int(depth))
    seen = set(changed)
    queue: deque[tuple[str, int]] = deque((path, 0) for path in changed)

    while queue:
        current, level = queue.popleft()
        if level >= max_depth:
            continue
        for neighbor in list(imports.get(current, [])) + list(imported_by.get(current, [])):
            if neighbor in seen:
                continue
            seen.add(neighbor)
            queue.append((neighbor, level + 1))

    impact_set = sorted(seen.difference(changed))
    affected_tests = affected_tests_for(index, changed + impact_set)
    return {
        "shadow_revision": index.get("revision", ""),
        "changed": changed,
        "depth": max_depth,
        "impact_set": impact_set,
        "affected_tests": affected_tests,
        "dependency_context": [query_file(index, path) for path in changed],
    }


def context_for_task(index: dict[str, Any], task: dict[str, Any], *, role: str = "executor") -> dict[str, Any]:
    """Build a role-oriented dependency context for an OrchX task card."""

    write_scope = normalize_many(index, task.get("write_scope", []))
    read_scope = normalize_many(index, task.get("read_scope", []))
    impact = impact_for_paths(index, write_scope, depth=1) if write_scope else {
        "shadow_revision": index.get("revision", ""),
        "changed": [],
        "depth": 1,
        "impact_set": [],
        "affected_tests": [],
        "dependency_context": [],
    }
    dependency_paths = sorted(set(read_scope + impact["impact_set"] + impact["affected_tests"]))

    payload = {
        "task_id": task.get("id", ""),
        "role": role,
        "shadow_revision": index.get("revision", ""),
        "write_scope": write_scope,
        "read_scope": dependency_paths,
        "dependency_context": impact["dependency_context"],
        "impact_set": impact["impact_set"],
        "affected_tests": impact["affected_tests"],
        "forbidden_edges": [],
        "notes": role_notes(role),
    }
    if role == "architect":
        payload["high_risk_files"] = high_risk_files(index, limit=20)
    if role == "verifier":
        payload["verify_focus"] = verifier_focus(index, write_scope, impact["impact_set"])
    return payload


def normalize_skip_dirs(skip_dirs: Iterable[str] | None) -> set[str]:
    values = set(DEFAULT_SKIP_DIRS)
    for item in skip_dirs or []:
        raw = str(item).strip().strip("/")
        if raw:
            values.add(raw)
    return values


def scan_index_files(workspace: Path, skip_dirs: set[str], *, max_files: int) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for current_root, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [
            name for name in dirnames
            if name not in skip_dirs and not path_has_skip_part(Path(current_root, name), workspace, skip_dirs)
        ]
        for filename in sorted(filenames):
            path = Path(current_root, filename)
            rel_path = rel_posix(path, workspace)
            if path_has_skip_part(path, workspace, skip_dirs):
                continue
            if path.suffix.lower() not in INDEX_EXTS:
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            files.append(
                {
                    "path": rel_path,
                    "size": stat.st_size,
                    "mtime_ns": stat.st_mtime_ns,
                    "extension": path.suffix.lower(),
                }
            )
            if len(files) >= max_files:
                return sorted(files, key=lambda item: item["path"])
    return sorted(files, key=lambda item: item["path"])


def path_has_skip_part(path: Path, workspace: Path, skip_dirs: set[str]) -> bool:
    try:
        rel = path.resolve().relative_to(workspace)
    except ValueError:
        rel = path
    rel_posix = rel.as_posix()
    for item in skip_dirs:
        if "/" in item and (rel_posix == item or rel_posix.startswith(f"{item}/")):
            return True
    return any(part in skip_dirs for part in rel.parts)


def read_text_prefix(path: Path, max_bytes: int) -> str:
    try:
        with path.open("rb") as handle:
            data = handle.read(max(0, max_bytes))
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace")


def extract_import_sources(text: str, rel_path: str) -> list[str]:
    suffix = Path(rel_path).suffix.lower()
    if suffix == ".py":
        return extract_python_imports(text)
    if suffix in {".js", ".jsx", ".mjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte", ".astro"}:
        return extract_js_imports(text)
    if suffix in {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".cu", ".cuh"}:
        return extract_c_like_imports(text)
    return []


def extract_python_imports(text: str) -> list[str]:
    sources: list[str] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return sources
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            sources.extend(alias.name for alias in node.names if alias.name)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                sources.append("." * node.level + module)
            elif module:
                sources.append(module)
    return unique(sources)


def extract_js_imports(text: str) -> list[str]:
    sources: list[str] = []
    for pattern in JS_IMPORT_PATTERNS:
        sources.extend(match.group(1) for match in pattern.finditer(text))
    return unique(sources)


def extract_c_like_imports(text: str) -> list[str]:
    sources = []
    for match in re.finditer(r"^\s*#\s*include\s+[<\"]([^>\"]+)[>\"]", text, flags=re.MULTILINE):
        sources.append(match.group(1))
    return unique(sources)


def resolve_import_path(source: str, from_file: str, file_set: set[str]) -> str | None:
    for base in candidate_bases(source, from_file):
        resolved = resolve_base_to_file(base, file_set)
        if resolved and resolved != normalize_rel_path(from_file):
            return resolved
    return None


def candidate_bases(source: str, from_file: str) -> list[str]:
    clean = strip_source(source)
    if not clean or is_url_like(clean):
        return []

    candidates: list[str] = []
    if clean.startswith("."):
        if Path(from_file).suffix.lower() == ".py" and not clean.startswith(("./", "../")):
            dots = len(clean) - len(clean.lstrip("."))
            module_tail = clean[dots:].replace(".", "/")
            base_dir = posixpath.dirname(normalize_rel_path(from_file))
            for _ in range(max(1, dots) - 1):
                base_dir = posixpath.dirname(base_dir)
            candidates.append(normalize_rel_path(posixpath.join(base_dir, module_tail)))
        else:
            from_dir = posixpath.dirname(normalize_rel_path(from_file))
            candidates.append(normalize_rel_path(posixpath.normpath(posixpath.join(from_dir, clean))))
        return unique(candidates)

    if clean.startswith(ALIAS_PREFIXES):
        candidates.append(normalize_rel_path("src/" + clean[2:] if clean.startswith(("@/", "~/")) else clean))

    if clean.startswith(PROJECT_PREFIXES):
        candidates.append(normalize_rel_path(clean))

    if "/" not in clean and "." in clean:
        candidates.append(normalize_rel_path(clean.replace(".", "/")))
        candidates.append(normalize_rel_path(clean))

    if "/" in clean:
        candidates.append(normalize_rel_path(clean))
    elif clean.isidentifier():
        candidates.append(normalize_rel_path(clean))

    return unique(candidates)


def resolve_base_to_file(base: str, file_set: set[str]) -> str | None:
    candidate = normalize_rel_path(base)
    if not candidate:
        return None
    if candidate in file_set:
        return candidate

    suffix = Path(candidate).suffix.lower()
    if suffix:
        return candidate if candidate in file_set else None

    for ext in CODE_EXTS:
        with_ext = candidate + ext
        if with_ext in file_set:
            return with_ext

    for ext in CODE_EXTS:
        index_candidate = posixpath.join(candidate, "index" + ext)
        if index_candidate in file_set:
            return index_candidate

    init_py = posixpath.join(candidate, "__init__.py")
    if init_py in file_set:
        return init_py
    mod_rs = posixpath.join(candidate, "mod.rs")
    if mod_rs in file_set:
        return mod_rs
    return None


def strip_source(source: str) -> str:
    return str(source or "").strip().strip("\"'`").split("?", 1)[0].split("#", 1)[0].strip()


def is_url_like(source: str) -> bool:
    lowered = source.lower()
    return lowered.startswith(("data:", "http://", "https://", "//"))


def reverse_graph(imports: dict[str, list[str]], file_set: set[str]) -> dict[str, list[str]]:
    reverse = {path: [] for path in file_set}
    for source, targets in imports.items():
        for target in targets:
            reverse.setdefault(target, []).append(source)
    return {key: sorted(unique(value)) for key, value in reverse.items() if value}


def build_affected_tests(
    file_set: set[str],
    imports: dict[str, list[str]],
    imported_by: dict[str, list[str]],
) -> dict[str, list[str]]:
    tests = sorted(path for path in file_set if is_test_path(path))
    by_stem: dict[str, list[str]] = {}
    for test in tests:
        for token in test_name_tokens(test):
            by_stem.setdefault(token, []).append(test)

    affected: dict[str, list[str]] = {}
    for path in sorted(file_set):
        if is_test_path(path):
            affected[path] = [path]
            continue
        direct = [src for src in imported_by.get(path, []) if is_test_path(src)]
        stem_matches = by_stem.get(Path(path).stem, [])
        transitive = []
        for dependent in imported_by.get(path, []):
            transitive.extend(src for src in imported_by.get(dependent, []) if is_test_path(src))
        value = sorted(set(direct + stem_matches + transitive))
        if value:
            affected[path] = value

    for source, targets in imports.items():
        if is_test_path(source):
            for target in targets:
                affected.setdefault(target, [])
                if source not in affected[target]:
                    affected[target].append(source)

    return {key: sorted(value) for key, value in sorted(affected.items()) if value}


def build_nodes(
    files: list[dict[str, Any]],
    imports: dict[str, list[str]],
    imported_by: dict[str, list[str]],
) -> list[dict[str, Any]]:
    max_fan_in = max((len(value) for value in imported_by.values()), default=0)
    max_fan_out = max((len(value) for value in imports.values()), default=0)
    nodes: list[dict[str, Any]] = []
    for item in files:
        path = item["path"]
        fan_in = len(imported_by.get(path, []))
        fan_out = len(imports.get(path, []))
        risk_score = normalized_risk(fan_in, fan_out, max_fan_in, max_fan_out)
        nodes.append(
            {
                "path": path,
                "kind": file_kind(path),
                "layer": infer_layer(path),
                "owner": infer_owner(path),
                "module": module_name(path),
                "extension": item["extension"],
                "size": item["size"],
                "mtime_ns": item["mtime_ns"],
                "fan_in": fan_in,
                "fan_out": fan_out,
                "risk_score": risk_score,
                "high_coupling": fan_in >= 5 or risk_score >= 0.65,
            }
        )
    return nodes


def normalized_risk(fan_in: int, fan_out: int, max_fan_in: int, max_fan_out: int) -> float:
    in_score = fan_in / max(1, max_fan_in)
    out_score = fan_out / max(1, max_fan_out)
    return round(min(1.0, 0.65 * in_score + 0.35 * out_score), 4)


def affected_tests_for(index: dict[str, Any], paths: Iterable[str]) -> list[str]:
    affected = index.get("affected_tests", {})
    tests: set[str] = set()
    for path in paths:
        tests.update(affected.get(path, []))
        if is_test_path(path):
            tests.add(path)
    return sorted(tests)


def node_map(index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {node.get("path", ""): node for node in index.get("nodes", []) if isinstance(node, dict)}


def high_risk_files(index: dict[str, Any], *, limit: int) -> list[dict[str, Any]]:
    nodes = [node for node in index.get("nodes", []) if isinstance(node, dict)]
    nodes.sort(key=lambda item: (float(item.get("risk_score", 0.0)), int(item.get("fan_in", 0))), reverse=True)
    return nodes[:limit]


def verifier_focus(index: dict[str, Any], write_scope: list[str], impact_set: list[str]) -> list[dict[str, Any]]:
    risk = index.get("risk", {})
    focus = []
    for path in sorted(set(write_scope + impact_set)):
        item = risk.get(path, {})
        focus.append(
            {
                "path": path,
                "fan_in": item.get("fan_in", 0),
                "fan_out": item.get("fan_out", 0),
                "risk_score": item.get("risk_score", 0.0),
                "affected_tests": index.get("affected_tests", {}).get(path, []),
            }
        )
    return focus


def normalize_many(index: dict[str, Any], values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        raw_values = [values]
    else:
        raw_values = list(values) if isinstance(values, Iterable) else []
    return sorted({normalize_input_path(index, str(value)) for value in raw_values if str(value).strip()})


def normalize_input_path(index: dict[str, Any], path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    workspace = Path(str(index.get("workspace") or ".")).expanduser().resolve()
    candidate = Path(raw).expanduser()
    if candidate.is_absolute():
        try:
            return rel_posix(candidate.resolve(), workspace)
        except ValueError:
            return normalize_rel_path(raw)
    return normalize_rel_path(raw)


def normalize_rel_path(path: str) -> str:
    normalized = str(path).replace("\\", "/").strip()
    normalized = posixpath.normpath(normalized)
    return "" if normalized == "." else normalized.lstrip("/")


def rel_posix(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root).as_posix()


def is_test_path(path: str) -> bool:
    parts = set(normalize_rel_path(path).split("/"))
    name = Path(path).name.lower()
    return (
        bool(parts.intersection(TEST_PARTS))
        or name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
    )


def test_name_tokens(path: str) -> set[str]:
    stem = Path(path).stem
    tokens = {stem}
    for prefix in ("test_",):
        if stem.startswith(prefix):
            tokens.add(stem[len(prefix):])
    for suffix in ("_test", ".test", ".spec"):
        if stem.endswith(suffix):
            tokens.add(stem[: -len(suffix)])
    return {token for token in tokens if token}


def file_kind(path: str) -> str:
    if is_test_path(path):
        return "test"
    suffix = Path(path).suffix.lower()
    if suffix in CODE_EXTS:
        return "code"
    if suffix in {".json", ".toml", ".yaml", ".yml", ".env"}:
        return "config"
    if suffix in {".md", ".html"}:
        return "doc"
    return "asset"


def infer_layer(path: str) -> str:
    parts = normalize_rel_path(path).split("/")
    if not parts:
        return "root"
    if any(part in TEST_PARTS for part in parts):
        return "tests"
    for layer in ("api", "app", "cli", "components", "core", "lib", "models", "scripts", "services", "src", "web"):
        if layer in parts:
            return layer
    return parts[0] if len(parts) > 1 else "root"


def infer_owner(path: str) -> str:
    parts = normalize_rel_path(path).split("/")
    return parts[0] if len(parts) > 1 else "root"


def module_name(path: str) -> str:
    rel = normalize_rel_path(path)
    suffix = Path(rel).suffix
    without_suffix = rel[: -len(suffix)] if suffix else rel
    return without_suffix.replace("/", ".")


def compute_revision(workspace: Path, files: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    digest.update(str(workspace).encode("utf-8"))
    for item in files:
        digest.update(item["path"].encode("utf-8"))
        digest.update(str(item["size"]).encode("ascii"))
        digest.update(str(item["mtime_ns"]).encode("ascii"))
    return digest.hexdigest()[:16]


def role_notes(role: str) -> list[str]:
    notes = {
        "architect": [
            "Use the shadow index to split work by dependency boundaries and avoid overlapping high-coupling files.",
            "Treat shadow data as derived context; source files and tests remain authoritative.",
        ],
        "executor": [
            "Stay inside write_scope unless the supervisor expands it.",
            "Read dependency_context before editing and include affected_tests in evidence when relevant.",
        ],
        "verifier": [
            "Check write_scope, impact_set, affected_tests, and high fan-in files for missed regressions.",
            "Verify evidence with commands, not task prose.",
        ],
        "supervisor": [
            "Use impact_set and evidence to decide whether to wait, intervene, split, or escalate.",
            "Do not override worker judgment solely because the shadow index is incomplete.",
        ],
        "auditor": [
            "Stay read-only and review the result from a third-party perspective.",
            "Focus on macro intent, contract boundaries, test integrity, cohesion, coupling, and conditional complexity.",
        ],
        "click_verifier": [
            "Stay read-only except for disposable test-account data created through product flows.",
            "Verify the changed surface through real browser clicks and capture console, network, and screenshot evidence.",
        ],
    }
    return notes.get(role, notes["executor"])


def unique(values: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        item = str(value or "").strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def now_iso() -> str:
    return datetime.now(UTC).isoformat()
