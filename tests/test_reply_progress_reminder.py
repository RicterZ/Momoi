import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from momoi.models import ProviderResponse, ToolCall, TurnDraft
from momoi.runtime import MomoiDaemon
from momoi.runtime.agent.harness import TurnHarness
from momoi.runtime.agent.tool_batch import ToolBatchRequest, ToolBatchState
from momoi.runtime.agent.workflow import AgentWorkflow, TurnExecutionSpec
from tests.support import config


@pytest.mark.parametrize("stage,sidecar", [("owner", False), ("webhook", False), ("owner", True)])
def test_progress_reminder_counts_calls_and_resets_on_successful_reply(tmp_path, stage, sidecar):
    daemon = MomoiDaemon(config(str(tmp_path)))
    daemon.store.begin_turn("progress", stage, [])
    messages = []
    state = ToolBatchState()
    harness = TurnHarness.for_stage(stage)
    serial = 0

    async def empty(*args):
        return []

    now = 100.0

    async def batch(names, *, ok=True, paused=False, elapsed_step=3.0):
        nonlocal state, serial, now
        serial += 1
        calls = [ToolCall(f"{serial}-{index}", name,
                          {"url": "https://example.com"} if name == "web_fetch" else {})
                 for index, name in enumerate(names)]
        response = ProviderResponse([
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
            for call in calls
        ], calls)
        request = ToolBatchRequest(
            response=response, messages=messages,
            request_tools=[{"name": name} for name in {"web_fetch", "reply"}],
            tools=[], enable_tool_groups={}, current_events=[], draft=TurnDraft(),
            harness=harness, execution=TurnExecutionSpec(stage), source_event_id="",
            turn_id="progress", call_id=f"round-{serial}", round_number=serial,
            delivery_channel=daemon.channel, heartbeat_owner_event_revision=None,
            workflow=(AgentWorkflow("owner", frozenset({"phone_result"}), AsyncMock(),
                                    lambda: False, lambda: None, "") if sidecar else None), state=state, prepare_heartbeat_context=empty,
            submit_owner_context=empty, settle_owner_updates=empty,
            yield_requested=lambda: paused,
        )
        reply_result = {"ok": ok, "bubbles": ["Working on it"], "channel": daemon.channel.name}
        start_time = now
        end_time = now + elapsed_step
        now = end_time
        clock = iter([start_time, end_time])

        def fake_monotonic():
            return next(clock, end_time)

        with patch("momoi.runtime.agent.tool_batch.time.monotonic", side_effect=fake_monotonic), \
                patch.object(daemon.tool_batch.tool_executor.builtin_tools, "execute",
                             new=AsyncMock(return_value={"ok": ok, "error": None if ok else "read_failed"})), \
                patch.object(daemon.store, "committed_reply", return_value=reply_result), \
                patch.object(daemon.tool_batch.bubble_delivery, "wait_reply",
                             new=AsyncMock(return_value=reply_result)):
            result = await daemon.tool_batch.execute(request)
        state = result.state
        content = messages[-1]["content"]
        notices = [block for block in content if block.get("type") == "text"
                   and "reply_progress_reminder" in block.get("text", "")]
        assert len(result.results) == len(calls)
        assert all(block["type"] == "tool_result" for block in result.results)
        if notices:
            assert content[-1] == notices[0]
            assert "不要编造结果" in notices[0]["text"]
        return notices

    async def run():
        assert not await batch(["web_fetch", "web_fetch"])
        assert not await batch(["web_fetch"], paused=True)
        assert state.calls_since_reply == (2 if stage == "owner" and not sidecar else 0)
        notices = await batch(["web_fetch"], ok=False)
        assert bool(notices) == (stage == "owner" and not sidecar)
        assert not await batch(["web_fetch", "web_fetch"])
        assert bool(await batch(["web_fetch"])) == (stage == "owner" and not sidecar)
        # Crossing several thresholds in a parallel batch still produces one notice.
        notices = await batch(["web_fetch"] * 7)
        assert len(notices) == (1 if stage == "owner" and not sidecar else 0)
        assert not await batch(["reply"])
        assert state.calls_since_reply == 0
        assert state.since_reply_started_at is None
        assert state.last_reminder_calls == 0
        assert not await batch(["web_fetch", "web_fetch"])
        assert not await batch(["reply"], ok=False)
        assert bool(await batch(["web_fetch"])) == (stage == "owner" and not sidecar)
        assert not await batch(["web_fetch"] * 3 + ["reply"])
        assert state.calls_since_reply == 0
        rows = daemon.store._db.execute(
            "SELECT payload_json FROM turn_journal WHERE turn_id=? AND item_type='runtime_notice'",
            ("progress",),
        ).fetchall()
        assert len(rows) == (4 if stage == "owner" and not sidecar else 0)
        assert all(json.loads(row[0])["type"] == "reply_progress_reminder" for row in rows)
        assert not await batch(["web_fetch", "web_fetch"])
        assert state.calls_since_reply == (2 if stage == "owner" and not sidecar else 0)

    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_progress_reminder_waits_for_elapsed_time_on_fast_tools(tmp_path):
    daemon = MomoiDaemon(config(str(tmp_path)))
    daemon.store.begin_turn("fast-progress", "owner", [])
    messages = []
    state = ToolBatchState()
    harness = TurnHarness.for_stage("owner")
    serial = 0
    now = 50.0

    async def empty(*args):
        return []

    async def batch(names, *, elapsed_step):
        nonlocal state, serial, now
        serial += 1
        calls = [ToolCall(f"{serial}-{index}", name,
                          {"url": "https://example.com"} if name == "web_fetch" else {})
                 for index, name in enumerate(names)]
        response = ProviderResponse([
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}
            for call in calls
        ], calls)
        request = ToolBatchRequest(
            response=response, messages=messages,
            request_tools=[{"name": name} for name in {"web_fetch", "reply"}],
            tools=[], enable_tool_groups={}, current_events=[], draft=TurnDraft(),
            harness=harness, execution=TurnExecutionSpec("owner"), source_event_id="",
            turn_id="fast-progress", call_id=f"round-{serial}", round_number=serial,
            delivery_channel=daemon.channel, heartbeat_owner_event_revision=None,
            workflow=None, state=state, prepare_heartbeat_context=empty,
            submit_owner_context=empty, settle_owner_updates=empty,
            yield_requested=lambda: False,
        )
        reply_result = {"ok": True, "bubbles": ["Done"], "channel": daemon.channel.name}
        start_time = now
        end_time = now + elapsed_step
        now = end_time
        clock = iter([start_time, end_time])

        def fake_monotonic():
            return next(clock, end_time)

        with patch("momoi.runtime.agent.tool_batch.time.monotonic", side_effect=fake_monotonic), \
                patch.object(daemon.tool_batch.tool_executor.builtin_tools, "execute",
                             new=AsyncMock(return_value={"ok": True})), \
                patch.object(daemon.store, "committed_reply", return_value=reply_result), \
                patch.object(daemon.tool_batch.bubble_delivery, "wait_reply",
                             new=AsyncMock(return_value=reply_result)):
            result = await daemon.tool_batch.execute(request)
        state = result.state
        content = messages[-1]["content"]
        return [block for block in content if block.get("type") == "text"
                and "reply_progress_reminder" in block.get("text", "")]

    async def run():
        # Three fast read calls (< 5s cumulative) should not trigger a premature reminder.
        assert not await batch(["web_fetch", "web_fetch", "web_fetch"], elapsed_step=0.6)
        assert state.calls_since_reply == 3
        assert state.last_reminder_calls == 0

        # Once cumulative elapsed time crosses 5s, the next non-reply call triggers the reminder.
        notices = await batch(["web_fetch"], elapsed_step=5.0)
        assert len(notices) == 1
        assert state.calls_since_reply == 4
        assert state.last_reminder_calls == 4

        # After a successful reply, the timer and counters reset.
        assert not await batch(["reply"], elapsed_step=0.5)
        assert state.calls_since_reply == 0
        assert state.since_reply_started_at is None
        assert state.last_reminder_calls == 0

        # Another fast 3-call burst stays silent.
        assert not await batch(["web_fetch", "web_fetch", "web_fetch"], elapsed_step=0.8)
        assert state.calls_since_reply == 3

    try:
        asyncio.run(run())
    finally:
        daemon.store.close()
