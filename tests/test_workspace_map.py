import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.config.workspace_map import git_snapshot, workspace_repo_map  # noqa: E402


def run_git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=True)


def test_ignored_subtree_is_not_reported_as_parent_git_repo(tmp_path: Path) -> None:
    run_git(tmp_path, "init")
    run_git(tmp_path, "config", "user.email", "orchx-test@example.invalid")
    run_git(tmp_path, "config", "user.name", "OrchX Test")
    (tmp_path / ".gitignore").write_text("projects/\n", encoding="utf-8")
    run_git(tmp_path, "add", ".gitignore")
    run_git(tmp_path, "commit", "-m", "base")
    target = tmp_path / "projects" / "demo-current"
    target.mkdir(parents=True)
    (target / "README.md").write_text("ignored target\n", encoding="utf-8")

    snapshot = git_snapshot(target, label="demo-current")
    repo_map = workspace_repo_map(target)

    assert snapshot["status"] == "unavailable"
    assert snapshot["reason"] == "no_git_repository_found"
    assert repo_map["repository_count"] == 0
    assert repo_map["target_is_git_repo"] is False
