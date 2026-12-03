"""Codex-backed planning assistant for OrchX brief drafting."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


PLANNER_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "brief_update": {
            "type": "object",
            "properties": {
                "project_name": {"type": "string"},
                "project_path": {"type": "string"},
                "objective": {"type": "string"},
                "requirements": {"type": "string"},
                "constraints": {"type": "string"},
                "execution_mode": {
                    "type": "string",
                    "enum": ["careful", "balanced", "aggressive"],
                },
            },
            "required": [
                "project_name",
                "project_path",
                "objective",
                "requirements",
                "constraints",
                "execution_mode",
            ],
            "additionalProperties": False,
        },
        "task_outline": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "goal": {"type": "string"},
                    "owner": {"type": "string"},
                    "priority": {"type": "string"},
                },
                "required": ["title", "goal", "owner", "priority"],
                "additionalProperties": False,
            },
        },
        "open_questions": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["reply", "brief_update", "task_outline", "open_questions"],
    "additionalProperties": False,
}


class PlanningAssistant:
    """Turn fuzzy user requests into a draft brief and task outline via Codex CLI."""

    def __init__(self, root_dir: Path, config: dict[str, Any]) -> None:
        self.root_dir = root_dir
        self.config = config

    def plan(
        self,
        message: str,
        history: list[dict[str, Any]],
        brief: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        """Generate a structured brief suggestion."""

        if not shutil.which("codex"):
            raise RuntimeError("未检测到 codex CLI，无法启用需求整理助手。")

        prompt = self.build_prompt(message, history, brief, snapshot)
        timeout = self.timeout_seconds()
        model = str(self.config.get("codex", {}).get("model", "")).strip()

        with tempfile.TemporaryDirectory(prefix="orchx-planner-") as temp_dir:
            temp_path = Path(temp_dir)
            schema_path = temp_path / "schema.json"
            output_path = temp_path / "output.json"
            schema_path.write_text(json.dumps(PLANNER_SCHEMA, ensure_ascii=False, indent=2), encoding="utf-8")

            command = [
                "codex",
                "exec",
                "--skip-git-repo-check",
                "--sandbox",
                "read-only",
                "--cd",
                str(self.root_dir),
                "--ephemeral",
                "--output-schema",
                str(schema_path),
                "--color",
                "never",
                "-o",
                str(output_path),
            ]
            if model:
                command.extend(["-m", model])
            command.append("-")

            try:
                completed = subprocess.run(
                    command,
                    input=prompt,
                    capture_output=True,
                    text=True,
                    cwd=self.root_dir,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError(f"需求整理超时，超过 {timeout} 秒。") from exc

            if completed.returncode != 0:
                stderr = (completed.stderr or "").strip()
                stdout = (completed.stdout or "").strip()
                detail = stderr or stdout or f"codex exec exited with {completed.returncode}"
                raise RuntimeError(f"需求整理失败：{detail}")

            if not output_path.exists():
                raise RuntimeError("需求整理失败：Codex 没有返回结构化结果。")

            try:
                payload = json.loads(output_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise RuntimeError("需求整理失败：返回内容不是有效 JSON。") from exc

        return self.normalize_result(payload, brief, snapshot)

    def timeout_seconds(self) -> int:
        """Resolve the assistant timeout from config or use a safe default."""

        raw = self.config.get("assistant", {}).get("timeout_seconds", 120)
        try:
            return max(15, int(raw))
        except (TypeError, ValueError):
            return 120

    def build_prompt(
        self,
        message: str,
        history: list[dict[str, Any]],
        brief: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> str:
        """Build the planning prompt passed into Codex."""

        compact_history = []
        for item in history[-6:]:
            role = str(item.get("role", "user")).strip() or "user"
            content = str(item.get("content", "")).strip()
            if content:
                compact_history.append({"role": role, "content": content})

        context = {
            "project": snapshot.get("project", {}),
            "manager_settings": snapshot.get("manager", {}).get("settings", []),
            "current_brief": brief,
            "recent_chat": compact_history,
        }

        return f"""你是 OrchX 的需求整理助手。

你的任务不是直接写代码，而是把用户的模糊想法整理成可执行的 OrchX brief 和初步任务规划。

规则：
1. 全部使用中文。
2. 优先保留当前 brief 中已经明确给出的项目名、项目路径和硬约束，除非用户明确要求改掉。
3. 不要编造不存在的绝对路径。如果上下文里已经有明确路径，可以复用；否则留空字符串。
4. `requirements` 和 `constraints` 必须整理成多行短句，使用换行分隔，不要写成长段落。
5. `task_outline` 给 2-5 个初步任务，owner 用 manager / architect / executor / verifier 这类角色即可，priority 用 P0/P1/P2。
6. 如果用户信息仍然不够完整，可以在 `open_questions` 给出 0-3 个追问，但仍然要尽量产出可用草案。
7. 输出必须满足给定 JSON schema，不要输出 schema 之外的字段。

当前上下文：
{json.dumps(context, ensure_ascii=False, indent=2)}

用户本轮输入：
{message.strip()}
"""

    def normalize_result(
        self,
        payload: dict[str, Any],
        brief: dict[str, Any],
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        """Normalize and backfill missing assistant output fields."""

        project = snapshot.get("project", {})
        brief_update = payload.get("brief_update") if isinstance(payload.get("brief_update"), dict) else {}

        normalized_brief = {
            "project_name": choose_text(
                brief_update.get("project_name"),
                brief.get("project_name"),
                project.get("workspace_name"),
            ),
            "project_path": choose_text(
                brief_update.get("project_path"),
                brief.get("project_path"),
                project.get("workspace_target"),
            ),
            "objective": choose_text(brief_update.get("objective"), brief.get("objective")),
            "requirements": choose_text(brief_update.get("requirements"), brief.get("requirements")),
            "constraints": choose_text(brief_update.get("constraints"), brief.get("constraints")),
            "execution_mode": normalize_execution_mode(
                choose_text(brief_update.get("execution_mode"), brief.get("execution_mode"), "balanced")
            ),
        }

        task_outline = payload.get("task_outline")
        if not isinstance(task_outline, list):
            task_outline = []

        open_questions = payload.get("open_questions")
        if not isinstance(open_questions, list):
            open_questions = []

        return {
            "reply": choose_text(payload.get("reply"), "我已经先帮你整理出一版 brief 草案。"),
            "brief_update": normalized_brief,
            "task_outline": [
                {
                    "title": choose_text(item.get("title"), "未命名任务"),
                    "goal": choose_text(item.get("goal"), ""),
                    "owner": choose_text(item.get("owner"), "architect"),
                    "priority": normalize_priority(choose_text(item.get("priority"), "P1")),
                }
                for item in task_outline
                if isinstance(item, dict)
            ],
            "open_questions": [str(item).strip() for item in open_questions if str(item).strip()],
        }


def choose_text(*values: Any) -> str:
    """Return the first non-empty string candidate."""

    for value in values:
        text = str(value or "").strip()
        if text:
            return text
    return ""


def normalize_execution_mode(value: str) -> str:
    """Clamp the execution mode into the supported vocabulary."""

    if value in {"careful", "balanced", "aggressive"}:
        return value
    return "balanced"


def normalize_priority(value: str) -> str:
    """Clamp priority into a small UI-friendly vocabulary."""

    normalized = value.upper()
    if normalized in {"P0", "P1", "P2"}:
        return normalized
    return "P1"
