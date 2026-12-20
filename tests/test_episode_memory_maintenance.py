"""Tests for episode-driven automatic memory maintenance and skip reinforcement."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from momoi.models import IncomingMessage, MessageRecalled, ProviderResponse, ToolCall
from momoi.runtime.workflows.episode_memory_maintenance import (
    EPISODE_MEMORY_MAINTENANCE_FINISH_SPEC,
    parse_episode_memory_maintenance_finish,
)
from momoi.storage import Store
from momoi.storage.memory.episode_maintenance import (
    EPISODE_MEMORY_MAINTENANCE_MAX_WAIT_SECONDS,
)


def _seed_episode_turn(
    store: Store,
    episode_id: str,
    *,
    title: str = "测试话题",
    turn_id: str,
    ordinal: int,
    event_id: str,
    user_text: str,
    assistant_text: str = "好的，记下了。",
    now: float = 1000.0,
    channel: str = "onebot",
    message_id: str | None = None,
    archive_kind: str | None = None,
) -> None:
    if store.episode(episode_id) is None:
        store.create_episode(title, episode_id=episode_id)
        with store._db:
            store._db.execute(
                "UPDATE conversation_episodes SET status='closed' WHERE id=?",
                (episode_id,),
            )
        if archive_kind:
            with store._db:
                store._db.execute(
                    "UPDATE conversation_episodes SET archive_kind=? WHERE id=?",
                    (archive_kind, episode_id),
                )
    ev = IncomingMessage(
        event_id=event_id,
        message_id=message_id or event_id,
        text=user_text,
        occurred_at=now,
        received_at=now,
        channel=channel,
    )
    store.add_event(ev)
    store.begin_turn(turn_id, "owner", [event_id])
    with store._db:
        store._db.execute(
            """INSERT INTO messages(turn_id, role, content, created_at, source_event_ids_json, delivery_state)
               VALUES (?, 'user', ?, ?, ?, 'delivered')""",
            (turn_id, user_text, now, json.dumps([event_id])),
        )
        if assistant_text:
            store._db.execute(
                """INSERT INTO messages(turn_id, role, content, created_at, source_event_ids_json, delivery_state)
                   VALUES (?, 'assistant', ?, ?, '[]', 'delivered')""",
                (turn_id, assistant_text, now + 1),
            )
        store._db.execute(
            "INSERT INTO episode_turns(episode_id, turn_id, ordinal, relation) VALUES (?, ?, ?, 'primary')",
            (episode_id, turn_id, ordinal),
        )
        store._db.execute(
            "UPDATE conversation_episodes SET summarized_through_ordinal=?, narrative_summary=? WHERE id=?",
            (ordinal, f"摘要：{title}", episode_id),
        )
    store.complete_background_turn(turn_id)


def _seed_memory(
    store: Store,
    *,
    kind: str = "profile",
    key: str,
    content: str,
    activation: str = "recall",
    triggers: list[str] | None = None,
    tags: list[str] | None = None,
    now: float = 500.0,
) -> int:
    ev = IncomingMessage(f"seed:{key}", f"seed:{key}", content, now, now)
    store.add_event(ev)
    citation = {"event_id": ev.event_id, "quote": content}
    return store.memories.repository.write(
        {
            "kind": kind,
            "key": key,
            "content": content,
            "activation": activation,
            "expires_at": None,
            "meta": {"tags": tags or [], "triggers": triggers or [], "scope": ""},
        },
        [],
        citation,
        [citation],
        now=now,
    )


def _finish_response(summary: str, operations: list[dict], reinforced: list[dict]) -> ProviderResponse:
    call = ToolCall(
        "ep-finish",
        "episode_memory_maintenance_finish",
        {
            "summary": summary,
            "operations": operations,
            "reinforced_memories": reinforced,
        },
    )
    return ProviderResponse(
        [{"type": "tool_use", "id": call.id, "name": call.name, "input": call.arguments}],
        [call],
    )


def test_dynamic_batch_window_triggers_on_three_episodes_or_wait_timeout(store):
    base = 10_000.0
    for idx in range(1, 4):
        ep = f"ep-{idx}"
        _seed_episode_turn(
            store, ep, title=f"话题{idx}", turn_id=f"t-{idx}", ordinal=1,
            event_id=f"ev-{idx}", user_text=f"用户消息 {idx}", now=base + idx,
        )
        with store._db:
            assert store.enqueue_episode_memory_maintenance(ep, 1, now=base + idx) is True

        status = store.episode_memory_maintenance_batch_status(now=base + 10)
        assert status is not None and status["count"] == idx
        if idx < 3:
            assert status["ready"] is False
            assert store.claim_episode_memory_maintenance_batch(now=base + 10) is None
        else:
            assert status["ready"] is True

    batch = store.claim_episode_memory_maintenance_batch(now=base + 10)
    assert batch is not None
    assert [ep["episode_id"] for ep in batch["episodes"]] == ["ep-1", "ep-2", "ep-3"]
    # Already claimed -> second claim returns None.
    assert store.claim_episode_memory_maintenance_batch(now=base + 10) is None

    # Finish batch and enqueue a single new episode -> triggers after max wait timeout.
    store.finish_episode_memory_maintenance_batch(
        batch["batch_id"],
        batch["turn_id"],
        [(ep["episode_id"], ep["through_ordinal"]) for ep in batch["episodes"]],
        draft=None,
        events=batch["events"],
        reinforced=[],
        summary="无变化",
        now=base + 20,
    )
    _seed_episode_turn(
        store, "ep-4", title="单独话题", turn_id="t-4", ordinal=1,
        event_id="ev-4", user_text="单独的一条消息", now=base + 30,
    )
    with store._db:
        store.enqueue_episode_memory_maintenance("ep-4", 1, now=base + 30)
    assert store.claim_episode_memory_maintenance_batch(now=base + 30 + EPISODE_MEMORY_MAINTENANCE_MAX_WAIT_SECONDS - 1) is None
    batch4 = store.claim_episode_memory_maintenance_batch(now=base + 30 + EPISODE_MEMORY_MAINTENANCE_MAX_WAIT_SECONDS)
    assert batch4 is not None and [ep["episode_id"] for ep in batch4["episodes"]] == ["ep-4"]


def test_runtime_archive_and_withdrawn_only_episodes_do_not_trigger(store):
    base = 20_000.0
    _seed_episode_turn(
        store, "ep-webhook", title="Webhook归档", turn_id="t-wh", ordinal=1,
        event_id="ev-wh", user_text="通知内容", now=base, archive_kind="webhook",
    )
    with store._db:
        assert store.enqueue_episode_memory_maintenance("ep-webhook", 1, now=base) is False

    # Episode whose only user message was recalled -> fast-forwarded without claim.
    _seed_episode_turn(
        store, "ep-recalled", title="撤回话题", turn_id="t-rc", ordinal=1,
        event_id="ev-rc", user_text="发错了要撤回", now=base, message_id="msg-rc-1",
    )
    store.record_message_recall(
        MessageRecalled(event_id="recall-1", message_id="msg-rc-1", channel="onebot", author="owner", occurred_at=base + 5)
    )
    with store._db:
        store.enqueue_episode_memory_maintenance("ep-recalled", 1, now=base + 10)
    assert store.claim_episode_memory_maintenance_batch(force=True, now=base + 20) is None
    row = store._db.execute(
        "SELECT maintained_through_ordinal, pending_through_ordinal FROM episode_memory_maintenance WHERE episode_id='ep-recalled'"
    ).fetchone()
    assert row["maintained_through_ordinal"] == row["pending_through_ordinal"] == 1


def test_parse_validation_enforces_verbatim_evidence_and_no_conflict_reinforcement():
    ev = IncomingMessage("ev-1", "m-1", "我平时不喝咖啡，改喝乌龙茶了。", 100.0, 100.0)
    events = {"ev-1": ev}

    # Rejects summary paraphrase (non-verbatim).
    parsed, err = parse_episode_memory_maintenance_finish(
        {
            "summary": "更新饮品偏好",
            "operations": [{"type": "add", "content": "喜欢乌龙茶", "event_id": "ev-1", "evidence": "用户喜欢喝乌龙茶"}],
            "reinforced_memories": [],
        },
        events_by_id=events, related_ids={10}, always_ids={1}, episode_ids={"ep-1"},
    )
    assert parsed is None and err["error"] == "evidence_not_verbatim"

    # Rejects reinforcing a memory that is also replaced/forgotten (no reviving stale memory).
    parsed, err = parse_episode_memory_maintenance_finish(
        {
            "summary": "更新并误报强化",
            "operations": [{"type": "replace", "target_id": 10, "content": "改喝乌龙茶", "event_id": "ev-1", "evidence": "改喝乌龙茶了"}],
            "reinforced_memories": [{"memory_id": 10, "episode_id": "ep-1", "reason": "提到饮品"}],
        },
        events_by_id=events, related_ids={10}, always_ids={1}, episode_ids={"ep-1"},
    )
    assert parsed is None and err["error"] == "reinforced_conflicts_with_operation"

    # Rejects reinforcing an always memory.
    parsed, err = parse_episode_memory_maintenance_finish(
        {
            "summary": "误报 always",
            "operations": [],
            "reinforced_memories": [{"memory_id": 1, "episode_id": "ep-1", "reason": "always"}],
        },
        events_by_id=events, related_ids={10}, always_ids={1}, episode_ids={"ep-1"},
    )
    assert parsed is None and err["error"] == "invalid_reinforced_memory_id"


def test_workflow_pre_retrieves_related_queues_ops_and_records_skip_reinforcement(daemon):
    store = daemon.store
    now = time.time()
    always_id = _seed_memory(store, key="owner.name", content="称呼用户为老师。", activation="always", now=now - 1000)
    trip_id = _seed_memory(
        store, kind="cross_event_state", key="travel.tokyo", content="老师正在东京出差。",
        activation="recall", triggers=["东京", "出差"], now=now - 1000,
    )
    tea_id = _seed_memory(
        store, kind="preference", key="food.tea", content="老师平时偏好无糖乌龙茶。",
        activation="recall", triggers=["乌龙茶"], now=now - 1000,
    )
    _seed_episode_turn(
        store, "ep-mix", title="出差回来喝乌龙茶", turn_id="t-mix", ordinal=1,
        event_id="ev-mix", user_text="刚从东京出差回来，泡了杯无糖乌龙茶解乏。", now=now,
    )
    with store._db:
        store.enqueue_episode_memory_maintenance("ep-mix", 1, now=now)

    captured = {}

    async def complete(system, messages, tools, **kwargs):
        captured["system"] = system
        captured["messages"] = messages
        captured["tools"] = tools
        assert [t["name"] for t in tools] == [EPISODE_MEMORY_MAINTENANCE_FINISH_SPEC["name"]]
        body = messages[0]["content"][0]["text"]
        assert f'id="{always_id}"' in body
        assert f'id="{trip_id}"' in body
        assert f'id="{tea_id}"' in body
        return _finish_response(
            "终结东京出差记忆，确认无糖乌龙茶偏好仍成立",
            operations=[
                {
                    "type": "forget",
                    "target_id": trip_id,
                    "content": "东京出差已结束。",
                    "event_id": "ev-mix",
                    "evidence": "刚从东京出差回来",
                }
            ],
            reinforced=[
                {
                    "memory_id": tea_id,
                    "episode_id": "ep-mix",
                    "reason": "再次印证用户偏好无糖乌龙茶",
                }
            ],
        )

    daemon.provider = SimpleNamespace(complete=complete, config=SimpleNamespace(api_format="anthropic"))
    asyncio.run(daemon._complete_episode_memory_maintenance_turn(asyncio.Event(), force=True))

    # Downstream memory_operation batch is queued with exact evidence.
    op_id = store.pending_memory_operation()
    assert op_id is not None
    op_batch = store.claim_memory_operation(op_id)
    assert len(op_batch["operations"]) == 1
    assert op_batch["operations"][0]["type"] == "forget"
    assert op_batch["operations"][0]["target_id"] == trip_id

    # Skip reinforcement recorded and exposed in list_memories().
    stats = store.memory_skip_reinforcement_stats([tea_id, trip_id])
    assert stats[tea_id]["count"] == 1
    assert stats[trip_id]["count"] == 0
    listed = {item["id"]: item for item in store.list_memories()}
    assert listed[tea_id]["skip_reinforcements"]["count"] == 1


def test_episode_continuation_only_maintains_new_turns_and_dedupes_reinforcement(daemon):
    store = daemon.store
    now = time.time()
    tea_id = _seed_memory(
        store, kind="preference", key="food.tea", content="老师平时偏好无糖乌龙茶。",
        activation="recall", triggers=["乌龙茶"], now=now - 1000,
    )
    _seed_episode_turn(
        store, "ep-cont", title="喝茶聊天", turn_id="t-c1", ordinal=1,
        event_id="ev-c1", user_text="今天又买了无糖乌龙茶。", now=now,
    )
    with store._db:
        store.enqueue_episode_memory_maintenance("ep-cont", 1, now=now)

    async def complete_first(system, messages, tools, **kwargs):
        text = messages[0]["content"][0]["text"]
        assert 'continued="false"' in text
        assert "ev-c1" in text
        return _finish_response(
            "命中无糖乌龙茶",
            operations=[],
            reinforced=[{"memory_id": tea_id, "episode_id": "ep-cont", "reason": "印证"}],
        )

    daemon.provider = SimpleNamespace(complete=complete_first, config=SimpleNamespace(api_format="anthropic"))
    asyncio.run(daemon._complete_episode_memory_maintenance_turn(asyncio.Event(), force=True))
    assert store.memory_skip_reinforcement_stats([tea_id])[tea_id]["count"] == 1

    # Memory gets replaced (new version in same lineage), and episode is continued with ordinal 2.
    tea_v2 = store.update_memory_content(tea_id, "老师平时偏好无糖乌龙茶，尤其喜欢冷泡。")["id"]
    _seed_episode_turn(
        store, "ep-cont", title="喝茶聊天", turn_id="t-c2", ordinal=2,
        event_id="ev-c2", user_text="明天继续喝无糖乌龙茶。", now=now + 60,
    )
    with store._db:
        store.enqueue_episode_memory_maintenance("ep-cont", 2, now=now + 60)

    async def complete_second(system, messages, tools, **kwargs):
        text = messages[0]["content"][0]["text"]
        assert 'continued="true"' in text
        assert "ev-c2" in text
        assert "ev-c1" not in text  # Only new ordinal is included!
        return _finish_response(
            "续接轮次再次提到乌龙茶",
            operations=[],
            reinforced=[{"memory_id": tea_v2, "episode_id": "ep-cont", "reason": "同话题再次提到"}],
        )

    daemon.provider = SimpleNamespace(complete=complete_second, config=SimpleNamespace(api_format="anthropic"))
    asyncio.run(daemon._complete_episode_memory_maintenance_turn(asyncio.Event(), force=True))
    # Same episode must NOT double-count even across memory version replacement!
    assert store.memory_skip_reinforcement_stats([tea_v2])[tea_v2]["count"] == 1


def test_cancel_retry_abandon_and_restart_recovery(tmp_path):
    db_path = tmp_path / "momoi.sqlite3"
    store = Store(db_path)
    now = 50_000.0
    _seed_episode_turn(
        store, "ep-rec", title="恢复测试", turn_id="t-r1", ordinal=1,
        event_id="ev-r1", user_text="测试恢复", now=now,
    )
    with store._db:
        store.enqueue_episode_memory_maintenance("ep-rec", 1, now=now)

    # 1. Interrupted cancel does not consume retry budget.
    batch = store.claim_episode_memory_maintenance_batch(force=True, now=now)
    store.release_episode_memory_maintenance_batch(batch["batch_id"], batch["turn_id"], "cancelled", interrupted=True, now=now)
    row = store._db.execute("SELECT failure_count, retry_at, claimed_at FROM episode_memory_maintenance WHERE episode_id='ep-rec'").fetchone()
    assert row["failure_count"] == 0 and row["retry_at"] is None and row["claimed_at"] is None

    # 2. Restart recovers running claim cleanly.
    batch = store.claim_episode_memory_maintenance_batch(force=True, now=now)
    store.close()
    reopened = Store(db_path)
    row = reopened._db.execute("SELECT claimed_at, batch_id FROM episode_memory_maintenance WHERE episode_id='ep-rec'").fetchone()
    assert row["claimed_at"] is None and row["batch_id"] is None
    turn = reopened._db.execute("SELECT state, failure_reason FROM turns WHERE id=?", (batch["turn_id"],)).fetchone()
    assert turn["state"] == "cancelled"

    # 3. Three consecutive failures abandon the episode.
    for attempt in range(1, 4):
        b = reopened.claim_episode_memory_maintenance_batch(force=True, now=now + attempt * 10_000)
        assert b is not None
        reopened.release_episode_memory_maintenance_batch(b["batch_id"], b["turn_id"], "RuntimeError", interrupted=False, now=now + attempt * 10_000)
    row = reopened._db.execute("SELECT failure_count, abandoned_at FROM episode_memory_maintenance WHERE episode_id='ep-rec'").fetchone()
    assert row["failure_count"] == 3 and row["abandoned_at"] is not None
    assert reopened.claim_episode_memory_maintenance_batch(force=True, now=now + 100_000) is None
    reopened.close()
