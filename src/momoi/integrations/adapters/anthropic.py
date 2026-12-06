import copy
from typing import Any

from ...llm.telemetry import anthropic_reasoning
from ...llm.transport import anthropic_url
from ...models import ProviderResponse, ToolCall
from .protocol_base import ProtocolProvider


ANTHROPIC_MAX_CACHE_BREAKPOINTS = 4
_NON_CACHEABLE_BLOCK_TYPES = frozenset({"thinking", "redacted_thinking"})


def _block_is_cacheable(block: dict[str, Any]) -> bool:
    block_type = block.get("type")
    if block_type in _NON_CACHEABLE_BLOCK_TYPES:
        return False
    if block_type == "text" and not str(block.get("text") or ""):
        return False
    return True


def anthropic_replay(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Restore signed thinking blocks that must precede replayed tool_use blocks."""
    replayed = []
    for message in messages:
        original = message.get("provider_continuation", {}).get("anthropic", {}).get("content")
        if message.get("role") == "assistant" and isinstance(original, list):
            content = copy.deepcopy(original)
            prev_content = message.get("content")
            cache_control = None
            if isinstance(prev_content, list):
                for block in reversed(prev_content):
                    if isinstance(block, dict) and "cache_control" in block:
                        cache_control = copy.deepcopy(block["cache_control"])
                        break
            if cache_control is not None:
                for block in reversed(content):
                    if isinstance(block, dict) and _block_is_cacheable(block):
                        block["cache_control"] = cache_control
                        break
            message = {**message, "content": content}
        replayed.append(message)
    return replayed


def trim_anthropic_cache_controls(
    system: Any,
    messages: list[dict[str, Any]],
    *,
    limit: int = ANTHROPIC_MAX_CACHE_BREAKPOINTS,
) -> tuple[Any, list[dict[str, Any]]]:
    """Ensure total cache_control blocks across system + messages never exceed Anthropic's limit."""
    safe_system = copy.deepcopy(system) if isinstance(system, list) else system
    safe_messages = copy.deepcopy(messages)

    system_blocks: list[dict[str, Any]] = []
    if isinstance(safe_system, list):
        for block in safe_system:
            if not isinstance(block, dict) or "cache_control" not in block:
                continue
            if not _block_is_cacheable(block):
                block.pop("cache_control", None)
                continue
            system_blocks.append(block)

    message_blocks: list[dict[str, Any]] = []
    for message in safe_messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or "cache_control" not in block:
                continue
            if not _block_is_cacheable(block):
                block.pop("cache_control", None)
                continue
            message_blocks.append(block)

    if len(system_blocks) + len(message_blocks) <= limit:
        return safe_system, safe_messages

    # Collapse redundant system breakpoints to the final system block first.
    if len(system_blocks) > 1:
        for block in system_blocks[:-1]:
            block.pop("cache_control", None)
        system_blocks = system_blocks[-1:]

    if len(system_blocks) + len(message_blocks) <= limit:
        return safe_system, safe_messages

    message_budget = max(0, limit - len(system_blocks))
    excess = len(message_blocks) - message_budget
    if excess > 0:
        for block in message_blocks[:excess]:
            block.pop("cache_control", None)
    return safe_system, safe_messages


def merge_adjacent_roles(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Combine neighbouring same-role messages for alternating-role APIs."""
    merged: list[dict[str, Any]] = []
    for message in messages:
        message = {
            key: value for key, value in message.items()
            if key != "provider_continuation" and not key.startswith("_")
        }
        previous = merged[-1] if merged else None
        if previous is None or previous.get("role") != message.get("role"):
            merged.append(dict(message))
            continue
        before, after = previous.get("content"), message.get("content")
        if isinstance(before, str) and isinstance(after, str):
            previous["content"] = f"{before}\n{after}"
            continue
        previous["content"] = [
            *(
                before
                if isinstance(before, list)
                else [{"type": "text", "text": before}]
            ),
            *(after if isinstance(after, list) else [{"type": "text", "text": after}]),
        ]
    return merged


class AnthropicProvider(ProtocolProvider):
    protocol = "anthropic"
    label = "Anthropic-compatible"

    def _url(self) -> str:
        return anthropic_url(self.config.base_url, "/messages")

    def _headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.config.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

    def _payload(self, system, messages, tools, *, require_tool, required_tool, effort):
        config = self.config
        merged_messages = merge_adjacent_roles(anthropic_replay(messages))
        safe_system, safe_messages = trim_anthropic_cache_controls(system, merged_messages)
        payload: dict[str, Any] = {
            "model": config.model,
            "system": safe_system,
            "messages": safe_messages,
            "max_tokens": config.max_tokens,
            "temperature": config.temperature,
        }
        if effort == "off":
            payload["thinking"] = {"type": "disabled"}
        elif effort:
            payload.pop("temperature", None)
            payload["output_config"] = {"effort": effort}
        if tools:
            payload["tools"] = [
                {
                    "name": tool["name"],
                    "description": tool.get("description", ""),
                    "input_schema": tool["input_schema"],
                }
                for tool in tools
            ]
            if config.tool_choice and required_tool:
                payload["tool_choice"] = {
                    "type": "tool",
                    "name": required_tool,
                }
            elif require_tool and config.tool_choice:
                payload["tool_choice"] = {"type": "any"}
        return payload

    def _parse(self, data, response) -> ProviderResponse:
        content = [
            block
            for block in data.get("content", [])
            if isinstance(block, dict)
        ]
        tool_calls = []
        for block in content:
            if block.get("type") != "tool_use":
                continue
            raw_input = block.get("input")
            tool_calls.append(
                ToolCall(
                    str(block.get("id") or ""),
                    str(block.get("name") or ""),
                    raw_input if isinstance(raw_input, dict) else {},
                    (
                        None
                        if isinstance(raw_input, dict)
                        else "tool_arguments_must_be_object"
                    ),
                )
            )
        signed = any(block.get("type") in {"thinking", "redacted_thinking"} for block in content)
        continuation = {"anthropic": {"content": copy.deepcopy(content)}} if signed else {}
        return ProviderResponse(content, tool_calls, continuation=continuation)

    def _thinking(self, parsed: ProviderResponse) -> str:
        return anthropic_reasoning(parsed.content)
