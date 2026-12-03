import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.execution.isolated_workspace import clean_scope, capture_task_fence, choose_strategy, cleanup_workspace, prepare_workspace, source_status, sync_back, validate_task_fence  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402


def write_config(
    root: Path,
    *,
    strategy: str = "auto",
    dependency_mounts: str = "",
    governance: str = "autonomous",
    workspace_excludes: list[str] | None = None,
) -> None:
    exclude_line = (
        "isolated_workspace_exclude = " + json.dumps(workspace_excludes)
        if workspace_excludes
        else ""
    )
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[governance]",
                f'mode = "{governance}"',
                "[workspace]",
                'root = "workspace"',
                'target = "."',
                "[dispatch]",
                'worker_workspace_mode = "isolated"',
                "isolated_workspace_enabled = true",
                f'isolated_workspace_strategy = "{strategy}"',
                'isolated_workspace_root = "state/workspaces"',
                'isolated_workspace_keep = "never"',
                exclude_line,
                dependency_mounts,
                "",
            ]
        ),
        encoding="utf-8",
    )


def write_tasks(root: Path, task: dict) -> None:
    state = root / "state"
    state.mkdir(exist_ok=True)
    defaults = {
        "status": "in_progress",
        "verify_status": "unknown",
        "owner": "worker-task-a",
        "claim_id": "claim-task-a",
        "run_id": "run-task-a",
        "attempt": 1,
        "attempts": [{"attempt": 1, "status": "in_progress"}],
    }
    (state / "tasks.json").write_text(json.dumps({"tasks": {"task-a": {**defaults, **task}}}, indent=2), encoding="utf-8")


def write_task_map(root: Path, tasks: dict[str, dict]) -> None:
    state = root / "state"
    state.mkdir(exist_ok=True)
    (state / "tasks.json").write_text(json.dumps({"tasks": tasks}, indent=2), encoding="utf-8")


def test_three_independent_isolated_tasks_sync_back_in_parallel(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    task_ids = ["task-a", "task-b", "task-c"]
    tasks: dict[str, dict] = {}
    for index, task_id in enumerate(task_ids, start=1):
        rel = f"docs/{task_id}.md"
        (workspace / rel).write_text(f"before {task_id}\n", encoding="utf-8")
        tasks[task_id] = {
            "status": "in_progress",
            "verify_status": "unknown",
            "owner": f"worker-{task_id}",
            "claim_id": f"claim-{task_id}",
            "run_id": "parallel-proof",
            "attempt": index,
            "write_scope": [rel],
            "conflict_scope": [rel],
            "forbidden_scope": [],
            "attempts": [{"attempt": index, "status": "in_progress"}],
        }
    write_task_map(tmp_path, tasks)

    def run_task(task_id: str) -> tuple[str, dict, dict]:
        metadata = prepare_workspace(tmp_path, task_id)
        assert capture_task_fence(tmp_path, task_id)["status"] == "ok"
        rel = f"docs/{task_id}.md"
        isolated_target = Path(metadata["isolated_target"])
        (isolated_target / rel).write_text(f"after {task_id}\n", encoding="utf-8")
        return task_id, metadata, sync_back(tmp_path, task_id)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(run_task, task_id) for task_id in task_ids]
        results = [future.result() for future in futures]

    isolated_targets = set()
    for task_id, metadata, result in results:
        rel = f"docs/{task_id}.md"
        isolated_targets.add(metadata["isolated_target"])
        assert result["status"] == "ok"
        assert result["changed"] == [{"path": rel, "action": "upsert"}]
        assert (workspace / rel).read_text(encoding="utf-8") == f"after {task_id}\n"
        receipt_path = (
            tmp_path
            / "state"
            / "runs"
            / task_id
            / str(tasks[task_id]["attempt"])
            / "sync_back_receipt.json"
        )
        receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        assert receipt["status"] == "ok"
        assert receipt["changed"] == [{"path": rel, "action": "upsert"}]
        assert receipt["task_id"] == task_id
    assert len(isolated_targets) == 3


def test_copy_materializer_excludes_heavy_paths_and_syncs_declared_scope(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    (workspace / "node_modules/pkg").mkdir(parents=True)
    (workspace / "node_modules/pkg/index.js").write_text("heavy\n", encoding="utf-8")
    (workspace / "__pycache__").mkdir(parents=True)
    (workspace / "__pycache__/cached.pyc").write_bytes(b"cached")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": ["secret/**"]})

    metadata = prepare_workspace(tmp_path, "task-a")

    isolated_target = Path(metadata["isolated_target"])
    assert metadata["strategy"] == "copy"
    assert (isolated_target / "docs/source.md").exists()
    assert not (isolated_target / "node_modules").exists()
    assert not (isolated_target / "__pycache__").exists()
    assert "docs/source.md" in metadata["base_hashes"]

    (isolated_target / "docs/source.md").write_text("after\n", encoding="utf-8")
    (isolated_target / "docs/new.md").write_text("new\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert {item["path"] for item in result["changed"]} == {"docs/new.md", "docs/source.md"}
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "after\n"
    assert (workspace / "docs/new.md").read_text(encoding="utf-8") == "new\n"


def test_sync_back_blocks_delete_by_default(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})

    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])
    (isolated_target / "docs/source.md").unlink()

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "sync_back_delete_guard"
    assert result["delete_changes"] == [{"path": "docs/source.md", "action": "delete"}]
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "before\n"


def test_change_request_repair_allows_allowed_path_delete_without_global_delete_opt_in(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("remove me\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "write_scope": ["docs/source.md"],
            "forbidden_scope": [],
            "attempt": 2,
            "attempts": [{"attempt": 1, "status": "changes_requested"}, {"attempt": 2, "status": "in_progress"}],
            "execution_mode": "change_request_repair",
            "repair_cr_id": "cr-1",
            "change_requests": [
                {
                    "id": "cr-1",
                    "status": "open",
                    "source_attempt": 1,
                    "blocking_reason": "remove stale compatibility file",
                    "allowed_paths": ["docs/source.md"],
                    "forbidden_patterns": ["docs/source.md::compatibility"],
                    "verification_command_ids": [],
                    "failure_count": 0,
                }
            ],
        },
    )

    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])
    (isolated_target / "docs/source.md").unlink()

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["transfer_status"] == "full"
    assert result["target_hash_verified"] is True
    assert result["changed"] == [{"path": "docs/source.md", "action": "delete"}]
    assert not (workspace / "docs/source.md").exists()


def test_sync_back_allows_delete_only_when_task_explicitly_opts_in(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "write_scope": ["docs/**"],
            "forbidden_scope": [],
            "allow_delete_sync_back": True,
        },
    )

    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])
    (isolated_target / "docs/source.md").unlink()

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": "docs/source.md", "action": "delete"}]
    assert not (workspace / "docs/source.md").exists()


def test_sync_back_blocks_immutable_evidence_paths_even_with_delete_opt_in(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    receipt = workspace / "state" / "runs" / "task-a" / "1" / "failure-packets" / "failure_packet-old.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"status":"old"}\n', encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "write_scope": ["state/runs/**"],
            "forbidden_scope": [],
            "allow_delete_sync_back": True,
        },
    )

    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])
    (isolated_target / "state/runs/task-a/1/failure-packets/failure_packet-old.json").write_text(
        '{"status":"rewritten"}\n',
        encoding="utf-8",
    )

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "immutable_evidence_path_violation"
    assert result["immutable_paths"] == [
        {"path": "state/runs/task-a/1/failure-packets/failure_packet-old.json", "action": "upsert"}
    ]
    assert receipt.read_text(encoding="utf-8") == '{"status":"old"}\n'


def test_current_attempt_exact_supervisor_authorization_allows_sensitive_evidence_delete(
    tmp_path: Path,
) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    rel = "state/runs/task-a/1/failure-packets/failure_packet-sensitive.json"
    receipt = workspace / rel
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"secret":"remove"}\n', encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "write_scope": [rel],
            "forbidden_scope": [],
            "attempt": 1,
            "delete_authorizations": [
                {
                    "id": "delete-1",
                    "attempt": 1,
                    "decision": "authorize",
                    "actor": "supervisor",
                    "paths": [rel],
                }
            ],
        },
    )

    metadata = prepare_workspace(tmp_path, "task-a")
    (Path(metadata["isolated_target"]) / rel).unlink()

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": rel, "action": "delete"}]
    assert not receipt.exists()


def test_dependency_mounts_link_shared_dependencies_without_copying_them(tmp_path: Path) -> None:
    shared = tmp_path / "shared-deps/node_modules"
    (shared / "pkg").mkdir(parents=True)
    (shared / "pkg/index.js").write_text("shared\n", encoding="utf-8")
    write_config(
        tmp_path,
        strategy="copy",
        dependency_mounts="\n".join(
            [
                "[dispatch.dependency_mounts]",
                "enabled = true",
                'mode = "symlink"',
                'mounts = [{ source = "shared-deps/node_modules", target = "node_modules", required = true }]',
            ]
        ),
    )
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    (workspace / "node_modules/local").mkdir(parents=True)
    (workspace / "node_modules/local/index.js").write_text("should be excluded\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})

    metadata = prepare_workspace(tmp_path, "task-a")

    isolated_target = Path(metadata["isolated_target"])
    mount = metadata["dependency_mounts"]["mounts"][0]
    assert mount["status"] == "mounted"
    assert metadata["dependency_mounts"]["write_protection"] == "not_enforced_by_symlink"
    assert (isolated_target / "node_modules").is_symlink()
    assert (isolated_target / "node_modules/pkg/index.js").read_text(encoding="utf-8") == "shared\n"
    assert "node_modules" in metadata["excludes"]
    assert "node_modules/**" in metadata["excludes"]

    (isolated_target / "docs/source.md").write_text("after\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": "docs/source.md", "action": "upsert"}]


def test_required_dependency_mount_missing_blocks_prepare(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        strategy="copy",
        dependency_mounts="\n".join(
            [
                "[dispatch.dependency_mounts]",
                "enabled = true",
                'mode = "symlink"',
                'mounts = [{ source = "missing/node_modules", target = "node_modules", required = true }]',
            ]
        ),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})

    try:
        prepare_workspace(tmp_path, "task-a")
    except RuntimeError as exc:
        assert "required dependency mount source missing" in str(exc)
    else:  # pragma: no cover - assertion readability
        raise AssertionError("missing required mount should block workspace prepare")


def test_dependency_mount_target_cannot_escape_workspace(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    write_config(
        tmp_path,
        strategy="copy",
        dependency_mounts="\n".join(
            [
                "[dispatch.dependency_mounts]",
                "enabled = true",
                'mode = "symlink"',
                'mounts = [{ source = "shared", target = "../escape", required = true }]',
            ]
        ),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True)
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})

    try:
        prepare_workspace(tmp_path, "task-a")
    except ValueError as exc:
        assert "invalid dependency mount target" in str(exc)
    else:  # pragma: no cover - assertion readability
        raise AssertionError("escaping mount target should be rejected")


def test_sync_back_blocks_when_source_changed_since_snapshot(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    (workspace / "docs/source.md").write_text("external\n", encoding="utf-8")
    (isolated_target / "docs/source.md").write_text("worker\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "hash_conflict"
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "external\n"


def test_sync_back_blocks_direct_source_write_without_isolated_change(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy", governance="legacy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    assert (isolated_target / "docs/source.md").read_text(encoding="utf-8") == "before\n"
    (workspace / "docs/source.md").write_text("direct source write\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "source_workspace_mutation"
    assert result["mutations"][0]["path"] == "docs/source.md"
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "direct source write\n"


def test_sync_back_blocks_direct_source_create_inside_declared_glob(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy", governance="legacy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    prepare_workspace(tmp_path, "task-a")

    (workspace / "docs/direct.md").write_text("direct source write\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "source_workspace_mutation"
    assert result["mutations"][0]["path"] == "docs/direct.md"


def test_autonomous_sync_back_fails_closed_on_concurrent_source_change_in_scope(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy", governance="autonomous")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/worker.md").write_text("before worker\n", encoding="utf-8")
    (workspace / "docs/other.md").write_text("before other\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    (workspace / "docs/other.md").write_text("parallel worker landed\n", encoding="utf-8")
    (isolated_target / "docs/worker.md").write_text("worker change\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "source_workspace_mutation"
    assert result["mutations"][0]["path"] == "docs/other.md"
    assert (workspace / "docs/worker.md").read_text(encoding="utf-8") == "before worker\n"
    assert (workspace / "docs/other.md").read_text(encoding="utf-8") == "parallel worker landed\n"


def test_sync_back_blocks_entire_write_when_out_of_scope_change_detected(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "src").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    (workspace / "src/read_only.py").write_text("value = 1\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    (isolated_target / "docs/source.md").write_text("after\n", encoding="utf-8")
    (isolated_target / "src/read_only.py").write_text("value = 2\n", encoding="utf-8")
    (isolated_target / ".pytest_cache").mkdir()
    (isolated_target / ".pytest_cache/CACHEDIR.TAG").write_text("cache\n", encoding="utf-8")
    (isolated_target / "runtime.db").write_bytes(b"sqlite runtime")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "isolated_write_scope_violation"
    assert result["transfer_status"] == "partial"
    assert [item["path"] for item in result["violations"]] == ["src/read_only.py"]
    assert result["changed"] == [{"path": "docs/source.md", "action": "upsert"}]
    assert result["accepted_paths"] == ["docs/source.md"]
    assert result["pending_overflow_paths"] == ["src/read_only.py"]
    assert result["adjudication_required"] is True
    assert result["target_hash_verified"] is True
    assert result["scope_expansion_request"]["status"] == "pending"
    assert result["scope_expansion_request"]["paths"] == ["src/read_only.py"]
    assert result["scope_expansion_request"]["details"]["request_timing"] == "post_facto_detected"
    assert result["scope_expansion_request"]["details"]["non_retroactive"] is True
    assert result["failure_packet"]["failure_class"] == "write_scope_overflow"
    saved = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert saved["tasks"]["task-a"]["scope_expansion_requests"][0]["details"]["changed_paths"] == ["src/read_only.py"]
    assert saved["tasks"]["task-a"]["scope_expansion_requests"][0]["request_timing"] == "post_facto_detected"
    assert saved["tasks"]["task-a"]["latest_failure_packet"]["failure_class"] == "write_scope_overflow"
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "after\n"
    assert (workspace / "src/read_only.py").read_text(encoding="utf-8") == "value = 1\n"
    receipt = json.loads((tmp_path / "state/runs/task-a/1/sync_back_receipt.json").read_text(encoding="utf-8"))
    assert receipt["status"] == "blocked"
    assert receipt["transfer_status"] == "partial"
    assert Path(receipt["record_path"]).is_file()
    assert Path(receipt["record_path"]).parent.name == "sync-back-receipts"
    assert receipt["failure_packet"]["failure_class"] == "write_scope_overflow"

    cleanup = cleanup_workspace(tmp_path, "task-a", outcome="partial")
    assert cleanup["status"] == "kept"
    assert Path(cleanup["path"]).exists()


def test_sync_back_ignores_transient_e2e_artifacts_outside_write_scope(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    assert ".e2e" in metadata["excludes"]
    (isolated_target / "docs/source.md").write_text("after\n", encoding="utf-8")
    (isolated_target / ".e2e/artifacts/task").mkdir(parents=True)
    (isolated_target / ".e2e/artifacts/task/screenshot.png").write_bytes(b"png evidence")
    (isolated_target / ".e2e/artifacts/task/assertions.json").write_text("{}", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": "docs/source.md", "action": "upsert"}]
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "after\n"
    assert not (workspace / ".e2e").exists()


def test_sync_back_ignores_product_runtime_noise_outside_write_scope(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        strategy="copy",
        workspace_excludes=[
            "app-backend/storage",
            "app-backend/storage/**",
        ],
    )
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    (isolated_target / "docs/source.md").write_text("after\n", encoding="utf-8")
    (isolated_target / "app-backend/storage/bug_reports/2026-06-17/runtime.json").parent.mkdir(parents=True)
    (isolated_target / "app-backend/storage/bug_reports/2026-06-17/runtime.json").write_text(
        '{"runtime": true}\n',
        encoding="utf-8",
    )
    (isolated_target / "app-backend/storage/internal/admin/settings.json").parent.mkdir(parents=True)
    (isolated_target / "app-backend/storage/internal/admin/settings.json").write_text(
        '{"runtime": true}\n',
        encoding="utf-8",
    )
    (isolated_target / "docs/evidence/funcverify-2026-06-17/run1.log").parent.mkdir(parents=True)
    (isolated_target / "docs/evidence/funcverify-2026-06-17/run1.log").write_text(
        "runtime verification log\n",
        encoding="utf-8",
    )

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": "docs/source.md", "action": "upsert"}]
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "after\n"
    assert not (workspace / "app-backend/storage/bug_reports/2026-06-17/runtime.json").exists()
    assert not (workspace / "app-backend/storage/internal/admin/settings.json").exists()
    assert not (workspace / "docs/evidence/funcverify-2026-06-17/run1.log").exists()


def test_sync_back_ignores_excluded_runtime_artifacts_inside_write_scope(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "pkg/__pycache__").mkdir(parents=True)
    (workspace / "pkg/__pycache__/module.pyc").write_bytes(b"cached")
    (workspace / "pkg/source.py").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["pkg/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    assert "pkg/source.py" in metadata["base_hashes"]
    assert "pkg/__pycache__/module.pyc" not in metadata["base_hashes"]
    assert not (isolated_target / "pkg/__pycache__").exists()
    (workspace / "pkg/__pycache__/module.pyc").write_bytes(b"changed cache")
    assert source_status(tmp_path, "task-a") == {"status": "ok", "mutation_count": 0}

    (isolated_target / "pkg/source.py").write_text("after\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": "pkg/source.py", "action": "upsert"}]
    assert (workspace / "pkg/__pycache__/module.pyc").read_bytes() == b"changed cache"


def test_scope_cleaning_rejects_path_escape_inputs() -> None:
    assert clean_scope("../outside.txt") == ""
    assert clean_scope("/tmp/outside.txt") == ""
    assert clean_scope("C:/tmp/outside.txt") == ""
    assert clean_scope("docs\\source.md") == "docs/source.md"


def test_sync_back_blocks_tampered_metadata_before_target_write(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])
    (isolated_target / "docs/source.md").write_text("after\n", encoding="utf-8")

    metadata_path = Path(metadata["metadata_path"])
    tampered = json.loads(metadata_path.read_text(encoding="utf-8"))
    tampered["source_target"] = str(tmp_path)
    metadata_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "metadata_signature_invalid"
    assert "artifact_manifest" not in result
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "before\n"


def test_source_status_reports_direct_source_mutation_without_syncing(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})
    prepare_workspace(tmp_path, "task-a")

    assert source_status(tmp_path, "task-a") == {"status": "ok", "mutation_count": 0}
    (workspace / "docs/source.md").write_text("direct source write\n", encoding="utf-8")
    result = source_status(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "source_workspace_mutation"
    assert result["mutations"][0]["path"] == "docs/source.md"


def test_sync_back_blocks_forbidden_scope_even_inside_write_scope(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "secret").mkdir(parents=True)
    (workspace / "secret/value.txt").write_text("before\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["secret/**"], "forbidden_scope": ["secret/**"]})
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    (isolated_target / "secret/value.txt").write_text("after\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "forbidden_scope_violation"
    assert (workspace / "secret/value.txt").read_text(encoding="utf-8") == "before\n"


def test_sync_back_with_task_fence_allows_current_attempt(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "status": "in_progress",
            "verify_status": "changes_requested",
            "owner": "worker-task-a",
            "claim_id": "claim-2",
            "run_id": "run-2",
            "attempt": 2,
            "write_scope": ["docs/**"],
            "forbidden_scope": [],
            "change_requests": [{"id": "cr-1", "attempt": 1, "status": "open", "reason": "previous review failed"}],
            "attempts": [{"attempt": 1, "status": "changes_requested"}, {"attempt": 2, "status": "in_progress"}],
        },
    )
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])

    captured = capture_task_fence(tmp_path, "task-a")
    assert captured["status"] == "ok"
    assert validate_task_fence(tmp_path, "task-a")["status"] == "ok"

    (isolated_target / "docs/source.md").write_text("after\n", encoding="utf-8")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": "docs/source.md", "action": "upsert"}]
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "after\n"


def test_sync_back_blocks_stale_attempt_before_copying_changes(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/source.md").write_text("before\n", encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "status": "in_progress",
            "verify_status": "unknown",
            "owner": "worker-task-a",
            "claim_id": "claim-1",
            "run_id": "run-1",
            "attempt": 1,
            "write_scope": ["docs/**"],
            "forbidden_scope": [],
            "attempts": [{"attempt": 1, "status": "in_progress"}],
        },
    )
    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])
    assert capture_task_fence(tmp_path, "task-a")["status"] == "ok"

    (isolated_target / "docs/source.md").write_text("late worker change\n", encoding="utf-8")
    tasks_path = tmp_path / "state/tasks.json"
    payload = json.loads(tasks_path.read_text(encoding="utf-8"))
    task = payload["tasks"]["task-a"]
    task["status"] = "ready"
    task["verify_status"] = "changes_requested"
    task["change_requests"] = [{"id": "cr-1", "attempt": 1, "status": "open", "reason": "failed review"}]
    task["attempts"] = [{"attempt": 1, "status": "changes_requested"}]
    tasks_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    validation = validate_task_fence(tmp_path, "task-a")
    assert validation["status"] == "blocked"
    assert validation["reason"] == "stale_task_attempt"
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "stale_task_attempt"
    assert result["detail"] == "status_not_active_for_sync_back"
    assert (workspace / "docs/source.md").read_text(encoding="utf-8") == "before\n"
    saved_metadata = json.loads(Path(metadata["metadata_path"]).read_text(encoding="utf-8"))
    assert saved_metadata["sync_back"]["reason"] == "stale_task_attempt"


def test_auto_strategy_uses_git_worktree_for_git_target(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="auto")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "orchx@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "OrchX"], cwd=workspace, check=True)
    (workspace / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=workspace, check=True, capture_output=True)
    write_tasks(tmp_path, {"write_scope": ["README.md"], "forbidden_scope": []})

    config = load_config(tmp_path)
    assert choose_strategy(tmp_path, config) == "git_worktree"
    metadata = prepare_workspace(tmp_path, "task-a")

    assert metadata["strategy"] == "git_worktree"
    assert Path(metadata["isolated_target"]).joinpath("README.md").exists()
    cleanup_workspace(tmp_path, "task-a", outcome="success")
    assert not (tmp_path / "state/workspaces/task-a").exists()


def test_git_worktree_double_baseline_preserves_preexisting_target_dirt(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="git_worktree")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "orchx@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "OrchX"], cwd=workspace, check=True)
    (workspace / "README.md").write_text("committed\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=workspace, check=True, capture_output=True)
    (workspace / "README.md").write_text("user dirt\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["README.md"], "forbidden_scope": []})

    metadata = prepare_workspace(tmp_path, "task-a")
    isolated_target = Path(metadata["isolated_target"])
    assert metadata["source_base_hashes"]["README.md"] != metadata["isolated_base_hashes"]["README.md"]
    (isolated_target / "README.md").write_text("worker change\n", encoding="utf-8")

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "blocked"
    assert result["reason"] == "hash_conflict"
    assert result["conflicts"][0]["reason"] == "preexisting_source_diff_not_materialized"
    assert (workspace / "README.md").read_text(encoding="utf-8") == "user dirt\n"


def test_git_worktree_detects_direct_source_create_and_does_not_green_sync(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="git_worktree")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/base.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "orchx@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "OrchX"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=workspace, check=True, capture_output=True)
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})

    prepare_workspace(tmp_path, "task-a")
    (workspace / "docs/direct.md").write_text("escaped worker write\n", encoding="utf-8")

    status = source_status(tmp_path, "task-a")
    result = sync_back(tmp_path, "task-a")

    assert status["status"] == "blocked"
    assert status["mutations"][0]["path"] == "docs/direct.md"
    assert result["status"] == "blocked"
    assert result["reason"] == "source_workspace_mutation"
    assert result["transfer_status"] == "blocked"


def test_git_worktree_target_only_untracked_file_is_not_worker_delete(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="git_worktree")
    workspace = tmp_path / "workspace"
    (workspace / "docs").mkdir(parents=True)
    (workspace / "docs/base.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "orchx@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "OrchX"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=workspace, check=True, capture_output=True)
    (workspace / "docs/target-only.md").write_text("preexisting evidence\n", encoding="utf-8")
    write_tasks(tmp_path, {"write_scope": ["docs/**"], "forbidden_scope": []})

    prepare_workspace(tmp_path, "task-a")
    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == []
    assert (workspace / "docs/target-only.md").read_text(encoding="utf-8") == "preexisting evidence\n"


def test_git_worktree_sync_back_keeps_untracked_source_evidence_while_upserting_worker_change(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="git_worktree")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "orchx@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "OrchX"], cwd=workspace, check=True)
    (workspace / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=workspace, check=True, capture_output=True)
    evidence = workspace / "docs/evidence/prelaunch/receipt.json"
    evidence.parent.mkdir(parents=True)
    evidence.write_text('{"status":"ok"}\n', encoding="utf-8")
    write_tasks(
        tmp_path,
        {
            "write_scope": ["README.md", "docs/evidence/**"],
            "forbidden_scope": [],
        },
    )

    metadata = prepare_workspace(tmp_path, "task-a")
    assert evidence.relative_to(workspace).as_posix() in metadata["source_base_hashes"]
    assert evidence.relative_to(workspace).as_posix() not in metadata["isolated_base_hashes"]
    assert capture_task_fence(tmp_path, "task-a")["status"] == "ok"
    Path(metadata["isolated_target"]).joinpath("README.md").write_text("updated\n", encoding="utf-8")

    result = sync_back(tmp_path, "task-a")

    assert result["status"] == "ok"
    assert result["changed"] == [{"path": "README.md", "action": "upsert"}]
    assert evidence.read_text(encoding="utf-8") == '{"status":"ok"}\n'


def test_prepare_removes_stale_worktree_registration_before_retry(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="git_worktree")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "orchx@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.name", "OrchX"], cwd=workspace, check=True)
    (workspace / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "base"], cwd=workspace, check=True, capture_output=True)
    write_tasks(tmp_path, {"write_scope": ["README.md"], "forbidden_scope": []})

    first = prepare_workspace(tmp_path, "task-a")
    second = prepare_workspace(tmp_path, "task-a")
    listing = subprocess.run(
        ["git", "-C", str(workspace), "worktree", "list", "--porcelain"],
        text=True,
        capture_output=True,
        check=True,
    ).stdout

    assert first["isolated_target"] == second["isolated_target"]
    assert listing.count(str(Path(second["isolated_target"]))) == 1


def test_orchx_self_task_syncs_to_orchx_repo_root_not_workspace_target(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "profiles/orchx-current/discussions/report.md"
    target.parent.mkdir(parents=True)
    target.write_text("placeholder\n", encoding="utf-8")
    write_task_map(
        tmp_path,
        {
            "orchx-s901-discussion": {
                "target_kind": "orchx",
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-orchx-s901-discussion",
                "claim_id": "claim-orchx",
                "run_id": "run-orchx",
                "attempt": 1,
                "write_scope": ["profiles/orchx-current/discussions/report.md"],
                "forbidden_scope": [],
                "attempts": [{"attempt": 1, "status": "in_progress"}],
            }
        },
    )

    metadata = prepare_workspace(tmp_path, "orchx-s901-discussion")
    assert metadata["source_profile"] == "orchx"
    assert metadata["source_target"] == str(tmp_path.resolve())
    assert metadata["strategy"] == "copy"
    assert capture_task_fence(tmp_path, "orchx-s901-discussion")["status"] == "ok"
    isolated_target = Path(metadata["isolated_target"])
    (isolated_target / "profiles/orchx-current/discussions/report.md").write_text("real report\n", encoding="utf-8")

    result = sync_back(tmp_path, "orchx-s901-discussion")

    assert result["status"] == "ok"
    assert result["target_hash_verified"] is True
    assert result["source_root_kind"] == "orchx"
    assert target.read_text(encoding="utf-8") == "real report\n"
    assert not (workspace / "profiles/orchx-current/discussions/report.md").exists()
    assert result["verified_target_hashes"][0]["verified"] is True


def test_orchx_self_task_copy_excludes_runtime_state_without_dropping_state_packages(tmp_path: Path) -> None:
    write_config(tmp_path, strategy="copy")
    (tmp_path / "workspace").mkdir()
    (tmp_path / "src/orchx/state").mkdir(parents=True)
    (tmp_path / "src/orchx/state/repository.py").write_text("STATE_REPO = True\n", encoding="utf-8")
    (tmp_path / "src/orchx/domains/state").mkdir(parents=True)
    (tmp_path / "src/orchx/domains/state/agent_requests.py").write_text("DOMAIN_STATE = True\n", encoding="utf-8")
    (tmp_path / "state/runtime.txt").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/runtime.txt").write_text("runtime control-plane state\n", encoding="utf-8")
    write_task_map(
        tmp_path,
        {
            "orchx-s901-self-fix": {
                "target_kind": "orchx",
                "status": "in_progress",
                "verify_status": "unknown",
                "owner": "worker-orchx-s901-self-fix",
                "claim_id": "claim-orchx",
                "run_id": "run-orchx",
                "attempt": 1,
                "write_scope": ["src/orchx/**"],
                "forbidden_scope": [],
                "attempts": [{"attempt": 1, "status": "in_progress"}],
            }
        },
    )

    metadata = prepare_workspace(tmp_path, "orchx-s901-self-fix")

    isolated_target = Path(metadata["isolated_target"])
    assert metadata["source_profile"] == "orchx"
    assert (isolated_target / "src/orchx/state/repository.py").is_file()
    assert (isolated_target / "src/orchx/domains/state/agent_requests.py").is_file()
    assert not (isolated_target / "state/runtime.txt").exists()
