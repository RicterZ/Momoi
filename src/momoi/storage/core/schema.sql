CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    message_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    occurred_at REAL NOT NULL,
    received_at REAL NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '',
    processed INTEGER NOT NULL DEFAULT 0 CHECK (processed IN (0, 1))
);
CREATE INDEX IF NOT EXISTS events_native_message ON events(kind, message_id);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'event')),
    content TEXT NOT NULL,
    created_at REAL NOT NULL,
    source_event_ids_json TEXT NOT NULL,
    outbox_id INTEGER,
    delivery_state TEXT NOT NULL DEFAULT 'delivered' CHECK (
        delivery_state IN ('internal', 'queued', 'delivered', 'uncertain', 'failed')
    )
);
CREATE INDEX IF NOT EXISTS messages_delivery
    ON messages(delivery_state, outbox_id);
CREATE UNIQUE INDEX IF NOT EXISTS messages_outbox
    ON messages(outbox_id) WHERE outbox_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS messages_turn
    ON messages(turn_id, id);
CREATE TABLE IF NOT EXISTS transcript_window_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    current_turns INTEGER NOT NULL,
    observed_turn_id TEXT NOT NULL,
    observed_updated_at REAL NOT NULL,
    observed_total_turns INTEGER
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id TEXT NOT NULL,
    dedupe_key TEXT NOT NULL UNIQUE,
    text TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    possible_duplicate INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    last_error TEXT,
    kind TEXT NOT NULL DEFAULT 'text',
    media_path TEXT,
    payload_json TEXT NOT NULL DEFAULT '',
    target_channel TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS outbox_turn_state ON outbox(turn_id, state);
CREATE TABLE IF NOT EXISTS reflections (
    id TEXT PRIMARY KEY,
    local_date TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed')),
    scheduled_at REAL NOT NULL,
    retry_at REAL,
    claimed_at REAL,
    summary TEXT NOT NULL DEFAULT '',
    memories_json TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS reflections_due
    ON reflections(scheduled_at, retry_at) WHERE state='pending';
CREATE TABLE IF NOT EXISTS weekly_reflections (
    period_end TEXT PRIMARY KEY,
    scheduled_at REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed')),
    claimed_at REAL,
    retry_at REAL,
    input_json TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE TABLE IF NOT EXISTS reflection_memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    evidence TEXT NOT NULL,
    confidence REAL NOT NULL,
    triggers_json TEXT NOT NULL DEFAULT '[]',
    source_reflection_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(kind, key),
    FOREIGN KEY (source_reflection_id) REFERENCES reflections(id)
);
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    activation TEXT NOT NULL DEFAULT 'recall' CHECK (
        activation IN ('always', 'recent', 'recall', 'scoped')
    ),
    authority TEXT NOT NULL CHECK (authority = 'owner'),
    source_event_id TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    importance REAL NOT NULL DEFAULT 0.5,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL,
    superseded_by INTEGER,
    meta_json TEXT NOT NULL DEFAULT '{}',
    scope_key TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS memories_active
    ON memories(kind, key) WHERE superseded_by IS NULL;
CREATE INDEX IF NOT EXISTS memories_activation
    ON memories(activation, updated_at DESC) WHERE superseded_by IS NULL;
-- Reflects a forgotten reflection insight. Separate from memory_tombstones
-- because the two planes keep independent key spaces: forgetting an insight
-- must never hide a confirmed fact that happens to share kind and key.
CREATE TABLE IF NOT EXISTS reflection_memory_tombstones (
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS memory_commits (
    operation_id TEXT PRIMARY KEY,
    input_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    committed_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_tombstones (
    scope_key TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    evidence_quote TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (scope_key, kind, key)
);
CREATE TABLE IF NOT EXISTS memory_evidence (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id INTEGER NOT NULL,
    source_event_id TEXT NOT NULL,
    quote TEXT NOT NULL,
    created_at REAL NOT NULL,
    UNIQUE(memory_id, source_event_id, quote)
);
CREATE TABLE IF NOT EXISTS goals (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    success_criteria TEXT NOT NULL,
    source_event_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('active', 'waiting', 'blocked', 'done', 'cancelled')
    ),
    plan_json TEXT NOT NULL,
    next_action TEXT NOT NULL DEFAULT '',
    waiting_for TEXT NOT NULL DEFAULT '',
    blocked_reason TEXT NOT NULL DEFAULT '',
    latest_result TEXT NOT NULL DEFAULT '',
    schedule_json TEXT NOT NULL DEFAULT '',
    next_review_at REAL,
    retry_at REAL,
    failure_count INTEGER NOT NULL DEFAULT 0,
    review_claimed_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS goals_due
    ON goals(next_review_at) WHERE status IN ('active', 'waiting');
CREATE TABLE IF NOT EXISTS self_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mood_state TEXT NOT NULL,
    mood_intensity REAL NOT NULL,
    mood_cause TEXT NOT NULL,
    mood_updated_at REAL NOT NULL,
    activity TEXT NOT NULL,
    activity_result TEXT NOT NULL DEFAULT '',
    activity_since REAL NOT NULL,
    last_heartbeat_at REAL,
    next_heartbeat_at REAL NOT NULL DEFAULT 0,
    heartbeat_claimed_at REAL,
    heartbeat_claim_kind TEXT CHECK (
        heartbeat_claim_kind IN ('ordinary', 'manual')
    ),
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL UNIQUE,
    goal_id TEXT NOT NULL,
    notification_key TEXT NOT NULL,
    priority TEXT NOT NULL CHECK (priority IN ('normal', 'urgent')),
    reason TEXT NOT NULL,
    messages_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'queued', 'superseded')),
    not_before REAL NOT NULL,
    claimed_at REAL,
    created_at REAL NOT NULL,
    queued_at REAL,
    superseded_at REAL,
    superseded_reason TEXT NOT NULL DEFAULT '',
    target_channel TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS notifications_due
    ON notifications(not_before) WHERE state='pending';
CREATE TABLE IF NOT EXISTS emotions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    description TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    capability TEXT NOT NULL DEFAULT 'external_effect',
    arguments_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('dispatching', 'completed')),
    result_json TEXT,
    ok INTEGER,
    started_at REAL NOT NULL,
    completed_at REAL,
    UNIQUE(turn_id, tool_call_id)
);
CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    parent_turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
    kind TEXT NOT NULL CHECK (kind IN ('owner', 'autonomous')),
    workflow_kind TEXT CHECK (workflow_kind IN (
        'owner', 'webhook', 'goal', 'heartbeat', 'reply_followup',
        'reflection', 'weekly_reflection', 'memory_maintenance', 'memory_verification', 'memory_operation', 'episode_consolidate',
        'episode_anneal', 'episode_relation', 'episode_memory_maintenance', 'current_state_maintenance', 'plan_step', 'channel_event', 'subagent'
    )),
    source_ids_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('running', 'needs_reconciliation', 'completed', 'cancelled')
    ),
    external_effect_started INTEGER NOT NULL DEFAULT 0
        CHECK (external_effect_started IN (0, 1)),
    stage TEXT NOT NULL DEFAULT 'started',
    failure_reason TEXT,
    llm_calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS turns_context_recent
    ON turns(updated_at DESC, kind, id) WHERE state<>'running';
CREATE TABLE IF NOT EXISTS conversation_episodes (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'closing', 'closed')),
    title TEXT NOT NULL,
    summary_evidence_json TEXT NOT NULL DEFAULT '[]',
    narrative_summary TEXT NOT NULL DEFAULT '',
    emotional_context_json TEXT NOT NULL DEFAULT '{}',
    recall_cues_json TEXT NOT NULL DEFAULT '[]',
    triggers_json TEXT NOT NULL DEFAULT '[]',
    triggers_manual INTEGER NOT NULL DEFAULT 0,
    outcomes_json TEXT NOT NULL DEFAULT '[]',
    summarized_through_ordinal INTEGER NOT NULL DEFAULT 0
        CHECK (summarized_through_ordinal >= 0),
    topics_json TEXT NOT NULL DEFAULT '[]',
    entities_json TEXT NOT NULL DEFAULT '[]',
    open_loops_json TEXT NOT NULL DEFAULT '[]',
    summary_claimed_at REAL,
    summary_retry_at REAL,
    summary_failure_count INTEGER NOT NULL DEFAULT 0,
    summary_abandoned_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    closed_at REAL,
    archive_kind TEXT,
    archive_day TEXT
);
CREATE INDEX IF NOT EXISTS conversation_episodes_candidates
    ON conversation_episodes(status, updated_at DESC);
CREATE TABLE IF NOT EXISTS recall_episode_ids (
    id INTEGER PRIMARY KEY,
    episode_id TEXT NOT NULL UNIQUE,
    FOREIGN KEY (episode_id) REFERENCES conversation_episodes(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS recall_terms (
    id INTEGER PRIMARY KEY,
    term TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS episode_recall_terms (
    episode_key INTEGER NOT NULL,
    term_id INTEGER NOT NULL,
    PRIMARY KEY (episode_key, term_id),
    FOREIGN KEY (episode_key) REFERENCES recall_episode_ids(id) ON DELETE CASCADE,
    FOREIGN KEY (term_id) REFERENCES recall_terms(id) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS episode_message_recall_terms (
    episode_key INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    term_id INTEGER NOT NULL,
    PRIMARY KEY (episode_key, message_id, term_id),
    FOREIGN KEY (episode_key) REFERENCES recall_episode_ids(id) ON DELETE CASCADE,
    FOREIGN KEY (message_id) REFERENCES messages(id) ON DELETE CASCADE,
    FOREIGN KEY (term_id) REFERENCES recall_terms(id) ON DELETE CASCADE
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS episode_recall_terms_lookup
    ON episode_recall_terms(term_id, episode_key);
CREATE INDEX IF NOT EXISTS episode_message_recall_terms_lookup
    ON episode_message_recall_terms(term_id, episode_key, message_id);
CREATE TABLE IF NOT EXISTS episode_turns (
    episode_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal > 0),
    relation TEXT NOT NULL CHECK (relation IN ('primary', 'related')),
    unit_ids_json TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (episode_id, turn_id),
    UNIQUE (episode_id, ordinal),
    FOREIGN KEY (episode_id) REFERENCES conversation_episodes(id) ON DELETE CASCADE,
    FOREIGN KEY (turn_id) REFERENCES turns(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS episode_turns_by_turn
    ON episode_turns(turn_id, relation);
CREATE TABLE IF NOT EXISTS episode_links (
    from_episode_id TEXT NOT NULL,
    to_episode_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('continues', 'references', 'supersedes')),
    PRIMARY KEY (from_episode_id, to_episode_id, kind),
    CHECK (from_episode_id <> to_episode_id),
    FOREIGN KEY (from_episode_id) REFERENCES conversation_episodes(id)
        ON DELETE CASCADE,
    FOREIGN KEY (to_episode_id) REFERENCES conversation_episodes(id)
        ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS episode_relation_settings (
    id INTEGER PRIMARY KEY CHECK (id=1),
    enabled_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS episode_relations (
    source_episode_id TEXT NOT NULL REFERENCES conversation_episodes(id) ON DELETE CASCADE,
    target_episode_id TEXT NOT NULL REFERENCES conversation_episodes(id) ON DELETE CASCADE,
    relation TEXT NOT NULL CHECK (relation IN ('follows_up', 'revises', 'context')),
    explanation TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    source_summary_ordinal INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (source_episode_id, target_episode_id),
    CHECK (source_episode_id <> target_episode_id)
);
CREATE INDEX IF NOT EXISTS episode_relations_target ON episode_relations(target_episode_id);
CREATE TABLE IF NOT EXISTS episode_relation_reviews (
    source_episode_id TEXT NOT NULL REFERENCES conversation_episodes(id) ON DELETE CASCADE,
    target_episode_id TEXT NOT NULL REFERENCES conversation_episodes(id) ON DELETE CASCADE,
    decision TEXT NOT NULL CHECK (decision='unrelated'),
    source_summary_ordinal INTEGER NOT NULL,
    target_summary_ordinal INTEGER NOT NULL,
    reviewed_at REAL NOT NULL,
    PRIMARY KEY (source_episode_id, target_episode_id),
    CHECK (source_episode_id <> target_episode_id)
);
CREATE INDEX IF NOT EXISTS episode_relation_reviews_target ON episode_relation_reviews(target_episode_id);
CREATE TABLE IF NOT EXISTS episode_relation_jobs (
    episode_id TEXT PRIMARY KEY REFERENCES conversation_episodes(id) ON DELETE CASCADE,
    processed_ordinal INTEGER NOT NULL DEFAULT 0,
    claimed_at REAL,
    retry_at REAL NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    review_generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS episode_consolidation_decisions (
    turn_id TEXT PRIMARY KEY,
    action TEXT NOT NULL CHECK (action IN ('ignored', 'linked', 'deferred')),
    episode_id TEXT,
    reason TEXT NOT NULL DEFAULT '',
    processed_at REAL NOT NULL,
    FOREIGN KEY (turn_id) REFERENCES turns(id) ON DELETE CASCADE,
    FOREIGN KEY (episode_id) REFERENCES conversation_episodes(id)
        ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS episode_consolidation_decisions_by_action_time
    ON episode_consolidation_decisions(action, processed_at);
CREATE TABLE IF NOT EXISTS context_plans (
    turn_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    source_event_ids_json TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    retrieval_json TEXT NOT NULL DEFAULT '{}',
    state TEXT NOT NULL DEFAULT 'planned'
        CHECK (state IN ('planned', 'recalled', 'superseded', 'degraded')),
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (turn_id, revision),
    FOREIGN KEY (turn_id) REFERENCES turns(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS context_plans_latest
    ON context_plans(turn_id, revision DESC);

-- Semantic recall is a derived, rebuildable index. Source triggers only enqueue
-- identities; they never construct text or call the embedding service.
CREATE TABLE IF NOT EXISTS semantic_spaces (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK (dimensions > 0),
    query_template_version INTEGER NOT NULL,
    document_template_version INTEGER NOT NULL,
    calibration_profile TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('building', 'active', 'retired')),
    created_at REAL NOT NULL,
    activated_at REAL,
    UNIQUE (
        provider, model, dimensions,
        query_template_version, document_template_version,
        calibration_profile
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS semantic_spaces_one_active
    ON semantic_spaces(state) WHERE state='active';

CREATE TABLE IF NOT EXISTS semantic_dirty_sources (
    source_type TEXT NOT NULL CHECK (
        source_type IN ('confirmed_memory', 'reflection_memory', 'episode')
    ),
    source_id TEXT NOT NULL,
    changed_at REAL NOT NULL,
    claimed_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL,
    last_error TEXT,
    PRIMARY KEY (source_type, source_id)
);
CREATE INDEX IF NOT EXISTS semantic_dirty_sources_ready
    ON semantic_dirty_sources(retry_at, changed_at);

CREATE TABLE IF NOT EXISTS semantic_documents (
    space_id TEXT NOT NULL,
    document_type TEXT NOT NULL CHECK (
        document_type IN (
            'confirmed_memory', 'reflection_memory',
            'episode_summary', 'episode_turn', 'episode_cue'
        )
    ),
    source_id TEXT NOT NULL,
    parent_id TEXT NOT NULL DEFAULT '',
    chunk_index INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    source_ids_json TEXT NOT NULL DEFAULT '[]',
    starts_at REAL,
    ends_at REAL,
    state TEXT NOT NULL CHECK (
        state IN ('pending', 'encoding', 'ready', 'retry', 'inactive')
    ),
    vector BLOB,
    dimensions INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    embedded_at REAL,
    PRIMARY KEY (space_id, document_type, source_id, chunk_index),
    FOREIGN KEY (space_id) REFERENCES semantic_spaces(id) ON DELETE CASCADE,
    CHECK (
        state <> 'ready'
        OR vector IS NOT NULL AND dimensions IS NOT NULL
    )
);
CREATE INDEX IF NOT EXISTS semantic_documents_pending
    ON semantic_documents(space_id, state, retry_at, updated_at);
CREATE INDEX IF NOT EXISTS semantic_documents_parent
    ON semantic_documents(space_id, document_type, parent_id);

CREATE TRIGGER IF NOT EXISTS semantic_memories_insert
AFTER INSERT ON memories BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('confirmed_memory', CAST(NEW.id AS TEXT),
            (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;
CREATE TRIGGER IF NOT EXISTS semantic_memories_update
AFTER UPDATE OF kind, key, content, activation, expires_at, superseded_by
ON memories BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('confirmed_memory', CAST(NEW.id AS TEXT),
            (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;
CREATE TRIGGER IF NOT EXISTS semantic_memories_delete
AFTER DELETE ON memories BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('confirmed_memory', CAST(OLD.id AS TEXT),
            (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;

CREATE TRIGGER IF NOT EXISTS semantic_tombstones_insert
AFTER INSERT ON memory_tombstones BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    SELECT 'confirmed_memory', CAST(id AS TEXT),
           (julianday('now') - 2440587.5) * 86400.0
    FROM memories WHERE kind=NEW.kind AND key=NEW.key;
END;
CREATE TRIGGER IF NOT EXISTS semantic_tombstones_update
AFTER UPDATE OF kind, key ON memory_tombstones BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    SELECT 'confirmed_memory', CAST(id AS TEXT),
           (julianday('now') - 2440587.5) * 86400.0
    FROM memories
    WHERE (kind=OLD.kind AND key=OLD.key) OR (kind=NEW.kind AND key=NEW.key);
END;
CREATE TRIGGER IF NOT EXISTS semantic_tombstones_delete
AFTER DELETE ON memory_tombstones BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    SELECT 'confirmed_memory', CAST(id AS TEXT),
           (julianday('now') - 2440587.5) * 86400.0
    FROM memories WHERE kind=OLD.kind AND key=OLD.key;
END;

CREATE TRIGGER IF NOT EXISTS semantic_reflections_insert
AFTER INSERT ON reflection_memories BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('reflection_memory', CAST(NEW.id AS TEXT),
            (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;
CREATE TRIGGER IF NOT EXISTS semantic_reflections_update
AFTER UPDATE OF kind, key, content ON reflection_memories BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('reflection_memory', CAST(NEW.id AS TEXT),
            (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;
CREATE TRIGGER IF NOT EXISTS semantic_reflections_delete
AFTER DELETE ON reflection_memories BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('reflection_memory', CAST(OLD.id AS TEXT),
            (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;

CREATE TRIGGER IF NOT EXISTS semantic_episodes_insert
AFTER INSERT ON conversation_episodes BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('episode', NEW.id, (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;
DROP TRIGGER IF EXISTS semantic_episodes_update;
CREATE TRIGGER semantic_episodes_update
AFTER UPDATE OF status, title, narrative_summary,
                outcomes_json, recall_cues_json, summarized_through_ordinal,
                topics_json, entities_json, open_loops_json
ON conversation_episodes BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('episode', NEW.id, (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;
CREATE TRIGGER IF NOT EXISTS semantic_episodes_delete
AFTER DELETE ON conversation_episodes BEGIN
    INSERT INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('episode', OLD.id, (julianday('now') - 2440587.5) * 86400.0)
    ON CONFLICT(source_type, source_id) DO UPDATE SET
        changed_at=excluded.changed_at, claimed_at=NULL, retry_at=NULL,
        last_error=NULL;
END;

CREATE TRIGGER IF NOT EXISTS semantic_episode_turns_insert
AFTER INSERT ON episode_turns BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('episode', NEW.episode_id,
            (julianday('now') - 2440587.5) * 86400.0);
END;
CREATE TRIGGER IF NOT EXISTS semantic_episode_turns_update
AFTER UPDATE OF episode_id, turn_id, ordinal, relation, unit_ids_json
ON episode_turns BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('episode', OLD.episode_id,
            (julianday('now') - 2440587.5) * 86400.0);
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('episode', NEW.episode_id,
            (julianday('now') - 2440587.5) * 86400.0);
END;
CREATE TRIGGER IF NOT EXISTS semantic_episode_turns_delete
AFTER DELETE ON episode_turns BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    VALUES ('episode', OLD.episode_id,
            (julianday('now') - 2440587.5) * 86400.0);
END;

CREATE TRIGGER IF NOT EXISTS semantic_messages_insert
AFTER INSERT ON messages BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    SELECT 'episode', episode_id,
           (julianday('now') - 2440587.5) * 86400.0
    FROM episode_turns WHERE turn_id=NEW.turn_id;
END;
CREATE TRIGGER IF NOT EXISTS semantic_messages_update
AFTER UPDATE OF turn_id, role, content, created_at, delivery_state
ON messages BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    SELECT 'episode', episode_id,
           (julianday('now') - 2440587.5) * 86400.0
    FROM episode_turns WHERE turn_id IN (OLD.turn_id, NEW.turn_id);
END;
CREATE TRIGGER IF NOT EXISTS semantic_messages_delete
AFTER DELETE ON messages BEGIN
    INSERT OR REPLACE INTO semantic_dirty_sources(source_type, source_id, changed_at)
    SELECT 'episode', episode_id,
           (julianday('now') - 2440587.5) * 86400.0
    FROM episode_turns WHERE turn_id=OLD.turn_id;
END;
CREATE TABLE IF NOT EXISTS reconciliations (
    turn_id TEXT PRIMARY KEY,
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved', 'resumed')),
    reason TEXT NOT NULL,
    resolution TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS turn_progress (
    turn_id TEXT NOT NULL,
    tool_call_id TEXT NOT NULL,
    part_index INTEGER NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (turn_id, tool_call_id, part_index)
);
CREATE TABLE IF NOT EXISTS turn_journal (
    turn_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    created_at REAL NOT NULL,
    item_type TEXT NOT NULL,
    visibility TEXT NOT NULL CHECK (visibility IN ('owner', 'internal')),
    trust TEXT NOT NULL CHECK (
        trust IN ('owner', 'runtime', 'context_data', 'untrusted_tool_data')
    ),
    payload_json TEXT NOT NULL,
    PRIMARY KEY (turn_id, sequence),
    FOREIGN KEY (turn_id) REFERENCES turns(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS turn_journal_recent
    ON turn_journal(turn_id, created_at, sequence);
CREATE TABLE IF NOT EXISTS webhook_runs (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    idempotency_key TEXT,
    plan_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('queued', 'running', 'waiting_delivery',
                  'succeeded', 'failed', 'ambiguous')
    ),
    current_step INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(workflow_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS webhook_runs_ready
    ON webhook_runs(state, created_at);
CREATE TABLE IF NOT EXISTS "webhook_steps" (
    run_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    step_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('message', 'exec', 'video')),
    state TEXT NOT NULL CHECK (
        state IN ('queued', 'running', 'waiting_delivery',
                  'succeeded', 'failed', 'ambiguous')
    ),
    result_json TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    started_at REAL,
    completed_at REAL,
    PRIMARY KEY (run_id, step_index),
    FOREIGN KEY (run_id) REFERENCES webhook_runs(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    turn_id TEXT NOT NULL DEFAULT '',
    stage TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    uncached_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_reported INTEGER NOT NULL DEFAULT 0 CHECK (cache_reported IN (0, 1)),
    pricing TEXT
);
CREATE INDEX IF NOT EXISTS llm_usage_created ON llm_usage(created_at);

CREATE TABLE IF NOT EXISTS memory_operation_batches (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE REFERENCES turns(id),
    state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','running','completed','failed')),
    operations_json TEXT NOT NULL,
    context_json TEXT NOT NULL,
    conversation_json TEXT NOT NULL,
    events_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    result_json TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS memory_operation_pending ON memory_operation_batches(state,retry_at,created_at);

-- Independent short-lived state. No runtime producer/consumer is wired yet.
CREATE TABLE IF NOT EXISTS current_state_revision (
    id INTEGER PRIMARY KEY CHECK(id=1),
    revision INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO current_state_revision(id) VALUES(1);
CREATE TABLE IF NOT EXISTS current_state_slots (
    id TEXT PRIMARY KEY,
    subject TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL CHECK(expires_at>created_at),
    source_turn_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'inferred',
    observed_at REAL NOT NULL DEFAULT 0,
    evidence_turn_id TEXT NOT NULL DEFAULT '',
    source_quote TEXT NOT NULL DEFAULT '',
    source_role TEXT NOT NULL DEFAULT '',
    uncertainty TEXT NOT NULL DEFAULT 'Legacy state: source not verified.',
    UNIQUE(subject,key)
);
CREATE INDEX IF NOT EXISTS current_state_expiry ON current_state_slots(expires_at);
CREATE TABLE IF NOT EXISTS current_state_changes (
    revision INTEGER PRIMARY KEY,
    operation_id TEXT NOT NULL UNIQUE,
    request_json TEXT NOT NULL,
    source_turn_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    added_json TEXT NOT NULL,
    removed_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS current_state_change_source ON current_state_changes(source_turn_id);

CREATE TABLE IF NOT EXISTS current_state_tasks (
    source_turn_id TEXT PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE,
    source_stage TEXT NOT NULL CHECK(source_stage IN ('owner','goal','heartbeat','webhook','reply_followup')),
    state TEXT NOT NULL CHECK(state IN ('staged','pending','running','completed')),
    payload_json TEXT,
    created_at REAL NOT NULL,
    committed_at REAL,
    retry_at REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    maintenance_turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL,
    error TEXT
);
CREATE INDEX IF NOT EXISTS current_state_task_pending ON current_state_tasks(state,committed_at);
CREATE TRIGGER IF NOT EXISTS current_state_source_completed
AFTER UPDATE OF state ON turns WHEN NEW.state='completed' AND OLD.state<>'completed'
BEGIN
    UPDATE current_state_tasks SET state='pending',committed_at=NEW.updated_at
    WHERE source_turn_id=NEW.id AND state='staged';
END;
CREATE TRIGGER IF NOT EXISTS current_state_source_cancelled
AFTER UPDATE OF state ON turns WHEN NEW.state='cancelled'
BEGIN
    DELETE FROM current_state_tasks WHERE source_turn_id=NEW.id;
END;

-- Original visual input is deduplicated; summaries are internal observations.
CREATE TABLE IF NOT EXISTS visual_images (
    id TEXT PRIMARY KEY,
    media_type TEXT NOT NULL,
    data BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS visual_image_summaries (
    image_id TEXT PRIMARY KEY REFERENCES visual_images(id),
    summary TEXT NOT NULL
);

-- Per HTTP attempt, including errors/cancellation and responses without usage.
CREATE TABLE IF NOT EXISTS llm_request_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at REAL NOT NULL,
    route TEXT NOT NULL,
    stage TEXT NOT NULL,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_read_tokens INTEGER,
    uncached_tokens INTEGER,
    duration_ms REAL NOT NULL,
    first_response_ms REAL,
    cache_alert INTEGER NOT NULL DEFAULT 0,
    data_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS llm_request_metrics_time ON llm_request_metrics(created_at);
CREATE INDEX IF NOT EXISTS llm_request_metrics_route ON llm_request_metrics(route, id);

CREATE TABLE IF NOT EXISTS transcript_memory_state (
    id INTEGER PRIMARY KEY CHECK (id=1),
    data_json TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_request_metrics_turn_call
ON llm_request_metrics(json_extract(data_json, '$.turn_id'), json_extract(data_json, '$.call_id'));

CREATE TABLE IF NOT EXISTS replyer_history_windows (
    channel TEXT PRIMARY KEY,
    rows_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reflection_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    triggers_json TEXT NOT NULL DEFAULT '[]',
    events_json TEXT NOT NULL DEFAULT '[]',
    conflicts_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','deleted','admitted')),
    edited INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    memory_id INTEGER,
    memory_operation_id TEXT,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS transcript_context_activity (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    last_used_at REAL NOT NULL, turn_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_access (
    memory_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('recalled','searched','browsed','read','always')),
    turn_id TEXT NOT NULL,
    workflow TEXT NOT NULL,
    event_key TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY(turn_id, event_key, memory_id, kind)
);
CREATE INDEX IF NOT EXISTS memory_access_created ON memory_access(created_at);
CREATE INDEX IF NOT EXISTS memory_access_memory ON memory_access(memory_id);

CREATE TABLE IF NOT EXISTS memory_access_totals (
    memory_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    count INTEGER NOT NULL,
    last_at REAL NOT NULL,
    PRIMARY KEY(memory_id, kind)
);

CREATE TABLE IF NOT EXISTS memory_access_prefixes (
    generation TEXT PRIMARY KEY
);


CREATE TABLE IF NOT EXISTS memory_usage_observation (
    id INTEGER PRIMARY KEY CHECK(id=1), started_at REAL NOT NULL
);
INSERT OR IGNORE INTO memory_usage_observation(id,started_at) VALUES(1,unixepoch());
CREATE TABLE IF NOT EXISTS memory_reply_usage (
    memory_id INTEGER NOT NULL, turn_id TEXT NOT NULL, event_key TEXT NOT NULL,
    created_at REAL NOT NULL, PRIMARY KEY(turn_id,event_key,memory_id)
);
CREATE INDEX IF NOT EXISTS memory_reply_usage_memory ON memory_reply_usage(memory_id,created_at);
CREATE TABLE IF NOT EXISTS memory_activation_suggestions (
    id INTEGER PRIMARY KEY, memory_id INTEGER NOT NULL, target TEXT NOT NULL CHECK(target IN ('always','recall')),
    reason TEXT NOT NULL, snapshot_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected','stale')),
    created_at REAL NOT NULL, UNIQUE(memory_id,target)
);
CREATE TABLE IF NOT EXISTS episode_memory_maintenance (
    episode_id TEXT PRIMARY KEY REFERENCES conversation_episodes(id) ON DELETE CASCADE,
    maintained_through_ordinal INTEGER NOT NULL DEFAULT 0 CHECK (maintained_through_ordinal >= 0),
    pending_through_ordinal INTEGER NOT NULL DEFAULT 0 CHECK (pending_through_ordinal >= 0),
    enqueued_at REAL,
    claimed_at REAL,
    batch_id TEXT,
    retry_at REAL,
    failure_count INTEGER NOT NULL DEFAULT 0,
    abandoned_at REAL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS episode_memory_maintenance_queue
    ON episode_memory_maintenance(enqueued_at)
    WHERE pending_through_ordinal > maintained_through_ordinal
      AND claimed_at IS NULL
      AND abandoned_at IS NULL;
CREATE TABLE IF NOT EXISTS memory_skip_reinforcements (
    memory_id INTEGER NOT NULL,
    episode_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (memory_id, episode_id)
);
CREATE INDEX IF NOT EXISTS memory_skip_reinforcements_memory
    ON memory_skip_reinforcements(memory_id, created_at);
CREATE INDEX IF NOT EXISTS memory_skip_reinforcements_episode
    ON memory_skip_reinforcements(episode_id);
-- Runs after a completed weekly reflection; findings never modify memories directly.
CREATE TABLE IF NOT EXISTS memory_verification_runs (
    period_end TEXT PRIMARY KEY,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'completed')),
    claimed_at REAL,
    retry_at REAL,
    input_json TEXT,
    result_json TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    completed_at REAL
);
CREATE TABLE IF NOT EXISTS memory_verifications (
    id INTEGER PRIMARY KEY,
    period_end TEXT NOT NULL,
    memory_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    key TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    verdict TEXT NOT NULL CHECK (verdict IN (
        'still_valid', 'possibly_outdated', 'conflicts_with', 'insufficient_evidence'
    )),
    conflicts_with INTEGER,
    reason TEXT NOT NULL,
    citations_json TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('recorded', 'pending', 'kept')),
    created_at REAL NOT NULL,
    reviewed_at REAL,
    UNIQUE(period_end, memory_id)
);
CREATE INDEX IF NOT EXISTS memory_verifications_identity
    ON memory_verifications(kind, key, scope_key, created_at);
