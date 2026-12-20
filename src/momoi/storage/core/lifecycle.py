import time
import json

from .schema import initialize_schema
from ..conversation.turns import EPISODE_MAINTENANCE_RESTART_REASON
from .turn_workflow import turn_workflow_kind_sql


BASELINE_MOOD_STATE = "平静"
BASELINE_MOOD_INTENSITY = 0.35
BASELINE_MOOD_CAUSE = "平静休息中"
DEFAULT_ACTIVITY = ""


class LifecycleStore:
    def _migrate_qq_channel_name(self) -> None:
        self._db.execute(
            "UPDATE events SET kind = 'onebot' || substr(kind, 7) WHERE kind LIKE 'napcat.%'"
        )
        self._db.execute(
            "UPDATE outbox SET target_channel = 'onebot' WHERE target_channel = 'napcat'"
        )
        self._db.execute(
            """UPDATE events SET payload_json = replace(payload_json, '"channel":"napcat"', '"channel":"onebot"')
               WHERE instr(payload_json, '"channel":"napcat"') > 0"""
        )
        self._db.execute(
            """UPDATE events SET payload_json = replace(payload_json, '"channel": "napcat"', '"channel": "onebot"')
               WHERE instr(payload_json, '"channel": "napcat"') > 0"""
        )

    def _initialize_database(self) -> None:
        initialize_schema(self._db)
        self._migrate_qq_channel_name()
        now = time.time()
        self._normalize_goal_schedules(now)
        self._db.execute(
            """INSERT OR IGNORE INTO self_state
               (id, mood_state, mood_intensity, mood_cause, mood_updated_at,
                activity, activity_since, updated_at)
               VALUES (1, ?, ?, ?, ?, ?, ?, ?)""",
            (
                BASELINE_MOOD_STATE,
                BASELINE_MOOD_INTENSITY,
                BASELINE_MOOD_CAUSE,
                now,
                DEFAULT_ACTIVITY,
                now,
                now,
            ),
        )
        self._db.execute("UPDATE goals SET review_claimed_at=NULL")
        self._db.execute(
            "UPDATE notifications SET claimed_at=NULL WHERE state='pending'"
        )
        self._supersede_heartbeat_contacts(
            ("heartbeat.chat",),
            "process_restart_invalidated_ephemeral_contact",
            now,
        )
        self._db.execute(
            """UPDATE self_state SET heartbeat_claimed_at=NULL,
               heartbeat_claim_kind=NULL WHERE id=1"""
        )
        self._db.execute(
            "UPDATE reflections SET state='pending', claimed_at=NULL "
            "WHERE state='running'"
        )
        self._db.execute(
            "UPDATE weekly_reflections SET state='pending', claimed_at=NULL WHERE state='running'"
        )
        self._db.execute(
            "UPDATE memory_verification_runs SET state='pending', claimed_at=NULL WHERE state='running'"
        )
        self._db.execute(
            "UPDATE conversation_episodes SET summary_claimed_at=NULL"
        )
        self._db.execute("UPDATE episode_relation_jobs SET claimed_at=NULL")
        self._db.execute(
            "UPDATE episode_memory_maintenance SET claimed_at=NULL, batch_id=NULL WHERE claimed_at IS NOT NULL"
        )
        episode_workflow = turn_workflow_kind_sql("turns")
        self._db.execute(
            f"""UPDATE turns SET state='cancelled', stage='cancelled',
               failure_reason=?, updated_at=?
               WHERE kind='autonomous' AND state='running'
                 AND external_effect_started=0
                 AND {episode_workflow} IN (
                   'episode_consolidate', 'episode_anneal', 'episode_relation', 'episode_memory_maintenance'
                 )""",
            (EPISODE_MAINTENANCE_RESTART_REASON, now),
        )
        self._compact_memory_access(now)
        self.memory_index_queue.recover_encoding()
        self._db.commit()
    
    def _recover_outbox(self) -> None:
        recovered = self._db.execute(
            "SELECT id FROM outbox WHERE state='sending'"
        ).fetchall()
        self._db.execute(
            """UPDATE outbox
               SET state='ambiguous', possible_duplicate=1, next_attempt_at=0
               WHERE state='sending' AND (attempts < 2 OR dedupe_key LIKE 'webhook-video:%')"""
        )
        self._db.execute(
            """UPDATE outbox SET state='failed', possible_duplicate=1
               WHERE state='sending' AND attempts >= 2 AND dedupe_key NOT LIKE 'webhook-video:%'"""
        )
        for row in recovered:
            outbox_id = int(row["id"])
            state = self._db.execute(
                "SELECT state FROM outbox WHERE id=?", (outbox_id,)
            ).fetchone()["state"]
            self._sync_outbox_message(outbox_id, str(state))
        self._db.commit()
    
    def _recover_webhooks(self) -> None:
        now = time.time()
        with self._db:
            videos = self._db.execute(
                """SELECT run_id, step_index, state, result_json FROM webhook_steps
                   WHERE kind='video' AND state IN ('queued', 'running')"""
            ).fetchall()
            for row in videos:
                result = json.loads(row["result_json"])
                if result.get("status") in {"recorded", "record_failed", "reviewing"}:
                    continue
                # An event's live footage cannot be recovered by opening it later.
                path = self.webhook_media_directory / f"{row['run_id']}.part.mp4"
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                final_path = self.webhook_media_directory / f"{row['run_id']}.mp4"
                if final_path.is_file():
                    result["path"] = str(final_path)
                result["status"] = "failed"
                self._db.execute(
                    """UPDATE webhook_steps SET state='failed',
                       error='recording_interrupted', completed_at=?, result_json=?
                       WHERE run_id=? AND step_index=?""",
                    (now, json.dumps(result), row["run_id"], row["step_index"]),
                )
            running_execs = self._db.execute(
                "SELECT run_id, step_index FROM webhook_steps WHERE kind='exec' AND state='running'"
            ).fetchall()
            for row in running_execs:
                self._db.execute(
                    """UPDATE webhook_steps SET state='ambiguous',
                       error='process_interrupted', completed_at=?
                       WHERE run_id=? AND step_index=?""",
                    (now, row["run_id"], row["step_index"]),
                )
                self._db.execute(
                    """UPDATE webhook_runs SET state='ambiguous',
                       error='process_interrupted', updated_at=? WHERE id=?""",
                    (now, row["run_id"]),
                )
            self._db.execute(
                "UPDATE webhook_steps SET state='queued', started_at=NULL WHERE kind='message' AND state='running'"
            )
            self._db.execute(
                """UPDATE webhook_runs SET state='queued', updated_at=?
                   WHERE state='running' AND id NOT IN (
                       SELECT run_id FROM webhook_steps WHERE state='ambiguous'
                   )""",
                (now,),
            )
            for row in self._db.execute(
                "SELECT DISTINCT run_id FROM webhook_steps WHERE kind='video'"
            ).fetchall():
                self._refresh_webhook_video_run(str(row["run_id"]))
