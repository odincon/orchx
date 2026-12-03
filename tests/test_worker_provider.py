import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.execution import preflight  # noqa: E402
from orchx.execution import boundary as boundary_module  # noqa: E402
from orchx.execution.lifecycle import record_worker_lifecycle  # noqa: E402
from orchx.execution.boundary import build_bwrap_prefix, resolve_boundary_policy  # noqa: E402
from orchx.execution.worker_provider import build_provider_command, resolve_worker_provider  # noqa: E402
from orchx.shared.common import load_config  # noqa: E402
from orchx.state import StateRepository  # noqa: E402


def test_codex_model_cache_schema_diagnostic_is_non_blocking_and_read_only(
    tmp_path: Path,
) -> None:
    cache = tmp_path / "models_cache.json"
    cache.write_text(
        json.dumps({"models": [{"slug": "gpt-test", "default_reasoning_summary": "auto"}]}),
        encoding="utf-8",
    )
    before = cache.read_bytes()

    result = preflight.inspect_codex_model_cache(cache)

    assert result["status"] == "incompatible"
    assert result["non_blocking"] is True
    assert result["external_action_required"] is True
    assert result["missing_supports_reasoning_summaries"] == ["gpt-test"]
    assert cache.read_bytes() == before


def write_config(root: Path, extra: str = "") -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "workspace"',
                "[codex]",
                'model = "gpt-5.5"',
                'reasoning_effort = "xhigh"',
                'execution_mode = "sandbox"',
                extra,
                "",
            ]
        ),
        encoding="utf-8",
    )
    (root / "workspace").mkdir()


def write_tasks(root: Path, tasks: dict[str, dict]) -> None:
    (root / "state").mkdir(exist_ok=True)
    (root / "state/tasks.json").write_text(json.dumps({"tasks": tasks}), encoding="utf-8")


def test_resolve_worker_provider_preserves_legacy_codex_defaults(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")

    assert provider["provider_id"] == "codex"
    assert provider["adapter"] == "codex"
    assert provider["model"] == "gpt-5.5"
    assert provider["reasoning_effort"] == "xhigh"
    assert provider["source"] == "legacy.codex"


def test_required_worker_provider_overrides_cli_env_request(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.providers.codex54]",
                'adapter = "codex"',
                'model = "gpt-5.4"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                'model = "sonnet"',
            ]
        ),
    )
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "required_worker_provider": "codex54",
                "worker_provider": "claude",
                "write_scope": ["README.md"],
            }
        },
    )

    provider = resolve_worker_provider(
        tmp_path,
        load_config(tmp_path),
        task_id="sample",
        override="claude",
        environ={"ORCHX_WORKER_PROVIDER": "claude"},
    )

    assert provider["provider_id"] == "codex54"
    assert provider["adapter"] == "codex"
    assert provider["model"] == "gpt-5.4"
    assert provider["source"] == "task.required_worker_provider"
    assert provider["override_ignored"] == "claude"


def test_worker_router_sends_normal_implementation_to_codex54(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.router]",
                "enabled = true",
                'implementation_provider = "codex54"',
                'high_risk_provider = "codex55"',
                'review_provider = "codex55"',
            ]
        ),
    )
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "lane": "frontend-implementation",
                "priority": "P2",
                "write_scope": ["README.md"],
            }
        },
    )

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")

    assert provider["provider_id"] == "codex54"
    assert provider["adapter"] == "codex"
    assert provider["model"] == "gpt-5.4"
    assert provider["reasoning_effort"] == "high"
    assert provider["reasoning_summary"] == "auto"
    assert provider["source"] == "worker.router"
    assert provider["route_reason"] == "implementation:frontend-implementation"


def test_worker_router_sends_review_and_high_risk_to_codex55(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.router]",
                "enabled = true",
                'implementation_provider = "codex54"',
                'high_risk_provider = "codex55"',
                'review_provider = "codex55"',
            ]
        ),
    )
    write_tasks(
        tmp_path,
        {
            "browser-gate": {
                "status": "ready",
                "lane": "browser-verifier",
                "lane_role": "verifier",
                "priority": "P1",
                "write_scope": ["README.md"],
            },
            "runtime-task": {
                "status": "ready",
                "lane": "runtime-backend",
                "priority": "P0",
                "risk": ["runtime_fake_success"],
                "write_scope": ["README.md"],
            },
        },
    )

    review_provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="browser-gate")
    high_risk_provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="runtime-task")

    assert review_provider["provider_id"] == "codex55"
    assert review_provider["model"] == "gpt-5.5"
    assert review_provider["route_reason"] == "review_role:verifier"
    assert high_risk_provider["provider_id"] == "codex55"
    assert high_risk_provider["route_reason"] == "high_risk:runtime-backend"


def test_explicit_claude_provider_beats_router_without_fallback(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.router]",
                "enabled = true",
                'implementation_provider = "codex54"',
                'high_risk_provider = "codex55"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                'model = "sonnet"',
            ]
        ),
    )
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "lane": "frontend-implementation",
                "write_scope": ["README.md"],
            }
        },
    )

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample", override="claude")

    assert provider["provider_id"] == "claude"
    assert provider["adapter"] == "claude"
    assert provider["source"] == "override"
    assert provider["route_reason"] == ""
    assert provider["requested_provider"] == "claude"


def test_evidence_substring_does_not_turn_executor_lane_into_reviewer(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.router]",
                "enabled = true",
                'implementation_provider = "codex54"',
                'review_provider = "codex55"',
            ]
        ),
    )
    write_tasks(
        tmp_path,
        {
            "sample": {
                "status": "ready",
                "lane": "implementation-evidence-helper",
                "lane_role": "executor",
                "write_scope": ["README.md"],
            }
        },
    )

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")

    assert provider["provider_id"] == "codex54"
    assert provider["route_reason"] == "implementation:implementation-evidence-helper"


def test_build_provider_command_supports_codex_alias_and_claude(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    codex = {
        "adapter": "codex",
        "command": "codex",
        "model": "gpt-5.4",
        "execution_mode": "no-sandbox",
        "reasoning_effort": "high",
        "reasoning_summary": "",
    }
    claude = {
        "adapter": "claude",
        "command": "claude",
        "model": "sonnet",
        "permission_mode": "bypassPermissions",
    }

    codex_command = build_provider_command(codex, workspace=workspace)
    claude_command = build_provider_command(claude, workspace=workspace)

    assert codex_command[:2] == ["codex", "exec"]
    assert "--dangerously-bypass-approvals-and-sandbox" in codex_command
    assert ["-m", "gpt-5.4"] == codex_command[codex_command.index("-m") : codex_command.index("-m") + 2]
    assert claude_command[:4] == ["claude", "-p", "--output-format", "stream-json"]
    assert "--verbose" in claude_command
    assert "--permission-mode" in claude_command
    assert "bypassPermissions" in claude_command


def test_codex_oss_local_provider_is_resolved_and_commanded(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.local_models]",
                "enabled = true",
                "[worker.providers.qwen_local]",
                'adapter = "codex"',
                'command = "codex"',
                'model = "qwen3.6-coder"',
                "oss = true",
                'local_provider = "ollama"',
                'role = "advisory"',
                'execution_mode = "sandbox"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"], "worker_provider": "qwen_local"}})

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")
    command = build_provider_command(provider, workspace=tmp_path / "workspace")

    assert provider["provider_id"] == "qwen_local"
    assert provider["oss"] is True
    assert provider["local_provider"] == "ollama"
    assert provider["role"] == "advisory"
    assert "--oss" in command
    assert command[command.index("--local-provider") + 1] == "ollama"
    assert command[command.index("-m") + 1] == "qwen3.6-coder"


def test_codex_oss_local_provider_requires_enabled_local_model_switch(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.local_models]",
                "enabled = false",
                "[worker.providers.qwen_local]",
                'adapter = "codex"',
                'model = "qwen3.6-coder"',
                "oss = true",
                'local_provider = "ollama"',
                'role = "advisory"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"], "worker_provider": "qwen_local"}})
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"codex", "ollama"} else None)

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")
    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        tmp_path / "workspace",
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert provider["enabled"] is False
    assert provider["disabled_reason"] == "local_models_disabled"
    assert result["provider"]["enabled"] is False
    assert result["provider_disabled_probe"]["classification"] == "local_models_disabled"
    assert result["decision"]["status"] == "infrastructure_blocked"
    assert result["decision"]["reason"] == "local_models_disabled"


def test_advisory_provider_boundary_disables_sync_back(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.local_models]",
                "enabled = true",
                "[worker.providers.qwen_local]",
                'adapter = "codex"',
                'model = "qwen3.6-coder"',
                "oss = true",
                'local_provider = "ollama"',
                'role = "advisory"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"], "worker_provider": "qwen_local"}})
    monkeypatch.setattr(boundary_module.shutil, "which", lambda _name: "/usr/bin/bwrap")

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")
    boundary = resolve_boundary_policy(tmp_path, load_config(tmp_path), provider, workspace=tmp_path / "workspace")

    assert boundary["boundary_grade"] == "advisory"
    assert boundary["can_sync_back"] is False
    assert boundary["review_only"] is True
    assert boundary["reason"] == "provider_role_advisory"


def test_boundary_resolver_treats_codex_sandbox_as_hard_jail_equivalent(tmp_path: Path, monkeypatch) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    monkeypatch.setattr(boundary_module.shutil, "which", lambda _name: "/usr/bin/bwrap")

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")
    boundary = resolve_boundary_policy(tmp_path, load_config(tmp_path), provider, workspace=tmp_path / "workspace")

    assert boundary["boundary_grade"] == "hard_jail"
    assert boundary["jail_enabled"] is False
    assert boundary["can_sync_back"] is True
    assert boundary["reason"] == "codex_builtin_sandbox"


def test_boundary_resolver_wraps_non_sandbox_codex_in_bwrap(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.providers.codex]",
                'adapter = "codex"',
                'execution_mode = "no-sandbox"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    monkeypatch.setattr(boundary_module.shutil, "which", lambda _name: "/usr/bin/bwrap")

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")
    boundary = resolve_boundary_policy(tmp_path, load_config(tmp_path), provider, workspace=tmp_path / "workspace")

    assert boundary["boundary_grade"] == "hard_jail"
    assert boundary["jail_enabled"] is True
    assert boundary["can_sync_back"] is True
    assert boundary["reason"] == "bwrap_available_for_codex_no_sandbox"


def test_boundary_resolver_makes_non_sandbox_codex_review_only_without_bwrap(
    tmp_path: Path, monkeypatch
) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.providers.codex]",
                'adapter = "codex"',
                'execution_mode = "no-sandbox"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    monkeypatch.setattr(boundary_module.shutil, "which", lambda _name: None)

    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample")
    boundary = resolve_boundary_policy(tmp_path, load_config(tmp_path), provider, workspace=tmp_path / "workspace")

    assert boundary["boundary_grade"] == "soft_isolated_review_only"
    assert boundary["jail_enabled"] is False
    assert boundary["can_sync_back"] is False
    assert boundary["reason"] == "codex_no_sandbox_bwrap_missing"


def test_boundary_resolver_requires_bwrap_for_claude_sync_back(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.providers.claude]",
                'adapter = "claude"',
                'model = "sonnet"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    provider = resolve_worker_provider(tmp_path, load_config(tmp_path), task_id="sample", override="claude")

    monkeypatch.setattr(boundary_module.shutil, "which", lambda _name: "/usr/bin/bwrap")
    jailed = resolve_boundary_policy(tmp_path, load_config(tmp_path), provider, workspace=tmp_path / "workspace")
    assert jailed["boundary_grade"] == "hard_jail"
    assert jailed["jail_enabled"] is True
    assert jailed["can_sync_back"] is True

    monkeypatch.setattr(boundary_module.shutil, "which", lambda _name: None)
    review_only = resolve_boundary_policy(tmp_path, load_config(tmp_path), provider, workspace=tmp_path / "workspace")
    assert review_only["boundary_grade"] == "soft_isolated_review_only"
    assert review_only["can_sync_back"] is False


def test_bwrap_prefix_exposes_workspace_and_provider_home_without_real_home(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    provider_home = tmp_path / "state" / "provider-homes" / "claude"
    custom_bin = tmp_path / "tools" / "claude"
    workspace.mkdir()
    provider_home.mkdir(parents=True)
    custom_bin.parent.mkdir()
    custom_bin.write_text("#!/bin/sh\n", encoding="utf-8")

    prefix = build_bwrap_prefix(
        workspace=workspace,
        provider_home_path=provider_home,
        executable_paths=[custom_bin],
    )
    joined = " ".join(prefix)

    assert "--bind" in prefix
    assert str(workspace) in prefix
    assert str(provider_home) in prefix
    assert str(custom_bin) in prefix
    assert "/home/orchx" in prefix
    assert str(Path.home()) not in joined
    assert ".ssh" not in joined


def test_claude_preflight_uses_fake_cli_and_records_marker_success(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker]",
                'default_provider = "claude"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                'command = "claude"',
                'model = "sonnet"',
                'permission_mode = "bypassPermissions"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"claude", "bwrap"} else None)

    def fake_run(command, input=None, cwd=None, **kwargs):
        if "ORCHX-CLAUDE-EXEC-OK" in (input or ""):
            return subprocess.CompletedProcess(command, 0, stdout="ORCHX-CLAUDE-EXEC-OK\n", stderr="")
        token = re.search(r"single line: ([^\n]+)", input or "").group(1)
        filename = re.search(r"file named ([^ ]+) in the current directory", input or "").group(1)
        Path(cwd, filename).write_text(token, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout='{"type":"result","subtype":"success"}\n', stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        (tmp_path / "workspace").resolve(),
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert result["provider"]["adapter"] == "claude"
    assert result["decision"]["status"] == "ok"
    assert [probe["classification"] for probe in result["provider_probes"]] == ["ok", "ok"]


def test_claude_preflight_blocks_sensitive_read_surface_before_cli(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker]",
                'default_provider = "claude"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                'command = "claude"',
                'permission_mode = "bypassPermissions"',
                'boundary_grade = "soft_isolated"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    (tmp_path / "workspace/deploy_ed25519").write_text("private key placeholder\n", encoding="utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"claude", "bwrap"} else None)

    calls: list[list[str]] = []

    def fake_run(command, input=None, cwd=None, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="ORCHX-CLAUDE-EXEC-OK\n", stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        (tmp_path / "workspace").resolve(),
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert calls == []
    assert result["read_surface_probe"]["classification"] == "sensitive_read_surface"
    assert result["read_surface_probe"]["findings"][0]["path"] == "deploy_ed25519"
    assert result["provider_probes"] == []
    assert result["decision"]["status"] == "infrastructure_blocked"
    assert "sensitive-looking path" in result["decision"]["reason"]


def test_claude_soft_isolated_preflight_uses_sanitized_workspace(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker]",
                'default_provider = "claude"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                'command = "claude"',
                'permission_mode = "bypassPermissions"',
                'boundary_grade = "soft_isolated"',
                "[dispatch]",
                'worker_workspace_mode = "isolated"',
                "isolated_workspace_enabled = true",
                'isolated_workspace_strategy = "copy"',
                'isolated_workspace_root = "state/workspaces"',
                'isolated_workspace_exclude = ["deploy_ed25519", ".env"]',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    workspace = tmp_path / "workspace"
    (workspace / "README.md").write_text("sample\n", encoding="utf-8")
    (workspace / "deploy_ed25519").write_text("private key placeholder\n", encoding="utf-8")
    (workspace / ".env").write_text("TOKEN=redacted\n", encoding="utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"claude", "bwrap"} else None)

    probe_cwds: list[Path] = []

    def fake_run(command, input=None, cwd=None, **kwargs):
        probe_cwd = Path(cwd)
        probe_cwds.append(probe_cwd)
        assert not (probe_cwd / "deploy_ed25519").exists()
        assert not (probe_cwd / ".env").exists()
        if "ORCHX-CLAUDE-EXEC-OK" in (input or ""):
            return subprocess.CompletedProcess(command, 0, stdout="ORCHX-CLAUDE-EXEC-OK\n", stderr="")
        token = re.search(r"single line: ([^\n]+)", input or "").group(1)
        filename = re.search(r"file named ([^ ]+) in the current directory", input or "").group(1)
        Path(cwd, filename).write_text(token, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout='{"type":"result","subtype":"success"}\n', stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        workspace.resolve(),
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert result["provider_preflight_workspace"]["kind"] == "soft_isolated_preflight_copy"
    assert result["provider_preflight_workspace"]["source_workspace"] == str(workspace.resolve())
    assert result["read_surface_probe"]["classification"] == "ok"
    assert [probe["classification"] for probe in result["provider_probes"]] == ["ok", "ok"]
    assert result["decision"]["status"] == "ok_review_only"
    assert result["boundary"]["can_sync_back"] is False
    assert probe_cwds
    assert all(str(path).startswith(str(tmp_path / "state/workspaces/.preflight")) for path in probe_cwds)
    assert not (tmp_path / "state/workspaces/.preflight").exists()


def test_claude_preflight_allows_sensitive_read_surface_with_explicit_env_override(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker]",
                'default_provider = "claude"',
                "[worker.providers.claude]",
                'adapter = "claude"',
                'command = "claude"',
                'permission_mode = "bypassPermissions"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    (tmp_path / "workspace/.env").write_text("TOKEN=redacted\n", encoding="utf-8")
    monkeypatch.setenv("ORCHX_ALLOW_SENSITIVE_READ_SURFACE", "1")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"claude", "bwrap"} else None)

    def fake_run(command, input=None, cwd=None, **kwargs):
        if "ORCHX-CLAUDE-EXEC-OK" in (input or ""):
            return subprocess.CompletedProcess(command, 0, stdout="ORCHX-CLAUDE-EXEC-OK\n", stderr="")
        token = re.search(r"single line: ([^\n]+)", input or "").group(1)
        filename = re.search(r"file named ([^ ]+) in the current directory", input or "").group(1)
        Path(cwd, filename).write_text(token, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, stdout='{"type":"result","subtype":"success"}\n', stderr="")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        (tmp_path / "workspace").resolve(),
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert result["read_surface_policy"]["allow_sensitive"] is True
    assert result["read_surface_probe"]["classification"] == "allowed_sensitive_read_surface"
    assert result["read_surface_probe"]["ok"] is True
    assert result["read_surface_probe"]["findings"][0]["path"] == ".env"
    assert [probe["classification"] for probe in result["provider_probes"]] == ["ok", "ok"]
    assert result["decision"]["status"] == "ok"


def test_claude_preflight_classifies_quota_without_fallback(tmp_path: Path, monkeypatch) -> None:
    write_config(tmp_path, "\n[worker]\ndefault_provider = \"claude\"\n")
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"]}})
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"claude", "bwrap"} else None)
    monkeypatch.setattr(
        preflight.subprocess,
        "run",
        lambda command, input=None, cwd=None, **kwargs: subprocess.CompletedProcess(
            command,
            1,
            stdout="",
            stderr="usage limit reached",
        ),
    )

    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        (tmp_path / "workspace").resolve(),
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert result["provider"]["adapter"] == "claude"
    assert result["provider_probes"][0]["classification"] == "quota_limited"
    assert result["decision"]["status"] == "infrastructure_blocked"


def test_codex_oss_preflight_blocks_missing_local_model(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.local_models]",
                "enabled = true",
                "[worker.providers.qwen_local]",
                'adapter = "codex"',
                'model = "qwen3.6-coder"',
                "oss = true",
                'local_provider = "ollama"',
                'role = "advisory"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"], "worker_provider": "qwen_local"}})
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"codex", "ollama"} else None)
    monkeypatch.setattr(preflight, "inspect_local_codex", lambda: {"codex_path": "/usr/bin/codex", "version": "codex-test"})

    def fake_run(command, input=None, cwd=None, **kwargs):
        if command[:3] == ["codex", "exec", "--help"]:
            return subprocess.CompletedProcess(command, 0, stdout="--oss\n--local-provider <OSS_PROVIDER>\n", stderr="")
        if command == ["ollama", "list"]:
            return subprocess.CompletedProcess(command, 0, stdout="NAME ID SIZE MODIFIED\nqwen2.5-coder:latest abc 1GB now\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)

    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        tmp_path / "workspace",
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert result["local_provider_probe"]["classification"] == "local_model_missing"
    assert result["local_provider_probe"]["blocked_reason"] == "local_model_missing:qwen3.6-coder"
    assert result["decision"]["status"] == "infrastructure_blocked"
    assert result["codex_probes"][0]["classification"] == "local_model_missing"


def test_codex_oss_advisory_preflight_can_run_review_only(tmp_path: Path, monkeypatch) -> None:
    write_config(
        tmp_path,
        "\n".join(
            [
                "[worker.local_models]",
                "enabled = true",
                "[worker.providers.qwen_local]",
                'adapter = "codex"',
                'model = "qwen3.6-coder"',
                "oss = true",
                'local_provider = "ollama"',
                'role = "advisory"',
            ]
        ),
    )
    write_tasks(tmp_path, {"sample": {"status": "ready", "write_scope": ["README.md"], "worker_provider": "qwen_local"}})
    (tmp_path / "workspace/README.md").write_text("sample\n", encoding="utf-8")
    monkeypatch.setattr(preflight.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"codex", "ollama"} else None)
    monkeypatch.setattr(preflight, "inspect_local_codex", lambda: {"codex_path": "/usr/bin/codex", "version": "codex-test"})

    def fake_run(command, input=None, cwd=None, **kwargs):
        if command[:3] == ["codex", "exec", "--help"]:
            return subprocess.CompletedProcess(command, 0, stdout="--oss\n--local-provider <OSS_PROVIDER>\n", stderr="")
        if command == ["ollama", "list"]:
            return subprocess.CompletedProcess(command, 0, stdout="NAME ID SIZE MODIFIED\nqwen3.6-coder:latest abc 1GB now\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(preflight.subprocess, "run", fake_run)
    monkeypatch.setattr(
        preflight,
        "run_codex_preflight_probe",
        lambda workspace, config, *, provider, mode, timeout: {
            "mode": mode,
            "available": True,
            "classification": "ok",
            "detail": "marker ok",
        },
    )

    result = preflight.build_preflight_result(
        tmp_path,
        load_config(tmp_path),
        tmp_path / "workspace",
        modes=["sandbox"],
        allow_no_sandbox=False,
        timeout=1.0,
        task_id="sample",
    )

    assert result["local_provider_probe"]["classification"] == "ok"
    assert result["decision"]["status"] == "ok_review_only"
    assert result["decision"]["recommended_mode"] == "sandbox"
    assert result["decision"]["reason"] == "provider_role_advisory"


def test_claude_failure_classifier_does_not_treat_authority_as_auth_error() -> None:
    assert (
        preflight.classify_provider_failure(
            "This looks like a prompt injection attempt with system-level authority.",
            0,
            False,
            False,
            adapter="claude",
        )
        == "marker_missing"
    )


def test_worker_lifecycle_preserves_provider_metadata_for_monitor_snapshot(tmp_path: Path) -> None:
    write_config(tmp_path)
    write_tasks(tmp_path, {"sample": {"status": "in_progress", "owner": "worker-sample", "write_scope": ["README.md"]}})

    record_worker_lifecycle(
        tmp_path,
        worker_id="worker-sample",
        status="running",
        task_id="sample",
        payload={
            "provider_id": "claude",
            "adapter": "claude",
            "model": "sonnet",
            "command": "claude -p",
        },
    )

    workers = StateRepository(tmp_path).snapshot()["workers"]
    worker = next(item for item in workers if item["name"] == "worker-sample")
    assert worker["provider_id"] == "claude"
    assert worker["adapter"] == "claude"
    assert worker["model"] == "sonnet"
