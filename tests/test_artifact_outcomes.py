from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.supervision.artifact_outcomes import build_task_outcome_gate, classify_artifact_path
from orchx.domains.supervision.outcomes import classify_artifact_path as domain_classify_artifact_path


def test_artifact_classifier_is_project_neutral() -> None:
    assert classify_artifact_path("src/lib/utils.ts") == "source"
    assert classify_artifact_path("app-ui/src/**") == "source"
    assert classify_artifact_path("tests/unit/test_utils.py") == "test"
    assert classify_artifact_path("docs/adr.md") == "docs"
    assert classify_artifact_path("contracts/schema/app.json") == "contract"
    assert classify_artifact_path("package.json") == "config"
    assert domain_classify_artifact_path("src/lib/utils.ts") == "source"


def test_outcome_gate_flags_docs_only_for_source_mission() -> None:
    config = {
        "autopilot": {
            "outcome_gate": {
                "primary_artifact_kinds": ["source", "test"],
                "supporting_artifact_kinds": ["docs", "state", "generated"],
                "docs_only_allowed": False,
                "require_behavior_evidence": False,
            }
        }
    }
    task = {"write_scope": ["src/app.ts", "docs/note.md"]}
    delta = {
        "tasks": {
            "sample": {
                "changed_count": 1,
                "changes": [{"status": "modified", "path": "docs/note.md"}],
            }
        }
    }

    gate = build_task_outcome_gate(config, "sample", task, delta)

    assert gate["status"] == "warning"
    assert gate["docs_only"] is True
    assert any(item["code"] == "docs_only_not_allowed" for item in gate["findings"])


def test_outcome_gate_allows_documentation_mission() -> None:
    config = {"autopilot": {"outcome_gate": {"require_behavior_evidence": False}}}
    task = {"write_scope": ["docs/note.md"], "expected_artifact_kinds": ["docs"]}
    delta = {
        "tasks": {
            "docs-task": {
                "changed_count": 1,
                "changes": [{"status": "modified", "path": "docs/note.md"}],
            }
        }
    }

    gate = build_task_outcome_gate(config, "docs-task", task, delta)

    assert gate["status"] == "ok"
    assert gate["primary_hits"] == ["docs"]


def test_outcome_gate_infers_source_from_task_kind_and_blocks_docs_only() -> None:
    config = {"autopilot": {"outcome_gate": {"require_behavior_evidence": False}}}
    task = {
        "task_kind": "frontend-surface",
        "write_scope": ["app-ui/src/**", "app-ui/docs/note.md"],
    }
    delta = {
        "tasks": {
            "ui-task": {
                "changed_count": 1,
                "changes": [{"status": "modified", "path": "app-ui/docs/note.md"}],
            }
        }
    }

    gate = build_task_outcome_gate(config, "ui-task", task, delta)

    assert gate["status"] == "warning"
    assert gate["policy"]["primary_artifact_kinds"] == ["source"]
    assert any(item["code"] == "docs_only_not_allowed" for item in gate["findings"])
