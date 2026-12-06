import asyncio
from types import SimpleNamespace

import pytest

from momoi.models import IncomingMessage
from momoi.runtime.agent.delivery import BubbleDelivery, DeliveryPolicy
from momoi.storage import Store


def test_reply_waits_for_partial_delivery_and_cancellation(tmp_path):
    store = Store(tmp_path / 'db')
    store.begin_turn('turn', 'owner', [])
    store.queue_progress('turn', 'reply', ['第一句', '第二句'], 'onebot')
    delivery = BubbleDelivery(store, {}, DeliveryPolicy(SimpleNamespace(), store), asyncio.Event())

    async def run():
        task = asyncio.create_task(delivery.wait_reply('turn', 'reply'))
        await asyncio.sleep(0)
        assert not task.done()
        first = store.due_outbox()[0]
        assert store.mark_sending(first.id)
        store.mark_sent(first.id)
        await asyncio.sleep(0)
        assert not task.done()
        store.cancel_pending_outbox('onebot', 'owner_message_superseded_outbox')
        result = await asyncio.wait_for(task, 1)
        assert result['state'] == 'interrupted'
        assert result['bubbles'] == ['第一句']
        assert result['cancelled'] == 1 and result['pending'] == 0
        assert [item['state'] for item in result['deliveries']] == ['sent', 'superseded']
        assert '第二句' not in str(result)
    try:
        asyncio.run(run())
    finally:
        store.close()


def test_reply_uncertain_and_timeout_never_claim_delivery(tmp_path):
    store = Store(tmp_path / 'db')
    store.begin_turn('turn', 'owner', [])
    store.queue_progress('turn', 'reply', ['不确定的一句'], 'onebot')
    delivery = BubbleDelivery(store, {}, DeliveryPolicy(SimpleNamespace(), store), asyncio.Event())
    try:
        result = asyncio.run(delivery.wait_reply('turn', 'reply', timeout=0))
        assert result['error'] == 'reply_delivery_timeout' and result['bubbles'] == []
        assert result['deliveries'][0]['state'] == 'pending'
        row = store.due_outbox()[0]
        store.mark_sending(row.id)
        store.mark_ambiguous(row.id, 2, 'lost_receipt')
        result = asyncio.run(delivery.wait_reply('turn', 'reply'))
        assert result['state'] == 'uncertain' and result['bubbles'] == []
        assert result['uncertain_bubbles'] == ['不确定的一句']
        assert result['deliveries'][0]['state'] == 'uncertain'
        assert 'message_id' not in result['deliveries'][0]
        store.mark_sent(row.id)
        result = asyncio.run(delivery.wait_reply('turn', 'reply'))
        assert result['state'] == 'sent' and result['bubbles'] == ['不确定的一句']
    finally:
        store.close()


@pytest.mark.parametrize('source', ['local', 'remote'])
def test_real_worker_media_receipt_reaches_planner(tmp_path, source):
    import json
    from unittest.mock import patch
    from momoi.runtime import MomoiDaemon
    from momoi.models import ProviderResponse, ToolCall
    from tests.support import config, install_scripted_replyer, reply_call, with_owner_recall

    daemon = MomoiDaemon(config(str(tmp_path)))
    install_scripted_replyer(daemon)
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    image = str(tmp_path / 'photo.png') if source == 'local' else 'https://example.com/photo.png'
    (tmp_path / 'photo.png').write_bytes(b'\x89PNG\r\n\x1a\n')
    media = {'segments': [{'type': 'image', 'data': {'file': image}}]}
    sent = []
    observed = []
    stop = asyncio.Event()
    event = IncomingMessage('image-request', 'image-request', '发图', 1, 1, channel='onebot')

    async def send(payload):
        sent.append(payload)
        return f'qq-{len(sent)}'

    async def complete(system, messages, tools, **kwargs):
        if not sent:
            call = reply_call('media-reply', bubbles=['给你', media])
        else:
            results = [block for message in messages if isinstance(message.get('content'), list)
                       for block in message['content'] if block.get('type') == 'tool_result'
                       and block.get('tool_use_id') == 'media-reply']
            result = json.loads(results[0]['content'])
            assert result['state'] == 'sent'
            assert [item['kind'] for item in result['deliveries']] == ['image', 'text']
            attachment = result['deliveries'][0]
            assert attachment['state'] == 'sent'
            assert attachment['segment_types'] == ['image']
            assert attachment['message_id'] == 'qq-1'
            assert sent[0]['segments'] == media['segments']
            assert result['bubbles'][0].startswith('[image:')
            observed.append(result)
            return ProviderResponse([], [])
        return ProviderResponse([{'type': 'tool_use', 'id': call.id, 'name': call.name,
                                  'input': call.arguments}], [call])

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        daemon.store.add_event(event)
        worker = asyncio.create_task(daemon._outbox_worker(stop))
        try:
            with patch.object(daemon.channel, 'send_message', side_effect=send), patch(
                    'momoi.runtime.dispatch.delivery.random.uniform', return_value=0):
                await asyncio.wait_for(daemon._complete_batch_turn([event], stop, 'media-turn'), 3)
            assert len(observed) == 1
            # Replaying the same committed call retains the channel evidence.
            replayed = await daemon.bubble_delivery.wait_reply('media-turn', 'media-reply')
            assert replayed['ok'] is True
            for key in ('state', 'bubbles', 'deliveries'):
                assert replayed[key] == observed[0][key]
        finally:
            stop.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_partial_media_failure_receipt_distinguishes_literal_text(tmp_path):
    store = Store(tmp_path / 'db')
    store.begin_turn('turn', 'owner', [])
    store.queue_progress('turn', 'reply', [
        '[image: this is literal text]',
        {'segments': [{'type': 'text', 'data': {'text': '附件说明'}},
                      {'type': 'file', 'data': {'file': 'https://example.com/report.pdf'}}]},
    ], 'onebot')
    try:
        text = store.due_outbox()[0]
        store.mark_sent(text.id)
        attachment = store.due_outbox()[0]
        store.mark_failed(attachment.id, 'attachment rejected')
        result = store.reply_delivery('turn', 'reply')
        assert result['state'] == 'failed' and result['ok'] is False
        assert result['bubbles'] == ['[image: this is literal text]']
        assert result['deliveries'][0]['segment_types'] == ['text']
        assert result['deliveries'][0]['text'] == '[image: this is literal text]'
        assert result['deliveries'][1] == {
            'outbox_id': attachment.id, 'kind': 'message', 'state': 'failed',
            'segment_types': ['text', 'file'], 'error': 'attachment rejected',
        }
    finally:
        store.close()


def test_real_worker_partial_reply_steers_same_turn(tmp_path):
    import json
    from unittest.mock import patch
    from momoi.runtime import MomoiDaemon
    from momoi.models import ProviderResponse, ToolCall
    from tests.test_episode_annealing import config
    from tests.support import install_scripted_replyer, reply_call, with_owner_recall

    daemon = MomoiDaemon(config(str(tmp_path)))
    install_scripted_replyer(daemon)
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    sent = []
    rounds = []
    wire_requests = []
    stop = asyncio.Event()
    first = IncomingMessage('first', 'first', '说两句', 1, 1, channel=daemon.channel.name)
    update = IncomingMessage('update', 'update', '改主意了', 2, 2, channel=daemon.channel.name)

    async def send(payload):
        text = payload['segments'][0]['data']['text']
        sent.append(text)
        if text == '第一句':
            await daemon._receive(update)
        return str(len(sent))

    async def complete(system, messages, tools, **kwargs):
        from momoi.integrations.adapters.openai import openai_messages
        import copy
        wire = openai_messages(system, messages)
        if wire_requests:
            previous_wire, previous_tools = wire_requests[-1]
            assert wire[:len(previous_wire)] == previous_wire
            assert tools == previous_tools
        wire_requests.append((copy.deepcopy(wire), copy.deepcopy(tools)))
        rounds.append(json.dumps(messages, ensure_ascii=False))
        if len(rounds) == 1:
            call = reply_call('first-reply', bubbles=['第一句', '不要发的第二句'])
        elif len(rounds) == 2:
            assert sent == ['第一句']
            detail = daemon.store.dashboard_thinking_detail('same-turn')
            assert [item['content'] for item in detail['flow']['inputs']] == ['说两句']
            assert [item['content'] for item in detail['flow']['interjections']] == ['改主意了']
            assert '[用户中途插话]' in rounds[-1] and '改主意了' in rounds[-1]
            results = [block for message in messages if isinstance(message.get('content'), list)
                       for block in message['content'] if block.get('type') == 'tool_result'
                       and block.get('tool_use_id') == 'first-reply']
            result = json.loads(results[0]['content'])
            assert result['state'] == 'interrupted' and result['bubbles'] == ['第一句']
            assert result['cancelled'] == 1
            call = reply_call('second-reply', bubbles=['收到改动'])
        else:
            assert sent == ['第一句', '收到改动']
            return ProviderResponse([], [])
        return ProviderResponse([{'type': 'tool_use', 'id': call.id, 'name': call.name, 'input': call.arguments}], [call])

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        daemon.store.add_event(first)
        worker = asyncio.create_task(daemon._outbox_worker(stop))
        try:
            with patch.object(daemon.channel, 'send_message', side_effect=send), patch('momoi.runtime.dispatch.delivery.random.uniform', return_value=0):
                await asyncio.wait_for(daemon._complete_batch_turn([first], stop, 'same-turn'), 3)
            assert sent == ['第一句', '收到改动']
            row = daemon.store._db.execute("SELECT source_ids_json FROM turns WHERE id='same-turn'").fetchone()
            assert json.loads(row[0]) == ['first', 'update']
        finally:
            stop.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_reply_dispatches_attachment_before_replyer_finishes(tmp_path):
    import json
    from unittest.mock import patch
    from momoi.runtime import MomoiDaemon
    from momoi.models import ProviderResponse
    from tests.support import config, install_scripted_replyer, reply_call, with_owner_recall

    daemon = MomoiDaemon(config(str(tmp_path)))
    install_scripted_replyer(daemon)
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    image = tmp_path / 'instant.png'
    image.write_bytes(b'\x89PNG\r\n\x1a\n')
    media = {'segments': [{'type': 'image', 'data': {'file': str(image)}}]}
    sent = []
    attachment_sent = asyncio.Event()
    release_replyer = asyncio.Event()
    observed = []
    stop = asyncio.Event()
    event = IncomingMessage('instant-req', 'instant-req', '发图', 1, 1, channel='onebot')

    async def slow_generate(call, request, **kwargs):
        await asyncio.wait_for(attachment_sent.wait(), timeout=2)
        await release_replyer.wait()
        return ['图发你啦']

    daemon.tool_batch.replyer.generate = slow_generate

    async def send(payload):
        sent.append(payload)
        if payload['segments'][0]['type'] == 'image':
            attachment_sent.set()
            release_replyer.set()
        return f'qq-{len(sent)}'

    async def complete(system, messages, tools, **kwargs):
        results = [block for message in messages if isinstance(message.get('content'), list)
                   for block in message['content'] if block.get('type') == 'tool_result'
                   and block.get('tool_use_id') == 'instant-reply']
        if results:
            observed.append(json.loads(results[0]['content']))
            return ProviderResponse([], [])
        call = reply_call('instant-reply', bubbles=['图发你啦', media])
        return ProviderResponse([{'type': 'tool_use', 'id': call.id, 'name': call.name,
                                  'input': call.arguments}], [call])

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        daemon.store.add_event(event)
        worker = asyncio.create_task(daemon._outbox_worker(stop))
        try:
            with patch.object(daemon.channel, 'send_message', side_effect=send), patch(
                    'momoi.runtime.dispatch.delivery.random.uniform', return_value=0):
                await asyncio.wait_for(daemon._complete_batch_turn([event], stop, 'instant-turn'), 3)
            assert [payload['segments'][0]['type'] for payload in sent] == ['image', 'text']
            assert observed[0]['state'] == 'sent'
            assert [item['kind'] for item in observed[0]['deliveries']] == ['image', 'text']
        finally:
            release_replyer.set()
            stop.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        daemon.store.close()


def test_reply_reports_sent_attachment_when_replyer_fails(tmp_path):
    import json
    from unittest.mock import patch
    from momoi.llm.errors import ProviderError
    from momoi.runtime import MomoiDaemon
    from momoi.models import ProviderResponse
    from tests.support import config, install_scripted_replyer, reply_call, with_owner_recall

    daemon = MomoiDaemon(config(str(tmp_path)))
    install_scripted_replyer(daemon)
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    image = tmp_path / 'partial.png'
    image.write_bytes(b'\x89PNG\r\n\x1a\n')
    media = {'segments': [{'type': 'image', 'data': {'file': str(image)}}]}
    sent = []
    observed = []
    stop = asyncio.Event()
    event = IncomingMessage('partial-req', 'partial-req', '发图', 1, 1, channel='onebot')

    async def failing_generate(call, request, **kwargs):
        raise ProviderError('upstream down')

    daemon.tool_batch.replyer.generate = failing_generate

    async def send(payload):
        sent.append(payload)
        return f'qq-{len(sent)}'

    async def complete(system, messages, tools, **kwargs):
        results = [block for message in messages if isinstance(message.get('content'), list)
                   for block in message['content'] if block.get('type') == 'tool_result'
                   and block.get('tool_use_id') == 'partial-reply']
        if results:
            observed.append(json.loads(results[0]['content']))
            return ProviderResponse([], [])
        call = reply_call('partial-reply', bubbles=['图发你啦', media])
        return ProviderResponse([{'type': 'tool_use', 'id': call.id, 'name': call.name,
                                  'input': call.arguments}], [call])

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        daemon.store.add_event(event)
        worker = asyncio.create_task(daemon._outbox_worker(stop))
        try:
            with patch.object(daemon.channel, 'send_message', side_effect=send):
                await asyncio.wait_for(daemon._complete_batch_turn([event], stop, 'partial-turn'), 3)
            assert len(sent) == 1
            assert sent[0]['segments'][0]['type'] == 'image'
            assert observed[0]['ok'] is False
            assert observed[0]['error'] == 'replyer_provider_error'
            assert len(observed[0]['deliveries']) == 1
            assert observed[0]['deliveries'][0]['state'] == 'sent'
            assert observed[0]['deliveries'][0]['kind'] == 'image'
            assert '请勿重复发送附件' in observed[0]['message']
        finally:
            stop.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        daemon.store.close()
