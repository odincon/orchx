import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.execution.worker_receipts import (  # noqa: E402
    parse_bugfix_receipt_text,
    persist_bugfix_receipt,
    validate_bugfix_receipt,
)


def write_task(root: Path) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state/tasks.json").write_text(
        json.dumps({"tasks": {"fix-task": {"attempt": 2, "status": "review", "write_scope": ["src/app.py"]}}}),
        encoding="utf-8",
    )


def test_parse_bugfix_receipt_marker_from_worker_log() -> None:
    payload = parse_bugfix_receipt_text(
        """
        final:
        ```json
        ORCHX_BUGFIX_RECEIPT {
          "reproduction": "click save",
          "root_cause": "state was not persisted",
          "invariant": "save roundtrip keeps content",
          "changed_paths": ["src/app.py"],
          "tests": ["pytest tests/test_app.py"],
          "not_a_temporary_patch": true
        }
        ```
        """
    )

    assert payload["root_cause"] == "state was not persisted"
    assert payload["changed_paths"] == ["src/app.py"]


def test_validate_bugfix_receipt_requires_invariant_and_tests() -> None:
    result = validate_bugfix_receipt({"reproduction": "x", "root_cause": "y"})

    assert result["status"] == "blocked"
    assert "invariant" in result["missing_fields"]
    assert "tests" in result["missing_fields"]


def test_persist_bugfix_receipt_records_missing_status(tmp_path: Path) -> None:
    write_task(tmp_path)
    log = tmp_path / "worker.log"
    log.write_text("worker finished without marker", encoding="utf-8")

    payload = persist_bugfix_receipt(tmp_path, "fix-task", log_path=log)

    assert payload["status"] == "missing"
    saved = json.loads((tmp_path / "state/runs/fix-task/2/bugfix_receipt.json").read_text(encoding="utf-8"))
    assert saved["status"] == "missing"
