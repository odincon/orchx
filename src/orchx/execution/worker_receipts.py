"""Structured worker receipts parsed from public worker output."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

from orchx.execution.run_capsule import current_attempt, run_root, write_json
from orchx.planning.task_cards import find_task_payload
from orchx.shared.common import repo_root, safe_name


BUGFIX_MARKER = "ORCHX_BUGFIX_RECEIPT"
BUGFIX_REQUIRED_FIELDS = ("reproduction", "root_cause", "invariant", "changed_paths", "tests")


def _json_object_after_marker(text: str, marker_index: int) -> str:
    start = text.find("{", marker_index)
    if start < 0:
        return ""
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return ""


def parse_bugfix_receipt_text(text: str) -> dict[str, Any]:
    """Return the last public ``ORCHX_BUGFIX_RECEIPT`` JSON object in text.

    The marker may be emitted inside a fenced block or inline before a JSON
    object.  The parser deliberately ignores non-public provider trace payloads;
    callers pass ordinary worker logs or final output only.
    """

    matches = list(re.finditer(re.escape(BUGFIX_MARKER), text or ""))
    for match in reversed(matches):
        raw = _json_object_after_marker(text, match.start())
        if not raw:
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return {}


def validate_bugfix_receipt(receipt: dict[str, Any] | None) -> dict[str, Any]:
    if not receipt:
        return {"status": "missing", "reason": "bugfix_receipt_missing", "missing_fields": list(BUGFIX_REQUIRED_FIELDS)}

    missing: list[str] = []
    for field in BUGFIX_REQUIRED_FIELDS:
        value = receipt.get(field)
        if field in {"changed_paths", "tests"}:
            if not isinstance(value, list) or not [item for item in value if str(item or "").strip()]:
                missing.append(field)
        elif not str(value or "").strip():
            missing.append(field)
    if receipt.get("not_a_temporary_patch") is not True:
        missing.append("not_a_temporary_patch")
    if missing:
        return {"status": "blocked", "reason": "bugfix_receipt_incomplete", "missing_fields": missing}
    return {"status": "ok", "reason": "", "missing_fields": []}


def bugfix_receipt_path(root: Path, task_id: str, task: dict[str, Any] | None = None) -> Path:
    payload = task if isinstance(task, dict) else find_task_payload(root, task_id)
    attempt = current_attempt(payload)
    return run_root(root, task_id, attempt) / "bugfix_receipt.json"


def persist_bugfix_receipt(root: Path, task_id: str, *, log_path: Path | str = "") -> dict[str, Any]:
    task = find_task_payload(root, task_id)
    path = bugfix_receipt_path(root, task_id, task)
    text = ""
    source_log = str(log_path or "")
    if source_log:
        try:
            text = Path(source_log).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
    receipt = parse_bugfix_receipt_text(text)
    validation = validate_bugfix_receipt(receipt)
    payload = {
        "task_id": task_id,
        "task_safe_id": safe_name(task_id),
        "attempt": current_attempt(task),
        "status": validation["status"],
        "reason": validation.get("reason", ""),
        "missing_fields": validation.get("missing_fields", []),
        "source_log": source_log,
        "receipt": receipt,
    }
    write_json(path, payload)
    return payload


def load_bugfix_receipt(root: Path, task_id: str, task: dict[str, Any] | None = None) -> dict[str, Any] | None:
    path = bugfix_receipt_path(root, task_id, task)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "blocked", "reason": "bugfix_receipt_invalid", "path": str(path)}
    return payload if isinstance(payload, dict) else {"status": "blocked", "reason": "bugfix_receipt_not_object", "path": str(path)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Parse and persist worker receipt markers.")
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)

    persist = sub.add_parser("persist")
    persist.add_argument("--task-id", required=True)
    persist.add_argument("--log-path", default="")
    persist.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    root = repo_root(args.root)
    payload = persist_bugfix_receipt(root, args.task_id, log_path=args.log_path)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
