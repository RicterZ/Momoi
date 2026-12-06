import logging
import re
import time
from typing import Any
from xml.sax.saxutils import quoteattr

from ...observability.events import TRACE, log_event
from ...memory.text import (
    IMAGE_BLOCK_TOKEN_ESTIMATE,
    estimate_structured_tokens,
    strip_embedded_image_data,
)
from ..context.presentation import recent_episode_lines
from ..turn_support import (
    TurnBudgetExceeded,
    context_data_message,
    mark_message_cache_breakpoint,
    truncate_tool_result_json,
)

logger = logging.getLogger("momoi.runtime.turns")
MAX_TOOL_RESULT_TRUNCATION_ATTEMPTS = 16
_OVERRIDE_REVISION_RE = re.compile(r'\brevision="(\d+)"')


def _override_revision(xml: str) -> int | None:
    match = _OVERRIDE_REVISION_RE.search(xml)
    return int(match.group(1)) if match else None


def _without_embedded_image_data(value: Any) -> Any:
    """Remove transport-only image bytes from context token estimates."""
    sanitized, _ = strip_embedded_image_data(value)
    return sanitized


def _estimate_context_tokens(system: object, messages: object, tools: object) -> int:
    return estimate_structured_tokens(
        {"system": system, "messages": messages, "tools": tools}
    )


def context_compaction_tokens(config: Any) -> int:
    return max(
        1,
        round(
            config.max_input_tokens
            * float(getattr(config, "context_compaction_ratio", 1.0))
        ),
    )


class ContextWindow:
    """Applies per-Turn budgets and fits requests into the model window."""

    def __init__(self, config: Any, store: Any, tool_results: Any):
        self.config = config
        self.store = store
        self.tool_results = tool_results

    def check_budget(
        self, turn_id: str, system: object, messages: object, tools: object
    ) -> None:
        usage = self.store.turn_usage(turn_id)
        elapsed = time.time() - float(usage["started_at"])
        if self.config.turn_max_seconds and elapsed >= self.config.turn_max_seconds:
            raise TurnBudgetExceeded("time limit reached")
        if self.config.turn_max_total_tokens:
            estimated_input = _estimate_context_tokens(system, messages, tools)
            total = int(usage["input"]) + int(usage["output"])
            if total + estimated_input > self.config.turn_max_total_tokens:
                raise TurnBudgetExceeded("token limit reached")

    def fit(
        self,
        system: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        history_messages: int,
    ) -> int:
        original_history_ids = {
            str(identifier) for message in messages[:history_messages]
            for identifier in message.get("_history_turn_ids", ())
        }
        def refresh_episode_summary() -> None:
            summary = next(
                (message for message in messages if "_episode_summary_before" in message),
                None,
            )
            if summary is None:
                return
            retained = list(dict.fromkeys(
                str(turn_id)
                for message in messages[:history_messages]
                for turn_id in message.get("_history_turn_ids", ())
            ))
            episodes = self.store.compacted_episode_directory(
                retained,
                self.config.summary_results,
                before_timestamp=float(summary["_episode_summary_before"]),
            )
            rendered = recent_episode_lines(episodes, {})
            replacement = context_data_message(
                ("recent_episodes", rendered or "No episode summaries available."),
                required=True,
            )
            assert replacement is not None
            summary["content"] = replacement["content"]

        def size() -> int:
            return _estimate_context_tokens(system, messages, tools)

        # A dashboard/background change during a running Turn must be visible
        # before its next request, without rewriting the cached prefix.
        prefix = next((m for m in messages if "_memory_snapshot" in m), None)
        if prefix is not None:
            snapshot = prefix["_memory_snapshot"]
            state = self.store.transcript_memory_context(snapshot["turn_ids"], track_boundary=False)
            # Another executor may have compacted while this request was alive.
            # Replay only the minimal effective delta rather than dumping
            # historical folded_overrides or unchanged always memories.
            if state["snapshot_revision"] > snapshot["revision"]:
                from ...storage.memory.presentation import format_memory

                current_observed = {
                    str(key): format_memory(row)
                    for key, row in state["observed"].items()
                }
                prev_observed = snapshot.get("observed_memories")
                delta_lines: list[str] = []
                if isinstance(prev_observed, dict):
                    for identifier in sorted(
                        prev_observed.keys() | current_observed.keys(),
                        key=lambda item: (0, int(item)) if item.isdigit() else (1, item),
                    ):
                        old_xml = prev_observed.get(identifier)
                        new_xml = current_observed.get(identifier)
                        if old_xml == new_xml:
                            continue
                        if new_xml is None:
                            delta_lines.append(
                                f'<delete id={quoteattr(identifier)} revision="{state["revision"]}">'
                                "此记忆已撤销。旧快照及历史检索中的同 ID 内容不再作为当前事实或偏好依据。</delete>"
                            )
                        elif old_xml is None:
                            delta_lines.append(
                                f'<add id={quoteattr(identifier)} revision="{state["revision"]}">'
                                f"{new_xml}</add>"
                            )
                        else:
                            delta_lines.append(
                                f'<replace id={quoteattr(identifier)} revision="{state["revision"]}">'
                                f"{new_xml}</replace>"
                            )
                else:
                    merged_overrides = {
                        **state.get("folded_overrides", {}),
                        **state["overrides"],
                    }
                    emitted_ids: set[str] = set()
                    for identifier, xml in merged_overrides.items():
                        rev = _override_revision(xml)
                        if rev is None or rev > snapshot["revision"]:
                            delta_lines.append(xml)
                            emitted_ids.add(str(identifier))
                    current_text = str(snapshot.get("current") or "")
                    for identifier, mem_xml in current_observed.items():
                        if identifier in emitted_ids:
                            continue
                        if mem_xml and mem_xml in current_text:
                            continue
                        delta_lines.append(
                            f'<replace id={quoteattr(identifier)} revision="{state["revision"]}">'
                            f"{mem_xml}</replace>"
                        )
                if delta_lines:
                    messages.append({
                        "role": "user",
                        "content": "<memory_changes>\n"
                        + "\n".join(delta_lines)
                        + "\n</memory_changes>",
                        "_memory_change": state["revision"],
                        "_context_prefix": True,
                    })
                snapshot["revision"] = state["revision"]
                snapshot["observed_memories"] = current_observed
            for event in state["events"]:
                if event["revision"] > snapshot["revision"]:
                    messages.append({
                        "role": "user", "content": event["content"],
                        "_memory_change": event["revision"], "_context_prefix": True,
                    })
            snapshot["revision"] = state["revision"]
            snapshot["current"] = self.store._memory_context([
                row for row in state["observed"].values() if row["activation"] == "always"
            ])
            snapshot["overrides"] = "\n".join(state["overrides"].values())
            if "observed_memories" in snapshot:
                from ...storage.memory.presentation import format_memory
                snapshot["observed_memories"] = {
                    str(key): format_memory(row)
                    for key, row in state["observed"].items()
                }
            if (
                "goal_revision" in snapshot
                and hasattr(self.store, "list_goals")
                and hasattr(self.store, "transcript_goal_directory_context")
            ):
                policies = getattr(self.config, "policies", None)
                context_policy = getattr(policies, "context", None)
                max_visible_goals = getattr(context_policy, "max_visible_goals", 8)
                goal_state = self.store.transcript_goal_directory_context(
                    snapshot["turn_ids"],
                    self.store.list_goals()[:max_visible_goals],
                )
                if goal_state["snapshot_revision"] > snapshot["goal_revision"]:
                    from ..context.rendering import _goal_directory_lines
                    effective_goals = _goal_directory_lines([
                        {"id": identifier, "title": title}
                        for identifier, title in goal_state["observed"].items()
                    ])
                    messages.append({
                        "role": "user",
                        "content": (
                            "<goal_directory_changes>\n"
                            + (effective_goals or "当前无活跃 Goal。")
                            + "\n</goal_directory_changes>"
                        ),
                        "_goal_directory_change": goal_state["revision"],
                        "_context_prefix": True,
                    })
                    snapshot["goal_revision"] = goal_state["revision"]
                for event in goal_state["events"]:
                    if event["revision"] > snapshot["goal_revision"]:
                        messages.append({
                            "role": "user",
                            "content": event["content"],
                            "_goal_directory_change": event["revision"],
                            "_context_prefix": True,
                        })
                snapshot["goal_revision"] = goal_state["revision"]

        hard_limit = self.config.max_input_tokens
        compaction_limit = min(hard_limit, context_compaction_tokens(self.config))
        # Reuse the frozen episode prefix unless fitting actually drops history.
        estimated = size()
        dropped = 0
        truncated = 0
        compression_breakers = 0
        while estimated > compaction_limit and history_messages:
            dropped_this_pass = 0
            while estimated > compaction_limit and history_messages:
                start = next((i for i in range(history_messages)
                              if not messages[i].get("_context_prefix")), None)
                if start is None:
                    break
                turn_ids = set(messages[start].get("_history_turn_ids", ()))
                if turn_ids:
                    # Close over interleaved Turns and groups containing several Turns.
                    # Removing a contiguous span preserves chronological/protocol order.
                    end = start
                    while True:
                        matches = [i for i in range(start, history_messages)
                                   if turn_ids.intersection(messages[i].get("_history_turn_ids", ()))]
                        next_end = max(matches, default=end)
                        expanded = turn_ids.union(*(set(messages[i].get("_history_turn_ids", ()))
                                                   for i in range(start, next_end + 1)))
                        if next_end == end and expanded == turn_ids:
                            break
                        end, turn_ids = next_end, expanded
                    count = end - start + 1
                    del messages[start:end + 1]
                    history_messages -= count
                    dropped += count
                    dropped_this_pass += count
                else:
                    messages.pop(start)
                    history_messages -= 1
                    dropped += 1
                    dropped_this_pass += 1
                    while start < history_messages and (
                        messages[start].get("role") == "assistant"
                        or (isinstance(messages[start].get("content"), list)
                            and any(isinstance(block, dict) and block.get("type") == "tool_result"
                                    for block in messages[start]["content"]))
                        or "message delivery confirmation" in str(messages[start].get("content"))
                    ):
                        messages.pop(start)
                        history_messages -= 1
                        dropped += 1
                        dropped_this_pass += 1
                estimated = size()
            if not dropped_this_pass:
                break
            refresh_episode_summary()
            estimated = size()
        if dropped:
            retained_ids = {
                str(identifier) for message in messages[:history_messages]
                for identifier in message.get("_history_turn_ids", ())
            }
            summary = next((m for m in messages if "_episode_summary_before" in m), None)
            prefix = next((m for m in messages if "_memory_snapshot" in m), None)
            if prefix is not None:
                self.store.persist_transcript_compaction(
                    original_history_ids - retained_ids,
                    summary["content"] if summary is not None else None,
                )
                snapshot = prefix["_memory_snapshot"]
                current_goals_text = snapshot["goals"]
                current_goal_rows = None
                if hasattr(self.store, "list_goals"):
                    policies = getattr(self.config, "policies", None)
                    context_policy = getattr(policies, "context", None)
                    max_visible_goals = getattr(context_policy, "max_visible_goals", 8)
                    current_goal_rows = self.store.list_goals()[:max_visible_goals]
                    from ..context.rendering import _goal_directory_lines
                    current_goals_text = _goal_directory_lines(current_goal_rows)
                current_catalog = (
                    self.store.memory_catalog_context()
                    if hasattr(self.store, "memory_catalog_context")
                    else snapshot.get("catalog", "")
                )
                replacement = context_data_message(
                    ("long_term_memories", snapshot["current"]),
                    ("memory_overrides", ""),
                    ("goal_directory", current_goals_text),
                    ("memory_catalog", current_catalog), required=True,
                    cache_control=False,
                )
                prefix["content"] = replacement["content"]
                snapshot["goals"] = current_goals_text
                snapshot["catalog"] = current_catalog
                from ..transcript.recall import remove_folded_memory_evidence
                state = self.store.transcript_memory_context(snapshot["turn_ids"], track_boundary=False)
                remove_folded_memory_evidence(messages, {**state.get("folded_overrides", {}), **state["overrides"]})
                self.store.fold_transcript_memory(
                    snapshot["revision"],
                    memory_catalog=current_catalog,
                    goal_directory=current_goal_rows,
                )
                state = self.store.transcript_memory_context(snapshot["turn_ids"], track_boundary=False)
                snapshot["access_generation"] = state["access_generation"]
                snapshot["access_ids"] = [row["id"] for row in state["snapshot"].values()]
                if "goal_revision" in snapshot:
                    snapshot["goal_revision"] = int(state.get("goal_directory_revision", 0))
                removed = sum(
                    bool(m.get("_memory_change") or m.get("_goal_directory_change"))
                    for m in messages[:history_messages]
                )
                messages[:] = [
                    m for m in messages
                    if not m.get("_memory_change") and not m.get("_goal_directory_change")
                ]
                history_messages -= removed
                if history_messages > 0 and not messages[history_messages - 1].get("_context_prefix"):
                    mark_message_cache_breakpoint(messages[history_messages - 1])
                estimated = size()
        def _truncate_tool_result_block(block: dict[str, Any], limit: int) -> None:
            nonlocal estimated, truncated, compression_breakers
            result = block.get("content")
            attempts = 0
            while (
                isinstance(result, str)
                and len(result) > 1000
                and estimated > limit
            ):
                if attempts >= MAX_TOOL_RESULT_TRUNCATION_ATTEMPTS:
                    compression_breakers += 1
                    log_event(
                        logger,
                        logging.WARNING,
                        "tool_result_truncation_stalled",
                        reason="attempt_limit",
                        attempts=attempts,
                        result_chars=len(result),
                        estimated_input=estimated,
                        input_limit=limit,
                    )
                    break
                attempts += 1
                target = max(1000, len(result) // 2)
                refit_candidate = (
                    self.tool_results.refit(result, max_chars=target)
                    if self.tool_results is not None
                    else None
                )
                candidate = refit_candidate or truncate_tool_result_json(result, target)
                if len(candidate) >= len(result):
                    compression_breakers += 1
                    log_event(
                        logger,
                        logging.WARNING,
                        "tool_result_truncation_stalled",
                        reason="non_shrinking_result",
                        attempts=attempts,
                        before_chars=len(result),
                        after_chars=len(candidate),
                        estimated_input=estimated,
                        input_limit=limit,
                    )
                    break
                before_estimated = estimated
                block["content"] = candidate
                candidate_estimated = size()
                if candidate_estimated >= before_estimated:
                    block["content"] = result
                    compression_breakers += 1
                    log_event(
                        logger,
                        logging.WARNING,
                        "tool_result_truncation_stalled",
                        reason="non_shrinking_input",
                        attempts=attempts,
                        before_chars=len(result),
                        after_chars=len(candidate),
                        before_estimated=before_estimated,
                        after_estimated=candidate_estimated,
                        input_limit=limit,
                    )
                    break
                result = candidate
                estimated = candidate_estimated
                truncated += 1

        if estimated > compaction_limit:
            evidence_ids = {
                block.get("id") for message in messages
                for block in (message.get("content") if isinstance(message.get("content"), list) else [])
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in {"reply", "recall"}
            }
            for message in messages:
                content = message.get("content")
                if not isinstance(content, list):
                    continue
                for block in content:
                    if (
                        estimated <= compaction_limit
                        or not isinstance(block, dict)
                        or block.get("type") != "tool_result"
                        or block.get("tool_use_id") in evidence_ids
                    ):
                        continue
                    _truncate_tool_result_block(block, compaction_limit)

        recall_compacted = 0
        if estimated > hard_limit:
            from ..transcript.recall import compact_recall_block

            recall_ids = {
                block.get("id")
                for message in messages
                for block in (message.get("content") if isinstance(message.get("content"), list) else [])
                if isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name") == "recall"
            }
            recall_blocks = [
                block
                for message in messages
                for block in (message.get("content") if isinstance(message.get("content"), list) else [])
                if isinstance(block, dict)
                and block.get("type") == "tool_result"
                and block.get("tool_use_id") in recall_ids
            ]
            # Emergency single-turn fallback: degrade recall results oldest-first
            # using compact_recall_messages semantics (preserving result_ref).
            for block in recall_blocks:
                if estimated <= hard_limit:
                    break
                before_content = block.get("content")
                before_estimated = estimated
                if compact_recall_block(block, result_store=self.tool_results, require_shrink=True):
                    candidate_estimated = size()
                    if candidate_estimated < before_estimated:
                        estimated = candidate_estimated
                        recall_compacted += 1
                    else:
                        block["content"] = before_content
            if estimated > hard_limit:
                for block in recall_blocks:
                    if estimated <= hard_limit:
                        break
                    _truncate_tool_result_block(block, hard_limit)

        log_event(
            logger,
            TRACE,
            "llm_context_fit",
            estimated_input=estimated,
            compaction_limit=compaction_limit,
            input_limit=hard_limit,
            history_dropped=dropped,
            tool_results_truncated=truncated,
            recall_compacted=recall_compacted,
            compression_breakers=compression_breakers,
        )
        if estimated > hard_limit:
            log_event(
                logger,
                logging.WARNING,
                "llm_context_oversize",
                estimated_input=estimated,
                input_limit=hard_limit,
                single_turn_context=history_messages == 0,
                proceeding=True,
                history_dropped=dropped,
                compression_breakers=compression_breakers,
            )
        return history_messages
