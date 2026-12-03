"""Project registration and workspace inspection for the OrchX monitor."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from orchx.shared.common import config_get, safe_name


REGISTRY_FILE = "monitor-projects.json"
MAX_FS_ENTRIES = 200


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def now_compact() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def managed_projects_dir(root: Path) -> Path:
    return root / "projects" / "orchx-managed"


def project_registry_path(root: Path, config: dict[str, Any] | None = None) -> Path:
    state_dir = root / str(config_get(config or {}, "orchx.state_dir", "state"))
    return state_dir / REGISTRY_FILE


def read_project_registry(root: Path, config: dict[str, Any] | None = None) -> list[dict[str, str]]:
    path = project_registry_path(root, config)
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    items = payload.get("projects") if isinstance(payload, dict) else []
    if not isinstance(items, list):
        return []
    out: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        root_text = str(item.get("root") or "").strip()
        project_id = safe_project_slug(str(item.get("id") or ""))
        if root_text and project_id:
            out.append({
                "id": project_id,
                "label": str(item.get("label") or project_id),
                "root": root_text,
                "workspace_path": str(item.get("workspace_path") or ""),
                "created_at": str(item.get("created_at") or ""),
            })
    return out


def write_project_registry(root: Path, config: dict[str, Any], projects: list[dict[str, str]]) -> Path:
    path = project_registry_path(root, config)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": now_iso(),
        "projects": projects,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def safe_project_slug(value: str) -> str:
    text = safe_name(str(value or "").strip().lower().replace(" ", "-"))
    while "--" in text:
        text = text.replace("--", "-")
    return text.strip("._-")


def unique_registry_id(existing: list[dict[str, str]], wanted: str) -> str:
    base = safe_project_slug(wanted) or "managed-project"
    used = {str(item.get("id") or "") for item in existing}
    if base not in used:
        return base
    index = 2
    while f"{base}-{index}" in used:
        index += 1
    return f"{base}-{index}"


def list_local_directory(path_text: str | None) -> dict[str, Any]:
    path = Path(path_text or str(Path.home())).expanduser().resolve()
    if not path.exists():
        raise ValueError(f"path does not exist: {path}")
    if not path.is_dir():
        raise ValueError(f"path is not a directory: {path}")

    entries = []
    try:
        children = sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower()))
    except OSError as exc:
        raise ValueError(str(exc)) from exc
    for child in children[:MAX_FS_ENTRIES]:
        entries.append({
            "name": child.name,
            "path": str(child),
            "is_dir": child.is_dir(),
            "is_hidden": child.name.startswith("."),
        })
    return {
        "path": str(path),
        "parent": str(path.parent) if path.parent != path else "",
        "entries": entries,
        "truncated": len(children) > MAX_FS_ENTRIES,
    }


def inspect_workspace(path_text: str) -> dict[str, Any]:
    workspace = Path(path_text or "").expanduser().resolve()
    if not workspace.exists():
        raise ValueError(f"workspace does not exist: {workspace}")
    if not workspace.is_dir():
        raise ValueError(f"workspace is not a directory: {workspace}")

    git = inspect_git(workspace)
    stacks = detect_stacks(workspace)
    tests = detect_test_commands(workspace, stacks)
    docs = detect_docs(workspace)
    risks = []
    if not git["is_repo"]:
        risks.append("non_git_workspace: isolated worker worktrees require a git repository")
    elif git["dirty"]:
        risks.append("dirty_worktree: review existing changes before long-running automation")
    if not tests:
        risks.append("no_test_command_detected: architect proposals will need explicit acceptance checks")

    return {
        "workspace_path": str(workspace),
        "workspace_name": workspace.name,
        "git": git,
        "stacks": stacks,
        "suggested_tests": tests,
        "key_docs": docs,
        "risks": risks,
        "isolated_worktree_ready": bool(git["is_repo"]),
        "inspected_at": now_iso(),
    }


def inspect_git(workspace: Path) -> dict[str, Any]:
    inside = run_git(workspace, ["rev-parse", "--is-inside-work-tree"])
    if inside["returncode"] != 0 or inside["stdout"].strip() != "true":
        return {"is_repo": False, "root": "", "branch": "", "dirty": False, "status_count": 0}
    root = run_git(workspace, ["rev-parse", "--show-toplevel"])["stdout"].strip()
    branch = run_git(workspace, ["branch", "--show-current"])["stdout"].strip()
    status = run_git(workspace, ["status", "--short"])["stdout"].splitlines()
    return {
        "is_repo": True,
        "root": root,
        "branch": branch or "detached",
        "dirty": bool(status),
        "status_count": len(status),
    }


def run_git(workspace: Path, args: list[str]) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(workspace), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"returncode": 1, "stdout": "", "stderr": str(exc)}
    return {
        "returncode": completed.returncode,
        "stdout": completed.stdout or "",
        "stderr": completed.stderr or "",
    }


def detect_stacks(workspace: Path) -> list[str]:
    markers = {
        "node": ["package.json", "pnpm-lock.yaml", "yarn.lock", "package-lock.json"],
        "python": ["pyproject.toml", "requirements.txt", "setup.py", "Pipfile"],
        "go": ["go.mod"],
        "rust": ["Cargo.toml"],
        "java": ["pom.xml", "build.gradle", "build.gradle.kts"],
        "dotnet": ["*.csproj", "*.sln"],
    }
    stacks = []
    for stack, patterns in markers.items():
        if any(next(workspace.glob(pattern), None) is not None for pattern in patterns):
            stacks.append(stack)
    return stacks


def detect_test_commands(workspace: Path, stacks: list[str]) -> list[str]:
    commands: list[str] = []
    package_json = workspace / "package.json"
    if package_json.exists():
        try:
            payload = json.loads(package_json.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload = {}
        scripts = payload.get("scripts") if isinstance(payload, dict) else {}
        if isinstance(scripts, dict):
            for name in ("test", "lint", "typecheck", "build", "check"):
                if name in scripts:
                    commands.append(f"npm run {name}")
    if "python" in stacks:
        if (workspace / "pyproject.toml").exists() or (workspace / "pytest.ini").exists() or (workspace / "tests").exists():
            commands.append("pytest -q")
    if "go" in stacks:
        commands.append("go test ./...")
    if "rust" in stacks:
        commands.append("cargo test")
    return dedupe(commands)


def detect_docs(workspace: Path) -> list[str]:
    candidates = [
        "AGENTS.md",
        "README.md",
        "README.rst",
        "docs/README.md",
        "docs/ARCHITECTURE.md",
        "docs/IMPLEMENTATION_PLAN.md",
        "docs/TASKS.md",
        "FULL_STACK_AUDIT.md",
    ]
    docs = []
    for item in candidates:
        if (workspace / item).exists():
            docs.append(item)
    return docs


def dedupe(values: list[str]) -> list[str]:
    seen = set()
    out = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def create_managed_project(
    root: Path,
    config: dict[str, Any],
    *,
    workspace_path: str,
    label: str,
    project_id: str = "",
) -> dict[str, Any]:
    inspection = inspect_workspace(workspace_path)
    registry = read_project_registry(root, config)
    workspace = Path(workspace_path).expanduser().resolve()

    for item in registry:
        if Path(item["workspace_path"]).resolve() == workspace:
            return {
                "project": item,
                "inspection": inspection,
                "created": False,
                "root": item["root"],
            }

    wanted = project_id or label or workspace.name
    final_id = unique_registry_id(registry, wanted)
    project_label = str(label or workspace.name).strip() or final_id
    project_root = managed_projects_dir(root) / final_id
    write_managed_project_files(root, project_root, final_id, project_label, workspace, inspection)

    item = {
        "id": final_id,
        "label": project_label,
        "root": str(project_root),
        "workspace_path": str(workspace),
        "created_at": now_iso(),
    }
    registry.append(item)
    write_project_registry(root, config, registry)
    return {
        "project": item,
        "inspection": inspection,
        "created": True,
        "root": str(project_root),
    }


def write_managed_project_files(
    orchx_root: Path,
    project_root: Path,
    project_id: str,
    label: str,
    workspace: Path,
    inspection: dict[str, Any],
) -> None:
    profile_dir = project_root / "profiles" / project_id
    missions_dir = profile_dir / "missions"
    (project_root / "state" / "logs").mkdir(parents=True, exist_ok=True)
    missions_dir.mkdir(parents=True, exist_ok=True)
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "context.md").write_text(format_profile_context(label, inspection), encoding="utf-8")
    (project_root / "config.toml").write_text(
        format_managed_config(orchx_root, project_id, label, workspace),
        encoding="utf-8",
    )


def format_profile_context(label: str, inspection: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"# {label}",
            "",
            "This managed OrchX project was created from the monitor Project Launchpad.",
            "",
            f"- workspace: `{inspection['workspace_path']}`",
            f"- stacks: {', '.join(inspection['stacks']) or 'unknown'}",
            f"- suggested tests: {', '.join(inspection['suggested_tests']) or 'none detected'}",
            f"- isolated worktree ready: {inspection['isolated_worktree_ready']}",
            "",
        ]
    )


def format_managed_config(orchx_root: Path, project_id: str, label: str, workspace: Path) -> str:
    q = json.dumps
    return "\n".join(
        [
            "[orchx]",
            f"name = {q('OrchX Managed Project')}",
            'state_dir = "state"',
            f"missions_dir = {q(f'profiles/{project_id}/missions')}",
            f"self_missions_dir = {q(f'profiles/{project_id}/missions')}",
            f"templates_dir = {q(str((orchx_root / 'templates').resolve()))}",
            f"web_dir = {q(str((orchx_root / 'web').resolve()))}",
            "",
            "[profile]",
            f"id = {q(project_id)}",
            f"dir = {q(f'profiles/{project_id}')}",
            f"name = {q(label)}",
            f"description = {q('Monitor-managed OrchX wrapper project.')}",
            'task_source = "monitor-launchpad"',
            "default_sprint = 1",
            'prompt_context_file = "context.md"',
            "",
            "[workspace]",
            f"name = {q(label)}",
            f"root = {q(str(workspace))}",
            'roots = ["."]',
            'target = "."',
            'reference = "."',
            'contracts = "docs"',
            'runtime_root = "."',
            "",
            "[context]",
            'packs_dir = "state/context-packs"',
            'artifacts_dir = "state/context"',
            'acceptance_dir = "state/acceptance"',
            "",
            "[shadow]",
            'root = "state/shadow"',
            'index_file = "index.json"',
            "auto_refresh = true",
            "max_file_bytes = 120000",
            "max_files = 50000",
            'skip_dirs = [".git", ".venv", "__pycache__", "build", "coverage", "dist", "node_modules", "target", "venv", "state/shadow"]',
            "",
            "[codex]",
            'model = "gpt-5.5"',
            'reasoning_effort = "xhigh"',
            'execution_mode = "no-sandbox"',
            'trust_level = "full-auto"',
            "",
            "[team]",
            "default_workers = 1",
            f"session_name = {q('orchx-' + project_id)}",
            "verify_interval = 60",
            "",
            "[dispatch]",
            "parallel = 3",
            'worker_workspace_mode = "isolated"',
            "isolated_workspace_enabled = true",
            'isolated_workspace_strategy = "auto"',
            'isolated_workspace_root = "state/workspaces"',
            'isolated_workspace_keep = "on_failure"',
            "allow_shared_worktree_parallel = false",
            "lane_limits = {}",
            "",
            "[supervision]",
            "no_write_heartbeat_notice_seconds = 300",
            "",
            "[autopilot]",
            'positioning_docs = ["README.md", "AGENTS.md", "docs/README.md"]',
            "browser_smoke_commands = []",
            "",
            "[autopilot.click_verifier]",
            "enabled = false",
            "commands = []",
            "",
            "[logging]",
            'dir = "state/logs"',
            'level = "info"',
            "",
            "[branches]",
            'pattern = "orchx/worker-{name}"',
            "",
            "[sprint_modules]",
            "sprint_1 = []",
            "",
        ]
    )


def create_goal_file(project_root: Path, project_id: str, *, objective: str, inspection: dict[str, Any]) -> Path:
    missions_dir = project_root / "profiles" / project_id / "missions"
    missions_dir.mkdir(parents=True, exist_ok=True)
    goal_path = missions_dir / f"macro-{now_compact()}-{safe_project_slug(objective)[:36] or 'goal'}.md"
    goal_path.write_text(format_goal_text(objective, inspection), encoding="utf-8")
    return goal_path


def apply_inspection_to_proposal(proposal: dict[str, Any], inspection: dict[str, Any]) -> dict[str, Any]:
    """Attach workspace inspection facts to generated task cards.

    The rule-template architect intentionally stays generic.  Launchpad has
    fresh workspace-specific evidence, so it can safely replace generic default
    verification commands with commands detected from the selected workspace.
    """

    tests = [str(item).strip() for item in inspection.get("suggested_tests") or [] if str(item).strip()]
    if not tests:
        return proposal
    updated = dict(proposal)
    tasks = []
    for item in proposal.get("tasks", []):
        if not isinstance(item, dict):
            continue
        next_item = dict(item)
        task = dict(next_item.get("task") or {})
        task["affected_tests"] = tests
        acceptance = [str(value) for value in task.get("acceptance") or []]
        acceptance.append("Workspace inspection verification commands are reflected in affected_tests.")
        task["acceptance"] = acceptance
        next_item["task"] = task
        tasks.append(next_item)
    updated["tasks"] = tasks
    updated["inspection_applied"] = {
        "suggested_tests": tests,
        "workspace_path": str(inspection.get("workspace_path") or ""),
        "applied_at": now_iso(),
    }
    return updated


def format_goal_text(objective: str, inspection: dict[str, Any]) -> str:
    risks = inspection.get("risks") or []
    tests = inspection.get("suggested_tests") or []
    docs = inspection.get("key_docs") or []
    return "\n".join(
        [
            f"# {objective.strip() or 'Managed Project Iteration'}",
            "",
            "## Macro Task",
            "",
            f"- {objective.strip() or 'Analyze this project and propose the next safe iteration.'}",
            "",
            "## Workspace Inspection",
            "",
            f"workspace: `{inspection.get('workspace_path', '')}`",
            f"stacks: {', '.join(inspection.get('stacks') or []) or 'unknown'}",
            f"git repo: {bool((inspection.get('git') or {}).get('is_repo'))}",
            f"dirty worktree: {bool((inspection.get('git') or {}).get('dirty'))}",
            f"isolated worktree ready: {bool(inspection.get('isolated_worktree_ready'))}",
            "",
            "## Suggested Verification",
            "",
            ", ".join(tests) or "none detected",
            "",
            "## Key Context",
            "",
            ", ".join(docs) or "none detected",
            "",
            "## Risks",
            "",
            ", ".join(risks) or "none detected",
            "",
            "## Planning Instruction",
            "",
            "Generate a small set of medium-grained task cards. Do not start workers from this draft. "
            "Keep write scopes inside the selected workspace. Prefer reusable verification commands "
            "from the inspection report.",
            "",
        ]
    )
