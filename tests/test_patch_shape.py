import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.cli import main  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402
from orchx.supervision.patch_shape import audit_patch_shape, task_requires_bugfix_receipt  # noqa: E402


def write_config(root: Path, extra: str = "") -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "."',
                "[worker.providers.codex55]",
                'adapter = "codex"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                extra,
                "",
            ]
        ),
        encoding="utf-8",
    )


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state/tasks.json").write_text(json.dumps({"tasks": tasks}, ensure_ascii=False), encoding="utf-8")


def test_provider_brand_branch_allowed_in_adapter_layer(tmp_path: Path) -> None:
    write_config(tmp_path)
    path = tmp_path / "src/orchx/execution/worker_provider.py"
    path.parent.mkdir(parents=True)
    path.write_text('if adapter == "claude":\n    return "ok"\n', encoding="utf-8")

    report = audit_patch_shape(
        tmp_path,
        load_config(tmp_path),
        "task-a",
        {"write_scope": ["src/orchx/execution/worker_provider.py"]},
        changed_paths=["src/orchx/execution/worker_provider.py"],
    )

    assert report["status"] == "ok"


def test_provider_brand_branch_blocks_in_core_planning(tmp_path: Path) -> None:
    write_config(tmp_path)
    path = tmp_path / "src/orchx/planning/router.py"
    path.parent.mkdir(parents=True)
    path.write_text('if provider == "claude":\n    return "special"\n', encoding="utf-8")

    report = audit_patch_shape(
        tmp_path,
        load_config(tmp_path),
        "task-a",
        {"write_scope": ["src/orchx/planning/router.py"]},
        changed_paths=["src/orchx/planning/router.py"],
    )

    assert report["status"] == "blocked"
    assert report["findings"][0]["category"] == "provider_brand_branch_in_core"


def test_business_term_blocks_when_profile_config_denies_it(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[supervisor.patch_shape]",
                'business_terms_deny = ["AcmeCorp"]',
            ]
        ),
    )
    path = tmp_path / "src/orchx/monitoring/view.py"
    path.parent.mkdir(parents=True)
    path.write_text('TITLE = "AcmeCorp dashboard"\n', encoding="utf-8")

    report = audit_patch_shape(
        tmp_path,
        load_config(tmp_path),
        "task-a",
        {"write_scope": ["src/orchx/monitoring/view.py"]},
        changed_paths=["src/orchx/monitoring/view.py"],
    )

    assert report["status"] == "blocked"
    assert report["findings"][0]["category"] == "business_term_in_core"


def test_bugfix_task_missing_receipt_blocks(tmp_path: Path) -> None:
    write_config(tmp_path)
    path = tmp_path / "src/app.py"
    path.parent.mkdir()
    path.write_text("if broken:\n    pass\nelse:\n    pass\n", encoding="utf-8")
    task = {"title": "Fix broken save regression", "write_scope": ["src/app.py"]}

    report = audit_patch_shape(
        tmp_path,
        load_config(tmp_path),
        "fix-task",
        task,
        changed_paths=["src/app.py"],
    )

    assert task_requires_bugfix_receipt(task) is True
    assert report["status"] == "blocked"
    assert any(item["category"] == "bugfix_receipt_missing_or_invalid" for item in report["findings"])


def test_docs_only_task_does_not_treat_product_virtual_home_as_host_leak(tmp_path: Path) -> None:
    write_config(tmp_path)
    path = tmp_path / "docs/evidence.md"
    path.parent.mkdir()
    path.write_text("Do not cite /home/user/.ssh/config here\n", encoding="utf-8")

    report = audit_patch_shape(
        tmp_path,
        load_config(tmp_path),
        "docs-task",
        {"title": "Fix docs note", "write_scope": ["docs/evidence.md"]},
        changed_paths=["docs/evidence.md"],
    )

    assert report["bugfix_receipt_required"] is False
    assert report["status"] == "ok"
    assert report["findings"] == []


def test_docs_only_task_still_blocks_real_host_private_path(tmp_path: Path) -> None:
    write_config(tmp_path)
    path = tmp_path / "docs/evidence.md"
    path.parent.mkdir()
    path.write_text(f"Do not cite {Path.home()}/.ssh/config here\n", encoding="utf-8")

    report = audit_patch_shape(
        tmp_path,
        load_config(tmp_path),
        "docs-task",
        {"title": "Fix docs note", "write_scope": ["docs/evidence.md"]},
        changed_paths=["docs/evidence.md"],
    )

    assert report["status"] == "blocked"
    assert report["findings"][0]["category"] == "private_surface_leak"


def test_cli_supervisor_audit_shape_reports_blocked(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_tasks(
        tmp_path,
        {
            "fix-task": {
                "status": "review",
                "title": "Fix broken route",
                "write_scope": ["src/app.py"],
            }
        },
    )
    path = tmp_path / "src/app.py"
    path.parent.mkdir()
    path.write_text("if value:\n    return 1\nelse:\n    return 2\n", encoding="utf-8")
    run_dir = tmp_path / "state/runs/fix-task/1"
    run_dir.mkdir(parents=True)
    (run_dir / "sync_back_receipt.json").write_text(
        json.dumps({"status": "ok", "changed": [{"path": "src/app.py", "action": "upsert"}]}),
        encoding="utf-8",
    )

    exit_code = main(["--root", str(tmp_path), "supervisor", "audit-shape", "--task-id", "fix-task", "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert payload["blocked_count"] == 1
    assert payload["reports"][0]["status"] == "blocked"
