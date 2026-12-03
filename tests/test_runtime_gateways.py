import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.execution.remote_gateway import blocked_remote_dispatch  # noqa: E402
from orchx.supervision.verification_loop import verify_once  # noqa: E402


def write_repo(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "."',
                "[sprint_modules]",
                'sprint_7 = ["sample"]',
            ]
        ),
        encoding="utf-8",
    )
    (root / "README.md").write_text("fixture\n", encoding="utf-8")
    state = root / "state"
    state.mkdir()
    (state / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "sample": {
                        "status": "review",
                        "verify_status": "pending",
                        "attempt": 3,
                        "affected_tests": [
                            "python -c \"from pathlib import Path; assert Path('README.md').is_file()\""
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )


def test_remote_gateway_fails_closed_without_mutating_task(tmp_path: Path) -> None:
    write_repo(tmp_path)
    before = (tmp_path / "state/tasks.json").read_bytes()

    result = blocked_remote_dispatch(tmp_path, "sample", "7")

    assert result["status"] == "blocked"
    assert result["reason"] == "remote_provider_adapter_required"
    assert (tmp_path / "state/tasks.json").read_bytes() == before


def test_verification_loop_uses_task_command_but_does_not_approve(tmp_path: Path) -> None:
    write_repo(tmp_path)

    result = verify_once(tmp_path, "7", command_timeout=5)
    task = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))[
        "tasks"
    ]["sample"]
    receipt = json.loads(
        (tmp_path / "state/runs/sample/3/verification_receipt.json").read_text(
            encoding="utf-8"
        )
    )

    assert result["status"] == "passed"
    assert receipt["commands"][0]["command"].startswith("python -c ")
    assert receipt["status"] == "passed"
    assert task["status"] == "review"
    assert task["verify_status"] == "pending"
