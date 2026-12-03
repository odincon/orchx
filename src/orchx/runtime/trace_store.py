"""orchx.runtime.trace_store — durable LLM trace storage for workers.

Each worker run writes a single jsonl file at
    {state_dir}/traces/{worker_id}/{turn_id}.jsonl

Each line is one structured event. Schema:

    {
      "schema": "orchx.trace.v1",
      "worker_id": "<bash-safe module name>",
      "turn_id": "<codex thread_id or fallback uuid>",
      "ts": "<ISO8601 UTC>",
      "event_type": "thread_started" | "turn_started" | "turn_completed"
                   | "agent_message" | "reasoning" | "tool_call"
                   | "tool_result" | "error" | "raw",
      "payload": <dict, event-specific>
    }

agent_message payloads carry visible worker output. tool_call / tool_result
capture file ops and shell commands. raw is the fallback for events whose
schema we haven't normalized. Provider adapters must redact hidden
deliberation before writing trace records by default; traces may keep event
metadata, hashes, and risk flags. Raw hidden deliberation is only retained
when an operator explicitly enables that trace mode for a local run.

A separate `metadata.json` is written next to the jsonl on first event with
worker_id, started_at, and codex thread_id. The store is **append-only**;
files are never updated in place.

PII masking: applied on payload string fields before write. Patterns matched
are configurable via the `[trace.pii_patterns]` config block; sensible
defaults are provided here for common cases.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from orchx.shared.redaction import mask_pii, mask_sensitive, sensitive_patterns_from_env


SCHEMA_VERSION = "orchx.trace.v1"


def _mask_payload_strings(value: Any) -> Any:
    """Recursively apply mask_pii to all string leaves of a JSON-shaped value."""
    if isinstance(value, str):
        return mask_pii(value)
    if isinstance(value, list):
        return [_mask_payload_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: _mask_payload_strings(val) for key, val in value.items()}
    return value


# ───────────────────────────────────────────────────────────────────
# Store
# ───────────────────────────────────────────────────────────────────


@dataclass
class TraceStoreConfig:
    """Configuration for a trace store instance."""

    state_dir: Path
    """Root state directory (typically ~/orchx/state)."""
    pii_mask: bool = True
    """When False, payloads are written verbatim. Default on."""
    sensitive_patterns: tuple[str, ...] = ()
    """Additional regular expressions whose matches are never persisted."""

    @property
    def traces_root(self) -> Path:
        return self.state_dir / "traces"


class TraceStore:
    """Append-only jsonl writer for one worker's trace events.

    Usage:
        store = TraceStore(config, worker_id="example-task", turn_id="auto")
        store.record_event("agent_message", {"text": "..."})
        ...
        store.close()

    Thread-safety: not thread-safe; each worker process should own its own
    instance.
    """

    def __init__(
        self,
        config: TraceStoreConfig,
        *,
        worker_id: str,
        turn_id: Optional[str] = None,
    ) -> None:
        self.config = config
        self.worker_id = _sanitize_worker_id(worker_id)
        self.turn_id = turn_id or f"turn-{uuid.uuid4().hex[:12]}"
        self._dir = config.traces_root / self.worker_id
        self._dir.mkdir(parents=True, exist_ok=True)
        self._path = self._dir / f"{self.turn_id}.jsonl"
        self._metadata_path = self._dir / "metadata.json"
        self._handle: Optional[Any] = None
        self._opened_at: Optional[float] = None

    # ── Lifecycle ─────────────────────────────────────────────────

    def open(self) -> "TraceStore":
        if self._handle is not None:
            return self
        # Append mode so resuming on the same turn_id appends; new turn_ids
        # get fresh files.
        self._handle = self._path.open("a", encoding="utf-8")
        self._opened_at = time.time()
        self._write_metadata_if_absent()
        return self

    def close(self) -> None:
        if self._handle is None:
            return
        try:
            self._handle.flush()
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "TraceStore":
        return self.open()

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # ── Writing ───────────────────────────────────────────────────

    def record_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """Append one event line to the trace file.

        Silently no-ops if the store hasn't been opened (the caller forgot
        to call .open() / use as context manager). This prevents the worker
        from crashing because of trace bookkeeping.
        """
        if self._handle is None:
            return
        masked = _mask_payload_strings(payload) if self.config.pii_mask else payload
        masked = _mask_sensitive_payload(masked, self.config.sensitive_patterns)
        record = {
            "schema": SCHEMA_VERSION,
            "worker_id": self.worker_id,
            "turn_id": self.turn_id,
            "ts": datetime.now(timezone.utc).isoformat(),
            "event_type": event_type,
            "payload": masked,
        }
        try:
            self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            self._handle.flush()
        except (OSError, ValueError):
            # Trace must never break the worker. Drop the event silently.
            pass

    def update_thread_id(self, thread_id: str) -> None:
        """Promote a codex thread_id into the metadata file after the
        thread.started event arrives.
        """
        if not thread_id:
            return
        try:
            meta = self._read_metadata()
            meta["codex_thread_id"] = thread_id
            self._metadata_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except (OSError, ValueError):
            pass

    def update_provider_session_id(self, session_id: str) -> None:
        """Persist a non-secret provider resume handle for this worker."""

        if not session_id:
            return
        try:
            meta = self._read_metadata()
            meta["provider_session_id"] = str(session_id)
            self._metadata_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except (OSError, ValueError):
            pass

    # ── Metadata ──────────────────────────────────────────────────

    def _write_metadata_if_absent(self) -> None:
        if self._metadata_path.exists():
            return
        meta = {
            "worker_id": self.worker_id,
            "turn_id": self.turn_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "schema": SCHEMA_VERSION,
        }
        try:
            self._metadata_path.write_text(
                json.dumps(meta, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _read_metadata(self) -> dict[str, Any]:
        if not self._metadata_path.exists():
            return {}
        try:
            return json.loads(self._metadata_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    # ── Read API (for export / dashboard) ─────────────────────────

    @property
    def jsonl_path(self) -> Path:
        return self._path

    @property
    def metadata_path(self) -> Path:
        return self._metadata_path


# ───────────────────────────────────────────────────────────────────
# Helpers
# ───────────────────────────────────────────────────────────────────


_WORKER_ID_SANITIZE = re.compile(r"[^A-Za-z0-9._-]")


def _sanitize_worker_id(worker_id: str) -> str:
    """Match the SAFE_MODULE convention from run-worker.sh."""
    if not worker_id:
        return "unknown"
    return _WORKER_ID_SANITIZE.sub("_", worker_id)


def _mask_sensitive_payload(value: Any, patterns: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return mask_sensitive(value, patterns)
    if isinstance(value, list):
        return [_mask_sensitive_payload(item, patterns) for item in value]
    if isinstance(value, dict):
        return {key: _mask_sensitive_payload(child, patterns) for key, child in value.items()}
    return value


def resolve_state_dir() -> Path:
    """Resolve the state directory from environment / config.

    Mirrors the bash `orchx_state_dir` helper without requiring orchx config
    loaders (which would pull in the wider runtime). Honors `ORCHX_STATE_DIR`
    env var first, then falls back to {orchx_root}/state.
    """
    env_dir = os.environ.get("ORCHX_STATE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    # Fallback: walk up from this file to orchx root (orchx/src/orchx/runtime/trace_store.py
    # → orchx). This is fragile only if the tree moves, in which case the env
    # var is the recommended override.
    here = Path(__file__).resolve()
    orchx_root = here.parents[3]
    return orchx_root / "state"


def trace_enabled() -> bool:
    """Return True iff `ORCHX_TRACE_LEVEL` is set to a non-off value.

    Recognized values (case-insensitive):
        "full" | "on" | "1" | "true" → enabled
        "off" | "none" | "0" | ""     → disabled
    Default: disabled until explicitly opted in (will flip after A3
    validation gate passes).
    """
    raw = os.environ.get("ORCHX_TRACE_LEVEL", "").strip().lower()
    return raw in {"full", "on", "1", "true"}
