"""Worker practice candidates and retirement of user-memory reflection candidates."""
import asyncio
import json
import time

from aiohttp.test_utils import TestClient, TestServer
import pytest

from momoi.dashboard.app import create_dashboard_app
from momoi.dashboard.auth import issue_dashboard_jwt
from momoi.dashboard.settings import DashboardSettings
from momoi.storage import Store


def _seed_candidate(store, *, key, kind, content='测试候选', date_str='2026-10-12'):
    now = time.time()
    events = [{'id': 'event:1', 'date': date_str, 'sources': ['worker:turn-1'], 'summary': '遇到重试'}]
    with store.transaction():
        store._db.execute(
            """INSERT INTO reflection_candidates
               (key, kind, content, triggers_json, events_json, conflicts_json, updated_at)
               VALUES (?, ?, ?, '[]', ?, '[]', ?)""",
            (key, kind, content, json.dumps(events, ensure_ascii=False), now),
        )
        return int(store._db.execute("SELECT id FROM reflection_candidates WHERE key=?", (key,)).fetchone()[0])


def test_user_memory_candidates_are_hidden_and_cannot_be_admitted(store):
    user_id = _seed_candidate(store, key='owner.quiet', kind='preference', content='老师喜欢安静位置')
    practice_id = _seed_candidate(store, key='worker.retry', kind='practice', content='查询失败时改用分页参数')

    visible = store.reflection_candidates(end='2026-10-12')
    assert [item['id'] for item in visible] == [practice_id]
    assert visible[0]['kind'] == 'practice'
    assert visible[0]['status'] == 'pending'

    with pytest.raises(ValueError, match='user_memory_candidates_retired'):
        store.change_reflection_candidate(user_id, 1, admit=True)

    # Legacy user rows can still be deleted for cleanup.
    assert store.change_reflection_candidate(user_id, 1, delete=True)['ok'] is True


def test_worker_practice_candidate_edit_delete_and_admit_via_dashboard(store):
    from datetime import datetime

    today = datetime.now(store.timezone).date().isoformat()
    practice_id = _seed_candidate(
        store, key='worker.api_paging', kind='practice', content='列表接口加 limit 参数', date_str=today,
    )

    async def run():
        app = create_dashboard_app(store, token='secret', settings=DashboardSettings(()))
        headers = {'Authorization': 'Bearer ' + issue_dashboard_jwt('secret')}
        async with TestClient(TestServer(app)) as client:
            assert (await client.get('/api/reflection-candidates')).status == 401
            resp = await client.get('/api/reflection-candidates', headers=headers)
            assert resp.status == 200
            items = (await resp.json())['items']
            assert len(items) == 1 and items[0]['id'] == practice_id
            rev = items[0]['revision']

            edit_resp = await client.patch(
                f'/api/reflection-candidates/{practice_id}',
                json={'revision': rev, 'content': '列表接口必须显式加 limit 参数'},
                headers=headers,
            )
            assert edit_resp.status == 200

            admit_resp = await client.post(
                f'/api/reflection-candidates/{practice_id}/admit',
                json={'revision': rev + 1},
                headers=headers,
            )
            assert admit_resp.status == 200
            payload = await admit_resp.json()
            assert payload['state'] == 'pending'
            assert payload['operation_id']

    asyncio.run(run())
    op_id = store.pending_memory_operation()
    assert op_id is not None
    batch = store.claim_memory_operation(op_id)
    assert batch['operations'][0]['scope'] == 'worker'
    assert 'limit' in batch['operations'][0]['content']
