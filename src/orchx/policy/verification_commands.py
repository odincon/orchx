"""Verification command registry for deterministic control-plane gates."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, resolve_path, resolve_workspace_path


DEFAULT_REGISTRY_PATH = "config/verification-commands.json"


def load_verification_command_registry(root: Path, config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    path = resolve_path(root, config_get(config, "verification_commands.registry", DEFAULT_REGISTRY_PATH))
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"verification command registry is invalid: {path}: {exc.__class__.__name__}") from exc
    raw_commands = payload.get("commands") if isinstance(payload, dict) else None
    if not isinstance(raw_commands, list):
        raise ValueError(f"verification command registry must contain a commands list: {path}")
    commands: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(raw_commands):
        if not isinstance(item, dict):
            raise ValueError(f"verification command entry {index} must be an object")
        command_id = str(item.get("id") or "").strip()
        argv_template = item.get("argv_template")
        if not command_id:
            raise ValueError(f"verification command entry {index} is missing id")
        if any(ch.isspace() for ch in command_id):
            raise ValueError(f"verification command id contains whitespace: {command_id}")
        if not isinstance(argv_template, list) or not argv_template or not all(isinstance(part, str) for part in argv_template):
            raise ValueError(f"verification command {command_id} must define argv_template as a non-empty string list")
        commands[command_id] = dict(item)
    return commands


def validate_verification_command_ids(root: Path, config: dict[str, Any], command_ids: list[str]) -> None:
    if not command_ids:
        return
    commands = load_verification_command_registry(root, config)
    missing = [command_id for command_id in command_ids if command_id not in commands]
    if missing:
        raise ValueError("unknown verification command id(s): " + ", ".join(missing))


def run_verification_command_id(
    root: Path,
    config: dict[str, Any],
    command_id: str,
) -> dict[str, Any]:
    commands = load_verification_command_registry(root, config)
    entry = commands.get(command_id)
    if not entry:
        return {"id": command_id, "status": "failed", "failed_reason": "unknown_command_id", "exit_code": 127}
    target = resolve_workspace_path(root, config, "workspace.target").resolve(strict=False)
    try:
        cwd = command_cwd(target, entry)
    except ValueError as exc:
        return {"id": command_id, "status": "failed", "failed_reason": str(exc), "exit_code": 126}
    argv = [str(part) for part in entry.get("argv_template") or []]
    timeout = max(1.0, float(entry.get("timeout_seconds") or 600.0))
    env = os.environ.copy()
    entry_env = entry.get("env")
    if isinstance(entry_env, dict):
        env.update({str(key): str(value) for key, value in entry_env.items()})
    try:
        completed = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            text=True,
            capture_output=True,
            check=False,
            shell=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "id": command_id,
            "status": "failed",
            "failed_reason": "timeout",
            "cwd": str(cwd),
            "argv": argv,
            "timeout_seconds": timeout,
            "stdout_tail": tail_text(exc.stdout),
            "stderr_tail": tail_text(exc.stderr),
            "exit_code": 124,
        }
    except OSError as exc:
        return {
            "id": command_id,
            "status": "failed",
            "failed_reason": f"execution_error:{exc.__class__.__name__}",
            "cwd": str(cwd),
            "argv": argv,
            "timeout_seconds": timeout,
            "stdout_tail": "",
            "stderr_tail": str(exc),
            "exit_code": 127,
        }
    return {
        "id": command_id,
        "status": "ok" if completed.returncode == 0 else "failed",
        "failed_reason": "" if completed.returncode == 0 else "nonzero_exit",
        "cwd": str(cwd),
        "argv": argv,
        "timeout_seconds": timeout,
        "stdout_tail": tail_text(completed.stdout),
        "stderr_tail": tail_text(completed.stderr),
        "exit_code": int(completed.returncode),
    }


def command_cwd(target: Path, entry: dict[str, Any]) -> Path:
    raw = str(entry.get("cwd") or ".").strip() or "."
    cwd = Path(raw).expanduser()
    if not cwd.is_absolute():
        cwd = target / cwd
    resolved = cwd.resolve(strict=False)
    try:
        resolved.relative_to(target)
    except ValueError as exc:
        raise ValueError(f"verification command cwd must stay inside workspace.target: {raw}") from exc
    return resolved


def tail_text(value: Any, *, limit: int = 2000) -> str:
    text = value.decode("utf-8", errors="replace") if isinstance(value, bytes) else str(value or "")
    return text[-limit:]
