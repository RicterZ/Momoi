import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from momoi.models import AgentReply, IncomingMessage, ProviderResponse, ToolCall, TurnDraft
from momoi.observability.context import current_log_context
from momoi.runtime import MomoiDaemon
from momoi.runtime.agent import TurnExecutionSpec
from tests.support import install_scripted_replyer, reply_call, with_owner_recall
from tests.support import config


def response(calls):
    return ProviderResponse([{'type': 'tool_use', 'id': c.id, 'name': c.name, 'input': c.arguments}
                             for c in calls], calls)


@pytest.mark.parametrize('stage', ['goal', 'heartbeat', 'webhook', 'subagent_report'])
def test_owner_message_ends_background_turn_at_tool_boundary(tmp_path, stage):
    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))
    calls = []
    rounds = 0

    async def read(call, *args, **kwargs):
        calls.append(call.id)
        await daemon._receive(IncomingMessage('owner-update', 'owner-update', '在吗',
                                              time.time(), 1, channel=daemon.channel.name))
        return {'ok': True, 'text': '已核实的事实'}

    async def complete(system, messages, tools, **kwargs):
        nonlocal rounds
        rounds += 1
        if stage == 'heartbeat' and rounds == 1:
            return response([ToolCall('begin', 'heartbeat_begin', {'choice': 'custom', 'activity': 'rest'})])
        return response([ToolCall('done-read', 'episode_search', {'query': '提醒'}),
                         ToolCall('not-run', 'episode_search', {'query': '下一步'})])

    async def run():
        daemon.provider = SimpleNamespace(complete=complete)
        daemon.store.begin_turn('background', stage, [])
        work = daemon._run_tool_loop(daemon._system(planner=True), [{'role': 'user', 'content': 'task'}],
                                     daemon.tool_surface.conversation_specs(), [], TurnDraft(),
                                     execution=TurnExecutionSpec(stage, goal_id='g1' if stage == 'goal' else None),
                                     source_event_id='background',
                                     turn_id='background', delivery_channel=daemon.channel)
        daemon.start_active_turn(work, stage=stage, channel=daemon.channel.name)
        with patch.object(daemon.tool_batch.memory_tools, 'execute_async', side_effect=read):
            reply = await asyncio.wait_for(daemon._active_turn, 5)
        daemon.finish_active_turn()
        return reply

    try:
        reply = asyncio.run(run())
        assert isinstance(reply, AgentReply) and reply.yielded
        assert calls == ['done-read']
        assert rounds == (2 if stage == 'heartbeat' else 1)
        exchange = json.loads(daemon.store._db.execute(
            "SELECT payload_json FROM turn_journal WHERE turn_id='background' AND item_type='assistant_exchange' "
            "ORDER BY sequence DESC LIMIT 1"
        ).fetchone()[0])
        results = {item['tool_use_id']: item for item in exchange['results']}
        assert '已核实的事实' in str(results['done-read']['content'])
        assert 'yielded_to_owner' in str(results['not-run']['content'])
    finally:
        daemon.store.close()


def test_interrupted_background_reply_reaches_owner_turn_as_native_history(tmp_path):
    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))
    daemon.channel.quiet_seconds = daemon.channel.max_batch_seconds = 0
    install_scripted_replyer(daemon)
    from momoi.runtime.agent.delivery import BubbleDelivery
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    owner_messages = None
    background_calls = 0
    background_state_at_owner = None

    async def complete(system, messages, tools, **kwargs):
        nonlocal owner_messages, background_calls, background_state_at_owner
        if current_log_context()['stage'] == 'owner':
            owner_messages = messages
            background_state_at_owner = daemon.store._db.execute(
                "SELECT state FROM turns WHERE id='report-turn'").fetchone()[0]
            return ProviderResponse([{'type': 'text', 'text': '给你'}], [])
        background_calls += 1
        return response([reply_call('calendar-share', bubbles=[
            '快看！12月生日日历官方发了！！',
            '链接给你趁路上换桌面！',
        ])])

    async def deliver_first_then_interrupt(stop):
        while not stop.is_set():
            rows = daemon.store.due_outbox()
            if rows:
                daemon.store.mark_sent(rows[0].id)
                await daemon._receive(IncomingMessage(
                    'owner-reply', 'owner-reply', '发我看看',
                    time.time(), 1, channel=daemon.channel.name,
                ))
                daemon.outbox_changed.set()
                return
            await asyncio.sleep(0.01)

    async def owner_answered():
        while owner_messages is None:
            await asyncio.sleep(0.01)

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        stop = asyncio.Event()
        replies = []

        async def requester():
            reply = await daemon._request_webhook_turn('汇报：12月生日日历已发布', 'report-turn', contract='subagent')
            try:
                replies.append(reply)
                daemon.store.commit_subagent_report_reply('report-turn', reply, daemon.channel.name)
            finally:
                daemon._webhook_turn_settled('report-turn')

        request = asyncio.create_task(requester())
        worker = asyncio.create_task(daemon._agent_worker(stop))
        delivery_task = asyncio.create_task(deliver_first_then_interrupt(stop))
        try:
            await asyncio.wait_for(request, 5)
            assert replies[0].yielded
            await asyncio.wait_for(owner_answered(), 5)
        finally:
            stop.set()
            worker.cancel()
            delivery_task.cancel()
            await asyncio.gather(worker, delivery_task, return_exceptions=True)

    try:
        asyncio.run(run())
        assert background_calls == 1
        assert background_state_at_owner == 'completed'
        text = json.dumps(owner_messages, ensure_ascii=False)
        assert '[后台任务' not in text
        assert 'sent_bubbles' not in text
        call_index = next(i for i, message in enumerate(owner_messages)
                          if message['role'] == 'assistant' and 'calendar-share' in json.dumps(message['content']))
        result_index = next(i for i, message in enumerate(owner_messages)
                            if message['role'] == 'user' and 'calendar-share' in json.dumps(message['content'])
                            and 'tool_result' in json.dumps(message['content']))
        owner_index = next(i for i, message in enumerate(owner_messages)
                           if '发我看看' in json.dumps(message['content'], ensure_ascii=False))
        assert call_index < result_index < owner_index
        result_text = json.dumps(owner_messages[result_index]['content'], ensure_ascii=False)
        assert '快看！12月生日日历官方发了！！' in result_text
        assert 'superseded' in result_text
    finally:
        daemon.store.close()


def test_subagent_report_worker_record_enters_planner_transcript_not_replyer(tmp_path):
    from momoi.models import AgentReply
    from momoi.runtime.transcript.replyer import visible_dialogue

    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))
    try:
        report_turn_id = 'subagent-report-committed'
        daemon.store.begin_turn(report_turn_id, 'subagent_report', [report_turn_id])
        daemon.store.append_turn_journal(report_turn_id, 'assistant_exchange', {
            'content': [{'type': 'tool_use', 'id': 'call_1', 'name': 'reply', 'input': {'intent': '分享日历'}}],
            'results': [{'type': 'tool_result', 'tool_use_id': 'call_1', 'content': '{"ok":true,"state":"sent","bubbles":["快看！12月生日日历官方发了！！"]}'}],
        })
        worker_record = (
            'Task: 26b89e8b0f9f 「刷微博找日历」 (succeeded)\n'
            'Result: 国服官微链接 https://weibo.com/7834138407/RtNnqxn2H\n'
            'Output refs: tr_abc'
        )
        daemon.store.commit_subagent_report_reply(
            report_turn_id,
            AgentReply(['快看！12月生日日历官方发了！！']),
            daemon.channel.name,
            worker_record=worker_record,
        )
        # Mark outbox delivered so the user-facing bubble is also visible.
        for row in daemon.store.due_outbox():
            daemon.store.mark_sent(row.id)

        shared = daemon.shared_turn_context('next-owner-turn')
        history_texts = [str(m.get('content')) for m in shared['history']]
        assert any('<worker_report id="W' in text for text in history_texts)
        planner_text = '\n'.join(history_texts)
        assert '26b89e8b0f9f' in planner_text
        assert 'https://weibo.com/7834138407/RtNnqxn2H' in planner_text
        assert 'tr_abc' in planner_text

        replyer_messages = visible_dialogue(shared['rows'])
        replyer_text = json.dumps(replyer_messages, ensure_ascii=False)
        assert '快看！12月生日日历官方发了！！' in replyer_text
        assert '26b89e8b0f9f' not in replyer_text
        assert 'worker_report' not in replyer_text
    finally:
        daemon.store.close()


def test_yielded_heartbeat_records_activity_and_reschedules(tmp_path):
    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))

    async def yielded(*args, **kwargs):
        return AgentReply([], yielded=True)

    async def run():
        daemon.store._db.execute("UPDATE self_state SET next_heartbeat_at=? WHERE id=1", (time.time() - 1,))
        daemon.store._db.commit()
        assert daemon.store.claim_due_heartbeat(replace(daemon.config.heartbeat, enabled=True),
                                                daemon.config.notifications)
        with patch.object(daemon, '_run_tool_loop', side_effect=yielded):
            await daemon._complete_heartbeat_turn(asyncio.Event())

    try:
        before = time.time()
        asyncio.run(run())
        state = daemon.store.self_state()
        assert state['activity'] == '主人发来消息，心跳让出'
        assert state['next_heartbeat_at'] >= before + daemon.config.heartbeat.min_interval_seconds - 1
        assert daemon.store._db.execute(
            "SELECT state FROM turns WHERE workflow_kind='heartbeat'").fetchone()[0] == 'completed'
    finally:
        daemon.store.close()
