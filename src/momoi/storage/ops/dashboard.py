import json
import sqlite3
import time
from uuid import uuid4
from dataclasses import asdict

from ...memory.storage.records import LIVE_MEMORY_SQL
from ..core.timestamps import add_context_timestamps

def _dashboard_unix(value: object) -> float | None:
    if value is None:
        return None
    stamp = float(value)
    return stamp if stamp > 0 else None


class DashboardStore:
    def dashboard_current_state(self) -> dict[str, object]:
        snapshot = self.current_state.snapshot()
        return {"revision": snapshot.revision, "slots": [asdict(slot) for slot in snapshot.slots]}

    def dashboard_overview(self) -> dict[str, object]:
        counts = {
            "conversations": int(
                self._db.execute(
                    "SELECT COUNT(*) FROM conversation_episodes"
                ).fetchone()[0]
            ),
            "messages": int(
                self._db.execute(
                    """SELECT COUNT(*) FROM messages
                       WHERE role IN ('user', 'event') OR delivery_state IN
                           ('delivered', 'uncertain', 'internal')"""
                ).fetchone()[0]
            ),
            "reflections": int(
                self._db.execute(
                    "SELECT COUNT(*) FROM reflections WHERE state='completed'"
                ).fetchone()[0]
            ),
            "goals": int(
                self._db.execute(
                    """SELECT COUNT(*) FROM goals
                       WHERE status IN ('active', 'waiting', 'blocked')"""
                ).fetchone()[0]
            ),
            "emotions": int(
                self._db.execute("SELECT COUNT(*) FROM emotions").fetchone()[0]
            ),
            "memories": int(
                self._db.execute(
                    f"""SELECT COUNT(*) FROM memories AS m
                       WHERE {LIVE_MEMORY_SQL}""",
                    (time.time(),),
                ).fetchone()[0]
            ),
        }
        counts["reflection_candidates"] = len(self.reflection_candidates())
        latest_message = self._db.execute(
            """SELECT MAX(created_at) FROM messages
               WHERE role IN ('user', 'event') OR delivery_state IN
                   ('delivered', 'uncertain', 'internal')"""
        ).fetchone()[0]
        state = self.self_state()
        return {
            "counts": counts,
            "current_state": self.dashboard_current_state(),
            "affinity": {"value": state["affinity"], "maximum": 100},
            "activity": {
                "name": state["activity"],
                "result": state.get("activity_result") or "",
                "since": state["activity_since"],
                "since_timestamp": self.context_timestamp(state["activity_since"]),
            },
            "heartbeat": {
                "next_at": _dashboard_unix(state.get("next_heartbeat_at")),
                "last_at": _dashboard_unix(state.get("last_heartbeat_at")),
                "running": state.get("heartbeat_claimed_at") is not None,
                "kind": state.get("heartbeat_claim_kind"),
            },
            "latest_message_at": latest_message,
            "latest_message_timestamp": (
                self.context_timestamp(latest_message) if latest_message is not None else None
            ),
            "usage": self.dashboard_usage(days=30),
        }

    def list_memories(self, limit: int = 200) -> list[dict[str, object]]:
        if limit <= 0:
            return []
        self.memories.repository.purge_expired()
        now = time.time()
        rows = self._db.execute(
            f"""SELECT id, kind, key, scope_key, content, activation, authority,
                      evidence_quote, importance, created_at, updated_at,
                      expires_at, meta_json
               FROM memories AS m
               WHERE {LIVE_MEMORY_SQL}
               ORDER BY CASE m.activation
                          WHEN 'always' THEN 0
                          WHEN 'recent' THEN 1
                          WHEN 'recall' THEN 2
                          WHEN 'scoped' THEN 3
                          ELSE 4
                        END,
                        m.updated_at DESC, m.id DESC
               LIMIT ?""",
            (now, limit),
        ).fetchall()
        results: list[dict[str, object]] = []
        scoped_goal_ids = {row["scope_key"][5:] for row in rows if row["scope_key"].startswith("goal:")}
        goal_titles = {}
        if scoped_goal_ids:
            placeholders = ",".join("?" for _ in scoped_goal_ids)
            goal_titles = {
                str(goal["id"]): str(goal["title"])
                for goal in self._db.execute(
                    f"SELECT id, title FROM goals WHERE id IN ({placeholders})",
                    tuple(scoped_goal_ids),
                )
            }
        memory_ids = [row["id"] for row in rows]
        access = self.memory_access_stats(memory_ids, now=now)
        reinforcements = self.memory_skip_reinforcement_stats(memory_ids)
        for row in rows:
            item = self._memory_public_dict(row)
            item["access"] = access[row["id"]]
            item["skip_reinforcements"] = reinforcements[row["id"]]
            if item["activation"] == "scoped":
                scope = item["scope"]
                item["scope_label"] = (
                    f"Goal · {goal_titles.get(scope[5:], scope[5:])}" if scope.startswith("goal:")
                    else {"heartbeat": "心跳", "webhook": "Webhook", "worker": "Worker"}.get(scope, scope)
                )
            results.append(item)
        return results

    def _memory_public_dict(self, row: sqlite3.Row) -> dict[str, object]:
        item = dict(row)
        item["evidence"] = item.pop("evidence_quote")
        item["scope"] = item.pop("scope_key")
        meta = json.loads(item.pop("meta_json"))
        item["meta"] = {
            "tags": meta.get("tags", []),
            "triggers": meta.get("triggers", []),
            "scope": item["scope"],
        }
        add_context_timestamps(
            item, ("created_at", "updated_at", "expires_at"), self._timezone
        )
        return item

    def _active_memory_row(self, memory_id: int) -> sqlite3.Row | None:
        return self._db.execute(
            f"""SELECT id, kind, key, scope_key, content, activation, authority,
                      evidence_quote, importance, created_at, updated_at,
                      expires_at, meta_json
               FROM memories AS m
               WHERE m.id=?
                 AND {LIVE_MEMORY_SQL}""",
            (memory_id, time.time()),
        ).fetchone()

    def update_memory_content(self, memory_id: int, content=None, *, triggers=..., activation=...):
        from ...memory.metadata import validate_triggers

        if content is not None and (not isinstance(content, str) or not 1 <= len(content.strip()) <= 2000):
            raise ValueError("content must contain between 1 and 2000 characters")
        if triggers is not ...:
            triggers = validate_triggers(triggers)
        if activation is not ... and activation not in ("always", "recall"):
            raise ValueError("activation must be 'always' or 'recall'")
        with self.transaction():
            row = self._active_memory_row(memory_id)
            if row is None:
                return None
            repository = self.memories.repository
            snapshot = repository.snapshots([memory_id])[memory_id]
            updated_content = content.strip() if content is not None else snapshot['content']
            updated_triggers = snapshot['meta'].get('triggers', []) if triggers is ... else triggers
            updated_activation = snapshot['activation'] if activation is ... else activation
            if activation is not ... and (snapshot['activation'] not in ("always", "recall") or snapshot['meta'].get('scope')):
                raise ValueError("only global always/recall memories can switch activation")
            if (
                updated_content == snapshot['content']
                and updated_triggers == snapshot['meta'].get('triggers', [])
                and updated_activation == snapshot['activation']
            ):
                return self._memory_public_dict(row)
            # A dashboard edit is owner evidence, not an incoming chat message.
            changes = {}
            if updated_content != snapshot['content']:
                changes['content'] = updated_content
            if updated_triggers != snapshot['meta'].get('triggers', []):
                changes['triggers'] = updated_triggers
            if updated_activation != snapshot['activation']:
                changes['activation'] = updated_activation
            if list(changes) == ['activation']:
                source = {
                    'event_id': 'dashboard:memory:activation:' + uuid4().hex,
                    'quote': f"用户手动切换常驻状态：{snapshot['activation']} -> {updated_activation}",
                }
            else:
                source = {
                    'event_id': 'dashboard:memory:' + uuid4().hex,
                    'quote': '用户手动编辑记忆：' + json.dumps(changes, ensure_ascii=False),
                }
            new_id = repository.replace(
                memory_id, updated_content, updated_activation, snapshot['expires_at'],
                source, updated_at=time.time(), triggers=updated_triggers,
            )
            if updated_activation != snapshot['activation']:
                self._db.execute(
                    "UPDATE memory_activation_suggestions SET status=CASE WHEN target=? THEN 'approved' ELSE 'stale' END "
                    "WHERE memory_id=? AND status='pending'",
                    (updated_activation, memory_id),
                )
            return self._memory_public_dict(self._active_memory_row(new_id))

    def forget_memory_by_id(self, memory_id: int, reason: str) -> bool:
        text = reason.strip() or "Deleted from dashboard"
        if len(text) > 500:
            raise ValueError("reason must contain at most 500 characters")
        now = time.time()
        with self._db:
            row = self._active_memory_row(memory_id)
            if row is None:
                return False
            self.memories.repository.forget(
                {**dict(row), "meta": {"scope": row["scope_key"]}},
                {"event_id": "dashboard:forget", "quote": text}, now=now,
            )
        return True
