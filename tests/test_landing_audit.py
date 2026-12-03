import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.shared.common import safe_name  # noqa: E402
from orchx.supervision.landing_audit import build_landing_audit  # noqa: E402


def write_config(root: Path) -> dict:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "."',
            ]
        ),
        encoding="utf-8",
    )
    return {"orchx": {"state_dir": "state"}, "workspace": {"root": ".", "target": "."}}


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "state/tasks.json").write_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2), encoding="utf-8")


def write_sync(root: Path, task_id: str, payload: dict) -> None:
    path = root / "state/runs" / safe_name(task_id) / "1" / "sync_back_receipt.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"task_id": task_id, "attempt": 1, **payload}, ensure_ascii=False, indent=2), encoding="utf-8")


def write_evidence_manifest(root: Path, task_id: str, artifacts: list[dict]) -> None:
    path = root / "state/evidence" / safe_name(task_id) / "1" / "artifact_manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"status": "ok", "task_id": task_id, "attempt": 1, "artifact_count": len(artifacts), "artifacts": artifacts}),
        encoding="utf-8",
    )


def test_landing_audit_flags_sync_artifact_and_scope_conflicts(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    tasks = {
        "demo-s160-verified-no-sync": {
            "status": "verified",
            "verify_status": "verified",
            "write_scope": ["src/a.ts"],
            "acceptance": ["Change source code"],
            "evidence": ["supervisor approved"],
        },
        "demo-s160-zero-code": {
            "status": "verified",
            "verify_status": "verified",
            "write_scope": ["src/b.ts"],
            "acceptance": ["Change source code"],
            "evidence": ["supervisor approved"],
        },
        "demo-s160-browser-missing": {
            "status": "verified",
            "verify_status": "verified",
            "write_scope": ["src/ui.tsx"],
            "acceptance": ["Verify browser screenshot evidence"],
            "evidence": ["supervisor approved"],
        },
        "demo-s160-scope-escape": {
            "status": "verified",
            "verify_status": "verified",
            "write_scope": ["src/inside.ts"],
            "acceptance": ["Change source code"],
            "evidence": ["supervisor approved"],
        },
        "demo-s160-sync-blocked": {
            "status": "verified",
            "verify_status": "verified",
            "write_scope": ["src/blocked.ts"],
            "acceptance": ["Change source code"],
            "evidence": ["supervisor approved"],
        },
    }
    write_tasks(tmp_path, tasks)
    write_sync(tmp_path, "demo-s160-zero-code", {"status": "ok", "changed_count": 0, "changed": []})
    write_sync(
        tmp_path,
        "demo-s160-browser-missing",
        {"status": "ok", "changed_count": 1, "changed": [{"path": "src/ui.tsx"}]},
    )
    write_sync(
        tmp_path,
        "demo-s160-scope-escape",
        {"status": "ok", "changed_count": 1, "changed": [{"path": "src/outside.ts"}]},
    )
    write_sync(
        tmp_path,
        "demo-s160-sync-blocked",
        {"status": "blocked", "changed_count": 0, "changed": []},
    )

    audit = build_landing_audit(tmp_path, config, sprint="160")
    codes = {item["code"] for item in audit["findings"]}

    assert audit["task_count"] == 5
    assert "verified_without_sync_back" in codes
    assert "verified_without_changed_paths" in codes
    assert "browser_evidence_missing" in codes
    assert "changed_path_outside_write_scope" in codes
    assert "sync_back_not_ok" in codes


def test_landing_audit_counts_task_scoped_evidence_manifest_screenshots(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    task_id = "demo-s160-browser-with-evidence"
    write_tasks(
        tmp_path,
        {
            task_id: {
                "status": "verified",
                "verify_status": "verified",
                "write_scope": ["src/ui.tsx"],
                "acceptance": ["Verify browser screenshot evidence"],
                "evidence": ["screenshot state/evidence/demo-s160-browser-with-evidence/1/artifacts/browser/demo-s160-browser-with-evidence/demo-s160-browser-with-evidence__home__20260524T153012Z.png"],
            }
        },
    )
    write_sync(tmp_path, task_id, {"status": "ok", "changed_count": 1, "changed": [{"path": "src/ui.tsx"}]})
    screenshot_path = "state/evidence/demo-s160-browser-with-evidence/1/artifacts/browser/demo-s160-browser-with-evidence/demo-s160-browser-with-evidence__home__20260524T153012Z.png"
    write_evidence_manifest(tmp_path, task_id, [{"path": screenshot_path, "exists": True, "size": 3}])

    audit = build_landing_audit(tmp_path, config, sprint="160")

    assert audit["summary"]["screenshot_count"] == 1
    assert "browser_evidence_missing" not in {item["code"] for item in audit["findings"]}
