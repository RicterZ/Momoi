import json
import time

from ...channel import normalize_channel_message
from ...models import OutboxMessage
from ..core.integrity import decode_stored_json


def is_attachment_payload(payload: dict | None) -> bool:
    if not payload or payload.get("emotion_slug"):
        return False
    if payload.get("action") == "forward":
        return True
    return any(
        segment.get("type") not in {"text", "reply", "at"}
        for segment in payload.get("segments") or []
    )


class DeliveryStore:
    def outbox_dispatchable(self, outbox_id: int) -> bool:
        return self._db.execute(
            """SELECT 1 FROM outbox WHERE id=? AND (state='pending' OR
               (state='ambiguous' AND dedupe_key NOT LIKE 'webhook-video:%'))""",
            (outbox_id,),
        ).fetchone() is not None

    def due_outbox(self) -> list[OutboxMessage]:
        now = time.time()
        rows = self._db.execute(
            """SELECT o.id, o.turn_id, o.text, o.state, o.attempts,
                      o.kind, o.media_path, o.payload_json, o.target_channel,
                      o.next_attempt_at
               FROM outbox AS o
               WHERE o.state NOT IN ('sent', 'failed', 'superseded')
                 AND NOT (o.state='ambiguous' AND o.dedupe_key LIKE 'webhook-video:%')
               ORDER BY o.id"""
        ).fetchall()
        messages: list[OutboxMessage] = []
        blocked_lanes: set[tuple[str, str]] = set()
        for row in rows:
            channel = str(row["target_channel"] or "")
            raw = str(row["payload_json"] or "")
            payload = (
                decode_stored_json(
                    raw,
                    entity="outbox",
                    record_id=row["id"],
                    field="payload_json",
                    expected_type=dict,
                    fallback={},
                )
                if raw
                else None
            )
            if not isinstance(payload, dict):
                if row["kind"] == "image" and row["media_path"]:
                    payload = {
                        "action": "message",
                        "segments": [
                            {"type": "image", "data": {"file": row["media_path"]}}
                        ],
                    }
                else:
                    payload = normalize_channel_message(str(row["text"]))
            lane = "attachment" if is_attachment_payload(payload) else "standard"
            lane_key = (channel, lane)
            if lane_key in blocked_lanes:
                continue
            blocked_lanes.add(lane_key)
            if row["state"] not in ("pending", "ambiguous"):
                continue
            if float(row["next_attempt_at"] or 0) > now:
                continue
            stored_media = str(row["media_path"] or "")
            resolved_media = (
                str(self._resolve_asset_path(stored_media)) if stored_media else None
            )
            if isinstance(payload, dict) and stored_media and resolved_media:
                for segment in payload.get("segments") or []:
                    data = segment.get("data") if isinstance(segment, dict) else None
                    if isinstance(data, dict) and data.get("file") == stored_media:
                        data["file"] = resolved_media
            messages.append(
                OutboxMessage(
                    id=row["id"],
                    turn_id=row["turn_id"],
                    text=row["text"],
                    state=row["state"],
                    attempts=row["attempts"],
                    kind=row["kind"],
                    media_path=resolved_media,
                    payload=payload,
                    channel=channel,
                )
            )
        return messages

    def cancel_pending_outbox(self, channel: str, reason: str, *, source_message_id: str | None = None) -> int:
        with self._db:
            rows = self._db.execute(
                """SELECT id FROM outbox
                   WHERE target_channel=? AND state IN ('pending', 'ambiguous')
                     AND (? IS NULL OR EXISTS (
                         SELECT 1 FROM turns t, json_each(t.source_ids_json) src
                         JOIN events e ON e.id=src.value
                         WHERE t.id=outbox.turn_id AND e.kind=? AND e.message_id=?
                     ))""",
                (channel, source_message_id, f"{channel}.message", source_message_id),
            ).fetchall()
            for row in rows:
                outbox_id = int(row["id"])
                self._db.execute(
                    "UPDATE outbox SET state='superseded', last_error=? WHERE id=?",
                    (reason, outbox_id),
                )
                self._sync_outbox_message(outbox_id, "superseded")
        return len(rows)

    def mark_sending(self, outbox_id: int) -> bool:
        with self._db:
            cursor = self._db.execute(
                """UPDATE outbox SET state='sending', attempts=attempts+1
                   WHERE id=? AND (state='pending' OR (state='ambiguous'
                     AND dedupe_key NOT LIKE 'webhook-video:%'))""",
                (outbox_id,),
            )
        return cursor.rowcount == 1

    def mark_not_dispatched(self, outbox_id: int, error: str) -> None:
        with self._db:
            self._db.execute(
                """UPDATE outbox SET state='pending', attempts=MAX(0, attempts-1),
                   next_attempt_at=?, last_error=? WHERE id=?""",
                (time.time() + 2, error, outbox_id),
            )

    def record_delivery_receipt(self, outbox_id: int, message_id: str) -> None:
        row = self._db.execute("SELECT payload_json FROM outbox WHERE id=?", (outbox_id,)).fetchone()
        if row is None or not message_id:
            return
        payload = json.loads(row[0] or "{}")
        payload["_delivery_receipt"] = {"message_id": str(message_id)}
        with self._db:
            self._db.execute("UPDATE outbox SET payload_json=? WHERE id=?",
                             (json.dumps(payload, ensure_ascii=False), outbox_id))

    def recallable_delivery(self, channel: str, outbox_id: int | None = None):
        row = self._db.execute(
            """SELECT id, payload_json FROM outbox
               WHERE target_channel=? AND state='sent' AND (? IS NULL OR id=?)
                 AND json_extract(CASE WHEN json_valid(payload_json) THEN payload_json ELSE 'null' END, '$._delivery_receipt.message_id') IS NOT NULL
               ORDER BY id DESC LIMIT 1""", (channel, outbox_id, outbox_id),
        ).fetchone()
        if row is None:
            raise ValueError("没有可撤回的已发送消息")
        return int(row['id']), str(json.loads(row['payload_json'])['_delivery_receipt']['message_id'])

    def owns_outbound_message(self, channel: str, message_id: str) -> bool:
        if not message_id:
            return False
        row = self._db.execute(
            """SELECT 1 FROM outbox
               WHERE target_channel=? AND state='sent'
                 AND CAST(json_extract(CASE WHEN json_valid(payload_json) THEN payload_json ELSE 'null' END, '$._delivery_receipt.message_id') AS TEXT)=?
               LIMIT 1""",
            (channel, str(message_id)),
        ).fetchone()
        return row is not None

    def mark_ambiguous(
        self, outbox_id: int, attempts: int, error: str, *, retry: bool = True
    ) -> None:
        state = "ambiguous" if retry and attempts < 2 else "failed"
        row = self._db.execute("SELECT dedupe_key FROM outbox WHERE id=?", (outbox_id,)).fetchone()
        if row is not None and str(row["dedupe_key"]).startswith("webhook-video:"):
            state = "ambiguous"
        with self._db:
            self._db.execute(
                """UPDATE outbox SET state=?, possible_duplicate=1,
                   next_attempt_at=?, last_error=? WHERE id=?""",
                (state, time.time() + 2, error, outbox_id),
            )
            self._sync_outbox_message(outbox_id, state)

    def mark_failed(self, outbox_id: int, error: str) -> None:
        with self._db:
            self._db.execute(
                "UPDATE outbox SET state='failed', last_error=? WHERE id=?",
                (error, outbox_id),
            )
            self._sync_outbox_message(outbox_id, "failed")

    def record_delivery_abandoned(self, channel: str, outbox_id: int, text: str) -> None:
        notice = (f"【消息投递失败】\n{channel} 连接中断，以下消息多次重试仍未送达，已放弃；"
                  f"恢复连接前发往该渠道的消息也会直接放弃：\n「{text}」")
        event_id = f"delivery_failed:{outbox_id}"
        self._record_channel_notice(
            event_id, event_id, channel, time.time(), notice,
            {"channel": channel, "notice_type": "delivery_failed", "outbox_id": outbox_id},
        )

    def mark_sent(self, outbox_id: int) -> None:
        with self._db:
            self._db.execute(
                """UPDATE outbox SET state='sent', last_error=NULL,
                   payload_json=json_set(CASE WHEN json_valid(payload_json) THEN payload_json ELSE '{}' END,
                                         '$._sent_at', ?) WHERE id=?""",
                (time.time(), outbox_id),
            )
            self._sync_outbox_message(outbox_id, "sent")
