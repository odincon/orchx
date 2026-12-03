"""Task/profile-driven verification loop used by the legacy shell entry."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from orchx.domains.supervision.review import compact_command_output
from orchx.domains.supervision.waves import selected_verification_commands
from orchx.execution.packet_support import sprint_modules
from orchx.execution.run_capsule import current_attempt, run_root, write_json
from orchx.shared.redaction import mask_sensitive, normalize_sensitive_patterns, sensitive_patterns_from_env
from orchx.shared.common import as_list, config_get, load_config, repo_root, resolve_workspace_path
from orchx.state import StateRepository
from orchx.supervision.autopilot.runtime import verification_env


def commands_for_task(config: dict[str, Any], task: dict[str, Any]) -> list[str]:
    task_commands = selected_verification_commands(as_list(task.get("affected_tests")))
    if task_commands:
        return task_commands
    return selected_verification_commands(
        as_list(config_get(config, "supervision.verification_commands", []))
    )


def verify_once(
    root: Path,
    sprint: str,
    *,
    command_timeout: float,
) -> dict[str, Any]:
    config = load_config(root)
    repository = StateRepository(root)
    workspace = resolve_workspace_path(root, config, "workspace.target")
    configured_ids = sprint_modules(config, sprint)
    configured = set(configured_ids)
    tasks = {
        str(item.get("id") or ""): item
        for item in (repository.get_task(task_id) for task_id in configured_ids)
        if isinstance(item, dict)
    }
    if not configured:
        tasks = {
            task.id: repository.get_task(task.id) or {}
            for task in repository.load_tasks()
            if str((repository.get_task(task.id) or {}).get("sprint") or "") == str(sprint)
        }
    patterns = tuple(
        dict.fromkeys(
            (
                *normalize_sensitive_patterns(config_get(config, "trace.redact_patterns", [])),
                *sensitive_patterns_from_env(),
            )
        )
    )
    results: list[dict[str, Any]] = []
    for task_id, task in tasks.items():
        commands = commands_for_task(config, task)
        command_results: list[dict[str, Any]] = []
        for command in commands:
            try:
                completed = subprocess.run(
                    command,
                    cwd=workspace,
                    shell=True,
                    text=True,
                    capture_output=True,
                    timeout=max(1.0, command_timeout),
                    check=False,
                    env=verification_env(root),
                )
                output = compact_command_output(completed.stdout, completed.stderr)
                command_results.append(
                    {
                        "command": command,
                        "exit_code": completed.returncode,
                        "output_tail": mask_sensitive(output, patterns),
                    }
                )
            except subprocess.TimeoutExpired:
                command_results.append(
                    {
                        "command": command,
                        "exit_code": 124,
                        "output_tail": "verification command timed out",
                    }
                )
        status = (
            "blocked"
            if not commands
            else "passed"
            if all(item["exit_code"] == 0 for item in command_results)
            else "failed"
        )
        receipt = {
            "task_id": task_id,
            "attempt": current_attempt(task),
            "status": status,
            "commands": command_results,
            "source": "task.affected_tests" if task.get("affected_tests") else "profile",
        }
        receipt_path = run_root(root, task_id, current_attempt(task)) / "verification_receipt.json"
        write_json(receipt_path, receipt)
        repository.append_event(
            kind="verification",
            source="verification-loop",
            level="info" if status == "passed" else "warning",
            message=f"task {task_id}: verification {status} commands={len(commands)}",
            task_id=task_id,
        )
        results.append(receipt)
    return {
        "status": (
            "passed"
            if results and all(item["status"] == "passed" for item in results)
            else "blocked"
            if not results or any(item["status"] == "blocked" for item in results)
            else "failed"
        ),
        "sprint": sprint,
        "task_count": len(results),
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run task/profile-declared verification commands.")
    parser.add_argument("--root", default=".")
    parser.add_argument("--sprint", default="1")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=None)
    parser.add_argument("--command-timeout", type=float, default=600.0)
    args = parser.parse_args(argv)
    root = repo_root(args.root)
    config = load_config(root)
    interval = (
        max(1.0, float(args.interval))
        if args.interval is not None
        else max(1.0, float(config_get(config, "team.verify_interval", 60)))
    )
    while True:
        result = verify_once(
            root,
            str(args.sprint),
            command_timeout=max(1.0, args.command_timeout),
        )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True), flush=True)
        if result["status"] == "passed":
            return 0
        if args.once:
            return 1
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
