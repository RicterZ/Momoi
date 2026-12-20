import json
import logging
import math
import sqlite3
import time
from collections.abc import Sequence

from ...observability.events import log_event
from ..core.integrity import decode_stored_json
from .episode_cues import normalize_cues
from ...memory.metadata import blacklisted_triggers, validate_episode_triggers
from ...memory.text import allocate_token_budgets, estimate_tokens, truncate_tokens
from .episode_sql import runtime_archive_kind_sql

EPISODE_ANNEAL_MAX_FAILURES = 3
logger = logging.getLogger(__name__)


def _truncate_annealing_content(content: str, token_budget: int) -> str:
    truncated = truncate_tokens(content, token_budget)
    if truncated == "…[truncated]" and content:
        # When token_budget equals the marker width, truncate_tokens leaves zero
        # verbatim source characters; keep a plain prefix so claims remain quotable.
        low, high = 0, len(content)
        while low < high:
            middle = (low + high + 1) // 2
            if estimate_tokens(content[:middle]) <= token_budget:
                low = middle
            else:
                high = middle - 1
        return content[: max(1, low)]
    return truncated


class EpisodeAnnealingStore:
    def _dismiss_episode_summary_retry(self, episode: sqlite3.Row) -> None:
        """A content-based skip makes a past failure retry moot.

        Clearing retry_at keeps the scheduler from treating the Episode as due
        work; new content makes it claimable again regardless.
        """

        if episode["summary_retry_at"] is not None:
            self._db.execute(
                "UPDATE conversation_episodes SET summary_retry_at=NULL WHERE id=?",
                (episode["id"],),
            )

    def claim_episode_annealing_candidate(
        self, raw_tail_turns: int, raw_token_budget: int,
        *, window: tuple[float, float] | None = None,
        exclude_episode_ids: tuple[str, ...] = (),
    ) -> dict[str, object] | None:
        raw_tail_turns = max(1, raw_tail_turns)
        raw_token_budget = max(1, raw_token_budget)
        now = time.time()
        with self._db:
            episodes = self._db.execute(
                f"""SELECT * FROM conversation_episodes
                   WHERE summary_claimed_at IS NULL
                     AND {runtime_archive_kind_sql('conversation_episodes')} IS NULL
                     AND summary_abandoned_at IS NULL
                     AND COALESCE(summary_retry_at, 0)<=?
                     AND NOT EXISTS (
                         SELECT 1 FROM episode_turns AS et
                         JOIN messages AS m ON m.turn_id=et.turn_id
                         WHERE et.episode_id=conversation_episodes.id
                           AND m.delivery_state='queued'
                     )
                   ORDER BY updated_at""",
                (now,),
            ).fetchall()
            for episode in episodes:
                if episode["id"] in exclude_episode_ids:
                    continue
                if window is not None and not self._db.execute(
                    """SELECT 1 FROM episode_turns et JOIN messages m ON m.turn_id=et.turn_id
                       WHERE et.episode_id=? AND m.created_at>=? AND m.created_at<? LIMIT 1""",
                    (episode["id"], *window),
                ).fetchone():
                    continue
                # A summary advances a contiguous ordinal watermark. Never skip
                # a turn crossing the date boundary to summarize a later one.
                cutoff = None if window is None else self._db.execute(
                    """SELECT MIN(et.ordinal) FROM episode_turns et
                       JOIN messages m ON m.turn_id=et.turn_id
                       WHERE et.episode_id=? AND m.created_at>=?""",
                    (episode["id"], window[1]),
                ).fetchone()[0]
                rows = self._db.execute(
                    """SELECT et.ordinal, m.id, m.turn_id, m.role, m.content,
                              m.created_at, m.delivery_state
                       FROM episode_turns AS et
                       JOIN messages AS m ON m.turn_id=et.turn_id
                       WHERE et.episode_id=? AND et.ordinal>?
                         AND (m.role IN ('user', 'event') OR m.delivery_state IN
                              ('delivered', 'uncertain', 'internal'))
                       ORDER BY et.ordinal, m.id""",
                    (
                        episode["id"],
                        episode["summarized_through_ordinal"],
                    ),
                ).fetchall()
                if cutoff is not None:
                    rows = [row for row in rows if int(row["ordinal"]) < cutoff]
                ordinals = list(dict.fromkeys(int(row["ordinal"]) for row in rows))
                tail_turns = raw_tail_turns if window is None and episode["status"] != "closed" else 0
                if not rows and episode["narrative_summary"]:
                    if window is None:
                        self._dismiss_episode_summary_retry(episode)
                    continue
                if not rows and (evidence := self._episode_summary_evidence(episode)):
                    cursor = self._db.execute(
                        """UPDATE conversation_episodes SET summary_claimed_at=?
                           WHERE id=? AND summary_claimed_at IS NULL""",
                        (now, episode["id"]),
                    )
                    if cursor.rowcount == 1:
                        return {
                            "episode": self._episode_dict(episode),
                            "evidence": evidence,
                            "through_ordinal": int(
                                episode["summarized_through_ordinal"]
                            ),
                            "messages": [],
                        }
                    continue
                if len(ordinals) <= tail_turns:
                    if window is None:
                        self._dismiss_episode_summary_retry(episode)
                    continue
                tokens = sum(estimate_tokens(str(row["content"])) for row in rows)
                if (
                    window is None and episode["status"] != "closed"
                    and len(ordinals) <= raw_tail_turns * 2
                    and tokens <= math.ceil(raw_token_budget * 1.25)
                ):
                    self._dismiss_episode_summary_retry(episode)
                    continue
                compact: list[dict[str, object]] = []
                compact_tokens = 0
                through = 0
                selected_ordinals = (
                    ordinals[:-tail_turns] if tail_turns else ordinals
                )
                for ordinal in selected_ordinals:
                    group = [row for row in rows if int(row["ordinal"]) == ordinal]
                    group_tokens = sum(
                        estimate_tokens(str(row["content"])) for row in group
                    )
                    if group_tokens > raw_token_budget and not compact:
                        token_counts = [
                            estimate_tokens(str(row["content"])) for row in group
                        ]
                        budgets = allocate_token_budgets(token_counts, raw_token_budget)
                        for row, limit in zip(group, budgets, strict=True):
                            if limit <= 0:
                                continue
                            item = dict(row)
                            item["timestamp"] = self.context_timestamp(item["created_at"])
                            content = str(row["content"])
                            if estimate_tokens(content) > limit:
                                item["content"] = _truncate_annealing_content(
                                    content, limit
                                )
                                item["truncated"] = True
                            compact.append(item)
                        compact_tokens = sum(
                            estimate_tokens(str(item["content"])) for item in compact
                        )
                        through = ordinal
                        break
                    if compact and compact_tokens + group_tokens > raw_token_budget:
                        break
                    for row in group:
                        item = dict(row)
                        item["timestamp"] = self.context_timestamp(item["created_at"])
                        compact.append(item)
                    compact_tokens += group_tokens
                    through = ordinal
                if not compact:
                    if window is None:
                        self._dismiss_episode_summary_retry(episode)
                    continue
                cursor = self._db.execute(
                    """UPDATE conversation_episodes SET summary_claimed_at=?
                       WHERE id=? AND summary_claimed_at IS NULL""",
                    (now, episode["id"]),
                )
                if cursor.rowcount != 1:
                    continue
                return {
                    "episode": self._episode_dict(episode),
                    "evidence": self._episode_summary_evidence(episode),
                    "through_ordinal": through,
                    "messages": compact,
                }
        return None

    def _episode_summary_evidence(self, episode: sqlite3.Row) -> list[dict[str, object]]:
        references = decode_stored_json(
            episode["summary_evidence_json"],
            entity="conversation_episode",
            record_id=episode["id"],
            field="summary_evidence_json",
            expected_type=list,
            fallback=[],
        )
        references = [
            reference for reference in references
            if isinstance(reference, list) and len(reference) == 3
            and all(type(value) is int for value in reference)
        ]
        if not references:
            return []
        message_ids = {message_id for message_id, _, _ in references}
        rows = self._db.execute(
            """SELECT m.id, m.turn_id, m.role, m.delivery_state, m.content, et.ordinal
               FROM episode_turns et JOIN messages m ON m.turn_id=et.turn_id
               WHERE et.episode_id=?
                 AND m.id IN (SELECT value FROM json_each(?))
                 AND (m.role!='assistant' OR m.delivery_state IN ('delivered','uncertain','internal'))""",
            (episode["id"], json.dumps(sorted(message_ids))),
        ).fetchall()
        sources = {row["id"]: dict(row) for row in rows}
        claims = []
        for message_id, start, end in references:
            source = sources.get(message_id)
            if source is None or not 0 <= start < end <= len(source["content"]):
                continue
            claims.append({
                "message_id": message_id,
                "turn_id": source["turn_id"],
                "ordinal": source["ordinal"],
                "role": source["role"],
                "delivery_state": source["delivery_state"],
                "quote": source["content"][start:end],
            })
        return claims

    def resolve_episode_summary_citations(self, episode_id, through_ordinal, claims, cues):
        """Repair citation metadata when a quote names exactly one archived message.

        The quote stays the evidence; only a mismatched message_id/turn_id/ordinal
        is replaced, and cue links follow the repaired claim.
        """
        if not isinstance(claims, list):
            return claims, cues
        rows = self._db.execute(
            """SELECT m.id, m.turn_id, et.ordinal, m.content
               FROM episode_turns AS et JOIN messages AS m ON m.turn_id=et.turn_id
               WHERE et.episode_id=? AND et.ordinal<=?
                 AND (m.role!='assistant' OR m.delivery_state IN ('delivered','uncertain','internal'))""",
            (episode_id, through_ordinal),
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        resolved, remap = [], {}
        for claim in claims:
            if (not isinstance(claim, dict) or not isinstance(claim.get("quote"), str)
                    or type(claim.get("message_id")) is not int):
                resolved.append(claim)
                continue
            quote = claim["quote"].strip()
            cited = by_id.get(claim["message_id"])
            if (cited is not None and quote and quote in str(cited["content"])
                    and claim.get("turn_id") == str(cited["turn_id"])
                    and claim.get("ordinal") == int(cited["ordinal"])):
                resolved.append(claim)
                continue
            candidates = [quote, quote.replace("\\n", "\n")] if quote else []
            match = None
            for text in dict.fromkeys(candidates):
                hits = [row for row in rows if text in str(row["content"])]
                if cited is not None and cited in hits:
                    match = (cited, text)
                elif len(hits) == 1:
                    match = (hits[0], text)
                if match:
                    break
            if match is None:
                resolved.append(claim)
                continue
            row, text = match
            remap[claim["message_id"]] = int(row["id"])
            resolved.append({**claim, "message_id": int(row["id"]), "turn_id": str(row["turn_id"]),
                             "ordinal": int(row["ordinal"]), "quote": text})
        if remap and isinstance(cues, list):
            kept = {claim["message_id"] for claim in resolved if isinstance(claim, dict)}
            cues = [
                {**cue, "evidence_message_ids": [
                    remap[identifier] if type(identifier) is int and identifier not in kept
                    and identifier in remap else identifier
                    for identifier in cue["evidence_message_ids"]]}
                if isinstance(cue, dict) and isinstance(cue.get("evidence_message_ids"), list) else cue
                for cue in cues
            ]
        return resolved, cues

    def validate_episode_summary_claims(self, episode_id, through_ordinal, claims):
        if not 1 <= len(claims) <= 64:
            raise ValueError("episode summary needs 1 to 64 evidence claims")
        normalized: list[dict[str, object]] = []
        seen: set[tuple[int, str]] = set()
        for claim in claims:
            if not isinstance(claim, dict) or set(claim) != {
                "message_id",
                "turn_id",
                "ordinal",
                "quote",
            }:
                raise ValueError("invalid episode summary claim")
            message_id = claim["message_id"]
            ordinal = claim["ordinal"]
            if (
                isinstance(message_id, bool)
                or not isinstance(message_id, int)
                or isinstance(ordinal, bool)
                or not isinstance(ordinal, int)
                or not isinstance(claim["turn_id"], str)
                or not isinstance(claim["quote"], str)
            ):
                raise ValueError("invalid episode summary citation")
            quote = str(claim["quote"]).strip()
            if not quote or len(quote) > 1000:
                raise ValueError("invalid episode summary quote")
            row = self._db.execute(
                """SELECT m.turn_id, et.ordinal, m.role, m.content,
                          m.delivery_state
                   FROM episode_turns AS et
                   JOIN messages AS m ON m.turn_id=et.turn_id
                   WHERE et.episode_id=? AND m.id=?""",
                (episode_id, message_id),
            ).fetchone()
            if (
                row is None
                or str(row["turn_id"]) != claim["turn_id"]
                or int(row["ordinal"]) != ordinal
                or ordinal > through_ordinal
                or quote not in str(row["content"])
                or (
                    row["role"] == "assistant"
                    and row["delivery_state"]
                    not in {"delivered", "uncertain", "internal"}
                )
            ):
                raise ValueError("episode summary evidence does not match raw history")
            key = (message_id, quote)
            if key in seen:
                raise ValueError("duplicate episode summary claim")
            seen.add(key)
            normalized.append(
                {
                    "message_id": message_id,
                    "turn_id": str(row["turn_id"]),
                    "ordinal": int(row["ordinal"]),
                    "role": str(row["role"]),
                    "delivery_state": str(row["delivery_state"]),
                    "quote": quote,
                }
            )
        return normalized

    def finish_episode_annealing(
        self,
        episode_id: str,
        through_ordinal: int,
        claims: list[object],
        *,
        narrative_summary: str = "",
        emotional_context: dict[str, object] | None = None,
        outcomes: list[object] | None = None,
        recall_cues: list[object] | None = None,
        triggers: list[str] | None = None,
        trigger_blacklist: Sequence[str] = (),
    ) -> str:
        normalized = self.validate_episode_summary_claims(episode_id, through_ordinal, claims)
        if sum(len(claim["quote"]) for claim in normalized) > 12000:
            raise ValueError("episode summary evidence exceeds storage budget")
        references = []
        for claim in normalized:
            message_id = claim["message_id"]
            content = self._db.execute(
                "SELECT content FROM messages WHERE id=?", (message_id,),
            ).fetchone()[0]
            quote = claim["quote"]
            start = content.index(quote)
            references.append([message_id, start, start + len(quote)])
        narrative_summary = narrative_summary.strip()
        if len(narrative_summary) > 1200:
            raise ValueError("episode narrative exceeds storage budget")
        emotional_context = emotional_context or {}
        if (
            not isinstance(emotional_context, dict)
            or set(emotional_context) - {"owner", "assistant", "tone"}
            or any(
                not isinstance(value, str) or len(value.strip()) > 300
                for value in emotional_context.values()
            )
        ):
            raise ValueError("invalid episode emotional context")
        recall_cues = normalize_cues(recall_cues, normalized)
        triggers = validate_episode_triggers([] if triggers is None else triggers)
        if blocked := blacklisted_triggers(triggers, trigger_blacklist):
            raise ValueError(f"blacklisted episode triggers: {', '.join(blocked)}")
        outcomes = outcomes or []
        if (
            not isinstance(outcomes, list)
            or len(outcomes) > 12
            or any(
                not isinstance(value, str)
                or not value.strip()
                or len(value.strip()) > 500
                for value in outcomes
            )
        ):
            raise ValueError("invalid episode outcomes")
        now = time.time()
        with self._db:
            cursor = self._db.execute(
                """UPDATE conversation_episodes
                   SET summary_evidence_json=?,
                       narrative_summary=?, emotional_context_json=?,
                       outcomes_json=?, recall_cues_json=?,
                       triggers_json=CASE WHEN triggers_manual=1 THEN triggers_json ELSE ? END,
                       summarized_through_ordinal=?,
                       summary_claimed_at=NULL, summary_retry_at=NULL,
                       summary_failure_count=0, summary_abandoned_at=NULL,
                       updated_at=?
                   WHERE id=? AND summary_claimed_at IS NOT NULL
                     AND summarized_through_ordinal<=?""",
                (
                    json.dumps(references, separators=(",", ":")),
                    narrative_summary,
                    json.dumps(
                        {
                            key: str(value).strip()
                            for key, value in emotional_context.items()
                            if str(value).strip()
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    json.dumps(
                        [str(value).strip() for value in outcomes],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    json.dumps(recall_cues, ensure_ascii=False),
                    json.dumps(triggers, ensure_ascii=False),
                    through_ordinal,
                    now,
                    episode_id,
                    through_ordinal,
                ),
            )
            if cursor.rowcount != 1:
                raise ValueError("claimed episode summary was not found")
            self._reindex_episode_terms(episode_id)
            self.enqueue_episode_memory_maintenance(episode_id, through_ordinal, now=now)
        return narrative_summary

    def release_episode_annealing(
        self, episode_id: str, *, failed: bool = True
    ) -> None:
        with self._db:
            if not failed:
                self._db.execute(
                    """UPDATE conversation_episodes
                       SET summary_claimed_at=NULL
                       WHERE id=? AND summary_claimed_at IS NOT NULL""",
                    (episode_id,),
                )
                return
            row = self._db.execute(
                """SELECT summary_failure_count FROM conversation_episodes
                   WHERE id=? AND summary_claimed_at IS NOT NULL""",
                (episode_id,),
            ).fetchone()
            if row is None:
                return
            failures = int(row["summary_failure_count"]) + 1
            if failures >= EPISODE_ANNEAL_MAX_FAILURES:
                self._db.execute(
                    """UPDATE conversation_episodes
                       SET summary_claimed_at=NULL, summary_retry_at=NULL,
                           summary_failure_count=?, summary_abandoned_at=?
                       WHERE id=?""",
                    (failures, time.time(), episode_id),
                )
                log_event(
                    logger,
                    logging.WARNING,
                    "episode_anneal_abandoned",
                    episode_id=episode_id,
                    failures=failures,
                )
                return
            delay = min(3600, 60 * 2 ** min(failures - 1, 6))
            self._db.execute(
                """UPDATE conversation_episodes
                   SET summary_claimed_at=NULL, summary_retry_at=?,
                       summary_failure_count=? WHERE id=?""",
                (time.time() + delay, failures, episode_id),
            )

    def next_episode_annealing_retry_at(self) -> float | None:
        row = self._db.execute(
            """SELECT MIN(summary_retry_at) AS due
               FROM conversation_episodes
               WHERE summary_claimed_at IS NULL
                 AND summary_abandoned_at IS NULL
                 AND summary_retry_at IS NOT NULL"""
        ).fetchone()
        return float(row["due"]) if row and row["due"] is not None else None
