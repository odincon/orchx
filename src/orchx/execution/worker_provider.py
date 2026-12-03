"""Worker provider resolution and command contracts.

The task lifecycle is provider-neutral.  This module only decides which CLI
adapter should receive a worker prompt and how to describe that launch in
structured evidence.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
from pathlib import Path
from typing import Any, Mapping

from orchx.planning.task_cards import find_task_payload
from orchx.shared.common import config_get


BUILTIN_PROVIDERS = {"codex", "claude"}
BUILTIN_PROVIDER_ALIASES: dict[str, dict[str, str]] = {
    "codex54": {
        "adapter": "codex",
        "model": "gpt-5.4",
        "reasoning_effort": "high",
        "reasoning_summary": "auto",
    },
    "codex55": {
        "adapter": "codex",
        "model": "gpt-5.5",
        "reasoning_effort": "xhigh",
        "reasoning_summary": "detailed",
    },
}
LOCAL_PROVIDER_VALUES = {"ollama", "lmstudio"}
REVIEW_LANE_TERMS = (
    "audit",
    "browser",
    "evidence",
    "gate",
    "review",
    "supervisor",
    "verifier",
)
HIGH_RISK_TERMS = (
    "auth",
    "boundary",
    "clipboard",
    "contract",
    "destructive",
    "fake_success",
    "provider",
    "runtime",
    "sandbox",
    "security",
    "source_guard",
)


def resolve_worker_provider(
    root: Path,
    config: dict[str, Any],
    *,
    task_id: str = "",
    override: str = "",
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve the provider for a worker task.

    Precedence is intentionally fail-closed and non-fallback:
    ``required_worker_provider`` > explicit override/env > task worker_provider >
    enabled router > ``[worker].default_provider`` > ``codex``.
    """

    env = environ or os.environ
    task = task_payload(root, task_id)
    required = str(task.get("required_worker_provider") or "").strip()
    explicit = str(override or env.get("ORCHX_WORKER_PROVIDER") or "").strip()
    task_provider = str(task.get("worker_provider") or "").strip()
    routed_provider, route_reason = route_worker_provider(config, task)
    default_provider = str(config_get(config, "worker.default_provider", "") or "").strip()

    provider_id = required or explicit or task_provider or routed_provider or default_provider or "codex"
    source = (
        "task.required_worker_provider"
        if required
        else "override"
        if explicit
        else "task.worker_provider"
        if task_provider
        else "worker.router"
        if routed_provider
        else "worker.default_provider"
        if default_provider
        else "legacy.codex"
    )
    provider = materialize_provider(config, provider_id, env)
    provider["source"] = source
    provider["route_reason"] = route_reason if routed_provider and source == "worker.router" else ""
    provider["requested_provider"] = explicit
    provider["required_provider"] = required
    if required and explicit and required != explicit:
        provider["override_ignored"] = explicit
    return provider


def task_payload(root: Path, task_id: str) -> dict[str, Any]:
    if not task_id:
        return {}
    try:
        payload = find_task_payload(root, task_id)
    except RuntimeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def materialize_provider(config: dict[str, Any], provider_id: str, env: Mapping[str, str]) -> dict[str, Any]:
    provider_id = str(provider_id or "codex").strip()
    provider_configs = config_get(config, "worker.providers", {})
    provider_config = dict(BUILTIN_PROVIDER_ALIASES.get(provider_id, {}))
    if isinstance(provider_configs, dict):
        configured = provider_configs.get(provider_id) or {}
        if isinstance(configured, dict):
            provider_config.update(configured)

    adapter = str(provider_config.get("adapter") or provider_id).strip().lower()
    if adapter == "openai-codex":
        adapter = "codex"
    if adapter not in BUILTIN_PROVIDERS:
        raise ValueError(f"unknown worker provider adapter for {provider_id}: {adapter}")

    if adapter == "codex":
        command = str(provider_config.get("command") or config_get(config, "codex.command", "") or "codex").strip()
        model = str(env.get("ORCHX_CODEX_MODEL") or provider_config.get("model") or config_get(config, "codex.model", "") or "").strip()
        execution_mode = str(
            provider_config.get("execution_mode") or config_get(config, "codex.execution_mode", "sandbox") or "sandbox"
        ).strip()
        reasoning_effort = str(
            env.get("ORCHX_CODEX_REASONING_EFFORT")
            or provider_config.get("reasoning_effort")
            or config_get(config, "codex.reasoning_effort", "")
            or ""
        ).strip()
        reasoning_summary = str(
            env.get("ORCHX_CODEX_REASONING_SUMMARY")
            or provider_config.get("reasoning_summary")
            or config_get(config, "codex.reasoning_summary", "")
            or ""
        ).strip()
        oss = config_bool(env.get("ORCHX_CODEX_OSS") if env.get("ORCHX_CODEX_OSS") is not None else provider_config.get("oss"), default=False)
        local_provider = str(
            env.get("ORCHX_CODEX_LOCAL_PROVIDER")
            or provider_config.get("local_provider")
            or ""
        ).strip().lower()
        if local_provider and local_provider not in LOCAL_PROVIDER_VALUES:
            raise ValueError(f"unsupported codex local_provider for {provider_id}: {local_provider}")
        local_model_provider = bool(oss or local_provider)
        local_models_enabled = config_bool(
            env.get("ORCHX_LOCAL_MODELS_ENABLED")
            if env.get("ORCHX_LOCAL_MODELS_ENABLED") is not None
            else config_get(config, "worker.local_models.enabled", False),
            default=False,
        )
        provider_enabled = config_bool(provider_config.get("enabled"), default=True)
        enabled = provider_enabled and (not local_model_provider or local_models_enabled)
        disabled_reason = ""
        if not provider_enabled:
            disabled_reason = "provider_disabled"
        elif local_model_provider and not local_models_enabled:
            disabled_reason = "local_models_disabled"
        role = str(provider_config.get("role") or "").strip().lower()
        label = f"{command} exec"
        if oss:
            label += " --oss"
        if local_provider:
            label += f" --local-provider {local_provider}"
        return {
            "provider_id": provider_id,
            "adapter": "codex",
            "command": command,
            "model": model,
            "execution_mode": execution_mode,
            "reasoning_effort": reasoning_effort,
            "reasoning_summary": reasoning_summary,
            "oss": oss,
            "local_provider": local_provider,
            "role": role,
            "enabled": enabled,
            "disabled_reason": disabled_reason,
            "permission_mode": "",
            "command_label": label,
            "intervention_capabilities": {
                "live": False,
                "resume": True,
                "next_attempt": True,
            },
        }

    command = str(provider_config.get("command") or config_get(config, "claude.command", "") or "claude").strip()
    model = str(env.get("ORCHX_CLAUDE_MODEL") or provider_config.get("model") or config_get(config, "claude.model", "") or "sonnet").strip()
    permission_mode = str(
        provider_config.get("permission_mode")
        or config_get(config, "claude.permission_mode", "")
        or "bypassPermissions"
    ).strip()
    role = str(provider_config.get("role") or "").strip().lower()
    provider_enabled = config_bool(provider_config.get("enabled"), default=True)
    return {
        "provider_id": provider_id,
        "adapter": "claude",
        "command": command,
        "model": model,
        "execution_mode": "",
        "reasoning_effort": "",
        "reasoning_summary": "",
        "oss": False,
        "local_provider": "",
        "role": role,
        "enabled": provider_enabled,
        "disabled_reason": "" if provider_enabled else "provider_disabled",
        "permission_mode": permission_mode,
        "command_label": f"{command} -p",
        "intervention_capabilities": {
            "live": False,
            "resume": True,
            "next_attempt": True,
        },
    }


def provider_public(provider: dict[str, Any]) -> dict[str, Any]:
    return {
        "provider_id": str(provider.get("provider_id") or ""),
        "adapter": str(provider.get("adapter") or ""),
        "model": str(provider.get("model") or ""),
        "command": str(provider.get("command") or ""),
        "command_label": str(provider.get("command_label") or ""),
        "execution_mode": str(provider.get("execution_mode") or ""),
        "reasoning_effort": str(provider.get("reasoning_effort") or ""),
        "reasoning_summary": str(provider.get("reasoning_summary") or ""),
        "oss": bool(provider.get("oss")),
        "local_provider": str(provider.get("local_provider") or ""),
        "role": str(provider.get("role") or ""),
        "enabled": bool(provider.get("enabled", True)),
        "disabled_reason": str(provider.get("disabled_reason") or ""),
        "permission_mode": str(provider.get("permission_mode") or ""),
        "source": str(provider.get("source") or ""),
        "requested_provider": str(provider.get("requested_provider") or ""),
        "route_reason": str(provider.get("route_reason") or ""),
        "required_provider": str(provider.get("required_provider") or ""),
        "override_ignored": str(provider.get("override_ignored") or ""),
        "intervention_capabilities": dict(provider.get("intervention_capabilities") or {}),
    }


def route_worker_provider(config: dict[str, Any], task: Mapping[str, Any]) -> tuple[str, str]:
    """Return a configured provider id for a task, or empty strings.

    The router is deliberately small and deterministic. It never falls back
    after a provider fails; it only chooses the first provider to preflight.
    Explicit task/operator provider choices still take precedence.
    """

    router = config_get(config, "worker.router", {})
    if not isinstance(router, dict) or not config_bool(router.get("enabled"), default=False):
        return "", ""

    lane = str(task.get("lane") or "").strip().lower()
    lane_role = str(task.get("lane_role") or task.get("role") or "").strip().lower()
    priority = str(task.get("priority") or "").strip().upper()
    risk_text = " ".join(str(item) for item in normalize_items(task.get("risk"))).lower()
    task_kind = str(task.get("kind") or task.get("task_kind") or "").strip().lower()
    title = str(task.get("title") or "").strip().lower()

    review_lanes = normalize_items(router.get("review_lanes")) or list(REVIEW_LANE_TERMS)
    high_risk_terms = normalize_items(router.get("high_risk_terms")) or list(HIGH_RISK_TERMS)
    review_provider = str(router.get("review_provider") or router.get("high_risk_provider") or "").strip()
    high_risk_provider = str(router.get("high_risk_provider") or review_provider).strip()
    implementation_provider = str(router.get("implementation_provider") or "").strip()

    reviewer_roles = {"reviewer", "verifier", "auditor", "supervisor"}
    executor_roles = {"executor", "implementer", "worker"}
    if review_provider and (lane_role in reviewer_roles or (not lane_role and lane in {item.lower() for item in review_lanes})):
        return review_provider, f"review_role:{lane_role or lane or 'unknown'}"
    if high_risk_provider and (
        priority == "P0"
        or any(term.lower() in lane for term in high_risk_terms)
        or any(term.lower() in risk_text for term in high_risk_terms)
        or any(term.lower() in task_kind for term in high_risk_terms)
        or any(term.lower() in title for term in high_risk_terms)
    ):
        return high_risk_provider, f"high_risk:{lane or priority or 'task'}"
    if implementation_provider and (not lane_role or lane_role in executor_roles):
        return implementation_provider, f"implementation:{lane or 'default'}"
    return "", ""


def config_bool(value: Any, *, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    return default


def normalize_items(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list | tuple | set):
        raw = value
    else:
        raw = [value]
    out: list[str] = []
    for item in raw:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
    return out


def build_provider_command(provider: dict[str, Any], *, workspace: Path) -> list[str]:
    adapter = str(provider.get("adapter") or "")
    command = str(provider.get("command") or adapter)
    if adapter == "codex":
        args = [command, "exec", "--skip-git-repo-check", "--cd", str(workspace)]
        execution_mode = str(provider.get("execution_mode") or "sandbox").strip().lower()
        if execution_mode in {"no-sandbox", "nosandbox", "danger-full-access"}:
            args.append("--dangerously-bypass-approvals-and-sandbox")
        elif execution_mode in {"sandbox", "full-auto", ""}:
            args.append("--full-auto")
        else:
            raise ValueError(f"unsupported codex execution mode: {execution_mode}")
        if provider.get("model"):
            args.extend(["-m", str(provider["model"])])
        if provider.get("oss"):
            args.append("--oss")
        if provider.get("local_provider"):
            args.extend(["--local-provider", str(provider["local_provider"])])
        if provider.get("reasoning_effort"):
            args.extend(["-c", f"model_reasoning_effort={json.dumps(str(provider['reasoning_effort']))}"])
        if provider.get("reasoning_summary"):
            args.extend(["-c", f"model_reasoning_summary={json.dumps(str(provider['reasoning_summary']))}"])
        args.append("-")
        return args

    if adapter == "claude":
        args = [
            command,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--input-format",
            "text",
            "--permission-mode",
            str(provider.get("permission_mode") or "bypassPermissions"),
            "--add-dir",
            str(workspace),
        ]
        if provider.get("model"):
            args.extend(["--model", str(provider["model"])])
        return args

    raise ValueError(f"unsupported worker provider adapter: {adapter}")


def provider_available(provider: dict[str, Any]) -> dict[str, Any]:
    if provider.get("enabled") is False:
        reason = str(provider.get("disabled_reason") or "provider_disabled")
        return {
            "available": False,
            "classification": reason,
            "command": str(provider.get("command") or ""),
            "path": "",
            "detail": reason,
        }
    command = str(provider.get("command") or "")
    path = shutil.which(command) if command else ""
    adapter = str(provider.get("adapter") or "")
    return {
        "available": bool(path),
        "classification": "ok" if path else f"{adapter or 'provider'}_missing",
        "command": command,
        "path": path or "",
        "detail": f"{command} executable found" if path else f"{command or adapter} executable was not found on PATH",
    }


def shell_assignments(provider: dict[str, Any]) -> str:
    values = {
        "ORCHX_RESOLVED_WORKER_PROVIDER": provider.get("provider_id", ""),
        "ORCHX_RESOLVED_WORKER_ADAPTER": provider.get("adapter", ""),
        "ORCHX_RESOLVED_WORKER_COMMAND": provider.get("command", ""),
        "ORCHX_RESOLVED_WORKER_MODEL": provider.get("model", ""),
        "ORCHX_RESOLVED_WORKER_EXECUTION_MODE": provider.get("execution_mode", ""),
        "ORCHX_RESOLVED_WORKER_REASONING_EFFORT": provider.get("reasoning_effort", ""),
        "ORCHX_RESOLVED_WORKER_REASONING_SUMMARY": provider.get("reasoning_summary", ""),
        "ORCHX_RESOLVED_WORKER_OSS": "1" if provider.get("oss") else "0",
        "ORCHX_RESOLVED_WORKER_LOCAL_PROVIDER": provider.get("local_provider", ""),
        "ORCHX_RESOLVED_WORKER_ROLE": provider.get("role", ""),
        "ORCHX_RESOLVED_WORKER_ENABLED": "1" if provider.get("enabled", True) else "0",
        "ORCHX_RESOLVED_WORKER_DISABLED_REASON": provider.get("disabled_reason", ""),
        "ORCHX_RESOLVED_WORKER_PERMISSION_MODE": provider.get("permission_mode", ""),
        "ORCHX_RESOLVED_WORKER_COMMAND_LABEL": provider.get("command_label", ""),
        "ORCHX_RESOLVED_WORKER_SOURCE": provider.get("source", ""),
        "ORCHX_RESOLVED_WORKER_ROUTE_REASON": provider.get("route_reason", ""),
        "ORCHX_RESOLVED_WORKER_OVERRIDE_IGNORED": provider.get("override_ignored", ""),
    }
    return "\n".join(f"{key}={shlex.quote(str(value))}" for key, value in values.items())


def main() -> int:
    parser = argparse.ArgumentParser(description="Resolve OrchX worker providers.")
    sub = parser.add_subparsers(dest="command", required=True)

    resolve = sub.add_parser("resolve-shell", help="Print shell assignments for a resolved provider.")
    resolve.add_argument("--root", default=".")
    resolve.add_argument("--task-id", default="")
    resolve.add_argument("--override", default="")

    describe = sub.add_parser("describe", help="Print resolved provider JSON.")
    describe.add_argument("--root", default=".")
    describe.add_argument("--task-id", default="")
    describe.add_argument("--override", default="")
    describe.add_argument("--workspace", default="")

    args = parser.parse_args()
    from orchx.shared.common import load_config, repo_root, resolve_workspace_path

    root = repo_root(args.root)
    config = load_config(root)
    provider = resolve_worker_provider(root, config, task_id=args.task_id, override=args.override)
    if args.command == "resolve-shell":
        print(shell_assignments(provider))
        return 0
    workspace = Path(args.workspace).resolve() if args.workspace else resolve_workspace_path(root, config, "workspace.target").resolve()
    payload = provider_public(provider)
    payload["available"] = provider_available(provider)
    payload["command_argv"] = build_provider_command(provider, workspace=workspace)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
