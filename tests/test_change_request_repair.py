import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.shared.common import load_config  # noqa: E402
from orchx.supervision.change_request_repair import run_change_request_repair_gate  # noqa: E402
from orchx.supervision.autopilot.options import AutopilotOptions  # noqa: E402
from orchx.supervision.autopilot.runner import AutopilotRunner  # noqa: E402


def write_repair_repo(root: Path, *, compatibility_text: bool = True, command_ids: list[str] | None = None) -> dict:
    (root / "config").mkdir()
    (root / "workspace/app-backend/owners").mkdir(parents=True)
    (root / "workspace/app-backend/owners/scan_routes.py").write_text(
        "ROUTE = 'compatibility preserved'\n" if compatibility_text else "ROUTE = 'canonical only'\n",
        encoding="utf-8",
    )
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[verification_commands]",
                'registry = "config/verification-commands.json"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "config/verification-commands.json").write_text(
        json.dumps(
            {
                "commands": [
                    {
                        "id": "owner_scan_routes_check",
                        "cwd": ".",
                        "timeout_seconds": 5,
                        "argv_template": [
                            "python3",
                            "-c",
                            "from pathlib import Path; assert Path('app-backend/owners/scan_routes.py').is_file()",
                        ],
                        "owner_domain": "tests",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    request = {
        "id": "cr-1",
        "status": "open",
        "source_attempt": 1,
        "reason": "remove compatibility text",
        "blocking_reason": "scan_routes.py still advertises compatibility",
        "allowed_paths": ["app-backend/owners/scan_routes.py"],
        "forbidden_patterns": ["app-backend/owners/scan_routes.py::compatibility"],
        "verification_command_ids": command_ids if command_ids is not None else ["owner_scan_routes_check"],
        "failure_count": 0,
    }
    task = {
        "title": "S323 repair",
        "status": "review",
        "verify_status": "pending",
        "attempt": 1,
        "write_scope": ["app-backend/owners/scan_routes.py"],
        "acceptance": ["full mission background"],
        "change_requests": [request],
    }
    (root / "state").mkdir()
    (root / "state/tasks.json").write_text(json.dumps({"tasks": {"s323": task}}, indent=2), encoding="utf-8")
    return {"id": "s323", **task}


def read_task(root: Path) -> dict:
    return json.loads((root / "state/tasks.json").read_text(encoding="utf-8"))["tasks"]["s323"]


def test_repair_gate_runs_on_target_worktree_and_keeps_blocker_open(tmp_path: Path) -> None:
    task = write_repair_repo(tmp_path, compatibility_text=True)
    config = load_config(tmp_path)

    gate = run_change_request_repair_gate(
        tmp_path,
        config,
        "s323",
        task,
        sync_back_receipt={"status": "ok", "changed": [{"path": "app-backend/owners/scan_routes.py"}]},
    )

    saved = read_task(tmp_path)
    assert gate["status"] == "failed"
    assert "forbidden_pattern_present" in gate["failed_reason"]
    assert saved["status"] == "ready"
    assert saved["verify_status"] == "changes_requested"
    assert saved["change_requests"][0]["status"] == "gate_failed"
    assert saved["change_requests"][0]["failure_count"] == 1


def test_repair_gate_blocks_after_repeated_failures(tmp_path: Path) -> None:
    task = write_repair_repo(tmp_path, compatibility_text=True)
    config = load_config(tmp_path)
    receipt = {"status": "ok", "changed": [{"path": "app-backend/owners/scan_routes.py"}]}

    run_change_request_repair_gate(tmp_path, config, "s323", task, sync_back_receipt=receipt, max_failures=2)
    fresh = {"id": "s323", **read_task(tmp_path)}
    gate = run_change_request_repair_gate(tmp_path, config, "s323", fresh, sync_back_receipt=receipt, max_failures=2)

    saved = read_task(tmp_path)
    assert gate["status"] == "failed"
    assert saved["status"] == "blocked"
    assert saved["verify_status"] == "control_plane_blocked"
    assert saved["change_requests"][0]["status"] == "blocked"
    assert saved["change_requests"][0]["failure_count"] == 2


def test_repair_gate_answers_only_after_target_gate_passes(tmp_path: Path) -> None:
    task = write_repair_repo(tmp_path, compatibility_text=False)
    config = load_config(tmp_path)
    manifest = tmp_path / "state/evidence/s323/1/artifact_manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"status": "ok", "artifacts": []}), encoding="utf-8")

    gate = run_change_request_repair_gate(
        tmp_path,
        config,
        "s323",
        task,
        sync_back_receipt={"status": "ok", "changed": [{"path": "app-backend/owners/scan_routes.py"}]},
    )

    saved = read_task(tmp_path)
    updated_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    assert gate["status"] == "ok"
    assert saved["status"] == "review"
    assert saved["verify_status"] == "pending"
    assert saved["change_requests"][0]["status"] == "answered"
    assert saved["change_requests"][0]["answered_by_gate_at"]
    assert any(item["path"].endswith("repair_gate.json") for item in updated_manifest["artifacts"])


def test_repair_gate_rejects_outside_allowed_paths_even_when_command_passes(tmp_path: Path) -> None:
    task = write_repair_repo(tmp_path, compatibility_text=False)
    config = load_config(tmp_path)

    gate = run_change_request_repair_gate(
        tmp_path,
        config,
        "s323",
        task,
        sync_back_receipt={
            "status": "ok",
            "changed": [{"path": "docs/generated/schema.md"}],
        },
    )

    assert gate["status"] == "failed"
    assert "changed_path_outside_cr_allowed_paths" in gate["failed_reason"]


def test_reason_only_change_request_does_not_auto_pass_repair_gate(tmp_path: Path) -> None:
    task = write_repair_repo(tmp_path, compatibility_text=False, command_ids=[])
    task["change_requests"][0]["forbidden_patterns"] = []
    state = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    state["tasks"]["s323"] = {key: value for key, value in task.items() if key != "id"}
    (tmp_path / "state/tasks.json").write_text(json.dumps(state), encoding="utf-8")
    config = load_config(tmp_path)

    gate = run_change_request_repair_gate(
        tmp_path,
        config,
        "s323",
        task,
        sync_back_receipt={"status": "ok", "changed": [{"path": "app-backend/owners/scan_routes.py"}]},
    )

    saved = read_task(tmp_path)
    assert gate["status"] == "failed"
    assert "unstructured_change_request" in gate["failed_reason"]
    assert saved["change_requests"][0]["status"] == "gate_failed"


def test_literal_predicate_does_not_interpret_regex_metacharacters(tmp_path: Path) -> None:
    task = write_repair_repo(tmp_path, compatibility_text=False, command_ids=[])
    target = tmp_path / "workspace/app-backend/owners/scan_routes.py"
    target.write_text("ROUTE = 'value a.b'\n", encoding="utf-8")
    request = task["change_requests"][0]
    request["forbidden_patterns"] = [
        {
            "path": "app-backend/owners/scan_routes.py",
            "operator": "contains_literal",
            "value": "value a.b",
        }
    ]
    state = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    state["tasks"]["s323"] = {key: value for key, value in task.items() if key != "id"}
    (tmp_path / "state/tasks.json").write_text(json.dumps(state), encoding="utf-8")

    gate = run_change_request_repair_gate(
        tmp_path,
        load_config(tmp_path),
        "s323",
        task,
        sync_back_receipt={"status": "ok", "changed": [{"path": "app-backend/owners/scan_routes.py"}]},
    )

    assert gate["status"] == "failed"
    predicate = next(item for item in gate["results"] if item["kind"] == "predicate")
    assert predicate["predicate"]["operator"] == "contains_literal"
    assert predicate["matched_paths"] == ["app-backend/owners/scan_routes.py"]


def test_autopilot_review_prioritizes_open_change_request_repair_gate(tmp_path: Path) -> None:
    task = write_repair_repo(tmp_path, compatibility_text=True)
    config = load_config(tmp_path)
    run_dir = tmp_path / "state/runs/s323/1"
    run_dir.mkdir(parents=True)
    (run_dir / "sync_back_receipt.json").write_text(
        json.dumps({"status": "ok", "changed": [{"path": "app-backend/owners/scan_routes.py"}]}),
        encoding="utf-8",
    )
    runner = AutopilotRunner(tmp_path, config, AutopilotOptions(verification="audit-only", dry_run=False))

    review = runner._review_task("s323")
    saved = read_task(tmp_path)

    assert review["decision"] == "request_changes"
    assert "change_request_repair_gate" in review
    assert saved["change_requests"][0]["status"] == "gate_failed"
    assert saved["status"] == "ready"
    assert task["change_requests"][0]["id"] == "cr-1"
