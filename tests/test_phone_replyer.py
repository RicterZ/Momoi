from pathlib import Path

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from momoi.models import IncomingMessage, ProviderResponse, ToolCall
from momoi.runtime.agent.phone_replyer import PhoneReplyer
from tests.support import config


def _phone_store_mock(
    *,
    long_term_memories='',
    current_state='',
    self_state='',
    history=(),
    exchanges=None,
    memory_events=(),
    snapshot_overrides=None,
):
    store = Mock()
    store.transcript_memory_context.return_value = {
        'snapshot': {'1': {'id': 1, 'content': long_term_memories}} if long_term_memories else {},
        'snapshot_overrides': dict(snapshot_overrides or {}),
        'events': list(memory_events),
    }
    store._memory_context.side_effect = lambda rows: long_term_memories if list(rows) else ''
    store.scoped_memory_context.return_value = current_state
    store.self_state_context.return_value = self_state
    store.turn_exchanges.return_value = dict(exchanges or {})
    store.phone_history_rows.return_value = list(history)
    return store


@pytest.mark.parametrize('output', ['你好', '[WAIT]', 'tool', ''])
def test_phone_prompt_and_tool_free_completion(tmp_path, output):
    cfg = config(str(tmp_path))
    store = _phone_store_mock(
        long_term_memories='常驻记忆',
        current_state='当前状态',
        self_state='{"activity": {"text": "休息"}}',
        history=[
            {'turn_id': 'old', 'role': 'user', 'content': '之前的话'},
            {'turn_id': 'old', 'role': 'assistant', 'content': '之前的回应'},
        ],
    )
    async def complete(system, messages, tools):
        assert tools == []
        assert isinstance(system, list) and len(system) == 1
        assert system[0]['cache_control'] == {'type': 'ephemeral'}
        system_text = system[0]['text']
        assert '没有工具' in system_text and '[WAIT]' in system_text
        assert cfg.soul_prompt in system_text
        assert '后台 Planner 正在并行判断及执行' not in system_text
        assert messages[1] == {'role': 'user', 'content': '之前的话'}
        assert messages[2] == {
            'role': 'assistant',
            'content': [{'type': 'text', 'text': '之前的回应', 'cache_control': {'type': 'ephemeral'}}],
        }
        assert messages[3] == {'role': 'user', 'content': '现在的话'}
        assert '常驻记忆' in str(messages[0])
        assert '当前状态' not in str(messages[0]) and '当前时间' not in str(messages[0])
        assert '当前状态' in str(messages[-1]) and '当前时间' in str(messages[-1])
        assert '后台 Planner 正在并行判断及执行' in str(messages[-1])
        return ProviderResponse([{'type': 'text', 'text': output}],
                                [ToolCall('x', 'qq_poke', {})] if output == 'tool' else [])
    replyer = PhoneReplyer(cfg, store, SimpleNamespace(complete=complete))
    event = IncomingMessage('e', 'm', '现在的话', 1, 1, channel='qq_call')
    if output in {'tool', ''}:
        with pytest.raises(ValueError):
            asyncio.run(replyer.generate([event], 'now'))
    else:
        assert asyncio.run(replyer.generate([event], 'now')) == ('' if output == '[WAIT]' else output)
    store.transcript_memory_context.assert_called_once_with(['old'], track_boundary=False)
    store.record_turn_usage.assert_called_once()




@pytest.mark.parametrize('output,stale', [('你好', False), ('[WAIT]', False), ('你好', True)])
def test_phone_executor_delivery_and_archive(tmp_path, output, stale):
    from unittest.mock import AsyncMock
    from momoi.runtime import MomoiDaemon
    from momoi.channel.onebot.voice_call.channel import QQCallChannel
    daemon = MomoiDaemon(config(str(tmp_path)))
    channel = QQCallChannel(SimpleNamespace(), '123', object(), tts_enabled=True)
    channel.session_id = 'call'
    channel.status = {'phase': 'connected'}
    event = IncomingMessage('e', 'm', '你好', 1, 1, channel='qq_call',
                            delivery_context=channel.routing_context())
    daemon._phone_planner = AsyncMock(return_value={'result': '', 'draft': None})
    daemon.store.add_event(event)
    daemon.store.begin_turn('now', 'owner', ['e'])
    async def complete(system, messages, tools):
        assert tools == []
        if stale:
            channel.generation += 1
        return ProviderResponse([{'type': 'text', 'text': output}], [])
    daemon.provider = SimpleNamespace(complete=complete)
    daemon.bubble_delivery.send_voice = AsyncMock(return_value=SimpleNamespace(result={'ok': True}))
    daemon.bubble_delivery.wait_reply = AsyncMock(return_value={'ok': True})
    try:
        if stale:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(daemon._complete_batch([event], 'now', channel))
            daemon.bubble_delivery.send_voice.assert_not_called()
        else:
            asyncio.run(daemon._complete_batch([event], 'now', channel))
            assert daemon.store._db.execute("SELECT state FROM turns WHERE id='now'").fetchone()[0] == 'completed'
            exchanges = daemon.store.turn_exchanges(['now'])
            assert ('now' in exchanges) is (output != '[WAIT]')
            if output == '[WAIT]':
                daemon.bubble_delivery.send_voice.assert_not_called()
            else:
                daemon.bubble_delivery.send_voice.assert_awaited_once()
                daemon.bubble_delivery.wait_reply.assert_awaited_once()
    finally:
        daemon.store.close()


def test_phone_removes_chat_actions_before_tts(tmp_path):
    store = _phone_store_mock()
    async def complete(system, messages, tools):
        return ProviderResponse([{'type': 'text', 'text': '我在听呢\n\nemotion://content-sigh\nqq://poke'}], [])
    replyer = PhoneReplyer(config(str(tmp_path)), store, SimpleNamespace(complete=complete))
    assert asyncio.run(replyer.generate([], 'now')) == '我在听呢'


@pytest.mark.parametrize('effort', [None, '', 'off', 'high'])
def test_phone_runtime_thinking_override(tmp_path, effort):
    from dataclasses import replace
    from momoi.integrations.request_context import requested_thinking_effort
    cfg = replace(config(str(tmp_path)), thinking_stages={
        'replyer': 'high', **({'phone_replyer': effort} if effort is not None else {}),
    })
    store = _phone_store_mock()
    async def complete(system, messages, tools):
        assert requested_thinking_effort('medium') == ('off' if effort is None else effort or 'medium')
        return ProviderResponse([{'type': 'text', 'text': '你好'}], [])
    asyncio.run(PhoneReplyer(cfg, store, SimpleNamespace(complete=complete)).generate([], 'now'))


def test_phone_prompt_dashboard_edit_is_used_next_request(tmp_path):
    from dataclasses import replace
    from momoi.dashboard.settings import DashboardSettings
    cfg = replace(config(str(tmp_path)), soul_prompt_path=tmp_path / 'SOUL.md',
                  heartbeat_prompt_path=tmp_path / 'HEARTBEAT.md')
    settings = DashboardSettings.from_config(cfg)
    assert settings.read('phone_replyer')['filename'] == 'PHONE_REPLYER.md'
    assert '语音通话' in settings.read('phone_replyer')['content']
    settings.update('phone_replyer', '电话自定义表达要求')
    assert (tmp_path / 'PHONE_REPLYER.md').read_text() == '电话自定义表达要求'
    store = _phone_store_mock()
    async def complete(system, messages, tools):
        assert isinstance(system, list) and '电话自定义表达要求' in system[0]['text']
        return ProviderResponse([{'type': 'text', 'text': '你好'}], [])
    asyncio.run(PhoneReplyer(cfg, store, SimpleNamespace(complete=complete)).generate([], 'now'))
    assert settings.update('phone_replyer', '')['content'].strip()


@pytest.mark.parametrize('fail', [False, True])
def test_phone_stream_buffers_paragraphs_and_flushes_only_on_success(tmp_path, fail):
    from momoi.llm.streaming import ProviderEvent
    store = _phone_store_mock()
    sent = []
    async def stream(*args):
        yield ProviderEvent('text_delta', '好\n')
        assert sent == []
        yield ProviderEvent('text_delta', '\n我觉')
        assert sent == ['好']
        yield ProviderEvent('reasoning_delta', 'not spoken')
        yield ProviderEvent('text_delta', '得可以\n\n最后一句')
        assert sent == ['好', '我觉得可以']
        if fail:
            raise RuntimeError('disconnected')
        yield ProviderEvent('response', data=ProviderResponse(
            [{'type': 'text', 'text': '好\n\n我觉得可以\n\n最后一句'}], []))
    async def enqueue(text):
        sent.append(text)
    replyer = PhoneReplyer(config(str(tmp_path)), store, SimpleNamespace(stream=stream))
    if fail:
        with pytest.raises(RuntimeError):
            asyncio.run(replyer.generate([], 'now', enqueue))
        assert sent == ['好', '我觉得可以']
    else:
        asyncio.run(replyer.generate([], 'now', enqueue))
        assert sent == ['好', '我觉得可以', '最后一句']


def test_phone_end_marker_flushes_tail_and_ignores_trailing_output(tmp_path):
    from momoi.llm.streaming import ProviderEvent
    store = _phone_store_mock()
    sent = []
    async def stream(*args):
        yield ProviderEvent('text_delta', '好\n\n我觉得可以[EN')
        assert sent == ['好']
        yield ProviderEvent('text_delta', 'D]不要朗读')
        assert sent == ['好', '我觉得可以']
        yield ProviderEvent('text_delta', '更多不要朗读')
        yield ProviderEvent('response', data=ProviderResponse(
            [{'type': 'text', 'text': '好\n\n我觉得可以[END]不要朗读'}], []))
    async def enqueue(text):
        sent.append(text)
    result = asyncio.run(PhoneReplyer(config(str(tmp_path)), store, SimpleNamespace(stream=stream)).generate([], 'now', enqueue))
    assert result == '好\n\n我觉得可以'
    assert sent == ['好', '我觉得可以']


def test_phone_stream_timeout_does_not_speak_incomplete_tail(tmp_path, monkeypatch):
    from momoi.llm.streaming import ProviderEvent
    import momoi.runtime.agent.phone_replyer as module
    original = asyncio.wait_for
    async def short_timeout(awaitable, timeout):
        return await original(awaitable, .01)
    monkeypatch.setattr(module.asyncio, 'wait_for', short_timeout)
    store = _phone_store_mock()
    sent = []
    async def stream(*args):
        yield ProviderEvent('text_delta', '好\n\n我觉')
        await asyncio.sleep(60)
    async def enqueue(text):
        sent.append(text)
    with pytest.raises(ValueError, match='idle timeout'):
        asyncio.run(PhoneReplyer(config(str(tmp_path)), store, SimpleNamespace(stream=stream)).generate([], 'now', enqueue))
    assert sent == ['好']


def test_phone_turn_window_rotates_in_blocks_and_preserves_pairs():
    from momoi.storage.conversation.replyer import select_phone_turns
    def rows(n):
        return [{'turn_id': str(i), 'role': role, 'content': str(i), 'id': i * 2 + j}
                for i in range(n) for j, role in enumerate(('user', 'assistant'))]
    selected = select_phone_turns(rows(8), [])
    for n in range(9, 17):
        selected = select_phone_turns(rows(n), selected)
        assert len(selected) == n * 2
    selected = select_phone_turns(rows(17), selected)
    assert len(selected) == 18
    assert selected[0]['turn_id'] == '8'
    assert [r['role'] for r in selected] == ['user', 'assistant'] * 9
    huge = rows(1)
    huge[0]['content'] = '古' * 30000
    assert select_phone_turns(huge, []) == []


@pytest.mark.parametrize("called_tool", [False, True])
def test_phone_sidecar_reports_results_without_direct_speech(tmp_path, called_tool):
    from unittest.mock import AsyncMock
    from momoi.runtime import MomoiDaemon
    from momoi.models import ToolCall
    daemon = MomoiDaemon(config(str(tmp_path)))
    channel = SimpleNamespace(name='qq_call')
    event = IncomingMessage('e', 'm', '查一下', 1, 1, channel='qq_call')
    async def loop(system, messages, tools, events, draft, **kwargs):
        names = {tool['name'] for tool in tools}
        assert 'phone_result' in names
        assert {'reply', 'wait'} <= names
        assert tools == daemon.tool_surface.conversation_specs()
        from momoi.runtime.agent.harness import TurnHarness
        permitted = kwargs['execution'].permitted_tools
        assert permitted == daemon.tool_surface.permitted_names('owner') - {'reply', 'wait'}
        harness = TurnHarness.for_stage('owner', permitted_tool_names=permitted)
        for name in ('reply', 'wait'):
            assert harness.validate([ToolCall('blocked', name, {})]) == 'tool_not_allowed'
        assert harness.validate([ToolCall('allowed', 'phone_result', {'result': ''})]) is None
        workflow = kwargs['workflow']
        assert not workflow.is_complete()
        if called_tool:
            draft.tool_calls.append({'tool': 'web_fetch', 'ok': False})
        report = await workflow.execute_tool(ToolCall('done', 'phone_result', {'result': '查询失败，服务不可用'}))
        assert report['forwarded_to_phone_replyer'] is called_tool
        assert workflow.is_complete()
    daemon._run_tool_loop = loop
    daemon._render_batch = lambda _: '查一下'
    daemon._phone_planner_context = lambda *args: ([], __import__('momoi.models', fromlist=['TurnDraft']).TurnDraft())
    try:
        result = asyncio.run(daemon._phone_planner([event], 'now', channel))
        assert result['result'] == ('查询失败，服务不可用' if called_tool else '')
    finally:
        daemon.store.close()


def test_phone_sidecar_reaction_does_not_wait_for_planner(tmp_path):
    from momoi.runtime import MomoiDaemon
    from momoi.models import TurnDraft
    from unittest.mock import AsyncMock
    daemon = MomoiDaemon(config(str(tmp_path)))
    async def run():
        reacted = asyncio.Event()
        channel = SimpleNamespace(name='qq_call', context_valid=lambda _: True)
        event = IncomingMessage('e', 'm', '帮我查询', 1, 1, channel='qq_call')
        daemon.store.add_event(event)
        daemon.store.begin_turn('now', 'owner', ['e'])
        async def planner(*args):
            await asyncio.wait_for(reacted.wait(), 1)
            return {'result': '查询成功：结果为42', 'draft': TurnDraft()}
        calls = []
        async def complete(system, messages, tools):
            assert tools == []
            calls.append(str(messages))
            if len(calls) == 1:
                reacted.set()
                text = '我看看'
            else:
                assert '查询成功：结果为42' in str(messages)
                text = '结果是42'
            return ProviderResponse([{'type': 'text', 'text': text}], [])
        daemon.provider = SimpleNamespace(complete=complete)
        daemon._phone_planner = planner
        daemon.bubble_delivery.send_voice = AsyncMock(return_value=SimpleNamespace(result={'ok': True}))
        daemon.bubble_delivery.wait_reply = AsyncMock(return_value={'ok': True})
        await daemon._complete_phone_batch([event], 'now', channel)
        assert len(calls) == 2
        assert [call.args[0] for call in daemon.bubble_delivery.send_voice.await_args_list] == ['我看看', '结果是42']
    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_sidecar_keeps_owner_prefix_and_puts_protocol_in_latest_user(tmp_path):
    from momoi.runtime import MomoiDaemon
    from unittest.mock import patch
    daemon = MomoiDaemon(config(str(tmp_path)))
    event = IncomingMessage('e', 'm', '打开灯', 1, 1, channel='qq_call')
    prefix = [{'role': 'user', 'content': 'stable-prefix'},
              {'role': 'assistant', 'content': 'stable-history'}]
    shared = {'messages': prefix, 'memories': {}, 'history': [], 'rows': []}
    channel = SimpleNamespace(content_blocks=lambda _: [])
    try:
        with patch.object(daemon, 'owner_context_baseline'), \
             patch.object(daemon, 'shared_turn_context', return_value=shared):
            messages, draft = daemon._phone_planner_context([event], 'now', channel)
        assert messages[:-1] == prefix
        assert messages[-1]['role'] == 'user'
        assert 'phone_result' in str(messages[-1]['content'])
        assert 'reply 省略 channel' not in str(messages[-1]['content'])
        assert '打开灯' in str(messages[-1]['content'])
        assert messages[-1]['content'][-1]['cache_control'] == {'type': 'ephemeral'}
    finally:
        daemon.store.close()


def test_text_owner_and_phone_sidecar_share_prefix_system_and_tools(tmp_path):
    from unittest.mock import patch, AsyncMock
    from momoi.runtime import MomoiDaemon
    from momoi.models import AgentReply
    daemon = MomoiDaemon(config(str(tmp_path)))
    prefix = [{'role': 'user', 'content': 'shared prefix'},
              {'role': 'assistant', 'content': 'shared history'}]
    shared = {'messages': prefix, 'memories': {}, 'history': [], 'rows': [],
              'transcript': SimpleNamespace(orphaned=[])}
    captures = []
    text = IncomingMessage('text', 'text', '文字请求', 1, 1, channel=daemon.channel.name)
    phone = IncomingMessage('phone', 'phone', '电话请求', 2, 2, channel='qq_call')
    channel = SimpleNamespace(name='qq_call', content_blocks=lambda _: [])
    async def loop(system, messages, tools, events, draft, **kwargs):
        captures.append((system, messages, tools, kwargs))
        if kwargs.get('workflow'):
            await kwargs['workflow'].execute_tool(ToolCall('result', 'phone_result', {'result': ''}))
            return {'ok': True}
        return AgentReply([])
    async def run():
        daemon.store.add_event(text)
        daemon.store.begin_turn('text-turn', 'owner', ['text'])
        daemon.store.begin_turn('phone-turn', 'owner', [])
        with patch.object(daemon, 'owner_context_baseline'), \
             patch.object(daemon, 'shared_turn_context', return_value=shared), \
             patch.object(daemon, '_run_tool_loop', side_effect=loop), \
             patch.object(daemon, '_complete_phone_batch', new_callable=AsyncMock) as phone_executor:
            await daemon._complete_batch([text], 'text-turn', daemon.channel)
            phone_executor.assert_not_called()
            await daemon._phone_planner([phone], 'phone-turn', channel)
        owner, sidecar = captures
        assert owner[0] == sidecar[0]
        assert owner[2] == sidecar[2]
        assert owner[1][:-1] == sidecar[1][:-1] == prefix
        assert owner[3]['execution'].stage == sidecar[3]['execution'].stage == 'owner'
        assert owner[3].get('workflow') is None
        assert sidecar[3]['workflow'] is not None
        assert '文字请求' in str(owner[1][-1])
        assert '电话请求' in str(sidecar[1][-1])
        assert 'phone_result' in str(sidecar[1][-1])
        assert daemon.store._db.execute("SELECT state FROM turns WHERE id='text-turn'").fetchone()[0] == 'completed'
    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_shared_transcript_prefix_is_identical_for_owner_and_background_stages(tmp_path):
    from momoi.runtime import MomoiDaemon
    daemon = MomoiDaemon(config(str(tmp_path)))
    try:
        daemon.store.begin_turn('prefix-turn', 'owner', [])
        first = daemon.shared_turn_context('prefix-turn')
        second = daemon.shared_turn_context('prefix-turn')
        assert first['messages'] == second['messages']
        assert first['history'] == second['history']
        assert first['transcript'] == second['transcript']
        # These workflows all consume the canonical shared_turn_context prefix;
        # their stage contract is appended only after this boundary.
        source = Path(__file__).resolve().parents[1] / 'src/momoi/runtime'
        expected = {
            'workflows/owner/workflow.py', 'workflows/heartbeat.py',
            'workflows/webhook.py',
            'workflows/crontab.py', 'workflows/current_state.py',
        }
        for relative in expected:
            assert 'shared_turn_context(' in (source / relative).read_text()
    finally:
        daemon.store.close()


def test_phone_supplement_sees_immediately_journaled_reaction(tmp_path):
    from momoi.runtime import MomoiDaemon
    daemon = MomoiDaemon(config(str(tmp_path)))
    event = IncomingMessage('e', 'm', '查一下天气', 1, 1, channel='qq_call')
    daemon.store.add_event(event)
    daemon.store.begin_turn('now', 'owner', ['e'])
    requests = []

    async def complete(system, messages, tools):
        requests.append(messages)
        if len(requests) == 2:
            assert messages[-2] == {'role': 'assistant', 'content': '稍等，我查一下'}
            assert '晴天' in str(messages[-1])
        return ProviderResponse([{'type': 'text', 'text':
            '稍等，我查一下' if len(requests) == 1 else '今天晴天'}], [])

    async def run():
        replyer = PhoneReplyer(daemon.config, daemon.store, SimpleNamespace(complete=complete))
        await replyer.generate([event], 'now')
        assert len(daemon.store.turn_exchanges(['now'])['now']) == 1
        daemon.store.append_turn_journal('now', 'assistant_exchange', {
            'content': [{'type': 'text', 'text': 'Planner 内部重试内容'}], 'results': []}, trust='runtime')
        await replyer.generate([event], 'now', operation_result='晴天')
        exchanges = daemon.store.turn_exchanges(['now'])['now']
        assert [x['content'][0]['text'] for x in exchanges if x.get('source') == 'phone_replyer'] == ['稍等，我查一下', '今天晴天']

    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


@pytest.mark.parametrize('text,expected', [('你好\n\n[WAIT]', '你好'), ('[WAIT]', ''), ('你好[END]忽略', '你好')])
def test_phone_control_markers_are_not_archived_or_spoken(text, expected):
    from momoi.runtime.agent.phone_replyer import clean_phone_text
    assert clean_phone_text(text) == expected


def _phone_daemon(tmp_path, complete):
    from unittest.mock import AsyncMock
    from momoi.runtime import MomoiDaemon
    daemon = MomoiDaemon(config(str(tmp_path)))
    daemon.provider = SimpleNamespace(complete=complete)
    daemon.bubble_delivery.send_voice = AsyncMock(return_value=SimpleNamespace(result={'ok': True}))
    daemon.bubble_delivery.wait_reply = AsyncMock(return_value={'ok': True})
    return daemon


def test_phone_planner_failure_does_not_cut_reaction(tmp_path):
    texts = iter(['我看看', '刚才出错了'])
    seen = []
    async def complete(system, messages, tools):
        seen.append(str(messages))
        return ProviderResponse([{'type': 'text', 'text': next(texts)}], [])
    daemon = _phone_daemon(tmp_path, complete)
    async def planner(*args):
        raise RuntimeError('synthetic planner failure')
    daemon._phone_planner = planner
    channel = SimpleNamespace(name='qq_call', context_valid=lambda _: True)
    event = IncomingMessage('e', 'm', '帮我查', 1, 1, channel='qq_call')
    try:
        daemon.store.add_event(event)
        daemon.store.begin_turn('now', 'owner', ['e'])
        asyncio.run(daemon._complete_phone_batch([event], 'now', channel))
        assert [c.args[0] for c in daemon.bubble_delivery.send_voice.await_args_list] == ['我看看', '刚才出错了']
        assert 'RuntimeError' in seen[1] and '没有产生外部操作' in seen[1]
        assert daemon.store._db.execute("SELECT state FROM turns WHERE id='now'").fetchone()[0] == 'completed'
    finally:
        daemon.store.close()


def test_phone_reaction_failure_keeps_planner_result(tmp_path):
    from momoi.models import TurnDraft
    calls = []
    async def complete(system, messages, tools):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError('synthetic replyer failure')
        assert '已开灯' in str(messages)
        return ProviderResponse([{'type': 'text', 'text': '灯开好了'}], [])
    daemon = _phone_daemon(tmp_path, complete)
    async def planner(*args):
        return {'result': '已开灯', 'draft': TurnDraft()}
    daemon._phone_planner = planner
    channel = SimpleNamespace(name='qq_call', context_valid=lambda _: True)
    event = IncomingMessage('e', 'm', '开灯', 1, 1, channel='qq_call')
    try:
        daemon.store.add_event(event)
        daemon.store.begin_turn('now', 'owner', ['e'])
        asyncio.run(daemon._complete_phone_batch([event], 'now', channel))
        assert [c.args[0] for c in daemon.bubble_delivery.send_voice.await_args_list] == ['灯开好了']
    finally:
        daemon.store.close()


def test_interrupted_phone_turn_lets_planner_finish_and_reports_next_turn(tmp_path):
    from momoi.models import TurnDraft
    async def complete(system, messages, tools):
        return ProviderResponse([{'type': 'text', 'text': '好'}], [])
    daemon = _phone_daemon(tmp_path, complete)
    release = asyncio.Event()
    planned = []
    async def planner(batch, turn_id, channel, carryover=''):
        planned.append((turn_id, carryover))
        if turn_id == 'first':
            await release.wait()
            return {'result': '已发送消息', 'draft': TurnDraft()}
        return {'result': '', 'draft': TurnDraft()}
    daemon._phone_planner = planner
    channel = SimpleNamespace(name='qq_call', context_valid=lambda _: True)
    first = IncomingMessage('a', 'a', '帮我发消息', 1, 1, channel='qq_call')
    second = IncomingMessage('b', 'b', '嗯', 2, 2, channel='qq_call')

    async def run():
        for event, turn in ((first, 'first'), (second, 'second')):
            daemon.store.add_event(event)
            daemon.store.begin_turn(turn, 'owner', [event.event_id])
        task = asyncio.create_task(daemon._complete_phone_batch([first], 'first', channel))
        while not daemon.bubble_delivery.send_voice.await_count:
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert daemon._phone_detached_planner is not None
        follow = asyncio.create_task(daemon._complete_phone_batch([second], 'second', channel))
        await asyncio.sleep(0.01)
        assert [turn for turn, _ in planned] == ['first']
        release.set()
        await asyncio.wait_for(follow, 2)
        assert planned[1][0] == 'second' and '帮我发消息' in planned[1][1] and '已发送消息' in planned[1][1]

    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_phone_end_marker_still_records_provider_usage(tmp_path):
    from momoi.llm.streaming import ProviderEvent
    store = _phone_store_mock()
    async def stream(*args):
        yield ProviderEvent('text_delta', '好[END]')
        yield ProviderEvent('response', data=ProviderResponse(
            [{'type': 'text', 'text': '好[END]'}], [], usage={'input': 123, 'output': 4}))
    async def enqueue(text):
        pass
    asyncio.run(PhoneReplyer(config(str(tmp_path)), store, SimpleNamespace(stream=stream)).generate([], 'now', enqueue))
    store.record_turn_usage.assert_called_once_with('now', 123, 4)


def test_phone_text_drops_links_of_any_scheme():
    from momoi.runtime.agent.phone_replyer import clean_phone_text
    assert clean_phone_text('看这个 https://example.com/a 吧\n\nmailto://x qq://poke') == '看这个  吧'


def test_phone_replyer_renders_self_state_xml_and_escapes_operation_result(tmp_path):
    from dataclasses import replace
    from xml.etree import ElementTree

    cfg = replace(config(str(tmp_path)), affinity_enabled=True)
    store = _phone_store_mock(
        long_term_memories='<memory id="1" kind="fact" key="k">常驻</memory>',
        current_state='<memory id="2" kind="state" key="s">状态</memory>',
        self_state='{"affinity": 72, "last_heartbeat_at": "2026-08-31T19:00:00+08:00"}',
    )
    captured = []

    async def complete(_system, messages, _tools):
        captured.append(messages)
        return ProviderResponse([{'type': 'text', 'text': '收到'}], [])

    replyer = PhoneReplyer(cfg, store, SimpleNamespace(complete=complete))
    event = IncomingMessage('e', 'm', '查一下', 1, 1, channel='qq_call')
    asyncio.run(replyer.generate([event], 'now', operation_result='结果 a < b & </current_state></operation_result>'))

    bg_text = captured[0][0]['content'][0]['text']
    bg_root = ElementTree.fromstring(f'<ctx>\n{bg_text}\n</ctx>')
    assert bg_root.findtext('long_term_memories/memory') == '常驻'
    assert bg_root.find('self_state') is None
    assert bg_root.find('current_state') is None
    assert '当前时间' not in bg_text

    op_text = captured[0][-1]['content'][0]['text']
    op_root = ElementTree.fromstring(f'<ctx>\n{op_text}\n</ctx>')
    assert op_root.findtext('current_state/memory') == '状态'
    assert op_root.findtext('self_state/affinity') == '72/100'
    assert op_root.find('self_state/heartbeat').attrib['at'] == '2026-08-31T19:00:00+08:00'
    assert '{"affinity"' not in op_text
    assert op_root.findtext('operation_result').strip() == '结果 a < b & </current_state></operation_result>'
    assert [child.tag for child in op_root] == ['current_state', 'runtime_directives', 'operation_result', 'self_state']


def test_phone_replyer_cache_prefix_stable_across_reaction_and_supplement(tmp_path):
    import time
    from dataclasses import replace
    from momoi.models import AgentReply
    from momoi.runtime import MomoiDaemon

    cfg = replace(config(str(tmp_path)), affinity_enabled=True)
    daemon = MomoiDaemon(cfg)
    try:
        now = time.time()
        with daemon.store._db:
            daemon.store._db.execute(
                """INSERT INTO memories(kind,key,content,activation,authority,
                   source_event_id,evidence_quote,created_at,updated_at,scope_key)
                   VALUES('fact','owner_name','林深','always','owner','seed','seed',?,?,'')""",
                (now, now),
            )
            daemon.store._db.execute(
                """INSERT INTO memories(kind,key,content,activation,authority,
                   source_event_id,evidence_quote,created_at,updated_at,scope_key)
                   VALUES('state','mood','工作中','scoped','owner','seed','seed',?,?,'current_state')""",
                (now, now),
            )
        # Seed one completed phone history turn so phone_history_rows is non-empty.
        prev = IncomingMessage('prev-e', 'prev-m', '在吗', 1, 1, channel='qq_call')
        daemon.store.add_event(prev)
        daemon.store.begin_turn('prev-turn', 'owner', ['prev-e'])
        daemon.store.commit_turn(
            [prev],
            prev.text,
            AgentReply(['我在呢']),
            turn_id='prev-turn',
            target_channel='qq_call',
        )
        outbox_row = daemon.store._db.execute("SELECT id FROM outbox WHERE turn_id='prev-turn'").fetchone()
        if outbox_row is not None:
            daemon.store.mark_sent(outbox_row[0])
        # Freeze Planner's transcript memory snapshot at prev-turn.
        daemon.store.transcript_memory_context(['prev-turn'])

        # Start current phone turn.
        curr = IncomingMessage('curr-e', 'curr-m', '帮我查一下天气', 2, 2, channel='qq_call')
        daemon.store.add_event(curr)
        daemon.store.begin_turn('curr-turn', 'owner', ['curr-e'])

        captured = []

        async def complete(system, messages, tools):
            captured.append((system, messages))
            reply = '稍等，我查一下' if len(captured) == 1 else '今天晴天'
            return ProviderResponse([{'type': 'text', 'text': reply}], [])

        async def run():
            replyer = PhoneReplyer(daemon.config, daemon.store, SimpleNamespace(complete=complete))
            # Call 1: initial reaction with a dynamic notice.
            await replyer.generate([curr], 'curr-turn', notice='上一轮仍在执行')
            # Mutate an always-memory between calls to verify user[0] stays frozen.
            with daemon.store._db:
                daemon.store._db.execute(
                    """INSERT INTO memories(kind,key,content,activation,authority,
                       source_event_id,evidence_quote,created_at,updated_at,scope_key)
                       VALUES('fact','pet','有一只猫','always','owner','curr','curr',?,?,'')""",
                    (now + 1, now + 1),
                )
            # Call 2: supplement with operation_result.
            await replyer.generate([curr], 'curr-turn', operation_result='今天晴天')

        asyncio.run(run())
        assert len(captured) == 2
        (sys1, msgs1), (sys2, msgs2) = captured

        # 1. System is a pure static block list with cache_control, identical across both calls.
        assert isinstance(sys1, list) and len(sys1) == 1
        assert sys1 == sys2
        assert sys1[0]['cache_control'] == {'type': 'ephemeral'}
        assert '上一轮仍在执行' not in sys1[0]['text']
        assert '后台 Planner 正在并行判断及执行' not in sys1[0]['text']

        # 2. user[0] is frozen and byte-identical across both calls; no dynamic fields inside.
        assert msgs1[0] == msgs2[0]
        assert msgs1[0]['content'][0]['cache_control'] == {'type': 'ephemeral'}
        user0_text = msgs1[0]['content'][0]['text']
        assert '林深' in user0_text
        assert '有一只猫' not in user0_text
        assert '当前时间' not in user0_text
        assert 'current_state' not in user0_text
        assert 'self_state' not in user0_text

        # 3. phone_history_rows tail carries a cache breakpoint.
        # msgs1: [user0, hist_user, hist_assistant(cached), curr_user, tail1]
        assert msgs1[1] == {'role': 'user', 'content': '在吗'}
        assert msgs1[2]['role'] == 'assistant'
        assert msgs1[2]['content'][-1]['cache_control'] == {'type': 'ephemeral'}
        # In call 2, the new always-memory delta is appended as a _memory_change event, not rewriting user[0].
        assert any(m.get('_memory_change') for m in msgs2[1:-2])

        # 4. Dynamic fields only live in the trailing user message without cache_control.
        tail1_text = msgs1[-1]['content'][0]['text']
        tail2_text = msgs2[-1]['content'][0]['text']
        assert 'cache_control' not in msgs1[-1]['content'][0]
        assert 'cache_control' not in msgs2[-1]['content'][0]
        assert '当前时间：' in tail1_text and '工作中' in tail1_text
        assert '上一轮仍在执行' in tail1_text
        assert '后台 Planner 正在并行判断及执行' in tail1_text
        assert '当前时间：' in tail2_text and '工作中' in tail2_text
        assert '今天晴天' in tail2_text
        assert '后台 Planner 已返回操作回执' in tail2_text
    finally:
        daemon.store.close()
