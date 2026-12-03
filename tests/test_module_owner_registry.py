import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from orchx.planning.module_owner_registry import (  # noqa: E402
    load_module_registry,
    owner_registry_report,
    owners_for_path,
    unique_owner_for_path,
)


def tracked_control_plane_paths() -> list[Path]:
    roots = [
        ROOT / "src" / "orchx",
        ROOT / "scripts",
        ROOT / "templates",
        ROOT / "tests",
        ROOT / "agents",
    ]
    paths: list[Path] = []
    for base in roots:
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                paths.append(path.relative_to(ROOT))
    paths.extend(Path(item) for item in ["config.toml", "pyproject.toml", "README.md", "AGENTS.md"])
    return paths


def test_module_registry_resolves_all_control_plane_paths_once() -> None:
    report = owner_registry_report(ROOT, tracked_control_plane_paths())

    assert report["status"] == "ok"
    assert report["missing"] == []
    assert report["ambiguous"] == []


def test_module_registry_treats_path_inference_as_advisory_not_authority() -> None:
    owners = load_module_registry(ROOT)

    owner = unique_owner_for_path("src/orchx/planning/lane_plan.py", owners)

    assert owner.module_id == "planning"
    assert owner.owner_domain == "planning"
    assert owners_for_path("unknown/path.py", owners) == []
