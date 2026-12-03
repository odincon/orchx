"""Small prompt renderer with provenance metadata."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Mapping

from orchx.prompts.registry import PromptSpec, get_prompt_spec, prompt_id_for_role
from orchx.shared.common import config_get, load_config, resolve_path, resolve_workspace_path


@dataclass(frozen=True)
class RenderedPrompt:
    prompt_id: str
    version: str
    template_hash: str
    rendered_hash: str
    text: str

    def metadata(self) -> dict[str, Any]:
        return {
            "prompt_id": self.prompt_id,
            "version": self.version,
            "template_hash": self.template_hash,
            "rendered_hash": self.rendered_hash,
        }


def render_prompt(prompt_id: str, values: Mapping[str, object] | None = None) -> RenderedPrompt:
    spec = get_prompt_spec(prompt_id)
    template = read_template(spec)
    text = template
    for key, value in (values or {}).items():
        text = text.replace("{{" + str(key) + "}}", str(value))
    return RenderedPrompt(
        prompt_id=spec.prompt_id,
        version=spec.version,
        template_hash=sha256_text(template),
        rendered_hash=sha256_text(text),
        text=text,
    )


def read_template(spec: PromptSpec) -> str:
    return spec.path.read_text(encoding="utf-8")


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def prompt_template_metadata(prompt_id: str) -> dict[str, Any]:
    spec = get_prompt_spec(prompt_id)
    template = read_template(spec)
    return {
        "prompt_id": spec.prompt_id,
        "version": spec.version,
        "template_path": str(spec.path),
        "template_hash": sha256_text(template),
    }


def prompt_packet_evidence(prompt_id: str, packet: Mapping[str, Any] | None = None) -> dict[str, Any]:
    metadata = prompt_template_metadata(prompt_id)
    stable_packet = stable_packet_hash(packet or {})
    return {
        "version": "orchx.prompt_packet_evidence.v1",
        "template_id": metadata["prompt_id"],
        "template_version": metadata["version"],
        "template_hash": metadata["template_hash"][:16],
        "rendered_packet_hash": stable_packet,
        "hard_gate": False,
        "policy": "prompt and packet provenance is evidence only; approval gates read structured findings and task/result fields.",
        "provenance": "orchx.prompt_registry",
    }


def stable_packet_hash(packet: Mapping[str, Any]) -> str:
    return sha256_text(json.dumps(packet, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def render_worker_launcher_prompt(root: Path, sprint: str, task_id: str, *, role: str = "executor") -> RenderedPrompt:
    config = load_config(root)
    prompt_id = "orchx.worker.executor.launcher" if str(role or "executor") == "executor" else prompt_id_for_role(role)
    rendered = render_prompt(prompt_id, worker_launcher_values(root, config, sprint=sprint, task_id=task_id, role=role))
    persist_prompt_metadata_from_env(root, rendered, {"role": role, "task_id": task_id, "sprint": sprint})
    return rendered


def worker_launcher_values(root: Path, config: dict[str, Any], *, sprint: str, task_id: str, role: str) -> dict[str, str]:
    workspace_root = resolve_path(root, config_get(config, "workspace.root", "."))
    target_dir = resolve_workspace_path(root, config, "workspace.target")
    runtime_root = str(config_get(config, "workspace.runtime_root", "runtime") or "runtime")
    return {
        "MODULE": task_id,
        "SPRINT": sprint,
        "WORKSPACE_NAME": str(config_get(config, "workspace.name", "standalone") or "standalone"),
        "PROFILE_ID": str(config_get(config, "profile.id", "default") or "default"),
        "PROFILE_NAME": str(config_get(config, "profile.name", "default") or "default"),
        "ORCHX_ROOT": str(root),
        "RUNTIME_ROOT": runtime_root,
        "WORKSPACE_ROOT": str(workspace_root),
        "TARGET_DIR": str(target_dir),
        "CONTRACTS_DIR": str(resolve_workspace_setting(root, config, "workspace.contracts", target_dir / "contracts")),
        "REFERENCE_DIR": str(resolve_workspace_setting(root, config, "workspace.reference", "")),
        "TARGET_MODULE_DIR": str(target_dir / runtime_root / task_id),
        "MISSION_CONTENT": bounded_mission_text(root, config, sprint=sprint, task_id=task_id, role=role),
        "PROFILE_CONTEXT": profile_context_text(root, config),
        "SHADOW_CONTEXT": bounded_worker_context_text(root, task_id, role=role),
    }


def resolve_workspace_setting(root: Path, config: dict[str, Any], key: str, default: Any) -> Path | str:
    value = config_get(config, key, "")
    if value:
        path = Path(str(value)).expanduser()
        if path.is_absolute():
            return path
        workspace_root = resolve_path(root, config_get(config, "workspace.root", "."))
        return (workspace_root / path).resolve()
    return default


def bounded_mission_text(root: Path, config: dict[str, Any], *, sprint: str, task_id: str, role: str) -> str:
    capsule_task_packet = os.environ.get("ORCHX_CAPSULE_TASK_PACKET", "")
    if role == "executor" and capsule_task_packet:
        packet_path = Path(capsule_task_packet)
        if packet_path.exists():
            try:
                packet = json.loads(packet_path.read_text(encoding="utf-8"))
                return task_packet_text(packet)
            except (OSError, json.JSONDecodeError):
                pass
    if role == "executor":
        raise RuntimeError(
            "executor prompt render requires ORCHX_CAPSULE_TASK_PACKET; "
            "claim the task and prepare a run capsule before rendering provider-facing prompts"
        )
    mission_path = first_mission_file(root, config, sprint)
    if mission_path and mission_path.exists():
        return mission_path.read_text(encoding="utf-8").strip()
    return f"Mission file for sprint {sprint} is unavailable. Continue from the bounded task card for {task_id}."


def first_mission_file(root: Path, config: dict[str, Any], sprint: str) -> Path | None:
    missions_dir = resolve_path(root, config_get(config, "orchx.missions_dir", "missions"))
    if not missions_dir.exists():
        return None
    return next(iter(sorted(missions_dir.glob(f"sprint-{sprint}-*.md"))), None)


def task_packet_text(packet: dict[str, Any]) -> str:
    def contract_item(value: Any) -> str:
        if isinstance(value, dict):
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        return str(value)

    repair = packet.get("repair") if isinstance(packet.get("repair"), dict) else {}
    if packet.get("execution_mode") == "change_request_repair" and repair:
        lines = [
            "# ChangeRequest Repair Packet",
            "",
            f"- Task: {packet.get('task_id', '')}",
            f"- Attempt: {packet.get('attempt', '')}",
            f"- CR: {repair.get('cr_id', '')}",
            f"- Blocking reason: {repair.get('blocking_reason', '')}",
            f"- Target worktree: {repair.get('target_worktree', '')}",
            "",
            "Allowed repair paths:",
        ]
        lines.extend(f"- {item}" for item in repair.get("allowed_paths") or [])
        lines.extend(["", "Required patterns:"])
        lines.extend(f"- {contract_item(item)}" for item in repair.get("required_patterns") or [])
        lines.extend(["", "Forbidden patterns:"])
        lines.extend(f"- {contract_item(item)}" for item in repair.get("forbidden_patterns") or [])
        lines.extend(["", "Verification command ids:"])
        lines.extend(f"- {item}" for item in repair.get("verification_command_ids") or [])
        lines.extend(
            [
                "",
                "Required output:",
                "- Actual changed paths in the allowed repair paths.",
                "- Current-attempt repair gate evidence.",
                "- If patterns or command ids are missing, produce a repair plan and do not claim the CR is fixed.",
                "",
                "The full sprint mission is a control-plane artifact and is not injected into executor prompts.",
                "Use the bounded context pack below and request more context when needed.",
            ]
        )
        return "\n".join(lines)

    lines = [
        "# Bounded Task Packet",
        "",
        f"- Task: {packet.get('task_id', '')}",
        f"- Attempt: {packet.get('attempt', '')}",
        f"- Title: {packet.get('title', '')}",
        f"- Goal: {packet.get('goal', '')}",
        f"- Status: {packet.get('status', '')}",
        f"- Verify status: {packet.get('verify_status', '')}",
        "",
        "Acceptance:",
    ]
    lines.extend(f"- {item}" for item in packet.get("acceptance") or [])
    lines.extend(["", "Write scope:"])
    lines.extend(f"- {item}" for item in packet.get("write_scope") or [])
    lines.extend(["", "Read scope:"])
    lines.extend(f"- {item}" for item in packet.get("read_scope") or [])
    lines.extend(
        [
            "",
            "The full sprint mission is a control-plane artifact and is not injected into executor prompts.",
            "Use the bounded context pack below and request more context when needed.",
        ]
    )
    return "\n".join(lines)


def profile_context_text(root: Path, config: dict[str, Any]) -> str:
    profile_dir = resolve_path(root, config_get(config, "profile.dir", "profiles/default"))
    context_file = str(config_get(config, "profile.prompt_context_file", "") or "").strip()
    if not context_file:
        return ""
    path = Path(context_file).expanduser()
    if not path.is_absolute():
        path = profile_dir / path
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def bounded_worker_context_text(root: Path, task_id: str, *, role: str) -> str:
    capsule_context_pack = os.environ.get("ORCHX_CAPSULE_CONTEXT_PACK", "")
    context_json = ""
    if capsule_context_pack:
        path = Path(capsule_context_pack)
        if path.exists():
            try:
                context_json = path.read_text(encoding="utf-8")
            except OSError:
                context_json = ""
    if not context_json and role == "executor":
        try:
            completed = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "orchx.execution.context_broker",
                    "--root",
                    str(root),
                    "pack",
                    "--task-id",
                    task_id,
                    "--role",
                    role,
                    "--json",
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            if completed.returncode == 0 and completed.stdout.strip():
                context_json = completed.stdout
            else:
                raise RuntimeError((completed.stderr or completed.stdout or "context pack unavailable").strip())
        except RuntimeError as exc:
            return "\n".join(
                [
                    "Shadow context query failed.",
                    "",
                    f"- Task: {task_id}",
                    f"- Role: {role}",
                    f"- Error: {exc}",
                    "- Continue conservatively with the task card write_scope and mission acceptance criteria.",
                ]
            )
    if not context_json:
        return "Shadow index unavailable. This is advisory context only."
    return "\n".join(
        [
            "Use this bounded worker context pack to choose what to read, what to write, and what to verify.",
            "It intentionally excludes full task history, provider memory, and raw control-plane state.",
            "",
            "```json",
            context_json.strip(),
            "```",
        ]
    )


def persist_prompt_metadata_from_env(root: Path, rendered: RenderedPrompt, context: dict[str, Any]) -> None:
    metadata = {
        **rendered.metadata(),
        **context,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "provenance": "orchx.prompt_registry",
    }
    run_dir = os.environ.get("ORCHX_RUN_DIR", "")
    metadata_path = ""
    if run_dir:
        path = Path(run_dir) / "prompt_metadata.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        metadata_path = str(path)
    receipt_path = os.environ.get("ORCHX_RUN_RECEIPT", "")
    if receipt_path:
        update_receipt_prompt_metadata(Path(receipt_path), metadata, metadata_path, root=root)


def update_receipt_prompt_metadata(path: Path, metadata: dict[str, Any], metadata_path: str, *, root: Path) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    payload["prompt"] = metadata
    if metadata_path:
        try:
            payload["prompt_metadata"] = str(Path(metadata_path).resolve().relative_to(root.resolve()))
        except ValueError:
            payload["prompt_metadata"] = metadata_path
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def parse_key_values(values: list[str]) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in values:
        if "=" not in item:
            raise ValueError(f"prompt value must be KEY=VALUE: {item}")
        key, value = item.split("=", 1)
        parsed[key] = value
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render OrchX registry prompts.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    render_parser = subparsers.add_parser("render")
    render_parser.add_argument("prompt_id")
    render_parser.add_argument("--value", action="append", default=[])
    render_parser.add_argument("--metadata", action="store_true")

    launcher_parser = subparsers.add_parser("worker-launcher")
    launcher_parser.add_argument("--root", default=".")
    launcher_parser.add_argument("--sprint", required=True)
    launcher_parser.add_argument("--task-id", required=True)
    launcher_parser.add_argument("--role", default="executor")
    launcher_parser.add_argument("--metadata", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "render":
        rendered = render_prompt(args.prompt_id, parse_key_values(args.value))
    else:
        rendered = render_worker_launcher_prompt(Path(args.root).resolve(), args.sprint, args.task_id, role=args.role)
    if args.metadata:
        print(json.dumps(rendered.metadata(), ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    sys.stdout.write(rendered.text)
    if rendered.text and not rendered.text.endswith("\n"):
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
