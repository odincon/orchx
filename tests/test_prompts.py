import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.prompts.registry import prompt_id_for_role  # noqa: E402
from orchx.prompts.renderer import render_prompt  # noqa: E402


def normalized(text: str) -> str:
    return " ".join(text.split())


def test_worker_executor_prompt_includes_scope_and_evidence_hardening() -> None:
    prompt = normalized(render_prompt("orchx.worker.executor").text)

    assert "write_scope" in prompt
    assert "forbidden_scope" in prompt
    assert "Supervisor" in prompt
    assert "strict artifacts" in prompt
    assert "ORCHX_COMPLETION_RECEIPT" in prompt
    assert "blocked_reason" in prompt
    assert "changed paths" in prompt
    assert "isolated worker workspace" in prompt


def test_verifier_prompt_requires_zero_trust_browser_evidence() -> None:
    prompt = normalized(render_prompt("orchx.worker.verifier").text)

    assert "zero trust" in prompt
    assert "structured evidence" in prompt
    assert "click/input" in prompt
    assert "screenshots" in prompt
    assert "blocked evidence" in prompt
    assert "read-only" in prompt
    assert "Do not approve" in prompt


def test_architect_prompt_requires_bounded_neutral_task_cards() -> None:
    prompt = normalized(render_prompt("orchx.architect").text)

    assert "project-neutral" in prompt
    assert "forbidden_scope" in prompt
    assert "Rejection conditions" in prompt
    assert "click/input" in prompt
    assert "public facades" in prompt
    assert "module_owner" in prompt


def test_provider_facing_roles_have_independent_prompt_ids() -> None:
    assert prompt_id_for_role("executor") == "orchx.worker.executor.launcher"
    assert prompt_id_for_role("worker") == "orchx.worker.executor.launcher"
    assert prompt_id_for_role("supervisor") == "orchx.supervisor"
    assert prompt_id_for_role("auditor") == "orchx.auditor"
    assert prompt_id_for_role("click_verifier") == "orchx.click_verifier"
    assert prompt_id_for_role("cartographer") == "orchx.cartographer"
    assert prompt_id_for_role("global_alignment_warden") == "orchx.global_alignment_warden"
    assert prompt_id_for_role("supervisor") != prompt_id_for_role("verifier")
    assert prompt_id_for_role("auditor") != prompt_id_for_role("verifier")
    assert prompt_id_for_role("click_verifier") != prompt_id_for_role("verifier")


def test_renderer_records_template_and_rendered_hashes() -> None:
    rendered = render_prompt(
        "orchx.preflight.smoke",
        {"PROVIDER": "codex", "WORKSPACE": "/tmp/ws", "EXPECTED_TOKEN": "ORCHX-OK", "TOOL_POLICY": "no_tools"},
    )

    assert rendered.template_hash
    assert rendered.rendered_hash
    assert rendered.rendered_hash != rendered.template_hash
    assert rendered.metadata()["prompt_id"] == "orchx.preflight.smoke"
    assert "ORCHX-OK" in rendered.text
    assert "{{INSTRUCTION}}" not in rendered.text


def test_monitoring_planning_assistant_prompt_is_registry_rendered() -> None:
    rendered = render_prompt(
        "orchx.monitoring.planning_assistant",
        {"CONTEXT_JSON": '{"project": {}}', "MESSAGE": "Draft a plan"},
    )

    assert "OrchX requirements planning assistant" in rendered.text
    assert '{"project": {}}' in rendered.text
    assert "Draft a plan" in rendered.text


def test_worker_prompt_builder_calls_registry_renderer() -> None:
    text = (ROOT / "scripts/lib.sh").read_text(encoding="utf-8")
    start = text.index("orchx_build_worker_prompt()")
    body = text[start : text.index("\n}", start) + 2]

    assert "orchx.prompts.renderer worker-launcher" in body
    assert "<<" not in body
