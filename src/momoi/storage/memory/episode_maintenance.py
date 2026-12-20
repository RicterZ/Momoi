"""Episode-driven automatic memory maintenance queue and skip reinforcement store."""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Sequence

from ...memory.storage.records import LIVE_MEMORY_SQL
from ...memory.storage.transactions import transaction
from ...models import IncomingMessage, TurnDraft
from ...observability.events import log_event
from ..conversation.transcripts import mark_recalled_messages
from ..episode.episode_sql import runtime_archive_kind_sql

logger = logging.getLogger(__name__)

EPISODE_MEMORY_MAINTENANCE_BATCH_MAX = 3
EPISODE_MEMORY_MAINTENANCE_MAX_WAIT_SECONDS = 3600
EPISODE_MEMORY_MAINTENANCE_MAX_FAILURES = 3
EPISODE_MEMORY_MAINTENANCE_RETRY_BASE_SECONDS = 300
EPISODE_MEMORY_MAINTENANCE_MAX_SOURCE_CHARS = 24000

EPISODE_MEMORY_MAINTENANCE_SCHEMA = """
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
"""


class EpisodeMemoryMaintenanceStore:
    """Manage the episode-driven memory maintenance queue and skip-reinforcement counts."""

    def enqueue_episode_memory_maintenance(
        self,
        episode_id: str,
        through_ordinal: int,
        *,
        now: float | None = None,
    ) -> bool:
        """Enqueue an annealed episode slice for background memory maintenance.

        Caller may already own a transaction (e.g. finish_episode_annealing).
        """
        if through_ordinal <= 0:
            return False
        now = time.time() if now is None else now
        is_runtime_archive = self._db.execute(
            f"""SELECT 1 FROM conversation_episodes
                WHERE id=? AND {runtime_archive_kind_sql('conversation_episodes')} IS NULL""",
            (episode_id,),
        ).fetchone()
        if is_runtime_archive is None:
            return False
        existing = self._db.execute(
            """SELECT maintained_through_ordinal, pending_through_ordinal, enqueued_at
               FROM episode_memory_maintenance WHERE episode_id=?""",
            (episode_id,),
        ).fetchone()
        if existing is not None:
            maintained = int(existing["maintained_through_ordinal"])
            pending = int(existing["pending_through_ordinal"])
            if through_ordinal <= maintained:
                return False
            new_pending = max(pending, through_ordinal)
            enqueued_at = (
                float(existing["enqueued_at"])
                if pending > maintained and existing["enqueued_at"] is not None
                else now
            )
            self._db.execute(
                """UPDATE episode_memory_maintenance
                   SET pending_through_ordinal=?,
                       enqueued_at=?,
                       retry_at=NULL,
                       failure_count=0,
                       abandoned_at=NULL,
                       updated_at=?
                   WHERE episode_id=?""",
                (new_pending, enqueued_at, now, episode_id),
            )
            return True
        self._db.execute(
            """INSERT INTO episode_memory_maintenance
               (episode_id, maintained_through_ordinal, pending_through_ordinal,
                enqueued_at, updated_at)
               VALUES (?, 0, ?, ?, ?)""",
            (episode_id, through_ordinal, now, now),
        )
        return True

    def _is_recalled_owner_event(self, event: IncomingMessage, raw_kind: str) -> bool:
        if raw_kind.endswith(".recall"):
            return True
        if event.delivery_context.get("channel_notice"):
            return True
        if event.delivery_context.get("notice_type") == "message_recall":
            return True
        if event.message_id and event.channel and self.message_recalled(event.channel, event.message_id):
            return True
        return False

    def _episode_owner_events_in_range(
        self,
        episode_id: str,
        from_ordinal: int,
        through_ordinal: int,
    ) -> list[IncomingMessage]:
        """Authenticated, non-withdrawn owner events within (from_ordinal, through_ordinal]."""
        rows = self._db.execute(
            """SELECT m.source_event_ids_json
               FROM episode_turns AS et
               JOIN messages AS m ON m.turn_id=et.turn_id
               WHERE et.episode_id=? AND et.ordinal>? AND et.ordinal<=?
                 AND m.role='user'
               ORDER BY et.ordinal, m.id""",
            (episode_id, from_ordinal, through_ordinal),
        ).fetchall()
        event_ids: list[str] = []
        for (source_json,) in rows:
            try:
                ids = json.loads(str(source_json))
            except (TypeError, ValueError):
                continue
            if isinstance(ids, list):
                event_ids.extend(str(item) for item in ids)
        event_ids = list(dict.fromkeys(event_ids))
        if not event_ids:
            return []
        placeholders = ",".join("?" for _ in event_ids)
        event_rows = self._db.execute(
            f"SELECT * FROM events WHERE id IN ({placeholders}) ORDER BY received_at, rowid",
            tuple(event_ids),
        ).fetchall()
        events: list[IncomingMessage] = []
        for row in event_rows:
            event = self._incoming_message(row)
            if self._is_recalled_owner_event(event, str(row["kind"] or "")):
                continue
            if not event.text.strip():
                continue
            events.append(event)
        return events

    def _episode_dialogue_in_range(
        self,
        episode_id: str,
        from_ordinal: int,
        through_ordinal: int,
    ) -> list[dict[str, object]]:
        """Read-only dialogue context for (from_ordinal, through_ordinal], with recalls marked."""
        rows = self._db.execute(
            """SELECT et.ordinal, m.id, m.turn_id, m.role, m.content,
                      m.created_at, m.delivery_state, m.outbox_id, m.source_event_ids_json
               FROM episode_turns AS et
               JOIN messages AS m ON m.turn_id=et.turn_id
               WHERE et.episode_id=? AND et.ordinal>? AND et.ordinal<=?
                 AND (m.role='user' OR (m.role='assistant' AND m.delivery_state IN ('delivered', 'uncertain', 'internal')))
               ORDER BY et.ordinal, m.id""",
            (episode_id, from_ordinal, through_ordinal),
        ).fetchall()
        marked = mark_recalled_messages(self._db, [dict(row) for row in rows])
        result: list[dict[str, object]] = []
        for row in marked:
            if row["role"] == "user":
                try:
                    event_ids = json.loads(str(row.get("source_event_ids_json") or "[]"))
                except (TypeError, ValueError):
                    event_ids = []
                if isinstance(event_ids, list) and event_ids:
                    placeholders = ",".join("?" for _ in event_ids)
                    ev_rows = self._db.execute(
                        f"SELECT * FROM events WHERE id IN ({placeholders}) ORDER BY received_at, rowid",
                        tuple(str(eid) for eid in event_ids),
                    ).fetchall()
                    for ev_row in ev_rows:
                        ev = self._incoming_message(ev_row)
                        if self._is_recalled_owner_event(ev, str(ev_row["kind"] or "")):
                            result.append(
                                {
                                    "ordinal": int(row["ordinal"]),
                                    "role": "user",
                                    "event_id": None,
                                    "recalled": True,
                                    "time": self.context_timestamp(float(ev.received_at)),
                                    "content": "[此消息已被撤回]",
                                }
                            )
                        elif ev.text.strip():
                            result.append(
                                {
                                    "ordinal": int(row["ordinal"]),
                                    "role": "user",
                                    "event_id": ev.event_id,
                                    "recalled": False,
                                    "time": self.context_timestamp(float(ev.received_at)),
                                    "content": ev.text,
                                }
                            )
                    continue
            result.append(
                {
                    "ordinal": int(row["ordinal"]),
                    "role": str(row["role"]),
                    "event_id": None,
                    "recalled": bool(row.get("recalled")),
                    "time": self.context_timestamp(float(row["created_at"])),
                    "content": "[此消息已被撤回]" if row.get("recalled") else str(row["content"] or ""),
                }
            )
        return result

    def _eligible_episode_maintenance_rows(self, now: float) -> list[dict[str, object]]:
        rows = self._db.execute(
            f"""SELECT q.*, e.title, e.narrative_summary, e.status AS episode_status
                FROM episode_memory_maintenance AS q
                JOIN conversation_episodes AS e ON e.id=q.episode_id
                WHERE q.pending_through_ordinal > q.maintained_through_ordinal
                  AND q.claimed_at IS NULL
                  AND q.abandoned_at IS NULL
                  AND COALESCE(q.retry_at, 0) <= ?
                  AND {runtime_archive_kind_sql('e')} IS NULL
                ORDER BY COALESCE(q.enqueued_at, q.updated_at) ASC, q.episode_id ASC""",
            (now,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _fast_forward_empty_episode_maintenance(self, now: float) -> int:
        """Advance episodes with no authenticated owner messages without invoking the LLM."""
        rows = self._db.execute(
            f"""SELECT q.episode_id, q.maintained_through_ordinal, q.pending_through_ordinal,
                       {runtime_archive_kind_sql('e')} AS resolved_archive_kind
                FROM episode_memory_maintenance AS q
                JOIN conversation_episodes AS e ON e.id=q.episode_id
                WHERE q.pending_through_ordinal > q.maintained_through_ordinal
                  AND q.claimed_at IS NULL
                  AND q.abandoned_at IS NULL
                  AND COALESCE(q.retry_at, 0) <= ?""",
            (now,),
        ).fetchall()
        skipped = 0
        for row in rows:
            episode_id = str(row["episode_id"])
            from_ord = int(row["maintained_through_ordinal"])
            to_ord = int(row["pending_through_ordinal"])
            if row["resolved_archive_kind"] is not None or not self._episode_owner_events_in_range(
                episode_id, from_ord, to_ord
            ):
                self._db.execute(
                    """UPDATE episode_memory_maintenance
                       SET maintained_through_ordinal=pending_through_ordinal,
                           enqueued_at=NULL, retry_at=NULL, updated_at=?
                       WHERE episode_id=? AND claimed_at IS NULL""",
                    (now, episode_id),
                )
                skipped += 1
        return skipped

    def episode_memory_maintenance_batch_status(
        self,
        *,
        max_batch: int = EPISODE_MEMORY_MAINTENANCE_BATCH_MAX,
        max_wait_seconds: float = EPISODE_MEMORY_MAINTENANCE_MAX_WAIT_SECONDS,
        now: float | None = None,
    ) -> dict[str, object] | None:
        now = time.time() if now is None else now
        if self._db.execute(
            "SELECT 1 FROM episode_memory_maintenance WHERE claimed_at IS NOT NULL LIMIT 1"
        ).fetchone():
            return None
        eligible = self._eligible_episode_maintenance_rows(now)
        if not eligible:
            return None
        oldest = float(eligible[0]["enqueued_at"] or eligible[0]["updated_at"])
        ready = len(eligible) >= max_batch or (now - oldest) >= max_wait_seconds
        return {
            "count": len(eligible),
            "oldest_enqueued_at": oldest,
            "ready": ready,
            "next_due_at": now if ready else oldest + max_wait_seconds,
        }

    def next_episode_memory_maintenance_due_at(
        self,
        *,
        max_batch: int = EPISODE_MEMORY_MAINTENANCE_BATCH_MAX,
        max_wait_seconds: float = EPISODE_MEMORY_MAINTENANCE_MAX_WAIT_SECONDS,
        now: float | None = None,
    ) -> float | None:
        now = time.time() if now is None else now
        if self._db.execute(
            "SELECT 1 FROM episode_memory_maintenance WHERE claimed_at IS NOT NULL LIMIT 1"
        ).fetchone():
            return None
        candidates: list[float] = []
        status = self.episode_memory_maintenance_batch_status(
            max_batch=max_batch, max_wait_seconds=max_wait_seconds, now=now
        )
        if status is not None:
            candidates.append(float(status["next_due_at"]))
        retry_row = self._db.execute(
            """SELECT MIN(retry_at) AS due
               FROM episode_memory_maintenance
               WHERE pending_through_ordinal > maintained_through_ordinal
                 AND claimed_at IS NULL
                 AND abandoned_at IS NULL
                 AND retry_at IS NOT NULL
                 AND retry_at > ?""",
            (now,),
        ).fetchone()
        if retry_row and retry_row["due"] is not None:
            candidates.append(float(retry_row["due"]))
        return min(candidates) if candidates else None

    def claim_episode_memory_maintenance_batch(
        self,
        *,
        max_batch: int = EPISODE_MEMORY_MAINTENANCE_BATCH_MAX,
        max_wait_seconds: float = EPISODE_MEMORY_MAINTENANCE_MAX_WAIT_SECONDS,
        max_source_chars: int = EPISODE_MEMORY_MAINTENANCE_MAX_SOURCE_CHARS,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, object] | None:
        now = time.time() if now is None else now
        with self._db:
            if self._db.execute(
                "SELECT 1 FROM episode_memory_maintenance WHERE claimed_at IS NOT NULL LIMIT 1"
            ).fetchone():
                return None
            self._fast_forward_empty_episode_maintenance(now)
            eligible = self._eligible_episode_maintenance_rows(now)
            if not eligible:
                return None
            oldest = float(eligible[0]["enqueued_at"] or eligible[0]["updated_at"])
            if not force and len(eligible) < max_batch and (now - oldest) < max_wait_seconds:
                return None

            selected_episodes: list[dict[str, object]] = []
            all_events: list[IncomingMessage] = []
            seen_event_ids: set[str] = set()
            used_chars = 0

            for row in eligible:
                if len(selected_episodes) >= max_batch:
                    break
                episode_id = str(row["episode_id"])
                from_ord = int(row["maintained_through_ordinal"])
                to_ord = int(row["pending_through_ordinal"])
                owner_events = self._episode_owner_events_in_range(episode_id, from_ord, to_ord)
                if not owner_events:
                    continue
                dialogue = self._episode_dialogue_in_range(episode_id, from_ord, to_ord)
                ep_chars = len(str(row["narrative_summary"] or "")) + sum(
                    len(str(item["content"] or "")) for item in dialogue
                )
                if selected_episodes and used_chars + ep_chars > max_source_chars:
                    break
                selected_episodes.append(
                    {
                        "episode_id": episode_id,
                        "title": str(row["title"] or ""),
                        "narrative_summary": str(row["narrative_summary"] or ""),
                        "from_ordinal": from_ord,
                        "through_ordinal": to_ord,
                        "continued": from_ord > 0,
                        "dialogue": dialogue,
                        "owner_events": owner_events,
                    }
                )
                used_chars += ep_chars
                for event in owner_events:
                    if event.event_id not in seen_event_ids:
                        seen_event_ids.add(event.event_id)
                        all_events.append(event)

            if not selected_episodes:
                return None

            batch_id = f"ep-mem:{uuid.uuid4().hex[:16]}"
            turn_id = f"episode-memory:{batch_id}"
            episode_ids = [str(item["episode_id"]) for item in selected_episodes]
            for episode_id in episode_ids:
                cursor = self._db.execute(
                    """UPDATE episode_memory_maintenance
                       SET claimed_at=?, batch_id=?, updated_at=?
                       WHERE episode_id=? AND claimed_at IS NULL""",
                    (now, batch_id, now, episode_id),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(f"failed to claim episode_memory_maintenance for {episode_id}")
            self._db.execute(
                """INSERT INTO turns (id, kind, workflow_kind, source_ids_json, state, started_at, updated_at)
                   VALUES (?, 'autonomous', 'episode_memory_maintenance', ?, 'running', ?, ?)""",
                (turn_id, json.dumps([f"episode:{eid}" for eid in episode_ids]), now, now),
            )
            return {
                "batch_id": batch_id,
                "turn_id": turn_id,
                "episodes": selected_episodes,
                "events": all_events,
            }

    def episode_memory_maintenance_batch_is_current(self, batch_id: str, episode_ids: Sequence[str]) -> bool:
        if not episode_ids:
            return False
        placeholders = ",".join("?" for _ in episode_ids)
        count = int(
            self._db.execute(
                f"""SELECT COUNT(*) FROM episode_memory_maintenance
                    WHERE batch_id=? AND claimed_at IS NOT NULL AND episode_id IN ({placeholders})""",
                (batch_id, *episode_ids),
            ).fetchone()[0]
        )
        return count == len(episode_ids)

    def _lineage_has_skip_reinforcement(self, memory_id: int, episode_id: str) -> bool:
        """Check whether any memory in memory_id's lineage already reinforced for episode_id."""
        row = self._db.execute(
            """WITH RECURSIVE seed(id) AS (
                   SELECT id FROM memories WHERE id=?
               ),
               same_identity(id) AS (
                   SELECT v.id FROM memories m
                   JOIN memories v ON m.kind=v.kind AND m.key=v.key AND m.scope_key=v.scope_key
                   WHERE m.id=?
               ),
               ancestors(id) AS (
                   SELECT id FROM seed
                   UNION
                   SELECT id FROM same_identity
                   UNION
                   SELECT v.id FROM ancestors a JOIN memories v ON v.superseded_by=a.id
               ),
               descendants(id) AS (
                   SELECT id FROM ancestors
                   UNION
                   SELECT m.superseded_by FROM descendants d
                   JOIN memories m ON m.id=d.id
                   WHERE m.superseded_by IS NOT NULL
               )
               SELECT 1 FROM memory_skip_reinforcements r
               JOIN descendants l ON l.id=r.memory_id
               WHERE r.episode_id=? LIMIT 1""",
            (memory_id, memory_id, episode_id),
        ).fetchone()
        return row is not None

    def _record_memory_skip_reinforcements(
        self,
        turn_id: str,
        reinforced: Sequence[dict[str, object]],
        now: float,
    ) -> int:
        """Record deduplicated skip reinforcements inside caller's transaction."""
        recorded = 0
        seen_pairs: set[tuple[int, str]] = set()
        for item in reinforced:
            memory_id = int(item["memory_id"])
            episode_id = str(item["episode_id"])
            if (memory_id, episode_id) in seen_pairs:
                continue
            seen_pairs.add((memory_id, episode_id))
            live = self._db.execute(
                f"""SELECT 1 FROM memories AS m
                    WHERE m.id=? AND m.activation='recall' AND m.scope_key=''
                      AND {LIVE_MEMORY_SQL}""",
                (memory_id, now),
            ).fetchone()
            if live is None:
                continue
            if self._lineage_has_skip_reinforcement(memory_id, episode_id):
                continue
            cursor = self._db.execute(
                """INSERT OR IGNORE INTO memory_skip_reinforcements
                   (memory_id, episode_id, turn_id, created_at)
                   VALUES (?, ?, ?, ?)""",
                (memory_id, episode_id, turn_id, now),
            )
            if cursor.rowcount == 1:
                recorded += 1
        return recorded

    def finish_episode_memory_maintenance_batch(
        self,
        batch_id: str,
        turn_id: str,
        ranges: Sequence[tuple[str, int]],
        *,
        draft: TurnDraft | None,
        events: list[IncomingMessage],
        reinforced: Sequence[dict[str, object]] = (),
        summary: str = "",
        now: float | None = None,
    ) -> dict[str, int]:
        now = time.time() if now is None else now
        episode_ids = [episode_id for episode_id, _ in ranges]
        with transaction(self._db):
            if not self.episode_memory_maintenance_batch_is_current(batch_id, episode_ids):
                raise ValueError("episode_memory_maintenance_batch_not_current")
            for episode_id, through_ordinal in ranges:
                self._db.execute(
                    """UPDATE episode_memory_maintenance
                       SET maintained_through_ordinal=MAX(maintained_through_ordinal, ?),
                           enqueued_at=CASE
                               WHEN pending_through_ordinal > MAX(maintained_through_ordinal, ?)
                               THEN COALESCE(enqueued_at, ?)
                               ELSE NULL
                           END,
                           claimed_at=NULL,
                           batch_id=NULL,
                           retry_at=NULL,
                           failure_count=0,
                           abandoned_at=NULL,
                           updated_at=?
                       WHERE episode_id=? AND batch_id=?""",
                    (through_ordinal, through_ordinal, now, now, episode_id, batch_id),
                )
            operations_count = len(draft.memory_operations) if draft and draft.memory_operations else 0
            if operations_count:
                self._queue_memory_operations(turn_id, draft, events, now)
            reinforced_count = self._record_memory_skip_reinforcements(turn_id, reinforced, now)
            self._append_turn_journal(
                turn_id,
                "episode_memory_maintenance_result",
                {
                    "batch_id": batch_id,
                    "episodes": [
                        {"episode_id": episode_id, "through_ordinal": through_ordinal}
                        for episode_id, through_ordinal in ranges
                    ],
                    "operations": operations_count,
                    "reinforced": reinforced_count,
                    "summary": summary[:500],
                },
                visibility="internal",
                trust="runtime",
                created_at=now,
            )
            self._db.execute(
                """UPDATE turns SET state='completed', stage='completed',
                   failure_reason=NULL, updated_at=? WHERE id=?""",
                (now, turn_id),
            )
        if reinforced_count:
            self.generate_memory_activation_suggestions(now=now)
        return {"operations": operations_count, "reinforced": reinforced_count}

    def release_episode_memory_maintenance_batch(
        self,
        batch_id: str,
        turn_id: str,
        error: str,
        *,
        interrupted: bool = False,
        now: float | None = None,
    ) -> None:
        now = time.time() if now is None else now
        with self._db:
            rows = self._db.execute(
                """SELECT episode_id, failure_count FROM episode_memory_maintenance
                   WHERE batch_id=? AND claimed_at IS NOT NULL""",
                (batch_id,),
            ).fetchall()
            for row in rows:
                episode_id = str(row["episode_id"])
                if interrupted:
                    self._db.execute(
                        """UPDATE episode_memory_maintenance
                           SET claimed_at=NULL, batch_id=NULL, updated_at=?
                           WHERE episode_id=? AND batch_id=?""",
                        (now, episode_id, batch_id),
                    )
                    continue
                failures = int(row["failure_count"]) + 1
                if failures >= EPISODE_MEMORY_MAINTENANCE_MAX_FAILURES:
                    self._db.execute(
                        """UPDATE episode_memory_maintenance
                           SET claimed_at=NULL, batch_id=NULL, retry_at=NULL,
                               failure_count=?, abandoned_at=?, updated_at=?
                           WHERE episode_id=? AND batch_id=?""",
                        (failures, now, now, episode_id, batch_id),
                    )
                    log_event(
                        logger,
                        logging.WARNING,
                        "episode_memory_maintenance_abandoned",
                        episode_id=episode_id,
                        failures=failures,
                    )
                else:
                    delay = min(
                        3600,
                        EPISODE_MEMORY_MAINTENANCE_RETRY_BASE_SECONDS * 2 ** min(failures - 1, 4),
                    )
                    self._db.execute(
                        """UPDATE episode_memory_maintenance
                           SET claimed_at=NULL, batch_id=NULL, retry_at=?,
                               failure_count=?, updated_at=?
                           WHERE episode_id=? AND batch_id=?""",
                        (now + delay, failures, now, episode_id, batch_id),
                    )
            self._db.execute(
                """UPDATE turns SET state='cancelled', stage='cancelled',
                   failure_reason=?, updated_at=? WHERE id=? AND state='running'""",
                (error[:500], now, turn_id),
            )

    def memory_skip_reinforcement_stats(
        self,
        memory_ids: Sequence[int],
    ) -> dict[int, dict[str, object]]:
        """Return lineage-aware deduplicated skip reinforcement counts per memory_id."""
        ids = list(dict.fromkeys(int(mid) for mid in memory_ids))
        if not ids:
            return {}
        result: dict[int, dict[str, object]] = {
            identifier: {"count": 0, "last_at": None} for identifier in ids
        }
        placeholders = ",".join("?" for _ in ids)
        rows = self._db.execute(
            f"""WITH RECURSIVE lineage(root, id) AS (
                SELECT m.id, v.id FROM memories m JOIN memories v
                  ON m.kind=v.kind AND m.key=v.key AND m.scope_key=v.scope_key
                WHERE m.id IN ({placeholders})
                UNION
                SELECT l.root, v.id FROM lineage l JOIN memories v ON v.superseded_by=l.id
            )
            SELECT l.root,
                   COUNT(DISTINCT r.episode_id) AS count,
                   MAX(r.created_at) AS last_at
            FROM lineage l
            JOIN memory_skip_reinforcements r ON r.memory_id=l.id
            GROUP BY l.root""",
            tuple(ids),
        ).fetchall()
        for row in rows:
            result[int(row["root"])] = {
                "count": int(row["count"]),
                "last_at": float(row["last_at"]) if row["last_at"] is not None else None,
            }
        return result
