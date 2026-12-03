import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.cli import main  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402
from orchx.supervision.global_review import (  # noqa: E402
    adjudicate_finding,
    build_gate_result,
    build_global_review_summary,
    build_implementation_map,
    emit_task_draft,
    list_findings,
    load_implementation_map,
    persist_scan,
    run_alignment,
)
from orchx.supervision.supervisor_agent import build_supervisor_checkpoint  # noqa: E402


def write_config(root: Path, *, mode: str = "report_only") -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[profile]",
                'id = "sample"',
                'dir = "profiles/sample"',
                "[global_review]",
                "enabled = true",
                f'mode = "{mode}"',
                'state_dir = "state/global-review"',
                'block_checkpoint_on = ["critical"]',
                "require_fresh_run_for_checkpoint = true",
                "[global_review.cartographer]",
                'provider = "codex54"',
                'reasoning_effort = "low"',
                "incremental = true",
                'max_context_level = "L2"',
                "[global_review.warden]",
                'provider = "codex55"',
                'reasoning_effort = "high"',
                'max_context_level = "L3"',
                "",
            ]
        ),
        encoding="utf-8",
    )


def write_workspace(root: Path) -> None:
    workspace = root / "workspace"
    (workspace / "src/api").mkdir(parents=True)
    (workspace / "src/api/quotes.ts").write_text("export function GET() { return Response.json({ ok: true }) }\n", encoding="utf-8")
    (workspace / "package.json").write_text(
        json.dumps({"scripts": {"test": "jest", "typecheck": "tsc --noEmit"}}),
        encoding="utf-8",
    )


def run_git(repo: Path, *args: str) -> None:
    completed = subprocess.run(["git", "-C", str(repo), *args], text=True, capture_output=True, check=False)
    assert completed.returncode == 0, completed.stderr


def init_workspace_git(root: Path) -> None:
    workspace = root / "workspace"
    subprocess.run(["git", "init", str(workspace)], text=True, capture_output=True, check=True)
    run_git(workspace, "config", "user.email", "orchx-test@example.com")
    run_git(workspace, "config", "user.name", "OrchX Test")
    run_git(workspace, "add", "src/api/quotes.ts", "package.json")
    run_git(workspace, "commit", "-m", "initial")


def write_ledger(root: Path, *, acceptance: str = "missing/surface", severity: str = "critical") -> None:
    ledger = root / "profiles/sample/requirements/requirement-ledger.yaml"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(
        "\n".join(
            [
                "requirements:",
                "  - requirement_id: REQ-001",
                "    title: Quote route must be governed",
                "    source: test",
                "    invariant: Quote API behavior must have implementation and evidence policy",
                f"    severity: {severity}",
                "    owners:",
                "      - sample-owner",
                "    acceptance_surfaces:",
                f"      - {acceptance}",
                "    expected_evidence:",
                "      - browser screenshot",
                "    tags:",
                "      - quote",
                "",
            ]
        ),
        encoding="utf-8",
    )


def test_cartographer_scan_persists_hashed_manifest(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)

    config = load_config(tmp_path)
    implementation_map = build_implementation_map(tmp_path, config, profile="sample")
    result = persist_scan(tmp_path, config, implementation_map)

    map_path = Path(result["paths"]["map"])
    manifest = result["manifest"]
    assert map_path.exists()
    assert Path(result["paths"]["report"]).exists()
    assert implementation_map["producer_role"] == "cartographer"
    assert implementation_map["route_map"]["count"] == 1
    assert "requirement_ledger_missing" in {item["kind"] for item in implementation_map["unknowns"]}
    assert manifest["implementation_map_sha256"] == implementation_map["sha256"]
    assert load_implementation_map(map_path)["sha256"] == implementation_map["sha256"]


def test_cartographer_scan_ignores_generated_build_outputs(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    generated = tmp_path / "workspace/.next/server/app/api/generated/route.js"
    generated.parent.mkdir(parents=True)
    generated.write_text("export function GET() {}\n", encoding="utf-8")
    review_artifact = tmp_path / "workspace/state/global-review/maps/old/api/route.ts"
    review_artifact.parent.mkdir(parents=True)
    review_artifact.write_text("export function GET() {}\n", encoding="utf-8")
    (tmp_path / "workspace/package-lock.json").write_text('{"name":"lock with browser trace"}', encoding="utf-8")

    implementation_map = build_implementation_map(tmp_path, load_config(tmp_path), profile="sample")
    route_paths = {item["path"] for item in implementation_map["route_map"]["entries"]}
    evidence_paths = {item["path"] for item in implementation_map["evidence_policy_map"]["files"]}

    assert "src/api/quotes.ts" in route_paths
    assert ".next/server/app/api/generated/route.js" not in route_paths
    assert "state/global-review/maps/old/api/route.ts" not in route_paths
    assert "package-lock.json" not in evidence_paths


def test_warden_alignment_records_deduped_findings_and_does_not_mutate_tasks(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_ledger(tmp_path, acceptance="missing/surface")
    tasks_path = tmp_path / "state/tasks.json"
    tasks_path.parent.mkdir()
    tasks_path.write_text(json.dumps({"tasks": {"sample-task": {"status": "ready"}}}), encoding="utf-8")
    before = tasks_path.read_text(encoding="utf-8")

    config = load_config(tmp_path)
    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    alignment = run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(scan["paths"]["map"]))
    second = run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(scan["paths"]["map"]))
    fresh_scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    third = run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(fresh_scan["paths"]["map"]))

    findings = list_findings(tmp_path, config, open_only=True)
    assert len(findings) == 1
    assert findings[0]["status"] == "open"
    assert findings[0]["type"] == "requirement_unmapped"
    assert alignment["alignment"]["summary"]["recorded_finding_count"] == 1
    assert second["alignment"]["summary"]["duplicate_finding_count"] == 1
    assert third["alignment"]["summary"]["duplicate_finding_count"] == 1
    assert tasks_path.read_text(encoding="utf-8") == before


def test_supervisor_adjudication_accept_enables_emit_task_dry_run(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_ledger(tmp_path, acceptance="missing/surface", severity="high")
    config = load_config(tmp_path)
    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(scan["paths"]["map"]))
    finding_id = list_findings(tmp_path, config, open_only=True)[0]["finding_id"]

    decision = adjudicate_finding(
        tmp_path,
        config,
        finding_id,
        "accept",
        rationale="real gap; emit follow-up task",
        evidence_refs=["alignment_report.md"],
        artifact_refs=[scan["paths"]["map"]],
    )
    draft = emit_task_draft(tmp_path, config, finding_id, dry_run=True)

    assert decision["finding"]["status"] == "accepted"
    assert draft["task"]["schema_version"] == 2
    assert draft["task"]["task_kind"] == "global_review_followup"
    assert "state/global-review/**" in draft["task"]["forbidden_scope"]


def test_gate_report_only_warns_and_gate_mode_blocks_until_waived(tmp_path: Path) -> None:
    write_config(tmp_path, mode="gate")
    write_workspace(tmp_path)
    init_workspace_git(tmp_path)
    write_ledger(tmp_path, acceptance="missing/surface", severity="critical")
    config = load_config(tmp_path)
    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(scan["paths"]["map"]))

    gate = build_gate_result(tmp_path, config)
    finding_id = gate["blocking_findings"][0]["finding_id"]
    assert gate["blocking"] is True
    assert gate["status"] == "fail"

    adjudicate_finding(tmp_path, config, finding_id, "waive", rationale="Supervisor accepts risk for this checkpoint")
    gate_after = build_gate_result(tmp_path, config)
    assert gate_after["blocking"] is False
    assert gate_after["status"] == "pass"


def test_gate_mode_requires_fresh_scan_and_alignment(tmp_path: Path) -> None:
    write_config(tmp_path, mode="gate")
    write_workspace(tmp_path)
    config = load_config(tmp_path)

    empty_gate = build_gate_result(tmp_path, config)
    assert empty_gate["blocking"] is True
    assert "fresh_scan_missing" in {item["kind"] for item in empty_gate["freshness"]["blockers"]}

    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    scan_only_gate = build_gate_result(tmp_path, config)
    assert scan_only_gate["blocking"] is True
    assert "fresh_alignment_missing" in {item["kind"] for item in scan_only_gate["freshness"]["blockers"]}
    assert scan["implementation_map"]["sha256"]


def test_report_only_never_blocks_checkpoint(tmp_path: Path) -> None:
    write_config(tmp_path, mode="report_only")
    write_workspace(tmp_path)
    write_ledger(tmp_path, acceptance="missing/surface", severity="critical")
    config = load_config(tmp_path)
    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(scan["paths"]["map"]))

    gate = build_gate_result(tmp_path, config)
    assert gate["status"] == "warn"
    assert gate["blocking"] is False
    assert gate["ack_required"] is True
    assert gate["ack_reason"] == "report_only_open_block_severity_findings"


def test_checkpoint_commit_is_decorated_and_blocked_by_global_gate(tmp_path: Path, capsys) -> None:
    write_config(tmp_path, mode="gate")
    write_workspace(tmp_path)
    init_workspace_git(tmp_path)
    write_ledger(tmp_path, acceptance="missing/surface", severity="critical")
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "verified-slice": {
                        "status": "verified",
                        "verify_status": "verified",
                        "write_scope": ["src/api/quotes.ts"],
                        "evidence": ["pytest -q: passed"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "workspace/src/api/quotes.ts").write_text("export function GET() { return Response.json({ changed: true }) }\n", encoding="utf-8")
    config = load_config(tmp_path)
    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(scan["paths"]["map"]))

    exit_code = main(["--root", str(tmp_path), "checkpoint", "status", "--json"])
    plan = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert plan["global_review"]["blocking"] is True
    supervisor = build_supervisor_checkpoint(
        tmp_path,
        config,
        [],
        message="checkpoint: supervisor blocked",
        apply=False,
        allow_uncovered=False,
    )
    assert supervisor["status"] == "blocked"
    assert supervisor["plan"]["global_review"]["blocking"] is True

    exit_code = main(["--root", str(tmp_path), "checkpoint", "commit", "--message", "checkpoint: blocked", "--json"])
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "global-review gate is blocking" in captured.err


def test_warden_rejects_hash_mismatched_implementation_map(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_ledger(tmp_path, acceptance="src/api/quotes.ts")
    config = load_config(tmp_path)
    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    map_path = Path(scan["paths"]["map"])
    payload = json.loads(map_path.read_text(encoding="utf-8"))
    payload["route_map"]["count"] = 999
    map_path.write_text(json.dumps(payload), encoding="utf-8")

    try:
        run_alignment(tmp_path, config, profile="sample", implementation_map_path=map_path)
    except ValueError as exc:
        assert "hash mismatch" in str(exc)
    else:
        raise AssertionError("expected hash mismatch failure")


def test_cli_global_review_flow_and_summary(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_ledger(tmp_path, acceptance="missing/surface")

    exit_code = main(["--root", str(tmp_path), "global-review", "scan", "--profile", "sample", "--json"])
    scan = json.loads(capsys.readouterr().out)
    assert exit_code == 0

    exit_code = main(
        [
            "--root",
            str(tmp_path),
            "global-review",
            "align",
            "--profile",
            "sample",
            "--implementation-map",
            scan["paths"]["map"],
            "--json",
        ]
    )
    alignment = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert alignment["alignment"]["summary"]["recorded_finding_count"] == 1

    exit_code = main(["--root", str(tmp_path), "global-review", "findings", "--open", "--json"])
    findings = json.loads(capsys.readouterr().out)["findings"]
    assert exit_code == 0
    assert len(findings) == 1

    summary = build_global_review_summary(tmp_path, load_config(tmp_path))
    assert summary["gate"]["mode"] == "report_only"
    assert summary["open_finding_counts"]["critical"] == 1


def test_cli_emit_task_defaults_to_dry_run(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    write_ledger(tmp_path, acceptance="missing/surface")
    config = load_config(tmp_path)
    scan = persist_scan(tmp_path, config, build_implementation_map(tmp_path, config, profile="sample"))
    run_alignment(tmp_path, config, profile="sample", implementation_map_path=Path(scan["paths"]["map"]))
    finding_id = list_findings(tmp_path, config, open_only=True)[0]["finding_id"]
    adjudicate_finding(tmp_path, config, finding_id, "accept", rationale="emit draft")

    exit_code = main(["--root", str(tmp_path), "global-review", "emit-task", finding_id, "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["dry_run"] is True
    assert payload["task"]["id"].startswith("global-review-")
