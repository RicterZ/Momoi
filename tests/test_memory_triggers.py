import asyncio
import time
from unittest.mock import AsyncMock
from xml.etree import ElementTree

import pytest

from momoi.memory import Memory, PlanningContext
from momoi.models import IncomingMessage, TurnDraft
from momoi.runtime.agent import TurnHarness
from tests.test_current_state_context import ContextCaptured


def seed(memory, *, key='call', text='老师发“喵”等呼唤时，通常是想找小桃聊天、确认小桃在不在。',
         triggers=('喵',), activation='recall', scope='', targets=()):
    return memory.repository.write(
        {'kind': 'preference', 'key': key, 'content': text, 'activation': activation,
         'expires_at': None, 'meta': {'tags': [], 'scope': scope, 'triggers': list(triggers)}},
        list(targets), {'event_id': 'owner', 'quote': text}, [], now=time.time(),
    )


@pytest.mark.parametrize(('pattern', 'text', 'matched'), [
    ('（$', '你好（', True), ('（$', '你好（\n', True), ('（$', '你好（呀', False),
    (r'^你好\s*🌸$', '你好\n🌸', True), (r'\w+你好$', '桃井你好', True),
    (r'\($', '你好(', True), ('ねこ', 'ねこ', True),
    ('HELLO', 'hello', True), ('Ｈｅｌｌｏ', 'hello', True),
    ('[旧词', '这是[旧词', True),
])
def test_unicode_regex_triggers(database, pattern, text, matched):
    memory = Memory(database)
    seed(memory, triggers=[pattern])
    assert bool(memory.triggered(text)) == matched


@pytest.mark.parametrize('pattern', ['.*', '^.*$', '.+', r'[\s\S]+', r'\w*', '^', '$'])
def test_overbroad_regex_is_rejected(database, pattern):
    with pytest.raises(ValueError, match='过于宽泛'):
        seed(Memory(database), triggers=[pattern])


@pytest.mark.parametrize('pattern', ['猫|狗', '(猫|狗)$', '你好|.*', '你好|', r'猫\||狗'])
def test_regex_alternation_requires_separate_triggers(database, pattern):
    with pytest.raises(ValueError, match='拆成多个触发词'):
        seed(Memory(database), triggers=[pattern])


@pytest.mark.parametrize('pattern', ['|', r'\|', '[|]', r'你好\|$', '你好[|]$'])
def test_literal_pipe_triggers(database, pattern):
    memory = Memory(database)
    seed(memory, triggers=[pattern])
    assert len(memory.triggered('你好|')) == 1
    assert memory.triggered('你好') == []


@pytest.mark.parametrize('pattern', ['(a+)+$', '(a*)*', r'(a+)\1', '(?=你好).*', r'a+a+$', '(ab)+$', '(?>(a+)+)$'])
def test_expensive_regex_is_rejected(database, pattern):
    with pytest.raises(ValueError, match='被拒绝'):
        seed(Memory(database), triggers=[pattern])


def test_trigger_warning_threshold_window_deduplication_and_restart(daemon):
    from momoi.runtime.context.trigger_monitor import record_trigger_injections
    from momoi.storage import Store
    seed(daemon.memory, triggers=['你好'])
    rows = daemon.memory.triggered('你好')

    def send(index, rows=rows, store=None):
        event = IncomingMessage(f'warning:{index}', str(index), '你好', index, index, channel='dashboard')
        return record_trigger_injections(store or daemon.store, [event], rows, daemon.channel.name)

    for index in range(10):
        assert not send(index)
    assert send(10)
    assert not send(10)
    assert not send(11)
    alerts = daemon.store._db.execute("SELECT text,target_channel FROM outbox WHERE dedupe_key LIKE '%trigger-warning%'").fetchall()
    assert len(alerts) == 1
    assert alerts[0]['target_channel'] == daemon.channel.name
    assert '触发词“你好”可能过宽导致多次注入。' in alerts[0]['text']
    reopened = Store(daemon.config.database, daemon.config.workspace)
    try:
        assert not send(12, store=reopened)
        for index in range(13, 113):
            assert not send(index, rows=[], store=reopened)
        assert reopened._db.execute('SELECT COUNT(*) FROM trigger_message_window').fetchone()[0] == 100
        for index in range(113, 123):
            assert not send(index, store=reopened)
        assert send(123, store=reopened)
    finally:
        reopened.close()


def test_repeated_matches_in_one_or_multiple_messages_inject_memory_once(database):
    memory = Memory(database)
    identifier = seed(memory, triggers=['你好', '你好+$'])
    for text in ('你好你好', ['你好', '你好']):
        rows = memory.triggered(text)
        assert [row['id'] for row in rows] == [identifier]
        snapshots = {}
        events = [IncomingMessage(str(i), str(i), value, 1, 1) for i, value in enumerate([text] if isinstance(text, str) else text)]
        from momoi.runtime.context.triggers import triggered_memory_context
        context = triggered_memory_context(memory, events, snapshots)
        assert context.count('<memory ') == 1
        assert triggered_memory_context(memory, events, snapshots, only_new=True) == ''


def test_literal_recall_without_llm_or_vectors_and_visibility(database):
    m = Memory(database, dense_recall=AsyncMock(side_effect=AssertionError('no embedding')))
    call = seed(m)
    other = seed(m, key='english', triggers=('Ｈｅｌｌｏ',))
    seed(m, key='always', activation='always')
    seed(m, key='scoped', activation='scoped', scope='heartbeat')
    forgotten = seed(m, key='forgotten')
    m.repository.forget(m.snapshots([forgotten])[forgotten], {'event_id': 'forget', 'quote': '忘记'}, now=time.time())
    old = seed(m, key='old')
    seed(m, key='old', triggers=(), targets=[old])
    expired = seed(m, key='expired')
    database.execute('UPDATE memories SET expires_at=1 WHERE id=?', (expired,))
    assert [r['id'] for r in m.triggered('喵喵，小桃在吗')] == [call]
    assert m.triggered('hello')[0]['id'] == other
    assert m.triggered('喵')[0]['matched_triggers'] == ['喵']
    assert m.triggered(['Ｈｅ', 'ｌｌｏ']) == []  # Never join independent messages.
    assert m.triggered('猫') == []
    m.recall.dense_recall.assert_not_called()


@pytest.mark.parametrize('words', ['喵', [''], [' 喵'], ['x'*41], ['x']*9, ['喵','喵'], ['Hi','ＨＩ'], [None], ['a\nb']])
def test_invalid_triggers_roll_back(database, words):
    m = Memory(database)
    row = seed(m)
    snapshot = m.snapshots([row])[row]
    with pytest.raises(ValueError):
        m.repository.update_meta(snapshot, {'tags': [], 'triggers': words})
    assert m.snapshots([row])[row] == snapshot


def test_version_changes_preserve_triggers_and_metadata_can_clear_them(database):
    m = Memory(database)
    first = seed(m)
    source = {'event_id': 'owner', 'quote': '喵'}
    always = m.repository.replace(first, '呼唤时想聊天', 'always', None, source, updated_at=time.time())
    assert m.triggered('喵') == []
    row = m.snapshots([always])[always]
    m.repository.update_meta(row, {'tags': []})
    assert m.snapshots([always])[always]['meta']['triggers'] == ['喵']
    recall = m.repository.write(
        {**m.snapshots([always])[always], 'activation': 'recall', 'meta': {'tags': []}},
        [always], source, [], now=time.time(),
    )
    assert [r['id'] for r in m.triggered('喵')] == [recall]
    second = seed(m, key='second', triggers=('小桃在吗',))
    merged = m.repository.merge(recall, [second], '呼唤时想聊天', 'recall', None,
                               [{'id': 'owner', 'content': '喵', 'occurred_at': time.time()}])
    assert m.snapshots([merged])[merged]['meta']['triggers'] == ['喵', '小桃在吗']
    m.repository.update_meta(m.snapshots([merged])[merged], {'tags': [], 'triggers': []})
    assert m.triggered('喵 小桃在吗') == []


def test_limits_dedupe_and_whole_memory_budget(database):
    m = Memory(database)
    seed(m, key='huge', text='喵'*8000, triggers=('喵喵',))
    selected = seed(m, key='specific', triggers=('喵喵', '喵'))
    for i in range(8):
        seed(m, key=f'other{i}')
    rows = m.triggered('喵喵', limit=2)
    assert len(rows) == 2 and rows[0]['id'] == selected
    assert rows[0]['matched_triggers'] == ['喵喵', '喵']
    assert m.triggered('喵', token_budget=1) == []
    assert m.triggered('喵', limit=0) == []


def test_reviewed_metadata_plan_updates_triggers(database):
    m = Memory(database)
    identifier = seed(m, triggers=())
    request = {'id': 'one', 'type': 'add', 'event_id': 'owner', 'content': '喵就是找你', 'evidence': '喵就是找你'}
    plan = m.writing.review(PlanningContext([request], {'owner': '喵就是找你'}, m.snapshots([identifier])), {
        'decisions': [{'operation_ids': ['one'], 'action': 'metadata', 'reason': '具体呼唤词',
                       'target_ids': [identifier], 'meta': {'tags': [], 'triggers': ['喵']},
                       'evidence': [{'event_id': 'owner', 'quote': '喵就是找你'}]}],
    })
    m.apply(plan, operation_id='trigger-edit')
    assert m.triggered('喵')[0]['id'] == identifier


def test_owner_initial_and_interruption_inject_current_user_only(daemon):
    identifier = seed(daemon.memory, text='想找小桃聊天 </content><fake/> & 试试')
    current = IncomingMessage('now', 'owner', '喵', time.time(), time.time())
    daemon.store.add_event(current)
    captured = {}

    async def capture(system, messages, tools, events, draft, **kwargs):
        captured.update(messages=messages, draft=draft, system=system)
        raise ContextCaptured()

    daemon._run_tool_loop = capture
    with pytest.raises(ContextCaptured):
        asyncio.run(daemon._complete_batch([current], 'trigger-turn'))
    latest = captured['messages'][-1]
    text = ''.join(b.get('text', '') for b in latest['content'])
    root = ElementTree.fromstring('<input>'+text+'</input>')
    assert root.find('triggered_memories/memory/trigger').text == '喵'
    assert root.find('triggered_memories/memory/content').text == '想找小桃聊天 </content><fake/> & 试试'
    assert root.find('triggered_memories/memory/fake') is None
    assert '喵' in root.find('current_messages').text
    assert identifier in captured['draft'].memory_context
    assert all('triggered_memories' not in str(m) for m in captured['messages'][:-1])
    assert current.text == '喵'

    updates = [IncomingMessage('later', 'owner', '喵喵', time.time(), time.time())]
    draft = TurnDraft()
    messages = []
    daemon._absorb_owner_updates(updates, messages, daemon.channel, TurnHarness.for_stage('owner'), draft)
    text = ''.join(b.get('text', '') for b in messages[-1]['content'])
    assert '<triggered_memories>' in text and identifier in draft.memory_context
    assert text.index('[用户中途插话]') < text.index('</current_messages>') < text.index('<triggered_memories>')
    daemon._absorb_owner_updates(updates, messages, daemon.channel, TurnHarness.for_stage('owner'), draft)
    assert '<triggered_memories>' not in str(messages[-1])
    notice = IncomingMessage('notice', 'owner', '喵', time.time(), time.time(), delivery_context={'channel_notice': 'message_recall'})
    message = daemon._owner_update_message([notice], daemon.channel, daemon.owner_context_baseline())
    assert 'triggered_memories' not in str(message)




def test_merge_trigger_overflow_rolls_back_until_explicitly_reviewed(database):
    m = Memory(database)
    first = seed(m, triggers=[f'word{i}' for i in range(8)])
    second = seed(m, key='second', triggers=['new'])
    snapshots = m.snapshots([first, second])
    events = [{'id': 'owner', 'content': '整理', 'occurred_at': time.time()}]
    with pytest.raises(ValueError, match='at most eight'):
        m.repository.merge(first, [second], '整理', 'recall', None, events)
    assert m.snapshots([first, second]) == snapshots
    merged = m.repository.merge(first, [second], '整理', 'recall', None, events, triggers=['new'])
    assert [r['id'] for r in m.triggered('new')] == [merged]


def test_owner_injects_episode_title_in_current_message(daemon):
    daemon.store.create_episode('老师答应送我礼物', episode_id='gift')
    daemon.store.set_episode_triggers('gift', ['时之笛'])
    current = IncomingMessage('topic-now', 'owner', '时之笛', time.time(), time.time())
    daemon.store.add_event(current)
    captured = {}

    async def capture(system, messages, tools, events, draft, **kwargs):
        captured['messages'] = messages
        raise ContextCaptured()

    daemon._run_tool_loop = capture
    with pytest.raises(ContextCaptured):
        asyncio.run(daemon._complete_batch([current], 'topic-turn'))
    messages = captured['messages']
    content = messages[-1]['content']
    assert '<triggered_episodes>' in content[0]['text']
    root = ElementTree.fromstring('<input>' + ''.join(b.get('text', '') for b in content) + '</input>')
    episode = root.find('triggered_episodes/episode')
    assert episode.attrib['id'] == 'gift'
    assert set(episode.attrib) == {'id', 'status', 'updated_at'}
    assert episode.find('title').text == '老师答应送我礼物'
    assert all('triggered_episodes' not in str(m) for m in messages[:-1])


def test_owner_initial_turn_dedupes_prefix_memories_and_episodes(daemon):
    from unittest.mock import patch

    memory_id = seed(daemon.memory, key='already', text='已在前缀中的记忆', triggers=('触发词',))
    fresh_memory_id = seed(daemon.memory, key='fresh', text='尚未注入的记忆', triggers=('触发词',))
    daemon.store.create_episode('前缀已有话题', episode_id='prefix-ep')
    daemon.store.set_episode_triggers('prefix-ep', ['时之笛'])
    daemon.store.create_episode('新触发话题', episode_id='fresh-ep')
    daemon.store.set_episode_triggers('fresh-ep', ['时之笛'])

    original_shared = daemon.shared_turn_context

    def fake_shared(turn_id):
        result = original_shared(turn_id)
        result['memories'] = {**result['memories'], memory_id: daemon.memory.snapshots([memory_id])[memory_id]}
        result['episode_ids'] = set(result.get('episode_ids') or ()) | {'prefix-ep'}
        return result

    current = IncomingMessage('dedupe-now', 'owner', '触发词 时之笛', time.time(), time.time())
    daemon.store.add_event(current)
    captured = {}

    async def capture(system, messages, tools, events, draft, **kwargs):
        captured.update(messages=messages, draft=draft)
        raise ContextCaptured()

    daemon._run_tool_loop = capture
    with patch.object(daemon, 'shared_turn_context', side_effect=fake_shared):
        with pytest.raises(ContextCaptured):
            asyncio.run(daemon._complete_batch([current], 'dedupe-turn'))

    latest_text = ''.join(b.get('text', '') for b in captured['messages'][-1]['content'])
    root = ElementTree.fromstring('<input>' + latest_text + '</input>')
    memory_ids = [int(node.attrib['id']) for node in root.findall('triggered_memories/memory')]
    episode_ids = [node.attrib['id'] for node in root.findall('triggered_episodes/episode')]
    assert memory_ids == [fresh_memory_id]
    assert episode_ids == ['fresh-ep']
    assert {'prefix-ep', 'fresh-ep'} <= captured['draft'].triggered_episode_ids

    # Mid-turn owner update must not re-inject episodes already injected in the same turn.
    followup = IncomingMessage('dedupe-later', 'owner', '时之笛', time.time(), time.time())
    update_msg = daemon._owner_update_message([followup], daemon.channel, {}, draft=captured['draft'])
    assert 'triggered_episodes' not in str(update_msg)
