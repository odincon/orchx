"""Canonical task contract validation for OrchX control-plane tasks."""

from __future__ import annotations

from typing import Any


CORE_TASK_CONTRACT_FIELDS = [
    "task_kind",
    "owner_domain",
    "module_owner",
]

DISPATCH_TASK_CONTRACT_FIELDS = [
    *CORE_TASK_CONTRACT_FIELDS,
    "goal",
    "write_scope",
    "forbidden_scope",
    "input_contracts",
    "output_contracts",
    "affected_tests",
    "acceptance",
]


def field_has_value(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | tuple | set):
        return any(str(item or "").strip() for item in value)
    return value is not None


def task_is_legacy_readonly(task: dict[str, Any] | None) -> bool:
    if not task:
        return False
    return str(task.get("legacy_readonly") or "").strip().lower() in {"1", "true", "yes", "on"}


def missing_task_contract_fields(
    task: dict[str, Any] | None,
    *,
    fields: list[str] | tuple[str, ...] = DISPATCH_TASK_CONTRACT_FIELDS,
) -> list[str]:
    if not task:
        return list(fields)
    if task_is_legacy_readonly(task):
        return []
    return [field for field in fields if not field_has_value(task.get(field))]


def task_contract_status(task: dict[str, Any] | None) -> str:
    if not task:
        return "missing_task_card"
    if task_is_legacy_readonly(task):
        return "legacy_readonly"
    missing = missing_task_contract_fields(task)
    return "ok" if not missing else "contract_fields_missing"

