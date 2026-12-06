from ..tools.presentation import present_result
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from importlib.resources import files
from typing import Any
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape, quoteattr

from ..storage.core.timestamps import context_timestamp
from ..observability.events import log_event
from ..observability.values import safe_preview
from ..models import TurnDraft
from ..llm.errors import ProviderError
from .agent.budget import TOOL_RESULT_FITTER

logger = logging.getLogger(__name__)
turns_logger = logging.getLogger("momoi.runtime.turns")
PROMPT_ROOT = files("momoi").joinpath("prompts")
SYSTEM_PROMPT_PATH = PROMPT_ROOT.joinpath("system.md")
OWNER_PROMPT_PATH = PROMPT_ROOT.joinpath("owner.md")
WEBHOOK_PROMPT_PATH = PROMPT_ROOT.joinpath("webhook.md")
SUBAGENT_REPORT_PROMPT_PATH = PROMPT_ROOT.joinpath("subagent_report.md")
# Default heartbeat contract; a non-empty workspace HEARTBEAT.md replaces it.
HEARTBEAT_PROMPT_PATH = PROMPT_ROOT.joinpath("heartbeat.md")
GOAL_PROMPT_PATH = PROMPT_ROOT.joinpath("crontab.md")
REFLECTION_PROMPT_PATH = PROMPT_ROOT.joinpath("reflection.md")
EPISODE_SUMMARY_PROMPT_PATH = PROMPT_ROOT.joinpath("episode_summary.md")
EPISODE_CONSOLIDATION_PROMPT_PATH = PROMPT_ROOT.joinpath(
    "episode_consolidation.md"
)
OWNER_SYSTEM_PROMPT = OWNER_PROMPT_PATH.read_text(encoding="utf-8").strip()
WEBHOOK_SYSTEM_PROMPT = WEBHOOK_PROMPT_PATH.read_text(encoding="utf-8").strip()
SUBAGENT_REPORT_SYSTEM_PROMPT = SUBAGENT_REPORT_PROMPT_PATH.read_text(encoding="utf-8").strip()
HEARTBEAT_SYSTEM_PROMPT = HEARTBEAT_PROMPT_PATH.read_text(encoding="utf-8").strip()
GOAL_SYSTEM_PROMPT = GOAL_PROMPT_PATH.read_text(encoding="utf-8").strip()
REFLECTION_SYSTEM_PROMPT = REFLECTION_PROMPT_PATH.read_text(encoding="utf-8").strip()
EPISODE_SUMMARY_SYSTEM_PROMPT = EPISODE_SUMMARY_PROMPT_PATH.read_text(
    encoding="utf-8"
).strip()
EPISODE_CONSOLIDATION_SYSTEM_PROMPT = (
    EPISODE_CONSOLIDATION_PROMPT_PATH.read_text(encoding="utf-8").strip()
)


def live_prompt(path: Any, fallback: str, *, optional: bool = False) -> str:
    try:
        if optional and not path.is_file():
            return fallback
        text = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        log_event(
            logger,
            logging.WARNING,
            "prompt_reload_failed",
            path=str(path),
            error_type=type(error).__name__,
            reason=safe_preview(str(error), 300),
        )
        return fallback
    return text or fallback


def sections(*items: tuple[str, str]) -> str:
    return "\n\n".join(
        f"<{name}>\n{escape(value.strip())}\n</{name}>"
        for name, value in items
        if value.strip()
    )


# Prefix-cache order for DeepSeek/OpenAI (byte 0 of the user text). Durable
# owner memory is always available first, followed by the fixed agenda state.
# Query-specific recall and conversation evidence come after that stable
# semantic prefix.
USER_CONTEXT_SECTION_ORDER = (
    # The Turn's own task leads; after the runtime sections its constraints
    # read as background and get skipped.
    "due_goal",
    "current_webhook_task",
    "worker_report",
    "autonomous_heartbeat",
    "long_term_memories",
    "memory_overrides",
    "goal_directory",
    "memory_catalog",
    "scoped_memories",
    "current_state",
    "active_goals",
    "recent_episodes",
    "recall_memories",
    "recall_status",
    "reflection_memories",
    "episode_directory",
    "recent_events",
    "recent_goals",
    "recent_topic_reference",
    "recent_heartbeats",
    "runtime_directives",
    "operation_result",
    "reply_rhythm",
    "self_state",
    "affinity",
    "reflection_period",
    "workflow_contract",
    "state_update_contract",
    "followup",
    "episode_timeline",
    "triggered_memories",
    "triggered_episodes",
    "current_messages",
)

def pack_user_context(
    *items: tuple[str, str],
    empty_sections: frozenset[str] | set[str] = frozenset(),
) -> str:
    """Render user context sections in prefix-cache order, skipping empties."""
    unknown = [name for name, _ in items if name not in USER_CONTEXT_SECTION_ORDER]
    if unknown:
        raise ValueError(f"unknown user context section: {unknown[0]}")
    by_name = {name: value for name, value in items}
    # These sections are serialized by the context renderers, which escape
    # individual values. Other sections still contain plain text.
    structured = {
        "long_term_memories", "memory_overrides", "recall_memories", "goal_directory",
        "recent_episodes", "self_state", "episode_directory",
        "current_state", "due_goal", "scoped_memories", "triggered_memories", "triggered_episodes",
    }
    rendered: list[str] = []
    for name in USER_CONTEXT_SECTION_ORDER:
        if name not in by_name:
            continue
        value = by_name[name].strip()
        if not value:
            if name in empty_sections:
                rendered.append(f"<{name} />")
            continue
        if name == "followup":
            rendered.append(value)
        elif name in structured:
            rendered.append(f"<{name}>\n{value}\n</{name}>")
        else:
            rendered.append(sections((name, by_name[name])))
    return "\n\n".join(rendered)


CACHE_CONTROL_EPHEMERAL: dict[str, str] = {"type": "ephemeral"}
_NON_CACHEABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def clear_message_cache_breakpoint(message: dict[str, Any]) -> None:
    """Remove any cache_control markers from a message's content blocks."""
    content = message.get("content")
    if not isinstance(content, list):
        return
    for block in content:
        if isinstance(block, dict):
            block.pop("cache_control", None)


def mark_message_cache_breakpoint(message: dict[str, Any]) -> bool:
    """Attach an ephemeral cache_control breakpoint to the last cacheable block."""
    content = message.get("content")
    if isinstance(content, str):
        if not content:
            return False
        message["content"] = [
            {"type": "text", "text": content, "cache_control": dict(CACHE_CONTROL_EPHEMERAL)}
        ]
        return True
    if not isinstance(content, list):
        return False
    for block in reversed(content):
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type in _NON_CACHEABLE_BLOCK_TYPES:
            continue
        if block_type == "text" and not str(block.get("text") or ""):
            continue
        block["cache_control"] = dict(CACHE_CONTROL_EPHEMERAL)
        return True
    return False


def place_moving_cache_breakpoint(
    messages: list[dict[str, Any]], *, start_index: int = 0
) -> bool:
    """Keep exactly one moving cache breakpoint on the tail of messages[start_index:]."""
    floor = max(0, start_index)
    if floor >= len(messages):
        return False
    for message in messages[floor:]:
        clear_message_cache_breakpoint(message)
    for message in reversed(messages[floor:]):
        if mark_message_cache_breakpoint(message):
            return True
    return False


def context_data_message(
    *items: tuple[str, str], required: bool = False, cache_control: bool = True
) -> dict[str, Any] | None:
    """Carry non-dialogue data ahead of the conversation it applies to.

    Durable memory and Goal identities barely change between Turns, but a prefix
    cache only survives up to the first byte that differs, so anything placed
    after the transcript is reprocessed every Turn. Sitting before it, this
    material stays cached. It remains in the data region rather than the system
    contract because memory is written from conversation and tool observations,
    and giving that text instruction authority is exactly what the contract
    forbids.
    """

    text = pack_user_context(*items)
    if not text and required:
        text = (
            "<runtime_directives>\n"
            "The following native bubbles record conversation and committed output; pending delivery is marked.\n"
            "</runtime_directives>"
        )
    if not text:
        return None
    block: dict[str, Any] = {
        "type": "text",
        "text": text,
    }
    if cache_control:
        block["cache_control"] = dict(CACHE_CONTROL_EPHEMERAL)
    return {
        "role": "user",
        "_context_prefix": True,
        "content": [block],
    }


def owner_content_blocks(
    events: Sequence[Any],
    content_blocks: Callable[[Any], list[dict[str, Any]]],
    timezone: ZoneInfo,
    runtime_text: str = "",
) -> list[dict[str, Any]]:
    """Lay out the current owner input with each attachment beside its words.

    Collecting every attachment at the end leaves the model unable to tell which
    message an image belongs to, which matters as soon as the owner sends a
    picture between two sentences. Text blocks concatenate on the wire, so the
    section tags still enclose the whole input exactly as before.
    """

    blocks: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        if event.delivery_context.get("channel_notice"):
            opening = "<current_messages>\n" if index == 0 else ""
            source = event.channel + ":" + event.delivery_context["channel_notice"]
            source_attr = "" if source in {"napcat:message_recall", "onebot:message_recall"} else f" source={quoteattr(source)}"
            blocks.append({"type": "text", "text":
                f'{opening}<event{source_attr}>\n{escape(event.text)}\n</event>\n'})
            continue
        received_at = context_timestamp(event.received_at, timezone)
        opening = "<current_messages>\n" if index == 0 else ""
        message_id = (f"[ID:{escape(event.message_id)}]"
                      if event.channel == "onebot" and event.message_id else "")
        blocks.append({
            "type": "text",
            "text": f'{opening}[{received_at}]{message_id} {escape(event.text.strip())}',
        })
        blocks.extend(content_blocks(event.segments))
        blocks.append({"type": "text", "text": "\n"})
    if events:
        blocks.append({"type": "text", "text": "</current_messages>"})
    if runtime_text:
        # Placed after the runtime sections, the owner's words read as one more
        # piece of situation and their constraints get skipped. Blocks are
        # concatenated without a separator on the wire, so the gap has to be
        # part of the text.
        blocks.append({"type": "text", "text": f"\n\n{runtime_text}" if events else runtime_text})
    merged: list[dict[str, Any]] = []
    for block in blocks:
        if block.get("type") == "text" and merged and set(merged[-1]) == {"type", "text"} and merged[-1]["type"] == "text":
            merged[-1] = {"type": "text", "text": merged[-1]["text"] + block["text"]}
        elif block.get("type") != "text" or block.get("text"):
            merged.append(dict(block))
    return merged


def tool_result_block(call_id: str, result: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": call_id,
        "content": json.dumps(present_result(result, display_only=True), ensure_ascii=False),
        "is_error": not bool(result.get("ok")),
    }


def tool_error_block(call_id: str, error: object) -> dict[str, Any]:
    return tool_result_block(call_id, {"ok": False, "error": error})


def truncate_tool_result_json(value: str, limit: int) -> str:
    return TOOL_RESULT_FITTER.fit(value, limit)


def turn_tool_names(draft: TurnDraft) -> list[str]:
    return list(
        dict.fromkeys(
            str(item.get("tool") or "")
            for item in draft.tool_calls
            if item.get("tool")
        )
    )


def reconciliation_message(turn_id: str) -> str:
    return "任务中断了，部分操作是否完成还无法确认，已暂停以免重复执行。"


def provider_failure_message(error: ProviderError) -> str:
    return "模型服务请求失败，这次处理已停止，未能完成。"


class ExternalToolTurnError(RuntimeError):
    pass


class TurnBudgetExceeded(RuntimeError):
    pass


@dataclass(frozen=True)
class TurnFailure:
    kind: str  # external | budget | protocol | provider | runtime
    reason: str
    error: BaseException


async def run_classified_turn(
    store: Any,
    work: Awaitable[None],
    *,
    stage: str,
    turn_id: str,
    log_fields: dict[str, object],
    protocol_errors: tuple[type[BaseException], ...] = (),
) -> TurnFailure | None:
    """Run a Turn body; log and classify failure. Cancellation propagates."""
    try:
        try:
            await work
        except (ExternalToolTurnError, TurnBudgetExceeded, asyncio.CancelledError, *protocol_errors):
            raise
        except Exception as error:
            if store.turn_has_external_effect(turn_id):
                raise ExternalToolTurnError(type(error).__name__) from error
            raise
        return None
    except ExternalToolTurnError as error:
        reason = "fatal_error_after_external_tool"
        log_event(turns_logger, logging.ERROR, "turn_failure", stage=stage, turn_id=turn_id,
                  **log_fields, reason=reason, exc_info=True)
        store.open_reconciliation(turn_id, reason)
        return TurnFailure("external", reason, error)
    except Exception as error:
        if isinstance(error, TurnBudgetExceeded):
            kind = "budget"
        elif isinstance(error, protocol_errors):
            kind = "protocol"
        elif isinstance(error, ProviderError):
            kind = "provider"
        else:
            kind = "runtime"
        log_event(
            turns_logger,
            logging.WARNING if kind in {"budget", "protocol"} else logging.ERROR,
            "turn_failure", stage=stage, turn_id=turn_id, **log_fields,
            **({} if kind == "budget" else {"layer": kind}),
            error_type=type(error).__name__, reason=safe_preview(str(error), 300),
            **({"exc_info": True} if kind == "runtime" else {}),
        )
        return TurnFailure(kind, type(error).__name__, error)


class OwnerMessagesChanged(RuntimeError):
    def __init__(self, updates: list[object]) -> None:
        super().__init__("owner_messages_changed")
        self.updates = updates
