"""Structured event persistence for OrchX state.

The monitor, autopilot and worker lifecycle all append to the same canonical
audit ledger. Keeping the append rules in one state-domain module prevents the
core repository from growing another copy of event semantics.
"""

from __future__ import annotations

import fcntl
import hmac
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


ZERO_HASH = "0" * 64
EVENT_CHAIN_FIELDS = {"prev_hash", "content_hash", "chain_hash"}


class EventStore:
    """Append structured events to the canonical JSONL audit ledger."""

    def __init__(self, *, state_dir: Path, events_path: Path, max_event_lines: int = 200) -> None:
        self.state_dir = state_dir
        self.events_path = events_path
        self.cursor_path = state_dir / "events.seq"
        self.lock_path = state_dir / "events.lock"
        self.max_event_lines = max(1, int(max_event_lines))
        self._integrity_cache_key: tuple[int, int] | None = None
        self._integrity_cache: dict[str, Any] | None = None

    def append(
        self,
        kind: str,
        source: str,
        message: str,
        level: str = "info",
        *,
        worker_id: str = "",
        task_id: str = "",
        provenance: str = "",
        confidence: str = "",
        fingerprint: str = "",
        dedupe_key: str = "",
    ) -> None:
        """Append one monitor/audit event to the append-only ledger."""

        self.state_dir.mkdir(parents=True, exist_ok=True)
        # Sequence allocation, chain lookup, append and durability are one
        # transaction.  Locking only the JSONL append is insufficient: two
        # processes can otherwise allocate the same sequence and prev_hash.
        with self.lock_path.open("a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                seq = next_event_seq(self.events_path, self.cursor_path)
                base = {
                    "kind": kind,
                    "source": source,
                    "message": message,
                    "level": level,
                    "timestamp": now_iso(),
                }
                event_fingerprint_value = fingerprint or event_fingerprint(base)
                payload = {
                    "event_id": f"ev-{seq:06d}-{event_fingerprint_value[:10]}",
                    "seq": seq,
                    "kind": kind,
                    "source": source,
                    "message": message,
                    "level": level,
                    "timestamp": base["timestamp"],
                    "worker_id": worker_id,
                    "task_id": task_id,
                    "provenance": provenance or source,
                    "confidence": confidence or "medium",
                    "fingerprint": event_fingerprint_value,
                    "dedupe_key": dedupe_key or event_fingerprint_value[:16],
                }
                prev_hash = latest_chain_hash(self.events_path)
                payload["prev_hash"] = prev_hash
                payload["content_hash"] = event_content_hash(payload)
                payload["chain_hash"] = event_chain_hash(prev_hash, str(payload["content_hash"]))
                with self.events_path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

        self.maybe_rotate()

    def integrity(self) -> dict[str, Any]:
        """Verify the append-only ledger, caching by exact file size/mtime.

        The first read checks every non-empty record. Subsequent monitor
        snapshots are O(1) until the ledger changes.
        """

        try:
            stat = self.events_path.stat()
        except FileNotFoundError:
            return {
                "status": "ok",
                "event_count": 0,
                "last_seq": 0,
                "last_chain_hash": ZERO_HASH,
            }
        except OSError as exc:
            return {"status": "unreadable", "error": type(exc).__name__}

        cache_key = (int(stat.st_size), int(stat.st_mtime_ns))
        if self._integrity_cache_key == cache_key and self._integrity_cache is not None:
            return dict(self._integrity_cache)

        result = verify_event_ledger(self.events_path)
        self._integrity_cache_key = cache_key
        self._integrity_cache = dict(result)
        return result

    def maybe_rotate(self) -> None:
        """Compatibility hook; the canonical event ledger is never truncated."""

        return


def next_event_seq(path: Path, cursor_path: Path | None = None) -> int:
    """Return the next monotonic event sequence for an events JSONL file.

    The sequence cursor lives outside the JSONL ledger so manual recovery or
    partial file corruption does not force sequence reuse.
    """

    if cursor_path is not None:
        try:
            cursor_path.parent.mkdir(parents=True, exist_ok=True)
            if cursor_path.exists():
                current = int((cursor_path.read_text(encoding="utf-8").strip() or "0"))
            else:
                current = count_events(path)
            next_value = current + 1
            with cursor_path.open("w", encoding="utf-8") as handle:
                handle.write(f"{next_value}\n")
                handle.flush()
                os.fsync(handle.fileno())
            return next_value
        except (OSError, ValueError):
            pass
    if not path.exists():
        return 1
    try:
        return count_events(path) + 1
    except OSError:
        return 1


def count_events(path: Path) -> int:
    """Count non-empty events in the canonical JSONL ledger."""

    if not path.exists():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip())


def event_fingerprint(payload: dict[str, Any]) -> str:
    """Stable fingerprint used for event de-duplication and traceability."""

    stable = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def event_content_hash(payload: dict[str, Any]) -> str:
    """Hash the event payload excluding chain metadata."""

    stable_payload = {
        key: value
        for key, value in payload.items()
        if key not in EVENT_CHAIN_FIELDS
    }
    return event_fingerprint(stable_payload)


def event_chain_hash(prev_hash: str, content_hash: str) -> str:
    """Hash one event into the append chain."""

    stable = json.dumps(
        {"content_hash": content_hash, "prev_hash": prev_hash or ZERO_HASH},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(stable.encode("utf-8")).hexdigest()


def latest_chain_hash(path: Path) -> str:
    """Return the latest chain hash in the canonical event ledger."""

    if not path.exists():
        return ZERO_HASH
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            position = handle.tell()
            buffer = b""
            while position > 0 and len(buffer) < 1_048_576:
                size = min(8192, position)
                position -= size
                handle.seek(position)
                buffer = handle.read(size) + buffer
                lines = buffer.splitlines()
                if position > 0 and lines:
                    lines = lines[1:]
                for raw_line in reversed(lines):
                    if not raw_line.strip():
                        continue
                    payload = json.loads(raw_line.decode("utf-8", errors="replace"))
                    if isinstance(payload, dict):
                        chain_hash = str(payload.get("chain_hash") or "").strip()
                        if chain_hash:
                            return chain_hash
                        return event_content_hash(payload)
                if b"\n" in buffer:
                    break
    except (OSError, json.JSONDecodeError):
        return ZERO_HASH
    return ZERO_HASH


def verify_event_ledger(path: Path) -> dict[str, Any]:
    """Return an integrity receipt for a canonical event JSONL ledger."""

    previous_hash = ZERO_HASH
    previous_seq = 0
    event_count = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line in enumerate(handle, start=1):
                if not line.strip():
                    continue
                try:
                    payload = json.loads(line)
                except json.JSONDecodeError:
                    return {
                        "status": "corrupt",
                        "event_count": event_count,
                        "line": line_number,
                        "reason": "invalid_json",
                    }
                if not isinstance(payload, dict):
                    return {
                        "status": "corrupt",
                        "event_count": event_count,
                        "line": line_number,
                        "reason": "event_not_object",
                    }
                try:
                    seq = int(payload.get("seq"))
                except (TypeError, ValueError):
                    return {
                        "status": "corrupt",
                        "event_count": event_count,
                        "line": line_number,
                        "reason": "invalid_seq",
                    }
                if seq <= previous_seq:
                    return {
                        "status": "corrupt",
                        "event_count": event_count,
                        "line": line_number,
                        "reason": "non_monotonic_seq",
                        "seq": seq,
                        "previous_seq": previous_seq,
                    }
                supplied_previous = str(payload.get("prev_hash") or "")
                if supplied_previous != previous_hash:
                    return {
                        "status": "corrupt",
                        "event_count": event_count,
                        "line": line_number,
                        "reason": "prev_hash_mismatch",
                        "seq": seq,
                    }
                content_hash = event_content_hash(payload)
                if not hmac.compare_digest(str(payload.get("content_hash") or ""), content_hash):
                    return {
                        "status": "corrupt",
                        "event_count": event_count,
                        "line": line_number,
                        "reason": "content_hash_mismatch",
                        "seq": seq,
                    }
                chain_hash = event_chain_hash(previous_hash, content_hash)
                if not hmac.compare_digest(str(payload.get("chain_hash") or ""), chain_hash):
                    return {
                        "status": "corrupt",
                        "event_count": event_count,
                        "line": line_number,
                        "reason": "chain_hash_mismatch",
                        "seq": seq,
                    }
                previous_hash = chain_hash
                previous_seq = seq
                event_count += 1
    except OSError as exc:
        return {"status": "unreadable", "error": type(exc).__name__}
    return {
        "status": "ok",
        "event_count": event_count,
        "last_seq": previous_seq,
        "last_chain_hash": previous_hash,
    }


def now_iso() -> str:
    return datetime.now(tz=UTC).isoformat()
