"""Real Chrome acceptance for runtime-trust monitor decisions and run stop.

This is intentionally outside the default pytest collection.  It requires a
local Google Chrome and aiohttp, starts only temporary fixture processes, and
writes screenshots plus a machine-readable click/input transcript.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.supervision.process_registry import ProcessRegistry, pid_is_running  # noqa: E402


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def write_fixture(root: Path, web_dist: Path, worker_pid: int) -> None:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                f'web_dir = "{web_dist}"',
                "[profile]",
                'id = "runtime-trust-browser"',
                'name = "Runtime Trust Browser"',
                "[workspace]",
                'root = "."',
                'target = "."',
                "[monitor]",
                "control_enabled = true",
                'auth_required = "never"',
                "[logging]",
                'dir = "state/logs"',
            ]
        ),
        encoding="utf-8",
    )
    state = root / "state"
    (state / "autopilot").mkdir(parents=True)
    (state / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "audit-hold": {
                        "title": "Audit-only hold: explicit Supervisor decision required",
                        "status": "review",
                        "verify_status": "pending",
                        "owner": "worker-audit-hold",
                        "evidence": ["fixture: current review evidence"],
                        "write_scope": ["README.md"],
                    },
                    "input-check": {
                        "title": "Typed change request input fixture",
                        "status": "review",
                        "verify_status": "pending",
                        "owner": "worker-input-check",
                        "evidence": ["fixture: current review evidence"],
                        "write_scope": ["docs/input.md"],
                    },
                }
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (state / "autopilot/latest.json").write_text(
        json.dumps(
            {
                "run_id": "browser-run",
                "status": "running",
                "pid": worker_pid,
                "task_ids": ["audit-hold", "input-check"],
                "started_at": "2026-07-23T10:00:00+00:00",
                "updated_at": "2026-07-23T10:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )


def fetch_json(url: str) -> dict[str, Any]:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read())


def wait_http(url: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            fetch_json(url)
            return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError(f"monitor did not become ready: {url}")


async def chrome_acceptance(
    *,
    browser_port: int,
    monitor_url: str,
    output_dir: Path,
    fixture_root: Path,
    worker_pid: int,
) -> list[dict[str, Any]]:
    transcript: list[dict[str, Any]] = []
    async with aiohttp.ClientSession() as session:
        deadline = time.monotonic() + 10
        tab: dict[str, Any] | None = None
        while time.monotonic() < deadline:
            try:
                async with session.get(f"http://127.0.0.1:{browser_port}/json") as response:
                    tabs = await response.json()
                tab = next((item for item in tabs if item.get("type") == "page"), None)
                if tab:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.1)
        if not tab:
            raise RuntimeError("Chrome DevTools endpoint did not become ready")

        async with session.ws_connect(tab["webSocketDebuggerUrl"], max_msg_size=16_000_000) as ws:
            request_id = 0

            async def command(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                nonlocal request_id
                request_id += 1
                current = request_id
                await ws.send_json({"id": current, "method": method, "params": params or {}})
                while True:
                    message = await ws.receive()
                    payload = json.loads(message.data)
                    if payload.get("id") == current:
                        if payload.get("error"):
                            raise RuntimeError(str(payload["error"]))
                        return payload.get("result") or {}

            async def evaluate(expression: str) -> Any:
                result = await command(
                    "Runtime.evaluate",
                    {
                        "expression": expression,
                        "awaitPromise": True,
                        "returnByValue": True,
                    },
                )
                return (result.get("result") or {}).get("value")

            async def screenshot(name: str) -> None:
                result = await command(
                    "Page.captureScreenshot",
                    {"format": "png", "captureBeyondViewport": False},
                )
                (output_dir / name).write_bytes(base64.b64decode(result["data"]))

            async def wait_for_text(text: str, timeout: float = 10.0) -> None:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    found = await evaluate(
                        f"document.body && document.body.innerText.includes({json.dumps(text)})"
                    )
                    if found:
                        return
                    await asyncio.sleep(0.2)
                raise RuntimeError(f"text not found in browser: {text}")

            async def click_button(text: str, timeout: float = 8.0) -> None:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    clicked = await evaluate(
                        "(() => {"
                        f"const b=[...document.querySelectorAll('button')].find(x=>x.innerText.trim()==={json.dumps(text)}&&!x.disabled);"
                        "if(!b)return false;b.click();return true"
                        "})()"
                    )
                    if clicked:
                        return
                    await asyncio.sleep(0.2)
                raise RuntimeError(f"enabled button not found: {text}")

            await command("Page.enable")
            await command("Runtime.enable")
            await command("Page.navigate", {"url": monitor_url})
            await wait_for_text("Audit-only hold")
            await screenshot("01-audit-only-hold.png")
            transcript.append(
                {
                    "action": "observe",
                    "target": "audit-hold",
                    "expected": "review/pending and explicit approval button",
                    "observed": fetch_json(f"{monitor_url}api/overview")["tasks"][0]["status"],
                }
            )

            await click_button("批准")
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                task = next(
                    item
                    for item in fetch_json(f"{monitor_url}api/overview")["tasks"]
                    if item["id"] == "audit-hold"
                )
                if task["status"] == "verified":
                    break
                await asyncio.sleep(0.2)
            else:
                raise RuntimeError("typed approval did not reach verified")
            transcript.append(
                {
                    "action": "click",
                    "target": "button:批准",
                    "endpoint": "/api/tasks/audit-hold/decisions",
                    "observed_status": "verified",
                }
            )

            await evaluate("window.prompt=()=> 'browser typed change request'")
            await click_button("要求修改")
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                raw = json.loads((fixture_root / "state/tasks.json").read_text(encoding="utf-8"))
                changed = raw["tasks"]["input-check"]
                if changed["status"] == "ready":
                    break
                await asyncio.sleep(0.2)
            else:
                raise RuntimeError("typed change request input was not persisted")
            transcript.append(
                {
                    "action": "input+click",
                    "target": "button:要求修改",
                    "input": "browser typed change request",
                    "endpoint": "/api/tasks/input-check/decisions",
                    "observed_status": "ready",
                }
            )

            await click_button("停止当前 Run")
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and pid_is_running(worker_pid):
                await asyncio.sleep(0.1)
            if pid_is_running(worker_pid):
                raise RuntimeError("run-scoped stop left the registered worker alive")
            transcript.append(
                {
                    "action": "click",
                    "target": "button:停止当前 Run",
                    "endpoint": "/api/runs/browser-run/stop",
                    "observed_survivors": [],
                }
            )
            await asyncio.sleep(1)
            await screenshot("02-decisions-and-run-stop.png")
    return transcript


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    output_dir = Path(args.output).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    web_dist = ROOT / "web" / "dist"
    if not (web_dist / "index.html").is_file():
        raise SystemExit("web/dist is missing; run npm run build first")

    with tempfile.TemporaryDirectory(prefix="orchx-browser-runtime-trust-") as temp:
        fixture_root = Path(temp)
        worker = subprocess.Popen(["sleep", "60"], start_new_session=True)
        write_fixture(fixture_root, web_dist, worker.pid)
        ProcessRegistry(fixture_root / "state", "browser-run").register(
            task_id="audit-hold",
            attempt=1,
            role="worker",
            pid=worker.pid,
            pgid=os.getpgid(worker.pid),
            sid=os.getsid(worker.pid),
        )
        monitor_port = free_port()
        browser_port = free_port()
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src")
        monitor = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "orchx.monitoring.server",
                "--root",
                str(fixture_root),
                "--host",
                "127.0.0.1",
                "--port",
                str(monitor_port),
                "--refresh-seconds",
                "1",
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
        chrome = subprocess.Popen(
            [
                "/usr/bin/google-chrome",
                "--headless=new",
                "--no-sandbox",
                "--disable-gpu",
                "--window-size=1600,1200",
                f"--remote-debugging-port={browser_port}",
                f"--user-data-dir={fixture_root / 'chrome'}",
                f"http://127.0.0.1:{monitor_port}/",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            base = f"http://127.0.0.1:{monitor_port}/"
            try:
                wait_http(f"{base}health")
            except RuntimeError as exc:
                monitor_output = ""
                if monitor.poll() is not None:
                    monitor_output = monitor.stdout.read() if monitor.stdout else ""
                raise RuntimeError(f"{exc}\n{monitor_output}") from exc
            transcript = asyncio.run(
                chrome_acceptance(
                    browser_port=browser_port,
                    monitor_url=base,
                    output_dir=output_dir,
                    fixture_root=fixture_root,
                    worker_pid=worker.pid,
                )
            )
            (output_dir / "browser-click-input-transcript.json").write_text(
                json.dumps(
                    {
                        "status": "passed",
                        "browser": "google-chrome headless",
                        "actions": transcript,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        finally:
            for process in (chrome, monitor, worker):
                if process.poll() is None:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except OSError:
                        pass
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
