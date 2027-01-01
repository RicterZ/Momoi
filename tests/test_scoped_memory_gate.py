import asyncio
from datetime import datetime, timedelta, timezone
import json
import time
from xml.etree import ElementTree

import pytest

from momoi.memory.metadata import TRIGGER_INPUT_SCHEMA
from momoi.models import ToolCall, TurnDraft
from momoi.storage import Store


class ContextCaptured(BaseException):
    pass


def _add_scoped(
    store: Store,
    *,
    kind: str,
    key: str,
    content: str,
    scope: str,
    triggers: list[str],
    now: float | None = None,
) -> int:
    ts = time.time() if now is None else now
    meta: dict[str, object] = {"tags": ["home_living"], "scope": scope, "triggers": triggers}
    if kind == "practice":
        meta["verification"] = "verified"
        meta["basis"] = "exec:test"
    src = {"event_id": f"seed:{scope}:{key}", "quote": content}
    return store.memories.repository.write(
        {
            "kind": kind,
            "key": key,
            "content": content,
            "activation": "scoped",
            "expires_at": None,
            "meta": meta,
        },
        [],
        src,
        [src],
        now=ts,
    )


def _create_goal(daemon, *, title: str, next_action: str, waiting_for: str = "", latest_result: str = "") -> str:
    draft = TurnDraft()
    result = daemon.agenda_tools.execute(
        ToolCall(
            "goal",
            "goal_create",
            {
                "title": title,
                "success_criteria": "完成确认",
                "next_action": next_action,
                "next_review_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
            },
        ),
        draft,
        source_event_id="event",
    )
    assert result["ok"], result
    daemon.store.commit_goal_draft(draft)
    goal_id = str(result["goal"]["id"])
    if waiting_for or latest_result:
        with daemon.store._db:
            daemon.store._db.execute(
                "UPDATE goals SET waiting_for=?, latest_result=? WHERE id=?",
                (waiting_for, latest_result, goal_id),
            )
    return goal_id


def test_gated_scoped_dual_layer_and_isolation(tmp_path):
    store = Store(tmp_path / "gate.sqlite3")
    try:
        always_id = _add_scoped(
            store, kind="practice", key="dedup", content="同类低电量 24h 去重",
            scope="webhook", triggers=[],
        )
        curtain_id = _add_scoped(
            store, kind="practice", key="curtain", content="右窗帘在另一处房子，不提醒",
            scope="webhook", triggers=["窗帘"],
        )
        laundry_id = _add_scoped(
            store, kind="practice", key="laundry", content="洗衣烘干完成直接告知",
            scope="webhook", triggers=["洗衣", "烘干", "洗好"],
        )
        regex_id = _add_scoped(
            store, kind="practice", key="doorbell", content="门锁逗留直接看拼图",
            scope="webhook", triggers=[r"门锁.*停留"],
        )
        _add_scoped(
            store, kind="preference", key="other-scope", content="其他域的窗帘规则",
            scope="heartbeat", triggers=["窗帘"],
        )

        # Curtain webhook: always + curtain only
        res = store.memories.gated_scoped("webhook", "有来自左窗帘通知：电量低，请及时充电！")
        assert [row["id"] for row in res["always"]] == [always_id]
        assert [row["id"] for row in res["triggered"]] == [curtain_id]
        assert res["triggered"][0]["matched_triggers"] == ["窗帘"]
        assert res["total"] == 4
        assert res["always_count"] == 1
        assert res["triggered_count"] == 1
        assert res["skipped_count"] == 2

        # Laundry webhook matches third trigger variant
        res_laundry = store.memories.gated_scoped("webhook", "衣服洗好了")
        assert [row["id"] for row in res_laundry["rows"]] == [always_id, laundry_id]
        assert res_laundry["triggered"][0]["matched_triggers"] == ["洗好"]

        # Regex trigger works
        res_door = store.memories.gated_scoped("webhook", "有来自智能门锁通知：15:23 有人停留")
        assert [row["id"] for row in res_door["rows"]] == [always_id, regex_id]

        # Empty input still returns always-in-scope, skips all gated
        res_empty = store.memories.gated_scoped("webhook", "")
        assert [row["id"] for row in res_empty["rows"]] == [always_id]
        assert res_empty["skipped_count"] == 3

        # Non-string input rejected
        with pytest.raises(ValueError):
            store.memories.gated_scoped("webhook", [123])  # type: ignore[list-item]
    finally:
        store.close()


def test_gated_scoped_budget_limit_and_xml_rendering(tmp_path):
    store = Store(tmp_path / "budget.sqlite3")
    try:
        always_id = _add_scoped(
            store, kind="practice", key="a.always", content="域内常驻规则",
            scope="webhook", triggers=[],
        )
        short_id = _add_scoped(
            store, kind="practice", key="b.short", content="短触发词命中",
            scope="webhook", triggers=["窗"],
        )
        long_id = _add_scoped(
            store, kind="practice", key="c.long", content="长触发词优先命中",
            scope="webhook", triggers=["左窗帘"],
        )

        # Longest trigger ranks ahead of shorter trigger; always comes first.
        rendered, stats = store.gated_scoped_memory_context("webhook", "左窗帘电量低", limit=2)
        assert stats == {"total": 3, "always": 1, "triggered": 1, "skipped": 1}
        root = ElementTree.fromstring(f"<scoped_memories>{rendered}</scoped_memories>")
        items = root.findall("memory")
        assert [node.attrib["id"] for node in items] == [str(always_id), str(long_id)]
        assert items[0].findall("trigger") == []
        assert [t.text for t in items[1].findall("trigger")] == ["左窗帘"]
        assert str(short_id) not in rendered

        # Zero budget skips everything cleanly without crashing.
        empty_rendered, zero_stats = store.gated_scoped_memory_context(
            "webhook", "左窗帘电量低", token_budget=0,
        )
        assert empty_rendered == ""
        assert zero_stats == {"total": 3, "always": 0, "triggered": 0, "skipped": 3}
    finally:
        store.close()


def test_webhook_workflow_applies_dual_layer_gate_and_preserves_cache_prefix(daemon):
    always_id = _add_scoped(
        daemon.store, kind="practice", key="dedup", content="ALWAYS_WEBHOOK_DEDUP",
        scope="webhook", triggers=[],
    )
    curtain_id = _add_scoped(
        daemon.store, kind="practice", key="curtain", content="CURTAIN_RULE_ONLY",
        scope="webhook", triggers=["窗帘"],
    )
    _add_scoped(
        daemon.store, kind="practice", key="package", content="PACKAGE_RULE_NOISE",
        scope="webhook", triggers=["快递", "到家"],
    )

    captured = {}

    async def capture(system, messages, tools, *args, **kwargs):
        captured.update(messages=messages, system=system, tools=tools)
        raise ContextCaptured

    daemon._run_tool_loop = capture
    with pytest.raises(ContextCaptured):
        asyncio.run(daemon._complete_webhook_turn("有来自左窗帘通知：电量低，请及时充电！", "webhook-gate-1"))

    # Scoped memories stay in the final user message, never leaking into system or user[0]/user[1].
    assert "CURTAIN_RULE_ONLY" not in json.dumps(captured["system"])
    assert "CURTAIN_RULE_ONLY" not in json.dumps(captured["messages"][:-1])
    final_text = "".join(block.get("text", "") for block in captured["messages"][-1]["content"])
    assert "ALWAYS_WEBHOOK_DEDUP" in final_text
    assert "CURTAIN_RULE_ONLY" in final_text
    assert "<trigger>窗帘</trigger>" in final_text
    assert "PACKAGE_RULE_NOISE" not in final_text
    assert f'id="{always_id}"' in final_text
    assert f'id="{curtain_id}"' in final_text


def test_goal_workflow_applies_dual_layer_gate_and_heartbeat_stays_always(daemon):
    goal_id = _create_goal(
        daemon,
        title="盯 bgmi 日历：1月新番上架提醒",
        next_action="复查《魂环》最新一集是否上架",
        waiting_for="等待新番更新",
    )
    scope = f"goal:{goal_id}"
    _add_scoped(
        daemon.store, kind="preference", key="brief", content="GOAL_ALWAYS_BRIEF",
        scope=scope, triggers=[],
    )
    _add_scoped(
        daemon.store, kind="preference", key="tamakan", content="GOAL_GATED_TAMAKAN",
        scope=scope, triggers=["魂环"],
    )
    _add_scoped(
        daemon.store, kind="preference", key="unsub", content="GOAL_GATED_UNSUB_ONLY",
        scope=scope, triggers=["退订"],
    )
    # Heartbeat memory WITH a trigger must still be injected unconditionally in heartbeat turns.
    _add_scoped(
        daemon.store, kind="preference", key="weibo", content="HEARTBEAT_WEIBO_ALWAYS",
        scope="heartbeat", triggers=["微博"],
    )

    captured = {}

    async def capture(system, messages, tools, *args, **kwargs):
        captured.update(messages=messages)
        raise ContextCaptured

    daemon._run_tool_loop = capture
    with pytest.raises(ContextCaptured):
        asyncio.run(daemon._complete_goal(goal_id, "goal-gate-1"))

    goal_text = "".join(block.get("text", "") for block in captured["messages"][-1]["content"])
    assert "GOAL_ALWAYS_BRIEF" in goal_text
    assert "GOAL_GATED_TAMAKAN" in goal_text
    assert "<trigger>魂环</trigger>" in goal_text
    assert "GOAL_GATED_UNSUB_ONLY" not in goal_text

    # Heartbeat stays always-in-scope even when triggers=['微博'] is not in heartbeat prompt.
    captured.clear()
    with pytest.raises(ContextCaptured):
        asyncio.run(daemon._complete_heartbeat("heartbeat-gate-1", owner_event_revision=0))
    hb_text = "".join(block.get("text", "") for block in captured["messages"][-1]["content"])
    assert "HEARTBEAT_WEIBO_ALWAYS" in hb_text


def test_dashboard_update_triggers_on_scoped_memory_and_schema_limit(tmp_path):
    assert TRIGGER_INPUT_SCHEMA["maxItems"] == 4
    store = Store(tmp_path / "dash.sqlite3")
    try:
        mid = _add_scoped(
            store, kind="practice", key="pkg", content="下班到家发送快递提醒",
            scope="webhook", triggers=[],
        )
        # Initially always-in-scope
        _, stats_before = store.gated_scoped_memory_context("webhook", "左窗帘电量低")
        assert stats_before == {"total": 1, "always": 1, "triggered": 0, "skipped": 0}

        # Dashboard edit sets triggers -> becomes gated
        updated = store.update_memory_content(mid, triggers=["到家", "快递"])
        assert updated["meta"]["triggers"] == ["到家", "快递"]
        _, stats_after = store.gated_scoped_memory_context("webhook", "左窗帘电量低")
        assert stats_after == {"total": 1, "always": 0, "triggered": 0, "skipped": 1}
        _, stats_hit = store.gated_scoped_memory_context("webhook", "老师已经到家了")
        assert stats_hit == {"total": 1, "always": 0, "triggered": 1, "skipped": 0}

        # Clearing triggers returns it to always-in-scope
        cleared = store.update_memory_content(int(updated["id"]), triggers=[])
        assert cleared["meta"]["triggers"] == []
        _, stats_cleared = store.gated_scoped_memory_context("webhook", "左窗帘电量低")
        assert stats_cleared == {"total": 1, "always": 1, "triggered": 0, "skipped": 0}
    finally:
        store.close()
