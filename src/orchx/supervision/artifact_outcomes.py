"""Compatibility wrapper for supervision outcome gates.

New code should import from ``orchx.domains.supervision.outcomes``.  This file
keeps the earlier public module path stable while OrchX is split by domain.
"""

from __future__ import annotations

from orchx.domains.supervision.outcomes import (
    ASSET_SUFFIXES,
    CONFIG_SUFFIXES,
    DEFAULT_PRIMARY_KINDS,
    DEFAULT_SUPPORTING_KINDS,
    DOC_SUFFIXES,
    SOURCE_SUFFIXES,
    TEST_COMMAND_PATTERNS,
    build_outcome_policy,
    build_task_outcome_gate,
    classify_artifact_path,
    config_bool,
    has_behavior_evidence,
    infer_primary_kinds_from_task,
    infer_primary_kinds_from_write_scope,
    outcome_gate_evidence,
    outcome_gate_failure_reason,
    task_delta_for,
)

__all__ = [
    "ASSET_SUFFIXES",
    "CONFIG_SUFFIXES",
    "DEFAULT_PRIMARY_KINDS",
    "DEFAULT_SUPPORTING_KINDS",
    "DOC_SUFFIXES",
    "SOURCE_SUFFIXES",
    "TEST_COMMAND_PATTERNS",
    "build_outcome_policy",
    "build_task_outcome_gate",
    "classify_artifact_path",
    "config_bool",
    "has_behavior_evidence",
    "infer_primary_kinds_from_task",
    "infer_primary_kinds_from_write_scope",
    "outcome_gate_evidence",
    "outcome_gate_failure_reason",
    "task_delta_for",
]
