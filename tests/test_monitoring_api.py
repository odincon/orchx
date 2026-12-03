import json
import os
import signal
import subprocess
import sys
import threading
import urllib.request
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.monitoring.projects import ProjectContext  # noqa: E402
from orchx.monitoring.server import OrchXRequestHandler  # noqa: E402
from orchx.supervision.process_registry import ProcessRegistry, pid_is_running  # noqa: E402


def write_repo(root: Path) -> None:
    (root / "state").mkdir()
    (root / "state/tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "sample": {
                        "title": "Sample",
                        "status": "review",
                        "verify_status": "pending",
                        "attempt": 2,
                        "owner": "worker-sample",
                        "write_scope": ["README.md"],
                        "evidence": ["test evidence"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[workspace]",
                'root = "."',
                'target = "."',
                "[monitor]",
                "control_enabled = true",
                'auth_required = "never"',
            ]
        ),
        encoding="utf-8",
    )


@contextmanager
def monitor_server(root: Path):
    context = ProjectContext(project_id="demo", label="Demo", root=root)
    OrchXRequestHandler.projects = {"demo": context}
    OrchXRequestHandler.default_project_id = "demo"
    OrchXRequestHandler.repository = context.repository
    OrchXRequestHandler.planner = context.planner
    OrchXRequestHandler.dispatcher = context.dispatcher
    OrchXRequestHandler.supervisor = context.supervisor
    OrchXRequestHandler.refresh_seconds = 60
    OrchXRequestHandler.bind_host = "127.0.0.1"
    OrchXRequestHandler.monitor_token = ""
    OrchXRequestHandler.auth_required = "never"
    OrchXRequestHandler.control_enabled = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), OrchXRequestHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield context, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read())


def post_json(url: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return response.status, json.loads(response.read())


def test_monitor_contract_scope_integrity_and_project_sse_revision(tmp_path: Path) -> None:
    write_repo(tmp_path)
    with monitor_server(tmp_path) as (_context, base):
        overview = get_json(f"{base}/api/overview?project=demo")
        tasks = get_json(f"{base}/api/tasks?project=demo")
        events = get_json(f"{base}/api/events?project=demo")
        with urllib.request.urlopen(f"{base}/api/stream?project=demo", timeout=5) as response:
            event_line = response.readline().decode().strip()
            data_line = response.readline().decode().strip()

    assert overview["scope"] == "project"
    assert overview["ledger_integrity"]["status"] == "ok"
    assert tasks["scope"] == "current"
    assert events["scope"] == "current"
    assert event_line == "event: snapshot"
    streamed = json.loads(data_line.removeprefix("data: "))
    assert streamed["state_revision"] == overview["state_revision"]


def test_typed_decision_derives_actor_and_persists_current_attempt_receipt(
    tmp_path: Path,
) -> None:
    write_repo(tmp_path)
    with monitor_server(tmp_path) as (context, base):
        status, result = post_json(
            f"{base}/api/tasks/sample/decisions?project=demo",
            {"decision": "reject", "reason": "insufficient proof", "actor": "spoofed-worker"},
        )

    assert status == 200
    assert result["task"]["status"] == "rejected"
    assert result["approval_receipt"]["actor"] == "lan-ui"
    receipt = json.loads(
        (context.repository.state_dir / "runs/sample/2/approval_receipt.json").read_text(
            encoding="utf-8"
        )
    )
    assert receipt["decision"] == "reject"
    assert receipt["attempt"] == 2
    assert receipt["actor"] == "lan-ui"


def test_run_process_api_stops_only_registered_process_group(tmp_path: Path) -> None:
    write_repo(tmp_path)
    worker = subprocess.Popen(["sleep", "60"], start_new_session=True)
    sentinel = subprocess.Popen(["sleep", "60"], start_new_session=True)
    registry = ProcessRegistry(tmp_path / "state", "run-a")
    registry.register(
        task_id="sample",
        attempt=2,
        role="worker",
        pid=worker.pid,
        pgid=os.getpgid(worker.pid),
        sid=os.getsid(worker.pid),
    )
    try:
        with monitor_server(tmp_path) as (_context, base):
            before = get_json(f"{base}/api/runs/run-a/processes?project=demo")
            status, result = post_json(
                f"{base}/api/runs/run-a/stop?project=demo",
                {"reason": "test stop", "grace_seconds": 0.2},
            )
        worker.wait(timeout=3)
        assert status == 200
        assert before["active_processes"][0]["pid"] == worker.pid
        assert result["stop_receipt"]["survivors"] == []
        assert not pid_is_running(worker.pid)
        assert pid_is_running(sentinel.pid)
    finally:
        for process in (worker, sentinel):
            if pid_is_running(process.pid):
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass


def test_seeded_secret_is_redacted_from_api_sse_and_decision_receipt(
    tmp_path: Path,
) -> None:
    secret = "DELETE-ME-SENSITIVE-7429"
    write_repo(tmp_path)
    config_path = tmp_path / "config.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + '\n[trace]\nredact_patterns = ["DELETE-ME-SENSITIVE-[0-9]+"]\n',
        encoding="utf-8",
    )
    tasks_path = tmp_path / "state/tasks.json"
    tasks = json.loads(tasks_path.read_text(encoding="utf-8"))
    tasks["tasks"]["sample"]["evidence"] = [f"provider output {secret}"]
    tasks_path.write_text(json.dumps(tasks), encoding="utf-8")

    with monitor_server(tmp_path) as (context, base):
        overview = json.dumps(
            get_json(f"{base}/api/overview?project=demo"),
            ensure_ascii=False,
        )
        with urllib.request.urlopen(f"{base}/api/stream?project=demo", timeout=5) as response:
            response.readline()
            stream_payload = response.readline().decode()
        _, result = post_json(
            f"{base}/api/tasks/sample/decisions?project=demo",
            {"decision": "reject", "reason": secret},
        )

    receipt_text = (
        context.repository.state_dir / "runs/sample/2/approval_receipt.json"
    ).read_text(encoding="utf-8")
    assert secret not in overview
    assert secret not in stream_payload
    assert secret not in json.dumps(result, ensure_ascii=False)
    assert secret not in receipt_text
    assert "<sensitive>" in receipt_text
