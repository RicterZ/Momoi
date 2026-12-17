import asyncio
import copy
import json
import sqlite3
import time
from dataclasses import replace
from importlib.resources import files
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree

import pytest

from momoi.channel.onebot import OneBotConfig
from momoi.config.models import AppConfig, CurrentStateConfig
from momoi.integrations.models import LLMConfig
from momoi.models import (
    IncomingMessage,
    ProviderResponse,
    ToolCall,
    TurnDraft,
)
from momoi.runtime import MomoiDaemon
from momoi.runtime.agent import TurnExecutionSpec
from momoi.runtime.agent.harness import TURN_HARNESS_SPECS
from momoi.runtime.tool_contracts.context import RECALL_TOOL_SPEC
from momoi.runtime.jobs import AutonomousJob
from momoi.runtime.tool_contracts.current_state import current_state_finish_spec
from momoi.storage import Store
from momoi.storage.memory.current_state import SlotInput
from momoi.storage.memory.current_state_contract import CURRENT_STATE_TRIGGER_STAGES
from momoi.storage.memory.current_state_tasks import (
    CURRENT_STATE_BATCH_SIZE,
    CURRENT_STATE_FULL_IDLE_SECONDS,
    CURRENT_STATE_PARTIAL_IDLE_SECONDS,
)
from momoi.storage.core.migrations import MIGRATIONS, _add_current_state_workflow
from momoi.tools.contracts.memory import MEMORY_TOOL_SPECS
from tests.support import provider_catalog


@pytest.fixture
def daemon(tmp_path):
    value = MomoiDaemon(
        AppConfig(
            providers=provider_catalog(
                LLMConfig("http://127.0.0.1", "test", "test", 1000, 0, 1, 0)
            ),
            channel=OneBotConfig("ws://127.0.0.1", "20000", 1, 60, 30, 30, 20),
            system_prompt="test",
            database=tmp_path / "test.sqlite3",
            transcript_turns_min=4,
            transcript_turns_max=4,
            episode_unsummarized_tail_turns=2,
            memory_results=6,
            log_level="INFO",
        )
    )
    yield value
    value.store.close()


def response(call):
    return ProviderResponse(
        [
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.name,
                "input": call.arguments,
            }
        ],
        [call],
    )


def finish(arguments=None):
    return response(
        ToolCall(
            "state-finish",
            "current_state_finish",
            arguments if arguments is not None else {"add": [], "delete": []},
        )
    )


def task_row(store, source="source"):
    row = store._db.execute(
        "SELECT * FROM current_state_tasks WHERE source_turn_id=?", (source,)
    ).fetchone()
    return dict(row) if row else None


def pending_state_source(store):
    status = store.current_state_batch_status()
    return str(status["source_turn_id"]) if status else None


def stage(store, source="source", kind="owner", *, commit=True):
    store.begin_turn(source, kind, [])
    messages = [
        {"role": "user", "content": "HISTORICAL"},
        {"role": "user", "content": "CURRENT_INPUT"},
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "work",
                    "name": "curl",
                    "input": {"url": "https://example.com"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "work",
                    "content": "TOOL_EVIDENCE",
                }
            ],
        },
        {
            "role": "assistant",
            "content": [
                {"type": "tool_use", "id": "end", "name": "end_turn", "input": {}}
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "end", "content": '{"ok":true}'}
            ],
        },
    ]
    system = [{"type": "text", "text": "ORIGINAL_SYSTEM"}]
    tools = [
        {
            "name": "mcp__test__lookup",
            "description": "Enabled MCP tool",
            "input_schema": {"type": "object"},
        },
        current_state_finish_spec(),
        {
            "name": "end_turn",
            "description": "Original stage contract",
            "input_schema": {"type": "object"},
        },
    ]
    assert store.stage_current_state_task(source, kind, system, tools)
    if commit:
        store.complete_background_turn(source)
    return system, messages


def _content_text(content):
    if isinstance(content, list):
        return "".join(str(block.get("text", "")) for block in content if isinstance(block, dict))
    return str(content)


@pytest.mark.parametrize("kind", sorted(CURRENT_STATE_TRIGGER_STAGES))
def test_completion_captures_tool_surface_and_waits_for_commit(daemon, kind):
    source = "source"
    daemon.store.begin_turn(source, kind, [])
    calls = []
    if kind == "owner":
        calls.append(
            response(
                ToolCall(
                    "recall",
                    "recall",
                    {"semantic": ["用户的日常习惯"]},
                )
            )
        )
    if kind == "heartbeat":
        calls.extend(
            [
                response(
                    ToolCall(
                        "begin",
                        "heartbeat_begin",
                        {
                            "choice": "custom", "activity": "rest",
                        },
                    )
                ),
                response(
                    ToolCall(
                        "activity",
                        "heartbeat_activity",
                        {"activity": "rest", "result": "", "next_check_minutes": 30, "reason": "rest"},
                    )
                ),
            ]
        )
    if kind == "goal":
        calls.append(response(ToolCall("review", "goal_review", {"status": "done", "result": "done"})))
        daemon.agenda_tools.finish_review = lambda *args: {"ok": True}
    calls.append(ProviderResponse([], []))
    systems = []
    surfaces = []
    request_chains = []

    async def complete(system, messages, tools, **kwargs):
        systems.append(copy.deepcopy(system))
        surfaces.append(copy.deepcopy(tools))
        request_chains.append(copy.deepcopy(messages))
        assert calls, str(messages[-1])
        return calls.pop(0)

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    messages = [
        {"role": "user", "content": "history"},
        {"role": "user", "content": "current"},
    ]
    asyncio.run(
        daemon._run_tool_loop(
            [{"type": "text", "text": "system"}],
            messages,
            daemon.tool_surface.conversation_specs(),
            [IncomingMessage("event", "event", "current", time.time(), time.time())]
            if kind == "owner"
            else [],
            TurnDraft(),
            execution=TurnExecutionSpec(
                kind,
                goal_id="goal" if kind == "goal" else None,
                permitted_tools=daemon.tool_surface.permitted_names(kind),
            ),
            source_event_id="event",
            turn_id=source,
            delivery_channel=daemon.channel,
        )
    )
    row = task_row(daemon.store)
    assert row["state"] == "staged"
    payload = json.loads(row["payload_json"])
    assert set(payload) == {"system", "tools"}
    assert payload["system"] == systems[-1]
    assert payload["tools"] == surfaces[-1]
    assert "current_state_finish" in {tool["name"] for tool in surfaces[0]}
    assert pending_state_source(daemon.store) is None
    daemon.store.complete_background_turn(source)
    assert pending_state_source(daemon.store) == source
    assert task_row(daemon.store)["state"] == "pending"

    async def maintain(system, messages, tools, **kwargs):
        assert tools == surfaces[-1]
        assert system == daemon._system_with_tool_policies(daemon._system(planner=True), tools)
        root = ElementTree.fromstring("<request>" + _content_text(messages[-1]["content"]) + "</request>")
        assert root.find("source_evidence/turn").attrib == {
            "id": "T-1", "evidence": "none",
        }
        return finish()

    daemon.provider.complete = maintain
    asyncio.run(daemon._complete_current_state_task(source))
    assert task_row(daemon.store)["state"] == "completed"


def test_other_stages_never_schedule_state_maintenance(daemon):
    for kind in sorted(set(TURN_HARNESS_SPECS) - CURRENT_STATE_TRIGGER_STAGES):
        with pytest.raises(ValueError, match="source_not_allowed"):
            daemon.store.stage_current_state_task("none", kind, [], [])
        assert task_row(daemon.store) is None


def test_commit_rollback_cancel_and_delete_never_leave_runnable_task(daemon):
    stage(daemon.store, commit=False)
    with pytest.raises(RuntimeError):
        with daemon.store._db:
            daemon.store._db.execute(
                "UPDATE turns SET state='completed' WHERE id='source'"
            )
            raise RuntimeError("commit failed")
    assert task_row(daemon.store)["state"] == "staged"
    assert pending_state_source(daemon.store) is None
    daemon.store.cancel_turn("source")
    assert task_row(daemon.store) is None
    stage(daemon.store, "delete-me")
    with daemon.store._db:
        daemon.store._db.execute("DELETE FROM turns WHERE id='delete-me'")
    assert task_row(daemon.store, "delete-me") is None


def test_maintenance_uses_live_public_prefix_without_replaying_source_chain(daemon):
    original_system, _ = stage(daemon.store)
    original_tools = daemon.tool_surface.conversation_specs()
    before = [tuple(row) for row in daemon.store._db.execute("SELECT * FROM messages")]
    requests = []

    async def complete(system, messages, tools, **kwargs):
        requests.append(copy.deepcopy(messages))
        assert system == daemon._system_with_tool_policies(daemon._system(planner=True), tools)
        assert system != original_system
        assert len(messages) >= 2
        evidence = ElementTree.fromstring("<request>" + _content_text(messages[-1]["content"]) + "</request>")
        assert evidence.find("source_evidence/turn").attrib == {
            "id": "T-1", "evidence": "none",
        }
        assert messages[-1]["role"] == "user"
        root = ElementTree.fromstring(
            "<request>" + _content_text(messages[-1]["content"]) + "</request>"
        )
        assert [node.tag for node in root] == [
            "pending_turns",
            "source_evidence",
            "current_state",
            "self_state",
            "state_update_contract",
        ]
        assert [node.attrib for node in root.findall("pending_turns/turn")] == [{"id": "T-1"}]
        assert root.find("self_state").text.strip()
        assert root.find("current_state").findall("slot") == []
        assert root.find("state_update_contract").text.strip()
        assert tools == original_tools
        return finish()

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    with patch.object(
        daemon.model_round.context_window,
        "fit",
        wraps=daemon.model_round.context_window.fit,
    ):
        asyncio.run(daemon._complete_current_state_task("source"))
    assert len(requests) == 1
    assert task_row(daemon.store)["state"] == "completed"
    assert task_row(daemon.store)["payload_json"] is None
    assert daemon.store.current_state.snapshot().slots == ()
    assert [
        tuple(row) for row in daemon.store._db.execute("SELECT * FROM messages")
    ] == before
    assert (
        daemon.store._db.execute("SELECT COUNT(*) FROM current_state_tasks").fetchone()[
            0
        ]
        == 1
    )
    child = task_row(daemon.store)["maintenance_turn_id"]
    assert daemon.store.turn_workflow_kind(child) == "current_state_maintenance"
    assert daemon.store.turn_usage(child)["llm_calls"] == 1
    assert pending_state_source(daemon.store) is None
    asyncio.run(daemon._complete_current_state_task("source"))
    assert len(requests) == 1


def test_current_state_can_recall_source_owner_habit(daemon):
    store = daemon.store
    event = IncomingMessage("nap-event", "nap-message", "现在睡午觉", 100.0, 100.0)
    store.add_event(event)
    store.begin_turn("nap-source", "owner", [event.event_id])
    assert store.stage_current_state_task(
        "nap-source", "owner", [{"type": "text", "text": "SYSTEM"}],
        [copy.deepcopy(RECALL_TOOL_SPEC), current_state_finish_spec()],
    )
    with store._db:
        store._db.execute(
            """INSERT INTO messages
               (turn_id,role,content,created_at,source_event_ids_json,delivery_state)
               VALUES ('nap-source','user','现在睡午觉',100.0,'["nap-event"]','delivered')"""
        )
    store.complete_background_turn("nap-source")

    daemon.submit_owner_context = AsyncMock(return_value={
        "memory_records": [{"id": 1, "kind": "profile", "key": "nap.duration", "content": "午睡通常约一小时"}],
        "recall_status": {"queries": [{"semantic": "午睡时长", "keywords": [], "hits": ["memory"]}],
                          "skipped_units": []},
        "reflection_records": [],
        "episode_records": [],
    })
    calls = [
        response(ToolCall("lookup", "recall", {"semantic": ["午睡时长"]})),
        finish(),
    ]

    async def complete(_system, messages, _tools, **kwargs):
        if len(calls) == 1:
            assert "午睡通常约一小时" in str(messages)
        return calls.pop(0)

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    asyncio.run(daemon._complete_current_state_task("nap-source"))
    daemon.submit_owner_context.assert_awaited_once()
    assert [item.event_id for item in daemon.submit_owner_context.await_args.args[0]] == [event.event_id]
    assert task_row(store, "nap-source")["state"] == "completed"


def test_invalid_ttl_is_repaired_without_partial_changes(daemon):
    stage(daemon.store)
    with daemon.store._db:
        daemon.store._db.execute(
            "INSERT INTO messages(turn_id,role,content,created_at,source_event_ids_json) VALUES ('source','user','I am busy',?,'[]')",
            (time.time(),),
        )
    count = 0

    async def complete(_system, messages, _tools, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            assert "ttl_seconds" in str(messages[-1])
            assert "invalid_tool_arguments" in str(messages[-1])
            assert daemon.store.current_state.snapshot().revision == 0
        return finish(
            {
                "delete": [],
                "add": [
                    {
                        "subject": "owner",
                        "key": "availability",
                        "value": "busy",
                        "status": "observed", "source_turn": "T-1",
                        "source_id": "message:" + str(daemon.store._db.execute("SELECT id FROM messages WHERE turn_id='source'").fetchone()[0]),
                        "source": "I am busy", "uncertainty": "",
                        "ttl_seconds": 172801 if count == 1 else 60,
                    }
                ],
            }
        )

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    asyncio.run(daemon._complete_current_state_task("source"))
    assert count == 2
    assert task_row(daemon.store)["state"] == "completed"


@pytest.mark.parametrize(
    "failure", ["provider", "timeout", "cancel", "source_deleted", "conflict"]
)
def test_failed_maintenance_preserves_source_and_retries_without_overwriting(
    daemon, failure
):
    stage(daemon.store)
    with daemon.store._db:
        daemon.store._db.execute(
            "INSERT INTO messages(turn_id,role,content,created_at,source_event_ids_json) VALUES ('source','user','I am busy',?,'[]')",
            (time.time(),),
        )

    async def complete(*args, **kwargs):
        if failure == "provider":
            raise RuntimeError("provider failed")
        if failure in {"timeout", "cancel"}:
            if failure == "cancel":
                raise asyncio.CancelledError
            await asyncio.sleep(1)
        if failure == "source_deleted":
            with daemon.store._db:
                daemon.store._db.execute("DELETE FROM turns WHERE id='source'")
        if failure == "conflict":
            daemon.store.current_state.apply(
                add=[SlotInput("owner", "location", "home", 60)],
                source_turn_id="other",
                operation_id="other",
                expected_revision=0,
            )
        return finish(
            {
                "delete": [],
                "add": [
                    {
                        "subject": "owner",
                        "key": "availability",
                        "value": "busy",
                        "status": "observed", "source_turn": "T-1",
                        "source_id": "message:" + str(daemon.store._db.execute("SELECT id FROM messages WHERE turn_id='source'").fetchone()[0]),
                        "source": "I am busy", "uncertainty": "",
                        "ttl_seconds": 60,
                    }
                ],
            }
        )

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    daemon.config = replace(
        daemon.config, current_state=CurrentStateConfig(max_seconds=0.02)
    )
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(daemon._complete_current_state_task("source"))
    else:
        asyncio.run(daemon._complete_current_state_task("source"))
    assert not any(
        slot.key == "availability"
        for slot in daemon.store.current_state.snapshot().slots
    )
    if failure == "source_deleted":
        assert task_row(daemon.store) is None
    else:
        assert task_row(daemon.store)["state"] == "pending"
        assert (
            daemon.store._db.execute(
                "SELECT state FROM turns WHERE id='source'"
            ).fetchone()[0]
            == "completed"
        )
        if failure != "cancel":
            assert daemon.store.current_state_batch_status()["retry_at"] > time.time()


def test_restart_recovers_in_order_and_does_not_reapply_committed_changes(daemon):
    stage(daemon.store)
    stage(daemon.store, "second")
    claimed = daemon.store.claim_current_state_batch("source")
    assert claimed["source_turn_ids"] == ["source", "second"]
    assert daemon.store.current_state_batch_status() is None
    assert daemon.store.claim_current_state_batch("second") is None
    daemon.store.current_state.apply_arguments(
        {"add": [], "delete": []},
        source_turn_id="second",
        operation_id=f"current-state:{claimed['turn_id']}",
        expected_revision=0,
    )
    daemon.store.recover_current_state_tasks()
    assert pending_state_source(daemon.store) == "source"
    assert daemon.store.claim_current_state_batch("source") is None
    assert task_row(daemon.store)["state"] == "completed"
    assert task_row(daemon.store, "second")["state"] == "completed"
    assert (
        daemon.store._db.execute(
            "SELECT state FROM turns WHERE id=?", (claimed["turn_id"],)
        ).fetchone()[0]
        == "completed"
    )
    assert daemon.store.current_state.snapshot().revision == 1
    assert pending_state_source(daemon.store) is None


def test_owner_input_precedes_already_queued_state_maintenance(daemon):
    stage(daemon.store)
    daemon.autonomous.put_nowait(AutonomousJob.current_state("source"))
    event = IncomingMessage("new", "new", "hello", time.time(), time.time())
    daemon.incoming.put_nowait(event)
    assert asyncio.run(daemon._next_work()) == ("owner", event)
    stop = IncomingMessage("stop", "stop", "/stop", time.time(), time.time())
    daemon.incoming.put_nowait(stop)
    assert asyncio.run(daemon._next_work()) == ("owner", stop)


def test_actual_old_schema_upgrade_preserves_foreign_keys_and_supports_new_stage(
    tmp_path,
):
    path = tmp_path / "old.sqlite3"
    schema = files("momoi").joinpath("storage/core/schema.sql").read_text()
    schema = schema.replace(", 'current_state_maintenance'", "")
    db = sqlite3.connect(path)
    db.executescript(schema)
    db.execute(f"PRAGMA user_version={MIGRATIONS.index(_add_current_state_workflow)}")
    db.execute(
        "INSERT INTO turns(id,kind,workflow_kind,source_ids_json,state,started_at,updated_at) VALUES ('old','owner','owner','[]','completed',1,1)"
    )
    db.commit()
    db.close()
    store = Store(path)
    try:
        assert store.turn_workflow_kind("old") == "owner"
        stage(store)
        task = store.claim_current_state_batch("source")
        assert store.turn_workflow_kind(task["turn_id"]) == "current_state_maintenance"
        assert store._db.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        store.close()


@pytest.mark.parametrize(
    "count,quiet_seconds,ready",
    [
        (CURRENT_STATE_BATCH_SIZE, CURRENT_STATE_FULL_IDLE_SECONDS - 1, False),
        (CURRENT_STATE_BATCH_SIZE, CURRENT_STATE_FULL_IDLE_SECONDS, True),
        (1, CURRENT_STATE_PARTIAL_IDLE_SECONDS - 1, False),
        (1, CURRENT_STATE_PARTIAL_IDLE_SECONDS, True),
    ],
)
def test_state_batch_uses_full_and_partial_idle_thresholds(
    daemon, count, quiet_seconds, ready
):
    for index in range(count):
        stage(daemon.store, f"source-{index}")

    async def check():
        daemon._last_owner_activity_at = (
            asyncio.get_running_loop().time() - quiet_seconds
        )
        assert daemon._current_state_batch_ready() is ready

    asyncio.run(check())


def test_state_batch_uses_committed_transcript_including_turns_outside_window(daemon):
    count = 8
    for index in range(count):
        stage(daemon.store, f"source-{index}")
        with daemon.store._db:
            daemon.store._db.execute(
                "INSERT INTO messages(turn_id,role,content,created_at,delivery_state,source_event_ids_json) "
                "VALUES (?,'user',?,?,'delivered','[]')",
                (f"source-{index}", f"CURRENT-{index}", time.time()),
            )

    calls = 0

    async def complete(_system, messages, _tools, **kwargs):
        nonlocal calls
        calls += 1
        rendered = str(messages)
        for index in range(count):
            # Pending provenance repeats exact sources that are also retained
            # in the canonical transcript; neither copy may be silently lost.
            copies_in_history = str(messages[:-1]).count(f"CURRENT-{index}")
            assert rendered.count(f"CURRENT-{index}") == 1 + copies_in_history
            assert _content_text(messages[-1]["content"]).count(f"CURRENT-{index}") == 1
        root = ElementTree.fromstring(
            "<request>" + _content_text(messages[-1]["content"]) + "</request>"
        )
        assert [node.attrib["id"] for node in root.findall("pending_turns/turn")] == [
            f"T-{index + 1}" for index in range(count)
        ]
        bubbles = root.findall("source_evidence/source")
        assert [bubble.attrib["turn"] for bubble in bubbles] == [
            f"T-{index + 1}" for index in range(count)
        ]
        assert "CURRENT_INPUT" not in rendered
        assert "TOOL_EVIDENCE" not in rendered
        return finish()

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    asyncio.run(daemon._complete_current_state_task("source-0"))

    assert calls == 1
    assert all(
        task_row(daemon.store, f"source-{index}")["state"] == "completed"
        for index in range(count)
    )


def test_state_batch_includes_turns_arriving_after_threshold(daemon):
    count = 8
    for index in range(CURRENT_STATE_BATCH_SIZE):
        stage(daemon.store, f"source-{index}")

    calls = []

    async def complete(_system, messages, _tools, **_kwargs):
        calls.append(copy.deepcopy(messages))
        root = ElementTree.fromstring(
            "<request>" + _content_text(messages[-1]["content"]) + "</request>"
        )
        assert [node.attrib["id"] for node in root.findall("pending_turns/turn")] == [
            f"T-{index + 1}" for index in range(count)
        ]
        return finish()

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )

    async def run():
        loop = asyncio.get_running_loop()
        daemon._last_owner_activity_at = (
            loop.time() - CURRENT_STATE_FULL_IDLE_SECONDS
        )
        assert daemon._current_state_batch_ready()
        # Additional completed Turns before execution belong to the same claim.
        for index in range(CURRENT_STATE_BATCH_SIZE, count):
            stage(daemon.store, f"source-{index}")
        await daemon._complete_current_state_task("source-0")

        assert daemon.store.current_state_batch_status() is None
        assert not daemon._current_state_batch_ready()
        rows = [task_row(daemon.store, f"source-{index}") for index in range(count)]
        assert all(row["state"] == "completed" for row in rows)
        assert len({row["maintenance_turn_id"] for row in rows}) == 1

    asyncio.run(run())
    assert len(calls) == 1


def test_retry_uses_latest_snapshot_and_then_advances_queue(daemon):
    stage(daemon.store)
    stage(daemon.store, "second")
    claimed = daemon.store.claim_current_state_batch("source")
    daemon.store.release_current_state_batch(
        claimed["source_turn_ids"], claimed["turn_id"], "provider"
    )
    assert daemon.store.current_state_batch_status()["retry_at"] > time.time()
    daemon.store.current_state.apply(
        add=[SlotInput("owner", "location", "home", 60)],
        source_turn_id="newer",
        operation_id="newer",
        expected_revision=0,
    )
    with daemon.store._db:
        daemon.store._db.execute(
            "UPDATE current_state_tasks SET retry_at=0"
        )

    async def complete(_system, messages, _tools, **kwargs):
        assert "<value>home</value>" in _content_text(messages[-1]["content"])
        return finish()

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    asyncio.run(daemon._complete_current_state_task("source"))
    assert task_row(daemon.store)["attempts"] == 2
    assert task_row(daemon.store)["state"] == "completed"
    assert task_row(daemon.store, "second")["state"] == "completed"
    assert pending_state_source(daemon.store) is None


def test_maintenance_can_queue_memory_operation(daemon):
    store = daemon.store
    event = IncomingMessage("evt-1", "m1", "今天打车上班，淋了雨", 100.0, 100.0)
    store.add_event(event)
    memory_operation_spec = next(
        spec for spec in MEMORY_TOOL_SPECS if spec["name"] == "memory_operation"
    )
    store.begin_turn("source", "owner", ["evt-1"])
    assert store.stage_current_state_task(
        "source",
        "owner",
        [{"type": "text", "text": "ORIGINAL_SYSTEM"}],
        [current_state_finish_spec(), memory_operation_spec],
    )
    with store._db:
        store._db.execute(
            """INSERT INTO messages
               (turn_id, role, content, created_at, source_event_ids_json, delivery_state)
               VALUES ('source', 'user', '今天打车上班，淋了雨', 100.0, '["evt-1"]',
                       'delivered')"""
        )
    store.complete_background_turn("source")

    calls = [
        response(
            ToolCall(
                "memop",
                "memory_operation",
                {
                    "type": "add",
                    "content": "老师今天打车上班",
                    "evidence": "今天打车上班",
                },
            )
        ),
        finish(),
    ]

    async def complete(_system, _messages, _tools, **kwargs):
        return calls.pop(0)

    daemon.provider = SimpleNamespace(
        complete=complete, config=SimpleNamespace(api_format="anthropic")
    )
    asyncio.run(daemon._complete_current_state_task("source"))

    assert task_row(daemon.store)["state"] == "completed"
    batch = daemon.store._db.execute(
        "SELECT * FROM memory_operation_batches"
    ).fetchone()
    assert batch is not None
    operations = json.loads(batch["operations_json"])
    assert [item["content"] for item in operations] == ["老师今天打车上班"]
    assert operations[0]["event_id"] == "evt-1"
    assert batch["id"] == task_row(daemon.store)["maintenance_turn_id"]
    # The queued conversation is a pre-loop transcript snapshot: none of the
    # maintenance Turn's own tool calls may leak in, or providers reject the
    # review request for an unanswered tool_call.
    conversation = json.loads(batch["conversation_json"])
    for message in conversation:
        content = message.get("content")
        if isinstance(content, list):
            assert not any(
                isinstance(block, dict) and block.get("type") == "tool_use"
                for block in content
            )


@pytest.mark.parametrize("compact", [False, True])
def test_maintenance_provider_receives_canonical_prefix_and_live_tools(daemon, compact):
    stage(daemon.store)
    with daemon.store._db:
        daemon.store._db.execute(
            "INSERT INTO messages(turn_id,role,content,created_at,source_event_ids_json) "
            "VALUES ('source','user','真实历史',?,'[]')", (time.time(),)
        )
    daemon.store.append_turn_journal("source", "assistant_exchange", {
        "content": [{"type": "tool_use", "id": "lookup", "name": "recall", "input": {}}],
        "results": [{"type": "tool_result", "tool_use_id": "lookup", "content": "历史 recall 原文"}],
    }, trust="runtime")
    batch = daemon.store.claim_current_state_batch("source")
    canonical = daemon.shared_turn_context(batch["turn_id"])["messages"]
    assert "历史 recall 原文" in str(canonical)
    tools = daemon.tool_surface.conversation_specs() + [{
        "name": "mcp__new__lookup", "description": "Enabled after enqueue",
        "input_schema": {"type": "object", "properties": {}},
    }]
    expected_system = daemon._system_with_tool_policies(daemon._system(planner=True), tools)
    seen = []
    if compact:
        daemon.model_round.context_window.config = replace(
            daemon.config, context_compaction_ratio=0.000001
        )

    async def complete(system, messages, request_tools, **kwargs):
        assert system == expected_system
        assert request_tools == tools
        assert messages[:-1] == (canonical[:2] if compact else canonical)
        tail = _content_text(messages[-1]["content"])
        assert "<source_evidence>" in tail
        assert "真实历史" in tail
        assert "<state_update_contract>" in tail
        assert all("<source_evidence>" not in str(message) for message in messages[:-1])
        seen.append(True)
        return finish()

    daemon.provider = SimpleNamespace(complete=complete, config=SimpleNamespace(api_format="anthropic"))
    with patch.object(daemon.tool_surface, "conversation_specs", return_value=tools):
        asyncio.run(daemon._run_current_state_task(batch))
    assert seen == [True]


def test_large_evidence_batch_splits_without_losing_pending_turns(daemon):
    for index in range(3):
        stage(daemon.store, f"source-{index}")
        with daemon.store._db:
            daemon.store._db.execute(
                "INSERT INTO messages(turn_id,role,content,created_at,source_event_ids_json) "
                "VALUES (?,'user',?,?,'[]')",
                (f"source-{index}", "原文" * 1000, time.time()),
            )
    for index in range(3):
        batch = daemon.store.claim_current_state_batch(f"source-{index}", max_source_chars=1000)
        assert batch["source_turn_ids"] == [f"source-{index}"]
        rows = daemon.store.conversation_messages_for_turns(batch["source_turn_ids"])
        assert rows[0]["content"] == "原文" * 1000
        daemon.store.finish_current_state_batch(batch["source_turn_ids"], batch["turn_id"])
    assert pending_state_source(daemon.store) is None


def test_maintenance_injects_related_recall_memories_and_allows_targeted_operation(daemon):
    now = time.time()
    seed_event = IncomingMessage("seed:trip", "seed", "用户目前正在东京出差。", now - 86400, now - 86400)
    daemon.store.add_event(seed_event)
    citation = {"event_id": seed_event.event_id, "quote": seed_event.text}
    trip_id = daemon.store.memories.repository.write(
        {
            "kind": "cross_event_state",
            "key": "tokyo_trip",
            "content": "用户目前正在东京出差。",
            "activation": "recall",
            "expires_at": None,
            "meta": {"tags": ["travel"], "triggers": [], "scope": ""},
        },
        [],
        citation,
        [citation],
        now=now - 86400,
    )
    always_id = daemon.store.memories.repository.write(
        {
            "kind": "preference",
            "key": "always_note",
            "content": "出差时也保持简短称呼。",
            "activation": "always",
            "expires_at": None,
            "meta": {"tags": [], "triggers": [], "scope": ""},
        },
        [],
        citation,
        [citation],
        now=now - 86400,
    )
    ev = IncomingMessage("owner:trip-end", "source", "刚落地，终于出差回来了。", now, now)
    daemon.store.add_event(ev)
    stage(daemon.store)
    with daemon.store._db:
        daemon.store._db.execute(
            "INSERT INTO messages(turn_id,role,content,created_at,source_event_ids_json) "
            "VALUES ('source','user',?,?,?)",
            (ev.text, now, json.dumps([ev.event_id])),
        )
    batch = daemon.store.claim_current_state_batch("source")
    rounds = 0

    async def complete(system, messages, request_tools, **kwargs):
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            tail = _content_text(messages[-1]["content"])
            assert "<related_memories>" in tail
            assert f'id="{trip_id}"' in tail
            assert "用户目前正在东京出差。" in tail
            assert f'id="{always_id}"' not in tail
            assert all("<related_memories>" not in str(m) for m in messages[:-1])
            return response(
                ToolCall(
                    "op-forget",
                    "memory_operation",
                    {
                        "type": "forget",
                        "scope": "memory",
                        "target_id": trip_id,
                        "content": "用户出差已结束。",
                        "evidence": "终于出差回来了。",
                    },
                )
            )
        return finish()

    daemon.provider = SimpleNamespace(complete=complete, config=SimpleNamespace(api_format="anthropic"))
    asyncio.run(daemon._run_current_state_task(batch))
    op_batch_id = daemon.store.pending_memory_operation()
    assert op_batch_id is not None
    op_batch = daemon.store.claim_memory_operation(op_batch_id)
    assert op_batch["operations"][0]["type"] == "forget"
    assert op_batch["operations"][0]["target_id"] == trip_id


def test_maintenance_omits_related_memories_for_unrelated_chitchat(daemon):
    now = time.time()
    seed_event = IncomingMessage("seed:cat", "seed", "用户养了一只叫咪咪的布偶猫。", now - 86400, now - 86400)
    daemon.store.add_event(seed_event)
    citation = {"event_id": seed_event.event_id, "quote": seed_event.text}
    daemon.store.memories.repository.write(
        {
            "kind": "profile",
            "key": "cat_mimi",
            "content": "用户养了一只叫咪咪的布偶猫。",
            "activation": "recall",
            "expires_at": None,
            "meta": {"tags": ["home_living"], "triggers": [], "scope": ""},
        },
        [],
        citation,
        [citation],
        now=now - 86400,
    )
    ev = IncomingMessage("owner:wind", "source", "今天外面风好大。", now, now)
    daemon.store.add_event(ev)
    stage(daemon.store)
    with daemon.store._db:
        daemon.store._db.execute(
            "INSERT INTO messages(turn_id,role,content,created_at,source_event_ids_json) "
            "VALUES ('source','user',?,?,?)",
            (ev.text, now, json.dumps([ev.event_id])),
        )
    batch = daemon.store.claim_current_state_batch("source")

    async def complete(system, messages, request_tools, **kwargs):
        tail = _content_text(messages[-1]["content"])
        assert "<related_memories>" not in tail
        return finish()

    daemon.provider = SimpleNamespace(complete=complete, config=SimpleNamespace(api_format="anthropic"))
    asyncio.run(daemon._run_current_state_task(batch))
