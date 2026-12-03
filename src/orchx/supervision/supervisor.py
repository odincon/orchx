"""Autopilot / coffee-mode supervisor for OrchX.

Runs a background loop that inspects task state and applies policy-driven
mutations (approve verified reviews, reject failing reviews, unblock stale
blocks). All actions go through :class:`StateRepository.mutate_task` so audit
events flow through the normal event log with ``source='autopilot'``.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from orchx.state import StateRepository


DEFAULT_POLICY: dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 15,
    "auto_approve_verified": True,
    "auto_reject_failing": False,
    "reject_reason": "autopilot: verify_status=failing",
    "auto_unblock_after_seconds": 0,  # 0 disables
    "max_actions_per_tick": 5,
}

_POLICY_KEYS = set(DEFAULT_POLICY.keys())
_HISTORY_MAX = 200


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class AutoSupervisor:
    """Background policy loop that drives routine task moves."""

    def __init__(self, repository: StateRepository) -> None:
        self.repository = repository
        self.policy_path: Path = repository.state_dir / "autopilot.json"
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._history: deque[dict[str, Any]] = deque(maxlen=_HISTORY_MAX)
        self._last_tick: str | None = None
        self._last_error: str | None = None
        self._policy: dict[str, Any] = self._load_policy()

        if self._policy.get("enabled"):
            self.start()

    # ── Policy persistence ─────────────────────────────────────────

    def _load_policy(self) -> dict[str, Any]:
        merged = dict(DEFAULT_POLICY)
        if self.policy_path.exists():
            try:
                with self.policy_path.open("r", encoding="utf-8") as handle:
                    data = json.load(handle)
                if isinstance(data, dict):
                    for key in _POLICY_KEYS:
                        if key in data:
                            merged[key] = data[key]
            except (OSError, json.JSONDecodeError):
                pass
        return self._coerce_policy(merged)

    @staticmethod
    def _coerce_policy(raw: dict[str, Any]) -> dict[str, Any]:
        out = dict(DEFAULT_POLICY)
        out["enabled"] = bool(raw.get("enabled", False))
        try:
            out["interval_seconds"] = max(3, int(raw.get("interval_seconds", 15)))
        except (TypeError, ValueError):
            out["interval_seconds"] = 15
        out["auto_approve_verified"] = bool(raw.get("auto_approve_verified", True))
        out["auto_reject_failing"] = bool(raw.get("auto_reject_failing", False))
        reason = str(raw.get("reject_reason", DEFAULT_POLICY["reject_reason"])).strip()
        out["reject_reason"] = reason or DEFAULT_POLICY["reject_reason"]
        try:
            out["auto_unblock_after_seconds"] = max(0, int(raw.get("auto_unblock_after_seconds", 0)))
        except (TypeError, ValueError):
            out["auto_unblock_after_seconds"] = 0
        try:
            out["max_actions_per_tick"] = max(1, min(50, int(raw.get("max_actions_per_tick", 5))))
        except (TypeError, ValueError):
            out["max_actions_per_tick"] = 5
        return out

    def _save_policy(self) -> None:
        self.repository.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.policy_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self._policy, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.policy_path)

    # ── Public API ─────────────────────────────────────────────────

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "policy": dict(self._policy),
                "history": list(self._history),
                "last_tick": self._last_tick,
                "last_error": self._last_error,
            }

    def update_policy(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Merge ``patch`` into current policy and persist."""

        if not isinstance(patch, dict):
            raise ValueError("policy patch must be an object")
        with self._lock:
            merged = dict(self._policy)
            for key, value in patch.items():
                if key in _POLICY_KEYS:
                    merged[key] = value
            self._policy = self._coerce_policy(merged)
            self._save_policy()
            enabled = self._policy["enabled"]
        if enabled and not self.running:
            self.start()
        elif not enabled and self.running:
            self.stop()
        self.repository.append_event(
            kind="autopilot",
            source="autopilot",
            level="info",
            message=(
                f"policy updated · enabled={self._policy['enabled']} "
                f"· approve={self._policy['auto_approve_verified']} "
                f"· reject={self._policy['auto_reject_failing']} "
                f"· interval={self._policy['interval_seconds']}s"
            ),
        )
        return self.status()

    def start(self) -> dict[str, Any]:
        with self._lock:
            if self.running:
                return self.status()
            self._stop_event.clear()
            self._policy["enabled"] = True
            self._save_policy()
            thread = threading.Thread(
                target=self._run_loop, name="orchx-autopilot", daemon=True
            )
            self._thread = thread
        thread.start()
        self.repository.append_event(
            kind="autopilot",
            source="autopilot",
            level="success",
            message="autopilot started (coffee mode)",
        )
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self.running:
                self._policy["enabled"] = False
                self._save_policy()
                return self.status()
            self._stop_event.set()
            thread = self._thread
            self._policy["enabled"] = False
            self._save_policy()
        if thread is not None:
            thread.join(timeout=2.0)
        with self._lock:
            self._thread = None
        self.repository.append_event(
            kind="autopilot",
            source="autopilot",
            level="info",
            message="autopilot stopped",
        )
        return self.status()

    # ── Loop ───────────────────────────────────────────────────────

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                interval = max(3, int(self._policy["interval_seconds"]))
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001 — supervisor must not crash
                with self._lock:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                self.repository.append_event(
                    kind="autopilot",
                    source="autopilot",
                    level="warning",
                    message=f"tick failed: {exc}",
                )
            # Sleep in small slices so stop() returns quickly
            waited = 0.0
            while waited < interval and not self._stop_event.is_set():
                time.sleep(0.5)
                waited += 0.5

    def _tick(self) -> None:
        with self._lock:
            policy = dict(self._policy)
        self._last_tick = _now_iso()

        if not policy.get("enabled"):
            return

        snapshot = self.repository.snapshot(include_logs=False)
        tasks_view = snapshot.get("tasks", []) or []

        budget = int(policy["max_actions_per_tick"])
        applied = 0
        unblock_after = int(policy["auto_unblock_after_seconds"])
        now_ts = time.time()

        for task in tasks_view:
            if applied >= budget:
                break
            task_id = str(task.get("id") or "")
            if not task_id:
                continue
            status = str(task.get("status", ""))
            verify = str(task.get("verify_status", ""))

            action = None
            reason = None

            if (
                policy["auto_approve_verified"]
                and status == "review"
                and verify in {"verified", "pass"}
            ):
                action = "approve"
            elif (
                policy["auto_reject_failing"]
                and status == "review"
                and verify in {"failing", "fail"}
            ):
                action = "reject"
                reason = policy["reject_reason"]
            elif (
                unblock_after > 0
                and status in {"blocked", "failed"}
                and self._task_age_seconds(task, now_ts) >= unblock_after
            ):
                action = "unblock"

            if action is None:
                continue

            payload: dict[str, Any] = {}
            if action == "reject" and reason:
                payload["reason"] = reason

            try:
                updated = self.repository.mutate_task(task_id, action, payload)
            except ValueError as exc:
                self._record_history(task_id, action, ok=False, detail=str(exc))
                continue

            applied += 1
            self._record_history(
                task_id,
                action,
                ok=True,
                detail=f"status {status} → {updated.get('status', '?')}",
            )
            self.repository.append_event(
                kind="autopilot",
                source="autopilot",
                level="success" if action != "reject" else "warning",
                message=f"auto-{action} task {task_id}",
            )

    @staticmethod
    def _task_age_seconds(task: dict[str, Any], now_ts: float) -> float:
        raw = task.get("updated_at") or task.get("created_at")
        if not raw:
            return 0.0
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, now_ts - parsed.timestamp())

    def _record_history(
        self,
        task_id: str,
        action: str,
        ok: bool,
        detail: str,
    ) -> None:
        entry = {
            "ts": _now_iso(),
            "task_id": task_id,
            "action": action,
            "ok": ok,
            "detail": detail,
        }
        with self._lock:
            self._history.append(entry)
            self._last_error = None if ok else detail
