import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.supervision.checkpoint import build_checkpoint_plan, commit_checkpoint_plan, load_tasks  # noqa: E402
from orchx.cli import main  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def run_git(repo: Path, *args: str) -> None:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", str(repo)], text=True, capture_output=True, check=True)
    run_git(repo, "config", "user.email", "orchx-test@example.com")
    run_git(repo, "config", "user.name", "OrchX Test")


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    (root / "state").mkdir()
    (root / "state/tasks.json").write_text(json.dumps({"tasks": tasks}), encoding="utf-8")


def test_checkpoint_plan_maps_dirty_files_to_verified_write_scope(tmp_path: Path) -> None:
    write_config(tmp_path)
    repo = tmp_path / "workspace/backend"
    init_repo(repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "add", "app.py")
    run_git(repo, "commit", "-m", "initial")

    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "new.py").write_text("from app import VALUE\n", encoding="utf-8")
    (repo / "outside.py").write_text("OTHER = 1\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "verified-slice": {
                "status": "verified",
                "verify_status": "pass",
                "write_scope": ["backend/app.py", "backend/new.py"],
                "evidence": ["pytest -q tests/test_backend.py: passed"],
            }
        },
    )

    plan = build_checkpoint_plan(tmp_path, load_config(tmp_path), load_tasks(tmp_path), task_ids=[])
    repo_plan = plan["repositories"][0]

    assert plan["summary"]["changed_files"] == 3
    assert {entry["repo_path"] for entry in repo_plan["covered"]} == {"app.py", "new.py"}
    assert {entry["repo_path"] for entry in repo_plan["uncovered"]} == {"outside.py"}
    assert repo_plan["covered"][0]["task_ids"] == ["verified-slice"]
    assert plan["summary"]["checkpoint_ready"] is False


def test_checkpoint_commit_dry_run_uses_only_covered_files(tmp_path: Path) -> None:
    write_config(tmp_path)
    repo = tmp_path / "workspace/backend"
    init_repo(repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "add", "app.py")
    run_git(repo, "commit", "-m", "initial")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "verified-slice": {
                "status": "verified",
                "verify_status": "verified",
                "write_scope": ["backend/app.py"],
                "evidence": ["pytest -q: passed"],
            }
        },
    )

    plan = build_checkpoint_plan(tmp_path, load_config(tmp_path), load_tasks(tmp_path))
    results = commit_checkpoint_plan(plan, message="checkpoint: verified slice", dry_run=True)

    assert len(results) == 1
    assert results[0].status == "dry_run"
    assert results[0].files == ("app.py",)


def test_checkpoint_plan_does_not_let_old_verified_scope_claim_active_task_files(tmp_path: Path) -> None:
    write_config(tmp_path)
    repo = tmp_path / "workspace/backend"
    init_repo(repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "add", "app.py")
    run_git(repo, "commit", "-m", "initial")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "old-verified": {
                "status": "verified",
                "verify_status": "verified",
                "write_scope": ["backend/app.py"],
                "evidence": ["previous checkpoint passed"],
            },
            "current-worker": {
                "status": "in_progress",
                "verify_status": "pending",
                "write_scope": ["backend/app.py"],
            },
        },
    )

    plan = build_checkpoint_plan(tmp_path, load_config(tmp_path), load_tasks(tmp_path))
    repo_plan = plan["repositories"][0]

    assert plan["summary"]["covered_files"] == 0
    assert plan["summary"]["active_blocked_files"] == 1
    assert plan["summary"]["checkpoint_ready"] is False
    assert repo_plan["active_blocked"][0]["repo_path"] == "app.py"
    assert repo_plan["active_blocked"][0]["task_ids"] == ["old-verified"]
    assert repo_plan["active_blocked"][0]["active_task_ids"] == ["current-worker"]


def test_checkpoint_plan_ignores_unstarted_ready_task_scope(tmp_path: Path) -> None:
    write_config(tmp_path)
    repo = tmp_path / "workspace/backend"
    init_repo(repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "add", "app.py")
    run_git(repo, "commit", "-m", "initial")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "just-verified": {
                "status": "verified",
                "verify_status": "verified",
                "write_scope": ["backend/app.py"],
                "evidence": ["current checkpoint passed"],
            },
            "next-ready": {
                "status": "ready",
                "verify_status": "pending",
                "write_scope": ["backend/app.py"],
            },
        },
    )

    plan = build_checkpoint_plan(tmp_path, load_config(tmp_path), load_tasks(tmp_path))

    assert plan["summary"]["covered_files"] == 1
    assert plan["summary"]["active_blocked_files"] == 0
    assert plan["summary"]["checkpoint_ready"] is True


def test_checkpoint_plan_expands_untracked_directory_to_exact_files(tmp_path: Path) -> None:
    write_config(tmp_path)
    init_repo(tmp_path / "workspace")
    nested = tmp_path / "workspace/docs/new"
    nested.mkdir(parents=True)
    (nested / "owned.md").write_text("owned\n", encoding="utf-8")
    (nested / "other.md").write_text("other\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "verified": {
                "status": "verified",
                "verify_status": "verified",
                "evidence": ["checked"],
                "write_scope": ["docs/new/owned.md"],
            }
        },
    )

    plan = build_checkpoint_plan(tmp_path, load_config(tmp_path), load_tasks(tmp_path))
    repo = plan["repositories"][0]

    assert [item["repo_path"] for item in repo["covered"]] == ["docs/new/owned.md"]
    assert [item["repo_path"] for item in repo["uncovered"]] == ["docs/new/other.md"]


def test_cli_checkpoint_status_reports_uncovered_dirty_files(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    repo = tmp_path / "workspace/backend"
    init_repo(repo)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    run_git(repo, "add", "app.py")
    run_git(repo, "commit", "-m", "initial")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "scratch.py").write_text("SCRATCH = 1\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "verified-slice": {
                "status": "verified",
                "verify_status": "pass",
                "write_scope": ["backend/app.py"],
                "evidence": ["pytest -q: passed"],
            }
        },
    )

    exit_code = main(["--root", str(tmp_path), "checkpoint", "status", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["summary"]["covered_files"] == 1
    assert payload["summary"]["uncovered_files"] == 1
