import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.execution.context_broker import build_context_pack, record_context_request  # noqa: E402
from orchx.knowledge.shadow import build_shadow_index, write_shadow_index  # noqa: E402
from orchx.cli import main  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[shadow]",
                'root = "state/shadow"',
                'index_file = "index.json"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def write_tasks(root: Path) -> None:
    state = root / "state"
    state.mkdir(exist_ok=True)
    (state / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "task-a": {
                        "title": "Task A",
                        "status": "ready",
                        "goal": "Use app helpers without reading control-plane history.",
                        "write_scope": ["src/app.py"],
                        "read_scope": [
                            "src/*.py",
                            {"path": "state/tasks.json", "base": "orchx_root"},
                            ".claude/settings.json",
                        ],
                        "affected_tests": ["tests/test_app.py"],
                        "acceptance": ["app helper path remains scoped"],
                    },
                    "task-b": {
                        "title": "Task B must not leak into executor context",
                        "goal": "Historical noise",
                        "write_scope": ["other.py"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )


def write_workspace(root: Path) -> None:
    workspace = root / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "tests").mkdir()
    (workspace / "src/app.py").write_text("from .utils import VALUE\n", encoding="utf-8")
    (workspace / "src/utils.py").write_text("VALUE = 1\n", encoding="utf-8")
    (workspace / "tests/test_app.py").write_text("def test_app():\n    assert True\n", encoding="utf-8")
    (root / "state/shadow").mkdir(parents=True)
    write_shadow_index(build_shadow_index(workspace), root / "state/shadow/index.json")


def test_executor_context_pack_excludes_global_task_state_and_provider_memory(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_tasks(tmp_path)

    pack = build_context_pack(tmp_path, "task-a", role="executor")
    serialized = json.dumps(pack, ensure_ascii=False)

    assert pack["version"] == "0.1-orchx-context-pack"
    assert pack["policy"]["raw_tasks_json_exposed"] is False
    assert pack["policy"]["provider_memory_exposed"] is False
    assert "Task B must not leak" not in serialized
    assert "state/tasks.json" not in {item["path"] for item in pack["artifacts"]}
    assert not any(
        item["path"] == "PYTHONPATH=src python3 -m orchx lanes --module demo-s155-evidence-consistency-review --sprint 155"
        for item in pack["read_surface"]["allowed_patterns"]
    )
    assert pack["verification"]["commands_are_not_read_surface"] is True
    denied = {item["path"]: item["reason"] for item in pack["read_surface"]["denied_paths"]}
    assert denied["state/tasks.json"] == "control_or_provider_private_surface"
    assert denied[".claude/settings.json"] == "control_or_provider_private_surface"
    assert any(item["path"] == "src/app.py" and item["exists"] for item in pack["artifacts"])
    assert pack["shadow"]["available"] is True
    assert pack["shadow"]["provenance"]["raw_index_not_exposed"] is True


def test_product_state_path_uses_workspace_base_without_prefix_guessing(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_tasks(tmp_path)
    product_state = tmp_path / "workspace/state/runtime.json"
    product_state.parent.mkdir(parents=True)
    product_state.write_text('{"status":"ok"}\n', encoding="utf-8")
    tasks = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    tasks["tasks"]["task-a"]["read_scope"] = ["state/runtime.json"]
    (tmp_path / "state/tasks.json").write_text(json.dumps(tasks), encoding="utf-8")

    pack = build_context_pack(tmp_path, "task-a", role="executor")

    assert {"path": "state/runtime.json", "base": "workspace"} in pack["read_surface"]["allowed_patterns"]
    assert any(
        item["path"] == "state/runtime.json" and item["base"] == "workspace" and item["exists"]
        for item in pack["artifacts"]
    )


def test_context_request_persists_pack_with_denials(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_tasks(tmp_path)

    result = record_context_request(
        tmp_path,
        "task-a",
        role="executor",
        request_type="dependency_context",
        requested_paths=["src/utils.py", "/home/example/.ssh/config"],
        reason="Need helper dependency and must not receive private home files.",
    )

    assert result["status"] == "generated_with_denials"
    assert any(item["reason"] == "absolute_path_outside_workspace" for item in result["denied_paths"])
    pack_path = tmp_path / result["context_pack"]
    assert pack_path.is_file()
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    assert any(item["path"] == "src/utils.py" for item in pack["artifacts"])


def test_cli_context_pack_and_request_are_worker_bounded(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_tasks(tmp_path)

    exit_code = main(["--root", str(tmp_path), "context", "pack", "task-a", "--json"])
    pack = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert pack["policy"]["raw_tasks_json_exposed"] is False
    assert "Task B must not leak" not in json.dumps(pack)

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "context",
            "request",
            "task-a",
            "--reason",
            "Need specific helper.",
            "--path",
            "src/utils.py",
            "--json",
        ]
    )
    request = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert request["context_pack"].startswith("state/runs/task-a/")
    assert (tmp_path / request["context_pack"]).is_file()
