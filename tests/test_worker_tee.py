import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.runtime.codex_tee import normalize_event as normalize_codex_event, render_human  # noqa: E402
from orchx.runtime.trace_store import TraceStore, TraceStoreConfig, mask_sensitive  # noqa: E402
from orchx.runtime.worker_tee import normalize_claude_event, normalize_hidden_thinking_mode, should_record_trace_event  # noqa: E402


def test_claude_thinking_is_redacted_by_default() -> None:
    raw = {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "thinking",
                    "thinking": "private hidden deliberation",
                    "signature": "secret-signature",
                },
                {"type": "text", "text": "Visible worker update."},
            ]
        },
    }

    event_type, payload, human = normalize_claude_event(raw, "assistant")

    assert event_type == "agent_message"
    assert payload["hidden_thinking"] == "redact"
    assert human == "Visible worker update."
    rendered = json.dumps(payload, ensure_ascii=False)
    assert "Visible worker update." in rendered
    assert "private hidden deliberation" not in rendered
    assert "secret-signature" not in rendered
    thinking = payload["payload"]["message"]["content"][0]
    assert thinking["redacted"] is True
    assert thinking["redaction_reason"] == "hidden_thinking"
    assert thinking["char_count"] > 0
    assert "risk_flags" not in thinking


def test_claude_thinking_raw_mode_requires_explicit_switch() -> None:
    raw = {"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "raw hidden text"}]}}

    _event_type, payload, _human = normalize_claude_event(raw, "assistant", hidden_thinking="raw")

    assert payload["hidden_thinking"] == "raw"
    assert payload["payload"]["message"]["content"][0]["thinking"] == "raw hidden text"
    assert normalize_hidden_thinking_mode("unexpected") == "redact"


def test_raw_trace_recording_switch_only_drops_raw_events() -> None:
    assert should_record_trace_event("raw", record_raw_events=False) is False
    assert should_record_trace_event("agent_message", record_raw_events=False) is True
    assert should_record_trace_event("raw", record_raw_events=True) is True


def test_codex_reasoning_is_hash_only_in_trace_and_human_log() -> None:
    event_type, payload = normalize_codex_event(
        {
            "type": "item.completed",
            "item": {"type": "agent_reasoning", "text": "private chain of thought"},
        }
    )

    assert event_type == "reasoning"
    assert payload["redacted"] is True
    assert payload["char_count"] == len("private chain of thought")
    assert "private chain of thought" not in json.dumps(payload)
    assert "private chain of thought" not in str(render_human(event_type, payload))


def test_seeded_secret_is_redacted_from_trace_and_human_surface(tmp_path: Path) -> None:
    secret = "DELETE-ME-SENSITIVE-7429"
    pattern = (r"DELETE-ME-SENSITIVE-\d+",)
    assert secret not in mask_sensitive(f"payload={secret}", pattern)

    config = TraceStoreConfig(state_dir=tmp_path, sensitive_patterns=pattern)
    with TraceStore(config, worker_id="worker-secret", turn_id="attempt-1") as store:
        store.record_event("agent_message", {"text": f"deleted payload: {secret}"})

    trace = (tmp_path / "traces/worker-secret/attempt-1.jsonl").read_text(encoding="utf-8")
    assert secret not in trace
    assert "<sensitive>" in trace


def test_seeded_secret_is_redacted_from_durable_prompt_filter() -> None:
    secret = "DELETE-ME-SENSITIVE-7429"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src")
    env["ORCHX_TRACE_REDACT_PATTERNS"] = '["DELETE-ME-SENSITIVE-[0-9]+"]'

    result = subprocess.run(
        [sys.executable, "-m", "orchx.shared.redaction"],
        input=f"worker prompt contains {secret}",
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )

    assert secret not in result.stdout
    assert "<sensitive>" in result.stdout
