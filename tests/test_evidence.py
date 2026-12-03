from pathlib import Path

from orchx.execution.evidence import evidence_from_log_file, extract_log_verification_evidence


def test_extract_log_verification_ignores_prompt_context_after_tokens_used_marker() -> None:
    log_text = "\n".join(
        [
            "OpenAI Codex v0.125.0",
            "user",
            "Injected previous task context:",
            '- "Log verification: pytest -q old_tests.py -> 9 passed"',
            '- "git diff --check -- stale/file.ts passed"',
            "tokens used",
            "123",
            "已完成。",
            "- `pytest -q tests/unit/test_current.py`: 3 passed",
            "- `npm run build`: exit 0, built successfully",
        ]
    )

    evidence = extract_log_verification_evidence(log_text)

    assert any("pytest -q tests/unit/test_current.py" in item for item in evidence)
    assert any("npm run build" in item for item in evidence)
    assert not any("old_tests.py" in item for item in evidence)
    assert not any("stale/file.ts" in item for item in evidence)


def test_evidence_from_log_file_reads_only_final_worker_answer_when_available(tmp_path: Path) -> None:
    log_path = tmp_path / "worker.log"
    log_path.write_text(
        "\n".join(
            [
                "user",
                "- `npx tsc --noEmit --pretty false`: exit 0 from dependency",
                "tokens used",
                "456",
                "- `npx tsc --noEmit --pretty false`: exit 0",
            ]
        ),
        encoding="utf-8",
    )

    evidence = evidence_from_log_file(log_path)

    assert evidence == ["Log verification: npx tsc --noEmit --pretty false: exit 0"]
