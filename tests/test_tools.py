import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.tools import list_tool_specs, run_context_provider  # noqa: E402


def write_workspace(root: Path) -> None:
    (root / "src/pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "src/pkg/app.py").write_text("from .utils import helper\n\nhelper()\n", encoding="utf-8")
    (root / "src/pkg/utils.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (root / "src/pkg/copy.py").write_text("def helper():\n    return 1\n", encoding="utf-8")
    (root / "tests/test_app.py").write_text("from src.pkg.app import helper\n\n\ndef test_app():\n    assert helper\n", encoding="utf-8")
    (root / ".env.local").write_text("TOKEN=secret\n", encoding="utf-8")


def test_tool_specs_are_advisory_and_read_only() -> None:
    tools = {item["name"]: item for item in list_tool_specs()}

    assert tools["orchx-shadow"]["available"] is True
    assert tools["orchx-shadow"]["can_write"] is False
    assert tools["orchx-shadow"]["mutates_orchx_state"] is False
    assert tools["ailice-advisory"]["can_write"] is False


def test_orchx_shadow_provider_builds_agent_context(tmp_path: Path) -> None:
    write_workspace(tmp_path)

    payload = run_context_provider("orchx-shadow", tmp_path, changed_paths=["src/pkg/app.py"])

    assert payload["provider"] == "orchx-shadow"
    assert payload["permissions"]["can_write_workspace"] is False
    assert payload["shadow"]["counts"]["code_files"] == 4
    assert "src/pkg/utils.py" in payload["impact_set"]
    assert "tests/test_app.py" in payload["suggested_tests"]
    assert any(item["path"] == "src/pkg/app.py" for item in payload["large_files"])
    assert any(item["type"] == "exact_content" for item in payload["duplicate_risks"])
    assert all(".env.local" not in str(item) for item in payload["duplicate_risks"])
