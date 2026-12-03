import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.supervision.requirement_alignment import build_requirement_alignment_advisory  # noqa: E402


def test_requirement_alignment_advisory_uses_local_provider_when_available() -> None:
    advisory = build_requirement_alignment_advisory(
        {
            "worker": {
                "local_models": {"enabled": True},
                "providers": {
                    "qwen_local": {
                        "enabled": True,
                        "adapter": "codex",
                        "local_provider": "ollama",
                        "role": "advisory",
                    }
                },
            }
        }
    )

    assert advisory["blocking"] is False
    assert advisory["mode"] == "local_model_advisory"
    assert advisory["provider_id"] == "qwen_local"
    assert advisory["engineering_style"]["blocking"] is False
    assert any(item["id"] == "contract_first" for item in advisory["engineering_style"]["principles"])


def test_requirement_alignment_advisory_falls_back_to_static_checklist() -> None:
    advisory = build_requirement_alignment_advisory({"worker": {"local_models": {"enabled": False}}})

    assert advisory["blocking"] is False
    assert advisory["mode"] == "static_checklist"
    assert advisory["checklist"]


def test_requirement_alignment_reports_configured_local_provider_disabled() -> None:
    advisory = build_requirement_alignment_advisory(
        {
            "worker": {
                "local_models": {"enabled": False},
                "providers": {
                    "qwen_local": {
                        "enabled": True,
                        "adapter": "codex",
                        "command": "codex",
                        "model": "qwen3.6:latest",
                        "local_provider": "ollama",
                        "role": "advisory",
                    }
                },
            }
        }
    )

    assert advisory["blocking"] is False
    assert advisory["mode"] == "static_checklist"
    assert advisory["provider_id"] == "qwen_local"
    assert advisory["disabled_reason"] == "local_models_disabled"


def test_requirement_alignment_style_advisory_can_be_disabled_or_overridden() -> None:
    advisory = build_requirement_alignment_advisory(
        {
            "supervisor": {
                "style_advisory": {
                    "enabled": False,
                    "principles": ["custom density rule"],
                    "checklist": ["custom checklist"],
                }
            }
        }
    )

    assert advisory["engineering_style"]["enabled"] is False
    assert advisory["engineering_style"]["principles"] == ["custom density rule"]
    assert advisory["engineering_style"]["checklist"] == ["custom checklist"]
