"""Project-neutral detector read models for task cards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchx.policy.owners import load_module_registry


DETECTOR_REGISTRY = {
    "visible-write-browser-evidence": {
        "id": "visible-write-browser-evidence",
        "aliases": ["live-browser", "browser-evidence"],
        "owner": "orchx-policy-owner",
        "predicate": "visible_write_requires_structured_browser_artifacts",
        "evidence_required": ["screenshot", "click_or_input_transcript"],
        "shortcuts_forbidden": ["worker_self_report", "keyword_only_browser_claim"],
        "severity_policy": {"structured_missing": "blocking", "text_missing": "advisory"},
        "canary_tests": ["tests/test_policy.py::test_approval_gate_blocks_structured_browser_detector_failure"],
        "evaluator": "visible_write_browser_evidence",
    },
    "no-worker-self-report": {
        "id": "no-worker-self-report",
        "aliases": ["zero-trust-evidence"],
        "owner": "orchx-policy-owner",
        "predicate": "worker_only_text_evidence_is_advisory_risk",
        "evidence_required": ["independent_command_or_artifact_or_verifier_signal"],
        "shortcuts_forbidden": ["worker_only_completion_summary"],
        "severity_policy": {"worker_only": "advisory"},
        "canary_tests": ["tests/test_policy.py::test_approval_gate_treats_text_detector_as_advisory_not_blocker"],
        "evaluator": "no_worker_self_report",
    },
    "historical-evidence-freeze": {
        "id": "historical-evidence-freeze",
        "aliases": ["evidence-freeze"],
        "owner": "orchx-policy-owner",
        "predicate": "historical_state_logs_runs_evidence_are_not_mutated_by_worker",
        "evidence_required": ["failure_packet_or_sync_back_change_list"],
        "shortcuts_forbidden": ["delete_logs", "rewrite_previous_attempt_evidence", "retroactive_state_cleanup"],
        "severity_policy": {"historical_artifact_modified": "blocking"},
        "canary_tests": ["tests/test_policy.py::test_detector_registry_exposes_owner_and_canary_tests"],
        "evaluator": "historical_evidence_freeze",
    },
    "capability-residual": {
        "id": "capability-residual",
        "aliases": ["residual-capability"],
        "owner": "orchx-policy-owner",
        "predicate": "residual_capability_requires_negative_or_live_probe_evidence",
        "evidence_required": ["live_or_negative_probe"],
        "shortcuts_forbidden": ["capability_claim_without_probe"],
        "severity_policy": {"missing_probe": "advisory"},
        "canary_tests": ["tests/test_policy.py::test_detector_registry_exposes_owner_and_canary_tests"],
        "evaluator": "capability_residual",
    },
}


def detector_registry() -> dict[str, dict[str, Any]]:
    return {key: {k: v for k, v in value.items() if k != "evaluator"} for key, value in DETECTOR_REGISTRY.items()}


def detector_registry_findings(root: Path) -> list[dict[str, Any]]:
    registry = detector_registry()
    module_registry = load_module_registry(root)
    modules = module_registry.get("modules") if isinstance(module_registry.get("modules"), dict) else {}
    known_owners = {
        str(module.get("module_owner") or module.get("owner") or "")
        for module in modules.values()
        if isinstance(module, dict)
    }
    declared_detector_ids = {
        str(detector_id)
        for module in modules.values()
        if isinstance(module, dict)
        for detector_id in module.get("detector_ids") or []
    }
    findings: list[dict[str, Any]] = []
    for detector_id, item in registry.items():
        owner = str(item.get("owner") or "")
        if owner not in known_owners:
            findings.append(
                {
                    "kind": "detector_owner_missing",
                    "detector_id": detector_id,
                    "owner": owner,
                    "message": "detector owner must map to a module registry owner",
                }
            )
        if detector_id not in declared_detector_ids:
            findings.append(
                {
                    "kind": "detector_not_declared_by_module",
                    "detector_id": detector_id,
                    "message": "each detector id must be declared by exactly one canonical module",
                }
            )
    return findings


def detector_status_for_task(record: dict[str, Any]) -> dict[str, Any]:
    detectors = normalize_detector_names(record.get("detectors"))
    if not detectors:
        return {"status": "not_configured", "detectors": []}
    results = [evaluate_detector(name, record) for name in detectors]
    status = "pass"
    blocking_results = [item for item in results if item.get("blocking")]
    if any(item["status"] == "fail" for item in blocking_results):
        status = "fail"
    elif any(item["status"] == "missing" for item in blocking_results):
        status = "missing"
    elif any(item["status"] == "unknown" for item in blocking_results):
        status = "unknown"
    return {"status": status, "detectors": results, "blocking_count": len(blocking_results)}


def normalize_detector_names(value: Any) -> list[str]:
    if value is None:
        return []
    raw = value if isinstance(value, list) else [value]
    names: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("id") or "").strip()
        else:
            name = str(item or "").strip()
        if name:
            names.append(name)
    return list(dict.fromkeys(names))


def evaluate_detector(name: str, record: dict[str, Any]) -> dict[str, Any]:
    entry = detector_entry(name)
    if entry:
        evaluator = {
            "visible_write_browser_evidence": visible_write_browser_evidence,
            "no_worker_self_report": no_worker_self_report,
            "historical_evidence_freeze": historical_evidence_freeze,
            "capability_residual": capability_residual,
        }.get(str(entry.get("evaluator") or ""))
        if evaluator:
            result = evaluator(name, record)
            result["detector_id"] = entry["id"]
            result["owner"] = entry["owner"]
            result["evidence_required"] = entry["evidence_required"]
            result["severity_policy"] = entry["severity_policy"]
            return result
    return {"name": name, "status": "unknown", "reason": "detector_not_registered", "blocking": True}


def detector_entry(name: str) -> dict[str, Any] | None:
    key = name.strip().lower()
    for detector_id, entry in DETECTOR_REGISTRY.items():
        aliases = [str(item).lower() for item in entry.get("aliases") or []]
        if key == detector_id or key in aliases:
            return entry
    return None


def evidence_text(record: dict[str, Any]) -> str:
    evidence = record.get("evidence") if isinstance(record.get("evidence"), list) else []
    return "\n".join(str(item) for item in evidence).lower()


def artifact_paths(record: dict[str, Any]) -> list[str]:
    artifacts: list[Any] = []
    manifest = record.get("artifact_manifest") if isinstance(record.get("artifact_manifest"), dict) else {}
    if isinstance(manifest.get("artifacts"), list):
        artifacts.extend(manifest["artifacts"])
    if isinstance(record.get("evidence_artifacts"), list):
        artifacts.extend(record["evidence_artifacts"])
    out: list[str] = []
    for item in artifacts:
        if isinstance(item, dict):
            path = str(item.get("path") or "").strip()
        else:
            path = str(item or "").strip()
        if path:
            out.append(path.lower())
    return out


def has_structured_artifact_record(record: dict[str, Any]) -> bool:
    return isinstance(record.get("artifact_manifest"), dict) or isinstance(record.get("evidence_artifacts"), list)


def visible_write_browser_evidence(name: str, record: dict[str, Any]) -> dict[str, Any]:
    if not bool(record.get("visible_write_required")):
        return {"name": name, "status": "pass", "reason": "visible_write_not_required", "blocking": False}
    paths = artifact_paths(record)
    if has_structured_artifact_record(record):
        has_screenshot = any(path.endswith((".png", ".jpg", ".jpeg", ".webp")) for path in paths)
        has_input = any(path.endswith(".input.txt") or "transcript" in path for path in paths)
        if has_screenshot and has_input:
            return {"name": name, "status": "pass", "reason": "browser_structured_artifacts_present", "blocking": False}
        return {
            "name": name,
            "status": "missing",
            "reason": "browser_structured_screenshot_and_input_required",
            "blocking": True,
        }
    text = evidence_text(record)
    has_screenshot = "screenshot" in text or ".png" in text or ".webp" in text
    has_input = "input" in text or "click" in text or "typed" in text
    if has_screenshot and has_input:
        return {"name": name, "status": "pass", "reason": "browser_text_evidence_present", "blocking": False}
    return {
        "name": name,
        "status": "missing",
        "reason": "browser_text_evidence_missing_advisory",
        "blocking": False,
    }


def no_worker_self_report(name: str, record: dict[str, Any]) -> dict[str, Any]:
    text = evidence_text(record)
    if not text:
        return {"name": name, "status": "missing", "reason": "evidence_required_advisory", "blocking": False}
    has_independent_signal = any(token in text for token in ("supervisor:", "verifier:", "audit:", "artifact", "pytest", "npm run", "report"))
    worker_only = "worker:" in text and not has_independent_signal
    return {
        "name": name,
        "status": "fail" if worker_only else "pass",
        "reason": "worker_self_report_only" if worker_only else "independent_or_command_evidence_present",
        "blocking": False,
    }


def historical_evidence_freeze(name: str, record: dict[str, Any]) -> dict[str, Any]:
    latest_failure = record.get("latest_failure_packet") if isinstance(record.get("latest_failure_packet"), dict) else {}
    details = latest_failure.get("details") if isinstance(latest_failure.get("details"), dict) else {}
    overflow = "\n".join(str(item) for item in details.get("overflow_paths") or [])
    if "state/evidence/" in overflow or "state/logs/" in overflow or "state/runs/" in overflow:
        return {"name": name, "status": "fail", "reason": "historical_artifact_modified", "blocking": True}
    return {"name": name, "status": "pass", "reason": "no_historical_artifact_violation", "blocking": False}


def capability_residual(name: str, record: dict[str, Any]) -> dict[str, Any]:
    text = evidence_text(record)
    if "residual" in text and any(token in text for token in ("live", "negative", "bypass", "probe")):
        return {"name": name, "status": "pass", "reason": "residual_probe_evidence_present", "blocking": False}
    return {"name": name, "status": "missing", "reason": "residual_probe_evidence_required_advisory", "blocking": False}
