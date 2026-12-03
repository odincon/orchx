from pathlib import Path
import tomllib

from orchx.monitoring.provider_settings import apply_provider_settings


def write_config(root: Path) -> dict:
    text = """
[orchx]
state_dir = "state"

[worker]
default_provider = "codex54"

[worker.local_models]
enabled = false

[worker.router]
enabled = true
implementation_provider = "codex54"
high_risk_provider = "codex55"
review_provider = "codex55"
concurrent_provider = "claude"

[worker.providers.codex54]
adapter = "codex"
model = "gpt-5.4"
reasoning_effort = "high"
reasoning_summary = "auto"

[worker.providers.codex55]
adapter = "codex"
model = "gpt-5.5"
reasoning_effort = "xhigh"
reasoning_summary = "detailed"

[worker.providers.claude]
adapter = "claude"
command = "claude"
model = "claude-sonnet-4-6"
permission_mode = "bypassPermissions"
"""
    (root / "config.toml").write_text(text.strip() + "\n", encoding="utf-8")
    return tomllib.loads((root / "config.toml").read_text(encoding="utf-8"))


def read_config(root: Path) -> dict:
    return tomllib.loads((root / "config.toml").read_text(encoding="utf-8"))


def test_apply_provider_settings_updates_only_whitelisted_fields(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    result = apply_provider_settings(
        tmp_path,
        config,
        {
            "default_provider": "codex55",
            "local_models_enabled": True,
            "router": {
                "implementation_provider": "codex54",
                "high_risk_provider": "codex55",
                "review_provider": "codex55",
                "concurrent_provider": "claude",
            },
            "providers": {
                "codex54": {"model": "gpt-5.4", "reasoning_effort": "medium"},
                "claude": {"model": "claude-opus-4-7", "permission_mode": "acceptEdits"},
            },
        },
    )

    assert result["status"] == "ok"
    updated = read_config(tmp_path)
    assert updated["worker"]["default_provider"] == "codex55"
    assert updated["worker"]["local_models"]["enabled"] is True
    assert updated["worker"]["providers"]["codex54"]["reasoning_effort"] == "medium"
    assert updated["worker"]["providers"]["claude"]["model"] == "claude-opus-4-7"
    assert updated["worker"]["providers"]["claude"]["permission_mode"] == "acceptEdits"


def test_apply_provider_settings_can_add_builtin_provider_section(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    result = apply_provider_settings(
        tmp_path,
        config,
        {
            "providers": {
                "codex": {"model": "gpt-5.5", "reasoning_effort": "high", "enabled": True},
            },
        },
    )

    assert result["changed"] is True
    updated = read_config(tmp_path)
    assert updated["worker"]["providers"]["codex"]["model"] == "gpt-5.5"
    assert updated["worker"]["providers"]["codex"]["enabled"] is True


def test_apply_provider_settings_rejects_unknown_provider(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    try:
        apply_provider_settings(tmp_path, config, {"default_provider": "missing"})
    except ValueError as exc:
        assert "unknown provider" in str(exc)
    else:
        raise AssertionError("expected ValueError")
