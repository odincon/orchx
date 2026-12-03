"""Provider-aware delivery and acknowledgement for live interventions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from orchx.execution.boundary import build_bwrap_prefix, resolve_boundary_policy
from orchx.execution.run_capsule import current_attempt, run_root, write_json
from orchx.execution.worker_provider import resolve_worker_provider
from orchx.shared.redaction import mask_sensitive, normalize_sensitive_patterns, sensitive_patterns_from_env
from orchx.shared.common import config_get, load_config, repo_root, safe_name
from orchx.state import StateRepository


def pending_response_required(repository: StateRepository, task_id: str) -> list[dict[str, Any]]:
    return [
        item
        for item in repository.list_interventions(task_id=task_id, status="open", limit=100)
        if bool(item.get("response_required"))
        and str(item.get("provider_ack_status") or "pending") != "acknowledged"
    ]


def intervention_guard(repository: StateRepository, task_id: str) -> dict[str, Any]:
    pending = pending_response_required(repository, task_id)
    return {
        "status": "ok" if not pending else "blocked",
        "task_id": task_id,
        "pending_intervention_ids": [str(item.get("id") or "") for item in pending],
        "reason": "" if not pending else "response_required_intervention_unacknowledged",
    }


def codex_resume_command(provider: dict[str, Any], thread_id: str, prompt: str, response_file: Path) -> list[str]:
    command = [
        str(provider.get("command") or "codex"),
        "exec",
        "resume",
        "--skip-git-repo-check",
        "-o",
        str(response_file),
    ]
    mode = str(provider.get("execution_mode") or "sandbox").strip().lower()
    if mode in {"no-sandbox", "nosandbox", "danger-full-access"}:
        command.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        command.append("--full-auto")
    if provider.get("model"):
        command.extend(["-m", str(provider["model"])])
    command.extend([thread_id, prompt])
    return command


def trace_thread_id(root: Path, task_id: str) -> str:
    path = root / "state" / "traces" / safe_name(task_id) / "metadata.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(payload.get("codex_thread_id") or "")


def provider_session_id(root: Path, task_id: str) -> str:
    path = root / "state" / "traces" / safe_name(task_id) / "metadata.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(payload.get("provider_session_id") or "")


def claude_resume_command(provider: dict[str, Any], session_id: str, workspace: Path) -> list[str]:
    command = [
        str(provider.get("command") or "claude"),
        "--resume",
        session_id,
        "-p",
        "--output-format",
        "json",
        "--permission-mode",
        str(provider.get("permission_mode") or "bypassPermissions"),
        "--add-dir",
        str(workspace),
    ]
    if provider.get("model"):
        command.extend(["--model", str(provider["model"])])
    return command


def deliver_after_turn(root: Path, task_id: str, workspace: Path, provider_id: str = "") -> dict[str, Any]:
    repository = StateRepository(root)
    pending = pending_response_required(repository, task_id)
    if not pending:
        return {"status": "ok", "task_id": task_id, "delivered": [], "acknowledged": []}
    config = load_config(root)
    provider = resolve_worker_provider(root, config, task_id=task_id, override=provider_id)
    capabilities = provider.get("intervention_capabilities") if isinstance(provider.get("intervention_capabilities"), dict) else {}
    adapter = str(provider.get("adapter") or "")
    if adapter not in {"codex", "claude"} or not capabilities.get("resume"):
        return {
            "status": "blocked",
            "task_id": task_id,
            "reason": "provider_intervention_delivery_unsupported",
            "provider": adapter,
            "pending_intervention_ids": [str(item.get("id") or "") for item in pending],
        }
    resume_id = trace_thread_id(root, task_id) if adapter == "codex" else provider_session_id(root, task_id)
    if not resume_id:
        return {
            "status": "blocked",
            "task_id": task_id,
            "reason": f"{adapter}_same_session_id_missing",
            "pending_intervention_ids": [str(item.get("id") or "") for item in pending],
        }
    boundary = resolve_boundary_policy(root, config, provider, workspace=workspace)
    delivered: list[str] = []
    acknowledged: list[str] = []
    attempt = current_attempt(repository.get_task(task_id) or {})
    receipt_dir = run_root(root, task_id, attempt) / "interventions"
    receipt_dir.mkdir(parents=True, exist_ok=True)
    patterns = tuple(
        dict.fromkeys(
            (
                *normalize_sensitive_patterns(config_get(config, "trace.redact_patterns", [])),
                *sensitive_patterns_from_env(),
            )
        )
    )
    for item in pending:
        intervention_id = str(item.get("id") or "")
        prompt = (
            f"ORCHX intervention {intervention_id} from Supervisor:\n"
            f"{item.get('message', '')}\n\n"
            f"Respond explicitly to intervention {intervention_id}. Continue in the same task and workspace."
        )
        channel = "same_session_resume" if adapter == "codex" else "claude_stream_resume"
        repository.mark_intervention_delivery(
            task_id,
            intervention_id,
            provider=str(provider.get("provider_id") or adapter),
            channel=channel,
        )
        delivered.append(intervention_id)
        response_file = workspace / f".orchx-intervention-{safe_name(intervention_id)}.response.tmp"
        try:
            if adapter == "codex":
                command = codex_resume_command(provider, resume_id, prompt, response_file)
                command_input = None
            else:
                command = claude_resume_command(provider, resume_id, workspace)
                command_input = prompt
            if boundary.get("jail_enabled"):
                provider_home = Path(str(boundary.get("provider_home") or ""))
                provider_home.mkdir(parents=True, exist_ok=True)
                executable_text = shutil.which(str(provider.get("command") or "codex")) or str(provider.get("command") or "codex")
                executable = Path(executable_text)
                command = [
                    *build_bwrap_prefix(
                        workspace=workspace,
                        provider_home_path=provider_home,
                        executable_paths=[executable],
                    ),
                    *command,
                ]
            completed = subprocess.run(
                command,
                cwd=workspace,
                env=os.environ.copy(),
                input=command_input,
                text=command_input is not None,
                stdout=subprocess.PIPE if adapter == "claude" else subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            if adapter == "claude":
                response = str(completed.stdout or "")
            else:
                response = response_file.read_text(encoding="utf-8", errors="replace") if response_file.exists() else ""
        finally:
            response_file.unlink(missing_ok=True)
        safe_response = mask_sensitive(response, patterns)
        receipt = {
            "task_id": task_id,
            "attempt": attempt,
            "intervention_id": intervention_id,
            "provider": str(provider.get("provider_id") or adapter),
            "channel": channel,
            "exit_code": completed.returncode,
            "response_char_count": len(safe_response),
            "response_sha256": hashlib.sha256(safe_response.encode("utf-8")).hexdigest() if safe_response else "",
            "response_body_persisted": False,
        }
        receipt_path = receipt_dir / f"{safe_name(intervention_id)}.json"
        write_json(receipt_path, receipt)
        if completed.returncode != 0 or not safe_response.strip():
            repository.mark_intervention_delivery(
                task_id,
                intervention_id,
                provider=str(provider.get("provider_id") or adapter),
                channel=channel,
                status="failed",
                error=f"resume_exit_{completed.returncode}" if completed.returncode else "empty_provider_response",
            )
            return {
                "status": "blocked",
                "task_id": task_id,
                "reason": "intervention_delivery_or_ack_failed",
                "delivered": delivered,
                "acknowledged": acknowledged,
            }
        repository.acknowledge_intervention(
            task_id,
            intervention_id,
            actor=f"worker-provider:{provider.get('provider_id') or adapter}",
            response_ref=str(receipt_path),
        )
        acknowledged.append(intervention_id)
    return {"status": "ok", "task_id": task_id, "delivered": delivered, "acknowledged": acknowledged}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deliver and gate OrchX interventions.")
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)
    deliver = sub.add_parser("deliver-after-turn")
    deliver.add_argument("--task-id", required=True)
    deliver.add_argument("--workspace", required=True)
    deliver.add_argument("--provider", default="")
    guard = sub.add_parser("guard")
    guard.add_argument("--task-id", required=True)
    args = parser.parse_args(argv)
    root = repo_root(args.root)
    if args.command == "deliver-after-turn":
        result = deliver_after_turn(
            root,
            args.task_id,
            Path(args.workspace).expanduser().resolve(strict=False),
            provider_id=args.provider,
        )
    else:
        result = intervention_guard(StateRepository(root), args.task_id)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if result.get("status") == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
