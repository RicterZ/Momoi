"""Tests for Anthropic cache_control <= 4 limit and Planner/Replyer/Worker breakpoint allocation."""
import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from momoi.integrations.adapters.anthropic import (
    ANTHROPIC_MAX_CACHE_BREAKPOINTS,
    AnthropicProvider,
    anthropic_replay,
    trim_anthropic_cache_controls,
)
from momoi.integrations.models import LLMConfig
from momoi.models import AgentReply, IncomingMessage, ProviderResponse, ToolCall
from momoi.runtime import MomoiDaemon
from momoi.runtime.agent.replyer import Replyer
from momoi.storage.store import Store
from tests.support import config


def _count_cache_controls(system, messages) -> int:
    count = 0
    if isinstance(system, list):
        count += sum(
            1 for block in system if isinstance(block, dict) and "cache_control" in block
        )
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            count += sum(
                1 for block in content if isinstance(block, dict) and "cache_control" in block
            )
    return count


def _message_has_cache_control(message) -> bool:
    content = message.get("content")
    return isinstance(content, list) and any(
        isinstance(block, dict) and "cache_control" in block for block in content
    )


def test_anthropic_trim_preserves_under_limit_and_does_not_mutate_inputs():
    system = [
        {"type": "text", "text": "sys-a"},
        {"type": "text", "text": "sys-b", "cache_control": {"type": "ephemeral"}},
    ]
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "u0", "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": [{"type": "text", "text": "a0", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": [{"type": "text", "text": "u1", "cache_control": {"type": "ephemeral"}}]},
    ]
    original_system = copy.deepcopy(system)
    original_messages = copy.deepcopy(messages)

    safe_system, safe_messages = trim_anthropic_cache_controls(system, messages)
    assert _count_cache_controls(safe_system, safe_messages) == 4
    assert safe_system == original_system
    assert safe_messages == original_messages


def test_anthropic_trim_collapses_system_first_then_drops_earliest_message_breakpoints():
    system = [
        {"type": "text", "text": "s1", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "s2", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "s3", "cache_control": {"type": "ephemeral"}},
    ]
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "m1", "cache_control": {"type": "ephemeral"}}]},
        {"role": "assistant", "content": [{"type": "text", "text": "m2", "cache_control": {"type": "ephemeral"}}]},
    ]
    # 3 system + 2 message = 5 -> collapse system to last 1 -> 1 + 2 = 3 (both messages kept).
    safe_system, safe_messages = trim_anthropic_cache_controls(system, messages)
    assert _count_cache_controls(safe_system, safe_messages) == 3
    assert "cache_control" not in safe_system[0]
    assert "cache_control" not in safe_system[1]
    assert safe_system[2]["cache_control"] == {"type": "ephemeral"}
    assert all(_message_has_cache_control(m) for m in safe_messages)
    # Original inputs must not be mutated.
    assert "cache_control" in system[0]

    # 1 system + 5 message = 6 -> keep system[-1] + last 3 messages = 4.
    many_messages = [
        {"role": "user" if i % 2 == 0 else "assistant",
         "content": [{"type": "text", "text": f"m{i}", "cache_control": {"type": "ephemeral"}}]}
        for i in range(5)
    ]
    safe_system2, safe_messages2 = trim_anthropic_cache_controls(system[-1:], many_messages)
    assert _count_cache_controls(safe_system2, safe_messages2) == ANTHROPIC_MAX_CACHE_BREAKPOINTS
    assert safe_system2[0]["cache_control"] == {"type": "ephemeral"}
    assert [_message_has_cache_control(m) for m in safe_messages2] == [False, False, True, True, True]


def test_anthropic_payload_and_replay_safeguards():
    provider = AnthropicProvider(
        LLMConfig("https://api.anthropic.com", "key", "claude-test", 1024, 0, 10, 0, "anthropic")
    )
    system = [
        {"type": "text", "text": "s1", "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": "s2", "cache_control": {"type": "ephemeral"}},
    ]
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "u0", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": [{"type": "text", "text": "u1", "cache_control": {"type": "ephemeral"}}]},
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "reply", "cache_control": {"type": "ephemeral"}}],
            "provider_continuation": {
                "anthropic": {
                    "content": [
                        {"type": "thinking", "thinking": "secret", "signature": "sig"},
                        {"type": "text", "text": "reply"},
                    ]
                }
            },
        },
        {"role": "user", "content": [{"type": "text", "text": "u2", "cache_control": {"type": "ephemeral"}}]},
        {"role": "user", "content": [{"type": "text", "text": "u3", "cache_control": {"type": "ephemeral"}}]},
    ]
    replayed = anthropic_replay(messages)
    # Thinking block restored without cache_control; text block preserves cache_control.
    assert replayed[2]["content"][0]["type"] == "thinking"
    assert "cache_control" not in replayed[2]["content"][0]
    assert replayed[2]["content"][1]["cache_control"] == {"type": "ephemeral"}

    payload = provider._payload(system, messages, [], require_tool=False, required_tool=None, effort=None)
    assert _count_cache_controls(payload["system"], payload["messages"]) <= ANTHROPIC_MAX_CACHE_BREAKPOINTS
    assert "cache_control" not in payload["system"][0]
    assert payload["system"][1]["cache_control"] == {"type": "ephemeral"}


def test_system_breakpoints_unified_on_final_block(tmp_path):
    daemon = MomoiDaemon(config(str(tmp_path)))
    try:
        raw_system = daemon._system(planner=True)
        assert raw_system
        assert all("cache_control" not in block for block in raw_system)

        full_system = daemon._system_with_tool_policies(raw_system, daemon.tool_surface.conversation_specs())
        assert all("cache_control" not in block for block in full_system[:-1])
        assert full_system[-1]["cache_control"] == {"type": "ephemeral"}

        wf_system = daemon._workflow_system("workflow rules")
        assert len(wf_system) == 2
        assert "cache_control" not in wf_system[0]
        assert wf_system[1]["cache_control"] == {"type": "ephemeral"}
    finally:
        daemon.store.close()


def test_planner_4_breakpoints_and_moving_breakpoint_dedup(tmp_path):
    daemon = MomoiDaemon(config(str(tmp_path)))
    store = daemon.store
    try:
        past = IncomingMessage("past", "1", "上一轮问题", 10, 10, channel="onebot")
        store.add_event(past)
        store.begin_turn("past-turn", "owner", [past.event_id])
        store.commit_turn([past], past.text, AgentReply(["上一轮回答"]), turn_id="past-turn")
        store.append_turn_journal("past-turn", "assistant_exchange", {
            "content": "上一轮内部判断", "results": [],
        }, trust="runtime")

        current = IncomingMessage("curr", "2", "帮我查一下", 20, 20, channel="onebot")
        store.add_event(current)
        store.begin_turn("curr-turn", "owner", [current.event_id])

        captured = []
        responses = [
            ProviderResponse(
                [{"type": "tool_use", "id": "call-1", "name": "recall", "input": {"semantic": ["test"]}}],
                [ToolCall("call-1", "recall", {"semantic": ["test"]})],
            ),
            ProviderResponse(
                [{"type": "tool_use", "id": "call-2", "name": "reply", "input": {"intent": "回答"}}],
                [ToolCall("call-2", "reply", {"intent": "回答"})],
            ),
            ProviderResponse([{"type": "text", "text": "done"}], []),
        ]

        async def complete(system, messages, tools, **_kwargs):
            captured.append((copy.deepcopy(system), copy.deepcopy(messages)))
            return responses.pop(0)

        daemon.provider = SimpleNamespace(
            complete=complete, config=SimpleNamespace(api_format="anthropic")
        )
        daemon.tool_batch.replyer = SimpleNamespace(generate=AsyncMock(return_value=["好的"]))
        daemon.submit_owner_context = AsyncMock(return_value={"recall_memories": "", "recall_status": ""})
        daemon.bubble_delivery.send_reply = AsyncMock(
            return_value=SimpleNamespace(result={"ok": True, "bubbles": ["好的"]}, bubbles=["好的"])
        )

        asyncio.run(daemon._complete_batch([current], "curr-turn"))

        assert len(captured) >= 2
        # Round 1: bp1=system[-1], bp2=user[1], bp3=history[-1], bp4=current_input
        sys1, msgs1 = captured[0]
        assert _count_cache_controls(sys1, msgs1) == 4
        assert not _message_has_cache_control(msgs1[0])  # user[0] has no breakpoint
        assert _message_has_cache_control(msgs1[1])      # user[1] has bp2
        assert _message_has_cache_control(msgs1[-2])     # history[-1] has bp3
        assert _message_has_cache_control(msgs1[-1])     # current input has bp4

        # Round 2: moving breakpoint moved from current_input to tool_result; total stays 4.
        sys2, msgs2 = captured[1]
        assert _count_cache_controls(sys2, msgs2) == 4
        assert not _message_has_cache_control(msgs2[0])
        assert _message_has_cache_control(msgs2[1])
        assert _message_has_cache_control(msgs2[len(msgs1) - 2])   # history[-1] still has bp3
        assert not _message_has_cache_control(msgs2[len(msgs1) - 1])  # old current_input stripped
        assert _message_has_cache_control(msgs2[-1])               # new tool_result has bp4
    finally:
        store.close()


def test_replyer_breakpoints_and_qq_poke_moving_breakpoint(tmp_path):
    store = Store(tmp_path / "replyer.sqlite3")
    try:
        past = IncomingMessage("p1", "1", "早安", 10, 10, channel="onebot")
        store.add_event(past)
        store.begin_turn("t1", "owner", [past.event_id])
        store.commit_turn([past], past.text, AgentReply(["早呀"]), turn_id="t1", target_channel="onebot")
        outbox_id = store._db.execute("SELECT id FROM outbox").fetchone()["id"]
        store.mark_sent(outbox_id)

        curr = IncomingMessage("p2", "2", "戳我一下", 20, 20, channel="onebot")
        store.add_event(curr)
        store.begin_turn("t2", "owner", [curr.event_id])

        captured = []
        responses = [
            ProviderResponse(
                [{"type": "tool_use", "id": "poke-1", "name": "qq_poke", "input": {}}],
                [ToolCall("poke-1", "qq_poke", {})],
            ),
            ProviderResponse([{"type": "text", "text": "戳啦"}], []),
        ]

        async def complete(system, messages, tools):
            captured.append((copy.deepcopy(system), copy.deepcopy(messages)))
            return responses.pop(0)

        cfg = SimpleNamespace(soul_prompt_path=None, soul_prompt="Soul", timezone="UTC", thinking_stages={})
        channel = SimpleNamespace(
            name="onebot",
            content_blocks=lambda _: [],
            poke_owner=AsyncMock(),
            message_current=lambda _: True,
        )
        request = SimpleNamespace(turn_id="t2", round_number=1, delivery_channel=channel, current_events=[curr])

        bubbles = asyncio.run(
            Replyer(cfg, store, SimpleNamespace(complete=complete)).generate(
                ToolCall("r1", "reply", {"intent": "戳一下用户"}), request
            )
        )
        assert bubbles == ["戳啦"]
        assert len(captured) == 2

        # Round 1: bp1=system[-1], bp2=memory_prefix (user[0]), bp3=dialogue[-1], bp4=target
        sys1, msgs1 = captured[0]
        assert isinstance(sys1, list) and sys1[-1]["cache_control"] == {"type": "ephemeral"}
        assert _count_cache_controls(sys1, msgs1) == 4
        assert _message_has_cache_control(msgs1[0])   # memory_prefix
        assert _message_has_cache_control(msgs1[-2])  # visible_dialogue[-1]
        assert _message_has_cache_control(msgs1[-1])  # target

        # Round 2: moving breakpoint moved from target to qq_poke tool_result; total stays 4.
        sys2, msgs2 = captured[1]
        assert _count_cache_controls(sys2, msgs2) == 4
        assert _message_has_cache_control(msgs2[0])
        assert _message_has_cache_control(msgs2[len(msgs1) - 2])      # visible_dialogue[-1]
        assert not _message_has_cache_control(msgs2[len(msgs1) - 1])  # target stripped
        assert _message_has_cache_control(msgs2[-1])                  # qq_poke tool_result
    finally:
        store.close()


def test_worker_moving_breakpoint_across_tool_rounds(tmp_path):
    daemon = MomoiDaemon(config(str(tmp_path)))
    try:
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        daemon.store.create_subagent_task("turn", channel, "测试任务", "执行两轮工具")

        captured = []
        responses = [
            ProviderResponse(
                [{"type": "tool_use", "id": "w1", "name": "subagent_report", "input": {"progress": "第一步完成"}}],
                [ToolCall("w1", "subagent_report", {"progress": "第一步完成"})],
            ),
            ProviderResponse(
                [{"type": "tool_use", "id": "w2", "name": "subagent_finish",
                  "input": {"outcome": "succeeded", "summary": "全部完成", "output_refs": []}}],
                [ToolCall("w2", "subagent_finish", {"outcome": "succeeded", "summary": "全部完成", "output_refs": []})],
            ),
        ]

        async def complete(system, messages, *_args, **_kwargs):
            captured.append((copy.deepcopy(system), copy.deepcopy(messages)))
            return responses.pop(0)

        daemon.provider = SimpleNamespace(
            complete=complete, config=SimpleNamespace(api_format="anthropic")
        )
        asyncio.run(daemon._run_subagent_task(daemon.store.claim_subagent_task()))

        assert len(captured) == 2
        # Round 1: bp1=system, bp2=<task>
        sys1, msgs1 = captured[0]
        assert _count_cache_controls(sys1, msgs1) == 2
        assert _message_has_cache_control(msgs1[0])

        # Round 2: bp1=system, bp2=tool_result (<task> stripped)
        sys2, msgs2 = captured[1]
        assert _count_cache_controls(sys2, msgs2) == 2
        assert not _message_has_cache_control(msgs2[0])
        assert _message_has_cache_control(msgs2[-1])
    finally:
        daemon.store.close()
