"""Run-scoped process ownership and deterministic stop receipts."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from orchx.shared.common import safe_name


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def pid_is_running(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    try:
        os.kill(value, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        fields = Path(f"/proc/{value}/stat").read_text(encoding="utf-8").split()
    except OSError:
        return True
    return not (len(fields) > 2 and fields[2] == "Z")


class ProcessRegistry:
    """Persistent exact-process registry for one OrchX run."""

    def __init__(self, state_dir: Path, run_id: str) -> None:
        self.state_dir = state_dir
        self.run_id = str(run_id or "standalone")
        self.process_dir = state_dir / "processes"
        self.path = self.process_dir / f"{safe_name(self.run_id)}.json"
        self.lock_path = self.process_dir / f"{safe_name(self.run_id)}.lock"
        self.stop_receipt_path = self.process_dir / f"{safe_name(self.run_id)}.stop.json"
        self.stop_request_path = self.process_dir / f"{safe_name(self.run_id)}.stop-request.json"

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self.process_dir.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def load(self) -> dict[str, Any]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            value = {}
        if not isinstance(value, dict):
            value = {}
        value.setdefault("run_id", self.run_id)
        value.setdefault("processes", [])
        return value

    def _write(self, payload: dict[str, Any]) -> None:
        self.process_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def register(
        self,
        *,
        task_id: str,
        attempt: int,
        role: str,
        pid: int,
        pgid: int,
        sid: int,
        log_path: str = "",
    ) -> dict[str, Any]:
        record = {
            "run_id": self.run_id,
            "task_id": str(task_id),
            "attempt": max(1, int(attempt or 1)),
            "role": str(role),
            "pid": int(pid),
            "pgid": int(pgid),
            "sid": int(sid),
            "started_at": now_iso(),
            "status": "running",
            "exit_code": None,
            "log_path": str(log_path),
        }
        with self._lock():
            payload = self.load()
            processes = [
                item
                for item in payload.get("processes") or []
                if not (isinstance(item, dict) and int(item.get("pid") or 0) == int(pid))
            ]
            processes.append(record)
            payload["processes"] = processes
            payload["updated_at"] = now_iso()
            self._write(payload)
        return record

    def mark_exited(self, pid: int, exit_code: int | None) -> None:
        with self._lock():
            payload = self.load()
            for item in payload.get("processes") or []:
                if isinstance(item, dict) and int(item.get("pid") or 0) == int(pid):
                    item["status"] = "exited"
                    item["exit_code"] = exit_code
                    item["exited_at"] = now_iso()
            payload["updated_at"] = now_iso()
            self._write(payload)

    def active(self) -> list[dict[str, Any]]:
        return [
            dict(item)
            for item in self.load().get("processes") or []
            if isinstance(item, dict)
            and str(item.get("status") or "") == "running"
            and pid_is_running(item.get("pid"))
        ]

    def terminate(
        self,
        *,
        request_id: str,
        grace_seconds: float = 5.0,
        reason: str = "supervisor requested stop",
    ) -> dict[str, Any]:
        requested_at = datetime.now(UTC)
        stop_request = {
            "request_id": str(request_id),
            "run_id": self.run_id,
            "requested_at": requested_at.isoformat(timespec="seconds"),
            "status": "stop_requested",
            "reason": str(reason or "supervisor requested stop"),
            "deadline": (requested_at + timedelta(seconds=max(0.0, float(grace_seconds)))).isoformat(
                timespec="seconds"
            ),
        }
        self.process_dir.mkdir(parents=True, exist_ok=True)
        self.stop_request_path.write_text(
            json.dumps(stop_request, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        records = self.active()
        signaled: list[int] = []
        escalated: list[int] = []
        own_pgid = os.getpgrp()
        for record in records:
            pid = int(record.get("pid") or 0)
            pgid = int(record.get("pgid") or 0)
            try:
                if pgid > 0 and pgid != own_pgid:
                    os.killpg(pgid, signal.SIGTERM)
                elif pid > 0 and pid != os.getpid():
                    os.kill(pid, signal.SIGTERM)
                signaled.append(pid)
            except (ProcessLookupError, PermissionError):
                continue

        deadline = time.monotonic() + max(0.0, float(grace_seconds))
        while time.monotonic() < deadline:
            if not any(pid_is_running(item.get("pid")) for item in records):
                break
            time.sleep(0.05)

        for record in records:
            pid = int(record.get("pid") or 0)
            if not pid_is_running(pid):
                continue
            pgid = int(record.get("pgid") or 0)
            try:
                if pgid > 0 and pgid != own_pgid:
                    os.killpg(pgid, signal.SIGKILL)
                elif pid > 0 and pid != os.getpid():
                    os.kill(pid, signal.SIGKILL)
                escalated.append(pid)
            except (ProcessLookupError, PermissionError):
                continue

        kill_deadline = time.monotonic() + 2.0
        while time.monotonic() < kill_deadline:
            if not any(pid_is_running(item.get("pid")) for item in records):
                break
            time.sleep(0.05)

        survivors = [int(item.get("pid") or 0) for item in records if pid_is_running(item.get("pid"))]
        exited = [int(item.get("pid") or 0) for item in records if int(item.get("pid") or 0) not in survivors]
        with self._lock():
            payload = self.load()
            for item in payload.get("processes") or []:
                if not isinstance(item, dict) or int(item.get("pid") or 0) not in exited:
                    continue
                item["status"] = "exited"
                item["exited_at"] = now_iso()
                item.setdefault("exit_code", None)
            payload["updated_at"] = now_iso()
            self._write(payload)
        receipt = {
            "request_id": str(request_id),
            "run_id": self.run_id,
            "completed_at": now_iso(),
            "signaled": signaled,
            "exited": exited,
            "escalated": escalated,
            "survivors": survivors,
            "status": "stopped" if not survivors else "survivors",
        }
        self.stop_receipt_path.write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
        return receipt

    def public_state(self) -> dict[str, Any]:
        """Return process ownership plus any stop request/receipt."""

        payload = self.load()
        payload["active_processes"] = self.active()
        for key, path in (
            ("stop_request", self.stop_request_path),
            ("stop_receipt", self.stop_receipt_path),
        ):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                value = {}
            payload[key] = value if isinstance(value, dict) else {}
        return payload
