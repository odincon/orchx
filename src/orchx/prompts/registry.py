"""Versioned prompt template registry."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


PROMPT_VERSION = "v1"


@dataclass(frozen=True)
class PromptSpec:
    prompt_id: str
    version: str
    path: Path


def prompt_root() -> Path:
    return Path(__file__).resolve().parent


def prompt_specs() -> dict[str, PromptSpec]:
    root = prompt_root() / "templates"
    return {
        "orchx.worker.executor": PromptSpec("orchx.worker.executor", PROMPT_VERSION, root / "worker_executor.md"),
        "orchx.worker.executor.launcher": PromptSpec(
            "orchx.worker.executor.launcher", PROMPT_VERSION, root / "worker_launcher.md"
        ),
        "orchx.worker.verifier": PromptSpec("orchx.worker.verifier", PROMPT_VERSION, root / "verifier.md"),
        "orchx.architect": PromptSpec("orchx.architect", PROMPT_VERSION, root / "architect.md"),
        "orchx.supervisor": PromptSpec("orchx.supervisor", PROMPT_VERSION, root / "supervisor.md"),
        "orchx.auditor": PromptSpec("orchx.auditor", PROMPT_VERSION, root / "auditor.md"),
        "orchx.click_verifier": PromptSpec("orchx.click_verifier", PROMPT_VERSION, root / "click_verifier.md"),
        "orchx.cartographer": PromptSpec("orchx.cartographer", PROMPT_VERSION, root / "cartographer.md"),
        "orchx.global_alignment_warden": PromptSpec(
            "orchx.global_alignment_warden", PROMPT_VERSION, root / "global_alignment_warden.md"
        ),
        "orchx.run_capsule.supervisor_contract": PromptSpec(
            "orchx.run_capsule.supervisor_contract", PROMPT_VERSION, root / "supervisor_contract.md"
        ),
        "orchx.monitoring.planning_assistant": PromptSpec(
            "orchx.monitoring.planning_assistant", PROMPT_VERSION, root / "monitoring_planning_assistant.md"
        ),
        "orchx.preflight.write_probe": PromptSpec("orchx.preflight.write_probe", PROMPT_VERSION, root / "preflight_write_probe.md"),
        "orchx.preflight.smoke": PromptSpec("orchx.preflight.smoke", PROMPT_VERSION, root / "preflight_smoke.md"),
    }


def get_prompt_spec(prompt_id: str) -> PromptSpec:
    specs = prompt_specs()
    if prompt_id not in specs:
        raise KeyError(f"unknown prompt id: {prompt_id}")
    return specs[prompt_id]


ROLE_PROMPT_IDS = {
    "architect": "orchx.architect",
    "executor": "orchx.worker.executor.launcher",
    "worker": "orchx.worker.executor.launcher",
    "worker_executor": "orchx.worker.executor.launcher",
    "verifier": "orchx.worker.verifier",
    "worker_verifier": "orchx.worker.verifier",
    "supervisor": "orchx.supervisor",
    "auditor": "orchx.auditor",
    "click_verifier": "orchx.click_verifier",
    "browser-click-verifier": "orchx.click_verifier",
    "cartographer": "orchx.cartographer",
    "global_alignment_warden": "orchx.global_alignment_warden",
    "global-alignment-warden": "orchx.global_alignment_warden",
}


def prompt_id_for_role(role: str) -> str:
    key = str(role or "").strip().lower().replace("-", "_")
    return ROLE_PROMPT_IDS.get(key) or ROLE_PROMPT_IDS.get(str(role or "").strip().lower()) or "orchx.worker.executor.launcher"
