import json
import subprocess
from pathlib import Path

from orchx.execution import intervention_delivery
from orchx.execution.intervention_delivery import deliver_after_turn, intervention_guard
from orchx.state import StateRepository


def write_repo(root: Path, *, provider: str = "codex") -> None:
    (root / "workspace").mkdir()
    (root / "state").mkdir()
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[worker]",
                f'default_provider = "{provider}"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "state/tasks.json").write_text(
        json.dumps({"tasks": {"sample": {"status": "in_progress", "attempt": 1}}}),
        encoding="utf-8",
    )


def test_codex_same_session_resume_acknowledges_response_required_intervention(
    tmp_path: Path, monkeypatch
) -> None:
    write_repo(tmp_path)
    repo = StateRepository(tmp_path)
    item = repo.record_intervention(
        task_id="sample",
        message="Keep the evidence hash.",
        response_required=True,
    )
    metadata = tmp_path / "state/traces/sample/metadata.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(json.dumps({"codex_thread_id": "019d0000-0000-7000-8000-000000000001"}), encoding="utf-8")

    def fake_run(command, **_kwargs):
        output = Path(command[command.index("-o") + 1])
        output.write_text(f"acknowledged {item['id']}\n", encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(intervention_delivery.subprocess, "run", fake_run)

    result = deliver_after_turn(tmp_path, "sample", tmp_path / "workspace")
    saved = repo.list_interventions(task_id="sample", status="", limit=10)[0]

    assert result["status"] == "ok"
    assert result["acknowledged"] == [item["id"]]
    assert saved["delivery_channel"] == "same_session_resume"
    assert saved["provider_ack_status"] == "acknowledged"
    assert intervention_guard(repo, "sample")["status"] == "ok"
    receipt = json.loads(
        (tmp_path / f"state/runs/sample/1/interventions/{item['id']}.json").read_text(encoding="utf-8")
    )
    assert receipt["response_body_persisted"] is False
    assert receipt["response_sha256"]


def test_claude_same_session_resume_acknowledges_response_required_intervention(
    tmp_path: Path, monkeypatch
) -> None:
    write_repo(tmp_path, provider="claude")
    repo = StateRepository(tmp_path)
    item = repo.record_intervention(
        task_id="sample",
        message="Confirm retention.",
        response_required=True,
    )
    metadata = tmp_path / "state/traces/sample/metadata.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(json.dumps({"provider_session_id": "claude-session-1"}), encoding="utf-8")

    def fake_run(command, **kwargs):
        assert command[command.index("--resume") + 1] == "claude-session-1"
        assert item["id"] in kwargs["input"]
        return subprocess.CompletedProcess(command, 0, stdout=f'{{"result":"ack {item["id"]}"}}')

    monkeypatch.setattr(intervention_delivery.subprocess, "run", fake_run)
    result = deliver_after_turn(tmp_path, "sample", tmp_path / "workspace")
    saved = repo.list_interventions(task_id="sample", status="", limit=10)[0]

    assert result["status"] == "ok"
    assert result["acknowledged"] == [item["id"]]
    assert saved["delivery_channel"] == "claude_stream_resume"
    assert intervention_guard(repo, "sample")["status"] == "ok"
