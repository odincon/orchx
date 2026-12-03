import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.shared.common import load_config  # noqa: E402
from orchx.execution.packets import build_prep_packet  # noqa: E402
from orchx.knowledge.shadow import build_shadow_index, write_shadow_index  # noqa: E402
from orchx.prompts.renderer import stable_packet_hash  # noqa: E402
from orchx.state import StateRepository  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "backend"',
                "[shadow]",
                'root = "state/shadow"',
                'index_file = "index.json"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def test_prep_loads_task_declared_tool_contexts(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "state/shadow").mkdir(parents=True)
    write_shadow_index(build_shadow_index(tmp_path / "backend"), tmp_path / "state/shadow/index.json")

    tool_context = {
        "version": "0.1-test",
        "provider": "orchx-shadow",
        "workspace": str(tmp_path / "ui"),
        "permissions": {"can_write_workspace": False},
        "shadow": {"counts": {"files": 1}},
        "modules": [{"owner": "src"}],
        "impact": {"dependency_context": [{"path": "src/app.tsx", "found": True}]},
        "impact_set": ["src/app.tsx"],
        "suggested_read_scope": ["src/app.tsx"],
        "suggested_tests": [],
        "large_files": [],
        "duplicate_risks": [],
        "agent_guidance": ["advisory only"],
    }
    (tmp_path / "state/context").mkdir()
    (tmp_path / "state/context/ui.json").write_text(json.dumps(tool_context), encoding="utf-8")
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "ui-task": {
                        "status": "ready",
                        "write_scope": ["src/app.tsx"],
                        "tool_contexts": ["state/context/ui.json"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, {}, "ui-task", role="executor")

    assert len(packet["tools"]["contexts"]) == 1
    context = packet["tools"]["contexts"][0]
    assert context["mode"] == "summary"
    assert context["provider"] == "orchx-shadow"
    assert context["summary"]["dependency_context_count"] == 1
    assert context["impact_preview"] == ["src/app.tsx"]
    assert "dependency_context" not in context

    inline_packet = build_prep_packet(tmp_path, {}, "ui-task", role="executor", inline_tool_contexts=True)
    context = inline_packet["tools"]["contexts"][0]
    assert context["mode"] == "inline"
    assert context["dependency_context"] == [{"path": "src/app.tsx", "found": True}]
    assert context["suggested_read_scope"] == ["src/app.tsx"]


def test_prep_includes_open_supervisor_interventions(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "worker-task": {
                        "status": "in_progress",
                        "owner": "worker-a",
                        "write_scope": ["app.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    StateRepository(tmp_path).record_intervention(
        task_id="worker-task",
        message="Address the auditor question before review.",
        response_required=True,
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "worker-task", role="executor")

    assert packet["task"]["interventions"][0]["message"] == "Address the auditor question before review."
    assert packet["task"]["interventions"][0]["response_required"] is True
    assert packet["governance"]["live_intervention"]["open_count"] == 1


def test_prep_includes_agent_requests_and_contract_registry(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    modules_dir = tmp_path / "profiles/default/contracts/modules"
    modules_dir.mkdir(parents=True)
    (modules_dir / "runtime.md").write_text(
        "# Runtime Contract\n\n- `runtime.build(projectRoot) -> BuildResult`\n",
        encoding="utf-8",
    )
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "consumer-task": {
                        "status": "ready",
                        "owner": "worker-consumer",
                        "write_scope": ["studio.py"],
                        "required_contracts": ["runtime.build"],
                        "provided_contracts": ["studio.preview"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    request = StateRepository(tmp_path).record_agent_request(
        task_id="consumer-task",
        worker_id="worker-consumer",
        request_type="import_request",
        target_module="runtime",
        summary="Need runtime build contract.",
        reason="Studio preview gate needs runtime evidence.",
        requested_contract={"input": "projectRoot", "output": "BuildResult"},
        affected_interfaces=["runtime.build"],
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "consumer-task", role="executor")

    assert packet["boundary"]["required_contracts"] == ["runtime.build"]
    assert packet["boundary"]["provided_contracts"] == ["studio.preview"]
    assert packet["governance"]["agent_requests"]["open_or_recent"][0]["id"] == request["id"]
    assert packet["governance"]["agent_requests"]["open_or_recent"][0]["target_module"] == "runtime"
    assert packet["contract_registry"]["required_contracts"] == ["runtime.build"]
    assert packet["contract_registry"]["provided_contracts"] == ["studio.preview"]
    assert packet["contract_registry"]["module_contracts"][0]["module"] == "runtime"
    assert "runtime.build" in packet["contract_registry"]["module_contracts"][0]["preview"]


def test_prep_loads_compact_context_refs_and_acceptance_refs(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/context-packs").mkdir(parents=True)
    (tmp_path / "state/acceptance").mkdir(parents=True)
    (tmp_path / "state/context-packs/ui.json").write_text(
        json.dumps(
            {
                "version": "0.1-test",
                "provider": "orchx-shadow",
                "workspace": str(tmp_path / "ui"),
                "permissions": {"can_write_workspace": False},
                "shadow": {"revision": "rev-1", "counts": {"files": 2}},
                "modules": [{"owner": "src", "file_count": 2}],
                "impact_set": ["src/app.tsx", "src/routes.tsx"],
                "suggested_tests": ["src/app.test.tsx"],
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "state/acceptance/default.md").write_text(
        "- boundary check passes\n- build passes\n",
        encoding="utf-8",
    )
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "thin-task": {
                        "status": "ready",
                        "write_scope": ["src/app.tsx"],
                        "context_refs": ["ctx:ui"],
                        "acceptance_refs": ["accept:default"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, {}, "thin-task", role="executor")

    context_ref = packet["references"]["context_refs"][0]
    assert context_ref["exists"] is True
    assert "payload" not in context_ref
    assert context_ref["summary"]["provider"] == "orchx-shadow"
    assert context_ref["summary"]["impact_count"] == 2
    acceptance_ref = packet["references"]["acceptance_refs"][0]
    assert "boundary check passes" in acceptance_ref["text"]
    assert packet["governance"]["write_scope_expansion"]["allowed"] is True


def test_prep_auto_refreshes_shadow_for_new_workspace_files(tmp_path: Path) -> None:
    write_config(tmp_path)
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "state/shadow").mkdir(parents=True)
    stale_index = build_shadow_index(backend)
    write_shadow_index(stale_index, tmp_path / "state/shadow/index.json")

    (backend / "new_module.py").write_text("from app import VALUE\n", encoding="utf-8")
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "new-file-task": {
                        "status": "ready",
                        "write_scope": ["new_module.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "new-file-task", role="executor")
    dependency_context = packet["shadow"]["context"]["dependency_context"]

    assert packet["shadow"]["available"] is True
    assert packet["shadow"]["revision"] != stale_index["revision"]
    assert dependency_context[0]["path"] == "new_module.py"
    assert dependency_context[0]["found"] is True


def test_prep_packet_suggests_shared_surface_scope_expansion_candidates(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "surface-task": {
                        "status": "ready",
                        "write_scope": ["src/os/runtime/**"],
                        "read_scope": [
                            "src/os/runtime/**",
                            "src/services/**",
                            "src/apps/private/**",
                            "src/internal/registry/**",
                            "tests/unit/test_registry.py",
                            "profiles/demo/missions/runtime-gateway.md",
                            "docs/runtime-gateway.md",
                        ],
                        "forbidden_scope": ["src/internal/**"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, {}, "surface-task", role="executor")
    expansion = packet["governance"]["write_scope_expansion"]

    assert expansion["candidate_hints"][0]["path"] == "src/services/**"
    assert "shared facade/client/adapter/API/registry" in expansion["candidate_hints"][0]["reason"]
    assert "scope request surface-task" in expansion["candidate_hints"][0]["request_command"]
    assert all(item["path"] != "src/internal/registry/**" for item in expansion["candidate_hints"])
    assert all(item["path"] != "tests/unit/test_registry.py" for item in expansion["candidate_hints"])
    assert all(not item["path"].startswith("profiles/") for item in expansion["candidate_hints"])
    assert all(not item["path"].startswith("docs/") for item in expansion["candidate_hints"])
    assert "candidate_hints" in " ".join(expansion["protocol"])


def test_prep_packet_includes_absolute_control_plane_paths(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "profiles/demo-current/missions").mkdir(parents=True)
    (tmp_path / "profiles/demo-current/missions/checkpoint.md").write_text("checkpoint\n", encoding="utf-8")
    (tmp_path / "state/context").mkdir(parents=True)
    (tmp_path / "state/context/task.json").write_text("{}", encoding="utf-8")
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "paths-task": {
                        "status": "ready",
                        "write_scope": ["app.py"],
                        "read_scope": [
                            "app.py",
                            {"path": "profiles/demo-current/missions/checkpoint.md", "base": "orchx_root"},
                            {"path": "state/context/task.json", "base": "orchx_root"},
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "paths-task", role="executor")
    paths = packet["paths"]

    assert paths["orchx_root"] == str(tmp_path.resolve())
    assert paths["workspace_target"] == str((tmp_path / "backend").resolve())
    assert paths["tasks_file"] == str((tmp_path / "state/tasks.json").resolve())
    assert paths["shadow_index"] == str((tmp_path / "state/shadow/index.json").resolve())
    resolved = {item["path"]: item for item in packet["boundary"]["read_scope_resolution"]}
    assert resolved["app.py"]["base"] == "workspace"
    assert resolved["app.py"]["absolute_path"] == str((tmp_path / "backend/app.py").resolve())
    assert resolved["profiles/demo-current/missions/checkpoint.md"]["base"] == "orchx_root"
    assert resolved["profiles/demo-current/missions/checkpoint.md"]["absolute_path"] == str(
        (tmp_path / "profiles/demo-current/missions/checkpoint.md").resolve()
    )
    assert resolved["state/context/task.json"]["base"] == "orchx_root"
    assert resolved["state/context/task.json"]["absolute_path"] == str((tmp_path / "state/context/task.json").resolve())


def test_prep_packet_includes_nested_repo_map(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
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
    workspace = tmp_path / "workspace"
    backend = workspace / "backend"
    ui = workspace / "ui"
    backend.mkdir(parents=True)
    ui.mkdir()
    subprocess.run(["git", "init", "-q", str(backend)], check=True)
    subprocess.run(["git", "init", "-q", str(ui)], check=True)
    (backend / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "repo-task": {
                        "status": "ready",
                        "write_scope": ["backend/app.py"],
                        "depends_on": [],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "repo-task", role="executor")
    repo_map = packet["workspace"]["repo_map"]

    assert repo_map["target_is_git_repo"] is False
    assert repo_map["repository_count"] == 2
    assert {item["relative_path"] for item in repo_map["repositories"]} == {"backend", "ui"}
    assert "aggregation directory" in " ".join(repo_map["guidance"])


def test_prep_packet_includes_write_scope_path_resolution(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend/src").mkdir(parents=True)
    (tmp_path / "backend/src/app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "paths-task": {
                        "status": "ready",
                        "write_scope": ["src/app.py", "src/new_module.py"],
                        "allow_missing_write_scope": ["src/new_module.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "paths-task", role="executor")
    resolved = {item["path"]: item for item in packet["boundary"]["write_scope_resolution"]}

    assert resolved["src/app.py"]["classification"] == "ok"
    assert resolved["src/app.py"]["exists"] is True
    assert resolved["src/new_module.py"]["classification"] == "planned_new_write_scope_path"
    assert resolved["src/new_module.py"]["blocked"] is False


def test_executor_prep_packet_carries_scope_blocking_and_workspace_evidence_rules(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "executor-task": {
                        "status": "ready",
                        "write_scope": ["src/app.py"],
                        "forbidden_scope": ["src/private/**"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "executor-task", role="executor")
    rules = " ".join(packet["agent_rules"])
    evidence = " ".join(packet["verification"]["evidence_required"])

    assert "scope expansion request" in rules
    assert "forbidden_scope" in rules
    assert "blocked_reason" in rules
    assert "changed_paths" in rules
    assert "isolated workspace" in rules
    assert "blocked_reason" in evidence
    assert "main/shared workspace" in evidence


def test_executor_prep_packet_uses_change_request_repair_as_current_objective(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "repair-task": {
                        "status": "ready",
                        "verify_status": "changes_requested",
                        "goal": "Complete broad S323 owner registry migration.",
                        "write_scope": [
                            "app-backend/owners/scan_routes.py",
                            "docs/generated/**",
                        ],
                        "acceptance": ["Full mission acceptance stays as background."],
                        "affected_tests": ["pytest -q"],
                        "change_requests": [
                            {
                                "id": "cr-1",
                                "status": "gate_failed",
                                "reason": "remove compatibility text",
                                "blocking_reason": "scan_routes.py still advertises compatibility",
                                "allowed_paths": ["app-backend/owners/scan_routes.py"],
                                "forbidden_patterns": ["app-backend/owners/scan_routes.py::compatibility"],
                                "verification_command_ids": ["owner_scan_routes_check"],
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "repair-task", role="executor")

    assert packet["task"]["execution_mode"] == "change_request_repair"
    assert packet["task"]["goal"] == "scan_routes.py still advertises compatibility"
    assert packet["task"]["repair"]["cr_id"] == "cr-1"
    assert packet["boundary"]["write_scope"] == ["app-backend/owners/scan_routes.py"]
    assert packet["verification"]["affected_tests"] == []
    assert packet["verification"]["repair_command_ids"] == ["owner_scan_routes_check"]
    assert packet["task"]["original_task_background"]["acceptance"] == ["Full mission acceptance stays as background."]


def test_prep_packet_records_prompt_packet_evidence_without_prompt_hard_gate(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "prompt-task": {
                        "status": "ready",
                        "write_scope": ["src/app.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "prompt-task", role="executor")
    prompt = packet["prompt"]
    packet_without_prompt = dict(packet)
    packet_without_prompt.pop("prompt")

    assert prompt["template_id"] == "orchx.worker.executor.launcher"
    assert prompt["template_version"] == "v1"
    assert len(prompt["template_hash"]) == 16
    assert prompt["rendered_packet_hash"] == stable_packet_hash(packet_without_prompt)
    assert prompt["hard_gate"] is False


def test_verifier_prep_packet_carries_zero_trust_browser_evidence_rules(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "verifier-task": {
                        "status": "review",
                        "write_scope": ["src/app.py"],
                        "affected_tests": ["tests/test_app.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "verifier-task", role="verifier")
    rules = " ".join(packet["agent_rules"])
    evidence = " ".join(packet["verification"]["evidence_required"])

    assert "zero trust" in rules
    assert "structured evidence" in rules
    assert "docs-only" in rules
    assert "blocked evidence" in rules
    assert "screenshots" in rules
    assert "real click/input evidence" in rules
    assert "browser screenshot/report" in evidence


def test_architect_prep_packet_carries_task_card_quality_rules(tmp_path: Path) -> None:
    write_config(tmp_path)
    (tmp_path / "backend").mkdir()
    (tmp_path / "state/tasks.json").parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "architect-task": {
                        "status": "ready",
                        "write_scope": ["profiles/default/missions/new.md"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    packet = build_prep_packet(tmp_path, load_config(tmp_path), "architect-task", role="architect")
    rules = " ".join(packet["agent_rules"])
    evidence = " ".join(packet["verification"]["evidence_required"])

    assert "forbidden_scope" in rules
    assert "rejection conditions" in rules
    assert "browser click/input screenshots" in rules
    assert "public facades" in rules
    assert "private cross-app imports" in rules
    assert "orchestration names" in rules
    assert "write_scope/read_scope/forbidden_scope" in evidence
