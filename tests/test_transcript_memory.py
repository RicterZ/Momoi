import re
import json
import time
from types import SimpleNamespace

import pytest

from momoi.storage import Store
from momoi.runtime.agent.context_window import ContextWindow
from momoi.runtime.turn_support import context_data_message


@pytest.fixture
def store(tmp_path):
    value = Store(tmp_path / "memory.sqlite3")
    yield value
    value.close()


def add(store, text, activation="always", key="test", scope=""):
    with store._db:
        return store._db.execute(
            """INSERT INTO memories(kind,key,content,activation,authority,
               source_event_id,evidence_quote,created_at,updated_at,scope_key)
               VALUES('preference',?,?,?,'owner','test','test',?,?,?)""",
            (key, text, activation, time.time(), time.time(), scope),
        ).lastrowid


def test_scoped_memory_only_appears_in_matching_workflow(store):
    goal_id = "a" * 32
    add(store, "只在喝水任务显示", activation="scoped", key="water", scope=f"goal:{goal_id}")
    add(store, "只在心跳显示", activation="scoped", key="contact", scope="heartbeat")
    add(store, "只在 webhook 显示", activation="scoped", key="arrival", scope="webhook")
    assert "喝水" in store.scoped_memory_context(f"goal:{goal_id}")
    assert "心跳" not in store.scoped_memory_context(f"goal:{goal_id}")
    assert "心跳" in store.scoped_memory_context("heartbeat")
    assert "webhook" in store.scoped_memory_context("webhook")
    assert re.fullmatch(r'<memory id="\d+">只在 webhook 显示</memory>', store.scoped_memory_context("webhook"))
    assert not store.always_memory_context()
    assert not store.memories.search_literal("喝水|心跳|webhook", 10)
    assert store.memories.search_literal("喝水", 10, include_scoped=True)
    state = store.transcript_memory_context(["turn"])
    assert not state["observed"]


def test_dashboard_replace_delete_and_restart_preserve_snapshot(store):
    identifier = add(store, "旧偏好")
    first = store.transcript_memory_context(["a"])
    updated_id = store.update_memory_content(identifier, "新偏好")["id"]
    changed = store.transcript_memory_context(["a", "b"])
    assert changed["snapshot"] == first["snapshot"]
    assert '<delete' in changed["events"][0]["content"]
    assert '<add' in changed["events"][0]["content"]
    assert "新偏好" in changed["events"][0]["content"]
    assert store.memories.repository.active("preference", "test")["content"] == "新偏好"
    store.forget_memory_by_id(updated_id, "撤销")
    deleted = store.transcript_memory_context(["a", "b"])
    assert deleted["snapshot"] == first["snapshot"]
    assert '<delete' in deleted["events"][1]["content"]
    assert store.memories.repository.active("preference", "test") is None
    # Read durable state through another connection, as after a restart.
    other = Store(store._db.execute("PRAGMA database_list").fetchone()[2])
    assert other.transcript_memory_context(["a", "b"]) == deleted
    folded = other.transcript_memory_context(["b"], compact=True)
    assert not folded["snapshot"]
    assert not folded["events"]
    assert not folded["snapshot_overrides"]
    assert not folded["overrides"]
    assert '<delete' in folded["folded_overrides"][str(identifier)]
    other.close()


def test_only_always_memory_changes_enter_transcript(store):
    first = store.transcript_memory_context(["a"])
    identifier = add(store, "仅检索记忆", activation="recall")
    added = store.transcript_memory_context(["a"])
    assert added["snapshot"] == first["snapshot"]
    assert not added["events"]
    assert not added["observed"]
    with store._db:
        store._db.execute("UPDATE memories SET activation='always' WHERE id=?", (identifier,))
    promoted = store.transcript_memory_context(["a"])
    assert '<add' in promoted["events"][-1]["content"]
    with store._db:
        store._db.execute("UPDATE memories SET expires_at=1 WHERE id=?", (identifier,))
    expired = store.transcript_memory_context(["a"])
    assert '<delete' in expired["events"][-1]["content"]


def test_old_recall_deltas_are_removed_from_replay_and_overrides(store):
    identifier = add(store, "旧召回", activation="recall", key="old.recall")
    stale = store.transcript_memory_context(["a"])
    stale["snapshot"][str(identifier)] = dict(store.memories.repository.inventory()[0])
    stale["observed"][str(identifier)] = stale["snapshot"][str(identifier)]
    stale["snapshot_overrides"][str(identifier)] = f'<delete id="{identifier}">旧召回</delete>'
    stale["overrides"][str(identifier)] = stale["snapshot_overrides"][str(identifier)]
    stale["events"] = [{"anchor": "a", "revision": 1,
                        "content": f'<memory_changes><delete id="{identifier}">旧召回</delete></memory_changes>'}]
    stale["revision"] = 1
    with store._db:
        store._db.execute("UPDATE transcript_memory_state SET data_json=? WHERE id=1",
                          (json.dumps(stale, ensure_ascii=False),))
    clean = store.transcript_memory_context(["a"])
    assert not clean["snapshot"] and not clean["observed"]
    assert not clean["events"] and not clean["overrides"]
    assert not clean["snapshot_overrides"]


def test_running_turn_appends_changes_then_compaction_folds_them(store):
    identifier = add(store, "旧偏好")
    state = store.transcript_memory_context(["a"])
    prefix = context_data_message(("long_term_memories", "旧偏好"), required=True)
    prefix["_memory_snapshot"] = {
        "revision": state["revision"], "turn_ids": ["a"],
        "current": "旧偏好", "goals": "", "overrides": "",
    }
    messages = [prefix, {"role": "user", "content": "历史" * 1000, "_history_turn_ids": ["a"]},
                {"role": "user", "content": "当前"}]
    original = json.dumps(prefix["content"])
    window = ContextWindow(SimpleNamespace(max_input_tokens=100000, context_compaction_ratio=1), store, None)
    updated_id = store.update_memory_content(identifier, "新偏好")["id"]
    count = window.fit([], messages, [], 2)
    assert count == 2
    assert json.dumps(prefix["content"]) == original
    assert messages[-1]["_memory_change"]
    assert "新偏好" in messages[-1]["content"]
    length = len(messages)
    window.fit([], messages, [], 2)
    assert len(messages) == length
    window.config.max_input_tokens = 800
    count = window.fit([], messages, [], 2)
    assert count == 1
    assert "新偏好" in json.dumps(prefix["content"], ensure_ascii=False)
    assert not any(m.get("_memory_change") for m in messages)
    persisted = store.transcript_memory_context(["a"])
    assert not persisted["events"]
    assert persisted["snapshot"][str(updated_id)]["content"] == "新偏好"


def test_fold_does_not_consume_newer_revision(store):
    identifier = add(store, "一")
    state = store.transcript_memory_context(["a"])
    store.update_memory_content(identifier, "二")
    updated = store.transcript_memory_context(["a"])
    store.fold_transcript_memory(state["revision"])
    assert store.transcript_memory_context(["a"]) == updated


def test_shared_workflows_replay_identical_prefix_and_changes(tmp_path):
    from momoi.models import IncomingMessage, AgentReply
    from momoi.config.models import AppConfig
    from momoi.integrations.models import LLMConfig
    from momoi.channel.onebot import OneBotConfig
    from momoi.runtime import MomoiDaemon
    from tests.support import provider_catalog

    daemon = MomoiDaemon(AppConfig(
        providers=provider_catalog(LLMConfig("http://localhost", "test", "model", 100, 0, 1, 0)),
        channel=OneBotConfig("ws://localhost", "123", 1, 60, 30, 30, 20),
        system_prompt="test", transcript_turns_min=8, transcript_turns_max=16,
        episode_unsummarized_tail_turns=2, memory_results=2,
        database=tmp_path / "shared.sqlite3", log_level="INFO",
    ))
    store = daemon.store
    identifier = add(store, "旧记忆")
    event = IncomingMessage("past", "1", "过去", 1, 1)
    store.add_event(event)
    store.commit_turn([event], event.text, AgentReply(["回答"]), turn_id="past")
    store.append_turn_journal("past", "assistant_exchange", {
        "content": "内部判断", "results": [],
    }, trust="runtime")
    stages = ("owner", "heartbeat", "goal", "webhook",
              "plan_step", "current_state_maintenance")
    for stage in stages:
        store.begin_turn(stage, stage, [stage])
    with store._db:
        store._db.execute("UPDATE turns SET started_at=? WHERE id != 'past'", (time.time(),))
    baseline = daemon.shared_turn_context("owner")["messages"]
    store.update_memory_content(identifier, "新记忆")
    contexts = [daemon.shared_turn_context(stage)["messages"] for stage in stages]
    def strip_bp(message):
        content = message["content"]
        if (isinstance(content, list) and len(content) == 1
                and set(content[0]) == {"type", "text", "cache_control"}
                and content[0]["type"] == "text"):
            return {**message, "content": content[0]["text"]}
        return message

    assert len({json.dumps(c, sort_keys=True) for c in contexts}) == 1
    assert contexts[0][0]["content"] == baseline[0]["content"]
    assert [strip_bp(m) for m in contexts[0][:-1][1:]] == [strip_bp(m) for m in baseline[1:]]
    assert contexts[0][-1]["_memory_change"]
    assert "新记忆" in json.dumps(contexts[0][-1]["content"], ensure_ascii=False)
    assert contexts[0][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    store.transcript_window_turn_limit(8, 16, force_compact=True)
    compacted = daemon.shared_turn_context("owner")["messages"]
    assert "新记忆" in json.dumps(compacted[0]["content"], ensure_ascii=False)
    assert not any(m.get("_memory_change") for m in compacted)
    store.close()


def test_running_request_sees_changes_folded_by_another_executor(store):
    identifier = add(store, "旧偏好")
    state = store.transcript_memory_context(["a"])
    prefix = context_data_message(("long_term_memories", "旧偏好"), required=True)
    prefix["_memory_snapshot"] = {
        "revision": state["revision"], "turn_ids": ["a"],
        "current": "旧偏好", "goals": "", "overrides": "",
    }
    store.forget_memory_by_id(identifier, "撤销")
    folded = store.transcript_memory_context(["b"], compact=True)
    assert not folded["events"]
    messages = [prefix, {"role": "user", "content": "当前"}]
    window = ContextWindow(SimpleNamespace(max_input_tokens=100000, context_compaction_ratio=1), store, None)
    window.fit([], messages, [], 1)
    assert '<delete' in messages[-1]["content"]
    assert messages[-1]["_memory_change"] == folded["revision"]
    assert store.transcript_memory_context(["b"])["boundary"] == "b"


def test_existing_window_adopts_current_history_format_immediately(tmp_path):
    import json
    from momoi.storage import Store
    store = Store(tmp_path / 'format.db')
    state = store.transcript_memory_context(['old'])
    del state['history_format']
    store._db.execute('UPDATE transcript_memory_state SET data_json=? WHERE id=1', (json.dumps(state),))
    store._db.commit()
    assert store.transcript_memory_context(['old'])['history_format'] == 4
    assert store.transcript_memory_context(['old'], compact=True)['history_format'] == 4
    assert store.transcript_memory_context(['old'])['history_format'] == 4
    store.close()


def test_episode_prefix_stays_frozen_until_compaction_and_survives_reopen(store, tmp_path):
    store.transcript_memory_context(["a", "b"])
    assert store.transcript_episode_snapshot("first summary") == "first summary"
    assert store.transcript_episode_snapshot("updated summary") == "first summary"
    reopened = Store(tmp_path / "memory.sqlite3")
    try:
        assert reopened.transcript_episode_snapshot("updated summary") == "first summary"
    finally:
        reopened.close()
    store.transcript_memory_context(["b"], compact=True)
    assert store.transcript_episode_snapshot("compacted summary") == "compacted summary"


def test_context_fit_reuses_episode_prefix_until_history_is_dropped(store, monkeypatch):
    calls = []

    def directory(retained, limit, *, before_timestamp):
        calls.append((retained, limit, before_timestamp))
        return []

    monkeypatch.setattr(store, "compacted_episode_directory", directory)
    summary = context_data_message(("recent_episodes", "frozen summary"), required=True)
    summary["_episode_summary_before"] = 123.0
    original = summary["content"]
    messages = [summary,
                {"role": "user", "content": "old " * 1000, "_history_turn_ids": ["a"]},
                {"role": "user", "content": "recent", "_history_turn_ids": ["b"]},
                {"role": "user", "content": "current"}]
    config = SimpleNamespace(max_input_tokens=100000, context_compaction_ratio=1,
                             summary_results=8)
    window = ContextWindow(config, store, None)
    for _ in range(2):
        assert window.fit([], messages, [], 3) == 3
        assert summary["content"] == original
        assert calls == []

    config.max_input_tokens = 800
    assert window.fit([], messages, [], 3) == 2
    assert calls == [(["b"], 8, 123.0)]
    assert "No episode summaries available." in summary["content"][0]["text"]
    assert window.fit([], messages, [], 2) == 2
    assert len(calls) == 1


def test_request_compaction_does_not_restore_dropped_turns_in_next_context(store):
    store.transcript_memory_context(["a", "b"])
    state = store.transcript_memory_context(["a", "b"])
    prefix = context_data_message(("long_term_memories", ""), required=True)
    prefix["_memory_snapshot"] = {
        "revision": state["revision"], "turn_ids": ["a", "b"],
        "current": "", "overrides": "", "goals": "",
    }
    messages = [prefix,
                {"role": "user", "content": "old " * 1000, "_history_turn_ids": ["a"]},
                {"role": "user", "content": "recent", "_history_turn_ids": ["b"]},
                {"role": "user", "content": "current"}]
    window = ContextWindow(SimpleNamespace(max_input_tokens=800, context_compaction_ratio=1), store, None)
    window.fit([], messages, [], 3)
    rows = [{"turn_id": "a"}, {"turn_id": "b"}, {"turn_id": "c"}]
    assert store.retained_transcript_rows(rows) == rows[1:]
    # A new executor observes the reduced boundary without resetting the snapshot.
    store.transcript_episode_snapshot("frozen")
    store.transcript_memory_context(["b", "c"])
    assert store.transcript_episode_snapshot("new summaries") == "frozen"


def test_folded_deletes_do_not_accumulate_in_prefix_and_clean_recall(store):
    from momoi.runtime.transcript.recall import remove_folded_memory_evidence
    import json
    identifier = add(store, 'old fact')
    state = store.transcript_memory_context(['a'])
    store.forget_memory_by_id(identifier, 'delete')
    changed = store.transcript_memory_context(['a'])
    assert changed['snapshot'] == state['snapshot']
    assert '<delete' in changed['events'][0]['content']
    store.fold_transcript_memory(changed['revision'])
    folded = store.transcript_memory_context(['a'])
    assert not folded['events'] and not folded['snapshot_overrides'] and not folded['overrides']
    for memory in ([{'id': identifier, 'content': 'old fact'}, {'id': 999, 'content': 'valid'}],
                   f'<memory id="{identifier}">old fact</memory><memory id="999">valid</memory>'):
        messages = [{'content': [{'type': 'tool_use', 'id': 'r', 'name': 'recall'}]},
                    {'content': [{'type': 'tool_result', 'tool_use_id': 'r',
                                  'content': json.dumps({'ok': True, 'memory': memory, 'episodes': ['keep']})}]}]
        remove_folded_memory_evidence(messages, folded['folded_overrides'])
        assert 'old fact' not in messages[-1]['content'][0]['content']
        assert 'valid' in messages[-1]['content'][0]['content']
        assert 'keep' in messages[-1]['content'][0]['content']


@pytest.mark.parametrize("kinds, expected", [
    ([], None), (["owner"], None), (["goal"], "goal"),
    (["goal", "heartbeat"], "heartbeat"),
    (["goal", "heartbeat", "webhook"], "webhook"),
    (["webhook", "heartbeat", "goal"], "webhook"),
])
@pytest.mark.parametrize("legacy", [False, True])
def test_archive_scan_preserves_precedence_and_explicit_metadata(store, kinds, expected, legacy):
    store.create_episode("mixed", episode_id="mixed")
    for index, kind in enumerate(kinds):
        identifier = f"{kind}:archive-test-{index}"
        store.begin_turn(identifier, kind, [f"{kind}:{index}"])
        # Historical mixed archives cannot be created through today's guarded API.
        with store._db:
            store._db.execute(
                "INSERT INTO episode_turns(episode_id,turn_id,ordinal,relation) VALUES('mixed',?,?,'primary')",
                (identifier, index + 1),
            )
        if legacy:
            with store._db:
                store._db.execute("UPDATE turns SET workflow_kind=NULL WHERE id=?", (identifier,))
    assert store._runtime_archive_kind("mixed") == expected
    with store._db:
        store._db.execute("UPDATE conversation_episodes SET archive_kind='goal' WHERE id='mixed'")
    assert store._runtime_archive_kind("mixed") == "goal"


def test_episode_snapshot_factory_is_lazy_durable_and_invalidated_on_compaction(store, tmp_path):
    calls = []

    def build():
        calls.append(True)
        return 'snapshot-' + str(len(calls))

    store.transcript_memory_context(['a'])
    assert store.transcript_episode_snapshot(build) == 'snapshot-1'
    changes = store._db.total_changes
    assert store.transcript_episode_snapshot(build) == 'snapshot-1'
    assert store._db.total_changes == changes
    reopened = Store(tmp_path / 'memory.sqlite3')
    try:
        assert reopened.transcript_episode_snapshot(build) == 'snapshot-1'
    finally:
        reopened.close()
    assert len(calls) == 1
    store.transcript_memory_context(['a'], compact=True)
    assert store.transcript_episode_snapshot(build) == 'snapshot-2'
    assert len(calls) == 2


def test_episode_context_skips_directory_query_with_frozen_snapshot(store, monkeypatch):
    from momoi.runtime.context.service import ContextService
    context = ContextService()
    context.store = store
    context.config = SimpleNamespace(summary_results=8)
    calls = []

    def directory(ids, limit, *, before_timestamp):
        calls.append((ids, limit, before_timestamp))
        return []

    monkeypatch.setattr(store, 'compacted_episode_directory', directory)
    # Without initialized memory state, build normally rather than persist a snapshot.
    first = context.episode_context_message(['a'], before_timestamp=10)
    assert calls == [(['a'], 8, 10)]
    store.transcript_memory_context(['a'])
    second = context.episode_context_message(['a'], before_timestamp=11)
    third = context.episode_context_message(['a', 'b'], before_timestamp=12)
    assert len(calls) == 2
    assert first['content'] == second['content'] == third['content']
    assert third['_episode_summary_before'] == 12
    assert third['_context_prefix']
    store.transcript_memory_context(['b'], compact=True)
    context.episode_context_message(['b'], before_timestamp=13)
    assert calls[-1] == (['b'], 8, 13)
    assert len(calls) == 3


def _insert_goal(store, goal_id: str, title: str, status: str = "active", updated_at: float | None = None):
    now = time.time() if updated_at is None else updated_at
    with store._db:
        store._db.execute(
            """INSERT INTO goals(id, title, success_criteria, next_action, source_event_id, status,
               plan_json, created_at, updated_at)
               VALUES(?, ?, 'done', 'continue', 'src', ?, '[]', ?, ?)""",
            (goal_id, title, status, now, now),
        )


def test_memory_catalog_snapshot_freezes_across_recall_mutations_and_refreshes_on_compaction(tmp_path, monkeypatch):
    from momoi.models import IncomingMessage, AgentReply
    from momoi.config.models import AppConfig
    from momoi.integrations.models import LLMConfig
    from momoi.channel.onebot import OneBotConfig
    from momoi.runtime import MomoiDaemon
    from tests.support import provider_catalog

    daemon = MomoiDaemon(AppConfig(
        providers=provider_catalog(LLMConfig("http://localhost", "test", "model", 100, 0, 1, 0)),
        channel=OneBotConfig("ws://localhost", "123", 1, 60, 30, 30, 20),
        system_prompt="test", transcript_turns_min=8, transcript_turns_max=16,
        episode_unsummarized_tail_turns=2, memory_results=2,
        database=tmp_path / "catalog.sqlite3", log_level="INFO",
    ))
    try:
        store = daemon.store
        first_id = add(store, "第一条召回记忆", activation="recall", key="r1")
        event = IncomingMessage("past", "1", "过去", 1, 1)
        store.add_event(event)
        store.commit_turn([event], event.text, AgentReply(["回答"]), turn_id="past")
        for turn_id in ("t1", "t2", "t3"):
            store.begin_turn(turn_id, "owner", [turn_id])
        with store._db:
            store._db.execute("UPDATE turns SET started_at=? WHERE id != 'past'", (time.time(),))

        calls = 0
        original_catalog = store.memory_catalog_context

        def counting_catalog(*args, **kwargs):
            nonlocal calls
            calls += 1
            return original_catalog(*args, **kwargs)

        monkeypatch.setattr(store, "memory_catalog_context", counting_catalog)

        baseline = daemon.shared_turn_context("t1")["messages"]
        assert calls == 1
        assert "1 条" in json.dumps(baseline[0]["content"], ensure_ascii=False)

        # Adding, expiring, or deleting recall memories must not mutate user[0] before compaction.
        second_id = add(store, "第二条召回记忆", activation="recall", key="r2")
        add(store, "第三条召回记忆", activation="recall", key="r3")
        after_add = daemon.shared_turn_context("t2")["messages"]
        assert calls == 1
        assert after_add[0]["content"] == baseline[0]["content"]

        with store._db:
            store._db.execute("UPDATE memories SET expires_at=1 WHERE id=?", (first_id,))
        store.forget_memory_by_id(second_id, "撤销")
        after_delete = daemon.shared_turn_context("t2")["messages"]
        assert calls == 1
        assert after_delete[0]["content"] == baseline[0]["content"]

        # At compaction boundary, memory_catalog refreshes to the live recall count.
        add(store, "第四条召回记忆", activation="recall", key="r4")
        store.transcript_window_turn_limit(8, 16, force_compact=True)
        compacted = daemon.shared_turn_context("t3")["messages"]
        assert calls == 2
        assert "2 条" in json.dumps(compacted[0]["content"], ensure_ascii=False)
    finally:
        daemon.store.close()


def test_goal_directory_freezes_user0_emits_deltas_and_refreshes_on_compaction(tmp_path):
    from momoi.models import IncomingMessage, AgentReply
    from momoi.config.models import AppConfig
    from momoi.integrations.models import LLMConfig
    from momoi.channel.onebot import OneBotConfig
    from momoi.runtime import MomoiDaemon
    from tests.support import provider_catalog

    daemon = MomoiDaemon(AppConfig(
        providers=provider_catalog(LLMConfig("http://localhost", "test", "model", 100, 0, 1, 0)),
        channel=OneBotConfig("ws://localhost", "123", 1, 60, 30, 30, 20),
        system_prompt="test", transcript_turns_min=8, transcript_turns_max=16,
        episode_unsummarized_tail_turns=2, memory_results=2,
        database=tmp_path / "goals.sqlite3", log_level="INFO",
    ))
    try:
        store = daemon.store
        _insert_goal(store, "g1", "初始目标")
        event = IncomingMessage("past", "1", "过去", 1, 1)
        store.add_event(event)
        store.commit_turn([event], event.text, AgentReply(["回答"]), turn_id="past")
        for turn_id in ("t1", "t2", "t3", "t4"):
            store.begin_turn(turn_id, "owner", [turn_id])
        with store._db:
            store._db.execute("UPDATE turns SET started_at=? WHERE id != 'past'", (time.time(),))

        baseline = daemon.shared_turn_context("t1")["messages"]
        baseline_user0 = json.dumps(baseline[0]["content"], ensure_ascii=False)
        assert "初始目标" in baseline_user0

        # Status/timestamp changes without changing (id, title) emit no delta and keep user[0] identical.
        store.update_goal_owner("g1", status="waiting", waiting_for="外部事件", next_action="稍后复查")
        unchanged = daemon.shared_turn_context("t2")["messages"]
        assert unchanged[0]["content"] == baseline[0]["content"]
        assert not any(m.get("_goal_directory_change") for m in unchanged)

        # Creating a goal, renaming an existing goal, and closing a goal keep user[0] byte-identical.
        _insert_goal(store, "g2", "新增目标")
        after_add = daemon.shared_turn_context("t2")["messages"]
        assert after_add[0]["content"] == baseline[0]["content"]
        goal_deltas = [m for m in after_add if m.get("_goal_directory_change")]
        assert len(goal_deltas) == 1
        assert "<add " in json.dumps(goal_deltas[0]["content"], ensure_ascii=False)
        assert "新增目标" in json.dumps(goal_deltas[0]["content"], ensure_ascii=False)

        store.update_goal_owner("g2", title="改名后的目标")
        with store._db:
            store._db.execute("UPDATE goals SET status='done', updated_at=? WHERE id='g1'", (time.time(),))
        after_edit_close = daemon.shared_turn_context("t3")["messages"]
        assert after_edit_close[0]["content"] == baseline[0]["content"]
        goal_deltas = [m for m in after_edit_close if m.get("_goal_directory_change")]
        assert len(goal_deltas) == 2
        second_delta = json.dumps(goal_deltas[1]["content"], ensure_ascii=False)
        assert "<replace " in second_delta and "改名后的目标" in second_delta
        assert "<delete " in second_delta and 'id=\\"g1\\"' in second_delta

        # Replyer's memory_state["events"] never contains goal_directory_changes.
        replyer_state = store.transcript_memory_context(["past"], track_boundary=False)
        assert not any("goal_directory" in str(ev.get("content", "")) for ev in replyer_state["events"])

        # Compaction refreshes user[0] and clears goal_directory delta messages.
        store.transcript_window_turn_limit(8, 16, force_compact=True)
        compacted = daemon.shared_turn_context("t4")["messages"]
        compacted_user0 = json.dumps(compacted[0]["content"], ensure_ascii=False)
        assert "改名后的目标" in compacted_user0
        assert "初始目标" not in compacted_user0
        assert not any(m.get("_goal_directory_change") for m in compacted)
    finally:
        daemon.store.close()


def test_interleaved_memory_and_goal_deltas_preserve_chronological_order(tmp_path):
    from momoi.models import IncomingMessage, AgentReply
    from momoi.config.models import AppConfig
    from momoi.integrations.models import LLMConfig
    from momoi.channel.onebot import OneBotConfig
    from momoi.runtime import MomoiDaemon
    from tests.support import provider_catalog

    daemon = MomoiDaemon(AppConfig(
        providers=provider_catalog(LLMConfig("http://localhost", "test", "model", 100, 0, 1, 0)),
        channel=OneBotConfig("ws://localhost", "123", 1, 60, 30, 30, 20),
        system_prompt="test", transcript_turns_min=8, transcript_turns_max=16,
        episode_unsummarized_tail_turns=2, memory_results=2,
        database=tmp_path / "interleave.sqlite3", log_level="INFO",
    ))
    try:
        store = daemon.store
        event = IncomingMessage("past", "1", "过去", 1, 1)
        store.add_event(event)
        store.commit_turn([event], event.text, AgentReply(["回答"]), turn_id="past")
        store.begin_turn("t1", "owner", ["t1"])
        with store._db:
            store._db.execute("UPDATE turns SET started_at=? WHERE id != 'past'", (time.time(),))

        daemon.shared_turn_context("t1")
        _insert_goal(store, "g1", "先建目标")
        first = daemon.shared_turn_context("t1")["messages"]
        add(store, "后加记忆", activation="always", key="m1")
        second = daemon.shared_turn_context("t1")["messages"]
        _insert_goal(store, "g2", "再建目标")
        third = daemon.shared_turn_context("t1")["messages"]

        markers = [
            "goal" if m.get("_goal_directory_change") else "memory"
            for m in third
            if m.get("_goal_directory_change") or m.get("_memory_change")
        ]
        assert markers == ["goal", "memory", "goal"]
        assert first[0]["content"] == second[0]["content"] == third[0]["content"]
    finally:
        daemon.store.close()


def test_shared_turn_context_uses_lightweight_goal_directory_without_baseline_retrieval(tmp_path, monkeypatch):
    from momoi.config.models import AppConfig
    from momoi.integrations.models import LLMConfig
    from momoi.channel.onebot import OneBotConfig
    from momoi.runtime import MomoiDaemon
    from tests.support import provider_catalog

    daemon = MomoiDaemon(AppConfig(
        providers=provider_catalog(LLMConfig("http://localhost", "test", "model", 100, 0, 1, 0)),
        channel=OneBotConfig("ws://localhost", "123", 1, 60, 30, 30, 20),
        system_prompt="test", transcript_turns_min=8, transcript_turns_max=16,
        episode_unsummarized_tail_turns=2, memory_results=2,
        database=tmp_path / "lightweight.sqlite3", log_level="INFO",
    ))
    try:
        _insert_goal(daemon.store, "g1", "轻量目录")
        daemon.store.begin_turn("t1", "owner", ["t1"])
        monkeypatch.setattr(
            daemon,
            "owner_context_baseline",
            lambda: (_ for _ in ()).throw(AssertionError("owner_context_baseline should not be called")),
        )
        shared = daemon.shared_turn_context("t1")
        assert "轻量目录" in json.dumps(shared["messages"][0]["content"], ensure_ascii=False)
        assert "轻量目录" in daemon.goal_directory_context()
    finally:
        daemon.store.close()


def test_mid_turn_compaction_refreshes_goal_directory_and_memory_catalog_snapshots(store):
    _insert_goal(store, "g1", "旧目标")
    add(store, "旧召回", activation="recall", key="r1")
    mem_state = store.transcript_memory_context(["a"])
    goal_state = store.transcript_goal_directory_context(["a"], store.list_goals())
    old_catalog = store.transcript_memory_catalog_snapshot(store.memory_catalog_context)
    prefix = context_data_message(
        ("long_term_memories", ""),
        ("goal_directory", '<goal id="g1" title="旧目标" />'),
        ("memory_catalog", old_catalog),
        required=True,
        cache_control=False,
    )
    prefix["_memory_snapshot"] = {
        "revision": mem_state["revision"],
        "goal_revision": goal_state["revision"],
        "turn_ids": ["a"],
        "current": "",
        "goals": '<goal id="g1" title="旧目标" />',
        "catalog": old_catalog,
        "overrides": "",
    }
    messages = [
        prefix,
        {"role": "user", "content": "历史" * 1000, "_history_turn_ids": ["a"]},
        {"role": "user", "content": "当前"},
    ]
    window = ContextWindow(SimpleNamespace(max_input_tokens=100000, context_compaction_ratio=1), store, None)

    # Mid-turn goal + recall changes do not rewrite user[0]; goal delta is appended.
    _insert_goal(store, "g2", "新目标")
    add(store, "新召回", activation="recall", key="r2")
    original_prefix = json.dumps(prefix["content"], ensure_ascii=False)
    assert window.fit([], messages, [], 2) == 2
    assert json.dumps(prefix["content"], ensure_ascii=False) == original_prefix
    assert any(m.get("_goal_directory_change") for m in messages)

    # Triggering mid-turn compaction refreshes user[0] and persists the new snapshots.
    window.config.max_input_tokens = 800
    assert window.fit([], messages, [], 2) == 1
    refreshed = json.dumps(prefix["content"], ensure_ascii=False)
    assert "新目标" in refreshed
    assert "2 条" in refreshed
    assert not any(m.get("_goal_directory_change") for m in messages)
    assert store.transcript_memory_catalog_snapshot(lambda: "should-not-run") == store.memory_catalog_context()
    persisted_goals = store.transcript_goal_directory_context(["a"], store.list_goals())
    assert "g2" in persisted_goals["snapshot"]
    assert not persisted_goals["events"]


def test_compaction_prunes_stale_dropped_turn_ids_and_folded_overrides(store):
    for idx, turn_id in enumerate(("t1", "t2", "t3", "t4"), start=1):
        store.begin_turn(turn_id, "owner", [turn_id])
        with store._db:
            store._db.execute(
                "UPDATE turns SET state='completed', updated_at=? WHERE id=?",
                (float(idx * 10), turn_id),
            )

    mem_id = add(store, "旧常驻记忆", key="old.pref")
    store.transcript_memory_context(["t1", "t2"])
    store.forget_memory_by_id(mem_id, "撤销")
    store.transcript_memory_context(["t1", "t2"])
    store.persist_transcript_compaction(["t1"], None)

    raw = json.loads(
        store._db.execute("SELECT data_json FROM transcript_memory_state WHERE id=1").fetchone()[0]
    )
    assert raw["dropped_turn_ids"] == ["t1"]

    # First compaction at ["t2", "t3"]: t1 is older than boundary t2 -> pruned;
    # newly folded override for mem_id is anchored at t3 -> retained.
    compacted1 = store.transcript_memory_context(["t2", "t3"], compact=True)
    assert compacted1["dropped_turn_ids"] == []
    assert str(mem_id) in compacted1["folded_overrides"]

    # Second compaction at ["t3", "t4"]: anchor t3 is still in window -> retained.
    compacted2 = store.transcript_memory_context(["t3", "t4"], compact=True)
    assert str(mem_id) in compacted2["folded_overrides"]

    # Third compaction at ["t4"]: anchor t3 has left the window -> folded_overrides pruned.
    compacted3 = store.transcript_memory_context(["t4"], compact=True)
    assert compacted3["folded_overrides"] == {}
    assert compacted3["folded_override_anchors"] == {}


def test_concurrent_compaction_emits_only_delta_without_old_folded_or_unchanged_memories(store):
    from momoi.storage.memory.presentation import format_memory

    old_deleted = add(store, "很久以前删除的记忆", key="ancient")
    keep_one = add(store, "保持不变的记忆一", key="keep1")
    keep_two = add(store, "保持不变的记忆二", key="keep2")
    to_delete = add(store, "将被并发删除的记忆", key="del")

    store.transcript_memory_context(["a"])
    store.forget_memory_by_id(old_deleted, "早先删除")
    # Compact old_deleted into folded_overrides before the running turn starts.
    base_state = store.transcript_memory_context(["a", "b"], compact=True)
    assert str(old_deleted) in base_state["folded_overrides"]

    prefix = context_data_message(
        ("long_term_memories", store._memory_context(list(base_state["observed"].values()))),
        required=True,
    )
    prefix["_memory_snapshot"] = {
        "revision": base_state["revision"],
        "turn_ids": ["a", "b"],
        "current": store._memory_context(list(base_state["observed"].values())),
        "observed_memories": {
            str(k): format_memory(v) for k, v in base_state["observed"].items()
        },
        "goals": "",
        "overrides": "",
    }

    # Another executor deletes `to_delete`, adds `added_concurrent`, and compacts.
    store.forget_memory_by_id(to_delete, "并发删除")
    added_concurrent = add(store, "并发新增的记忆", key="added")
    folded = store.transcript_memory_context(["b", "c"], compact=True)
    assert not folded["events"]

    messages = [prefix, {"role": "user", "content": "当前"}]
    window = ContextWindow(SimpleNamespace(max_input_tokens=100000, context_compaction_ratio=1), store, None)
    window.fit([], messages, [], 1)

    delta_msg = messages[-1]
    assert delta_msg["_memory_change"] == folded["revision"]
    content = delta_msg["content"]
    assert f'id="{to_delete}"' in content and "<delete" in content
    assert f'id="{added_concurrent}"' in content and "并发新增的记忆" in content
    # Must NOT dump unchanged always memories or old folded_overrides.
    assert "保持不变的记忆一" not in content
    assert "保持不变的记忆二" not in content
    assert f'id="{old_deleted}"' not in content


def test_context_fit_refreshes_episode_summary_once_when_dropping_multiple_turns(store, monkeypatch):
    calls = []

    def directory(retained, limit, *, before_timestamp):
        calls.append((list(retained), limit, before_timestamp))
        return []

    monkeypatch.setattr(store, "compacted_episode_directory", directory)
    summary = context_data_message(("recent_episodes", "frozen summary"), required=True)
    summary["_episode_summary_before"] = 500.0
    messages = [
        summary,
        {"role": "user", "content": "old1 " * 400, "_history_turn_ids": ["t1"]},
        {"role": "user", "content": "old2 " * 400, "_history_turn_ids": ["t2"]},
        {"role": "user", "content": "old3 " * 400, "_history_turn_ids": ["t3"]},
        {"role": "user", "content": "old4 " * 400, "_history_turn_ids": ["t4"]},
        {"role": "user", "content": "recent", "_history_turn_ids": ["t5"]},
        {"role": "user", "content": "current"},
    ]
    config = SimpleNamespace(max_input_tokens=400, context_compaction_ratio=1, summary_results=8)
    window = ContextWindow(config, store, None)
    remaining = window.fit([], messages, [], 6)
    assert remaining == 2
    # Must query compacted_episode_directory once after trimming, not 4 times inside the loop.
    assert calls == [(["t5"], 8, 500.0)]


def test_single_turn_oversize_degrades_recall_oldest_first_preserving_result_ref(store):
    def make_recall_payload(ref: str, repeat: int) -> str:
        return json.dumps(
            {
                "ok": True,
                "result_ref": ref,
                "memory": [
                    {"id": 1, "kind": "fact", "key": "k", "content": "详细记忆内容" * repeat}
                ],
                "episodes": [
                    {"id": "ep1", "title": "旧话题", "summary": "摘要" * repeat, "turns": ["原文" * repeat]}
                ],
            },
            ensure_ascii=False,
        )

    old_recall = make_recall_payload("tr_old_recall", 200)
    new_recall = make_recall_payload("tr_new_recall", 200)
    messages = [
        {"role": "user", "content": "当前问题"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "rc1", "name": "recall", "input": {"query": "old"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "rc1", "content": old_recall}]},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "rc2", "name": "recall", "input": {"query": "new"}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "rc2", "content": new_recall}]},
    ]
    from momoi.runtime.agent.context_window import _estimate_context_tokens

    full_tokens = _estimate_context_tokens([], messages, [])
    # Case 1: Between compaction_limit and hard_limit -> recall must NOT be touched.
    window = ContextWindow(
        SimpleNamespace(max_input_tokens=full_tokens + 50, context_compaction_ratio=0.5),
        store,
        None,
    )
    window.fit([], messages, [], 0)
    assert messages[2]["content"][0]["content"] == old_recall
    assert messages[4]["content"][0]["content"] == new_recall

    # Case 2: Over hard_limit enough that degrading only the oldest recall brings it under hard_limit.
    target_limit = int(full_tokens * 0.7)
    window.config.max_input_tokens = target_limit
    window.config.context_compaction_ratio = 0.9
    window.fit([], messages, [], 0)
    degraded_old = json.loads(messages[2]["content"][0]["content"])
    assert degraded_old["history_truncated"] is True
    assert degraded_old["result_ref"] == "tr_old_recall"
    assert messages[4]["content"][0]["content"] == new_recall
    assert _estimate_context_tokens([], messages, []) <= target_limit

    # Case 3: Tighter hard_limit forces degrading the newer recall too, still preserving result_ref.
    tight_limit = int(full_tokens * 0.35)
    window.config.max_input_tokens = tight_limit
    window.fit([], messages, [], 0)
    degraded_new = json.loads(messages[4]["content"][0]["content"])
    assert degraded_new["history_truncated"] is True
    assert degraded_new["result_ref"] == "tr_new_recall"
    assert _estimate_context_tokens([], messages, []) <= tight_limit


