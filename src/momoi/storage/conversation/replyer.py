"""A channel's append-only reply history, rotated in batches."""
import json
import time

from ...memory.text import estimate_tokens
from ..core.integrity import decode_stored_json
from ...memory.storage.transactions import transaction

REPLYER_HISTORY_RETAIN = 12
REPLYER_HISTORY_MAX = 48
REPLYER_HISTORY_SCHEMA = """CREATE TABLE IF NOT EXISTS replyer_history_windows (
    channel TEXT PRIMARY KEY,
    rows_json TEXT NOT NULL
)"""


def _history_rows_tokens(rows):
    return sum(estimate_tokens(str(row.get("content") or "")) for row in rows)


def _retain_recent_history_rows(rows):
    start = max(0, len(rows) - REPLYER_HISTORY_RETAIN)
    # Rotate at a turn boundary so native assistant bubbles keep their user input.
    while start > 0 and rows[start].get("turn_id") and rows[start - 1].get("turn_id") == rows[start]["turn_id"]:
        start -= 1
    return rows[start:]


def _drop_oldest_history_unit(rows):
    if not rows:
        return []
    first_turn = rows[0].get("turn_id")
    if first_turn:
        end = 1
        while end < len(rows) and rows[end].get("turn_id") == first_turn:
            end += 1
        if end < len(rows):
            return rows[end:]
    return rows[1:]


def _trim_history_rows_to_budget(rows, max_tokens):
    if max_tokens is None or max_tokens <= 0 or _history_rows_tokens(rows) <= max_tokens:
        return rows
    trimmed = list(rows)
    while len(trimmed) > 1 and _history_rows_tokens(trimmed) > max_tokens:
        trimmed = _drop_oldest_history_unit(trimmed)
    return trimmed


def select_history_rows(rows, previous, *, max_tokens: int | None = None):
    """Preserve the existing prefix until the high-water mark is reached."""
    rows = [dict(row) for row in rows if str(row.get("content") or "").strip()]
    recent = _trim_history_rows_to_budget(_retain_recent_history_rows(rows), max_tokens)
    if not previous:
        return recent
    current = {row["id"]: row for row in rows}
    # Deleted/edited messages or late delivery must not leave stale evidence in
    # the reply context. They establish a fresh boundary, like an explicit reset.
    if any(current.get(row["id"]) != row for row in previous):
        return recent
    floor, latest = previous[0]["id"], previous[-1]["id"]
    if previous[0].get("turn_id") and any(
            row["id"] < floor and row.get("turn_id") == previous[0]["turn_id"] for row in rows):
        return recent
    held = {row["id"] for row in previous}
    if any(floor <= row["id"] <= latest and row["id"] not in held for row in rows):
        return recent
    selected = [*previous, *(row for row in rows if row["id"] > latest)]
    if len(selected) >= REPLYER_HISTORY_MAX:
        return recent
    if max_tokens is not None and max_tokens > 0 and _history_rows_tokens(selected) > max_tokens:
        return recent
    return selected


class ReplyerHistoryStore:
    def replyer_interaction_rows(self, turn_ids, floor):
        return self._db.execute(
            f"""SELECT id, turn_id, tool_name, result_json, completed_at FROM tool_audit
                WHERE state='completed' AND ok=1 AND tool_name='qq_poke'
                AND completed_at>? AND turn_id IN ({",".join("?" * len(turn_ids))})""",
            (floor, *turn_ids),
        )

    def replyer_owner_interjection(self, turn_id):
        return self._db.execute(
            "SELECT payload_json FROM turn_journal WHERE turn_id=? AND item_type='owner_interjection' ORDER BY sequence DESC LIMIT 1",
            (turn_id,),
        ).fetchone()

    def replyer_archived_rows(self, turn_id):
        return self._db.execute(
            "SELECT id, role, source_event_ids_json, outbox_id FROM messages WHERE turn_id=?",
            (turn_id,),
        ).fetchall()

    def replyer_sent_progress_rows(self, turn_id, channel):
        return self._db.execute(
            """SELECT o.id, p.text, COALESCE(json_extract(
                   CASE WHEN json_valid(o.payload_json) THEN o.payload_json ELSE '{}' END,
                   '$._sent_at'), p.created_at) AS created_at FROM turn_progress p JOIN outbox o
               ON o.dedupe_key='turn:' || p.turn_id || ':progress:' || p.tool_call_id || ':' || p.part_index
               WHERE p.turn_id=? AND o.state='sent' AND o.target_channel=?""",
            (turn_id, channel),
        )

    def replyer_reset_at(self, channel: str) -> float:
        stored = self._db.execute(
            "SELECT rows_json FROM replyer_history_windows WHERE channel=?", (f"reset_at:{channel}",)
        ).fetchone()
        return decode_stored_json(
            stored["rows_json"], entity="replyer_history_windows", field="rows_json",
            record_id=f"reset_at:{channel}", expected_type=(int, float), fallback=0,
        ) if stored else 0

    def _replyer_reset_floor(self, key):
        stored = self._db.execute(
            "SELECT rows_json FROM replyer_history_windows WHERE channel=?", (f"reset:{key}",)
        ).fetchone()
        floor = decode_stored_json(
            stored["rows_json"], entity="replyer_history_windows", field="rows_json",
            record_id=f"reset:{key}", expected_type=int, fallback=0,
        ) if stored else 0
        return floor

    def reset_replyer_history(self, channel: str, *, reset_at: float | None = None) -> int:
        """Drop the reply window; messages up to now never re-enter it."""
        keys = ("onebot", "qq_call", "phone_turns") if channel in {"onebot", "qq_call"} else (channel,)
        reset_at = time.time() if reset_at is None else reset_at
        with transaction(self._db):
            floor = int(self._db.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0])
            for key in keys:
                self._db.execute("DELETE FROM replyer_history_windows WHERE channel=?", (key,))
                self._db.execute(
                    "INSERT INTO replyer_history_windows(channel, rows_json) VALUES (?, ?) "
                    "ON CONFLICT(channel) DO UPDATE SET rows_json=excluded.rows_json",
                    (f"reset:{key}", json.dumps(floor)),
                )
                self._db.execute(
                    "INSERT INTO replyer_history_windows(channel, rows_json) VALUES (?, ?) "
                    "ON CONFLICT(channel) DO UPDATE SET rows_json=excluded.rows_json",
                    (f"reset_at:{key}", json.dumps(reset_at)),
                )
        return floor

    def phone_history_rows(self, turn_id):
        key = "phone_turns"
        with transaction(self._db):
            stored = self._db.execute(
                "SELECT rows_json FROM replyer_history_windows WHERE channel=?", (key,)
            ).fetchone()
            previous = decode_stored_json(
                stored["rows_json"], entity="replyer_history_windows", field="rows_json",
                record_id=key, expected_type=list, fallback=[],
            ) if stored else []
            floor = self._replyer_reset_floor(key)
            reset_at = self.replyer_reset_at(key)
            rows = [row for row in self.replyer_dialogue_rows("qq_call", turn_limit=32)
                    if row["id"] > floor and row["created_at"] > reset_at]
            selected = select_phone_turns(rows, previous, exclude_turn=turn_id)
            self._db.execute(
                "INSERT INTO replyer_history_windows(channel, rows_json) VALUES (?, ?) "
                "ON CONFLICT(channel) DO UPDATE SET rows_json=excluded.rows_json",
                (key, json.dumps(selected, ensure_ascii=False)),
            )
            return selected

    def outbox_dedupe_keys(self, outbox_ids):
        if not outbox_ids:
            return {}
        rows = self._db.execute(
            f"SELECT id, dedupe_key FROM outbox WHERE id IN ({','.join('?' * len(outbox_ids))})",
            list(outbox_ids),
        ).fetchall()
        return {row["id"]: row["dedupe_key"] for row in rows}

    def replyer_history_rows(self, channel: str, *, max_tokens: int | None = None):
        with transaction(self._db):
            stored = self._db.execute(
                "SELECT rows_json FROM replyer_history_windows WHERE channel=?", (channel,)
            ).fetchone()
            previous = decode_stored_json(
                stored["rows_json"], entity="replyer_history_windows", field="rows_json",
                record_id=channel, expected_type=list, fallback=[],
            ) if stored else []
            floor = self._replyer_reset_floor(channel)
            reset_at = self.replyer_reset_at(channel)
            rows = [row for row in self.replyer_dialogue_rows(channel)
                    if row["id"] > floor and row["created_at"] > reset_at]
            selected = select_history_rows(rows, previous, max_tokens=max_tokens)
            if selected != previous or stored is None:
                self._db.execute(
                    "INSERT INTO replyer_history_windows(channel, rows_json) VALUES (?, ?) "
                    "ON CONFLICT(channel) DO UPDATE SET rows_json=excluded.rows_json",
                    (channel, json.dumps(selected, ensure_ascii=False, separators=(",", ":"))),
                )
            return selected


def select_phone_turns(rows, previous, *, exclude_turn=""):
    groups = {}
    for row in rows:
        if row["turn_id"] != exclude_turn:
            groups.setdefault(row["turn_id"], []).append(dict(row))
    ids = list(groups)
    previous_ids = list(dict.fromkeys(row["turn_id"] for row in previous))
    if previous_ids and all(identifier in groups for identifier in previous_ids):
        ids = ids[ids.index(previous_ids[0]):]
    else:
        ids = ids[-8:]
    if len(ids) > 16:
        ids = ids[-(8 + (len(ids) - 16) % 8):]
    selected, used = [], 0
    for identifier in reversed(ids):
        group = groups[identifier]
        size = sum(estimate_tokens(str(row["content"])) for row in group)
        if used + size > 6000:
            break
        selected[0:0] = group
        used += size
    return selected
