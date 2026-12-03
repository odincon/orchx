import json
from pathlib import Path

import tomllib

from orchx.planning.mission_registration import (
    apply_mission_registration,
    infer_sprint_from_mission_path,
    parse_sprint_mission_tasks,
    preview_mission_registration,
)


MISSION = """# Sprint 999

## Task DAG

### `demo-s999-audit`

Task kind: `audit`
Owner domain: `supervision`
Module owner: `test-suite`
Lane: `audit`

Write scope:
- `docs/DEMO_AUDIT.md`

Read scope:
- `src/**`

Forbidden scope:
- product source changes

Goal:
- Produce a baseline audit.

Acceptance:
- Audit exists.
- No source changes.

### `demo-s999-ui-gate`

Task kind: `verification`
Owner domain: `browser`
Module owner: `test-suite`
Lane: `browser-verifier`

Depends on:
- `demo-s999-audit`

Write scope:
- `app-ui/scripts/click-verifier-demo.mjs`

Read scope:
- `app-ui/src/**`

Forbidden scope:
- selector-only verification

Goal:
- Prove the UI path with a browser gate.

Acceptance:
- Screenshot exists.
- Click transcript exists.
"""


def write_repo(tmp_path: Path) -> dict:
    (tmp_path / "profiles/demo/missions").mkdir(parents=True)
    (tmp_path / "state").mkdir()
    (tmp_path / "docs").mkdir()
    (tmp_path / "profiles/demo/missions/sprint-999-demo.md").write_text(MISSION, encoding="utf-8")
    (tmp_path / "state/tasks.json").write_text(json.dumps({"tasks": {}}), encoding="utf-8")
    (tmp_path / "config.toml").write_text(
        """
[orchx]
state_dir = "state"
missions_dir = "profiles/demo/missions"

[mission_registration]
affected_test_rules = [
  { name = "docs-output", match_any = ["docs/"], command = "test -f docs/DEMO_AUDIT.md" },
  { name = "ui-build", match_any = ["app-ui/src/", "app-ui/scripts/", "app-ui/tests/"], command = "cd app-ui && npm run build" },
  { name = "backend-tests", match_any = ["app-backend/application/", "app-backend/interface/", "app-backend/runtime/", "app-backend/tests/"], command = "cd app-backend && pytest -q" },
]

[sprint_modules]
sprint_999 = [
  "demo-s999-audit",
  "demo-s999-ui-gate",
]
""",
        encoding="utf-8",
    )
    return tomllib.loads((tmp_path / "config.toml").read_text(encoding="utf-8"))


def test_preview_mission_registration_is_dry_run(tmp_path: Path) -> None:
    config = write_repo(tmp_path)

    plan = preview_mission_registration(tmp_path, config, sprint="999", task_prefix="demo-s999")

    assert plan["dry_run"] is True
    assert plan["counts"]["registerable"] == 2
    assert plan["missing_from_mission"] == []
    assert plan["tasks"][0]["status"] == "ready"
    assert plan["tasks"][0]["new_write_scope"] == ["docs/DEMO_AUDIT.md"]
    assert plan["tasks"][1]["depends_on"] == ["demo-s999-audit"]
    assert plan["tasks"][0]["lane_role"] == "verifier"
    assert all(item["status"] == "ok" for item in plan["round_trip"])
    assert "cd app-ui && npm run build" in plan["tasks"][1]["affected_tests"]
    assert all("orchx.cli lanes" not in command for task in plan["tasks"] for command in task["affected_tests"])
    raw = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert raw["tasks"] == {}


def test_mission_registration_does_not_inject_orchx_lanes_into_product_affected_tests(tmp_path: Path) -> None:
    config = write_repo(tmp_path)
    config.pop("mission_registration", None)

    plan = preview_mission_registration(tmp_path, config, sprint="999", task_prefix="demo-s999")

    assert plan["tasks"][1]["affected_tests"] == []


def test_apply_mission_registration_inserts_without_overwrite(tmp_path: Path) -> None:
    config = write_repo(tmp_path)

    first = apply_mission_registration(tmp_path, config, sprint="999", task_prefix="demo-s999")
    second = apply_mission_registration(tmp_path, config, sprint="999", task_prefix="demo-s999")

    assert first["status"] == "applied"
    assert first["applied_task_ids"] == ["demo-s999-audit", "demo-s999-ui-gate"]
    assert second["status"] == "noop"
    raw = json.loads((tmp_path / "state/tasks.json").read_text(encoding="utf-8"))
    assert sorted(raw["tasks"]) == ["demo-s999-audit", "demo-s999-ui-gate"]
    assert raw["tasks"]["demo-s999-audit"]["architect"] == "mission-registration"
    assert raw["tasks"]["demo-s999-audit"]["new_write_scope"] == ["docs/DEMO_AUDIT.md"]


def test_mission_registration_does_not_infer_missing_source_as_new_scope(tmp_path: Path) -> None:
    config = write_repo(tmp_path)
    (tmp_path / "src").mkdir()
    mission_path = tmp_path / "profiles/demo/missions/sprint-999-demo.md"
    mission_path.write_text(
        MISSION.replace("docs/DEMO_AUDIT.md", "src/new_runtime.py"),
        encoding="utf-8",
    )

    plan = preview_mission_registration(tmp_path, config, sprint="999", task_prefix="demo-s999")

    assert plan["tasks"][0]["write_scope"] == ["src/new_runtime.py"]
    assert plan["tasks"][0]["new_write_scope"] == []


def test_mission_registration_parses_conflict_scope(tmp_path: Path) -> None:
    config = write_repo(tmp_path)
    mission = tmp_path / "profiles/demo/missions/sprint-999-demo.md"
    mission.write_text(
        "\n".join(
            [
                "# Demo",
                "",
                "### `demo-s999-audit`",
                "",
                "Task kind: `audit`",
                "Owner domain: `supervision`",
                "Module owner: `test-suite`",
                "",
                "Lane: `ui`",
                "",
                "Write scope:",
                "- `src/**`",
                "",
                "Conflict scope:",
                "- `src/apps/studio/**`",
                "",
                "Goal:",
                "- Implement feature safely.",
                "",
                "Acceptance:",
                "- Tests pass.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    plan = preview_mission_registration(
        tmp_path,
        config,
        sprint="999",
        task_prefix="demo-s999",
    )

    assert plan["tasks"][0]["write_scope"] == ["src/**"]
    assert plan["tasks"][0]["conflict_scope"] == ["src/apps/studio/**"]


def test_mission_registration_preserves_commonmark_bullet_continuations(tmp_path: Path) -> None:
    config = write_repo(tmp_path)
    mission = tmp_path / "profiles/demo/missions/sprint-999-demo.md"
    mission.write_text(
        MISSION.replace(
            "- Audit exists.",
            "- Audit exists and records the exact command,\n"
            "  including its exit code and artifact identifier.",
        ),
        encoding="utf-8",
    )

    plan = preview_mission_registration(tmp_path, config, sprint="999", task_prefix="demo-s999-audit")

    assert plan["tasks"][0]["acceptance"][0] == (
        "Audit exists and records the exact command, including its exit code and artifact identifier."
    )
    assert plan["round_trip"] == [
        {"task_id": "demo-s999-audit", "status": "ok", "mismatches": []}
    ]


def test_mission_registration_can_parse_one_mission_file_only(tmp_path: Path) -> None:
    config = write_repo(tmp_path)
    first = tmp_path / "profiles/demo/missions/sprint-999-demo.md"
    second = tmp_path / "profiles/demo/missions/sprint-999-extra.md"
    second.write_text(
        "\n".join(
            [
                "# Extra",
                "",
                "### `demo-s999-extra`",
                "",
                "Task kind: `audit`",
                "Owner domain: `supervision`",
                "Module owner: `test-suite`",
                "Lane: `audit`",
                "",
                "Write scope:",
                "- `docs/EXTRA.md`",
                "",
                "Goal:",
                "- Produce an extra audit.",
                "",
                "Acceptance:",
                "- Extra audit exists.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    parsed = parse_sprint_mission_tasks(tmp_path, config, "999", mission_path=first)

    assert infer_sprint_from_mission_path(first) == "999"
    assert sorted(parsed) == ["demo-s999-audit", "demo-s999-ui-gate"]
    assert "demo-s999-extra" not in parsed


def test_apply_mission_registration_rejects_missing_canonical_owner_fields(tmp_path: Path) -> None:
    config = write_repo(tmp_path)
    mission = tmp_path / "profiles/demo/missions/sprint-999-demo.md"
    mission.write_text(
        "\n".join(
            [
                "# Demo",
                "",
                "### `demo-s999-audit`",
                "",
                "Lane: `audit`",
                "",
                "Write scope:",
                "- `docs/DEMO_AUDIT.md`",
                "",
                "Forbidden scope:",
                "- product source changes",
                "",
                "Goal:",
                "- Produce a baseline audit.",
                "",
                "Acceptance:",
                "- Audit exists.",
                "",
            ]
        ),
        encoding="utf-8",
    )

    try:
        apply_mission_registration(tmp_path, config, sprint="999", task_prefix="demo-s999-audit")
    except ValueError as exc:
        text = str(exc)
    else:  # pragma: no cover - assertion helper
        raise AssertionError("mission registration should reject incomplete task contract")

    assert "mission task contract is incomplete" in text
    assert "task_kind" in text
    assert "owner_domain" in text
    assert "module_owner" in text
