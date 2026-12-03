"""Provider-neutral worker boundary and jail command helpers."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, load_config, repo_root, safe_name
from orchx.execution.worker_provider import provider_public, resolve_worker_provider


HARD_JAIL = "hard_jail"
SOFT_ISOLATED = "soft_isolated"
ADVISORY = "advisory"
SOFT_ISOLATED_REVIEW_ONLY = "soft_isolated_review_only"
BOUNDARY_GRADES = {HARD_JAIL, SOFT_ISOLATED, ADVISORY, SOFT_ISOLATED_REVIEW_ONLY}


def provider_home(root: Path, provider_id: str) -> Path:
    safe = safe_name(provider_id or "provider")
    return root / "state" / "provider-homes" / safe


def resolve_boundary_policy(
    root: Path,
    config: dict[str, Any],
    provider: dict[str, Any],
    *,
    workspace: Path,
) -> dict[str, Any]:
    """Return the boundary grade for this provider launch.

    This is a policy decision, not a prompt.  Non-Codex providers default to a
    real filesystem jail.  If the jail is unavailable, they are review-only so
    a run can still collect observations without being eligible for sync-back.
    """

    provider_id = str(provider.get("provider_id") or provider.get("adapter") or "provider").strip()
    adapter = str(provider.get("adapter") or "").strip().lower()
    provider_role = str(provider.get("role") or "").strip().lower()
    configured = str(
        config_get(config, f"worker.providers.{provider_id}.boundary_grade", "")
        or config_get(config, "worker.boundary.default_grade", "")
        or ""
    ).strip().lower()
    bwrap = shutil.which(str(config_get(config, "worker.boundary.bwrap_command", "bwrap") or "bwrap"))
    home = provider_home(root, provider_id)

    if configured and configured not in BOUNDARY_GRADES:
        configured = ""

    if provider_role == ADVISORY:
        return boundary_record(
            provider=provider,
            workspace=workspace,
            grade=ADVISORY,
            jail_enabled=False,
            jail_available=bool(bwrap),
            provider_home=home,
            reason="provider_role_advisory",
        )

    if adapter == "codex":
        mode = str(provider.get("execution_mode") or "sandbox").strip().lower()
        builtin_sandbox = mode in {"sandbox", "full-auto", ""}
        if configured in {ADVISORY, SOFT_ISOLATED, SOFT_ISOLATED_REVIEW_ONLY}:
            grade = configured
            jail_enabled = False
            reason = f"configured:{grade}"
        elif builtin_sandbox:
            grade = HARD_JAIL
            jail_enabled = False
            reason = "codex_builtin_sandbox"
        elif bwrap:
            grade = HARD_JAIL
            jail_enabled = True
            reason = "bwrap_available_for_codex_no_sandbox"
        else:
            grade = SOFT_ISOLATED_REVIEW_ONLY
            jail_enabled = False
            reason = "codex_no_sandbox_bwrap_missing"
        return boundary_record(
            provider=provider,
            workspace=workspace,
            grade=grade,
            jail_enabled=jail_enabled,
            jail_available=bool(bwrap),
            provider_home=home,
            reason=reason,
        )

    if configured == HARD_JAIL and not bwrap:
        grade = SOFT_ISOLATED_REVIEW_ONLY
        reason = "configured_hard_jail_bwrap_missing"
    elif configured:
        grade = configured
        reason = f"configured:{grade}"
    elif bwrap:
        grade = HARD_JAIL
        reason = "bwrap_available"
    else:
        grade = SOFT_ISOLATED_REVIEW_ONLY
        reason = "bwrap_missing"
    jail_enabled = grade == HARD_JAIL and bool(bwrap)
    return boundary_record(
        provider=provider,
        workspace=workspace,
        grade=grade,
        jail_enabled=jail_enabled,
        jail_available=bool(bwrap),
        provider_home=home,
        reason=reason,
    )


def boundary_record(
    *,
    provider: dict[str, Any],
    workspace: Path,
    grade: str,
    jail_enabled: bool,
    jail_available: bool,
    provider_home: Path,
    reason: str,
) -> dict[str, Any]:
    # A writable transfer is only trustworthy behind a hard boundary.  Softer
    # grades may run for review/evidence collection, but must never sync back.
    review_only = grade != HARD_JAIL
    return {
        "provider": provider_public(provider),
        "boundary_grade": grade,
        "jail_enabled": bool(jail_enabled),
        "jail_available": bool(jail_available),
        "jail_kind": "bwrap" if jail_enabled else "",
        "provider_home": str(provider_home),
        "workspace": str(workspace),
        "can_sync_back": not review_only,
        "review_only": review_only,
        "reason": reason,
    }


def parent_dirs_for(path: Path) -> list[str]:
    resolved = path.resolve(strict=False)
    parts = resolved.parts
    out: list[str] = []
    current = Path(parts[0])
    for part in parts[1:-1]:
        current = current / part
        text = current.as_posix()
        if text and text != "/" and text not in out:
            out.append(text)
    return out


def build_bwrap_prefix(
    *,
    workspace: Path,
    provider_home_path: Path,
    bwrap_command: str = "bwrap",
    executable_paths: list[Path] | None = None,
) -> list[str]:
    """Build a bwrap prefix that hides the real home and binds one workspace rw."""

    workspace = workspace.resolve(strict=False)
    provider_home_path = provider_home_path.resolve(strict=False)
    prefix = [
        bwrap_command,
        "--die-with-parent",
        "--new-session",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--ro-bind-try",
        "/usr",
        "/usr",
        "--ro-bind-try",
        "/bin",
        "/bin",
        "--ro-bind-try",
        "/lib",
        "/lib",
        "--ro-bind-try",
        "/lib64",
        "/lib64",
        "--ro-bind-try",
        "/etc/resolv.conf",
        "/etc/resolv.conf",
        "--ro-bind-try",
        "/etc/ssl",
        "/etc/ssl",
        "--ro-bind-try",
        "/etc/ca-certificates",
        "/etc/ca-certificates",
        "--dir",
        "/home",
        "--dir",
        "/home/orchx",
        "--bind",
        str(provider_home_path),
        "/home/orchx",
        "--setenv",
        "HOME",
        "/home/orchx",
        "--setenv",
        "XDG_CONFIG_HOME",
        "/home/orchx/.config",
        "--setenv",
        "XDG_CACHE_HOME",
        "/home/orchx/.cache",
        "--setenv",
        "XDG_DATA_HOME",
        "/home/orchx/.local/share",
    ]
    for directory in parent_dirs_for(workspace):
        prefix.extend(["--dir", directory])
    for executable in executable_paths or []:
        resolved = executable.resolve(strict=False)
        if str(resolved).startswith(("/usr/", "/bin/", "/lib/", "/lib64/")):
            continue
        for directory in parent_dirs_for(resolved):
            prefix.extend(["--dir", directory])
        prefix.extend(["--ro-bind-try", str(resolved), str(resolved)])
    prefix.extend(["--bind", str(workspace), str(workspace), "--chdir", str(workspace), "--"])
    return prefix


def shell_array_assignment(name: str, values: list[str]) -> str:
    return f"{name}=(" + " ".join(shlex.quote(str(item)) for item in values) + ")"


def shell_assignments(boundary: dict[str, Any]) -> str:
    values = {
        "ORCHX_BOUNDARY_GRADE": boundary.get("boundary_grade", ""),
        "ORCHX_JAIL_ENABLED": "1" if boundary.get("jail_enabled") else "0",
        "ORCHX_JAIL_KIND": boundary.get("jail_kind", ""),
        "ORCHX_PROVIDER_HOME": boundary.get("provider_home", ""),
        "ORCHX_CAN_SYNC_BACK": "1" if boundary.get("can_sync_back") else "0",
        "ORCHX_BOUNDARY_REASON": boundary.get("reason", ""),
    }
    return "\n".join(f"export {key}={shlex.quote(str(value))}" for key, value in values.items())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve OrchX worker boundary policy.")
    parser.add_argument("--root", default=".")
    sub = parser.add_subparsers(dest="command", required=True)

    resolve = sub.add_parser("resolve")
    resolve.add_argument("--task-id", default="")
    resolve.add_argument("--provider", default="")
    resolve.add_argument("--workspace", required=True)
    resolve.add_argument("--shell", action="store_true")

    bwrap = sub.add_parser("bwrap-prefix")
    bwrap.add_argument("--workspace", required=True)
    bwrap.add_argument("--provider-home", required=True)
    bwrap.add_argument("--executable", action="append", default=[])
    bwrap.add_argument("--shell-array", default="")

    args = parser.parse_args(argv)
    root = repo_root(args.root)
    if args.command == "resolve":
        config = load_config(root)
        provider = resolve_worker_provider(root, config, task_id=args.task_id, override=args.provider)
        boundary = resolve_boundary_policy(root, config, provider, workspace=Path(args.workspace))
        Path(str(boundary["provider_home"])).mkdir(parents=True, exist_ok=True)
        print(shell_assignments(boundary) if args.shell else json.dumps(boundary, ensure_ascii=False, indent=2))
        return 0
    prefix = build_bwrap_prefix(
        workspace=Path(args.workspace),
        provider_home_path=Path(args.provider_home),
        executable_paths=[Path(item) for item in args.executable],
    )
    print(shell_array_assignment(args.shell_array, prefix) if args.shell_array else json.dumps(prefix, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
