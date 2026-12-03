"""Project-neutral secret and PII redaction primitives."""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any


_DEFAULT_PII_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("email", r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "<email>"),
    ("phone_cn", r"\b1[3-9]\d{9}\b", "<phone>"),
    ("phone_intl", r"\+\d{1,3}[\s\-]?\d{2,4}[\s\-]?\d{4,12}", "<phone>"),
    (
        "ipv4",
        r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|[01]?\d?\d)\b",
        "<ip>",
    ),
    ("openai_api_key", r"\bsk-[A-Za-z0-9]{20,}\b", "<api-key>"),
    ("anthropic_api_key", r"\bsk-ant-[A-Za-z0-9_-]{20,}\b", "<api-key>"),
    ("github_token", r"\bgh[opsu]_[A-Za-z0-9]{30,}\b", "<github-token>"),
    ("bearer", r"Bearer\s+[A-Za-z0-9\-_\.=]{20,}", "Bearer <token>"),
)
_COMPILED_PATTERNS = [
    (label, re.compile(pattern), replacement)
    for label, pattern, replacement in _DEFAULT_PII_PATTERNS
]


def mask_pii(text: str) -> str:
    if not text:
        return text
    out = text
    for _label, pattern, replacement in _COMPILED_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def sensitive_patterns_from_env(value: str | None = None) -> tuple[str, ...]:
    raw = value if value is not None else os.environ.get("ORCHX_TRACE_REDACT_PATTERNS", "")
    text = str(raw or "").strip()
    if not text:
        return ()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = [line.strip() for line in text.splitlines() if line.strip()]
    if not isinstance(parsed, list):
        return ()
    return tuple(str(item) for item in parsed if str(item).strip())


def mask_sensitive(text: str, patterns: tuple[str, ...]) -> str:
    out = mask_pii(text)
    for pattern in patterns:
        try:
            out = re.sub(pattern, "<sensitive>", out, flags=re.IGNORECASE | re.MULTILINE)
        except re.error:
            continue
    return out


def normalize_sensitive_patterns(value: Any) -> tuple[str, ...]:
    if isinstance(value, (list, tuple)):
        return tuple(str(item) for item in value if str(item).strip())
    return sensitive_patterns_from_env(str(value or ""))


def mask_sensitive_value(value: Any, patterns: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return mask_sensitive(value, patterns)
    if isinstance(value, list):
        return [mask_sensitive_value(item, patterns) for item in value]
    if isinstance(value, tuple):
        return tuple(mask_sensitive_value(item, patterns) for item in value)
    if isinstance(value, dict):
        return {
            key: mask_sensitive_value(item, patterns)
            for key, item in value.items()
        }
    return value


def main() -> int:
    """Filter stdin for shell launchers without persisting the raw payload."""

    sys.stdout.write(mask_sensitive(sys.stdin.read(), sensitive_patterns_from_env()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
