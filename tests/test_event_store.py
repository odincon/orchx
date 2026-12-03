from __future__ import annotations

import json
import shutil
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from orchx.domains.state.events import EventStore, ZERO_HASH, event_chain_hash


def _append_batch(state_dir: str, start: int, count: int) -> None:
    root = Path(state_dir)
    store = EventStore(
        state_dir=root,
        events_path=root / "events.jsonl",
        max_event_lines=1000,
    )
    for offset in range(count):
        value = start + offset
        store.append(kind="test", source="concurrency", message=f"event-{value}", task_id=f"task-{value}")


def test_event_store_serializes_sequence_and_hash_chain_across_processes(tmp_path: Path) -> None:
    workers = 20
    per_worker = 10
    with ProcessPoolExecutor(max_workers=workers) as pool:
        futures = [
            pool.submit(_append_batch, str(tmp_path), worker * per_worker, per_worker)
            for worker in range(workers)
        ]
        for future in futures:
            future.result(timeout=30)

    events = [
        json.loads(line)
        for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(events) == workers * per_worker
    assert [event["seq"] for event in events] == list(range(1, workers * per_worker + 1))
    assert len({event["event_id"] for event in events}) == workers * per_worker

    previous = ZERO_HASH
    for event in events:
        assert event["prev_hash"] == previous
        assert event["chain_hash"] == event_chain_hash(previous, event["content_hash"])
        previous = event["chain_hash"]


def test_redacted_longrun_failure_fixture_reports_corrupt_ledger(tmp_path: Path) -> None:
    fixture = (
        Path(__file__).parent
        / "fixtures"
        / "runtime-trust"
        / "ledger_failure_redacted.jsonl"
    )
    shutil.copy2(fixture, tmp_path / "events.jsonl")
    store = EventStore(
        state_dir=tmp_path,
        events_path=tmp_path / "events.jsonl",
        max_event_lines=20,
    )

    result = store.integrity()

    assert result["status"] == "corrupt"
    assert result["reason"] in {"content_hash_mismatch", "invalid_json"}
