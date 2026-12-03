"""Controlled monitor-side updates for worker provider settings."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any


SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
SAFE_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+@-]{0,127}$")
SECTION_RE = re.compile(r"^\s*\[[^\]]+\]\s*(?:#.*)?$")
PROVIDER_FIELDS = {
    "model",
    "reasoning_effort",
    "reasoning_summary",
    "permission_mode",
    "enabled",
}
ROUTER_FIELDS = {
    "enabled",
    "implementation_provider",
    "high_risk_provider",
    "review_provider",
    "concurrent_provider",
}
STRING_FIELDS = {
    "default_provider",
    "implementation_provider",
    "high_risk_provider",
    "review_provider",
    "concurrent_provider",
    "model",
    "reasoning_effort",
    "reasoning_summary",
    "permission_mode",
}
BOOL_FIELDS = {"enabled", "local_models_enabled"}


def apply_provider_settings(root: Path, config: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Persist a bounded provider/router settings patch to ``config.toml``."""

    if not isinstance(payload, dict):
        raise ValueError("Expected JSON object")
    updates = normalize_provider_settings(config, payload)
    if not updates:
        return {"status": "ok", "changed": False, "changed_keys": []}

    path = root / "config.toml"
    text = path.read_text(encoding="utf-8")
    updated = text
    changed_keys: list[str] = []
    for section, key, value in updates:
        next_text = set_toml_key(updated, section, key, format_toml_value(value))
        if next_text != updated:
            changed_keys.append(f"{section}.{key}")
            updated = next_text
    tomllib.loads(updated)
    path.write_text(updated, encoding="utf-8")
    return {
        "status": "ok",
        "changed": bool(changed_keys),
        "changed_keys": changed_keys,
    }


def normalize_provider_settings(config: dict[str, Any], payload: dict[str, Any]) -> list[tuple[str, str, str | bool]]:
    updates: list[tuple[str, str, str | bool]] = []
    configured_provider_ids = provider_id_set(config)

    default_provider = payload.get("default_provider")
    if default_provider is not None:
        provider_id = clean_id(default_provider, "default_provider", allow_empty=True)
        if provider_id:
            require_known_provider(provider_id, configured_provider_ids)
        updates.append(("worker", "default_provider", provider_id))

    if "local_models_enabled" in payload:
        updates.append(("worker.local_models", "enabled", parse_bool(payload.get("local_models_enabled"), "local_models_enabled")))

    router = payload.get("router")
    if router is not None:
        if not isinstance(router, dict):
            raise ValueError("router must be an object")
        for key in sorted(ROUTER_FIELDS):
            if key not in router:
                continue
            if key == "enabled":
                updates.append(("worker.router", key, parse_bool(router.get(key), "router.enabled")))
                continue
            provider_id = clean_id(router.get(key), f"router.{key}", allow_empty=True)
            if provider_id:
                require_known_provider(provider_id, configured_provider_ids)
            updates.append(("worker.router", key, provider_id))

    providers = payload.get("providers")
    if providers is not None:
        if isinstance(providers, dict):
            iterable = [{"provider_id": key, **(value if isinstance(value, dict) else {})} for key, value in providers.items()]
        elif isinstance(providers, list):
            iterable = providers
        else:
            raise ValueError("providers must be an object or list")
        for item in iterable:
            if not isinstance(item, dict):
                raise ValueError("provider setting must be an object")
            provider_id = clean_id(item.get("provider_id"), "provider_id")
            require_known_provider(provider_id, configured_provider_ids)
            section = f"worker.providers.{provider_id}"
            for key in sorted(PROVIDER_FIELDS):
                if key not in item:
                    continue
                value = item.get(key)
                if key == "enabled":
                    updates.append((section, key, parse_bool(value, f"{provider_id}.enabled")))
                else:
                    updates.append((section, key, clean_value(value, f"{provider_id}.{key}", allow_empty=True)))
    return updates


def provider_id_set(config: dict[str, Any]) -> set[str]:
    providers = {"codex", "codex54", "codex55", "claude"}
    configured = config.get("worker", {}).get("providers", {})
    if isinstance(configured, dict):
        providers.update(str(key) for key in configured.keys() if str(key or "").strip())
    return providers


def require_known_provider(provider_id: str, configured: set[str]) -> None:
    if provider_id not in configured:
        raise ValueError(f"unknown provider: {provider_id}")


def clean_id(value: Any, field: str, *, allow_empty: bool = False) -> str:
    text = str(value or "").strip()
    if allow_empty and not text:
        return ""
    if not text or not SAFE_ID.match(text):
        raise ValueError(f"{field} contains unsupported characters")
    return text


def clean_value(value: Any, field: str, *, allow_empty: bool = False) -> str:
    text = str(value or "").strip()
    if allow_empty and not text:
        return ""
    if "\n" in text or "\r" in text or not SAFE_VALUE.match(text):
        raise ValueError(f"{field} contains unsupported characters")
    return text


def parse_bool(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    raise ValueError(f"{field} must be boolean")


def format_toml_value(value: str | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(str(value), ensure_ascii=False)


def set_toml_key(text: str, section: str, key: str, value: str) -> str:
    lines = text.splitlines(keepends=True)
    section_header = f"[{section}]"
    start = -1
    for index, line in enumerate(lines):
        if line.strip() == section_header:
            start = index
            break
    if start < 0:
        suffix = "" if text.endswith("\n") or not text else "\n"
        return f"{text}{suffix}\n{section_header}\n{key} = {value}\n"

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if SECTION_RE.match(lines[index]):
            end = index
            break

    key_re = re.compile(rf"^(\s*){re.escape(key)}\s*=")
    for index in range(start + 1, end):
        match = key_re.match(lines[index])
        if match:
            lines[index] = f"{match.group(1)}{key} = {value}\n"
            return "".join(lines)

    insert_at = end
    lines.insert(insert_at, f"{key} = {value}\n")
    return "".join(lines)
