"""Launch and inspect the OrchX orchestration runtime."""

from __future__ import annotations

import subprocess
import time
import re
from pathlib import Path
from typing import Any


class OrchXDispatcher:
    """Background launcher for the OrchX tmux orchestration session."""

    def __init__(self, root_dir: Path, config: dict[str, Any], log_dir: Path) -> None:
        self.root_dir = root_dir
        self.config = config
        self.log_dir = log_dir

    def session_name(self) -> str:
        """Return the configured tmux session name."""

        team_config = self.config.get("team", {})
        return str(team_config.get("session_name", "orchx"))

    def is_running(self) -> bool:
        """Check whether the OrchX tmux session is already active."""

        command = ["tmux", "has-session", "-t", self.session_name()]
        result = subprocess.run(command, cwd=self.root_dir, capture_output=True, text=True, check=False)
        return result.returncode == 0

    def launch(self, sprint: int) -> dict[str, Any]:
        """Start the OrchX launch script in the background if not already running."""

        session_name = self.session_name()
        if self.is_running():
            return {
                "ok": True,
                "state": "already_running",
                "session_name": session_name,
                "sprint": sprint,
            }

        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / "dispatch.log"

        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n[dispatch] starting sprint {sprint}\n")

        log_handle = log_path.open("a", encoding="utf-8")
        try:
            process = subprocess.Popen(  # noqa: S603
                ["bash", "scripts/launch-team.sh", str(sprint)],
                cwd=self.root_dir,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                text=True,
            )

            time.sleep(1)
            exit_code = process.poll()
            if exit_code not in {None, 0}:
                detail = self._tail_log(log_path)
                raise RuntimeError(f"启动编排失败（exit {exit_code}）。{detail}".strip())

            time.sleep(2)
            if not self.is_running():
                detail = self._tail_log(log_path)
                raise RuntimeError(f"编排已启动但会话未存活。{detail}".strip())
        finally:
            log_handle.close()

        return {
            "ok": True,
            "state": "started",
            "session_name": session_name,
            "sprint": sprint,
            "pid": process.pid,
            "log_file": str(log_path),
        }

    def _tail_log(self, path: Path, lines: int = 8) -> str:
        """Return a compact tail of the dispatch log."""

        try:
            tail = path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
        except OSError:
            return ""

        compact = " | ".join(self._strip_ansi(line).strip() for line in tail if line.strip())
        return compact

    def _strip_ansi(self, text: str) -> str:
        """Remove ANSI escape sequences from captured shell output."""

        return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
