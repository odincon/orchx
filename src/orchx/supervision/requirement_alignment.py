"""Non-blocking requirement alignment advisory for unattended supervision."""

from __future__ import annotations

from typing import Any

from orchx.execution.worker_provider import config_bool, materialize_provider, provider_available
from orchx.shared.common import config_get


CHECKLIST = [
    "Compare the user's original requirement with the task card goal.",
    "Confirm changed paths stay inside write_scope and match the intended product behavior.",
    "Check tests, browser screenshots, and input transcripts prove the requested behavior.",
    "Flag drift as a change request instead of approving based on natural-language summaries.",
]

STYLE_PRINCIPLES = [
    {
        "id": "contract_first",
        "label": "Contract-first changes",
        "source": "AGENTS.md, README, mission cards",
        "reminder": "Prefer task-card/API/schema/public SDK contracts before implementation details.",
    },
    {
        "id": "configuration_over_hardcoding",
        "label": "Configuration over hardcoding",
        "source": "AGENTS.md",
        "reminder": "Prefer config.toml/profile state and reusable helpers over scattered fixed paths or project-specific constants.",
    },
    {
        "id": "low_coupling_public_boundaries",
        "label": "Low coupling and public boundaries",
        "source": "AGENTS.md, profile mission cards",
        "reminder": "Use public SDK/facade/contract surfaces; do not add reverse dependencies or pierce app-private modules.",
    },
    {
        "id": "dense_generic_logic",
        "label": "Dense generic logic",
        "source": "User preference plus repeated mission constraints",
        "reminder": "Prefer compact table/registry/strategy logic over prompt-specific if/else, selector-only checks, or stacked fallback branches.",
    },
    {
        "id": "replace_broken_paths",
        "label": "Replace broken paths",
        "source": "S160 global rules",
        "reminder": "Remove or simplify broken logic instead of layering patches on top of it.",
    },
    {
        "id": "zero_trust_evidence",
        "label": "Zero-trust evidence",
        "source": "Long-run guide and mission cards",
        "reminder": "Completion depends on status, verify_status, receipts, changed paths, tests, screenshots, and input transcripts; prose is not enough.",
    },
]

STYLE_CHECKLIST = [
    "Look for new hardcoded business paths, app ids, prompt keywords, fixture names, or absolute workspace assumptions.",
    "Check whether new branches are generic contracts/registries rather than prompt-specific if/else or fallback ladders.",
    "Check changed imports for boundary pierce, reverse dependency, or private module coupling.",
    "Check whether tests assert product semantics and contracts, not only selectors or snapshots.",
    "Check whether old broken logic was removed/simplified instead of hidden behind another adapter.",
    "Check evidence includes real command/browser artifacts and explains blocked providers honestly.",
]


def build_requirement_alignment_advisory(config: dict[str, Any]) -> dict[str, Any]:
    """Return a non-blocking advisory suitable for reports and board risk summaries."""

    providers = config_get(config, "worker.providers", {})
    selected_provider = ""
    configured_provider = ""
    availability: dict[str, Any] = {}
    disabled_reason = ""
    if isinstance(providers, dict):
        for provider_id, provider in providers.items():
            if not isinstance(provider, dict):
                continue
            role = str(provider.get("role") or "").strip().lower()
            local_provider = str(provider.get("local_provider") or "").strip()
            provider_enabled = config_bool(provider.get("enabled", True), default=True)
            if not (provider_enabled and local_provider and role in {"advisory", "review", "verifier", ""}):
                continue
            configured_provider = str(provider_id)
            try:
                materialized = materialize_provider(config, configured_provider, {})
                availability = provider_available(materialized)
                disabled_reason = str(materialized.get("disabled_reason") or "")
                if materialized.get("enabled") and availability.get("available"):
                    selected_provider = configured_provider
                elif not disabled_reason:
                    disabled_reason = str(availability.get("classification") or "provider_unavailable")
            except (TypeError, ValueError) as exc:
                disabled_reason = f"provider_config_invalid:{exc}"
                availability = {"available": False, "classification": "provider_config_invalid", "detail": str(exc)}
            break
    mode = "local_model_advisory" if selected_provider else "static_checklist"
    message = "Local model advisory should remind Supervisor to check requirement alignment."
    if not selected_provider:
        if configured_provider:
            message = f"Local advisory provider is configured but inactive: {disabled_reason or 'provider_unavailable'}."
        else:
            message = "Static requirement alignment checklist is active because no local advisory provider is configured."
    return {
        "status": "advisory",
        "blocking": False,
        "mode": mode,
        "provider_id": selected_provider or configured_provider,
        "active_provider_id": selected_provider,
        "disabled_reason": disabled_reason,
        "availability": availability,
        "message": message,
        "checklist": list(CHECKLIST),
        "engineering_style": build_engineering_style_advisory(config),
    }


def build_engineering_style_advisory(config: dict[str, Any]) -> dict[str, Any]:
    """Return non-blocking engineering-style reminders for local advisory reviewers."""

    enabled = config_bool(config_get(config, "supervisor.style_advisory.enabled", True), default=True)
    principles = config_get(config, "supervisor.style_advisory.principles", None)
    checklist = config_get(config, "supervisor.style_advisory.checklist", None)
    return {
        "enabled": enabled,
        "blocking": False,
        "source": "repository_guidance_and_user_preferences",
        "principles": principles if isinstance(principles, list) and principles else list(STYLE_PRINCIPLES),
        "checklist": checklist if isinstance(checklist, list) and checklist else list(STYLE_CHECKLIST),
        "note": "This is an advisory signal only; Supervisor remains the final decision maker.",
    }
