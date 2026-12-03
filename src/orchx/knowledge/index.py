"""Lightweight knowledge indexing for OrchX supervisor context.

The index is intentionally simple and dependency-free. It borrows the useful
part of AIlice's searchable memory idea without introducing a vector database
or letting advisory context mutate orchestration state.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterable

from orchx.shared.common import config_get, resolve_path


KNOWLEDGE_VERSION = "0.1-orchx-knowledge-index"
DEFAULT_SOURCE_GLOBS = (
    "README.md",
    "AGENTS.md",
    "profiles/*/context.md",
    "profiles/*/missions/*.md",
    "missions/*.md",
    "templates/**/*.yaml",
    "templates/**/*.md",
)
TOKEN_RE = re.compile(r"[A-Za-z0-9_\-/.:]+|[\u4e00-\u9fff]{1,4}")
MAX_TEXT_BYTES = 240_000


def build_knowledge_index(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Build a compact searchable index from OrchX control-plane knowledge."""

    sources = configured_sources(config)
    documents: list[dict[str, Any]] = []
    seen: set[Path] = set()
    for pattern in sources:
        for path in sorted(root.glob(pattern)):
            resolved = path.resolve()
            if resolved in seen or not resolved.is_file():
                continue
            seen.add(resolved)
            doc = document_from_path(root, resolved)
            if doc:
                documents.append(doc)

    tasks_path = resolve_path(root, config_get(config, "orchx.state_dir", "state")) / "tasks.json"
    task_docs = documents_from_tasks(root, tasks_path)
    documents.extend(task_docs)

    return {
        "version": KNOWLEDGE_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "root": str(root),
        "source_globs": sources,
        "document_count": len(documents),
        "documents": documents,
    }


def write_knowledge_index(index: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")


def load_knowledge_index(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise RuntimeError(f"knowledge index does not exist: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"knowledge index is invalid JSON: {path}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError(f"knowledge index must contain a JSON object: {path}")
    return payload


def search_knowledge(index: dict[str, Any], query: str, *, limit: int = 8) -> dict[str, Any]:
    """Return best matching documents for a supervisor/architect query."""

    query_tokens = tokenize(query)
    if not query_tokens:
        return {"query": query, "matches": [], "reason": "empty_query"}

    documents = [doc for doc in index.get("documents", []) if isinstance(doc, dict)]
    doc_count = max(len(documents), 1)
    df = document_frequency(documents)
    scored: list[dict[str, Any]] = []
    for doc in documents:
        token_counts = Counter(str(token) for token in doc.get("tokens", []))
        if not token_counts:
            continue
        score = 0.0
        matched: list[str] = []
        for token in query_tokens:
            count = token_counts.get(token, 0)
            if not count:
                continue
            matched.append(token)
            score += (1.0 + math.log(count)) * math.log((doc_count + 1) / (1 + df.get(token, 0)) + 1.0)
        if score <= 0:
            continue
        scored.append(
            {
                "path": doc.get("path", ""),
                "kind": doc.get("kind", ""),
                "title": doc.get("title", ""),
                "score": round(score, 4),
                "matched_terms": sorted(set(matched)),
                "preview": doc.get("preview", ""),
            }
        )

    scored.sort(key=lambda item: (float(item.get("score") or 0), item.get("path", "")), reverse=True)
    return {
        "query": query,
        "index_revision": index.get("generated_at", ""),
        "document_count": index.get("document_count", len(documents)),
        "matches": scored[: max(1, int(limit))],
    }


def default_index_path(root: Path, config: dict[str, Any]) -> Path:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    return state_dir / "knowledge" / "index.json"


def configured_sources(config: dict[str, Any]) -> list[str]:
    value = config_get(config, "knowledge.sources", None)
    if isinstance(value, list) and value:
        return [str(item) for item in value if str(item or "").strip()]
    return list(DEFAULT_SOURCE_GLOBS)


def document_from_path(root: Path, path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > MAX_TEXT_BYTES:
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    relative = path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)
    title = first_heading(text) or path.name
    tokens = tokenize(f"{relative}\n{title}\n{text}")
    return {
        "path": relative,
        "kind": kind_for_path(relative),
        "title": title,
        "preview": compact_preview(text),
        "tokens": tokens,
    }


def documents_from_tasks(root: Path, path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    raw_tasks = payload.get("tasks") if isinstance(payload, dict) else None
    if not isinstance(raw_tasks, dict):
        return []

    documents = []
    for task_id, task in raw_tasks.items():
        if not isinstance(task, dict):
            continue
        text = "\n".join(
            [
                str(task_id),
                str(task.get("title") or ""),
                str(task.get("goal") or ""),
                " ".join(str(item) for item in task.get("acceptance", []) if item),
                " ".join(str(item) for item in task.get("write_scope", []) if item),
                " ".join(str(item) for item in task.get("affected_tests", []) if item),
            ]
        )
        documents.append(
            {
                "path": f"state/tasks.json#{task_id}",
                "kind": "task",
                "title": str(task.get("title") or task_id),
                "preview": compact_preview(text),
                "tokens": tokenize(text),
            }
        )
    return documents


def document_frequency(documents: Iterable[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for doc in documents:
        for token in set(str(item) for item in doc.get("tokens", [])):
            counts[token] = counts.get(token, 0) + 1
    return counts


def tokenize(text: str) -> list[str]:
    tokens = []
    for match in TOKEN_RE.finditer(text.lower()):
        value = match.group(0).strip("_-/.:")
        if len(value) >= 2:
            tokens.append(value)
    return tokens


def first_heading(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip()
    return ""


def compact_preview(text: str, *, limit: int = 320) -> str:
    normalized = " ".join(line.strip() for line in text.splitlines() if line.strip())
    return normalized[:limit]


def kind_for_path(path: str) -> str:
    if path.startswith("profiles/"):
        return "profile"
    if "/missions/" in path or path.startswith("missions/"):
        return "mission"
    if path.startswith("templates/"):
        return "template"
    if path.endswith("AGENTS.md"):
        return "agent_instructions"
    if path.endswith("README.md"):
        return "readme"
    return "document"
