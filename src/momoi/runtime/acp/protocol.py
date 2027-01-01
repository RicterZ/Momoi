"""Prompt construction and structured result parsing for ACP Worker tasks."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from importlib.resources import files
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape, quoteattr

_RESULT_BLOCK_RE = re.compile(r"```momoi-result\s*\n(.*?)\n```", re.DOTALL)


@dataclass(frozen=True)
class ParsedWorkerResult:
    status: str  # "succeeded" | "failed" | "blocked"
    summary: str
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    block_reason: str = ""
    structured: bool = False


def build_worker_prompt(
    task: dict[str, Any],
    *,
    workdir: Path,
    now: str,
    unavailable_mcps: list[str] | tuple[str, ...] = (),
    skills_dir: Path | None = None,
) -> str:
    instructions = files("momoi").joinpath("prompts/acp_worker.md").read_text(encoding="utf-8").strip()
    artifacts_dir = workdir / "artifacts"
    notes: list[str] = []
    if unavailable_mcps:
        notes.append(
            "注意：以下 MCP 服务当前连接失败，本次任务暂不可用："
            + "、".join(unavailable_mcps)
        )
    if skills_dir is not None and skills_dir.is_dir():
        notes.append(f"工作区已有 Skill 目录可供查阅：{skills_dir.resolve()}")
    extra = ("\n\n" + "\n".join(notes)) if notes else ""
    task_block = (
        f"<task id={quoteattr(str(task['id']))} title={quoteattr(str(task['title']))} "
        f"current_time={quoteattr(now)} "
        f"workdir={quoteattr(str(workdir.resolve()))} "
        f"artifacts_dir={quoteattr(str(artifacts_dir.resolve()))}>\n"
        f"{escape(str(task['task']))}\n</task>"
    )
    return f"{instructions}{extra}\n\n{task_block}"


def build_planner_followup_prompt(messages: list[dict[str, str]]) -> str:
    blocks = [
        f"<planner_message id={quoteattr(str(item['id']))}>\n"
        f"{escape(str(item['message']))}\n</planner_message>"
        for item in messages
    ]
    return (
        "\n\n".join(blocks)
        + "\n\n请根据派发者的补充继续完成原任务，结束后仍按 `momoi-result` JSON 块格式提交结果；"
        "如果仍然缺少必需信息或操作，可再次返回 `status: \"blocked\"`。"
    )


def parse_worker_result(text: str) -> ParsedWorkerResult:
    """Parse the final ACP assistant text into a structured Worker outcome."""
    cleaned = text.strip()
    matches = list(_RESULT_BLOCK_RE.finditer(cleaned))
    if matches:
        raw_json = matches[-1].group(1).strip()
        try:
            data = json.loads(raw_json)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            status = str(data.get("status") or "succeeded").strip().lower()
            if status not in {"succeeded", "failed", "blocked"}:
                status = "succeeded"
            summary = str(data.get("summary") or "").strip()
            block_reason = str(data.get("block_reason") or data.get("reason") or "").strip()
            artifacts = data.get("artifacts")
            artifact_list = artifacts if isinstance(artifacts, list) else []
            if status == "blocked":
                if not block_reason:
                    block_reason = summary or "Worker 需要派发者补充信息或用户操作。"
                if not summary:
                    summary = block_reason
            elif not summary:
                # Fall back to prose outside the JSON block if summary was omitted.
                prose = _RESULT_BLOCK_RE.sub("", cleaned).strip()
                summary = prose or ("任务已完成。" if status == "succeeded" else "任务未完成。")
            return ParsedWorkerResult(
                status=status,
                summary=summary[:6000],
                artifacts=artifact_list,
                block_reason=block_reason[:1000],
                structured=True,
            )

    if not cleaned:
        return ParsedWorkerResult(status="failed", summary="Worker 未返回任何结果就结束了。", structured=False)
    return ParsedWorkerResult(status="succeeded", summary=cleaned[:6000], structured=False)
