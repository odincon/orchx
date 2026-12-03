import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.policy.detectors import detector_registry, detector_registry_findings, detector_status_for_task  # noqa: E402
from orchx.policy.module_deps import load_module_deps_policy, module_dependency_findings  # noqa: E402
from orchx.policy.owners import load_module_registry, load_owner_policy, module_for_path, owner_for_path  # noqa: E402
from orchx.policy.approval import evaluate_approval_gate  # noqa: E402
from orchx.policy.scope_guard import classify_path, split_strict_artifact_violations, strict_artifact_delete_changes  # noqa: E402


def test_owner_policy_maps_core_modules() -> None:
    policy = load_owner_policy(ROOT)

    assert owner_for_path(policy, "src/orchx/execution/isolated_workspace.py") == "orchx-execution-owner"
    assert owner_for_path(policy, "src/orchx/monitoring/view_models.py") == "orchx-monitoring-owner"
    assert owner_for_path(policy, "src/orchx/cli/__init__.py") == "orchx-cli-owner"
    assert owner_for_path(policy, "src/orchx/config/workflow_state.py") == "orchx-config-owner"
    assert owner_for_path(policy, "policies/modules.yaml") == "orchx-policy-owner"
    assert owner_for_path(policy, "README.md") == "orchx-root-owner"
    assert owner_for_path(policy, "docs/ORCHX_CONTROL_PLANE_CLEANUP_2026-06-04.md") == "orchx-docs-owner"
    assert owner_for_path(policy, "web/src/App.jsx") == "orchx-monitoring-owner"
    assert owner_for_path(policy, "scripts/run-worker.sh") == "orchx-runtime-owner"
    assert owner_for_path(policy, "profiles/demo-current/context.md") == ""


def test_module_registry_is_owner_and_dependency_truth_source() -> None:
    registry = load_module_registry(ROOT)
    deps = load_module_deps_policy(ROOT)

    assert sorted(registry["modules"]) == sorted(deps["modules"])
    assert registry["modules"]["cli"]["allowed_deps"] == deps["modules"]["cli"]
    assert registry["modules"]["policy"]["allowed_deps"] == ["shared"]
    assert deps["modules"]["policy"] == ["shared"]
    assert registry["modules"]["policy"]["module_id"] == "policy"
    assert registry["modules"]["policy"]["module_owner"] == "orchx-policy-owner"
    assert isinstance(registry["modules"]["policy"]["protected_paths"], list)
    assert isinstance(registry["modules"]["policy"]["detector_ids"], list)
    assert "visible-write-browser-evidence" in registry["modules"]["policy"]["detector_ids"]
    assert isinstance(registry["modules"]["policy"]["approval_categories"], list)


def test_all_core_python_files_have_unique_owner() -> None:
    policy = load_owner_policy(ROOT)
    unmapped = []
    for path in sorted((ROOT / "src" / "orchx").rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if not module_for_path(policy, rel) or not owner_for_path(policy, rel):
            unmapped.append(rel)

    assert unmapped == []


def test_module_deps_checker_accepts_current_repo_policy() -> None:
    assert module_dependency_findings(ROOT) == []


def test_module_deps_checker_reports_forbidden_import_and_profile_binding(tmp_path: Path) -> None:
    (tmp_path / "policies").mkdir(parents=True)
    (tmp_path / "src/orchx/state").mkdir(parents=True)
    (tmp_path / "src/orchx/state/bad.py").write_text(
        "from orchx.execution import isolated_workspace\nfrom orchx.execution import _internal\nfrom orchx.execution._internal import secret\nimport orchx.execution._internal.secret\nPROFILE = 'profiles/demo-current'\n",
        encoding="utf-8",
    )
    (tmp_path / "policies/owner.yaml").write_text(
        """
{
  "version": 1,
  "modules": {
    "state": {"owner": "state-owner", "paths": ["src/orchx/state/**"]},
    "execution": {"owner": "execution-owner", "paths": ["src/orchx/execution/**"]}
  }
}
""",
        encoding="utf-8",
    )
    (tmp_path / "policies/module-deps.yaml").write_text(
        """
{
  "version": 1,
  "modules": {
    "state": [],
    "execution": []
  },
  "forbidden_import_prefixes": {
    "src/orchx": ["profiles/demo-current"]
  }
}
""",
        encoding="utf-8",
    )

    findings = module_dependency_findings(tmp_path)
    kinds = {item["kind"] for item in findings}

    assert "module_dependency_violation" in kinds
    assert "forbidden_profile_binding" in kinds
    assert "internal_import_violation" in kinds


def test_scope_guard_classifies_strict_artifacts() -> None:
    strict, ordinary = split_strict_artifact_violations(
        [
            {"path": "state/evidence/task/1/artifact_manifest.json", "action": "modify"},
            {"path": "src/app.py", "action": "modify"},
        ]
    )

    assert classify_path("tests/test_app.py") == "test"
    assert classify_path("orchx_runtime_health.test.mjs") == "test"
    assert classify_path("src/components/widget.test.tsx") == "test"
    assert strict[0]["artifact_class"] == "evidence"
    assert ordinary[0]["path"] == "src/app.py"
    assert strict_artifact_delete_changes([{"path": "tests/test_app.py", "action": "delete"}])


def test_detector_status_exposes_project_neutral_results() -> None:
    result = detector_status_for_task(
        {
            "detectors": ["visible-write-browser-evidence", "no-worker-self-report"],
            "visible_write_required": True,
            "evidence": [
                "supervisor: reviewed",
                "artifact: state/evidence/task/1/artifacts/browser/task/task__save__20260606T010203Z.png",
                "input transcript: click save",
            ],
        }
    )

    assert result["status"] == "pass"
    assert result["blocking_count"] == 0
    assert [item["name"] for item in result["detectors"]] == [
        "visible-write-browser-evidence",
        "no-worker-self-report",
    ]
    assert result["detectors"][0]["owner"] == "orchx-policy-owner"


def test_detector_registry_exposes_owner_and_canary_tests() -> None:
    registry = detector_registry()

    browser = registry["visible-write-browser-evidence"]
    assert browser["owner"] == "orchx-policy-owner"
    assert browser["predicate"]
    assert browser["evidence_required"] == ["screenshot", "click_or_input_transcript"]
    assert browser["shortcuts_forbidden"]
    assert browser["severity_policy"]["structured_missing"] == "blocking"
    assert browser["canary_tests"]
    assert detector_registry_findings(ROOT) == []


def test_approval_gate_consumes_pre_approval_as_structured_blocker() -> None:
    result = evaluate_approval_gate(
        {
            "pre_approval": {
                "status": "blocked",
                "reason": "browser_acceptance_evidence_missing",
                "checks": {"acceptance_consistency": {"ok": False, "reason": "browser_acceptance_evidence_missing"}},
            }
        }
    ).to_dict()

    assert result["status"] == "blocked"
    assert result["blockers"][0]["kind"] == "pre_approval"
    assert result["blockers"][0]["reason"] == "browser_acceptance_evidence_missing"


def test_approval_gate_blocks_nonterminal_worker_receipt_as_non_overridable() -> None:
    result = evaluate_approval_gate(
        {
            "attempt": 2,
            "run_id": "run-2",
            "run_receipt": {
                "status": "review",
                "attempt": 2,
                "run_id": "run-2",
                "finished_at": None,
                "blocked_reason": "missing_context",
            },
        }
    )

    assert result.status == "blocked"
    assert result.non_overridable_blockers == [
        {"kind": "worker_run_receipt", "reason": "run_receipt_nonterminal:review"}
    ]


def test_approval_gate_accepts_current_terminal_worker_receipt() -> None:
    result = evaluate_approval_gate(
        {
            "attempt": 2,
            "run_id": "run-2",
            "run_receipt": {
                "status": "succeeded",
                "attempt": 2,
                "run_id": "run-2",
                "finished_at": "2026-07-23T00:00:00Z",
                "exit_code": 0,
            },
        }
    )

    assert result.status == "pass"


def test_approval_gate_treats_text_detector_as_advisory_not_blocker() -> None:
    result = evaluate_approval_gate(
        {
            "detectors": ["no-worker-self-report"],
            "evidence": ["worker: looks done"],
        }
    ).to_dict()

    assert result["status"] == "pass"
    assert result["blockers"] == []
    assert result["warnings"][0]["kind"] == "detector_advisory"


def test_approval_gate_blocks_structured_browser_detector_failure() -> None:
    result = evaluate_approval_gate(
        {
            "detectors": ["visible-write-browser-evidence"],
            "visible_write_required": True,
            "artifact_manifest": {
                "status": "ok",
                "artifact_count": 1,
                "artifacts": [{"path": "state/evidence/task/1/artifacts/browser/task/task__save.png"}],
            },
        }
    ).to_dict()

    assert result["status"] == "blocked"
    assert result["blockers"][0]["kind"] == "detector_status"
    assert result["blockers"][0]["status"] == "missing"
