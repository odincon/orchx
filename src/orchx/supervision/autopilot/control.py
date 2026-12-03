"""Detached run and stop controls for OrchX autopilot."""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from orchx.supervision.autopilot.runtime import verification_env
from orchx.supervision.process_registry import ProcessRegistry
from orchx.shared.common import config_get, resolve_path, safe_name


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def load_latest_state(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    latest = state_dir / "autopilot" / "latest.json"
    if not latest.exists():
        return {}
    return json.loads(latest.read_text(encoding="utf-8"))


def write_autopilot_state(root: Path, config: dict[str, Any], state: dict[str, Any]) -> None:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    autopilot_dir = state_dir / "autopilot"
    run_id = str(state.get("run_id") or "")
    autopilot_dir.mkdir(parents=True, exist_ok=True)
    targets = [autopilot_dir / "latest.json"]
    if run_id:
        targets.append(autopilot_dir / "runs" / f"{run_id}.json")
    for path in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def request_stop(root: Path, config: dict[str, Any], run_id: str = "") -> dict[str, Any]:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    autopilot_dir = state_dir / "autopilot"
    autopilot_dir.mkdir(parents=True, exist_ok=True)
    latest = load_latest_state(root, config)
    latest_run_id = str(latest.get("run_id") or "")
    target_pid = latest.get("pid") if latest and (not run_id or run_id == latest_run_id) else None
    task_ids = [str(item) for item in latest.get("task_ids") or [] if str(item).strip()] if latest else []
    payload = {
        "request_id": f"stop-{uuid.uuid4().hex[:12]}",
        "run_id": run_id,
        "requested_at": now_iso(),
        "status": "stop_requested",
        "reason": "operator_requested",
        "deadline": (datetime.now(UTC) + timedelta(seconds=10)).isoformat(timespec="seconds"),
        "pid": target_pid or os.getpid(),
        "target_pid": target_pid or "",
        "requestor_pid": os.getpid(),
        "task_ids": task_ids,
        "attempts": {},
        "consumed_at": "",
    }
    path = autopilot_dir / "stop.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload


def start_detached(root: Path, config: dict[str, Any], argv: list[str], run_id: str) -> dict[str, Any]:
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    log_dir = resolve_path(root, config_get(config, "logging.dir", "state/logs"))
    autopilot_dir = state_dir / "autopilot"
    runs_dir = autopilot_dir / "runs"
    log_dir.mkdir(parents=True, exist_ok=True)
    runs_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"autopilot-{safe_name(run_id)}.log"
    command = [sys.executable, "-m", "orchx.cli", "--root", str(root), "autopilot", "run", "--run-id", run_id, *argv]
    env = verification_env(root)
    with log_path.open("ab") as handle:
        process = subprocess.Popen(
            command,
            cwd=root,
            stdout=handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    state = {
        "run_id": run_id,
        "status": "starting",
        "pid": process.pid,
        "started_at": now_iso(),
        "updated_at": now_iso(),
        "log_path": str(log_path),
        "command": shlex.join(command),
    }
    for path in (autopilot_dir / "latest.json", runs_dir / f"{run_id}.json"):
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    return state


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
    proc_stat = Path(f"/proc/{value}/stat")
    if proc_stat.exists():
        try:
            fields = proc_stat.read_text(encoding="utf-8").split()
            if len(fields) > 2 and fields[2] == "Z":
                return False
        except OSError:
            pass
    return True


def terminate_latest(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    state = load_latest_state(root, config)
    request = request_stop(root, config, str(state.get("run_id") or ""))
    task_ids = [str(item) for item in state.get("task_ids") or [] if str(item).strip()]
    state_dir = resolve_path(root, config_get(config, "orchx.state_dir", "state"))
    registry = ProcessRegistry(state_dir, str(state.get("run_id") or "standalone"))
    request["worker_stop_receipt"] = registry.terminate(
        request_id=str(request.get("request_id") or ""),
        grace_seconds=5.0,
    )
    pid = state.get("pid")
    if pid_is_running(pid):
        try:
            pgid = os.getpgid(int(pid))
            os.killpg(pgid, signal.SIGTERM)
            request["signal"] = "SIGTERM"
            request["signal_scope"] = "process_group"
            request["pgid"] = pgid
        except OSError as exc:
            request["signal_group_error"] = str(exc)
            try:
                os.kill(int(pid), signal.SIGTERM)
                request["signal"] = "SIGTERM"
                request["signal_scope"] = "process"
            except OSError as process_exc:
                request["signal_error"] = str(process_exc)
    supervisor_survivors: list[int] = []
    if pid_is_running(pid):
        deadline = datetime.now(UTC).timestamp() + 5.0
        while datetime.now(UTC).timestamp() < deadline and pid_is_running(pid):
            import time

            time.sleep(0.05)
        if pid_is_running(pid):
            try:
                pgid = os.getpgid(int(pid))
                os.killpg(pgid, signal.SIGKILL)
                request["escalated_signal"] = "SIGKILL"
            except OSError:
                try:
                    os.kill(int(pid), signal.SIGKILL)
                    request["escalated_signal"] = "SIGKILL"
                except OSError:
                    pass
        if pid_is_running(pid):
            supervisor_survivors.append(int(pid))
    worker_survivors = list((request.get("worker_stop_receipt") or {}).get("survivors") or [])
    request["survivors"] = [*worker_survivors, *supervisor_survivors]
    if state:
        updated = dict(state)
        updated["status"] = "stopped" if not request["survivors"] else "stop_incomplete"
        updated["stop_requested_at"] = request["requested_at"]
        updated["stopped_at"] = now_iso()
        updated["stop_reason"] = updated.get("stop_reason") or "manual_terminate"
        updated["stop_signal"] = request.get("signal", "")
        updated["stop_signal_scope"] = request.get("signal_scope", "")
        updated["stop_pgid"] = request.get("pgid", "")
        updated["stop_task_ids"] = task_ids
        updated["active_wave"] = {}
        updated["pid_running"] = bool(supervisor_survivors)
        updated["stop_receipt"] = request.get("worker_stop_receipt") or {}
        updated["stop_survivors"] = request["survivors"]
        updated["updated_at"] = updated["stopped_at"]
        write_autopilot_state(root, config, updated)
    return request
