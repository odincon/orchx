import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.knowledge import build_knowledge_index, default_index_path, search_knowledge, write_knowledge_index  # noqa: E402


def write_config(root: Path) -> dict:
    (root / "config.toml").write_text(
        "\n".join(
            [
                "[orchx]",
                'state_dir = "state"',
                "[knowledge]",
                'sources = ["README.md", "profiles/*/missions/*.md"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    return {"orchx": {"state_dir": "state"}, "knowledge": {"sources": ["README.md", "profiles/*/missions/*.md"]}}


def test_knowledge_index_searches_missions_and_tasks(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    (tmp_path / "README.md").write_text("# OrchX\n\nSupervisor runtime.\n", encoding="utf-8")
    mission_dir = tmp_path / "profiles/orchx-current/missions"
    mission_dir.mkdir(parents=True)
    (mission_dir / "sprint-1-agent-runtime.md").write_text(
        "# Agent Runtime\n\nAdd intervention mailbox and persistent lane agents.\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "tasks.json").write_text(
        json.dumps(
            {
                "tasks": {
                    "agent-runtime": {
                        "title": "Agent runtime",
                        "goal": "Create persistent lane agents with heartbeat lease.",
                        "write_scope": ["src/orchx/state.py"],
                        "affected_tests": ["pytest tests/test_state_repository.py"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    index = build_knowledge_index(tmp_path, config)
    result = search_knowledge(index, "persistent lane agents heartbeat", limit=3)

    assert index["document_count"] == 3
    assert result["matches"]
    assert result["matches"][0]["path"] in {
        "profiles/orchx-current/missions/sprint-1-agent-runtime.md",
        "state/tasks.json#agent-runtime",
    }


def test_knowledge_index_default_path_is_state_scoped(tmp_path: Path) -> None:
    config = write_config(tmp_path)
    index = build_knowledge_index(tmp_path, config)
    path = default_index_path(tmp_path, config)

    write_knowledge_index(index, path)

    assert path == tmp_path / "state/knowledge/index.json"
    assert path.exists()
