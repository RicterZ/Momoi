"""Episode-driven automatic long-term memory maintenance workflow."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from ...memory.retrieval.bm25 import bm25_scores
from ...memory.retrieval.models import MemoryRecallQuery
from ...memory.text import estimate_tokens
from ...models import IncomingMessage, ToolCall, TurnDraft
from ...observability.events import log_event
from ...tools.validation import validate_tool_arguments
from ..agent import AgentWorkflow
from ..turn_support import PROMPT_ROOT, live_prompt

logger = logging.getLogger("momoi.runtime.turns")

PROMPT_PATH = PROMPT_ROOT.joinpath("episode_memory_maintenance.md")
PROMPT = PROMPT_PATH.read_text(encoding="utf-8").strip()

_RELATED_MEMORY_LIMIT = 12
_RELATED_MEMORY_TOKEN_BUDGET = 2400
_RELATED_MEMORY_BM25_FLOOR = 1.0
_MAX_OPERATIONS = 12
_MAX_REINFORCED = 20

EPISODE_MEMORY_MAINTENANCE_FINISH_SPEC: dict[str, Any] = {
    "name": "episode_memory_maintenance_finish",
    "description": (
        "提交本批话题的长期记忆维护结果并结束本轮：包括待审核的记忆操作列表（无变化时为空数组）"
        "以及在本批话题中命中确认因而跳过改写的关联 recall 记忆列表。"
    ),
    "input_schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "summary": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "用一句话简述本批维护结论（例如“纯闲聊无长期记忆变化”或“更新常驻城市并确认命中2条旧记忆”）。",
            },
            "operations": {
                "type": "array",
                "maxItems": _MAX_OPERATIONS,
                "description": "需要提交给记忆审核队列的新增/更新/终结请求；无变化时返回空数组 []。",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "type": {
                            "type": "string",
                            "enum": ["add", "replace", "forget"],
                        },
                        "target_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "replace 和 forget 必填：被替换或终结的已有记忆 ID；add 禁止填写。",
                        },
                        "content": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 1000,
                            "description": "简明一句话陈述待新增/更新的事实结论，或 forget 时的终结说明。",
                        },
                        "event_id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                            "description": "引文所属的用户原始消息 event_id，必须来自本批 <episodes> 中的 user 消息。",
                        },
                        "evidence": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 500,
                            "description": "从对应 event_id 用户原始消息中逐字复制的连续子串，禁止引用摘要或助手发言。",
                        },
                    },
                    "required": ["type", "content", "event_id", "evidence"],
                },
            },
            "reinforced_memories": {
                "type": "array",
                "maxItems": _MAX_REINFORCED,
                "description": (
                    "在 <related_memories> 中已检索到、与本批某话题确实相关且结论依然成立因此跳过不改写的 recall 记忆；"
                    "不可包含已在 operations 中 replace/forget 的记忆，也不可包含 always 记忆。"
                ),
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "memory_id": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "<related_memories> 中被确认命中的 recall 记忆 ID。",
                        },
                        "episode_id": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                            "description": "印证该记忆的话题 episode_id（必须来自本批 <episodes>）。",
                        },
                        "reason": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": 200,
                            "description": "简短说明该记忆如何在该话题中仍成立/被复用。",
                        },
                    },
                    "required": ["memory_id", "episode_id", "reason"],
                },
            },
        },
        "required": ["summary", "operations", "reinforced_memories"],
    },
}


def parse_episode_memory_maintenance_finish(
    arguments: dict[str, Any],
    *,
    events_by_id: dict[str, IncomingMessage],
    related_ids: set[int],
    always_ids: set[int],
    episode_ids: set[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    value, error = validate_tool_arguments(
        "episode_memory_maintenance_finish",
        arguments,
        EPISODE_MEMORY_MAINTENANCE_FINISH_SPEC["input_schema"],
    )
    if error:
        return None, error
    summary = str(value["summary"]).strip()
    if not summary:
        return None, {"ok": False, "error": "empty_summary", "message": "summary 不能为空。"}

    valid_targets = related_ids | always_ids
    targeted_ids: set[int] = set()
    operations: list[dict[str, Any]] = []
    for index, raw in enumerate(value["operations"]):
        op_type = str(raw["type"])
        content = str(raw["content"]).strip()
        event_id = str(raw["event_id"]).strip()
        evidence = str(raw["evidence"]).strip()
        target_id = raw.get("target_id")
        if not content or not evidence:
            return None, {
                "ok": False,
                "error": "invalid_operation_text",
                "message": f"operations[{index}] 的 content 和 evidence 不能为空。",
            }
        if op_type == "add":
            if target_id is not None:
                return None, {
                    "ok": False,
                    "error": "unexpected_target_id",
                    "message": f"operations[{index}] 为 add 时不得填写 target_id。",
                }
        else:
            if type(target_id) is not int or target_id not in valid_targets:
                return None, {
                    "ok": False,
                    "error": "invalid_target_id",
                    "message": f"operations[{index}] 的 target_id 必须是本次提供的已有记忆 ID。",
                }
            targeted_ids.add(target_id)
        event = events_by_id.get(event_id)
        if event is None:
            return None, {
                "ok": False,
                "error": "unknown_event_id",
                "message": f"operations[{index}] 的 event_id ({event_id}) 不在本批认证用户消息中。",
            }
        if evidence not in event.text:
            return None, {
                "ok": False,
                "error": "evidence_not_verbatim",
                "message": (
                    f"operations[{index}] 的 evidence 必须是 event_id={event_id} 用户原始消息中的精确连续子串，"
                    "不能改写或引用话题摘要。"
                ),
            }
        op: dict[str, Any] = {
            "id": f"ep-op-{index + 1}",
            "type": op_type,
            "scope": "",
            "content": content,
            "event_id": event_id,
            "evidence": evidence,
        }
        if target_id is not None:
            op["target_id"] = target_id
        operations.append(op)

    reinforced: list[dict[str, Any]] = []
    seen_reinforced: set[tuple[int, str]] = set()
    for index, raw in enumerate(value["reinforced_memories"]):
        memory_id = raw["memory_id"]
        episode_id = str(raw["episode_id"]).strip()
        reason = str(raw["reason"]).strip()
        if type(memory_id) is not int or memory_id not in related_ids:
            return None, {
                "ok": False,
                "error": "invalid_reinforced_memory_id",
                "message": (
                    f"reinforced_memories[{index}] 的 memory_id ({memory_id}) "
                    "必须来自 <related_memories> 中的 recall 记忆，不得填写 always 或不存在的 ID。"
                ),
            }
        if episode_id not in episode_ids:
            return None, {
                "ok": False,
                "error": "unknown_episode_id",
                "message": f"reinforced_memories[{index}] 的 episode_id ({episode_id}) 不在本批话题中。",
            }
        if memory_id in targeted_ids:
            return None, {
                "ok": False,
                "error": "reinforced_conflicts_with_operation",
                "message": (
                    f"reinforced_memories[{index}] 的 memory_id ({memory_id}) "
                    "已在 operations 中被 replace/forget，不得同时计入跳过强化。"
                ),
            }
        if not reason:
            return None, {
                "ok": False,
                "error": "empty_reinforced_reason",
                "message": f"reinforced_memories[{index}] 的 reason 不能为空。",
            }
        pair = (memory_id, episode_id)
        if pair in seen_reinforced:
            continue
        seen_reinforced.add(pair)
        reinforced.append({"memory_id": memory_id, "episode_id": episode_id, "reason": reason})

    return {
        "summary": summary,
        "operations": operations,
        "reinforced_memories": reinforced,
    }, None


def render_episode_memory_maintenance_request(
    store,
    episodes: list[dict[str, Any]],
    related_memories: list[dict[str, Any]],
    always_memories: list[dict[str, Any]],
    *,
    now: float | None = None,
) -> str:
    now = time.time() if now is None else now
    parts = [f"<current_time>{escape(store.context_timestamp(now))}</current_time>"]

    always_lines = []
    for row in always_memories:
        attrs = " ".join(
            f"{key}={quoteattr(str(value))}"
            for key, value in (
                ("id", row["id"]),
                ("kind", row["kind"]),
                ("key", row["key"]),
                ("updated_at", store.context_timestamp(float(row["updated_at"]))),
            )
        )
        always_lines.append(f"<memory {attrs}>{escape(str(row['content']))}</memory>")
    parts.append(
        "<always_memories note=\"常驻记忆，仅作去重与变更对照，不可填入 reinforced_memories\">\n"
        + ("\n".join(always_lines) or "(无)")
        + "\n</always_memories>"
    )

    related_lines = []
    for row in related_memories:
        attrs = " ".join(
            f"{key}={quoteattr(str(value))}"
            for key, value in (
                ("id", row["id"]),
                ("kind", row["kind"]),
                ("key", row["key"]),
                ("updated_at", store.context_timestamp(float(row["updated_at"]))),
            )
        )
        related_lines.append(f"<memory {attrs}>{escape(str(row['content']))}</memory>")
    parts.append(
        "<related_memories note=\"预检索出的关联 recall 记忆，可 replace/forget 或在确认命中跳过时填入 reinforced_memories\">\n"
        + ("\n".join(related_lines) or "(无)")
        + "\n</related_memories>"
    )

    ep_blocks = []
    for ep in episodes:
        ep_attrs = " ".join(
            f"{key}={quoteattr(str(value))}"
            for key, value in (
                ("id", ep["episode_id"]),
                ("title", ep["title"]),
                ("continued", "true" if ep["continued"] else "false"),
                ("ordinal_range", f"{int(ep['from_ordinal']) + 1}..{int(ep['through_ordinal'])}"),
            )
        )
        summary_text = str(ep.get("narrative_summary") or "").strip()
        dialogue_lines = []
        for msg in ep["dialogue"]:
            msg_attrs_dict: dict[str, str] = {
                "role": str(msg["role"]),
                "time": str(msg["time"]),
            }
            if msg.get("event_id"):
                msg_attrs_dict["event_id"] = str(msg["event_id"])
            if msg.get("recalled"):
                msg_attrs_dict["recalled"] = "true"
            msg_attrs = " ".join(f"{k}={quoteattr(v)}" for k, v in msg_attrs_dict.items())
            dialogue_lines.append(f"<message {msg_attrs}>{escape(str(msg['content']))}</message>")
        block = (
            f"<episode {ep_attrs}>\n"
            f"<summary note=\"仅供参考，禁止作为 evidence 引文\">{escape(summary_text)}</summary>\n"
            f"<dialogue>\n" + "\n".join(dialogue_lines) + "\n</dialogue>\n"
            "</episode>"
        )
        ep_blocks.append(block)
    parts.append("<episodes>\n" + "\n\n".join(ep_blocks) + "\n</episodes>")
    return "\n\n".join(parts)


def _render_episodes_for_memory_operation(episodes: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Compact conversation snapshot passed to downstream memory_operation review."""
    lines = ["以下为话题维度自动记忆维护审阅的归档话题片段："]
    for ep in episodes:
        lines.append(f"## 话题 {ep['episode_id']}：{ep['title']}")
        if ep.get("narrative_summary"):
            lines.append(f"摘要：{ep['narrative_summary']}")
        for msg in ep["dialogue"]:
            speaker = "用户" if msg["role"] == "user" else "助手"
            prefix = f"[{msg['time']}] {speaker}"
            if msg.get("event_id"):
                prefix += f" (event_id={msg['event_id']})"
            lines.append(f"{prefix}: {msg['content']}")
    return [{"role": "user", "content": "\n".join(lines)}]


class EpisodeMemoryMaintenanceWorkflow:
    async def _related_memories_for_episodes(
        self,
        episodes: list[dict[str, Any]],
        *,
        exclude_ids: set[int] = frozenset(),
    ) -> list[dict[str, object]]:
        """Pre-retrieve global recall memories related to the episode batch (triggers + dense + BM25)."""
        now = time.time()
        rows = [
            row
            for row in self.store.memories.repository.recall_rows(now=now, filters={"scope": ""})
            if int(row["id"]) not in exclude_ids
        ]
        if not rows:
            return []
        by_id = {int(row["id"]): row for row in rows}
        scores: dict[int, tuple[int, float]] = {}

        owner_texts: list[str] = []
        episode_queries: list[str] = []
        for ep in episodes:
            ep_texts = [ev.text.strip() for ev in ep["owner_events"] if ev.text.strip()]
            owner_texts.extend(ep_texts)
            summary = str(ep.get("narrative_summary") or "").strip()
            title = str(ep.get("title") or "").strip()
            query_parts = [p for p in (title, summary, "\n".join(ep_texts)) if p]
            if query_parts:
                episode_queries.append("\n".join(query_parts))

        if not episode_queries:
            return []

        # 1. Deterministic trigger matches on owner messages + summaries.
        trigger_inputs = [*owner_texts, *(str(ep.get("narrative_summary") or "").strip() for ep in episodes)]
        trigger_inputs = [text for text in trigger_inputs if text]
        if trigger_inputs:
            for row in self.memory.triggered(
                trigger_inputs,
                limit=_RELATED_MEMORY_LIMIT,
                token_budget=_RELATED_MEMORY_TOKEN_BUDGET,
            ):
                mid = int(row["id"])
                if mid in by_id:
                    scores[mid] = (2, float(row.get("updated_at") or 0.0))

        # 2. Dense semantic recall per episode when embeddings are configured.
        dense_recall = getattr(self.memory.recall, "dense_recall", None)
        if dense_recall is not None:
            try:
                queries = [MemoryRecallQuery(text[:600]) for text in episode_queries]
                eligible = {q.dense_expression: frozenset(str(mid) for mid in by_id) for q in queries}
                dense = await dense_recall(queries, _RELATED_MEMORY_LIMIT * 2, eligible_ids=eligible)
                thresholds = dense.thresholds("confirmed_memory") if dense is not None else None
                for query in queries:
                    hits = dense.memory.get(query.dense_expression, {}) if dense is not None else {}
                    for (doc_type, raw_id), hit in hits.items():
                        if doc_type != "confirmed_memory":
                            continue
                        mid = int(raw_id)
                        if mid not in by_id:
                            continue
                        if thresholds is not None and hit.cosine < thresholds.support:
                            continue
                        prev = scores.get(mid)
                        candidate = (1, float(hit.cosine))
                        if prev is None or candidate > prev:
                            scores[mid] = candidate
            except Exception:
                logger.warning("episode_memory_maintenance_dense_recall_failed", exc_info=True)

        # 3. Character-bigram BM25 per episode (handles Chinese & English cleanly).
        corpus = [f"{row['key']}\n{row['content']}" for row in rows]
        bm25_floor = min(_RELATED_MEMORY_BM25_FLOOR, 0.25 * math.log(1 + len(rows)))
        for query_text in episode_queries:
            bm25 = bm25_scores(query_text, corpus)
            for row, score in zip(rows, bm25):
                if score <= 0 or score < bm25_floor:
                    continue
                mid = int(row["id"])
                prev = scores.get(mid)
                candidate = (0, float(score))
                if prev is None or candidate > prev:
                    scores[mid] = candidate

        ordered = sorted(
            scores.items(),
            key=lambda item: (item[1][0], item[1][1], float(by_id[item[0]].get("updated_at") or 0.0), item[0]),
            reverse=True,
        )
        selected: list[dict[str, object]] = []
        budget = _RELATED_MEMORY_TOKEN_BUDGET
        for mid, _ in ordered:
            row = by_id[mid]
            cost = 40 + estimate_tokens(str(row["content"]) + str(row["key"]))
            if cost > budget:
                continue
            selected.append(row)
            budget -= cost
            if len(selected) >= _RELATED_MEMORY_LIMIT:
                break
        return selected

    async def _complete_episode_memory_maintenance_turn(
        self,
        stop: asyncio.Event,
        *,
        force: bool = False,
    ) -> None:
        if stop.is_set():
            return
        batch = self.store.claim_episode_memory_maintenance_batch(force=force)
        if batch is None:
            return
        batch_id = str(batch["batch_id"])
        turn_id = str(batch["turn_id"])
        episodes = batch["episodes"]
        episode_ids_list = [str(ep["episode_id"]) for ep in episodes]
        try:
            await asyncio.wait_for(
                self._run_episode_memory_maintenance(batch),
                timeout=self.config.episode_annealing.max_seconds,
            )
        except asyncio.CancelledError:
            self.store.release_episode_memory_maintenance_batch(
                batch_id, turn_id, "cancelled", interrupted=True
            )
            raise
        except Exception as error:
            self.store.release_episode_memory_maintenance_batch(
                batch_id, turn_id, type(error).__name__
            )
            log_event(
                logger,
                logging.WARNING,
                "episode_memory_maintenance_failed",
                stage="episode_memory_maintenance",
                turn_id=turn_id,
                batch_id=batch_id,
                episode_ids=episode_ids_list,
                error_type=type(error).__name__,
                exc_info=True,
            )
        finally:
            self.agenda_changed.set()

    async def _run_episode_memory_maintenance(self, batch: dict[str, Any]) -> dict[str, int]:
        batch_id = str(batch["batch_id"])
        turn_id = str(batch["turn_id"])
        episodes = batch["episodes"]
        events: list[IncomingMessage] = batch["events"]
        events_by_id = {event.event_id: event for event in events}
        episode_ids = {str(ep["episode_id"]) for ep in episodes}
        ranges = [(str(ep["episode_id"]), int(ep["through_ordinal"])) for ep in episodes]

        always_memories = self.store.memories.repository.rows("always")
        always_ids = {int(row["id"]) for row in always_memories}
        related_memories = await self._related_memories_for_episodes(
            episodes, exclude_ids=always_ids
        )
        related_ids = {int(row["id"]) for row in related_memories}

        request_text = render_episode_memory_maintenance_request(
            self.store,
            episodes,
            related_memories,
            always_memories,
        )
        system = live_prompt(PROMPT_PATH, PROMPT)
        messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": request_text,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
            }
        ]
        complete = False
        result_counts: dict[str, int] = {"operations": 0, "reinforced": 0}

        async def execute_tool(call: ToolCall) -> dict[str, Any]:
            nonlocal complete, result_counts
            parsed, error = parse_episode_memory_maintenance_finish(
                call.arguments,
                events_by_id=events_by_id,
                related_ids=related_ids,
                always_ids=always_ids,
                episode_ids=episode_ids,
            )
            if error:
                return error
            assert parsed is not None
            draft: TurnDraft | None = None
            if parsed["operations"]:
                visible_ids = sorted(related_ids | {
                    int(op["target_id"]) for op in parsed["operations"] if "target_id" in op
                })
                draft = TurnDraft(
                    memory_operations=parsed["operations"],
                    memory_context=self.memory.snapshots(visible_ids),
                    memory_conversation=_render_episodes_for_memory_operation(episodes),
                )
            result_counts = self.store.finish_episode_memory_maintenance_batch(
                batch_id,
                turn_id,
                ranges,
                draft=draft,
                events=events,
                reinforced=parsed["reinforced_memories"],
                summary=parsed["summary"],
            )
            complete = True
            return {"ok": True, "state": "completed", **result_counts}

        workflow = AgentWorkflow(
            stage="episode_memory_maintenance",
            preserve_transcript=True,
            tool_names=frozenset({"episode_memory_maintenance_finish"}),
            execute_tool=execute_tool,
            is_complete=lambda: complete,
            completion_result=lambda: result_counts if complete else None,
            no_tool_correction=(
                "Call episode_memory_maintenance_finish with summary, operations, and reinforced_memories. "
                "Do not reply with plain text."
            ),
        )
        await self._run_agent_workflow(
            system,
            messages,
            [EPISODE_MEMORY_MAINTENANCE_FINISH_SPEC],
            turn_id=turn_id,
            workflow=workflow,
        )
        if not complete:
            raise RuntimeError("episode_memory_maintenance_incomplete")
        log_event(
            logger,
            logging.INFO,
            "episode_memory_maintenance_complete",
            stage="episode_memory_maintenance",
            turn_id=turn_id,
            batch_id=batch_id,
            episodes=len(episodes),
            operations=result_counts["operations"],
            reinforced=result_counts["reinforced"],
        )
        return result_counts
