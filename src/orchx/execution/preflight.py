"""Codex environment inspection and execution preflight helpers."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from uuid import uuid4

from orchx.shared.common import as_list, config_get, run_capture
from orchx.planning.task_cards import find_task_payload
from orchx.execution.worker_provider import (
    build_provider_command,
    provider_available,
    provider_public,
    resolve_worker_provider,
)
from orchx.execution.boundary import build_bwrap_prefix, resolve_boundary_policy
from orchx.execution.isolated_workspace import isolation_settings

READ_SURFACE_SKIP_DIRS = {
    ".git",
    ".venv",
    ".cache",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    "coverage",
    ".logs",
    ".e2e",
}

SENSITIVE_READ_DIRS = {
    ".anthropic",
    ".aws",
    ".azure",
    ".claude",
    ".codex",
    ".config/gcloud",
    ".docker",
    ".gnupg",
    ".kube",
    ".ssh",
}

SENSITIVE_READ_FILENAMES = {
    "credentials",
    "credentials.json",
    "github-key",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "id_rsa",
    "known_hosts",
    "service-account.json",
}

SENSITIVE_READ_SUFFIXES = (
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".ppk",
)

SENSITIVE_READ_PREFIXES = (
    ".env",
)


def preflight_modes(value: str) -> list[str]:
    return ["sandbox", "no-sandbox"] if value == "both" else [value]


def build_preflight_result(
    root: Path,
    config: dict[str, Any],
    workspace: Path,
    *,
    modes: list[str],
    allow_no_sandbox: bool,
    timeout: float,
    task_id: str | None = None,
    provider_id: str = "",
) -> dict[str, Any]:
    provider = resolve_worker_provider(root, config, task_id=task_id or "", override=provider_id)
    adapter = str(provider.get("adapter") or "")
    boundary = resolve_boundary_policy(root, config, provider, workspace=workspace)
    codex_info = inspect_local_codex() if adapter == "codex" else {}
    result: dict[str, Any] = {
        "root": str(root),
        "workspace": str(workspace),
        "provider": provider_public(provider),
        "boundary": boundary,
        "codex": codex_info,
        "configured": {
            "model": config_get(config, "codex.model", ""),
            "reasoning_effort": config_get(config, "codex.reasoning_effort", ""),
            "trust_level": config_get(config, "codex.trust_level", ""),
            "execution_mode": config_get(config, "codex.execution_mode", "sandbox"),
        },
        "workspace_probe": probe_direct_workspace_write(workspace),
        "write_scope_probe": None,
        "read_surface_probe": None,
        "read_surface_policy": None,
        "codex_probes": [],
        "provider_probes": [],
        "local_provider_probe": None,
        "provider_disabled_probe": None,
    }
    if task_id:
        result["task_id"] = task_id
        result["write_scope_probe"] = probe_task_write_scope(root, workspace, task_id)

    if provider.get("enabled") is False:
        reason = str(provider.get("disabled_reason") or "provider_disabled")
        disabled_probe = {
            "kind": "provider_disabled",
            "mode": "provider",
            "available": False,
            "classification": reason,
            "detail": reason,
            "blocked_reason": reason,
        }
        result["provider_disabled_probe"] = disabled_probe
        if adapter == "codex":
            result["codex_probes"].append(disabled_probe)
        result["provider_probes"].append(disabled_probe)
        result["decision"] = preflight_decision(result)
        return result

    if adapter == "codex":
        if provider.get("oss") or provider.get("local_provider"):
            local_probe = probe_codex_local_provider(provider, timeout=timeout)
            result["local_provider_probe"] = local_probe
            if not local_probe.get("available"):
                result["codex_probes"].append(local_probe)
                result["provider_probes"] = list(result["codex_probes"])
                result["decision"] = preflight_decision(result)
                return result
        for mode in modes:
            if mode == "no-sandbox" and not allow_no_sandbox:
                result["codex_probes"].append(
                    {
                        "mode": mode,
                        "available": False,
                        "skipped": True,
                        "classification": "no_sandbox_not_allowed",
                        "detail": "Pass --allow-no-sandbox or set codex.execution_mode = \"no-sandbox\" / codex.trust_level = \"danger-full-access\" for trusted local runs.",
                    }
                )
                continue
            result["codex_probes"].append(call_codex_preflight_probe(workspace, config, provider=provider, mode=mode, timeout=timeout))
        result["provider_probes"] = list(result["codex_probes"])
    elif adapter == "claude":
        result["read_surface_policy"] = resolve_read_surface_policy(config, provider)
        boundary_allows_record_only = bool(boundary.get("jail_enabled")) and boundary.get("boundary_grade") == "hard_jail"
        probe_workspace, cleanup_root, workspace_record = prepare_provider_preflight_workspace(
            root,
            config,
            workspace,
            boundary=boundary,
        )
        if workspace_record:
            result["provider_preflight_workspace"] = workspace_record
        try:
            result["read_surface_probe"] = probe_provider_read_surface(
                probe_workspace,
                provider,
                allow_sensitive=bool(result["read_surface_policy"].get("allow_sensitive")) or boundary_allows_record_only,
                allow_source="boundary.hard_jail" if boundary_allows_record_only else str(result["read_surface_policy"].get("source") or ""),
            )
            if result["read_surface_probe"].get("ok"):
                smoke = run_claude_exec_smoke(probe_workspace, provider, boundary=boundary, timeout=timeout)
                result["provider_probes"].append(smoke)
                if smoke.get("available"):
                    result["provider_probes"].append(run_claude_preflight_probe(probe_workspace, provider, boundary=boundary, timeout=timeout))
        finally:
            if cleanup_root is not None:
                shutil.rmtree(cleanup_root, ignore_errors=True)
                try:
                    cleanup_root.parent.rmdir()
                except OSError:
                    pass
    else:
        result["provider_probes"].append(
            {
                "available": False,
                "classification": "unsupported_provider",
                "detail": f"unsupported worker provider adapter: {adapter}",
            }
        )

    result["decision"] = preflight_decision(result)
    return result


def build_autonomous_dispatch_preflight_result(
    root: Path,
    config: dict[str, Any],
    workspace: Path,
    *,
    task_id: str | None = None,
    provider_id: str = "",
) -> dict[str, Any]:
    """Cheap dispatch preflight for autonomous long runs.

    Autonomous mode should prove the execution envelope is plausible before
    dispatch, not spend a heavy model call proving Codex can write a marker.
    Provider smoke failures are captured later by worker receipts/final review.
    """

    provider = resolve_worker_provider(root, config, task_id=task_id or "", override=provider_id)
    boundary = resolve_boundary_policy(root, config, provider, workspace=workspace)
    workspace_probe = probe_direct_workspace_write(workspace)
    provider_probe = provider_available(provider)
    result: dict[str, Any] = {
        "root": str(root),
        "workspace": str(workspace),
        "task_id": task_id or "",
        "provider": provider_public(provider),
        "boundary": boundary,
        "workspace_probe": workspace_probe,
        "provider_probe": provider_probe,
        "provider_probes": [provider_probe],
        "codex_probes": [provider_probe] if provider.get("adapter") == "codex" else [],
        "decision": {},
        "preflight_scope": "provider_workspace_availability",
    }
    if not workspace_probe.get("writable"):
        result["decision"] = {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": workspace_probe.get("detail") or "workspace is not writable",
        }
        return result
    if provider.get("enabled") is False:
        result["decision"] = {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": str(provider.get("disabled_reason") or "provider_disabled"),
        }
        return result
    if not provider_probe.get("available"):
        result["decision"] = {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": provider_probe.get("detail") or provider_probe.get("classification") or "provider unavailable",
        }
        return result
    result["decision"] = {
        "status": "ok",
        "recommended_mode": str(provider.get("execution_mode") or ""),
        "reason": "provider executable and workspace are available; execution smoke is deferred to worker receipt",
    }
    return result


def prepare_provider_preflight_workspace(
    root: Path,
    config: dict[str, Any],
    workspace: Path,
    *,
    boundary: dict[str, Any],
) -> tuple[Path, Path | None, dict[str, Any] | None]:
    """Return a provider-safe workspace for non-jail preflight probes.

    Soft-isolated workers run in a copied workspace during dispatch. Preflight
    must probe the same effective read surface; probing the source workspace can
    falsely block on secrets that are excluded before worker launch.
    """

    if str(boundary.get("boundary_grade") or "") != "soft_isolated":
        return workspace, None, None

    settings = isolation_settings(root, config)
    if not settings.enabled:
        return workspace, None, None

    preflight_root = settings.root / ".preflight" / f"provider-{uuid4().hex}"
    preflight_workspace = preflight_root / "workspace"
    preflight_root.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        workspace,
        preflight_workspace,
        ignore=shutil.ignore_patterns(*settings.excludes),
    )
    return (
        preflight_workspace,
        preflight_root,
        {
            "enabled": True,
            "kind": "soft_isolated_preflight_copy",
            "source_workspace": str(workspace),
            "workspace": str(preflight_workspace),
            "excluded_count": len(settings.excludes),
        },
    )


def probe_codex_local_provider(provider: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    """Check Codex OSS local provider readiness without downloading models."""

    codex_command = str(provider.get("command") or "codex").strip()
    codex_path = shutil.which(codex_command)
    local_provider = str(provider.get("local_provider") or "").strip().lower()
    model = str(provider.get("model") or "").strip()
    base: dict[str, Any] = {
        "kind": "local_provider_probe",
        "mode": "local-provider",
        "available": False,
        "provider": local_provider,
        "model": model,
        "command": codex_command,
    }
    if not codex_path:
        return {
            **base,
            "classification": "codex_missing",
            "detail": f"{codex_command} executable was not found on PATH",
            "blocked_reason": "codex_missing",
        }
    try:
        help_probe = subprocess.run(
            [codex_command, "exec", "--help"],
            text=True,
            capture_output=True,
            timeout=min(max(float(timeout), 1.0), 10.0),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            **base,
            "classification": "codex_oss_probe_timeout",
            "detail": "codex exec --help timed out while checking OSS provider support",
            "blocked_reason": "codex_oss_probe_timeout",
        }
    help_text = "\n".join(part for part in (help_probe.stdout or "", help_probe.stderr or "") if part)
    if "--oss" not in help_text or "--local-provider" not in help_text:
        return {
            **base,
            "classification": "codex_oss_unsupported",
            "detail": "codex exec help does not advertise --oss and --local-provider",
            "blocked_reason": "codex_oss_unsupported",
        }
    if not local_provider:
        return {
            **base,
            "classification": "local_provider_missing",
            "detail": "provider config sets oss=true but no local_provider",
            "blocked_reason": "local_provider_missing",
        }
    if local_provider == "ollama":
        return probe_ollama_model(base, model=model, timeout=timeout)
    if local_provider == "lmstudio":
        return probe_lmstudio_model(base, model=model, timeout=timeout)
    return {
        **base,
        "classification": "local_provider_unsupported",
        "detail": f"unsupported local_provider: {local_provider}",
        "blocked_reason": f"local_provider_unsupported:{local_provider}",
    }


def probe_ollama_model(base: dict[str, Any], *, model: str, timeout: float) -> dict[str, Any]:
    if not shutil.which("ollama"):
        return {
            **base,
            "classification": "local_provider_unavailable",
            "detail": "ollama executable was not found on PATH",
            "blocked_reason": "local_provider_unavailable:ollama",
        }
    try:
        completed = subprocess.run(
            ["ollama", "list"],
            text=True,
            capture_output=True,
            timeout=min(max(float(timeout), 1.0), 10.0),
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(str(part or "") for part in (exc.stdout, exc.stderr) if part)
        return {
            **base,
            "classification": "local_provider_timeout",
            "detail": tail_text(output, 500) or "ollama list timed out",
            "blocked_reason": "local_provider_timeout:ollama",
        }
    output = "\n".join(part for part in (completed.stdout or "", completed.stderr or "") if part)
    if completed.returncode != 0:
        return {
            **base,
            "classification": "local_provider_unavailable",
            "detail": tail_text(output, 500) or "ollama list failed",
            "exit_code": completed.returncode,
            "blocked_reason": "local_provider_unavailable:ollama",
        }
    models = parse_ollama_models(completed.stdout or "")
    if model and not local_model_present(models, model):
        return {
            **base,
            "classification": "local_model_missing",
            "detail": f"ollama model is not installed: {model}",
            "models": models[:25],
            "blocked_reason": f"local_model_missing:{model}",
        }
    return {
        **base,
        "available": True,
        "classification": "ok",
        "detail": "ollama local provider and configured model are available",
        "models": models[:25],
    }


def parse_ollama_models(output: str) -> list[str]:
    models: list[str] = []
    for line in output.splitlines():
        text = line.strip()
        if not text or text.lower().startswith("name "):
            continue
        name = text.split()[0]
        if name and name not in models:
            models.append(name)
    return models


def local_model_present(models: list[str], requested: str) -> bool:
    wanted = requested.strip()
    if not wanted:
        return True
    wanted_base = wanted.split(":", 1)[0]
    for model in models:
        if model == wanted or model.split(":", 1)[0] == wanted_base:
            return True
    return False


def probe_lmstudio_model(base: dict[str, Any], *, model: str, timeout: float) -> dict[str, Any]:
    url = "http://127.0.0.1:1234/v1/models"
    try:
        with urllib.request.urlopen(url, timeout=min(max(float(timeout), 1.0), 5.0)) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        return {
            **base,
            "classification": "local_provider_unavailable",
            "detail": f"LM Studio model endpoint unavailable: {exc.__class__.__name__}: {exc}",
            "blocked_reason": "local_provider_unavailable:lmstudio",
        }
    data = payload.get("data") if isinstance(payload, dict) else []
    models = [str(item.get("id") or "") for item in data if isinstance(item, dict) and item.get("id")]
    if model and not local_model_present(models, model):
        return {
            **base,
            "classification": "local_model_missing",
            "detail": f"LM Studio model is not loaded: {model}",
            "models": models[:25],
            "blocked_reason": f"local_model_missing:{model}",
        }
    return {
        **base,
        "available": True,
        "classification": "ok",
        "detail": "LM Studio local provider and configured model are available",
        "models": models[:25],
    }


def codex_allows_no_sandbox(config: dict[str, Any]) -> bool:
    values = {
        str(config_get(config, "codex.execution_mode", "")).strip().lower(),
        str(config_get(config, "codex.trust_level", "")).strip().lower(),
    }
    return bool(values & {"danger-full-access", "no-sandbox", "nosandbox"})


def probe_direct_workspace_write(workspace: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "exists": workspace.exists(),
        "is_dir": workspace.is_dir(),
        "writable": False,
        "classification": "",
        "detail": "",
    }
    if not workspace.exists():
        result["classification"] = "workspace_missing"
        result["detail"] = f"workspace does not exist: {workspace}"
        return result
    if not workspace.is_dir():
        result["classification"] = "workspace_not_directory"
        result["detail"] = f"workspace is not a directory: {workspace}"
        return result

    probe_name = f".orchx_direct_preflight_{os.getpid()}_{uuid4().hex}.txt"
    probe_path = workspace / probe_name
    token = f"orchx-direct-preflight:{uuid4().hex}"
    try:
        probe_path.write_text(token, encoding="utf-8")
        read_back = probe_path.read_text(encoding="utf-8").strip()
        result["writable"] = read_back == token
        result["classification"] = "ok" if result["writable"] else "write_mismatch"
        result["detail"] = "direct supervisor write/read/delete succeeded" if result["writable"] else "probe content did not match"
    except OSError as exc:
        result["classification"] = "permission_or_io_error"
        result["detail"] = str(exc)
    finally:
        try:
            probe_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            result["cleanup_error"] = str(exc)
    return result


def probe_task_write_scope(root: Path, workspace: Path, task_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "task_id": task_id,
        "ok": False,
        "classification": "",
        "items": [],
    }
    try:
        task = find_task_payload(root, task_id)
    except RuntimeError as exc:
        result["classification"] = "task_missing"
        result["detail"] = str(exc)
        return result

    scopes = as_list(task.get("write_scope"))
    if not scopes:
        result["classification"] = "missing_write_scope"
        result["detail"] = "task has no write_scope"
        return result

    items = [probe_one_write_scope(workspace, scope) for scope in scopes]
    result["items"] = items
    critical = [item for item in items if item.get("critical")]
    result["ok"] = not critical
    if critical:
        result["classification"] = "write_scope_blocked"
        result["detail"] = "; ".join(str(item.get("detail") or item.get("classification")) for item in critical[:3])
    else:
        warnings = [item for item in items if item.get("classification") != "ok"]
        result["classification"] = "ok_with_warnings" if warnings else "ok"
        if warnings:
            result["detail"] = "; ".join(str(item.get("detail") or item.get("classification")) for item in warnings[:3])
        else:
            result["detail"] = "write_scope parents are writable"
    return result


def probe_one_write_scope(workspace: Path, scope: str) -> dict[str, Any]:
    item: dict[str, Any] = {
        "scope": scope,
        "parent": "",
        "writable": False,
        "critical": False,
        "classification": "",
        "detail": "",
    }
    parent, path_error = write_scope_probe_parent(workspace, scope)
    if path_error:
        item["critical"] = True
        item["classification"] = "outside_workspace"
        item["detail"] = path_error
        return item

    item["parent"] = str(parent)
    if not parent.exists():
        item["classification"] = "parent_missing"
        item["detail"] = f"write_scope parent does not exist yet: {parent}"
        return item
    if not parent.is_dir():
        item["critical"] = True
        item["classification"] = "parent_not_directory"
        item["detail"] = f"write_scope parent is not a directory: {parent}"
        return item

    marker = parent / f".orchx_write_scope_probe_{os.getpid()}_{uuid4().hex}.tmp"
    token = f"orchx-write-scope:{uuid4().hex}"
    try:
        marker.write_text(token, encoding="utf-8")
        item["writable"] = marker.read_text(encoding="utf-8").strip() == token
        item["classification"] = "ok" if item["writable"] else "write_mismatch"
        item["critical"] = not item["writable"]
        item["detail"] = "write_scope parent write/read/delete succeeded" if item["writable"] else "probe content did not match"
    except OSError as exc:
        item["critical"] = True
        item["classification"] = "permission_or_io_error"
        item["detail"] = str(exc)
    finally:
        try:
            marker.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            item["cleanup_error"] = str(exc)
    return item


def write_scope_probe_parent(workspace: Path, scope: str) -> tuple[Path, str]:
    workspace = workspace.resolve()
    raw = str(scope or "").strip()
    if not raw:
        return workspace, "empty write_scope entry"

    parts = Path(raw).parts
    fixed_parts: list[str] = []
    for part in parts:
        if any(char in part for char in "*?["):
            break
        fixed_parts.append(part)

    if fixed_parts and fixed_parts != list(parts):
        candidate = Path(*fixed_parts)
    else:
        candidate = Path(raw)

    if candidate.is_absolute():
        target = candidate.resolve(strict=False)
    else:
        target = (workspace / candidate).resolve(strict=False)

    try:
        target.relative_to(workspace)
    except ValueError:
        return workspace, f"write_scope escapes workspace: {scope}"

    if any(char in raw for char in "*?["):
        parent = target if target != workspace else workspace
    elif target.exists() and target.is_dir():
        parent = target
    else:
        parent = target.parent
    return parent, ""


def probe_provider_read_surface(
    workspace: Path,
    provider: dict[str, Any],
    *,
    allow_sensitive: bool = False,
    allow_source: str = "",
    max_findings: int = 25,
    max_scanned_files: int = 25000,
) -> dict[str, Any]:
    """Fail closed when a provider would see obvious local secrets.

    Current non-container adapters are process CLIs. Their prompt-level
    read_scope is advisory, not an OS-enforced boundary, so a copied workspace
    containing keys or model/client session stores is unsafe to hand to them.
    """

    result: dict[str, Any] = {
        "kind": "read_surface",
        "adapter": str(provider.get("adapter") or ""),
        "ok": False,
        "available": False,
        "classification": "",
        "detail": "",
        "workspace": str(workspace),
        "allow_sensitive": allow_sensitive,
        "allow_source": allow_source,
        "scanned_files": 0,
        "findings": [],
        "truncated": False,
    }
    if not workspace.exists():
        result["classification"] = "workspace_missing"
        result["detail"] = f"workspace does not exist: {workspace}"
        return result
    if not workspace.is_dir():
        result["classification"] = "workspace_not_directory"
        result["detail"] = f"workspace is not a directory: {workspace}"
        return result

    findings: list[dict[str, str]] = []
    scanned = 0
    workspace = workspace.resolve()
    for current, dirnames, filenames in os.walk(workspace):
        current_path = Path(current)
        rel_dir = safe_relative_path(workspace, current_path)
        kept_dirs: list[str] = []
        for dirname in dirnames:
            rel_child = f"{rel_dir}/{dirname}" if rel_dir else dirname
            if dirname in READ_SURFACE_SKIP_DIRS:
                continue
            reason = sensitive_path_reason(rel_child, is_dir=True)
            if reason:
                append_read_surface_finding(findings, path=rel_child, reason=reason, max_findings=max_findings)
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in filenames:
            if scanned >= max_scanned_files:
                result["truncated"] = True
                break
            scanned += 1
            rel_file = f"{rel_dir}/{filename}" if rel_dir else filename
            reason = sensitive_path_reason(rel_file, is_dir=False)
            if reason:
                append_read_surface_finding(findings, path=rel_file, reason=reason, max_findings=max_findings)
        if result["truncated"]:
            break

    result["scanned_files"] = scanned
    result["findings"] = findings
    if findings:
        if allow_sensitive:
            result["ok"] = True
            result["available"] = True
            result["classification"] = "allowed_sensitive_read_surface"
            result["detail"] = (
                f"operator override allowed {len(findings)} sensitive-looking path(s); "
                f"first={findings[0]['path']}"
            )
            return result
        result["classification"] = "sensitive_read_surface"
        result["detail"] = f"{len(findings)} sensitive-looking path(s) visible to provider; first={findings[0]['path']}"
        return result
    result["ok"] = True
    result["available"] = True
    result["classification"] = "ok"
    result["detail"] = "no sensitive-looking paths detected in provider read surface"
    return result


def resolve_read_surface_policy(config: dict[str, Any], provider: dict[str, Any]) -> dict[str, Any]:
    env_value = os.environ.get("ORCHX_ALLOW_SENSITIVE_READ_SURFACE", "")
    env_decision = parse_bool_override(env_value)
    if env_decision is not None:
        return {
            "allow_sensitive": env_decision,
            "source": "env.ORCHX_ALLOW_SENSITIVE_READ_SURFACE",
        }

    provider_id = str(provider.get("provider_id") or "").strip()
    provider_value = config_get(config, f"worker.providers.{provider_id}.allow_sensitive_read_surface", None) if provider_id else None
    provider_decision = parse_bool_override(provider_value)
    if provider_decision is not None:
        return {
            "allow_sensitive": provider_decision,
            "source": f"worker.providers.{provider_id}.allow_sensitive_read_surface",
        }

    worker_decision = parse_bool_override(config_get(config, "worker.allow_sensitive_read_surface", None))
    if worker_decision is not None:
        return {
            "allow_sensitive": worker_decision,
            "source": "worker.allow_sensitive_read_surface",
        }

    return {"allow_sensitive": False, "source": "default"}


def parse_bool_override(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"1", "true", "yes", "on", "allow", "allowed"}:
        return True
    if text in {"0", "false", "no", "off", "block", "blocked"}:
        return False
    return None


def append_read_surface_finding(findings: list[dict[str, str]], *, path: str, reason: str, max_findings: int) -> None:
    if len(findings) < max_findings:
        findings.append({"path": path, "reason": reason})


def safe_relative_path(root: Path, path: Path) -> str:
    try:
        rel = path.resolve().relative_to(root).as_posix()
        return "" if rel == "." else rel
    except ValueError:
        return path.name


def sensitive_path_reason(path: str, *, is_dir: bool) -> str:
    normalized = str(path or "").replace("\\", "/").strip("/")
    if not normalized:
        return ""
    lowered = normalized.lower()
    parts = [part for part in lowered.split("/") if part]
    if is_dir:
        for index in range(len(parts)):
            candidate = "/".join(parts[index:])
            if candidate in SENSITIVE_READ_DIRS:
                return "sensitive_directory"
        if any(part in SENSITIVE_READ_DIRS for part in parts):
            return "sensitive_directory"
        return ""

    basename = parts[-1] if parts else lowered
    if basename in SENSITIVE_READ_FILENAMES:
        return "sensitive_filename"
    if any(basename.startswith(prefix) for prefix in SENSITIVE_READ_PREFIXES):
        return "sensitive_filename_prefix"
    if basename.endswith(SENSITIVE_READ_SUFFIXES):
        return "sensitive_filename_suffix"
    if basename.endswith("_ed25519") or basename.endswith("-ed25519"):
        return "sensitive_key_name"
    if any(part in SENSITIVE_READ_DIRS for part in parts[:-1]):
        return "inside_sensitive_directory"
    return ""


def run_codex_preflight_probe(
    workspace: Path,
    config: dict[str, Any],
    *,
    provider: dict[str, Any] | None = None,
    mode: str,
    timeout: float,
) -> dict[str, Any]:
    provider = dict(provider or resolve_worker_provider(Path.cwd(), config, override="codex"))
    provider["execution_mode"] = mode
    codex_command = str(provider.get("command") or "codex")
    codex_path = shutil.which(codex_command)
    if not codex_path:
        return {
            "mode": mode,
            "available": False,
            "classification": "codex_missing",
            "detail": f"{codex_command} executable was not found on PATH",
        }

    probe_name = f".orchx_codex_preflight_{mode.replace('-', '_')}_{os.getpid()}_{uuid4().hex}.txt"
    probe_path = workspace / probe_name
    token = f"orchx-codex-preflight:{mode}:{uuid4().hex}"
    prompt = (
        "You are an OrchX execution preflight probe. "
        f"Work only in {workspace}. "
        f"Write the exact token {json.dumps(token)} to the file {json.dumps(probe_name)} and then stop. "
        "Do not edit source files, run tests, or remove the probe file."
    )

    command = build_provider_command(provider, workspace=workspace)

    started_at = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            text=True,
            capture_output=True,
            cwd=workspace,
            timeout=timeout,
            check=False,
        )
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        completed = None
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    elapsed = round(time.monotonic() - started_at, 3)

    if completed is not None:
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        exit_code = completed.returncode
    else:
        exit_code = None

    marker_text = ""
    marker_exists = probe_path.exists()
    marker_matches = False
    if marker_exists:
        try:
            marker_text = probe_path.read_text(encoding="utf-8").strip()
            marker_matches = marker_text == token
        except OSError as exc:
            marker_text = f"<read error: {exc}>"

    cleanup_error = ""
    try:
        probe_path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        cleanup_error = str(exc)

    output_text = "\n".join(part for part in (stdout, stderr) if part)
    classification = classify_preflight_failure(output_text, exit_code, timed_out, marker_matches)
    available = bool(marker_matches and not timed_out)
    return {
        "mode": mode,
        "available": available,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": elapsed,
        "marker_created": marker_exists,
        "marker_matches": marker_matches,
        "classification": "ok" if available else classification,
        "detail": "codex wrote the expected marker" if available else summarize_probe_detail(output_text, marker_text),
        "cleanup_error": cleanup_error,
        "command": shlex.join(command[:-1] + ["-"]),
        "output_tail": tail_text(output_text, 2000),
    }


def call_codex_preflight_probe(
    workspace: Path,
    config: dict[str, Any],
    *,
    provider: dict[str, Any],
    mode: str,
    timeout: float,
) -> dict[str, Any]:
    """Call the Codex probe while keeping older monkeypatched tests compatible."""

    try:
        return run_codex_preflight_probe(workspace, config, provider=provider, mode=mode, timeout=timeout)
    except TypeError as exc:
        if "provider" not in str(exc):
            raise
        return run_codex_preflight_probe(workspace, config, mode=mode, timeout=timeout)


def run_codex_exec_smoke(
    workspace: Path,
    config: dict[str, Any],
    *,
    timeout: float,
) -> dict[str, Any]:
    """Run a non-mutating Codex exec smoke test for supervisor diagnostics."""

    codex_path = shutil.which("codex")
    if not codex_path:
        return {
            "available": False,
            "classification": "codex_missing",
            "detail": "codex executable was not found on PATH",
            "workspace": str(workspace),
        }

    token = "ORCHX-EXEC-OK"
    prompt = (
        "You are an OrchX connectivity smoke probe. "
        f"Work in {workspace}. "
        f"Reply with exactly {token} and do not run tools or edit files."
    )
    command = ["codex", "exec", "--skip-git-repo-check", "--cd", str(workspace)]

    model = str(config_get(config, "codex.model", "") or "").strip()
    reasoning = str(config_get(config, "codex.reasoning_effort", "") or "").strip()
    if model:
        command.extend(["-m", model])
    if reasoning:
        command.extend(["-c", f"model_reasoning_effort={json.dumps(reasoning)}"])
    command.append("-")

    started_at = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            text=True,
            capture_output=True,
            cwd=workspace,
            timeout=timeout,
            check=False,
        )
        timed_out = False
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        exit_code = completed.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        exit_code = None

    elapsed = round(time.monotonic() - started_at, 3)
    output_text = "\n".join(part for part in (stdout, stderr) if part)
    matched = token in output_text
    classification = classify_exec_smoke_failure(output_text, exit_code, timed_out, matched)
    available = bool(matched and not timed_out)

    return {
        "available": available,
        "workspace": str(workspace),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": elapsed,
        "classification": "ok" if available else classification,
        "detail": "codex exec returned the expected token" if available else summarize_exec_smoke_detail(output_text),
        "command": shlex.join(command[:-1] + ["-"]),
        "output_tail": tail_text(output_text, 2000),
    }


def run_claude_exec_smoke(
    workspace: Path,
    provider: dict[str, Any],
    *,
    boundary: dict[str, Any] | None = None,
    timeout: float,
) -> dict[str, Any]:
    """Run a read-only Claude Code smoke test before marker writes."""

    availability = provider_available(provider)
    if not availability.get("available"):
        return {
            "kind": "read_only_smoke",
            "available": False,
            "classification": availability.get("classification", "claude_missing"),
            "detail": availability.get("detail", "claude executable was not found on PATH"),
            "workspace": str(workspace),
        }

    token = "ORCHX-CLAUDE-EXEC-OK"
    prompt = (
        "You are an OrchX connectivity smoke probe. "
        f"Work in {workspace}. Reply with exactly {token}. "
        "Do not use tools, do not run commands, and do not edit files."
    )
    command = build_provider_preflight_command(provider, workspace=workspace, boundary=boundary)
    started_at = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            text=True,
            capture_output=True,
            cwd=workspace,
            timeout=timeout,
            check=False,
        )
        timed_out = False
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        exit_code = completed.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        exit_code = None

    elapsed = round(time.monotonic() - started_at, 3)
    output_text = "\n".join(part for part in (stdout, stderr) if part)
    matched = token in output_text
    classification = classify_provider_failure(output_text, exit_code, timed_out, matched, adapter="claude")
    return {
        "kind": "read_only_smoke",
        "available": bool(matched and not timed_out),
        "workspace": str(workspace),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": elapsed,
        "classification": "ok" if matched and not timed_out else classification,
        "detail": "claude returned the expected token" if matched and not timed_out else summarize_exec_smoke_detail(output_text),
        "command": shlex.join(command),
        "output_tail": tail_text(output_text, 2000),
    }


def build_provider_preflight_command(
    provider: dict[str, Any],
    *,
    workspace: Path,
    boundary: dict[str, Any] | None = None,
) -> list[str]:
    command = build_provider_command(provider, workspace=workspace)
    boundary = boundary if isinstance(boundary, dict) else {}
    if not boundary.get("jail_enabled"):
        return command
    provider_home = Path(str(boundary.get("provider_home") or ""))
    provider_home.mkdir(parents=True, exist_ok=True)
    executable = shutil.which(command[0]) if command else ""
    executable_paths = [Path(executable)] if executable else []
    return [
        *build_bwrap_prefix(
            workspace=workspace,
            provider_home_path=provider_home,
            executable_paths=executable_paths,
        ),
        *command,
    ]


def run_claude_preflight_probe(
    workspace: Path,
    provider: dict[str, Any],
    *,
    boundary: dict[str, Any] | None = None,
    timeout: float,
) -> dict[str, Any]:
    probe_name = f".orchx_claude_preflight_{os.getpid()}_{int(time.time() * 1000)}.txt"
    probe_path = workspace / probe_name
    token = "orchx preflight ok"
    prompt = (
        f"Create a temporary file named {probe_name} in the current directory containing exactly this single line: {token}\n"
        "Do not change anything else."
    )
    command = build_provider_preflight_command(provider, workspace=workspace, boundary=boundary)
    started_at = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            input=prompt,
            text=True,
            capture_output=True,
            cwd=workspace,
            timeout=timeout,
            check=False,
        )
        timed_out = False
    except subprocess.TimeoutExpired as exc:
        completed = None
        timed_out = True
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    elapsed = round(time.monotonic() - started_at, 3)

    if completed is not None:
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        exit_code = completed.returncode
    else:
        exit_code = None

    marker_text = ""
    marker_exists = probe_path.exists()
    marker_matches = False
    if marker_exists:
        try:
            marker_text = probe_path.read_text(encoding="utf-8").strip()
            marker_matches = marker_text == token
        except OSError as exc:
            marker_text = f"<read error: {exc}>"

    cleanup_error = ""
    try:
        probe_path.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        cleanup_error = str(exc)

    output_text = "\n".join(part for part in (stdout, stderr) if part)
    classification = classify_provider_failure(output_text, exit_code, timed_out, marker_matches, adapter="claude")
    return {
        "kind": "write_marker_probe",
        "available": bool(marker_matches and not timed_out),
        "exit_code": exit_code,
        "timed_out": timed_out,
        "elapsed_seconds": elapsed,
        "marker_created": marker_exists,
        "marker_matches": marker_matches,
        "classification": "ok" if marker_matches and not timed_out else classification,
        "detail": "claude wrote the expected marker" if marker_matches and not timed_out else summarize_probe_detail(output_text, marker_text),
        "cleanup_error": cleanup_error,
        "command": shlex.join(command),
        "output_tail": tail_text(output_text, 2000),
    }


def classify_exec_smoke_failure(output_text: str, exit_code: int | None, timed_out: bool, matched: bool) -> str:
    if matched:
        return "ok"
    if timed_out:
        return "timeout"
    lowered = output_text.lower()
    if "not authenticated" in lowered or "login" in lowered or "auth" in lowered:
        return "auth_unavailable"
    if "model" in lowered and ("not found" in lowered or "unsupported" in lowered or "invalid" in lowered):
        return "model_unavailable"
    if exit_code not in {None, 0}:
        return "codex_exec_failed"
    return "token_missing"


def classify_provider_failure(
    output_text: str,
    exit_code: int | None,
    timed_out: bool,
    matched: bool,
    *,
    adapter: str,
) -> str:
    if matched:
        return "ok"
    if timed_out:
        return "timeout"
    lowered = output_text.lower()
    if any(value in lowered for value in ("usage limit", "rate limit", "quota", "credit balance", "overloaded")):
        return "quota_limited"
    if any(
        value in lowered
        for value in (
            "not authenticated",
            "authentication required",
            "not logged in",
            "please log in",
            "please login",
            "unauthorized",
            "api key required",
            "missing api key",
        )
    ):
        return "auth_unavailable"
    if "permission" in lowered or "approval" in lowered:
        return "permission_unavailable"
    if "model" in lowered and ("not found" in lowered or "unsupported" in lowered or "invalid" in lowered):
        return "model_unavailable"
    if exit_code not in {None, 0}:
        return f"{adapter}_exec_failed"
    return "marker_missing"


def summarize_exec_smoke_detail(output_text: str) -> str:
    stripped = output_text.strip()
    if stripped:
        return tail_text(stripped, 500)
    return "codex exec completed but did not return the expected token"


def classify_preflight_failure(output_text: str, exit_code: int | None, timed_out: bool, marker_matches: bool) -> str:
    if marker_matches:
        return "ok"
    if timed_out:
        return "timeout"
    lowered = output_text.lower()
    if "bwrap:" in lowered or "bubblewrap" in lowered or "failed rtm_newaddr" in lowered:
        return "sandbox_unavailable"
    if "permission denied" in lowered or "operation not permitted" in lowered:
        return "permission_denied"
    if exit_code not in {None, 0}:
        return "codex_exec_failed"
    return "marker_missing"


def summarize_probe_detail(output_text: str, marker_text: str) -> str:
    if marker_text.startswith("<read error:"):
        return marker_text
    stripped = output_text.strip()
    if stripped:
        return tail_text(stripped, 500)
    return "codex completed but did not create the expected marker"


def tail_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


def preflight_decision(result: dict[str, Any]) -> dict[str, Any]:
    workspace_probe = result.get("workspace_probe", {})
    write_scope_probe = result.get("write_scope_probe") or {}
    read_surface_probe = result.get("read_surface_probe") or {}
    provider = result.get("provider") if isinstance(result.get("provider"), dict) else {}
    boundary = result.get("boundary") if isinstance(result.get("boundary"), dict) else {}
    local_probe = result.get("local_provider_probe") if isinstance(result.get("local_provider_probe"), dict) else {}
    adapter = str(provider.get("adapter") or "codex")
    probes = result.get("codex_probes", []) if adapter == "codex" else result.get("provider_probes", [])
    sandbox_probe = next((item for item in probes if item.get("mode") == "sandbox"), None)
    no_sandbox_probe = next((item for item in probes if item.get("mode") == "no-sandbox"), None)
    disabled_probe = result.get("provider_disabled_probe") if isinstance(result.get("provider_disabled_probe"), dict) else {}

    if not workspace_probe.get("writable"):
        return {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": workspace_probe.get("detail") or "workspace is not writable",
        }
    if write_scope_probe and not write_scope_probe.get("ok"):
        return {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": write_scope_probe.get("detail") or "write_scope is not writable",
        }
    if disabled_probe:
        return {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": disabled_probe.get("blocked_reason") or disabled_probe.get("classification") or "provider disabled",
        }
    review_only = bool(boundary and boundary.get("can_sync_back") is False)
    if read_surface_probe and not read_surface_probe.get("ok"):
        return {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": read_surface_probe.get("detail") or "provider read surface is unsafe",
        }
    if local_probe and not local_probe.get("available"):
        return {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": local_probe.get("blocked_reason") or local_probe.get("classification") or "local provider unavailable",
        }
    if adapter == "claude":
        failed = next((item for item in probes if not item.get("available")), None)
        if failed:
            classification = str(failed.get("classification") or "provider_unavailable")
            return {
                "status": "infrastructure_blocked",
                "recommended_mode": "",
                "reason": f"Claude worker provider unavailable: {classification}",
            }
        if probes:
            if review_only:
                return {
                    "status": "ok_review_only",
                    "recommended_mode": "",
                    "reason": boundary.get("reason") or "Claude worker provider is available in review-only mode",
                }
            return {"status": "ok", "recommended_mode": "", "reason": "Claude worker provider is available"}
        return {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": "no Claude provider preflight probe was run",
        }

    if sandbox_probe and sandbox_probe.get("available"):
        if review_only:
            return {
                "status": "ok_review_only",
                "recommended_mode": "sandbox",
                "reason": boundary.get("reason") or "provider is available in review-only mode",
            }
        return {"status": "ok", "recommended_mode": "sandbox", "reason": "sandbox Codex execution is available"}
    if no_sandbox_probe and no_sandbox_probe.get("available"):
        if review_only:
            return {
                "status": "ok_review_only",
                "recommended_mode": "no-sandbox",
                "reason": boundary.get("reason") or "provider is available in review-only mode",
            }
        return {
            "status": "ok_with_no_sandbox",
            "recommended_mode": "no-sandbox",
            "reason": "sandbox is unavailable but trusted no-sandbox Codex execution works",
        }
    if sandbox_probe and sandbox_probe.get("classification") == "sandbox_unavailable":
        return {
            "status": "infrastructure_blocked",
            "recommended_mode": "",
            "reason": "sandbox Codex execution failed before commands could run",
        }
    return {
        "status": "infrastructure_blocked",
        "recommended_mode": "",
        "reason": "no usable Codex execution mode was proven",
    }


def print_preflight_result(result: dict[str, Any]) -> None:
    decision = result.get("decision", {})
    provider = result.get("provider") if isinstance(result.get("provider"), dict) else {}
    workspace_probe = result.get("workspace_probe", {})
    write_scope_probe = result.get("write_scope_probe")
    read_surface_probe = result.get("read_surface_probe")
    local_provider_probe = result.get("local_provider_probe")
    if provider:
        print(
            "provider: {provider_id} adapter={adapter} model={model} enabled={enabled}".format(
                provider_id=provider.get("provider_id", ""),
                adapter=provider.get("adapter", ""),
                model=provider.get("model", ""),
                enabled=provider.get("enabled", True),
            )
        )
        if provider.get("disabled_reason"):
            print(f"  disabled_reason: {provider.get('disabled_reason')}")
    print(f"workspace: {result.get('workspace', '')}")
    print(f"workspace_writable: {workspace_probe.get('writable', False)} ({workspace_probe.get('classification', '')})")
    if write_scope_probe:
        print(f"write_scope_ok: {write_scope_probe.get('ok', False)} ({write_scope_probe.get('classification', '')})")
        detail = str(write_scope_probe.get("detail") or "").strip()
        if detail:
            print(f"  detail: {detail}")
    if read_surface_probe:
        print(f"read_surface_ok: {read_surface_probe.get('ok', False)} ({read_surface_probe.get('classification', '')})")
        if read_surface_probe.get("allow_sensitive"):
            print(f"  allow_sensitive: true ({read_surface_probe.get('allow_source', '')})")
        detail = str(read_surface_probe.get("detail") or "").strip()
        if detail:
            print(f"  detail: {detail}")
        findings = read_surface_probe.get("findings") if isinstance(read_surface_probe.get("findings"), list) else []
        for finding in findings[:5]:
            if isinstance(finding, dict):
                print(f"  finding: {finding.get('reason', '')} {finding.get('path', '')}")
    if isinstance(local_provider_probe, dict) and local_provider_probe:
        print(
            "local_provider_probe: available={available} classification={classification}".format(
                available=local_provider_probe.get("available", False),
                classification=local_provider_probe.get("classification", ""),
            )
        )
        detail = str(local_provider_probe.get("detail") or "").strip()
        if detail:
            print(f"  detail: {detail.splitlines()[-1] if detail.splitlines() else detail}")
    for probe in result.get("codex_probes", []):
        skipped = " skipped" if probe.get("skipped") else ""
        print(
            "codex_{mode}: available={available}{skipped} classification={classification}".format(
                mode=probe.get("mode", ""),
                available=probe.get("available", False),
                skipped=skipped,
                classification=probe.get("classification", ""),
            )
        )
        detail = str(probe.get("detail") or "").strip()
        if detail:
            print(f"  detail: {detail.splitlines()[-1] if detail.splitlines() else detail}")
    for probe in result.get("provider_probes", []):
        if probe in result.get("codex_probes", []):
            continue
        print(
            "provider_probe[{kind}]: available={available} classification={classification}".format(
                kind=probe.get("kind", "probe"),
                available=probe.get("available", False),
                classification=probe.get("classification", ""),
            )
        )
        detail = str(probe.get("detail") or "").strip()
        if detail:
            print(f"  detail: {detail.splitlines()[-1] if detail.splitlines() else detail}")
    print(f"decision: {decision.get('status', '')}")
    if decision.get("recommended_mode"):
        print(f"recommended_mode: {decision.get('recommended_mode')}")
    if decision.get("reason"):
        print(f"reason: {decision.get('reason')}")


def inspect_local_codex() -> dict[str, Any]:
    codex_home = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))
    config_path = codex_home / "config.toml"
    info = parse_codex_config(config_path)
    info["codex_path"] = shutil.which("codex") or ""
    info["version"] = run_capture(["codex", "--version"]) if info["codex_path"] else ""
    info["model_cache"] = inspect_codex_model_cache(codex_home / "models_cache.json")
    return info


def inspect_codex_model_cache(path: Path) -> dict[str, Any]:
    """Detect external Codex cache schema drift without modifying the cache."""

    if not path.exists():
        return {
            "status": "unavailable",
            "non_blocking": True,
            "external_action_required": False,
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "status": "invalid",
            "non_blocking": True,
            "external_action_required": True,
            "diagnostic": "Codex CLI model cache is unreadable; refresh or upgrade Codex externally.",
        }
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return {
            "status": "incompatible",
            "non_blocking": True,
            "external_action_required": True,
            "diagnostic": "Codex CLI model cache has no models list; refresh or upgrade Codex externally.",
        }
    missing = [
        str(item.get("slug") or "<unknown>")
        for item in models
        if isinstance(item, dict) and "supports_reasoning_summaries" not in item
    ]
    return {
        "status": "compatible" if not missing else "incompatible",
        "non_blocking": True,
        "external_action_required": bool(missing),
        "model_count": len([item for item in models if isinstance(item, dict)]),
        "missing_supports_reasoning_summaries": missing,
        "diagnostic": (
            ""
            if not missing
            else "External Codex CLI cache schema lacks supports_reasoning_summaries; upgrade or refresh Codex."
        ),
    }


def inspect_remote_codex(host: str, ssh_opts: list[str]) -> dict[str, Any]:
    remote_script = (
        "set -eu; "
        "printf 'codex_path='; command -v codex || true; "
        "printf 'version='; codex --version 2>/dev/null || true; "
        "config=\"${CODEX_HOME:-$HOME/.codex}/config.toml\"; "
        "printf 'config_path=%s\\n' \"$config\"; "
        "if [ -f \"$config\" ]; then "
        "awk '/^(model|model_reasoning_effort)[[:space:]]*=/{print}' \"$config\"; "
        "fi"
    )
    command = ["ssh", *ssh_opts, host, remote_script]
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    info = {"exit_code": completed.returncode}
    if completed.stderr.strip():
        info["stderr"] = completed.stderr.strip()
    for line in completed.stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"')
        if key == "model_reasoning_effort":
            info["reasoning_effort"] = value
        else:
            info[key] = value
    return info


def parse_codex_config(path: Path) -> dict[str, Any]:
    result: dict[str, Any] = {"config_path": str(path), "model": "", "reasoning_effort": ""}
    if not path.exists():
        return result
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return result
    result["model"] = data.get("model", "")
    result["reasoning_effort"] = data.get("model_reasoning_effort", data.get("reasoning_effort", ""))
    return result


def strict_matches(result: dict[str, Any]) -> bool:
    configured = result.get("configured", {})
    expected_model = str(configured.get("model", ""))
    expected_effort = str(configured.get("reasoning_effort", ""))
    for label in ("local", "remote"):
        inspected = result.get(label)
        if not inspected:
            continue
        if inspected.get("exit_code") not in {None, 0}:
            return False
        if expected_model and inspected.get("model") != expected_model:
            return False
        if expected_effort and inspected.get("reasoning_effort") != expected_effort:
            return False
    return True


def print_codex_report(label: str, info: dict[str, Any]) -> None:
    print(f"[{label}]")
    for key in ("version", "codex_path", "config_path", "model", "reasoning_effort", "exit_code", "stderr"):
        if key in info and info[key] not in {None, ""}:
            print(f"  {key}: {info[key]}")
    cache = info.get("model_cache") if isinstance(info.get("model_cache"), dict) else {}
    if cache:
        print(f"  model_cache.status: {cache.get('status', '')}")
        if cache.get("diagnostic"):
            print(f"  model_cache.diagnostic: {cache.get('diagnostic')}")
