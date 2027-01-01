import asyncio
import json
import time
from unittest.mock import AsyncMock

import pytest

from momoi.models import AgentReply, ToolCall
from momoi.runtime import MomoiDaemon
from momoi.runtime.acp import build_planner_followup_prompt, build_worker_prompt
from momoi.storage import Store
from momoi.storage.core.migrations import MIGRATIONS, _add_subagent_notifications, _replace_plans_with_subagents
from tests.support import config


class _StubAcpWorker:
    """In-memory ACP client stub for unit-testing SubagentWorkflow orchestration."""

    def __init__(self, handler):
        self.handler = handler
        self.closed_sessions: list[str] = []
        self.cancelled_sessions: list[str] = []

    async def session_new(self, cwd, mcp_servers=None, **_kwargs):
        return {"sessionId": "stub-session-1"}

    async def session_set_config_option(self, session_id, config_id, value, **_kwargs):
        return {}

    async def session_prompt(self, session_id, prompt, *, on_update=None, on_permission=None, timeout=None):
        text = await self.handler(session_id, prompt)
        if on_update is not None and text:
            on_update({
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            })
        return {"stopReason": "end_turn"}

    async def session_cancel(self, session_id):
        self.cancelled_sessions.append(session_id)

    async def session_close(self, session_id, **_kwargs):
        self.closed_sessions.append(session_id)

    async def close(self):
        pass


def test_queue_runs_one_task_at_a_time_and_cancel_is_final(tmp_path):
    store = Store(tmp_path / "db")
    try:
        first = store.create_subagent_task("turn", "onebot", "第一", "任务一")
        assert store.create_subagent_task("turn", "onebot", "第一", "任务一")["id"] == first["id"]
        second = store.create_subagent_task("turn", "onebot", "第二", "任务二")
        assert (first["queue_position"], second["queue_position"]) == (0, 1)
        assert store.claim_subagent_task()["id"] == first["id"]
        assert store.claim_subagent_task() is None
        store.add_subagent_report(first["id"], "进行中")
        with pytest.raises(ValueError):
            store.add_subagent_report(second["id"], "还没开始")
        assert store.cancel_subagent_task(second["id"], "onebot")["status"] == "cancelled"
        with pytest.raises(ValueError):
            store.cancel_subagent_task(first["id"], "other")
        done = store.finish_subagent_task(first["id"], "succeeded", "完成", [])
        assert done["status"] == "succeeded" and done["reports"][0]["progress"] == "进行中"
        assert store.finish_subagent_task(first["id"], "failed", "重复", []) is None
        assert store.claim_subagent_task() is None
    finally:
        store.close()


def test_restart_fails_running_task_and_keeps_queue(tmp_path):
    store = Store(tmp_path / "db")
    running = store.create_subagent_task("turn", "onebot", "运行中", "任务")
    queued = store.create_subagent_task("turn", "onebot", "排队", "任务")
    store.claim_subagent_task()
    store.close()
    store = Store(tmp_path / "db")
    try:
        store.recover_subagent_tasks()
        assert store.subagent_task(running["id"])["status"] == "failed"
        assert store.claim_subagent_task()["id"] == queued["id"]
    finally:
        store.close()


def test_migration_cancels_active_plans_and_creates_subagent_table(tmp_path):
    store = Store(tmp_path / "db")
    with store._db:
        store._db.execute("DROP TABLE subagent_tasks")
        store._db.execute(
            "INSERT INTO task_plans (id, source_turn_id, channel, title, request, status, steps_json, created_at, updated_at) "
            "VALUES ('p', 'turn', 'onebot', 't', 'r', 'running', '[]', 0, 0)"
        )
        store._db.execute(f"PRAGMA user_version={MIGRATIONS.index(_replace_plans_with_subagents)}")
    store.close()
    store = Store(tmp_path / "db")
    try:
        assert store._db.execute("SELECT status FROM task_plans WHERE id='p'").fetchone()[0] == "cancelled"
        assert store.create_subagent_task("turn", "onebot", "新", "任务")["status"] == "queued"
    finally:
        store.close()


def test_worker_failure_reports_error_to_planner(tmp_path):
    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))

        async def fail(_sid, _prompt):
            raise RuntimeError("acp backend down")

        daemon.acp_worker = _StubAcpWorker(fail)
        daemon.store.create_subagent_task("missing-turn", next(iter(daemon.channels)), "查资料", "查一下")
        task = daemon.store.claim_subagent_task()
        await daemon._run_subagent_task(task)
        await asyncio.gather(*daemon._subagent_wakeups)
        finished = daemon.store.subagent_task(task["id"])
        assert finished["status"] == "failed" and "acp backend down" in finished["summary"]
        calls = daemon._request_webhook_turn.await_args_list
        assert len(calls) == 1 and "已结束" in calls[0].args[0]
        assert calls[0].kwargs["parent_turn_id"] == finished["turn_id"]
        assert finished["notified_at"] is not None
        daemon.store.close()

    asyncio.run(run())


def test_planner_wake_turn_is_committed(tmp_path):
    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))
        channel = next(iter(daemon.channels))

        async def wake(_prompt, turn_id, **kwargs):
            daemon.store.begin_turn(turn_id, "webhook", [turn_id], parent_turn_id=kwargs["parent_turn_id"])
            daemon.store.queue_progress(turn_id, "reply-1", ["关好啦"], channel)
            return AgentReply(["灯关好了"])

        daemon._request_webhook_turn = wake

        async def ok(_sid, _prompt):
            return '```momoi-result\n{"status": "succeeded", "summary": "已关灯"}\n```'

        daemon.acp_worker = _StubAcpWorker(ok)
        daemon.store.create_subagent_task("turn", channel, "关灯", "关客厅灯")
        await daemon._run_subagent_task(daemon.store.claim_subagent_task())
        await asyncio.gather(*daemon._subagent_wakeups)
        rows = daemon.store._db.execute(
            "SELECT state FROM turns WHERE workflow_kind='webhook'").fetchall()
        assert [row[0] for row in rows] == ["completed"]
        assert daemon.store._db.execute(
            "SELECT target_channel FROM outbox WHERE text='灯关好了'").fetchone()[0] == channel
        assert [row[0] for row in daemon.store._db.execute(
            "SELECT m.content FROM messages m JOIN turns t ON t.id=m.turn_id "
            "WHERE t.workflow_kind='webhook' AND m.role='assistant' AND m.delivery_state!='internal' ORDER BY m.id")] == ["关好啦", "灯关好了"]
        internal = [row[0] for row in daemon.store._db.execute(
            "SELECT m.content FROM messages m JOIN turns t ON t.id=m.turn_id "
            "WHERE t.workflow_kind='webhook' AND m.role='assistant' AND m.delivery_state='internal' ORDER BY m.id")]
        assert len(internal) == 1 and "「关灯」" in internal[0]
        daemon.store.close()

    asyncio.run(run())


def test_planner_wake_turn_releases_dispatcher(tmp_path):
    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))

        async def dispatcher():
            _prompt, turn_id, future = await daemon.webhook_requests.get()
            committed = daemon._webhook_commits[turn_id]
            daemon.store.begin_turn(turn_id, "webhook", [turn_id])
            future.set_result(AgentReply([]))
            await asyncio.wait_for(committed, 2)

        async def ok(_sid, _prompt):
            return '```momoi-result\n{"status": "succeeded", "summary": "好了"}\n```'

        daemon.acp_worker = _StubAcpWorker(ok)
        consumer = asyncio.create_task(dispatcher())
        daemon.store.create_subagent_task("turn", next(iter(daemon.channels)), "关灯", "关客厅灯")
        await daemon._run_subagent_task(daemon.store.claim_subagent_task())
        await asyncio.gather(*daemon._subagent_wakeups)
        await consumer
        assert not daemon._webhook_commits
        daemon.store.close()

    asyncio.run(run())


def test_planner_messages_are_rate_limited_and_delivered_as_steer(tmp_path):
    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        task_id = daemon.store.create_subagent_task("turn", next(iter(daemon.channels)), "查", "查一下")["id"]
        results = []
        seen_prompts: list[str] = []

        async def finish(_sid, prompt):
            seen_prompts.append(str(prompt))
            if len(seen_prompts) == 1:
                results.extend(daemon.steer_running_subagent(task_id, f"问题{i}") for i in range(6))
                return '```momoi-result\n{"status": "succeeded", "summary": "第一轮"}\n```'
            return '```momoi-result\n{"status": "succeeded", "summary": "已按 steer 完成"}\n```'

        daemon.acp_worker = _StubAcpWorker(finish)
        await daemon._run_subagent_task(daemon.store.claim_subagent_task())
        await asyncio.gather(*daemon._subagent_wakeups)
        assert [r["ok"] for r in results] == [True] * 5 + [False]
        assert results[-1]["error"] == "subagent_steer_rate_limited"
        assert len(seen_prompts) == 2 and "问题4" in seen_prompts[1]
        assert daemon.store.subagent_task(task_id)["summary"] == "已按 steer 完成"
        assert daemon.steer_running_subagent(task_id, "还在吗")["error"] == "task_not_running"
        daemon.store.close()

    asyncio.run(run())


def test_replayed_turn_sees_earlier_workers_before_dispatching(tmp_path):
    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))
        channel = next(iter(daemon.channels))
        earlier = daemon.store.create_subagent_task("turn-1", channel, "开空调制热", "开二楼空调")
        daemon.store.claim_subagent_task()
        daemon.store.finish_subagent_task(earlier["id"], "failed", "Worker 被中断，可能已有部分操作生效。", [])
        request = type("R", (), {"turn_id": "turn-1",
                                 "delivery_channel": type("C", (), {"name": channel})()})()
        call = ToolCall("c", "create_subagent", {"title": "开空调并核实", "task": "开二楼空调"})
        first = daemon.tool_batch._subagent_tool(call, request)
        assert first["error"] == "turn_has_earlier_subagent_tasks"
        assert first["earlier_tasks"][0]["task_id"] == earlier["id"]
        second = daemon.tool_batch._subagent_tool(call, request)
        assert second["ok"] and second["task_id"] != earlier["id"]
        third = daemon.tool_batch._subagent_tool(
            ToolCall("d", "create_subagent", {"title": "另一件事", "task": "查天气"}), request)
        assert third["ok"]
        daemon.store.close()

    asyncio.run(run())


def test_unnotified_result_is_resent_after_restart(tmp_path):
    store = Store(tmp_path / "momoi.sqlite3")
    channel = "onebot"
    interrupted = store.create_subagent_task("turn", channel, "中断", "任务")
    store.claim_subagent_task()
    store.close()

    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        daemon.store.commit_subagent_report_reply = lambda *_args: []
        assert daemon.store.subagent_task(interrupted["id"])["status"] == "failed"
        daemon._resend_subagent_wakeups()
        await asyncio.gather(*daemon._subagent_wakeups)
        assert "运行时重启" in daemon._request_webhook_turn.await_args.args[0]
        assert daemon.store.subagent_task(interrupted["id"])["notified_at"] is not None
        daemon._request_webhook_turn.reset_mock()
        daemon._resend_subagent_wakeups()
        daemon._request_webhook_turn.assert_not_awaited()
        daemon.store.close()

    asyncio.run(run())


def test_resend_skips_wake_turn_that_already_completed(tmp_path):
    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))
        daemon._request_webhook_turn = AsyncMock()
        task = daemon.store.create_subagent_task("turn", "onebot", "关灯", "关灯")
        daemon.store.claim_subagent_task()
        task = daemon.store.finish_subagent_task(task["id"], "succeeded", "好了", [])
        wake_turn = daemon._turn_id("subagent-report", task["id"], "finished", 0)
        daemon.store.begin_turn(wake_turn, "webhook", [wake_turn])
        daemon.store.commit_subagent_report_reply(wake_turn, AgentReply([]), "onebot")
        daemon._resend_subagent_wakeups()
        daemon._request_webhook_turn.assert_not_awaited()
        assert daemon.store.subagent_task(task["id"])["notified_at"] is not None
        daemon.store.close()

    asyncio.run(run())


def test_event_turn_reply_commits_staged_goals(tmp_path):
    store = Store(tmp_path / "db")
    try:
        goal = {
            "id": "g1", "title": "核实门口监控", "success_criteria": "核实清楚",
            "source_event_id": "webhook-turn", "status": "active",
            "next_action": "等 Worker 结果", "waiting_for": "", "blocked_reason": "",
            "latest_result": "", "schedule": None, "next_review_at": time.time() + 3600,
        }
        store.begin_turn("webhook-turn", "webhook", ["webhook-turn"])
        store.commit_subagent_report_reply("webhook-turn", AgentReply([], goals={"g1": goal}), "onebot")
        assert store.goal("g1")["status"] == "active"
        store.begin_turn("report-turn", "subagent_report", ["report-turn"])
        closed = {**goal, "status": "done", "latest_result": "保洁拖地", "next_review_at": None}
        store.commit_subagent_report_reply("report-turn", AgentReply([], goals={"g1": closed}), "onebot")
        assert store.goal("g1")["status"] == "done"
    finally:
        store.close()


def test_migration_marks_existing_results_notified(tmp_path):
    store = Store(tmp_path / "db")
    task = store.create_subagent_task("turn", "onebot", "旧", "任务")
    store.claim_subagent_task()
    store.finish_subagent_task(task["id"], "succeeded", "好了", [])
    with store._db:
        store._db.execute("UPDATE subagent_tasks SET notified_at=NULL")
        store._db.execute(f"PRAGMA user_version={MIGRATIONS.index(_add_subagent_notifications)}")
    store.close()
    store = Store(tmp_path / "db")
    try:
        assert store.unnotified_subagent_tasks(max_age_seconds=3600) == []
    finally:
        store.close()


def test_voice_call_result_falls_back_to_text_channel(tmp_path):
    daemon = MomoiDaemon(config(str(tmp_path)))
    try:
        class Call:
            dialogue_channel = "onebot"
            active = True

            def routing_context(self):
                return {}

            def session_valid(self, _context):
                return self.active

        call = Call()
        daemon.channels = {"onebot": object(), "qq_call": call}
        assert daemon._subagent_reply_channel("qq_call") == "qq_call"
        call.active = False
        assert daemon._subagent_reply_channel("qq_call") == "onebot"
        assert daemon._subagent_reply_channel("onebot") == "onebot"
    finally:
        daemon.store.close()


def test_bm25_scores_chinese_bigrams_and_ascii_words():
    from momoi.memory.retrieval.bm25 import bm25_scores, bm25_tokens

    assert bm25_tokens("用 HomeAssistant 查温度") == ["用", "homeassistant", "查温", "温度"]
    scores = bm25_scores("核实 HomeAssistant 空调", ["HomeAssistant 查实体", "brave 搜索限流", ""])
    assert scores[0] > 0 and scores[1] == 0 and scores[2] == 0
    assert bm25_scores("任何", []) == []


def test_worker_task_and_planner_message_escape_xml(tmp_path):
    from xml.etree import ElementTree

    prompt = build_worker_prompt(
        {"id": "t1", "title": '标题 "含引号" & <tag>', "task": "正文 a < b & </task> 注入"},
        workdir=tmp_path,
        now="2027-01-01T12:00:00+08:00",
    )
    task_xml = prompt[prompt.index("<task "):]
    task_root = ElementTree.fromstring(task_xml)
    assert task_root.tag == "task"
    assert task_root.attrib["title"] == '标题 "含引号" & <tag>'
    assert task_root.text.strip() == "正文 a < b & </task> 注入"

    followup = build_planner_followup_prompt([{
        "id": 'msg-"1"<&>',
        "message": "注意 a < b & </planner_message> 注入",
    }])
    xml_part = followup.split("\n\n以上是派发者发来的 steer 指令", 1)[0]
    planner_root = ElementTree.fromstring(xml_part)
    assert planner_root.tag == "planner_message"
    assert planner_root.attrib["id"] == 'msg-"1"<&>'
    assert planner_root.text.strip() == "注意 a < b & </planner_message> 注入"
