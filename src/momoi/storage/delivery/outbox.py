import json
import time

from ...channel import (
    ChannelMessage,
    media_path,
    normalize_channel_message,
    render_channel_message,
)
from .emotions import emotion_slug
from .actions import QQ_POKE_MARKER
from ..core.integrity import decode_stored_json


class OutboxStore:
    def progress_delivery(self, turn_id: str, tool_call_id: str) -> dict[str, object] | None:
        row = self._db.execute(
            "SELECT text, target_channel, kind, state, last_error FROM outbox WHERE dedupe_key=?",
            (f"turn:{turn_id}:progress:{tool_call_id}:0",),
        ).fetchone()
        return dict(row) if row else None

    def replace_voice_progress_text(self, turn_id: str, tool_call_id: str, text: str) -> None:
        """Record the full transcript of one continuous voice stream."""
        with self._db:
            self._db.execute(
                "UPDATE turn_progress SET text=? WHERE turn_id=? AND tool_call_id=? AND part_index=0",
                (text, turn_id, tool_call_id),
            )
            self._db.execute(
                "UPDATE outbox SET text=? WHERE dedupe_key=?",
                (text, f"turn:{turn_id}:progress:{tool_call_id}:0"),
            )

    def committed_reply(self, turn_id: str, tool_call_id: str) -> dict[str, object] | None:
        """Recover exact generated speech on replay of an already queued call."""
        rows = self._db.execute(
            """SELECT p.text, o.target_channel, o.state FROM turn_progress p
               JOIN outbox o ON o.dedupe_key = 'turn:' || p.turn_id || ':progress:' ||
                    p.tool_call_id || ':' || p.part_index
               WHERE p.turn_id=? AND p.tool_call_id=? ORDER BY p.part_index""",
            (turn_id, tool_call_id),
        ).fetchall()
        if not rows:
            return None
        failed = any(row["state"] in {"failed", "cancelled"} for row in rows)
        return {"ok": not failed, "state": "committed", "channel": rows[0]["target_channel"],
                "bubbles": [row["text"] for row in rows],
                **({"error": "reply_delivery_failed"} if failed else {})}

    def reply_delivery(self, turn_id: str, tool_call_id: str) -> dict[str, object] | None:
        """Report confirmed content and per-message channel delivery evidence."""
        rows = self._db.execute(
            """SELECT p.text, o.id, o.kind, o.payload_json, o.last_error,
                      o.target_channel, o.state, o.possible_duplicate
               FROM turn_progress p JOIN outbox o ON
               o.dedupe_key = 'turn:' || p.turn_id || ':progress:' || p.tool_call_id || ':' || p.part_index
               WHERE p.turn_id=? AND p.tool_call_id=? ORDER BY p.part_index""",
            (turn_id, tool_call_id),
        ).fetchall()
        if not rows:
            return None
        pending = sum(row['state'] in {'pending', 'sending', 'ambiguous'} for row in rows)
        uncertain = [row['text'] for row in rows if row['state'] != 'sent' and
                     (row['possible_duplicate'] or row['state'] == 'sending')]
        cancelled = sum(row['state'] == 'superseded' and not row['possible_duplicate'] for row in rows)
        failed = sum(row['state'] == 'failed' and not row['possible_duplicate'] for row in rows)
        state = ('pending' if pending else 'uncertain' if uncertain else 'interrupted' if cancelled
                 else 'failed' if failed else 'sent')
        deliveries = []
        for row in rows:
            payload = decode_stored_json(
                row['payload_json'] or '{}', entity='outbox', record_id=row['id'],
                field='payload_json', expected_type=dict, fallback={},
            )
            receipt = payload.get('_delivery_receipt') or {}
            deliveries.append({
                'outbox_id': row['id'], 'kind': row['kind'],
                **({'text': row['text']} if row['state'] == 'sent' else {}),
                'state': ('uncertain' if row['state'] != 'sent' and
                          (row['possible_duplicate'] or row['state'] == 'sending')
                          else row['state']),
                'segment_types': [segment['type'] for segment in payload.get('segments', [])],
                **({'message_id': receipt['message_id']} if receipt.get('message_id') else {}),
                **({'error': row['last_error']} if row['last_error'] and row['state'] != 'sent' else {}),
            })
        return {'ok': state in {'sent', 'interrupted'}, 'state': state,
                'channel': rows[0]['target_channel'],
                'bubbles': [row['text'] for row in rows if row['state'] == 'sent'],
                'deliveries': deliveries,
                'pending': pending, 'cancelled': cancelled, 'failed': failed,
                **({'uncertain_bubbles': uncertain} if uncertain else {})}

    @staticmethod
    def _message_delivery_state(
        outbox_state: str, possible_duplicate: bool = False
    ) -> str:
        if possible_duplicate and outbox_state != "sent":
            return "uncertain"
        return {
            "sent": "delivered",
            "ambiguous": "uncertain",
            "failed": "failed",
            "superseded": "failed",
        }.get(outbox_state, "queued")

    def _sync_outbox_message(self, outbox_id: int, outbox_state: str) -> None:
        episodes = self._db.execute(
            """SELECT DISTINCT et.episode_id FROM messages AS m
               JOIN episode_turns AS et ON et.turn_id=m.turn_id
               WHERE m.outbox_id=?""",
            (outbox_id,),
        ).fetchall()
        outbox = self._db.execute(
            "SELECT possible_duplicate FROM outbox WHERE id=?", (outbox_id,)
        ).fetchone()
        self._db.execute(
            "UPDATE messages SET delivery_state=? WHERE outbox_id=?",
            (
                self._message_delivery_state(
                    outbox_state,
                    bool(outbox and outbox["possible_duplicate"]),
                ),
                outbox_id,
            ),
        )
        for row in episodes:
            self._reindex_episode_terms(str(row["episode_id"]))

    def _outbox_content(
        self, message: ChannelMessage
    ) -> tuple[str, str, str | None, dict[str, object]]:
        if isinstance(message, str) and message == QQ_POKE_MARKER:
            return message, "poke", None, {"action": "poke"}
        slug = emotion_slug(message) if isinstance(message, str) else None
        if slug is not None:
            asset = self.emotion(slug)
            if asset is None:
                raise ValueError(f"unknown emotion slug: {slug}")
            path = self._stored_asset_path(str(asset["path"]))
            payload: dict[str, object] = {
                "action": "message",
                "emotion_slug": slug,
                "segments": [{"type": "image", "data": {"file": path}}],
            }
            return message, "image", path, payload
        payload = normalize_channel_message(message)
        text = message if isinstance(message, str) else render_channel_message(payload)
        if payload["action"] == "forward":
            kind = "forward"
        else:
            segments = payload.get("segments") or []
            kind = str(segments[0].get("type")) if len(segments) == 1 else "message"
        return text, kind, media_path(payload), payload

    def _archive_progress_messages(self, turn_id: str, source_json: str) -> None:
        rows = self._db.execute(
            """SELECT p.text, p.created_at, o.id AS outbox_id,
                      o.state, o.possible_duplicate
               FROM turn_progress AS p
               LEFT JOIN outbox AS o
                 ON o.dedupe_key = 'turn:' || p.turn_id || ':progress:' ||
                    p.tool_call_id || ':' || p.part_index
               WHERE p.turn_id=?
               ORDER BY p.created_at, p.tool_call_id, p.part_index""",
            (turn_id,),
        ).fetchall()
        for row in rows:
            self._db.execute(
                """INSERT INTO messages
                   (turn_id, role, content, created_at, source_event_ids_json,
                    outbox_id, delivery_state)
                   SELECT ?, 'assistant', ?, ?, ?, ?, ?
                   WHERE NOT EXISTS (SELECT 1 FROM messages WHERE outbox_id=?)""",
                (
                    turn_id, row["text"], row["created_at"], source_json,
                    row["outbox_id"],
                    self._message_delivery_state(
                        str(row["state"]), bool(row["possible_duplicate"])
                    ) if row["outbox_id"] is not None else "uncertain",
                    row["outbox_id"],
                ),
            )

    def queue_progress(
        self,
        turn_id: str,
        tool_call_id: str,
        messages: list[ChannelMessage],
        target_channel: str = "",
        *,
        voice: bool = False,
        delivery_context: dict | None = None,
        start_index: int = 0,
    ) -> None:
        if voice and (len(messages) != 1 or not isinstance(messages[0], str) or not messages[0].strip()):
            raise ValueError("voice progress requires one nonempty text string")
        now = time.time()
        with self._db:
            self._db.execute(
                """UPDATE turns SET stage='message_dispatch', updated_at=?
                   WHERE id=? AND state='running'""",
                (now, turn_id),
            )
            for offset, message in enumerate(messages):
                index = start_index + offset
                if voice:
                    # Keep only the original text and delivery mode in SQLite.
                    # The worker synthesizes audio in memory before sending.
                    text, kind, path, payload = message, "voice", None, {"action": "voice"}
                    if delivery_context:
                        payload["delivery_context"] = delivery_context
                else:
                    text, kind, path, payload = self._outbox_content(message)
                self._db.execute(
                    """INSERT OR IGNORE INTO turn_progress
                       (turn_id, tool_call_id, part_index, text, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (turn_id, tool_call_id, index, text, now),
                )
                self._db.execute(
                    """INSERT OR IGNORE INTO outbox
                       (turn_id, dedupe_key, text, kind, media_path, payload_json,
                        target_channel)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        turn_id,
                        f"turn:{turn_id}:progress:{tool_call_id}:{index}",
                        text,
                        kind,
                        path,
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                        target_channel,
                    ),
                )
