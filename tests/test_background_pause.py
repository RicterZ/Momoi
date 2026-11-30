import asyncio
import json
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from momoi.models import IncomingMessage, ProviderResponse, ToolCall, TurnDraft
from momoi.observability.context import current_log_context
from momoi.runtime import MomoiDaemon
from momoi.runtime.agent import TurnExecutionSpec
from tests.support import install_scripted_replyer, reply_call, with_owner_recall
from tests.support import config


def response(calls):
    return ProviderResponse([{'type': 'tool_use', 'id': c.id, 'name': c.name, 'input': c.arguments}
                             for c in calls], calls)


@pytest.mark.parametrize('stage', ['goal', 'heartbeat', 'webhook'])
@pytest.mark.parametrize('stop_owner', [False, True])
def test_background_yields_and_rebuilds_after_owner(tmp_path, stage, stop_owner):
    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))
    daemon.channel.quiet_seconds = daemon.channel.max_batch_seconds = 0
    install_scripted_replyer(daemon)
    calls = []
    owner_done = False
    started = False
    resumed = False
    begin_done = False
    setup_goal = contested = None
    draft = TurnDraft()

    async def read(call, *args, **kwargs):
        calls.append(call.id)
        if call.id == 'done-read':
            await daemon._receive(IncomingMessage('owner-update', 'owner-update', '现在不用提醒了',
                                                  time.time(), 1, channel=daemon.channel.name))
        return {'ok': True, 'text': '已核实的事实'}

    async def complete(system, messages, tools, **kwargs):
        nonlocal started, owner_done, resumed, begin_done
        current = current_log_context()['stage']
        if current == 'owner':
            staged = [goal_id for goal_id in draft.goals if goal_id not in {setup_goal, contested}]
            assert len(staged) == 1 and daemon.store.goal(staged[0]) is None
            assert daemon.store.goal(contested)['next_action'] == '检查'
            owner_draft = TurnDraft()
            daemon.agenda_tools.execute(ToolCall('owner-cancel', 'goal_cancel', {
                'goal_id': contested, 'reason': '用户取消'}), owner_draft, source_event_id='owner')
            daemon.store.commit_goal_draft(owner_draft)
            assert "[后台任务已暂停]" in json.dumps(messages, ensure_ascii=False)
            assert "已核实的事实" in json.dumps(messages, ensure_ascii=False)
            if stop_owner:
                await daemon._receive(IncomingMessage('stop', 'stop', '/stop', time.time(), 1,
                                                      channel=daemon.channel.name))
                await asyncio.sleep(0)
            owner_done = True
            return ProviderResponse([{'type': 'text', 'text': '知道了'}], [])
        if stage == 'heartbeat' and not begin_done:
            begin_done = True
            return response([ToolCall('begin', 'heartbeat_begin', {'choice': 'custom', 'activity': 'rest'})])
        if not started:
            started = True
            return response([ToolCall('stale-update', 'goal_update', {
                                 'goal_id': contested, 'status': 'active', 'next_action': '暂停前',
                                 'next_review_at': '2099-01-01T00:00:00+00:00'}),
                             ToolCall('staged-goal', 'goal_create', {
                                 'title': '稍后核实', 'success_criteria': '已核实', 'next_action': '核实',
                                 'next_review_at': '2099-01-01T00:00:00+00:00'}),
                             ToolCall('done-read', 'episode_search', {'query': '提醒'}),
                             *([reply_call('stale-reply', bubbles=['不要补发'])] if stage != 'heartbeat' else []),
                             ToolCall('not-run', 'episode_search', {'query': '下一步'})])
        assert owner_done
        assert contested not in draft.goals
        staged = [goal_id for goal_id in draft.goals if goal_id != setup_goal]
        if staged:
            return response([ToolCall('withdraw', 'goal_cancel', {'goal_id': staged[0], 'reason': '不用了'})])
        text = json.dumps(messages, ensure_ascii=False)
        assert '现在不用提醒了' in text
        assert '已核实的事实' in text
        assert 'paused_for_owner' in text
        assert 'OLD_TRANSCRIPT_SENTINEL' not in text
        assert 'FRESH_TASK' in text
        receipt_index = next(i for i, message in enumerate(messages)
                             if '[后台任务执行记录]' in str(message.get('content'))
                             and '已核实的事实' in str(message.get('content')))
        owner_index = next(i for i, message in enumerate(messages)
                           if '现在不用提醒了' in str(message.get('content')))
        assert receipt_index < owner_index
        receipt = messages[receipt_index]['content']
        assert '记录时间：' in receipt
        payload = json.loads(receipt[receipt.index('{'):])
        assert payload['result']['ok'] is True
        assert payload['result']['text'] == '已核实的事实'
        assert '已核实的事实' not in messages[-1]['content']
        assert calls == ['done-read']
        resumed = True
        # These tests exercise scheduler/context behavior, not the stage's close schema.
        if stage == 'heartbeat' and draft.heartbeat_activity is None:
            return response([ToolCall('activity', 'heartbeat_activity', {
                'activity': 'reading', 'result': '无需提醒，已收尾', 'next_check_minutes': 30, 'reason': 'owner done'})])
        if stage == 'goal' and not draft.goals:
            return response([ToolCall('review', 'goal_review', {'status': 'done', 'result': 'owner handled'})])
        return ProviderResponse([], [])

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        daemon.store.begin_turn('background', stage, [])
        if stage == 'goal':
            daemon.agenda_tools.execute(ToolCall('create', 'goal_create', {
                'title': '提醒', 'success_criteria': '已提醒', 'next_action': '检查',
                'next_review_at': '2099-01-01T00:00:00+00:00'}), draft, source_event_id='setup')
            goal_id = next(iter(draft.goals))
            daemon.store.commit_goal_draft(draft)
            draft.goals.clear()
        else:
            goal_id = None
        nonlocal setup_goal, contested
        setup_goal = goal_id
        setup = TurnDraft()
        daemon.agenda_tools.execute(ToolCall('contested', 'goal_create', {
            'title': '并发', 'success_criteria': '完成', 'next_action': '检查',
            'next_review_at': '2099-01-01T00:00:00+00:00'}), setup, source_event_id='setup')
        contested = next(iter(setup.goals))
        daemon.store.commit_goal_draft(setup)
        work = daemon._run_tool_loop(daemon._system(planner=True),
                [{'role': 'user', 'content': 'OLD_TRANSCRIPT_SENTINEL'}],
                daemon.tool_surface.conversation_specs(), [], draft,
                execution=TurnExecutionSpec(stage, goal_id=goal_id), source_event_id='background',
                turn_id='background', delivery_channel=daemon.channel,
                resume_input=lambda: 'FRESH_TASK')
        daemon.start_active_turn(work, stage=stage, channel=daemon.channel.name)
        with patch.object(daemon.tool_batch.memory_tools, 'execute_async', side_effect=read):
            if stop_owner:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(daemon.await_background_turn(asyncio.Event()), 5)
            else:
                await asyncio.wait_for(daemon.await_background_turn(asyncio.Event()), 5)
                assert resumed
            assert calls == ['done-read']
            assert daemon._background_pause is None
            if not stop_owner:
                assert [goal_id for goal_id in draft.goals if goal_id != setup_goal] == []
            assert daemon.store._db.execute(
                "SELECT COUNT(*) FROM goals WHERE title='稍后核实'").fetchone()[0] == 0
            assert daemon.store.goal(contested)['status'] == 'cancelled'
        daemon.finish_active_turn()
    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_webhook_reply_generation_yields_without_sending_stale_text(tmp_path):
    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))
    daemon.channel.quiet_seconds = daemon.channel.max_batch_seconds = 0
    install_scripted_replyer(daemon)
    from momoi.runtime.agent.delivery import BubbleDelivery
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    background_calls = 0
    owner_done = False

    async def generate(call, request):
        await daemon._receive(IncomingMessage('during-reply', 'during-reply', '不用通知我了',
                                              time.time(), 1, channel=daemon.channel.name))
        return ['旧通知']

    async def complete(system, messages, tools, **kwargs):
        nonlocal background_calls, owner_done
        if current_log_context()['stage'] == 'owner':
            text = json.dumps(messages, ensure_ascii=False)
            assert '被取消，未发送给用户' in text
            assert '已经成功发送给用户' not in text
            assert '旧通知' not in text  # Only delivery receipts, never generated-but-unsent text.
            owner_done = True
            return ProviderResponse([{'type': 'text', 'text': '收到'}], [])
        background_calls += 1
        if background_calls == 1:
            return response([reply_call('notice', bubbles=['旧通知'])])
        assert owner_done
        assert '不用通知我了' in json.dumps(messages, ensure_ascii=False)
        assert '[后台任务恢复评估]' in json.dumps(messages, ensure_ascii=False)
        return ProviderResponse([{'type': 'text', 'text': '无需继续通知，结束事件处理'}], [])

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        stop = asyncio.Event()
        future = asyncio.get_running_loop().create_future()
        daemon.webhook_requests.put_nowait(('检查并通知', 'webhook-paused', future))
        with patch.object(daemon.tool_batch.replyer, 'generate', side_effect=generate):
            worker = asyncio.create_task(daemon._agent_worker(stop))
            try:
                await asyncio.wait_for(asyncio.shield(future), 5)
                assert background_calls == 2
                assert not daemon.store.due_outbox()
                assert daemon.store.reply_delivery('webhook-paused', 'notice')['bubbles'] == []
            finally:
                stop.set()
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_format_background_pause_context_separates_sent_and_superseded_replies():
    from momoi.runtime.interruptions import format_background_pause_context

    receipts = [
        {
            'recorded_at': 1796034134.0,
            'tool': 'reply',
            'arguments': {},
            'result': {
                'ok': True,
                'state': 'interrupted',
                'channel': 'onebot',
                'bubbles': [
                    '快看！12月生日日历官方发了！！',
                    '我和小绿都在上面！',
                    'emotion://smug-dance',
                ],
                'deliveries': [
                    {'outbox_id': 1, 'kind': 'text', 'text': '快看！12月生日日历官方发了！！', 'state': 'sent'},
                    {'outbox_id': 2, 'kind': 'text', 'text': '我和小绿都在上面！', 'state': 'sent'},
                    {'outbox_id': 3, 'kind': 'image', 'text': 'emotion://smug-dance', 'state': 'sent'},
                    {'outbox_id': 4, 'kind': 'text', 'state': 'superseded', 'error': 'owner_message_superseded_outbox'},
                ],
                'pending': 0,
                'cancelled': 1,
                'failed': 0,
            },
            'is_error': False,
        },
        {
            'recorded_at': 1796034130.0,
            'tool': 'episode_search',
            'arguments': {'query': '日历'},
            'result': {'ok': True, 'matches': []},
            'is_error': False,
        },
    ]

    rendered = format_background_pause_context(receipts, format_timestamp=lambda _: '2026-11-30 18:22:14')
    assert '[后台任务已暂停]' in rendered
    assert '已经成功发送给用户' in rendered
    assert '- [2026-11-30 18:22:14] 快看！12月生日日历官方发了！！' in rendered
    assert '- [2026-11-30 18:22:14] 我和小绿都在上面！' in rendered
    assert '- [2026-11-30 18:22:14] emotion://smug-dance' in rendered
    assert '另有 1 条后续气泡因用户插话被取消未发出' in rendered
    assert '上面列出的 3 条均已实际送达' in rendered
    assert 'superseded' not in rendered
    assert '"state": "interrupted"' not in rendered
    assert 'episode_search' in rendered


def test_format_background_pause_context_handles_uncertain_and_empty_receipts():
    from momoi.runtime.interruptions import format_background_pause_context

    empty = format_background_pause_context([])
    assert '[后台任务已暂停]' in empty
    assert '尚未完成任何工具调用' in empty

    uncertain = format_background_pause_context([
        {
            'recorded_at': 1796034134.0,
            'tool': 'reply',
            'arguments': {},
            'result': {
                'ok': False,
                'state': 'uncertain',
                'bubbles': [],
                'uncertain_bubbles': ['可能已经发出的一条'],
                'deliveries': [{'outbox_id': 9, 'kind': 'text', 'state': 'uncertain'}],
                'pending': 0,
                'cancelled': 0,
                'failed': 0,
            },
            'is_error': False,
        }
    ])
    assert '已经成功发送给用户' not in uncertain
    assert '投递状态不确定' in uncertain
    assert '可能已经发出的一条' in uncertain


def test_partially_sent_background_reply_is_clearly_shown_as_delivered_to_owner(tmp_path):
    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))
    daemon.channel.quiet_seconds = daemon.channel.max_batch_seconds = 0
    install_scripted_replyer(daemon)
    from momoi.runtime.agent.delivery import BubbleDelivery
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    owner_messages = None
    background_calls = 0

    async def complete(system, messages, tools, **kwargs):
        nonlocal owner_messages, background_calls
        if current_log_context()['stage'] == 'owner':
            owner_messages = messages
            return ProviderResponse([{'type': 'text', 'text': '收到，我给你找原图'}], [])
        background_calls += 1
        if background_calls == 1:
            return response([reply_call('calendar-share', bubbles=[
                '快看！12月生日日历官方发了！！',
                '链接给你趁路上换桌面！',
            ])])
        return ProviderResponse([{'type': 'text', 'text': '结束'}], [])

    async def deliver_first_then_interrupt(stop):
        while not stop.is_set():
            rows = daemon.store.due_outbox()
            if rows:
                first = rows[0]
                daemon.store.mark_sent(first.id)
                # Owner replies after the first bubble is sent and before the second bubble goes out.
                await daemon._receive(IncomingMessage(
                    'owner-reply', 'owner-reply', '发我看看',
                    time.time(), 1, channel=daemon.channel.name,
                ))
                daemon.outbox_changed.set()
                return
            await asyncio.sleep(0.01)

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        stop = asyncio.Event()
        future = asyncio.get_running_loop().create_future()
        daemon.webhook_requests.put_nowait(('汇报：12月生日日历已发布', 'subagent-report-paused', future))
        worker = asyncio.create_task(daemon._agent_worker(stop))
        delivery_task = asyncio.create_task(deliver_first_then_interrupt(stop))
        try:
            await asyncio.wait_for(asyncio.shield(future), 5)
            await delivery_task
        finally:
            stop.set()
            worker.cancel()
            delivery_task.cancel()
            await asyncio.gather(worker, delivery_task, return_exceptions=True)

        assert owner_messages is not None
        owner_text = json.dumps(owner_messages, ensure_ascii=False)
        assert '已经成功发送给用户' in owner_text
        assert '快看！12月生日日历官方发了！！' in owner_text
        assert '另有 1 条后续气泡因用户插话被取消未发出' in owner_text
        assert '链接给你趁路上换桌面！' not in owner_text
        assert 'owner_message_superseded_outbox' not in owner_text
    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_paused_subagent_report_exposes_worker_summary_and_unnotified_directive_to_owner(tmp_path):
    daemon = MomoiDaemon(replace(config(str(tmp_path)), owner_continuation_seconds=0))
    daemon.channel.quiet_seconds = daemon.channel.max_batch_seconds = 0
    install_scripted_replyer(daemon)
    from momoi.runtime.agent.delivery import BubbleDelivery
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    owner_messages = None
    background_calls = 0

    task = daemon.store.create_subagent_task('hb-1', daemon.channel.name, '刷微博找日历', '刷微博')
    claimed = daemon.store.claim_subagent_task()
    worker_turn_id = 'worker-turn-1'
    daemon.store.begin_turn(worker_turn_id, 'subagent', [f'subagent:{claimed["id"]}'])
    daemon.store.attach_subagent_turn(claimed['id'], worker_turn_id)
    daemon.store.finish_subagent_task(
        claimed['id'],
        'succeeded',
        '国服官微已发布 12 月生日日历，链接：https://weibo.com/7834138407/RtNnqxn2H',
        ['tr_cal_1'],
    )
    daemon.store.complete_background_turn(worker_turn_id)

    async def complete(system, messages, tools, **kwargs):
        nonlocal owner_messages, background_calls
        if current_log_context()['stage'] == 'owner':
            owner_messages = messages
            return ProviderResponse([{'type': 'text', 'text': '我直接用刚才查到的微博链接给你下原图'}], [])
        background_calls += 1
        if background_calls == 1:
            return response([reply_call('calendar-share', bubbles=[
                '快看！12月生日日历官方发了！！',
                '链接给你！',
            ])])
        return ProviderResponse([{'type': 'text', 'text': '结束'}], [])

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

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        stop = asyncio.Event()
        future = asyncio.get_running_loop().create_future()
        daemon._webhook_routes['subagent-report-1'] = (
            daemon.channel.name, worker_turn_id, 'subagent', '',
        )
        daemon.webhook_requests.put_nowait(('Worker 已完成', 'subagent-report-1', future))
        worker = asyncio.create_task(daemon._agent_worker(stop))
        delivery_task = asyncio.create_task(deliver_first_then_interrupt(stop))
        try:
            await asyncio.wait_for(asyncio.shield(future), 5)
            await delivery_task
        finally:
            stop.set()
            worker.cancel()
            delivery_task.cancel()
            await asyncio.gather(worker, delivery_task, return_exceptions=True)

        assert owner_messages is not None
        owner_text = json.dumps(owner_messages, ensure_ascii=False)
        assert '暂停的后台任务正在处理 Worker 汇报' in owner_text
        assert task['id'] in owner_text
        assert 'https://weibo.com/7834138407/RtNnqxn2H' in owner_text
        assert 'tr_cal_1' in owner_text
        assert '刚完成但尚未结束汇报的 Worker 任务' in owner_text
        assert '已经成功发送给用户' in owner_text
        assert '快看！12月生日日历官方发了！！' in owner_text
    try:
        asyncio.run(run())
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
