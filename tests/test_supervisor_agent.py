import json
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.cli import main  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402
from orchx.supervision.supervisor_agent import (  # noqa: E402
    SupervisorPolicy,
    backup_path_should_exclude,
    build_evidence_digest,
    build_supervisor_checkpoint,
    create_source_backup,
    request_supervisor_stop,
    resolve_supervisor_policy,
    supervisor_status,
    supervisor_completion_status,
)


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[logging]",
                'dir = "state/logs"',
                "[workspace]",
                'root = "workspace"',
                'target = "."',
                "[shadow]",
                'root = "state/shadow"',
                'index_file = "index.json"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "missions").mkdir(exist_ok=True)
    (root / "missions/sprint-1-test.md").write_text("# Test\n", encoding="utf-8")


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    (root / "state").mkdir(exist_ok=True)
    (root / "state/tasks.json").write_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2), encoding="utf-8")


def run_git(repo: Path, *args: str) -> None:
    completed = subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], text=True, capture_output=True, check=True)
    run_git(repo, "config", "user.email", "orchx-test@example.com")
    run_git(repo, "config", "user.name", "OrchX Test")


def test_supervisor_policy_resolves_conservative_defaults() -> None:
    careful = resolve_supervisor_policy("careful")
    aggressive = resolve_supervisor_policy("aggressive", budget_hours=2, parallel=4, main_worktree_verification="off")

    assert careful.accept_blocked is False
    assert careful.require_browser_screenshots is True
    assert careful.auto_checkpoint is False
    assert aggressive.max_hours == 2
    assert aggressive.parallel == 4
    assert aggressive.main_worktree_verification is False


def test_supervisor_stop_request_carries_structured_fence(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "task-a": {"status": "running", "attempt": 2},
            "task-b": {"status": "ready", "attempt": 1},
        },
    )
    supervisor_dir = tmp_path / "state/supervisor"
    (supervisor_dir / "runs").mkdir(parents=True)
    latest = {
        "run_id": "supervisor-1",
        "status": "running",
        "pid": 999999,
        "task_ids": ["task-a", "task-b"],
    }
    (supervisor_dir / "latest.json").write_text(json.dumps(latest), encoding="utf-8")

    payload = request_supervisor_stop(tmp_path, load_config(tmp_path), reason="test")

    assert payload["request_id"].startswith("supervisor-stop-")
    assert payload["run_id"] == "supervisor-1"
    assert payload["task_ids"] == ["task-a", "task-b"]
    assert payload["attempts"] == {"task-a": 2, "task-b": 1}
    assert payload["consumed_at"] == ""


def test_supervisor_status_persists_dead_pid_stale_state(tmp_path: Path) -> None:
    write_config(tmp_path)
    supervisor_dir = tmp_path / "state/supervisor"
    runs_dir = supervisor_dir / "runs"
    runs_dir.mkdir(parents=True)
    latest = {
        "run_id": "supervisor-1",
        "status": "running",
        "pid": 999999,
        "started_at": "2026-05-24T00:00:00+00:00",
    }
    (supervisor_dir / "latest.json").write_text(json.dumps(latest), encoding="utf-8")
    (runs_dir / "supervisor-1.json").write_text(json.dumps(latest), encoding="utf-8")

    status = supervisor_status(tmp_path, load_config(tmp_path))
    persisted = json.loads((supervisor_dir / "latest.json").read_text(encoding="utf-8"))

    assert status["status"] == "stopped"
    assert status["pid_running"] is False
    assert persisted["stale_reason"] == "pid_not_running"
    assert persisted["finished_at"]


def test_evidence_digest_keeps_blocked_clipboard_from_verified_success(tmp_path: Path) -> None:
    write_config(tmp_path)
    tasks = {
        "clipboard-gate": {
            "status": "blocked",
            "verify_status": "blocked_environment_recorded",
            "lane": "browser-verifier",
            "acceptance": ["browser screenshot evidence required"],
            "evidence": ["blocked-no-provider; screenshot=/tmp/clipboard.png"],
            "blocked_reason": "no external clipboard provider",
        }
    }
    digest = build_evidence_digest(
        tmp_path,
        load_config(tmp_path),
        tasks,
        ["clipboard-gate"],
        {"waves": [], "status": "completed"},
    )
    status = supervisor_completion_status(
        SupervisorPolicy(),
        {"status": "completed"},
        digest,
        {"status": "skipped"},
    )

    assert digest["status"] == "incomplete"
    assert digest["tasks"][0]["has_screenshot"] is True
    assert digest["tasks"][0]["completion_ok"] is False
    assert status == "needs_attention"


def test_supervisor_policy_requires_browser_artifact_for_browser_tasks(tmp_path: Path) -> None:
    write_config(tmp_path)
    tasks = {
        "browser-gate": {
            "status": "verified",
            "verify_status": "verified",
            "lane": "browser-verifier",
            "acceptance": ["browser click verification with screenshots"],
            "evidence": ["worker: npm run build -> passed"],
        }
    }
    digest = build_evidence_digest(tmp_path, load_config(tmp_path), tasks, ["browser-gate"], {"waves": []})

    status = supervisor_completion_status(
        SupervisorPolicy(require_browser_screenshots=True),
        {"status": "completed"},
        digest,
        {"status": "skipped"},
    )

    assert digest["status"] == "ok"
    assert digest["tasks"][0]["browser_evidence_required"] is True
    assert digest["tasks"][0]["has_screenshot"] is False
    assert status == "needs_attention"


def test_supervisor_checkpoint_refuses_uncovered_dirty_files(tmp_path: Path) -> None:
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
            "verified": {
                "status": "verified",
                "verify_status": "verified",
                "write_scope": ["backend/app.py"],
                "evidence": ["pytest -q -> passed"],
            }
        },
    )

    payload = build_supervisor_checkpoint(tmp_path, load_config(tmp_path), [], message="checkpoint")

    assert payload["status"] == "blocked"
    assert payload["plan"]["summary"]["covered_files"] == 1
    assert payload["plan"]["summary"]["uncovered_files"] == 1


def test_source_backup_excludes_dependencies_logs_runtime_and_media(tmp_path: Path) -> None:
    write_config(tmp_path)
    source = tmp_path / "workspace"
    (source / "src").mkdir(parents=True)
    (source / "src/app.py").write_text("print('ok')\n", encoding="utf-8")
    (source / "node_modules/pkg").mkdir(parents=True)
    (source / "node_modules/pkg/index.js").write_text("x\n", encoding="utf-8")
    (source / "dist").mkdir()
    (source / "dist/app.js").write_text("x\n", encoding="utf-8")
    (source / ".e2e").mkdir()
    (source / ".e2e/screen.png").write_text("x\n", encoding="utf-8")
    (source / "app-backend/storage/internal").mkdir(parents=True)
    (source / "app-backend/storage/internal/state.json").write_text("x\n", encoding="utf-8")
    (source / "app-backend/storage/system/media/audio").mkdir(parents=True)
    (source / "app-backend/storage/system/media/audio/song.wav").write_text("x\n", encoding="utf-8")

    payload = create_source_backup(tmp_path, load_config(tmp_path), profile="test")

    assert payload["status"] == "created"
    assert payload["excluded_path_check"] == "passed"
    with tarfile.open(payload["path"], "r:gz") as tar:
        names = tar.getnames()
    assert "workspace/src/app.py" in names
    assert not any("node_modules" in name for name in names)
    assert not any("/dist/" in name for name in names)
    assert not any("/.e2e/" in name for name in names)
    assert not any("storage/internal" in name for name in names)
    assert not any("storage/system/media" in name for name in names)
    assert backup_path_should_exclude(Path("app-backend/storage/tmp/run.json")) is True


def test_cli_supervisor_run_wraps_autopilot_and_writes_report(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir(exist_ok=True)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "write_scope": ["README.md"],
                "evidence": ["worker: pytest -q -> 1 passed"],
                "affected_tests": ["pytest -q"],
                "depends_on": [],
            }
        },
    )
    (tmp_path / "state/logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/logs/worker-sample.log").write_text("pytest -q -> 1 passed\n", encoding="utf-8")

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "supervisor",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--main-worktree-verification",
            "off",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert payload["status"] == "needs_attention"
    assert payload["autopilot"]["stop_reason"] == "awaiting_supervisor_approval"
    assert payload["evidence_digest"]["status"] == "incomplete"
    assert Path(payload["report_path"]).exists()
    assert Path(tmp_path / "state/supervisor/latest.json").exists()


def test_cli_supervisor_run_persists_stop_on_none_policy(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    (tmp_path / "workspace").mkdir(exist_ok=True)
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "review",
                "verify_status": "pending",
                "owner": "worker-sample",
                "write_scope": ["README.md"],
                "evidence": ["worker: pytest -q -> 1 passed"],
                "affected_tests": ["pytest -q"],
                "depends_on": [],
            }
        },
    )
    (tmp_path / "state/logs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/logs/worker-sample.log").write_text("pytest -q -> 1 passed\n", encoding="utf-8")

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "supervisor",
            "run",
            "--task-id",
            "sample",
            "--verification",
            "audit-only",
            "--main-worktree-verification",
            "off",
            "--max-waves",
            "1",
            "--interval",
            "0",
            "--stop-on",
            "none",
            "--git-cadence",
            "per-task",
            "--completion-policy",
            "residual-tasks",
            "--no-click-verifier",
            "--no-reuse-probe",
            "--shadow-refresh",
            "off",
            "--json",
        ]
    )

    payload = json.loads(capsys.readouterr().out)
    latest = json.loads((tmp_path / "state/supervisor/latest.json").read_text(encoding="utf-8"))
    report_text = Path(payload["report_path"]).read_text(encoding="utf-8")

    assert exit_code == 1
    assert payload["status"] == "needs_attention"
    assert payload["autopilot"]["stop_reason"] == "awaiting_supervisor_approval"
    assert payload["policy"]["stop_on"] == "none"
    assert latest["policy"]["stop_on"] == "none"
    assert payload["longrun"]["git_cadence"] == "per-task"
    assert payload["longrun"]["completion_policy"] == "residual-tasks"
    assert latest["longrun"]["git_cadence"] == "per-task"
    assert latest["longrun"]["completion_policy"] == "residual-tasks"
    assert "`none`" in report_text
    assert "completion_policy=`residual-tasks`" in report_text
