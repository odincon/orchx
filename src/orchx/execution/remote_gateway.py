"""Fail-closed compatibility gateway for the retired remote shell runner."""

from __future__ import annotations

import argparse
import json

from orchx.shared.common import repo_root
from orchx.state import StateRepository


def blocked_remote_dispatch(root, task_id: str, sprint: str) -> dict[str, object]:
    repository = StateRepository(root)
    task = repository.get_task(task_id)
    if task is None:
        raise ValueError(f"Task '{task_id}' not found")
    result: dict[str, object] = {
        "status": "blocked",
        "reason": "remote_provider_adapter_required",
        "task_id": task_id,
        "sprint": sprint,
        "message": (
            "Remote execution is disabled until a dispatcher/provider adapter "
            "implements the standard capsule, process, intervention, and "
            "isolation contracts."
        ),
    }
    repository.append_event(
        kind="dispatch",
        source="remote-gateway",
        level="warning",
        message=f"task {task_id}: remote dispatch blocked; provider adapter required",
        task_id=task_id,
    )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OrchX remote worker compatibility gateway.")
    parser.add_argument("--root", default=".")
    parser.add_argument("--sprint", required=True)
    parser.add_argument("--task-id", required=True)
    args = parser.parse_args(argv)
    try:
        result = blocked_remote_dispatch(repo_root(args.root), args.task_id, args.sprint)
    except ValueError as exc:
        result = {"status": "blocked", "reason": "invalid_task", "message": str(exc)}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
