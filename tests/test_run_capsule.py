import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.execution.run_capsule import build_capsule, evidence_root, persist_runtime_artifacts, run_root, update_run_receipt  # noqa: E402
from orchx.supervision.autopilot.runtime import _capsule_manifest_matches_receipt  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[codex]",
                'model = "gpt-5.5"',
                'execution_mode = "sandbox"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "workspace").mkdir()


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
                        "attempt": 2,
                        "goal": "Implement one scoped change",
                        "write_scope": ["README.md"],
                        "read_scope": ["docs/*.md"],
                        "forbidden_scope": ["secrets/**"],
                        "acceptance": ["Unit tests pass"],
                    },
                    "task-b": {
                        "title": "Task B must not leak into capsule",
                        "status": "ready",
                        "write_scope": ["elsewhere/**"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )


def test_build_capsule_contains_current_task_not_full_task_state(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)

    payload = build_capsule(tmp_path, "task-a", workspace=tmp_path / "workspace")
    task_packet = json.loads((Path(payload["capsule_dir"]) / "task_packet.json").read_text(encoding="utf-8"))
    workspace_manifest = json.loads((Path(payload["capsule_dir"]) / "workspace_manifest.json").read_text(encoding="utf-8"))
    context_pack = json.loads((Path(payload["capsule_dir"]) / "context_pack.json").read_text(encoding="utf-8"))
    receipt = json.loads((run_root(tmp_path, "task-a", 2) / "run_receipt.json").read_text(encoding="utf-8"))

    assert task_packet["task_id"] == "task-a"
    assert task_packet["write_scope"] == ["README.md"]
    assert "task-b" not in json.dumps(task_packet)
    assert context_pack["policy"]["raw_tasks_json_exposed"] is False
    assert "task-b" not in json.dumps(context_pack)
    assert workspace_manifest["workspace"] == "$WORKSPACE"
    assert "provider_home" not in workspace_manifest["boundary"]
    assert receipt["status"] == "running"
    assert receipt["boundary"]["boundary_grade"] == "hard_jail"
    assert receipt["supervisor_contract_prompt"]["prompt_id"] == "orchx.run_capsule.supervisor_contract"


def test_build_capsule_carries_latest_failure_packet_for_retry_context(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    tasks_path = tmp_path / "state/tasks.json"
    raw = json.loads(tasks_path.read_text(encoding="utf-8"))
    raw["tasks"]["task-a"]["failure_packets"] = [
        {"attempt": 1, "failure_class": "write_scope_overflow", "reason": "old"},
        {"attempt": 2, "failure_class": "provider_error", "reason": "latest"},
    ]
    tasks_path.write_text(json.dumps(raw), encoding="utf-8")

    payload = build_capsule(tmp_path, "task-a", workspace=tmp_path / "workspace")
    task_packet = json.loads((Path(payload["capsule_dir"]) / "task_packet.json").read_text(encoding="utf-8"))

    assert [item["reason"] for item in task_packet["failure_packets"]] == ["old", "latest"]


def test_build_capsule_uses_change_request_repair_packet(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    tasks_path = tmp_path / "state/tasks.json"
    raw = json.loads(tasks_path.read_text(encoding="utf-8"))
    raw["tasks"]["task-a"]["change_requests"] = [
        {
            "id": "cr-1",
            "status": "open",
            "reason": "remove stale compatibility text",
            "blocking_reason": "scan_routes.py still advertises compatibility",
            "allowed_paths": ["README.md"],
            "forbidden_patterns": ["README.md::compatibility"],
            "verification_command_ids": ["readme_check"],
        }
    ]
    tasks_path.write_text(json.dumps(raw), encoding="utf-8")

    payload = build_capsule(tmp_path, "task-a", workspace=tmp_path / "workspace")
    task_packet = json.loads((Path(payload["capsule_dir"]) / "task_packet.json").read_text(encoding="utf-8"))
    receipt = json.loads((run_root(tmp_path, "task-a", 2) / "run_receipt.json").read_text(encoding="utf-8"))

    assert task_packet["execution_mode"] == "change_request_repair"
    assert task_packet["repair"]["cr_id"] == "cr-1"
    assert task_packet["goal"] == "scan_routes.py still advertises compatibility"
    assert task_packet["write_scope"] == ["README.md"]
    assert task_packet["affected_tests"] == []
    assert receipt["execution_mode"] == "change_request_repair"
    assert receipt["repair_cr_id"] == "cr-1"


def test_failed_run_receipt_records_failure_packet(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    build_capsule(tmp_path, "task-a", workspace=tmp_path / "workspace")

    receipt = update_run_receipt(
        tmp_path,
        "task-a",
        status="failed",
        exit_code=2,
        log_path="state/logs/task-a.log",
        blocked_reason="worker_provider_exit_nonzero",
    )

    assert receipt["failure_packet"]["failure_class"] == "provider_error"
    packet_path = Path(receipt["failure_packet"]["path"])
    assert packet_path.is_file()
    assert packet_path.parent.name == "failure-packets"
    assert packet_path.name.startswith("failure_packet-")
    assert receipt["failure_packet"]["content_hash"]
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["task-a"]["latest_failure_packet"]["reason"] == "worker_provider_exit_nonzero"
    assert saved["tasks"]["task-a"]["evidence_refs"][-1]["type"] == "failure_packet"


def test_run_receipt_and_failure_packet_redact_seeded_secret(tmp_path: Path) -> None:
    secret = "DELETE-ME-SENSITIVE-7429"
    write_config(tmp_path)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '[trace]\nredact_patterns = ["DELETE-ME-SENSITIVE-[0-9]+"]\n',
        encoding="utf-8",
    )
    write_tasks(tmp_path)
    build_capsule(tmp_path, "task-a", workspace=tmp_path / "workspace")

    receipt = update_run_receipt(
        tmp_path,
        "task-a",
        status="failed",
        exit_code=2,
        blocked_reason=f"provider echoed {secret}",
    )

    receipt_text = (run_root(tmp_path, "task-a", 2) / "run_receipt.json").read_text(
        encoding="utf-8"
    )
    packet_text = Path(receipt["failure_packet"]["path"]).read_text(encoding="utf-8")
    assert secret not in receipt_text
    assert secret not in packet_text
    assert "<sensitive>" in receipt_text


def test_capsule_manifest_pins_task_packet_digest(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    tasks_path = tmp_path / "state/tasks.json"
    raw = json.loads(tasks_path.read_text(encoding="utf-8"))
    raw["tasks"]["task-a"]["run_id"] = "run-current"
    raw["tasks"]["task-a"]["claim_id"] = "claim-current"
    tasks_path.write_text(json.dumps(raw), encoding="utf-8")

    payload = build_capsule(tmp_path, "task-a", workspace=tmp_path / "workspace")
    receipt = json.loads((run_root(tmp_path, "task-a", 2) / "run_receipt.json").read_text(encoding="utf-8"))
    manifest = json.loads(Path(payload["capsule_manifest"]).read_text(encoding="utf-8"))

    assert manifest["run_id"] == "run-current"
    assert manifest["claim_id"] == "claim-current"
    assert manifest["task_packet_sha256"] == receipt["task_packet_sha256"]
    assert manifest["supervisor_contract_prompt"]["prompt_id"] == "orchx.run_capsule.supervisor_contract"
    assert _capsule_manifest_matches_receipt(tmp_path, "task-a", 2, receipt, manifest) is True

    (Path(payload["capsule_dir"]) / "task_packet.json").write_text('{"tampered": true}\n', encoding="utf-8")

    assert _capsule_manifest_matches_receipt(tmp_path, "task-a", 2, receipt, manifest) is False


def test_persist_runtime_artifacts_copies_e2e_outputs_before_workspace_cleanup(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    isolated_target = tmp_path / "state" / "workspaces" / "task-a" / "workspace"
    report = isolated_target / ".e2e" / "artifacts-sample" / "click-verifier-report.json"
    screenshot = isolated_target / ".e2e" / "artifacts-sample" / "screenshot.png"
    report.parent.mkdir(parents=True)
    report.write_text('{"status":"ok","verify_status":"verified"}', encoding="utf-8")
    screenshot.write_bytes(b"png")

    result = persist_runtime_artifacts(tmp_path, "task-a", {"enabled": True, "isolated_target": str(isolated_target)})
    manifest = json.loads((evidence_root(tmp_path, "task-a", 2) / "artifact_manifest.json").read_text(encoding="utf-8"))

    assert result["status"] == "ok"
    assert Path(result["record_path"]).is_file()
    assert Path(result["record_path"]).parent.name == "artifact-manifests"
    assert result["content_hash"]
    assert manifest["artifact_count"] == 2
    for item in manifest["artifacts"]:
        assert (tmp_path / item["path"]).is_file()


def test_persist_runtime_artifacts_repair_mode_does_not_collect_stale_browser_artifacts(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    tasks_path = tmp_path / "state/tasks.json"
    raw = json.loads(tasks_path.read_text(encoding="utf-8"))
    raw["tasks"]["task-a"]["change_requests"] = [
        {
            "id": "cr-1",
            "status": "open",
            "reason": "repair exact file",
            "allowed_paths": ["README.md"],
            "forbidden_patterns": ["README.md::compatibility"],
        }
    ]
    tasks_path.write_text(json.dumps(raw), encoding="utf-8")
    receipt_path = run_root(tmp_path, "task-a", 2) / "run_receipt.json"
    receipt_path.parent.mkdir(parents=True)
    receipt_path.write_text('{"status":"running"}\n', encoding="utf-8")
    stale = evidence_root(tmp_path, "task-a", 2) / "artifacts" / "browser" / "task-a" / "old-browser-report.json"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"old": true}', encoding="utf-8")
    isolated_target = tmp_path / "state" / "workspaces" / "task-a" / "workspace"
    report = isolated_target / ".e2e" / "reports" / "repair-report.json"
    report.parent.mkdir(parents=True)
    report.write_text('{"status":"ok"}', encoding="utf-8")
    old_workspace_report = isolated_target / "app-ui" / "tests" / "artifacts" / "old" / "browser-report.json"
    old_workspace_report.parent.mkdir(parents=True)
    old_workspace_report.write_text('{"old_workspace_artifact": true}', encoding="utf-8")

    result = persist_runtime_artifacts(tmp_path, "task-a", {"enabled": True, "isolated_target": str(isolated_target)})

    paths = {item["path"] for item in result["artifacts"]}
    assert result["collection_mode"] == "change_request_repair"
    assert result["repair_cr_id"] == "cr-1"
    assert str(stale.relative_to(tmp_path)) not in paths
    assert not any("app-ui/tests/artifacts/old/browser-report.json" in path for path in paths)
    assert str(receipt_path.relative_to(tmp_path)) in paths
    assert any(path.endswith(".e2e/reports/repair-report.json") for path in paths)


def test_persist_runtime_artifacts_uses_pinned_attempt_fence(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    raw_path = tmp_path / "state/tasks.json"
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    raw["tasks"]["task-a"]["attempt"] = 3
    raw["tasks"]["task-a"]["claim_id"] = "claim-current"
    raw["tasks"]["task-a"]["run_id"] = "run-current"
    raw_path.write_text(json.dumps(raw), encoding="utf-8")
    isolated_target = tmp_path / "state" / "workspaces" / "task-a" / "workspace"
    report = isolated_target / ".e2e" / "reports" / "click-verifier-report.json"
    report.parent.mkdir(parents=True)
    report.write_text('{"status":"ok"}', encoding="utf-8")

    result = persist_runtime_artifacts(
        tmp_path,
        "task-a",
        {
            "enabled": True,
            "isolated_target": str(isolated_target),
            "task_fence": {"attempt": 2, "claim_id": "claim-old", "run_id": "run-old"},
        },
    )

    manifest_path = evidence_root(tmp_path, "task-a", 2) / "artifact_manifest.json"
    stale_path = evidence_root(tmp_path, "task-a", 3) / "artifact_manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert result["attempt"] == 2
    assert Path(result["record_path"]).is_file()
    assert manifest["claim_id"] == "claim-old"
    assert manifest["run_id"] == "run-old"
    assert manifest["current_attempt_at_write"] == 3
    assert manifest["current_claim_id_at_write"] == "claim-current"
    assert not stale_path.exists()


def test_persist_runtime_artifacts_indexes_task_scoped_evidence_dir_outputs(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    isolated_target = tmp_path / "state" / "workspaces" / "task-a" / "workspace"
    isolated_target.mkdir(parents=True)
    evidence_dir = evidence_root(tmp_path, "task-a", 2)
    browser_dir = evidence_dir / "artifacts" / "browser" / "task-a"
    browser_dir.mkdir(parents=True)
    screenshot = browser_dir / "task-a__home-filled__20260524T153012Z.png"
    transcript = browser_dir / "task-a__home-filled__20260524T153012Z.input.txt"
    screenshot.write_bytes(b"png")
    transcript.write_text("typed: hello\n", encoding="utf-8")

    result = persist_runtime_artifacts(tmp_path, "task-a", {"enabled": True, "isolated_target": str(isolated_target)})

    paths = {item["path"] for item in result["artifacts"]}
    assert Path(result["record_path"]).is_file()
    assert str(screenshot.relative_to(tmp_path)) in paths
    assert str(transcript.relative_to(tmp_path)) in paths


def test_persist_runtime_artifacts_ignores_unrelated_screenshot_named_assets(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    isolated_target = tmp_path / "state" / "workspaces" / "task-a" / "workspace"
    unrelated = isolated_target / "assets" / "tweet-screenshot.png"
    runtime_report = isolated_target / "reports" / "click-verifier-report.json"
    unrelated.parent.mkdir(parents=True)
    runtime_report.parent.mkdir(parents=True)
    unrelated.write_bytes(b"png")
    runtime_report.write_text('{"status":"ok"}', encoding="utf-8")

    result = persist_runtime_artifacts(tmp_path, "task-a", {"enabled": True, "isolated_target": str(isolated_target)})

    assert result["status"] == "ok"
    paths = [item["path"] for item in result["artifacts"]]
    assert any(path.endswith("reports/click-verifier-report.json") for path in paths)
    assert not any(path.endswith("assets/tweet-screenshot.png") for path in paths)


def test_persist_runtime_artifacts_excludes_unchanged_preexisting_browser_evidence(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path)
    isolated_target = tmp_path / "state" / "workspaces" / "task-a" / "workspace"
    stale = isolated_target / ".e2e" / "reports" / "other-task-report.json"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"task_id":"task-b"}', encoding="utf-8")
    build_capsule(tmp_path, "task-a", workspace=isolated_target)
    current = isolated_target / ".e2e" / "reports" / "task-a-report.json"
    current.write_text('{"task_id":"task-a"}', encoding="utf-8")

    result = persist_runtime_artifacts(
        tmp_path,
        "task-a",
        {"enabled": True, "isolated_target": str(isolated_target)},
    )

    paths = {item["path"] for item in result["artifacts"]}
    assert any(path.endswith("task-a-report.json") for path in paths)
    assert not any(path.endswith("other-task-report.json") for path in paths)
