import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.shared.common import load_config  # noqa: E402
from orchx.monitoring.server import build_project_contexts  # noqa: E402
from orchx.monitoring.project_launchpad import (  # noqa: E402
    apply_inspection_to_proposal,
    create_goal_file,
    create_managed_project,
    inspect_workspace,
    list_local_directory,
    read_project_registry,
)


def write_root_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                'templates_dir = "templates"',
                'web_dir = "web"',
                "[profile]",
                'id = "orchx-test"',
                'name = "OrchX Test"',
                "[workspace]",
                'root = "."',
                'target = "."',
                "[monitor]",
                'auth_required = "auto"',
                "control_enabled = true",
                "",
            ]
        ),
        encoding="utf-8",
    )


def make_node_workspace(path: Path) -> None:
    path.mkdir(parents=True)
    (path / "README.md").write_text("# Demo\n", encoding="utf-8")
    (path / "package.json").write_text(
        json.dumps({"scripts": {"test": "vitest", "build": "vite build"}}),
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)


def test_workspace_inspection_detects_git_stack_and_tests(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    make_node_workspace(workspace)

    inspection = inspect_workspace(str(workspace))

    assert inspection["git"]["is_repo"] is True
    assert inspection["isolated_worktree_ready"] is True
    assert "node" in inspection["stacks"]
    assert inspection["suggested_tests"] == ["npm run test", "npm run build"]
    assert "README.md" in inspection["key_docs"]


def test_workspace_inspection_marks_non_git_as_isolated_precondition(tmp_path: Path) -> None:
    workspace = tmp_path / "plain"
    workspace.mkdir()

    inspection = inspect_workspace(str(workspace))

    assert inspection["git"]["is_repo"] is False
    assert inspection["isolated_worktree_ready"] is False
    assert any("non_git_workspace" in item for item in inspection["risks"])


def test_create_managed_project_persists_registry_and_context(tmp_path: Path) -> None:
    write_root_config(tmp_path)
    workspace = tmp_path / "workspace"
    make_node_workspace(workspace)
    config = load_config(tmp_path)

    result = create_managed_project(
        tmp_path,
        config,
        workspace_path=str(workspace),
        label="Demo Project",
    )

    registry = read_project_registry(tmp_path, config)
    assert result["created"] is True
    assert registry[0]["id"] == result["project"]["id"]
    assert Path(result["root"], "config.toml").exists()

    contexts, _ = build_project_contexts(tmp_path)
    assert result["project"]["id"] in contexts
    context = contexts[result["project"]["id"]]
    assert context.repository.workspace_root_dir() == workspace


def test_create_managed_project_reuses_existing_workspace_registration(tmp_path: Path) -> None:
    write_root_config(tmp_path)
    workspace = tmp_path / "workspace"
    make_node_workspace(workspace)
    config = load_config(tmp_path)

    first = create_managed_project(tmp_path, config, workspace_path=str(workspace), label="Demo")
    second = create_managed_project(tmp_path, config, workspace_path=str(workspace), label="Demo Again")

    assert first["project"]["id"] == second["project"]["id"]
    assert second["created"] is False
    assert len(read_project_registry(tmp_path, config)) == 1


def test_goal_file_contains_inspection_and_does_not_apply_tasks(tmp_path: Path) -> None:
    write_root_config(tmp_path)
    workspace = tmp_path / "workspace"
    make_node_workspace(workspace)
    config = load_config(tmp_path)
    result = create_managed_project(tmp_path, config, workspace_path=str(workspace), label="Demo")
    inspection = result["inspection"]

    goal = create_goal_file(Path(result["root"]), result["project"]["id"], objective="Improve MVP", inspection=inspection)

    text = goal.read_text(encoding="utf-8")
    assert "Improve MVP" in text
    assert "npm run test" in text
    assert not (Path(result["root"]) / "state" / "tasks.json").exists()


def test_apply_inspection_to_proposal_replaces_default_verification_commands() -> None:
    proposal = {
        "tasks": [
            {
                "task_id": "demo",
                "task": {
                    "affected_tests": ["pytest -q"],
                    "acceptance": ["passes"],
                },
            }
        ]
    }
    inspection = {
        "workspace_path": "/tmp/demo",
        "suggested_tests": ["npm run test", "npm run build"],
    }

    updated = apply_inspection_to_proposal(proposal, inspection)

    assert updated["tasks"][0]["task"]["affected_tests"] == ["npm run test", "npm run build"]
    assert updated["inspection_applied"]["workspace_path"] == "/tmp/demo"


def test_local_directory_listing_is_bounded_and_directory_first(tmp_path: Path) -> None:
    (tmp_path / "b-dir").mkdir()
    (tmp_path / "a-file.txt").write_text("x", encoding="utf-8")

    listing = list_local_directory(str(tmp_path))

    assert listing["path"] == str(tmp_path)
    assert listing["entries"][0]["name"] == "b-dir"
    assert listing["entries"][0]["is_dir"] is True
