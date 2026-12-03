import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.knowledge.shadow import build_shadow_index, context_for_task, impact_for_paths, query_file  # noqa: E402


def write_sample_workspace(root: Path) -> None:
    (root / "src/pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/pkg/app.py").write_text("from .utils import helper\n\nhelper()\n", encoding="utf-8")
    (root / "src/pkg/utils.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (root / "tests/test_app.py").write_text("from src.pkg.app import helper\n\n\ndef test_app():\n    assert helper\n", encoding="utf-8")


def test_shadow_index_records_imports_reverse_edges_and_tests(tmp_path: Path) -> None:
    write_sample_workspace(tmp_path)

    index = build_shadow_index(tmp_path)

    assert index["counts"]["code_files"] == 3
    assert index["imports"]["src/pkg/app.py"] == ["src/pkg/utils.py"]
    assert "src/pkg/app.py" in index["imported_by"]["src/pkg/utils.py"]

    result = query_file(index, "src/pkg/app.py")
    assert result["found"] is True
    assert result["imports"] == ["src/pkg/utils.py"]
    assert "tests/test_app.py" in result["affected_tests"]


def test_shadow_impact_and_task_context_are_agent_friendly(tmp_path: Path) -> None:
    write_sample_workspace(tmp_path)
    index = build_shadow_index(tmp_path)

    impact = impact_for_paths(index, ["src/pkg/app.py"], depth=1)

    assert "src/pkg/utils.py" in impact["impact_set"]
    assert "tests/test_app.py" in impact["impact_set"]
    assert "tests/test_app.py" in impact["affected_tests"]

    context = context_for_task(
        index,
        {
            "id": "sample-task",
            "write_scope": ["src/pkg/app.py"],
            "read_scope": [],
        },
        role="verifier",
    )
    assert context["task_id"] == "sample-task"
    assert context["role"] == "verifier"
    assert "src/pkg/utils.py" in context["impact_set"]
    assert "tests/test_app.py" in context["affected_tests"]
    assert context["verify_focus"]
