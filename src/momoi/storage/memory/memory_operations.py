"""Durable owner-memory requests; only private review writes effective memories."""

import json
import time

from ...models import IncomingMessage, TurnDraft
from ...memory import MemoryPlan
from ...memory.storage.transactions import transaction

MEMORY_OPERATION_MAX_ATTEMPTS = 5


class MemoryOperationStore:
    def _queue_memory_operations(
        self,
        source_turn_id: str,
        draft: TurnDraft | None,
        events: list[IncomingMessage],
        now: float,
    ) -> None:
        if draft is None or not draft.memory_operations:
            return
        evidence = {event.event_id: event for event in events}
        for operation in draft.memory_operations:
            event = evidence.get(operation["event_id"])
            if event is None or operation["evidence"] not in event.text:
                raise ValueError("memory_operation_evidence_changed")
        self._db.execute(
            """INSERT OR IGNORE INTO memory_operation_batches
               (id, operations_json, context_json, conversation_json, events_json, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                source_turn_id,
                json.dumps(draft.memory_operations, ensure_ascii=False),
                json.dumps(list(draft.memory_context.values()), ensure_ascii=False),
                json.dumps(draft.memory_conversation, ensure_ascii=False),
                json.dumps([vars(event) for event in events], ensure_ascii=False),
                now,
                now,
            ),
        )

    def memory_operation_execution_evidence(self, source_turn_id):
        """Only actual native journal receipts may establish practice verification."""
        from ..episode.execution_evidence import eligible, bounded_result

        evidence = {}
        for turn_id in (source_turn_id, *self._candidate_worker_turns(source_turn_id)):
            rows = self._db.execute(
                """SELECT payload_json FROM turn_journal WHERE turn_id=?
                   AND item_type='assistant_exchange' AND trust='runtime' ORDER BY sequence DESC LIMIT 40""",
                (turn_id,),
            ).fetchall()
            for row in reversed(rows):
                exchange = eligible(json.loads(row["payload_json"]))
                for tool in (exchange or {}).get("tools", []):
                    result = tool["result"]
                    if (tool["name"] == "memory_operation" or not tool["arguments_complete"]
                            or not isinstance(result, dict) or result.get("ok") is not True
                            or result.get("error") or result.get("ambiguous")
                            or result.get("exit_code", 0) != 0
                            or result.get("state") in {"accepted", "pending", "queued", "running"}):
                        continue
                    identifier = f"execution:{turn_id}:{tool['call_id']}"
                    evidence[identifier] = json.dumps(
                        {"tool": tool["name"], "arguments": bounded_result(tool["arguments"]),
                         "result": bounded_result(result)}, ensure_ascii=False)
        return evidence

    def _candidate_worker_turns(self, operation_id):
        """Worker turns observed by the reflection candidate this operation admits."""
        row = self._db.execute(
            "SELECT events_json FROM reflection_candidates WHERE memory_operation_id=?", (operation_id,)
        ).fetchone()
        if row is None:
            return []
        sources = (source for event in json.loads(row["events_json"]) for source in event["sources"])
        return list(dict.fromkeys(source.removeprefix("worker:") for source in sources if source.startswith("worker:")))

    def memory_operation_evidence_records(
        self, evidence: dict[str, str]
    ) -> list[dict[str, object]]:
        records = []
        for event_id, content in evidence.items():
            row = self._db.execute(
                "SELECT content, occurred_at, received_at FROM events WHERE id=?", (event_id,)
            ).fetchone()
            if row is None and event_id.startswith("dashboard:memory:"):
                row = self._db.execute(
                    """SELECT quote AS content, created_at AS occurred_at, created_at AS received_at
                       FROM memory_evidence WHERE source_event_id=? AND quote=? LIMIT 1""",
                    (event_id, content),
                ).fetchone()
            if row is None and event_id.startswith('dashboard:reflection:'):
                # The persisted batch is the immutable authenticated Dashboard submission.
                row = self._db.execute(
                    """SELECT json_extract(events_json,'$[0].text') AS content,
                              created_at AS occurred_at, created_at AS received_at
                       FROM memory_operation_batches WHERE id=?
                       AND json_extract(events_json,'$[0].event_id')=?""",
                    (event_id, event_id),
                ).fetchone()
            if row:
                records.append(
                    {
                        "event_id": event_id,
                        "content": row["content"],
                        "occurred_at": self.context_timestamp(row["occurred_at"]),
                        "occurred_at_unix": row["occurred_at"],
                        "received_at": row["received_at"],
                    }
                )
        return records

    def next_memory_operation_due_at(self) -> float | None:
        row = self._db.execute(
            """SELECT state,retry_at FROM memory_operation_batches
               WHERE state IN ('pending','running')
               ORDER BY sequence LIMIT 1"""
        ).fetchone()
        # Ready work is already enqueued; only a future retry needs a timer.
        return (
            float(row["retry_at"])
            if row and row["state"] == "pending" and row["retry_at"] > time.time()
            else None
        )

    def pending_memory_operation(self) -> str | None:
        row = self._db.execute(
            """SELECT id,state,retry_at FROM memory_operation_batches
               WHERE state IN ('pending','running')
               ORDER BY sequence LIMIT 1"""
        ).fetchone()
        return (
            str(row["id"])
            if row and row["state"] == "pending" and row["retry_at"] <= time.time()
            else None
        )

    def recover_memory_operations(self) -> None:
        now = time.time()
        with self._db:
            self._db.execute(
                """UPDATE turns SET state='cancelled', stage='cancelled',
                   failure_reason='process_restart', updated_at=?
                   WHERE workflow_kind='memory_operation' AND state='running'""",
                (now,),
            )
            self._db.execute(
                "UPDATE memory_operation_batches SET state='pending', retry_at=0 WHERE state='running'"
            )

    def claim_memory_operation(self, batch_id: str) -> dict[str, object] | None:
        now = time.time()
        with self._db:
            if self.pending_memory_operation() != batch_id:
                return None
            # `attempts` counts claims and names the attempt's Turn; the retry
            # bound reads `failures`, so an interruption cannot spend it.
            cursor = self._db.execute(
                """UPDATE memory_operation_batches SET state='running', attempts=attempts+1,
                   error=NULL, updated_at=? WHERE id=? AND state='pending' AND retry_at<=?""",
                (now, batch_id, now),
            )
            if cursor.rowcount != 1:
                return None
            row = dict(
                self._db.execute(
                    "SELECT * FROM memory_operation_batches WHERE id=?", (batch_id,)
                ).fetchone()
            )
            turn_id = f"memory-operation:{batch_id}:{row['attempts']}"
            self._db.execute(
                """INSERT INTO turns (id,kind,workflow_kind,source_ids_json,state,started_at,updated_at)
                   VALUES (?,'autonomous','memory_operation',?,'running',?,?)""",
                (turn_id, json.dumps([batch_id]), now, now),
            )
        return {
            **row,
            "turn_id": turn_id,
            **{
                key: json.loads(row[key + "_json"])
                for key in ("operations", "context", "conversation", "events")
            },
        }

    def release_memory_operation(
        self, batch_id: str, turn_id: str, error: str, *, interrupted: bool = False
    ) -> None:
        now = time.time()
        with self._db:
            row = self._db.execute(
                "SELECT attempts, failures FROM memory_operation_batches "
                "WHERE id=? AND state='running'",
                (batch_id,),
            ).fetchone()
            if row is None:
                return
            # An interruption (restart or cancellation) is not a failure of the
            # batch: it returns to the queue without consuming the retry budget.
            # Only a reported error counts, and a deterministic failure (e.g. a
            # malformed request) cannot be retried into success, so the bound
            # stops it.
            failures = int(row["failures"]) + (0 if interrupted else 1)
            if not interrupted and failures >= MEMORY_OPERATION_MAX_ATTEMPTS:
                self._db.execute(
                    """UPDATE memory_operation_batches
                       SET state='failed', failures=?, error=?, updated_at=? WHERE id=?""",
                    (failures, error[:500], now, batch_id),
                )
            else:
                self._db.execute(
                    """UPDATE memory_operation_batches SET state='pending', failures=?,
                       error=?, retry_at=?, updated_at=?
                       WHERE id=? AND state='running'""",
                    (
                        failures,
                        error[:500],
                        now if interrupted else now + 300,
                        now,
                        batch_id,
                    ),
                )
            self._db.execute(
                """UPDATE turns SET state='cancelled',stage='cancelled',failure_reason=?,updated_at=?
                   WHERE id=? AND state='running'""",
                (error[:500], now, turn_id),
            )

    def validate_memory_scopes(self, requests, decisions):
        allowed = {"", "heartbeat", "webhook", "worker"}
        allowed.update("goal:" + row[0] for row in self._db.execute("SELECT id FROM goals"))
        scopes = [request["scope"] for request in requests if "scope" in request]
        for item in decisions:
            if isinstance(item, dict) and item.get("action") == "write":
                written = [item["memory"]] if "memory" in item else list(item.get("memories") or [])
                scopes.extend(mem.get("meta", {}).get("scope", "") for mem in written if isinstance(mem, dict))
        if any(not isinstance(scope, str) or scope not in allowed for scope in scopes):
            raise ValueError("memory scope must identify a supplied Momoi workflow")

    def apply_memory_operation(
        self,
        batch: dict[str, object],
        plan: MemoryPlan,
    ) -> None:
        now = time.time()
        with transaction(self._db):
            state = self._db.execute(
                "SELECT state FROM memory_operation_batches WHERE id=?", (batch["id"],)
            ).fetchone()
            if state is None or state["state"] != "running":
                raise ValueError("memory_operation_not_running")
            payload = plan.payload()
            decisions = plan.decisions
            if payload["requests"] != batch["operations"]:
                raise ValueError("memory_operation_plan_mismatch")
            # Reauthenticate both owner citations and native execution receipts at commit.
            records = {row["event_id"]: row for row in self.memory_operation_evidence_records(payload["evidence"])}
            executions = self.memory_operation_execution_evidence(batch["id"])
            for event_id, text in payload["evidence"].items():
                if event_id.startswith("execution:"):
                    if executions.get(event_id) != text or event_id in payload["evidence_times"]:
                        raise ValueError("memory_operation_evidence_changed")
                    continue
                row = records.get(event_id)
                if (row is None or text != row["content"]
                        or (event_id in payload["evidence_times"]
                            and payload["evidence_times"][event_id] != row["received_at"])):
                    raise ValueError("memory_operation_evidence_changed")
            self.validate_memory_scopes(payload["requests"], plan.decisions)
            result = self.memories.apply(plan, operation_id="owner-memory:" + str(batch["id"]))
            candidate = self._db.execute(
                "SELECT id FROM reflection_candidates WHERE memory_operation_id=? AND state='active'",
                (batch['id'],),
            ).fetchone()
            if candidate:
                decision = result['decisions'][0]
                memory_ids = decision['memory_ids'] if decision['action'] in ('write', 'noop') else []
                self._db.execute(
                    "UPDATE reflection_candidates SET state=?,memory_id=?,updated_at=? WHERE id=?",
                    ('admitted' if memory_ids else 'active', memory_ids[0] if memory_ids else None,
                     now, candidate['id']),
                )
            self._db.execute(
                """UPDATE memory_operation_batches SET state='completed',result_json=?,error=NULL,updated_at=? WHERE id=?""",
                (json.dumps(decisions, ensure_ascii=False), now, batch["id"]),
            )
            self._append_turn_journal(
                str(batch["turn_id"]),
                "memory_operation_result",
                {"decisions": decisions},
                visibility="internal",
                trust="runtime",
                created_at=now,
            )
            self._db.execute(
                "UPDATE turns SET state='completed',stage='completed',updated_at=? WHERE id=?",
                (now, batch["turn_id"]),
            )
