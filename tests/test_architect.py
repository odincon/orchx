import json
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.planning.architect import apply_architect_proposal, draft_architect_proposal, run_architect_proposal  # noqa: E402
from orchx.cli import main  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402
from orchx.planning.lane_plan import REQUIRED_TASK_FIELDS  # noqa: E402


def write_config(root: Path) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                'missions_dir = "missions"',
                'templates_dir = "templates"',
                "[logging]",
                'dir = "state/logs"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                'roots = ["backend", "ui"]',
                "[profile]",
                'id = "demo-current"',
                "default_sprint = 1",
                "[dispatch]",
                "parallel = 2",
                "[sprint_modules]",
                "sprint_1 = []",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "missions").mkdir(parents=True, exist_ok=True)


def write_workspace(root: Path) -> None:
    for path in [
        "workspace/backend/contracts",
        "workspace/backend/tests",
        "workspace/ui/src",
        "workspace/ui/scripts",
        "workspace/ui/tests",
    ]:
        (root / path).mkdir(parents=True, exist_ok=True)
    (root / "workspace/ui/scripts/click-verifier.mjs").write_text("// verifier\n", encoding="utf-8")


def write_goal(root: Path, text: str) -> Path:
    path = root / "macro-goal.md"
    path.write_text(text, encoding="utf-8")
    return path


def load_tasks(root: Path) -> dict[str, dict]:
    path = root / "state" / "tasks.json"
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8")).get("tasks", {})


def proposal_task(proposal: dict, template_id: str) -> dict:
    for item in proposal["tasks"]:
        if item["template_id"] == template_id:
            return item
    raise AssertionError(f"missing template {template_id}")


def test_architect_draft_generates_required_task_cards_and_risk(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(
        tmp_path,
        "\n".join(
            [
                "# MVP macro",
                "- Add click verifier coverage for Assistant utility flow",
                "- Add backend contract for app install manifest",
            ]
        ),
    )
    config = load_config(tmp_path)

    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="83")

    assert proposal["proposal_id"].startswith("architect-s83-")
    assert Path(proposal["proposal_path"]).exists()
    assert Path(proposal["report_path"]).exists()
    assert proposal["summary"]["task_count"] == 2

    for item in proposal["tasks"]:
        task = item["task"]
        for field in REQUIRED_TASK_FIELDS:
            assert task[field], f"{item['task_id']} missing {field}"

    click_task = proposal_task(proposal, "click-verifier-gate")
    assert click_task["risk"]["level"] == "low"
    assert click_task["auto_apply"] is True

    backend_task = proposal_task(proposal, "backend-contract")
    assert backend_task["risk"]["level"] == "medium"
    assert backend_task["auto_apply"] is False
    assert backend_task["approval"]["status"] == "pending"


def test_architect_templates_emit_workspace_relative_test_commands(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(
        tmp_path,
        "\n".join(
            [
                "# MVP macro",
                "- Add frontend UI surface for Market app status panel",
                "- Add click verifier coverage for Market app status panel",
                "- Add backend contract for Market app status panel",
            ]
        ),
    )
    config = load_config(tmp_path)

    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="83")

    frontend_task = proposal_task(proposal, "frontend-surface")["task"]
    click_task = proposal_task(proposal, "click-verifier-gate")["task"]
    backend_task = proposal_task(proposal, "backend-contract")["task"]

    assert frontend_task["task_kind"] == "frontend-surface"
    assert frontend_task["expected_artifact_kinds"] == ["source"]
    assert frontend_task["outcome_policy"]["docs_only_allowed"] is False
    assert frontend_task["outcome_policy"]["mode"] == "strict"
    assert click_task["task_kind"] == "verification"
    assert backend_task["expected_artifact_kinds"] == ["contract", "test"]
    assert frontend_task["affected_tests"] == [
        "cd ui && npm run check:boundary",
        "cd ui && npx tsc --noEmit --pretty false",
        "cd ui && npm run build",
    ]
    assert click_task["affected_tests"] == ["bash scripts/run-click-verifier.sh"]
    assert backend_task["affected_tests"] == ["cd backend && pytest -q"]
    for item in (frontend_task, click_task, backend_task):
        assert not any("workspace/" in command for command in item["affected_tests"])


def test_architect_refines_frontend_surface_scope_to_discovered_owner(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    (tmp_path / "workspace/ui/src/apps/builtin/market").mkdir(parents=True)
    (tmp_path / "workspace/ui/src/apps/builtin/studio").mkdir(parents=True)
    goal_file = write_goal(tmp_path, "- Add frontend UI surface for Market app status panel\n")
    config = load_config(tmp_path)

    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="83")

    frontend_task = proposal_task(proposal, "frontend-surface")["task"]
    assert frontend_task["write_scope"] == ["ui/src/apps/builtin/market/**"]
    assert frontend_task["architect"]["scope_refinement"]["status"] == "narrowed"


def test_architect_apply_materializes_only_low_risk_tasks(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(
        tmp_path,
        "\n".join(
            [
                "# MVP macro",
                "- Add click verifier coverage for Assistant utility flow",
                "- Add backend contract for app install manifest",
            ]
        ),
    )
    config = load_config(tmp_path)
    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="83")

    result = apply_architect_proposal(tmp_path, config, proposal_id=proposal["proposal_id"])

    click_task = proposal_task(proposal, "click-verifier-gate")
    backend_task = proposal_task(proposal, "backend-contract")
    assert result["applied_task_ids"] == [click_task["task_id"]]
    assert result["deferred_task_ids"] == [backend_task["task_id"]]

    tasks = load_tasks(tmp_path)
    assert click_task["task_id"] in tasks
    assert backend_task["task_id"] not in tasks
    assert tasks[click_task["task_id"]]["goal"]
    assert list((tmp_path / "missions").glob("sprint-83-architect-*.md"))

    config_payload = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
    assert config_payload["sprint_modules"]["sprint_83"] == [click_task["task_id"]]


def test_architect_apply_dry_run_does_not_mutate_state_or_config(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(tmp_path, "# MVP macro\n- Add click verifier coverage for Assistant utility flow\n")
    config = load_config(tmp_path)
    before_config = (tmp_path / "config.toml").read_text(encoding="utf-8")
    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="84")

    result = apply_architect_proposal(tmp_path, config, proposal_id=proposal["proposal_id"], dry_run=True)

    assert result["dry_run"] is True
    assert result["applied_task_ids"] == []
    assert not (tmp_path / "state" / "tasks.json").exists()
    assert (tmp_path / "config.toml").read_text(encoding="utf-8") == before_config
    assert not list((tmp_path / "missions").glob("sprint-84-architect-*.md"))


def test_architect_apply_refuses_existing_task_id(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(tmp_path, "# MVP macro\n- Add click verifier coverage for Assistant utility flow\n")
    config = load_config(tmp_path)
    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="85")
    task_id = proposal["tasks"][0]["task_id"]
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state/tasks.json").write_text(
        json.dumps({"tasks": {task_id: {"status": "ready", "write_scope": ["README.md"]}}}),
        encoding="utf-8",
    )

    try:
        apply_architect_proposal(tmp_path, config, proposal_id=proposal["proposal_id"])
    except RuntimeError as exc:
        assert task_id in str(exc)
    else:
        raise AssertionError("expected duplicate task id failure")


def test_architect_run_returns_lanes_for_applied_tasks(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(tmp_path, "# MVP macro\n- Add click verifier coverage for Assistant utility flow\n")
    config = load_config(tmp_path)
    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="86")

    result = run_architect_proposal(tmp_path, config, proposal_id=proposal["proposal_id"], parallel=2)

    assert result["lanes"]["status"] == "ok"
    assert result["lanes"]["task_count"] == 1
    assert result["lanes"]["wave"]["selected_task_ids"]
    assert "--task-id" in result["autopilot_candidate"]["command"]


def test_architect_cli_draft_and_apply_dry_run_json(tmp_path: Path, capsys) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(tmp_path, "# MVP macro\n- Add click verifier coverage for Assistant utility flow\n")

    exit_code = main(["--root", str(tmp_path), "architect", "draft", "--goal-file", str(goal_file), "--sprint", "87", "--json"])
    proposal = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert proposal["summary"]["task_count"] == 1

    exit_code = main(["--root", str(tmp_path), "architect", "apply", proposal["proposal_id"], "--dry-run", "--json"])
    result = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert result["dry_run"] is True
    assert result["materializable_task_ids"] == [proposal["tasks"][0]["task_id"]]


def test_architect_apply_updates_existing_single_line_sprint_modules(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(tmp_path, "# MVP macro\n- Add click verifier coverage for Assistant utility flow\n")
    config = load_config(tmp_path)
    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="1")

    result = apply_architect_proposal(tmp_path, config, proposal_id=proposal["proposal_id"])

    payload = tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))
    assert payload["sprint_modules"]["sprint_1"] == result["applied_task_ids"]


def test_architect_apply_high_risk_only_proposal_is_noop_without_approval(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_workspace(tmp_path)
    goal_file = write_goal(tmp_path, "# MVP macro\n- Add backend contract for auth permission API schema\n")
    config = load_config(tmp_path)
    before_config = (tmp_path / "config.toml").read_text(encoding="utf-8")
    proposal = draft_architect_proposal(tmp_path, config, goal_file=goal_file, sprint="88")
    assert proposal["tasks"][0]["risk"]["level"] == "high"

    result = apply_architect_proposal(tmp_path, config, proposal_id=proposal["proposal_id"])

    assert result["applied_task_ids"] == []
    assert result["deferred_task_ids"] == [proposal["tasks"][0]["task_id"]]
    assert not (tmp_path / "state" / "tasks.json").exists()
    assert not list((tmp_path / "missions").glob("sprint-88-architect-*.md"))
    assert (tmp_path / "config.toml").read_text(encoding="utf-8") == before_config
