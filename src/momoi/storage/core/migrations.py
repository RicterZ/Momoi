from __future__ import annotations

import sqlite3
import re
import json
import time
from collections.abc import Callable
from contextlib import contextmanager
from ...memory.storage.transactions import transaction
from .memory_scope_migration import add_memory_scope

from ..episode.episode_claims import render_verified_claims


from ..agenda.subagents import SUBAGENT_SCHEMA
from ..conversation.replyer import REPLYER_HISTORY_SCHEMA

# Retired Plan storage; kept so older databases migrate in order.
PLAN_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_plans (
 id TEXT PRIMARY KEY, source_turn_id TEXT NOT NULL, channel TEXT NOT NULL,
 title TEXT NOT NULL, request TEXT NOT NULL, status TEXT NOT NULL,
 steps_json TEXT NOT NULL, step_index INTEGER NOT NULL DEFAULT 0,
 created_at REAL NOT NULL, updated_at REAL NOT NULL, version INTEGER NOT NULL DEFAULT 1,
 UNIQUE(source_turn_id, title)
);
"""


def _add_channel_event_workflow(database):
    _add_turn_workflow(database, "channel_event")


def _add_task_plans(database):
    database.execute(PLAN_SCHEMA)


def _add_plan_version(database):
    if "version" not in _columns(database, "task_plans"):
        database.execute("ALTER TABLE task_plans ADD COLUMN version INTEGER NOT NULL DEFAULT 1")


def _enable_episode_relations(database: sqlite3.Connection) -> None:
    _add_turn_workflow(database, "episode_relation")
    database.execute(
        "INSERT OR IGNORE INTO episode_relation_settings(id, enabled_at) VALUES (1, ?)",
        (time.time(),),
    )


def _remove_episode_salience(database: sqlite3.Connection) -> None:
    database.execute("DROP INDEX IF EXISTS conversation_episodes_candidates")
    if "salience" in _columns(database, "conversation_episodes"):
        database.execute("ALTER TABLE conversation_episodes DROP COLUMN salience")
    database.execute(
        "CREATE INDEX conversation_episodes_candidates "
        "ON conversation_episodes(status, updated_at DESC)"
    )


def _add_episode_relation_reviews(database: sqlite3.Connection) -> None:
    database.execute(
        """CREATE TABLE IF NOT EXISTS episode_relation_reviews (
            source_episode_id TEXT NOT NULL REFERENCES conversation_episodes(id) ON DELETE CASCADE,
            target_episode_id TEXT NOT NULL REFERENCES conversation_episodes(id) ON DELETE CASCADE,
            decision TEXT NOT NULL CHECK (decision='unrelated'),
            source_summary_ordinal INTEGER NOT NULL,
            target_summary_ordinal INTEGER NOT NULL,
            reviewed_at REAL NOT NULL,
            PRIMARY KEY (source_episode_id, target_episode_id),
            CHECK (source_episode_id <> target_episode_id)
        )"""
    )
    database.execute(
        "CREATE INDEX IF NOT EXISTS episode_relation_reviews_target "
        "ON episode_relation_reviews(target_episode_id)"
    )


def _add_turn_parent(database):
    if "parent_turn_id" not in _columns(database, "turns"):
        database.execute("ALTER TABLE turns ADD COLUMN parent_turn_id TEXT REFERENCES turns(id) ON DELETE SET NULL")
    database.execute("CREATE INDEX IF NOT EXISTS turns_parent ON turns(parent_turn_id)")


def _add_plan_context(database):
    if "context_json" not in _columns(database, "task_plans"):
        database.execute("ALTER TABLE task_plans ADD COLUMN context_json TEXT")


def _add_episode_relation_review_generation(database):
    if "review_generation" not in _columns(database, "episode_relation_jobs"):
        database.execute(
            "ALTER TABLE episode_relation_jobs ADD COLUMN review_generation INTEGER NOT NULL DEFAULT 0"
        )


Migration = Callable[[sqlite3.Connection], None]


@contextmanager
def migration_transaction(database):
    """Rebuild tables without cascades; validate before committing schema/version."""
    if database.in_transaction:
        with transaction(database):
            yield
        return
    foreign_keys = int(database.execute("PRAGMA foreign_keys").fetchone()[0])
    database.execute("PRAGMA foreign_keys=OFF")
    try:
        with transaction(database):
            yield
            if database.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("foreign key violation after migration")
    finally:
        database.execute(f"PRAGMA foreign_keys={foreign_keys}")



def _columns(database: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in database.execute(f"PRAGMA table_info({table})").fetchall()
    }


def _add_runtime_archive_metadata(database: sqlite3.Connection) -> None:
    columns = _columns(database, "conversation_episodes")
    if "archive_kind" not in columns:
        database.execute(
            "ALTER TABLE conversation_episodes ADD COLUMN archive_kind TEXT"
        )
    if "archive_day" not in columns:
        database.execute(
            "ALTER TABLE conversation_episodes ADD COLUMN archive_day TEXT"
        )


def _add_turn_workflow_kind(database: sqlite3.Connection) -> None:
    if "workflow_kind" not in _columns(database, "turns"):
        database.execute(
            """ALTER TABLE turns ADD COLUMN workflow_kind TEXT CHECK (
                workflow_kind IN (
                    'owner', 'webhook', 'goal', 'heartbeat', 'reply_followup',
                    'reflection', 'memory_maintenance', 'episode_consolidate',
                    'episode_anneal'
                )
            )"""
        )


def _add_turn_workflow(database: sqlite3.Connection, workflow: str) -> None:
    sql = str(
        database.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='turns'"
        ).fetchone()[0]
    )
    if f"'{workflow}'" in sql:
        return
    objects = [
        row[0]
        for row in database.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='turns' AND type IN ('index','trigger') AND sql IS NOT NULL"
        )
    ]
    replacement = re.sub(
        r'CREATE TABLE ["`\[]?turns["`\]]?', "CREATE TABLE turns_new", sql, count=1
    )
    replacement = replacement.replace(
        "'memory_maintenance'", f"'memory_maintenance', '{workflow}'"
    )
    with migration_transaction(database):
        database.execute(replacement)
        columns = ",".join(
            '"' + str(row[1]) + '"'
            for row in database.execute("PRAGMA table_info(turns)")
        )
        database.execute(
            f"INSERT INTO turns_new ({columns}) SELECT {columns} FROM turns"
        )
        database.execute("DROP TABLE turns")
        database.execute("ALTER TABLE turns_new RENAME TO turns")
        for statement in objects:
            database.execute(statement)
        if database.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("foreign key violation after turns migration")



def _add_memory_operation_workflow(database: sqlite3.Connection) -> None:
    _add_turn_workflow(database, "memory_operation")


def _add_plan_step_workflow(database: sqlite3.Connection) -> None:
    _add_turn_workflow(database, "plan_step")


def _add_current_state_workflow(database: sqlite3.Connection) -> None:
    _add_turn_workflow(database, "current_state_maintenance")


def _remove_goal_review_header(database: sqlite3.Connection) -> None:
    header = "[AUTONOMOUS GOAL REVIEW RECORD; not sent to the owner]\n"
    database.execute(
        """UPDATE messages SET content=substr(content, ?)
           WHERE role='assistant' AND delivery_state='internal'
             AND json_extract(source_event_ids_json, '$[0]')='goal-record:' || turn_id
             AND substr(content, 1, ?)=?""",
        (len(header) + 1, len(header), header),
    )


def _remove_heartbeat_record_header(database: sqlite3.Connection) -> None:
    header = "[AUTONOMOUS HEARTBEAT RECORD; not sent to the owner]\n"
    # Preserve the workflow identity of older records before removing the text
    # previously used to identify them.
    database.execute(
        """UPDATE turns SET workflow_kind='heartbeat'
           WHERE workflow_kind IS NULL AND EXISTS (
               SELECT 1 FROM messages m WHERE m.turn_id=turns.id
                 AND m.role='assistant' AND m.delivery_state='internal'
                 AND json_extract(m.source_event_ids_json, '$[0]')='heartbeat-record:' || m.turn_id
           )"""
    )
    database.execute(
        """UPDATE messages SET content=substr(content, ?)
           WHERE role='assistant' AND delivery_state='internal'
             AND json_extract(source_event_ids_json, '$[0]')='heartbeat-record:' || turn_id
             AND substr(content, 1, ?)=?""",
        (len(header) + 1, len(header), header),
    )


def _remove_obsolete_reply_context(database: sqlite3.Connection) -> None:
    obsolete = {
        "cooled_reply_expectation", "cooled_reply_source_turn_id",
        "cooled_reply_since", "cooled_reply_due_at", "cooled_reply_delay_minutes",
        "cooled_reply_waiting_since", "cooled_reply_review_at",
        "cooled_reply_checks", "cooled_reply_reason", "pending_reply_checks",
    }
    for column in sorted(_columns(database, "self_state") & obsolete):
        database.execute(f'ALTER TABLE self_state DROP COLUMN "{column}"')


def _neutral_episode_speaker_metadata(database: sqlite3.Connection) -> None:
    database.execute(
        """UPDATE conversation_episodes
           SET emotional_context_json=json_remove(
               json_set(emotional_context_json, '$.assistant',
                   json_extract(emotional_context_json, '$.momoi')), '$.momoi')
           WHERE json_valid(emotional_context_json)
             AND json_type(emotional_context_json, '$.momoi') IS NOT NULL
             AND json_type(emotional_context_json, '$.assistant') IS NULL"""
    )
    if "working_summary_claims_json" not in _columns(database, "conversation_episodes"):
        return
    # Rebuild generated framing from structured evidence, never replace text
    # inside titles, narratives, or source quotations.
    rows = database.execute(
        "SELECT id, working_summary_claims_json FROM conversation_episodes"
    ).fetchall()
    required = {"role", "delivery_state", "turn_id", "ordinal", "quote"}
    for episode_id, raw in rows:
        try:
            claims = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if not isinstance(claims, list) or not claims or not all(
            isinstance(claim, dict) and required <= claim.keys() for claim in claims
        ):
            continue
        database.execute(
            "UPDATE conversation_episodes SET working_summary=? WHERE id=?",
            (render_verified_claims(claims), episode_id),
        )


def _add_episode_recall_cues(database: sqlite3.Connection) -> None:
    if "recall_cues_json" not in _columns(database, "conversation_episodes"):
        database.execute(
            "ALTER TABLE conversation_episodes ADD COLUMN "
            "recall_cues_json TEXT NOT NULL DEFAULT '[]'"
        )
    # schema.sql recreates semantic_episodes_update on every open, including
    # its cue column dependency, before these additive migrations run.


def _add_episode_cue_vectors(database: sqlite3.Connection) -> None:
    # SQLite CHECK constraints require a table rebuild. Preserve vectors and
    # queue state, and recreate the original indexes on the replacement table.
    sql = database.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='semantic_documents'").fetchone()[0]
    if "'episode_cue'" in sql:
        return
    indexes = [row[0] for row in database.execute("SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='semantic_documents' AND sql IS NOT NULL")]
    replacement = sql.replace('semantic_documents', 'semantic_documents_with_cues', 1).replace("'episode_turn'", "'episode_turn', 'episode_cue'")
    database.execute(replacement)
    database.execute("INSERT INTO semantic_documents_with_cues SELECT * FROM semantic_documents")
    database.execute("DROP TABLE semantic_documents")
    database.execute("ALTER TABLE semantic_documents_with_cues RENAME TO semantic_documents")
    for index in indexes:
        database.execute(index)


def _restore_last_heartbeat_activity(database: sqlite3.Connection) -> None:
    # Owner end_turn used to overwrite these columns. Recover only the exact
    # heartbeat represented by the timestamp, never a deleted or older event.
    state = database.execute("SELECT last_heartbeat_at,activity_since FROM self_state WHERE id=1").fetchone()
    if state is None:
        return
    record = database.execute(
        """SELECT content,created_at FROM messages WHERE created_at=?
           AND delivery_state='internal'
           AND json_extract(source_event_ids_json,'$[0]')='heartbeat-record:' || turn_id
           ORDER BY id DESC LIMIT 1""", (state[0],),
    ).fetchone()
    activity = result = ""
    at = float(state[0] if state[0] is not None else state[1])
    if record and str(record[0]).startswith("Activity: "):
        body = str(record[0])[len("Activity: "):]
        if "\nResult: " in body:
            activity, result = body.split("\nResult: ", 1)
            if result == "(no concrete result recorded)":
                result = ""
    database.execute(
        "UPDATE self_state SET activity=?,activity_result=?,activity_since=? WHERE id=1",
        (activity, result, at),
    )


def _normalize_owner_message_received_at(database: sqlite3.Connection) -> None:
    """Restore owner text from its source events and use their reception time."""

    rows = database.execute(
        "SELECT id, source_event_ids_json FROM messages WHERE role='user'"
    ).fetchall()
    for message_id, source_json in rows:
        try:
            source_ids = json.loads(source_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(source_ids, list) or not source_ids or not all(
            isinstance(source_id, str) for source_id in source_ids
        ):
            continue
        placeholders = ",".join("?" for _ in source_ids)
        events = database.execute(
            f"SELECT id, content, received_at FROM events WHERE id IN ({placeholders})",
            tuple(source_ids),
        ).fetchall()
        by_id = {str(event[0]): event for event in events}
        if any(source_id not in by_id for source_id in source_ids):
            continue
        content = "\n".join(str(by_id[source_id][1]) for source_id in source_ids)
        received_at = min(float(by_id[source_id][2]) for source_id in source_ids)
        database.execute(
            "UPDATE messages SET content=?, created_at=? WHERE id=?",
            (content, received_at, message_id),
        )


def _drop_goal_authority(database: sqlite3.Connection) -> None:
    """Goals no longer split owner/agent authority; every Goal Turn runs trusted."""

    if "authority" not in _columns(database, "goals"):
        return
    objects = [
        row[0]
        for row in database.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='goals' "
            "AND type IN ('index','trigger') AND sql IS NOT NULL"
        )
    ]
    with migration_transaction(database):
        database.execute(
            """CREATE TABLE goals_new (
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
            )"""
        )
        columns = ",".join(
            '"' + str(row[1]) + '"'
            for row in database.execute("PRAGMA table_info(goals)")
            if str(row[1]) != "authority"
        )
        database.execute(
            f"INSERT INTO goals_new ({columns}) SELECT {columns} FROM goals"
        )
        database.execute("DROP TABLE goals")
        database.execute("ALTER TABLE goals_new RENAME TO goals")
        for statement in objects:
            database.execute(statement)
        if database.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("foreign key violation after goals migration")



def _add_memory_operation_failed_state(database: sqlite3.Connection) -> None:
    """Deterministically failing batches must stop retrying: add a failed state."""

    sql = str(
        database.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' "
            "AND name='memory_operation_batches'"
        ).fetchone()[0]
    )
    if "'failed'" in sql:
        return
    objects = [
        row[0]
        for row in database.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name='memory_operation_batches' "
            "AND type IN ('index','trigger') AND sql IS NOT NULL"
        )
    ]
    with migration_transaction(database):
        database.execute(
            """CREATE TABLE memory_operation_batches_new (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                id TEXT NOT NULL UNIQUE REFERENCES turns(id),
                state TEXT NOT NULL DEFAULT 'pending'
                    CHECK(state IN ('pending','running','completed','failed')),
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
            )"""
        )
        columns = ",".join(
            '"' + str(row[1]) + '"'
            for row in database.execute(
                "PRAGMA table_info(memory_operation_batches)"
            )
        )
        database.execute(
            f"INSERT INTO memory_operation_batches_new ({columns}) "
            f"SELECT {columns} FROM memory_operation_batches"
        )
        database.execute("DROP TABLE memory_operation_batches")
        database.execute(
            "ALTER TABLE memory_operation_batches_new "
            "RENAME TO memory_operation_batches"
        )
        for statement in objects:
            database.execute(statement)
        database.execute(
            "UPDATE sqlite_sequence SET seq=("
            "SELECT COALESCE(MAX(sequence), 0) FROM memory_operation_batches"
            ") WHERE name='memory_operation_batches'"
        )
        if database.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError(
                "foreign key violation after memory_operation_batches migration"
            )



def _add_memory_operation_failures(database: sqlite3.Connection) -> None:
    """Separate "how often claimed" from "how often it actually failed".

    `attempts` counts every claim, and an interrupted claim (process restart,
    cancellation) is not a failure. Gating the retry bound on it let repeated
    interruptions consume the failure budget, so a batch could be killed by its
    first genuine error, and an interrupted batch was re-claimed without bound.
    `failures` counts only releases that reported a real error.
    """
    if "failures" not in _columns(database, "memory_operation_batches"):
        database.execute(
            "ALTER TABLE memory_operation_batches "
            "ADD COLUMN failures INTEGER NOT NULL DEFAULT 0"
        )


def _unify_memory_kinds(database: sqlite3.Connection) -> None:
    """Put both memory planes on one kind vocabulary.

    Renames merge into the surviving kind. Kinds the vocabulary drops are
    tombstoned rather than deleted, matching the episodic retirement: the rows
    stay as history and are invisible everywhere. `shared` and
    `shared_experience` go because episodes narrate one-off events.
    """

    database.execute(
        """CREATE TABLE IF NOT EXISTS reflection_memory_tombstones (
            kind TEXT NOT NULL,
            key TEXT NOT NULL,
            evidence_quote TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (kind, key)
        )"""
    )
    now = time.time()
    for old, new in (
        ("routine", "profile"),
        ("owner_profile", "profile"),
        ("owner_preference", "preference"),
        ("tool_skill", "practice"),
    ):
        # A legacy alias may collide with an already-existing row under the
        # canonical kind. Preserve the legacy row as hidden history instead of
        # letting the UNIQUE(kind, key) constraint abort the whole migration.
        for row in database.execute(
            """SELECT kind, key, source_event_id, evidence_quote FROM memories
               WHERE kind=? AND EXISTS (
                   SELECT 1 FROM memories AS target
                   WHERE target.kind=? AND target.key=memories.key
               )""",
            (old, new),
        ).fetchall():
            database.execute(
                """INSERT INTO memory_tombstones
                   (kind, key, source_event_id, evidence_quote, created_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(kind, key) DO UPDATE SET
                     source_event_id=excluded.source_event_id,
                     evidence_quote=excluded.evidence_quote,
                     created_at=excluded.created_at""",
                (row["kind"], row["key"], row["source_event_id"],
                 row["evidence_quote"], now),
            )
        for row in database.execute(
            """SELECT kind, key, evidence FROM reflection_memories
               WHERE kind=? AND EXISTS (
                   SELECT 1 FROM reflection_memories AS target
                   WHERE target.kind=? AND target.key=reflection_memories.key
               )""",
            (old, new),
        ).fetchall():
            database.execute(
                """INSERT INTO reflection_memory_tombstones
                   (kind, key, evidence_quote, created_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(kind, key) DO UPDATE SET
                     evidence_quote=excluded.evidence_quote,
                     created_at=excluded.created_at""",
                (row["kind"], row["key"], str(row["evidence"])[:500], now),
            )
        database.execute(
            """UPDATE memories SET kind=? WHERE kind=?
               AND NOT EXISTS (
                   SELECT 1 FROM memories AS target
                   WHERE target.kind=? AND target.key=memories.key
               )""",
            (new, old, new),
        )
        database.execute(
            """UPDATE reflection_memories SET kind=? WHERE kind=?
               AND NOT EXISTS (
                   SELECT 1 FROM reflection_memories AS target
                   WHERE target.kind=? AND target.key=reflection_memories.key
               )""",
            (new, old, new),
        )

    # `shared` facts are episode material now: retire the confirmed ones the way
    # the episodic retirement did, and tombstone the reflection ones.
    for kind, key, source_event_id, evidence_quote in database.execute(
        """SELECT kind, key, source_event_id, evidence_quote FROM memories
           WHERE superseded_by IS NULL AND kind='shared'"""
    ).fetchall():
        database.execute(
            """INSERT INTO memory_tombstones
               (kind, key, source_event_id, evidence_quote, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(kind, key) DO UPDATE SET
                 source_event_id=excluded.source_event_id,
                 evidence_quote=excluded.evidence_quote,
                 created_at=excluded.created_at""",
            (kind, key, source_event_id, evidence_quote, now),
        )
    for kind, key, evidence in database.execute(
        """SELECT kind, key, evidence FROM reflection_memories
           WHERE kind='shared_experience'"""
    ).fetchall():
        database.execute(
            """INSERT INTO reflection_memory_tombstones
               (kind, key, evidence_quote, created_at) VALUES (?, ?, ?, ?)
               ON CONFLICT(kind, key) DO UPDATE SET
                 evidence_quote=excluded.evidence_quote,
                 created_at=excluded.created_at""",
            (kind, key, str(evidence)[:500], now),
        )


def _retire_episodic_and_recent_memories(database: sqlite3.Connection) -> None:
    """Retire the episodic kind and the recent activation.

    Episodes narrate one-off events and current state owns temporary state;
    memories keep only durable rules, preferences, relationships, procedures,
    and cross-event states. Tombstoned rows stay invisible everywhere and the
    semantic triggers reindex them out.
    """

    rows = database.execute(
        """SELECT kind, key, source_event_id, evidence_quote FROM memories
           WHERE superseded_by IS NULL AND (kind='episodic' OR activation='recent')"""
    ).fetchall()
    for kind, key, source_event_id, evidence_quote in rows:
        database.execute(
            """INSERT INTO memory_tombstones
               (kind, key, source_event_id, evidence_quote, created_at)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(kind, key) DO UPDATE SET
                 source_event_id=excluded.source_event_id,
                 evidence_quote=excluded.evidence_quote,
                 created_at=excluded.created_at""",
            (kind, key, source_event_id, evidence_quote, time.time()),
        )


def _add_current_state_evidence(database):
    columns = {row[1] for row in database.execute("PRAGMA table_info(current_state_slots)")}
    for name, declaration in (
        ("status", "TEXT NOT NULL DEFAULT 'inferred'"),
        ("observed_at", "REAL NOT NULL DEFAULT 0"),
        ("evidence_turn_id", "TEXT NOT NULL DEFAULT ''"),
        ("source_quote", "TEXT NOT NULL DEFAULT ''"),
        ("source_role", "TEXT NOT NULL DEFAULT ''"),
        ("uncertainty", "TEXT NOT NULL DEFAULT 'Legacy state: source not verified.'"),
    ):
        if name not in columns:
            database.execute(f"ALTER TABLE current_state_slots ADD COLUMN {name} {declaration}")


def _add_transcript_window_observed_total(database: sqlite3.Connection) -> None:
    if "observed_total_turns" not in _columns(database, "transcript_window_state"):
        database.execute(
            "ALTER TABLE transcript_window_state ADD COLUMN observed_total_turns INTEGER"
        )


def _add_plan_review(database: sqlite3.Connection) -> None:
    if "review_json" not in _columns(database, "task_plans"):
        database.execute("ALTER TABLE task_plans ADD COLUMN review_json TEXT")
    # Old ready plans have never been submitted for review. Do not silently run
    # them under the new approval lifecycle after an upgrade.
    database.execute("UPDATE task_plans SET status='draft' WHERE status='ready'")


def _add_scoped_memory_activation(database: sqlite3.Connection) -> None:
    sql = str(database.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='memories'"
    ).fetchone()[0])
    if "'scoped'" in sql:
        return
    objects = [row[0] for row in database.execute(
        "SELECT sql FROM sqlite_master WHERE tbl_name='memories' "
        "AND type='index' AND sql IS NOT NULL"
    )]
    # Triggers on other tables also read memories. SQLite validates their SQL
    # during RENAME, so remove them before the old table is dropped.
    triggers = [(str(row[0]), str(row[1])) for row in database.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
        "AND sql IS NOT NULL AND lower(sql) LIKE '%memories%'"
    )]
    for name, _ in triggers:
        database.execute(f'DROP TRIGGER "{name.replace(chr(34), chr(34) * 2)}"')
    replacement = re.sub(r'CREATE TABLE ["`\[]?memories["`\]]?',
                         'CREATE TABLE memories_new', sql, count=1)
    replacement = replacement.replace("'recent', 'recall'", "'recent', 'recall', 'scoped'")
    columns = ','.join(f'"{row[1]}"' for row in database.execute('PRAGMA table_info(memories)'))
    database.execute(replacement)
    database.execute(f'INSERT INTO memories_new ({columns}) SELECT {columns} FROM memories')
    database.execute('DROP TABLE memories')
    database.execute('ALTER TABLE memories_new RENAME TO memories')
    for statement in objects:
        database.execute(statement)
    for _, statement in triggers:
        database.execute(statement)


def _add_tool_discovery(database):
    database.execute("""CREATE TABLE IF NOT EXISTS transcript_enabled_tools (
        name TEXT PRIMARY KEY,
        position INTEGER NOT NULL
    )""")


def _add_replyer_history_windows(database: sqlite3.Connection) -> None:
    database.execute(REPLYER_HISTORY_SCHEMA)


def _add_weekly_reflection_workflow(database):
    _add_turn_workflow(database, "weekly_reflection")


def _add_memory_verification_workflow(database):
    _add_turn_workflow(database, "memory_verification")


def _add_subagent_report_workflow(database):
    _add_turn_workflow(database, "subagent_report")


def _replace_plans_with_subagents(database):
    _add_turn_workflow(database, "subagent")
    for statement in SUBAGENT_SCHEMA.split(";"):
        if statement.strip():
            database.execute(statement)
    if _columns(database, "task_plans"):
        database.execute(
            "UPDATE task_plans SET status='cancelled', updated_at=strftime('%s','now') "
            "WHERE status IN ('draft','awaiting_approval','paused','ready','running')"
        )


def _add_subagent_notifications(database):
    if "notified_at" not in _columns(database, "subagent_tasks"):
        database.execute("ALTER TABLE subagent_tasks ADD COLUMN notified_at REAL")
    database.execute("UPDATE subagent_tasks SET notified_at=COALESCE(finished_at, updated_at) "
                     "WHERE status NOT IN ('queued','running')")


def _add_subagent_artifacts(database):
    if "artifacts_json" not in _columns(database, "subagent_tasks"):
        database.execute("ALTER TABLE subagent_tasks ADD COLUMN artifacts_json TEXT NOT NULL DEFAULT '[]'")


def _add_subagent_mcp_servers(database):
    if "mcp_servers_json" not in _columns(database, "subagent_tasks"):
        database.execute("ALTER TABLE subagent_tasks ADD COLUMN mcp_servers_json TEXT")


def _add_memory_metadata(database):
    if "meta_json" not in _columns(database, "memories"):
        database.execute("ALTER TABLE memories ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'")


def _add_memory_commits(database):
    database.execute("""CREATE TABLE IF NOT EXISTS memory_commits (
    operation_id TEXT PRIMARY KEY,
    input_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    committed_at REAL NOT NULL
);""")


def _add_reflection_candidates(database):
    database.execute("""CREATE TABLE IF NOT EXISTS reflection_candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    key TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    content TEXT NOT NULL,
    events_json TEXT NOT NULL DEFAULT '[]',
    conflicts_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'active' CHECK(state IN ('active','deleted','admitted')),
    edited INTEGER NOT NULL DEFAULT 0,
    revision INTEGER NOT NULL DEFAULT 1,
    memory_id INTEGER,
    updated_at REAL NOT NULL
);""")


def _remove_reply_followup(database):
    from ..episode.episode_sql import runtime_archive_kind_sql

    waiting_turns = set()
    if "pending_reply_turn_id" in _columns(database, "self_state"):
        waiting_turns.update(row[0] for row in database.execute(
            "SELECT pending_reply_turn_id FROM self_state WHERE pending_reply_turn_id IS NOT NULL"
        ))
    if "reply_expectation" in _columns(database, "outbox"):
        waiting_turns.update(row[0] for row in database.execute(
            "SELECT DISTINCT turn_id FROM outbox WHERE reply_expectation<>''"
        ))
    for turn_id in waiting_turns:
        database.execute(
            f"""UPDATE conversation_episodes SET status='closing', closed_at=NULL
                WHERE status='open' AND open_loops_json='[]'
                  AND id IN (SELECT episode_id FROM episode_turns WHERE turn_id=?)
                  AND {runtime_archive_kind_sql('conversation_episodes')} IS NULL""",
            (turn_id,),
        )
    reason = "reply_followup_retired"
    database.execute(
        """UPDATE outbox SET state='superseded', last_error=?,
               possible_duplicate=CASE WHEN state IN ('sending','ambiguous')
                                       THEN 1 ELSE possible_duplicate END
           WHERE state IN ('pending','sending','ambiguous') AND (
               turn_id IN (SELECT id FROM turns WHERE workflow_kind='reply_followup')
               OR turn_id IN (SELECT turn_id FROM notifications
                              WHERE notification_key='heartbeat.reply_followup'))""",
        (reason,),
    )
    database.execute(
        """UPDATE messages SET delivery_state=CASE
               WHEN (SELECT possible_duplicate FROM outbox WHERE id=messages.outbox_id)=1
               THEN 'uncertain' ELSE 'failed' END
           WHERE outbox_id IN (SELECT id FROM outbox WHERE last_error=?)""", (reason,),
    )
    database.execute(
        """UPDATE notifications SET state='superseded', claimed_at=NULL,
               superseded_at=?, superseded_reason=?
           WHERE notification_key='heartbeat.reply_followup'
             AND state IN ('pending','queued') AND (
                 state='pending' OR turn_id IN (
                     SELECT turn_id FROM outbox WHERE last_error=?))""",
        (time.time(), reason, reason),
    )
    database.execute(
        """UPDATE turns SET state='cancelled', stage='cancelled', failure_reason=?
           WHERE workflow_kind='reply_followup' AND state='running'""", (reason,),
    )
    database.execute(
        """UPDATE self_state SET heartbeat_claimed_at=NULL, heartbeat_claim_kind=NULL
           WHERE heartbeat_claim_kind='reply'"""
    )
    for column in _columns(database, "self_state"):
        if column.startswith("pending_reply_"):
            database.execute(f"ALTER TABLE self_state DROP COLUMN {column}")
    for table in ("outbox", "notifications"):
        if "reply_expectation" in _columns(database, table):
            database.execute(f"ALTER TABLE {table} DROP COLUMN reply_expectation")


def _retire_memory_maintenance(database):
    database.execute(
        """UPDATE turns SET state='cancelled', stage='cancelled',
               failure_reason='memory_maintenance_retired', updated_at=?
           WHERE workflow_kind='memory_maintenance' AND state='running'""",
        (time.time(),),
    )


def _add_daily_reflection_triggers(database):
    if "triggers_json" not in _columns(database, "reflection_memories"):
        database.execute("ALTER TABLE reflection_memories ADD COLUMN triggers_json TEXT NOT NULL DEFAULT '[]'")


def _add_reflection_candidate_triggers(database):
    if "triggers_json" not in _columns(database, "reflection_candidates"):
        database.execute("ALTER TABLE reflection_candidates ADD COLUMN triggers_json TEXT NOT NULL DEFAULT '[]'")


def _add_trigger_injection_monitor(database):
    database.execute("""CREATE TABLE IF NOT EXISTS trigger_message_window (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
        memory_ids_json TEXT NOT NULL)""")
    database.execute("""CREATE TABLE IF NOT EXISTS trigger_warning_state (
        memory_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, warned INTEGER NOT NULL)""")


def _add_affinity(database):
    if "affinity" not in _columns(database, "self_state"):
        database.execute("ALTER TABLE self_state ADD COLUMN affinity INTEGER NOT NULL DEFAULT 20 CHECK(affinity BETWEEN 0 AND 100)")


def _add_transcript_context_activity(database):
    database.execute("""CREATE TABLE IF NOT EXISTS transcript_context_activity (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        last_used_at REAL NOT NULL, turn_id TEXT NOT NULL)""")


def _add_episode_triggers(database):
    columns = _columns(database, "conversation_episodes")
    if "triggers_json" not in columns:
        database.execute("ALTER TABLE conversation_episodes ADD COLUMN triggers_json TEXT NOT NULL DEFAULT '[]'")
    if "triggers_manual" not in columns:
        database.execute("ALTER TABLE conversation_episodes ADD COLUMN triggers_manual INTEGER NOT NULL DEFAULT 0")


def _add_usage_pricing(database):
    if "pricing" not in _columns(database, "llm_usage"):
        database.execute("ALTER TABLE llm_usage ADD COLUMN pricing TEXT")


def _add_webhook_video(database: sqlite3.Connection) -> None:
    sql = database.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='webhook_steps'"
    ).fetchone()[0]
    if "'video'" in sql:
        return
    database.execute(sql.replace("webhook_steps", "webhook_steps_video", 1).replace(
        "('message', 'exec')", "('message', 'exec', 'video')"
    ))
    database.execute("INSERT INTO webhook_steps_video SELECT * FROM webhook_steps")
    database.execute("DROP TABLE webhook_steps")
    database.execute("ALTER TABLE webhook_steps_video RENAME TO webhook_steps")


def _add_reflection_candidate_operation(database: sqlite3.Connection) -> None:
    if 'memory_operation_id' not in _columns(database, 'reflection_candidates'):
        database.execute('ALTER TABLE reflection_candidates ADD COLUMN memory_operation_id TEXT')


def _drop_tool_discovery(database: sqlite3.Connection) -> None:
    database.execute("DROP TABLE IF EXISTS transcript_enabled_tools")


def _add_worker_review(database: sqlite3.Connection) -> None:
    _add_turn_workflow(database, "worker_review")
    database.execute(
        """CREATE TABLE IF NOT EXISTS worker_reviews (
            task_id TEXT PRIMARY KEY,
            local_date TEXT NOT NULL,
            admitted INTEGER NOT NULL,
            reasons_json TEXT NOT NULL DEFAULT '[]',
            turn_id TEXT,
            reviewed_at REAL NOT NULL
        )"""
    )
    database.execute("CREATE INDEX IF NOT EXISTS idx_worker_reviews_date ON worker_reviews(local_date)")


def _drop_worker_experience_candidates(database: sqlite3.Connection) -> None:
    database.execute("DROP TABLE IF EXISTS worker_experience_candidates")


def _clear_runtime_archive_triggers(database: sqlite3.Connection) -> None:
    database.execute(
        """UPDATE conversation_episodes SET triggers_json='[]', triggers_manual=0
           WHERE archive_kind IS NOT NULL AND archive_kind<>''"""
    )


def _unify_episode_summaries(database: sqlite3.Connection) -> None:
    columns = _columns(database, "conversation_episodes")
    if "summary" in columns:
        database.execute(
            """UPDATE conversation_episodes
               SET narrative_summary=CASE WHEN trim(narrative_summary)=''
                                          THEN summary ELSE narrative_summary END
               WHERE trim(summary)<>''"""
        )
        database.execute("ALTER TABLE conversation_episodes DROP COLUMN summary")
    if "working_summary" in columns:
        database.execute("ALTER TABLE conversation_episodes DROP COLUMN working_summary")
    if "working_summary_claims_json" not in columns:
        return
    if "summary_evidence_json" not in columns:
        database.execute(
            "ALTER TABLE conversation_episodes ADD COLUMN "
            "summary_evidence_json TEXT NOT NULL DEFAULT '[]'"
        )
    episodes = database.execute(
        """SELECT id, working_summary_claims_json FROM conversation_episodes
           WHERE json_valid(working_summary_claims_json)
             AND json_array_length(working_summary_claims_json)>0"""
    ).fetchall()
    for episode_id, raw_claims in episodes:
        sources = dict(database.execute(
            """SELECT m.id, m.content FROM episode_turns et
               JOIN messages m ON m.turn_id=et.turn_id WHERE et.episode_id=?""",
            (episode_id,),
        ).fetchall())
        references = []
        for claim in json.loads(raw_claims):
            if not isinstance(claim, dict):
                continue
            message_id = claim.get("message_id")
            quote = claim.get("quote")
            if type(message_id) is not int or not isinstance(quote, str) or not quote:
                continue
            start = sources.get(message_id, "").find(quote)
            if start >= 0:
                references.append([message_id, start, start + len(quote)])
        database.execute(
            "UPDATE conversation_episodes SET summary_evidence_json=? WHERE id=?",
            (json.dumps(references), episode_id),
        )
    database.execute("ALTER TABLE conversation_episodes DROP COLUMN working_summary_claims_json")


def _add_episode_memory_maintenance(database: sqlite3.Connection) -> None:
    from ..memory.episode_maintenance import EPISODE_MEMORY_MAINTENANCE_SCHEMA

    _add_turn_workflow(database, "episode_memory_maintenance")
    for statement in EPISODE_MEMORY_MAINTENANCE_SCHEMA.split(";"):
        if statement.strip():
            database.execute(statement)


MIGRATIONS: tuple[Migration, ...] = (
    _add_runtime_archive_metadata,
    _add_turn_workflow_kind,
    _add_memory_operation_workflow,
    _remove_goal_review_header,
    _remove_heartbeat_record_header,
    _remove_obsolete_reply_context,
    _neutral_episode_speaker_metadata,
    _add_episode_recall_cues,
    _add_episode_cue_vectors,
    _restore_last_heartbeat_activity,
    _add_current_state_workflow,
    _normalize_owner_message_received_at,
    _drop_goal_authority,
    _add_memory_operation_failed_state,
    _retire_episodic_and_recent_memories,
    _add_memory_operation_failures,
    _unify_memory_kinds,
    _add_plan_step_workflow,
    _add_task_plans,
    _add_plan_context,
    _add_plan_version,
    _add_turn_parent,
    _add_current_state_evidence,
    _add_transcript_window_observed_total,
    _add_plan_review,
    _add_scoped_memory_activation,
    _enable_episode_relations,
    _remove_episode_salience,
    _add_episode_relation_reviews,
    _add_replyer_history_windows,
    _add_tool_discovery,
    _add_channel_event_workflow,
    _add_weekly_reflection_workflow,
    _add_memory_metadata,
    _add_memory_commits,
    add_memory_scope,
    _add_reflection_candidates,
    _remove_reply_followup,
    _retire_memory_maintenance,
    _add_reflection_candidate_triggers,
    _add_daily_reflection_triggers,
    _add_trigger_injection_monitor,
    _add_affinity,
    _add_transcript_context_activity,
    _add_episode_triggers,
    _add_usage_pricing,
    _add_webhook_video,
    _add_reflection_candidate_operation,
    _add_memory_verification_workflow,
    _replace_plans_with_subagents,
    _add_subagent_notifications,
    _add_subagent_report_workflow,
    _drop_tool_discovery,
    _add_worker_review,
    _drop_worker_experience_candidates,
    _clear_runtime_archive_triggers,
    _add_episode_relation_review_generation,
    _unify_episode_summaries,
    _add_subagent_artifacts,
    _add_episode_memory_maintenance,
    _add_subagent_mcp_servers,
)
SCHEMA_VERSION = len(MIGRATIONS)


def validate_schema_version(database: sqlite3.Connection) -> int:
    current = int(database.execute("PRAGMA user_version").fetchone()[0])
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema version {current} is newer than supported "
            f"version {SCHEMA_VERSION}"
        )
    return current


def apply_migrations(database: sqlite3.Connection) -> None:
    current = validate_schema_version(database)
    if database.in_transaction:
        raise RuntimeError("migrations require an idle connection")
    for version, migration in enumerate(MIGRATIONS, start=1):
        if version <= current:
            continue
        with migration_transaction(database):
            migration(database)
            database.execute(f"PRAGMA user_version={version}")
