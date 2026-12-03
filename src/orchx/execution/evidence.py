"""Worker log evidence extraction helpers."""

from __future__ import annotations

import re
from pathlib import Path


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
LOG_COMMAND_RE = re.compile(
    r"\b("
    r"pytest|mypy|ruff|"
    r"npm\s+(?:test|run\s+[\w:-]+)|"
    r"pnpm\s+(?:test|run\s+[\w:-]+)|"
    r"yarn\s+(?:test|[\w:-]+)|"
    r"go\s+test|cargo\s+test|"
    r"python3?\s+-m\s+(?:py_compile|orchx\.cli)|"
    r"orchx\s+audit|"
    r"npx\s+tsc|tsc\s+--noEmit|"
    r"git\s+diff\s+--check|"
    r"bash\s+-n"
    r")\b",
    re.I,
)
LOG_SUCCESS_RE = re.compile(
    r"\b("
    r"exit\s*[=:]?\s*0|"
    r"0\s+violations?|"
    r"\d+\s+passed|"
    r"pass(?:ed)?|"
    r"success(?:ful(?:ly)?)?|"
    r"succeeded|"
    r"built\s+successfully|"
    r"no\s+output"
    r")\b",
    re.I,
)
NOISE_RE = re.compile(
    r"^\s*(?:diff --git|index\s+[0-9a-f]+\b|@@\s|(?:---|\+\+\+)\s|[+-]\s)",
    re.I,
)


def extract_log_verification_evidence(
    log_text: str,
    *,
    max_items: int = 8,
    max_line_chars: int = 500,
) -> list[str]:
    """Extract reproducible verification evidence lines from worker logs.

    This is intentionally heuristic and conservative. It only captures lines that
    include a known verification command and an explicit success marker, or a
    command line followed shortly by a success marker.
    """

    log_text = extract_worker_output_segment(log_text)
    evidence: list[str] = []
    seen: set[str] = set()
    pending_command = ""

    for raw_line in log_text.splitlines():
        line = clean_log_line(raw_line, max_chars=max_line_chars)
        if not line or NOISE_RE.search(line):
            continue

        has_command = bool(LOG_COMMAND_RE.search(line))
        has_success = bool(LOG_SUCCESS_RE.search(line))

        if has_command and has_success:
            add_evidence_line(evidence, seen, line, max_items=max_items)
            pending_command = ""
        elif has_command:
            pending_command = line
        elif pending_command and has_success:
            add_evidence_line(evidence, seen, f"{pending_command} -> {line}", max_items=max_items)
            pending_command = ""

        if len(evidence) >= max_items:
            break

    return evidence


def extract_worker_output_segment(log_text: str) -> str:
    """Return the worker-authored portion of a Codex log when it can be found.

    Worker logs include the full prompt packet before Codex starts acting. That
    packet can contain dependency evidence from older tasks, so evidence mining
    must not treat the whole log as current-attempt output.
    """

    lines = log_text.splitlines()
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].strip() == "tokens used":
            return "\n".join(lines[index + 2 :])
    return log_text


def evidence_from_log_file(
    path: Path,
    *,
    max_lines: int = 600,
    max_items: int = 8,
) -> list[str]:
    """Read a worker log tail and extract verification evidence."""

    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        raise RuntimeError(f"cannot read evidence log {path}: {exc}") from exc
    return extract_log_verification_evidence("\n".join(lines[-max_lines:]), max_items=max_items)


def clean_log_line(line: str, *, max_chars: int) -> str:
    text = ANSI_RE.sub("", line).strip()
    text = re.sub(r"^\s*[-*]\s+", "", text)
    text = text.strip("` ")
    text = text.replace("`", "")
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_chars:
        text = f"{text[:max_chars].rstrip()}..."
    return text


def add_evidence_line(
    evidence: list[str],
    seen: set[str],
    line: str,
    *,
    max_items: int,
) -> None:
    item = f"Log verification: {line}"
    key = item.lower()
    if key in seen:
        return
    seen.add(key)
    evidence.append(item)
