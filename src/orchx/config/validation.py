"""Small, explicit schema validation for operator-facing OrchX config."""

from __future__ import annotations

from typing import Any


KNOWN_TOP_LEVEL = {
    "assistant",
    "autopilot",
    "branches",
    "claude",
    "codex",
    "context",
    "dispatch",
    "global_review",
    "governance",
    "knowledge",
    "logging",
    "mission_registration",
    "monitor",
    "orchx",
    "profile",
    "remote",
    "scope",
    "shadow",
    "sprint_modules",
    "supervision",
    "supervisor",
    "team",
    "trace",
    "verification_commands",
    "worker",
    "workspace",
}
LOGGING_KEYS = {"dir", "level", "audit_prompts"}


def validate_config(config: dict[str, Any]) -> dict[str, Any]:
    errors: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    for key in config:
        if key not in KNOWN_TOP_LEVEL:
            warnings.append(
                {
                    "path": key,
                    "code": "unknown_top_level_section",
                    "message": "Unknown top-level config section.",
                }
            )

    logging = config.get("logging")
    if logging is not None and not isinstance(logging, dict):
        errors.append({"path": "logging", "code": "section_not_table", "message": "[logging] must be a table."})
    elif isinstance(logging, dict):
        for key in logging:
            if key not in LOGGING_KEYS:
                errors.append(
                    {
                        "path": f"logging.{key}",
                        "code": "unknown_logging_key",
                        "message": f"{key!r} is not a logging setting; sprint lists belong under [sprint_modules].",
                    }
                )

    sprint_modules = config.get("sprint_modules")
    if sprint_modules is not None and not isinstance(sprint_modules, dict):
        errors.append({"path": "sprint_modules", "code": "section_not_table", "message": "[sprint_modules] must be a table."})
    elif isinstance(sprint_modules, dict):
        for key, value in sprint_modules.items():
            if not str(key).startswith("sprint_"):
                errors.append(
                    {
                        "path": f"sprint_modules.{key}",
                        "code": "invalid_sprint_key",
                        "message": "Sprint keys must start with sprint_.",
                    }
                )
            if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
                errors.append(
                    {
                        "path": f"sprint_modules.{key}",
                        "code": "invalid_sprint_tasks",
                        "message": "Sprint task ids must be a list of non-empty strings.",
                    }
                )

    workspace = config.get("workspace")
    if not isinstance(workspace, dict):
        errors.append({"path": "workspace", "code": "section_missing", "message": "[workspace] is required."})
    elif not str(workspace.get("root") or "").strip():
        errors.append({"path": "workspace.root", "code": "value_missing", "message": "workspace.root is required."})

    return {
        "status": "ok" if not errors else "invalid",
        "errors": errors,
        "warnings": warnings,
        "error_count": len(errors),
        "warning_count": len(warnings),
    }
