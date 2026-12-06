from tests.support import config
import asyncio
import re
import tempfile
import time
import unittest
from xml.etree import ElementTree
from dataclasses import replace

from momoi.config.models import EpisodeAnnealingConfig
from momoi.observability.context import current_log_context
from momoi.models import AgentReply, IncomingMessage, ProviderResponse, ToolCall
from momoi.runtime import MomoiDaemon
from momoi.runtime.context.rendering import assemble_main_context
from momoi.runtime.workflows.episode import (
    render_episode_annealing_request,
    render_episode_consolidation_request,
)
from momoi.runtime.workflows.episode import (
    EPISODE_CLASSIFY_TURNS_SPEC,
    EPISODE_SUMMARY_FINISH_SPEC,
)
from momoi.storage import EPISODE_CONSOLIDATION_BATCH_SIZE, EPISODE_CONSOLIDATION_DEFER_TIMEOUT_SECONDS, EPISODE_CONSOLIDATION_PARTIAL_IDLE_SECONDS
from momoi.memory.text import estimate_tokens


def _content_text(content: object) -> str:
    if isinstance(content, list):
        return "".join(str(block.get("text", "")) for block in content if isinstance(block, dict))
    return str(content)


def prompt_section(prompt: object, name: str) -> str:
    text = _content_text(prompt)
    match = re.search(rf"<{name}>\n(.*?)\n</{name}>", text, re.DOTALL)
    if match is None:
        raise AssertionError(f"missing prompt section: {name}")
    return match.group(1)


def annealing_items(prompt: str, section: str, label: str) -> list[dict[str, object]]:
    text = prompt_section(prompt, section)
    if text == "none":
        return []
    blocks = re.split(rf"\n\n(?={label} \d+ \[)", text)
    items: list[dict[str, object]] = []
    for block in blocks:
        item: dict[str, object] = {}
        for key in ("message_id", "turn_id", "ordinal"):
            match = re.search(rf"(?:\[| \| ){key}=([^|\]]+)", block)
            if match is None:
                raise AssertionError(f"missing {key} in {label}")
            item[key] = (
                int(match.group(1))
                if key in {"message_id", "ordinal"}
                else match.group(1).strip()
            )
        exact_label = "QUOTE" if label == "Claim" else "CONTENT"
        content = re.search(
            rf"<exact_{exact_label.lower()}>\n(.*?)\n"
            rf"</exact_{exact_label.lower()}>",
            block,
            re.DOTALL,
        )
        if content is None:
            raise AssertionError(f"missing exact content in {label}")
        item["quote" if label == "Claim" else "content"] = content.group(1)
        items.append(item)
    return items


def workflow_response(
    name: str,
    arguments: dict[str, object],
    *,
    call_id: str = "workflow-call",
    reasoning: str = "",
) -> ProviderResponse:
    call = ToolCall(call_id, name, arguments)
    return ProviderResponse(
        [
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.name,
                "input": call.arguments,
            }
        ],
        [call],
        reasoning=reasoning,
    )


def workflow_calls_response(
    items: list[tuple[str, dict[str, object]]],
) -> ProviderResponse:
    calls = [
        ToolCall(f"workflow-call-{index}", name, arguments)
        for index, (name, arguments) in enumerate(items, 1)
    ]
    return ProviderResponse(
        [
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.name,
                "input": call.arguments,
            }
            for call in calls
        ],
        calls,
    )


def add_turn(daemon: MomoiDaemon, ordinal: int) -> None:
    event_id = f"event-{ordinal}"
    turn_id = f"turn-{ordinal}"
    event = IncomingMessage(event_id, event_id, f"第{ordinal}轮主人消息", ordinal, ordinal)
    daemon.store.add_event(event)
    daemon.store.begin_turn(turn_id, "owner", [event_id])
    daemon.store.commit_turn(
        [event],
        event.text,
        AgentReply([f"第{ordinal}轮桃衣回复"]),
        turn_id=turn_id,
    )
    outbox_id = daemon.store._db.execute(
        "SELECT id FROM outbox WHERE turn_id=?", (turn_id,)
    ).fetchone()["id"]
    daemon.store.mark_sent(int(outbox_id))
    daemon.store.link_turn_to_episode("episode-main", turn_id)


class EpisodeAnnealingTest(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_closes_idle_topics_without_new_owner_turns(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("旧话题", episode_id="idle-topic")
            with daemon.store._db:
                daemon.store._db.execute(
                    "UPDATE conversation_episodes SET created_at=? WHERE id='idle-topic'",
                    (time.time() - 4 * 60 * 60 - 1,),
                )
            daemon._episode_annealing_dirty = False
            daemon._last_owner_activity_at = asyncio.get_running_loop().time()
            stop = asyncio.Event()
            worker = asyncio.create_task(daemon._scheduler_worker(stop))
            try:
                for _ in range(100):
                    if daemon.store.episode("idle-topic")["status"] == "closed":
                        break
                    await asyncio.sleep(0.01)
                self.assertEqual(daemon.store.episode("idle-topic")["status"], "closed")
                self.assertTrue(daemon._episode_annealing_dirty)
            finally:
                stop.set()
                daemon.agenda_changed.set()
                await worker

    async def test_idle_topics_close_after_four_hours_and_become_summarizable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode(
                "等待后续", episode_id="episode-main", open_loops=["仍待确认"]
            )
            add_turn(daemon, 1)
            now = time.time()
            with daemon.store._db:
                daemon.store._db.execute(
                    "UPDATE messages SET created_at=? WHERE turn_id='turn-1'",
                    (now - 4 * 60 * 60,),
                )
            self.assertIsNone(daemon.store.claim_episode_annealing_candidate(6, 1000))
            self.assertEqual(daemon.store.close_idle_episodes(now=now - 1), 0)
            self.assertEqual(daemon.store.close_idle_episodes(now=now), 1)
            episode = daemon.store.episode("episode-main")
            self.assertEqual(episode["status"], "closed")
            self.assertEqual(episode["open_loops"], ["仍待确认"])
            self.assertIsNotNone(daemon.store.claim_episode_annealing_candidate(6, 1000))
            self.assertEqual(daemon.store.close_idle_episodes(now=now + 1), 0)
            daemon.store.release_episode_annealing("episode-main", failed=False)
            add_turn(daemon, 2)
            self.assertEqual(daemon.store.episode("episode-main")["status"], "open")
            self.assertEqual(daemon.store.close_idle_episodes(), 0)

    async def test_idle_closure_handles_closing_topics_and_skips_runtime_archives(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            now = time.time()
            for episode_id in ("closing-topic", "fresh-topic", "runtime-archive"):
                daemon.store.create_episode("测试", episode_id=episode_id)
            with daemon.store._db:
                daemon.store._db.execute(
                    """UPDATE conversation_episodes SET created_at=?, status='closing'
                       WHERE id='closing-topic'""",
                    (now - 4 * 60 * 60,),
                )
                daemon.store._db.execute(
                    """UPDATE conversation_episodes SET created_at=?, archive_kind='heartbeat'
                       WHERE id='runtime-archive'""",
                    (now - 5 * 60 * 60,),
                )
            self.assertEqual(daemon.store.close_idle_episodes(now=now), 1)
            self.assertEqual(daemon.store.episode("closing-topic")["status"], "closed")
            self.assertEqual(daemon.store.episode("fresh-topic")["status"], "open")
            self.assertEqual(daemon.store.episode("runtime-archive")["status"], "open")

    async def test_summary_candidates_exclude_runtime_archives_but_keep_goal_chats(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("骑行提醒", episode_id="episode-main")
            add_turn(daemon, 1)
            add_turn(daemon, 2)
            with daemon.store._db:
                daemon.store._db.execute(
                    "UPDATE turns SET kind='autonomous', workflow_kind='goal' WHERE id='turn-1'"
                )
                daemon.store._db.execute(
                    "UPDATE conversation_episodes SET status='closed' WHERE id='episode-main'"
                )
            self.assertIsNone(daemon.store._runtime_archive_kind("episode-main"))
            claimed = daemon.store.claim_episode_annealing_candidate(6, 1000)
            self.assertEqual(claimed["episode"]["id"], "episode-main")
            daemon.store.release_episode_annealing("episode-main", failed=False)
            with daemon.store._db:
                daemon.store._db.execute(
                    "UPDATE turns SET kind='autonomous', workflow_kind='goal' WHERE id='turn-2'"
                )
            self.assertEqual(daemon.store._runtime_archive_kind("episode-main"), "goal")
            self.assertIsNone(daemon.store.claim_episode_annealing_candidate(6, 1000))
            with daemon.store._db:
                daemon.store._db.execute(
                    "UPDATE turns SET kind='owner', workflow_kind=NULL"
                )
                daemon.store._db.execute(
                    "UPDATE conversation_episodes SET archive_kind='goal' WHERE id='episode-main'"
                )
            self.assertIsNone(daemon.store.claim_episode_annealing_candidate(6, 1000))

    async def test_scheduler_ignores_deferrals_after_eight_hours_without_llm(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.commit_turn(
                [], "expired", AgentReply([]), turn_id="deferred-expired"
            )
            daemon.store.commit_turn(
                [], "fresh", AgentReply([]), turn_id="deferred-fresh"
            )
            now = time.time()
            with daemon.store._db:
                daemon.store._db.executemany(
                    """INSERT INTO episode_consolidation_decisions
                       (turn_id, action, reason, processed_at)
                       VALUES (?, 'deferred', ?, ?)""",
                    [
                        (
                            "deferred-expired",
                            "waiting for context",
                            now - EPISODE_CONSOLIDATION_DEFER_TIMEOUT_SECONDS,
                        ),
                        (
                            "deferred-fresh",
                            "still waiting for context",
                            now - EPISODE_CONSOLIDATION_DEFER_TIMEOUT_SECONDS + 60,
                        ),
                    ],
                )

            stop = asyncio.Event()
            # Keep the owner busy so the scheduler's annealing trigger stays
            # idle; this test only exercises deferral cleanup.
            daemon._last_owner_activity_at = asyncio.get_running_loop().time()
            worker = asyncio.create_task(daemon._scheduler_worker(stop))
            for _ in range(100):
                expired = daemon.store._db.execute(
                    """SELECT action FROM episode_consolidation_decisions
                       WHERE turn_id='deferred-expired'"""
                ).fetchone()
                if expired["action"] == "ignored":
                    break
                await asyncio.sleep(0.01)
            stop.set()
            daemon.agenda_changed.set()
            await worker

            decisions = {
                str(row["turn_id"]): (str(row["action"]), str(row["reason"]))
                for row in daemon.store._db.execute(
                    """SELECT turn_id, action, reason
                       FROM episode_consolidation_decisions"""
                ).fetchall()
            }
            self.assertEqual(
                decisions["deferred-expired"],
                ("ignored", "defer_timeout_8h"),
            )
            self.assertEqual(
                decisions["deferred-fresh"],
                ("deferred", "still waiting for context"),
            )
            self.assertTrue(daemon._episode_annealing_dirty)
            self.assertEqual(
                daemon.store._db.execute(
                    """SELECT COUNT(*) FROM turns
                       WHERE workflow_kind='episode_consolidate'"""
                ).fetchone()[0],
                0,
            )
            daemon.store.close()

    async def test_restart_recovers_interrupted_episode_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = MomoiDaemon(config(directory))
            first.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(first, ordinal)
            candidate = first.store.claim_episode_annealing_candidate(2, 30)
            self.assertIsNotNone(candidate)
            anneal_turn_id = first._turn_id(
                "episode-anneal",
                "episode-main",
                candidate["through_ordinal"],
            )
            consolidate_turn_id = first._turn_id(
                "episode-consolidate", "pending-1", "through:"
            )
            first.store.begin_turn(
                anneal_turn_id,
                "episode_anneal",
                [
                    "episode-anneal:episode-main:"
                    f"{candidate['through_ordinal']}"
                ],
            )
            first.store.begin_turn(
                consolidate_turn_id,
                "episode_consolidate",
                ["episode-consolidate:pending-1"],
            )
            first.store.close()

            recovered = MomoiDaemon(config(directory))

            self.assertIsNone(
                recovered.store.episode("episode-main")["summary_claimed_at"]
            )
            rows = recovered.store._db.execute(
                """SELECT id, state, stage, failure_reason FROM turns
                   WHERE id IN (?, ?) ORDER BY id""",
                (anneal_turn_id, consolidate_turn_id),
            ).fetchall()
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(row["state"], "cancelled")
                self.assertEqual(row["stage"], "cancelled")
                self.assertEqual(
                    row["failure_reason"],
                    "process_restart_interrupted_episode_maintenance",
                )

            self.assertEqual(
                recovered.store.begin_turn(
                    anneal_turn_id,
                    "episode_anneal",
                    [
                        "episode-anneal:episode-main:"
                        f"{candidate['through_ordinal']}"
                    ],
                ),
                "running",
            )
            revived = recovered.store._db.execute(
                "SELECT state, stage, failure_reason FROM turns WHERE id=?",
                (anneal_turn_id,),
            ).fetchone()
            self.assertEqual(revived["state"], "running")
            self.assertEqual(revived["stage"], "started")
            self.assertIsNone(revived["failure_reason"])
            recovered.store.close()

    async def test_busy_owner_skips_consolidation_count(self) -> None:
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon._episode_annealing_dirty = True
            active = asyncio.create_task(asyncio.sleep(60))
            daemon._active_turn = active
            try:
                with patch.object(daemon.store, "episode_consolidation_pending_count") as count:
                    self.assertFalse(daemon._episode_annealing_ready())
                    count.assert_not_called()
            finally:
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)
                daemon.store.close()

    async def test_episode_maintenance_uses_owner_idle_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(
                replace(
                    config(directory),
                    episode_annealing=EpisodeAnnealingConfig(
                        idle_seconds=0.02,
                        max_seconds=1,
                    ),
                )
            )
            loop = asyncio.get_running_loop()
            daemon._last_owner_activity_at = loop.time()
            daemon._episode_annealing_dirty = True

            self.assertFalse(daemon._episode_annealing_ready())
            await asyncio.sleep(0.03)
            self.assertTrue(daemon._episode_annealing_ready())
            daemon.store.close()

    async def test_partial_consolidation_uses_five_minute_idle_timeout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.commit_turn(
                [], "pending", AgentReply([]), turn_id="pending-1"
            )
            loop = asyncio.get_running_loop()
            daemon._last_owner_activity_at = (
                loop.time() - EPISODE_CONSOLIDATION_PARTIAL_IDLE_SECONDS + 0.02
            )
            daemon._episode_annealing_dirty = True

            self.assertFalse(daemon._episode_annealing_ready())
            self.assertEqual(daemon._episode_consolidation_minimum(), 1)
            await asyncio.sleep(0.03)
            self.assertTrue(daemon._episode_annealing_ready())
            daemon.store.close()

    async def test_full_consolidation_batch_uses_owner_idle_timeout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(
                replace(
                    config(directory),
                    episode_annealing=EpisodeAnnealingConfig(
                        idle_seconds=0.02,
                        max_seconds=1,
                    ),
                )
            )
            for ordinal in range(1, 7):
                daemon.store.commit_turn(
                    [],
                    f"pending-{ordinal}",
                    AgentReply([]),
                    turn_id=f"pending-{ordinal}",
                )
            daemon._last_owner_activity_at = asyncio.get_running_loop().time()
            daemon._episode_annealing_dirty = True

            self.assertFalse(daemon._episode_annealing_ready())
            self.assertEqual(
                daemon._episode_consolidation_minimum(),
                EPISODE_CONSOLIDATION_BATCH_SIZE,
            )
            await asyncio.sleep(0.03)
            self.assertTrue(daemon._episode_annealing_ready())
            daemon.store.close()

    async def test_partial_consolidation_is_never_claimed(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.commit_turn(
                [], "pending", AgentReply([]), turn_id="pending-1"
            )
            candidates: list[dict[str, object]] = []

            async def consolidate(candidate: dict[str, object]) -> bool:
                candidates.append(candidate)
                return True

            daemon._consolidate_episode_turns = consolidate  # type: ignore[method-assign]

            self.assertFalse(await daemon._run_episode_annealing_once())
            self.assertEqual(candidates, [])
            daemon.store.close()

    async def test_partial_consolidation_is_claimed_after_partial_timeout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.commit_turn(
                [], "pending", AgentReply([]), turn_id="pending-1"
            )
            candidates: list[dict[str, object]] = []

            async def consolidate(candidate: dict[str, object]) -> bool:
                candidates.append(candidate)
                daemon.store.apply_episode_consolidation(
                    ["pending-1"],
                    [{
                        "action": "ignore",
                        "turn_ids": ["pending-1"],
                        "reason": "test",
                    }],
                    allow_ignore_latest=True,
                )
                return True

            daemon._consolidate_episode_turns = consolidate  # type: ignore[method-assign]

            self.assertFalse(
                await daemon._run_episode_annealing_once(consolidation_minimum=1)
            )
            self.assertEqual(len(candidates), 1)
            self.assertEqual(candidates[0]["turns"][0]["turn_id"], "pending-1")
            daemon.store.close()

    async def test_seventh_consolidation_turn_keeps_worker_awake_for_partial_timeout(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            for ordinal in range(1, EPISODE_CONSOLIDATION_BATCH_SIZE + 2):
                daemon.store.commit_turn(
                    [],
                    f"pending-{ordinal}",
                    AgentReply([]),
                    turn_id=f"pending-{ordinal}",
                )

            async def consolidate(candidate: dict[str, object]) -> bool:
                turn_ids = [str(turn["turn_id"]) for turn in candidate["turns"]]
                daemon.store.apply_episode_consolidation(
                    turn_ids,
                    [{
                        "action": "ignore",
                        "turn_ids": turn_ids,
                        "reason": "test",
                    }],
                    allow_ignore_latest=True,
                )
                return True

            daemon._consolidate_episode_turns = consolidate  # type: ignore[method-assign]

            self.assertTrue(await daemon._run_episode_annealing_once())
            self.assertEqual(daemon.store.episode_consolidation_pending_count(), 1)
            daemon.store.close()

    def test_consolidation_prompt_references_transcript_without_copying_messages(
        self,
    ) -> None:
        prompt = render_episode_consolidation_request(
            {
                "turns": [
                    {
                        "turn_id": "T-1",
                        "timestamp": "updated-at-is-redundant",
                        "messages": [
                            {
                                "id": 91,
                                "turn_id": "turn-1",
                                "role": "user",
                                "content": "今天把项目做完了",
                                "created_at": 123.0,
                                "delivery_state": "received",
                                "timestamp": "2026-08-20T12:00:00+08:00",
                            }
                        ],
                    }
                ],
                "context_turns": [],
                "candidate_episodes": [
                    {
                        "id": "episode-project",
                        "title": "完成项目",
                        "status": "closing",
                        "created_timestamp": "2026-08-19T20:00:00+08:00",
                        "narrative_summary": "老师完成了项目。",
                        "topics": ["项目"],
                        "entities": [],
                        "open_loops": [],
                    }
                ],
            }
        )

        root = ElementTree.fromstring("<request>" + prompt + "</request>")
        self.assertEqual(root.find("pending_turns/turn").attrib, {"id": "T-1"})
        self.assertNotIn("今天把项目做完了", prompt)
        self.assertIsNotNone(root.find("candidate_episodes"))

    def test_annealing_prompt_preserves_exact_quoteable_text(self) -> None:
        raw = '第一行 <tag attr="x"> & \\n\n第二行：不要改空白'
        prompt = render_episode_annealing_request(
            {
                "id": "episode-1",
                "title": "一次讨论",
            },
            [
                {
                    "id": 8,
                    "turn_id": "turn-new",
                    "ordinal": 2,
                    "role": "assistant",
                    "delivery_state": "internal",
                    "timestamp": "2026-08-20T13:00:00+08:00",
                    "content": raw,
                }
            ],
            [{
                "message_id": 7,
                "turn_id": "turn-old",
                "ordinal": 1,
                "role": "user",
                "delivery_state": "received",
                "quote": "原有结论 <保持原样>",
            }],
        )

        self.assertIn("<previous_verified_claims>\nClaim 1", prompt)
        self.assertIn("source=ASSISTANT delivery=internal", prompt)
        self.assertIn(
            "<exact_content>\n"
            + raw
            + "\n</exact_content>",
            prompt,
        )
        self.assertNotIn("&lt;", prompt)
        self.assertNotIn("\\u", prompt)
        self.assertFalse(prompt.startswith("{"))

    async def test_maintenance_timeout_uses_episode_retry_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            app_config = config(directory)
            app_config = replace(
                app_config,
                episode_annealing=replace(
                    app_config.episode_annealing,
                    max_seconds=0.01,
                ),
            )
            daemon = MomoiDaemon(app_config)
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)

            class Provider:
                async def complete(self, *_: object, **__: object) -> ProviderResponse:
                    await asyncio.Event().wait()
                    raise AssertionError("unreachable")

            daemon.provider = Provider()  # type: ignore[assignment]
            with self.assertRaises(TimeoutError):
                await daemon._run_episode_annealing_once()

            episode = daemon.store.episode("episode-main")
            self.assertIsNone(episode["summary_claimed_at"])
            self.assertEqual(episode["summary_failure_count"], 1)
            self.assertIsNotNone(episode["summary_retry_at"])
            maintenance_turn = daemon.store._db.execute(
                """SELECT state, failure_reason FROM turns
                   WHERE source_ids_json LIKE '%episode-anneal:%'"""
            ).fetchone()
            self.assertEqual(maintenance_turn["state"], "cancelled")
            self.assertEqual(maintenance_turn["failure_reason"], "TimeoutError")
            daemon.store.close()

    async def test_cancelled_annealing_releases_claim_without_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)
            started = asyncio.Event()

            class Provider:
                async def complete(self, *_: object, **__: object) -> ProviderResponse:
                    started.set()
                    await asyncio.Event().wait()
                    raise AssertionError("unreachable")

            daemon.provider = Provider()  # type: ignore[assignment]
            task = asyncio.create_task(daemon._anneal_episode_history("turn-5"))
            await started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

            episode = daemon.store.episode("episode-main")
            self.assertIsNone(episode["summary_claimed_at"])
            self.assertEqual(episode["summary_failure_count"], 0)
            self.assertIsNone(episode["summary_retry_at"])
            daemon.store.close()

    async def test_annealing_claims_only_one_bounded_prefix_batch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 11):
                add_turn(daemon, ordinal)

            candidate = daemon.store.claim_episode_annealing_candidate(2, 60)

            self.assertIsNotNone(candidate)
            self.assertEqual(candidate["through_ordinal"], 2)
            self.assertLessEqual(
                sum(
                    estimate_tokens(str(message["content"]))
                    for message in candidate["messages"]
                ),
                60,
            )
            daemon.store.release_episode_annealing("episode-main")
            daemon.store.close()

    async def test_closed_empty_episode_is_eligible_for_summary(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("已经结束的讨论", episode_id="closed-empty")
            event = IncomingMessage("event-1", "event-1", "讨论已经完成", 1, 1)
            daemon.store.add_event(event)
            daemon.store.commit_turn(
                [event],
                event.text,
                AgentReply(["好的"]),
                turn_id="turn-1",
            )
            outbox_id = daemon.store._db.execute(
                "SELECT id FROM outbox WHERE turn_id='turn-1'"
            ).fetchone()["id"]
            daemon.store.mark_sent(int(outbox_id))
            daemon.store.link_turn_to_episode("closed-empty", "turn-1")
            with daemon.store._db:
                daemon.store._db.execute(
                    """UPDATE conversation_episodes
                       SET status='closed', closed_at=updated_at
                       WHERE id='closed-empty'"""
                )

            candidate = daemon.store.claim_episode_annealing_candidate(2, 1000)

            self.assertEqual(candidate["episode"]["id"], "closed-empty")
            self.assertEqual(candidate["through_ordinal"], 1)
            self.assertTrue(candidate["messages"])
            daemon.store.release_episode_annealing("closed-empty", failed=False)
            daemon.store.close()

    async def test_old_episode_prefix_progressively_reuses_raw_evidence(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)

            class Provider:
                prompts: list[str] = []

                async def complete(
                    provider_self,
                    system: object,
                    messages: list[dict[str, object]],
                    tools: list[dict[str, object]],
                    **_: object,
                ) -> ProviderResponse:
                    self.assertEqual(tools, [EPISODE_SUMMARY_FINISH_SPEC])
                    prompt = _content_text(messages[0]["content"])
                    provider_self.prompts.append(prompt)
                    claims = [
                        {
                            name: claim[name]
                            for name in ("message_id", "turn_id", "ordinal", "quote")
                        }
                        for claim in annealing_items(
                            prompt, "previous_verified_claims", "Claim"
                        )
                    ]
                    message = annealing_items(prompt, "new_messages", "Message")[0]
                    claims.append(
                        {
                            "message_id": message["message_id"],
                            "turn_id": message["turn_id"],
                            "ordinal": message["ordinal"],
                            "quote": f"第{message['ordinal']}轮",
                        }
                    )
                    return workflow_response(
                        "episode_summary_finish",
                        {
                            "claims": claims,
                            "narrative_summary": "",
                            "emotional_context": {
                                "owner": "",
                                "assistant": "",
                                "tone": "",
                            },
                            "outcomes": [], "triggers": ["时之笛"], "recall_cues": [],
                        },
                    )

            provider = Provider()
            daemon.provider = provider  # type: ignore[assignment]
            self.assertTrue(await daemon._run_episode_annealing_once())

            episode = daemon.store.episode("episode-main")
            self.assertEqual(episode["summarized_through_ordinal"], 3)
            self.assertNotIn("working_summary", episode)
            self.assertEqual(
                {
                    item["ordinal"]
                    for item in daemon.store.episode_messages(
                        "episode-main", 10000, after_ordinal=3
                    )
                },
                {4, 5},
            )
            maintenance_turn = daemon.store._db.execute(
                """SELECT state, failure_reason FROM turns
                   WHERE source_ids_json LIKE '%episode-anneal:%'"""
            ).fetchone()
            self.assertEqual(
                (maintenance_turn["state"], maintenance_turn["failure_reason"]),
                ("completed", None),
            )
            self.assertEqual(
                {
                    item["ordinal"]
                    for item in annealing_items(
                        provider.prompts[0], "new_messages", "Message"
                    )
                },
                {1, 2, 3},
            )

            retrieval = {
                "episodes": [
                    {
                        "episode_id": "episode-main",
                        "relation": "primary",
                        "unit_ids": ["project"],
                        "is_new": False,
                    }
                ]
            }
            context = assemble_main_context(daemon.store, retrieval, 10000)[
                "episodes"
            ]
            self.assertIn("<summary></summary>", context)
            self.assertNotIn("source OWNER turn=turn-1 ordinal=1", context)
            self.assertNotIn("第4轮主人消息", context)
            self.assertNotIn("第1轮主人消息", context)

            for ordinal in range(6, 10):
                add_turn(daemon, ordinal)
            await daemon._anneal_episode_history("turn-9")
            episode = daemon.store.episode("episode-main")
            self.assertEqual(episode["summarized_through_ordinal"], 7)
            self.assertEqual(
                annealing_items(
                    provider.prompts[1], "previous_verified_claims", "Claim"
                )[0]["quote"],
                "第1轮",
            )
            self.assertEqual(
                {
                    item["ordinal"]
                    for item in daemon.store.episode_messages(
                        "episode-main", 10000, after_ordinal=7
                    )
                },
                {8, 9},
            )
            self.assertEqual(
                daemon.store._db.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                18,
            )
            daemon.store.close()

    async def test_cancelled_range_retries_with_new_turn_and_bounded_backoff(self):
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            self.addCleanup(daemon.store.close)
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)
            candidate = daemon.store.claim_episode_annealing_candidate(2, 10000)
            through = candidate["through_ordinal"]
            original = daemon._turn_id("episode-anneal", "episode-main", through)
            daemon.store.begin_turn(original, "episode_anneal", [f"episode-anneal:episode-main:{through}"])
            daemon.store.cancel_turn(original, reason="WorkflowProtocolError")

            class Provider:
                calls = 0
                async def complete(self, *args, **kwargs):
                    self.calls += 1
                    raise RuntimeError("upstream unavailable")

            provider = Provider()
            daemon.provider = provider
            for attempt in range(1, 4):
                if attempt > 1:
                    with daemon.store._db:
                        daemon.store._db.execute("UPDATE conversation_episodes SET summary_retry_at=0 WHERE id='episode-main'")
                    candidate = daemon.store.claim_episode_annealing_candidate(2, 10000)
                with self.assertRaisesRegex(RuntimeError, "upstream unavailable"):
                    await daemon._anneal_episode_candidate(candidate)
                episode = daemon.store.episode("episode-main")
                self.assertEqual(episode["summary_failure_count"], attempt)
                self.assertIsNone(daemon.store.claim_episode_annealing_candidate(2, 10000))
            self.assertEqual(provider.calls, 3)
            self.assertIsNotNone(episode["summary_abandoned_at"])
            rows = daemon.store._db.execute(
                "SELECT id,state FROM turns WHERE source_ids_json LIKE '%episode-anneal:episode-main:%'"
            ).fetchall()
            self.assertEqual(len(rows), 4)
            self.assertTrue(all(row["state"] == "cancelled" for row in rows))

    async def test_completed_but_claimable_range_backs_off_without_model_call(self):
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            self.addCleanup(daemon.store.close)
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)
            candidate = daemon.store.claim_episode_annealing_candidate(2, 10000)
            turn_id = daemon._turn_id("episode-anneal", "episode-main", candidate["through_ordinal"])
            daemon.store.begin_turn(turn_id, "episode_anneal", ["conflict"])
            daemon.store.complete_background_turn(turn_id)
            self.assertFalse(await daemon._anneal_episode_candidate(candidate))
            self.assertIsNone(daemon.store.claim_episode_annealing_candidate(2, 10000))
            self.assertEqual(daemon.store.episode("episode-main")["summary_failure_count"], 1)

    async def test_failed_annealing_releases_claim_with_backoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)

            class Provider:
                async def complete(self, *_: object, **__: object) -> ProviderResponse:
                    return ProviderResponse([], [])

            daemon.provider = Provider()  # type: ignore[assignment]
            with self.assertRaisesRegex(RuntimeError, "consecutive_thought_round_limit"):
                await daemon._anneal_episode_history("turn-5")
            episode = daemon.store.episode("episode-main")
            self.assertIsNone(episode["summary_claimed_at"])
            self.assertEqual(episode["summary_failure_count"], 1)
            self.assertIsNotNone(episode["summary_retry_at"])
            self.assertEqual(
                daemon.store.next_episode_annealing_retry_at(),
                episode["summary_retry_at"],
            )
            self.assertEqual(episode["summarized_through_ordinal"], 0)
            daemon.store.close()

    async def test_closed_episode_failure_schedules_worker_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("已结束的项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)
            with daemon.store._db:
                daemon.store._db.execute(
                    """UPDATE conversation_episodes SET status='closed'
                       WHERE id='episode-main'"""
                )
            candidate = daemon.store.claim_episode_annealing_candidate(2, 10000)
            self.assertIsNotNone(candidate)

            daemon.store.release_episode_annealing("episode-main")

            episode = daemon.store.episode("episode-main")
            self.assertEqual(
                daemon.store.next_episode_annealing_retry_at(),
                episode["summary_retry_at"],
            )
            daemon.store.close()

    async def test_hallucinated_summary_quote_cannot_replace_working_set(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)

            class Provider:
                async def complete(
                    self,
                    _system: object,
                    messages: list[dict[str, object]],
                    _tools: list[dict[str, object]],
                    **_: object,
                ) -> ProviderResponse:
                    message = annealing_items(
                        _content_text(messages[0]["content"]), "new_messages", "Message"
                    )[0]
                    response = {
                        "claims": [
                            {
                                "message_id": message["message_id"],
                                "turn_id": message["turn_id"],
                                "ordinal": message["ordinal"],
                                "quote": "主人答应了原文里不存在的事情",
                            }
                        ],
                        "narrative_summary": "",
                        "emotional_context": {"owner": "", "assistant": "", "tone": ""},
                        "outcomes": [], "triggers": ["时之笛"], "recall_cues": [],
                    }
                    return workflow_response(
                        "episode_summary_finish",
                        response,
                    )

            daemon.provider = Provider()  # type: ignore[assignment]
            with self.assertRaisesRegex(RuntimeError, "does not match raw history"):
                await daemon._anneal_episode_history("turn-5")
            episode = daemon.store.episode("episode-main")
            self.assertEqual(episode["narrative_summary"], "")
            self.assertEqual(episode["summarized_through_ordinal"], 0)
            self.assertEqual(episode["summary_failure_count"], 1)
            self.assertIsNone(episode["summary_abandoned_at"])
            daemon.store.close()

    async def test_summary_tool_stores_narrative_emotion_and_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            narrative = "主人和桃衣持续讨论长期项目。" * 75
            self.assertGreater(len(narrative), 1000)
            self.assertLessEqual(len(narrative), 1200)
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)

            class Provider:
                async def complete(
                    self,
                    _system: object,
                    messages: list[dict[str, object]],
                    _tools: list[dict[str, object]],
                    **_: object,
                ) -> ProviderResponse:
                    from momoi.llm.telemetry import persist_thinking
                    persist_thinking(daemon.store.record_thinking_call,
                                     reasoning="audit trail", tools=[], model="test")
                    if any(
                        tool["name"] == "episode_cue_admit" for tool in _tools
                    ):
                        return workflow_response(
                            "episode_cue_admit", {"supported_indices": [0]}
                        )
                    message = annealing_items(
                        _content_text(messages[0]["content"]), "new_messages", "Message"
                    )[0]
                    return workflow_response(
                        "episode_summary_finish",
                        {
                            "claims": [
                                {
                                    "message_id": message["message_id"],
                                    "turn_id": message["turn_id"],
                                    "ordinal": message["ordinal"],
                                    "quote": f"第{message['ordinal']}轮",
                                }
                            ],
                            "narrative_summary": narrative,
                            "emotional_context": {
                                "owner": "投入",
                                "assistant": "配合",
                                "tone": "合作",
                            },
                            "outcomes": ["完成一次阶段讨论"],
                            "triggers": ["时之笛"], "recall_cues": [
                                {
                                    "text": "阶段讨论回顾",
                                    "evidence_message_ids": [message["message_id"]],
                                }
                            ],
                        },
                    )

            daemon.provider = Provider()  # type: ignore[assignment]
            self.assertTrue(await daemon._run_episode_annealing_once())
            episode = daemon.store.episode("episode-main")
            self.assertEqual(
                episode["narrative_summary"],
                narrative,
            )
            self.assertEqual(episode["emotional_context"]["tone"], "合作")
            self.assertEqual(episode["outcomes"], ["完成一次阶段讨论"])
            self.assertEqual(episode["recall_cues"], ["阶段讨论回顾"])
            self.assertEqual(episode["triggers"], ["时之笛"])
            timeline = daemon.store.dashboard_thinking(month="all")["items"]
            self.assertEqual(len(timeline), 1)
            self.assertEqual(timeline[0]["stages"], ["episode_anneal", "episode_cue_admit"])
            calls = daemon.store.read_thinking(timeline[0]["turn_id"])["calls"]
            self.assertEqual(len(calls), 2)
            self.assertEqual({call["turn_id"] for call in calls}, {timeline[0]["turn_id"]})
            self.assertEqual(len({call["call_id"] for call in calls}), 2)
            self.assertTrue(all(call["reasoning"] == "audit trail" for call in calls))
            daemon.store.close()

    async def test_third_failure_abandons_episode_and_other_lines_continue(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("卡住的旧线", episode_id="episode-stuck")
            for ordinal in range(1, 6):
                add_named_turn(daemon, "episode-stuck", ordinal, "stuck")

            class Provider:
                async def complete(self, *_: object, **__: object) -> ProviderResponse:
                    return ProviderResponse([], [])

            daemon.provider = Provider()  # type: ignore[assignment]
            for attempt in range(3):
                daemon.store._db.execute(
                    "UPDATE conversation_episodes SET summary_retry_at=0 WHERE id=?",
                    ("episode-stuck",),
                )
                daemon.store._db.commit()
                claimed = daemon.store.claim_episode_annealing_candidate(2, 10000)
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed["episode"]["id"], "episode-stuck")
                with self.assertRaisesRegex(RuntimeError, "consecutive_thought_round_limit"):
                    await daemon._anneal_episode_history(
                        f"turn-stuck-{attempt}",
                        candidate=claimed,
                    )

            daemon.store.create_episode("还能退的线", episode_id="episode-ready")
            for ordinal in range(1, 6):
                add_named_turn(daemon, "episode-ready", ordinal, "ready")

            stuck = daemon.store.episode("episode-stuck")
            self.assertEqual(stuck["summary_failure_count"], 3)
            self.assertIsNotNone(stuck["summary_abandoned_at"])
            self.assertIsNone(stuck["summary_retry_at"])
            self.assertIsNone(
                daemon.store.next_episode_annealing_retry_at()
            )

            claimed = daemon.store.claim_episode_annealing_candidate(2, 10000)
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["episode"]["id"], "episode-ready")
            daemon.store.release_episode_annealing("episode-ready", failed=False)

            add_named_turn(daemon, "episode-stuck", 6, "stuck")
            revived = daemon.store.episode("episode-stuck")
            self.assertIsNone(revived["summary_abandoned_at"])
            self.assertEqual(revived["summary_failure_count"], 0)
            daemon.store.close()

    async def test_deferred_consolidation_does_not_block_anneal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 6):
                add_turn(daemon, ordinal)
            for ordinal in range(1, 7):
                daemon.store.commit_turn(
                    [],
                    f"ping-{ordinal}",
                    AgentReply([]),
                    turn_id=f"pending-{ordinal}",
                )

            class Provider:
                contexts: list[dict[str, object]] = []
                consolidation_round = 0

                async def complete(
                    provider_self,
                    system: object,
                    messages: list[dict[str, object]],
                    _tools: list[dict[str, object]],
                    **_: object,
                ) -> ProviderResponse:
                    provider_self.contexts.append(current_log_context())
                    # Discriminate on the tool surface, not on prompt text: only the
                    # consolidation stage is offered episode_classify_turns.
                    if EPISODE_CLASSIFY_TURNS_SPEC in _tools:
                        provider_self.consolidation_round += 1
                        self.assertEqual(
                            _tools,
                            [EPISODE_CLASSIFY_TURNS_SPEC],
                        )
                        if provider_self.consolidation_round == 2:
                            assistant = messages[-2]["content"]
                            self.assertNotIn(
                                "reasoning",
                                [block.get("type") for block in assistant],
                            )
                            return ProviderResponse([], [])
                        ids = re.findall(
                            r'<turn id="([^"]+)"',
                            prompt_section(
                                _content_text(messages[-1]["content"]), "pending_turns"
                            ),
                            re.MULTILINE,
                        )
                        self.assertEqual(len(ids), 6)
                        response = workflow_calls_response(
                            [
                                (
                                    "episode_classify_turns",
                                    {
                                        "decisions": [
                                            {
                                                "action": "ignore",
                                                "turn_ids": ids[:3],
                                                "reason": "low information",
                                            }
                                        ]
                                    },
                                ),
                                (
                                    "episode_classify_turns",
                                    {
                                        "decisions": [
                                            {
                                                "action": "ignore",
                                                "turn_ids": ids[3:-1],
                                                "reason": "low information",
                                            },
                                            {
                                                "action": "defer",
                                                "turn_ids": [ids[-1]],
                                                "reason": "needs later context",
                                            },
                                        ]
                                    },
                                ),
                            ]
                        )
                        return ProviderResponse(
                            response.content,
                            response.tool_calls,
                            reasoning="split the fixed batch safely",
                        )
                    message = annealing_items(
                        _content_text(messages[0]["content"]), "new_messages", "Message"
                    )[0]
                    return workflow_response(
                        "episode_summary_finish",
                        {
                            "claims": [
                                {
                                    "message_id": message["message_id"],
                                    "turn_id": message["turn_id"],
                                    "ordinal": message["ordinal"],
                                    "quote": f"第{message['ordinal']}轮",
                                }
                            ],
                            "narrative_summary": "项目讨论仍在继续。",
                            "emotional_context": {
                                "owner": "",
                                "assistant": "",
                                "tone": "",
                            },
                            "outcomes": [], "triggers": ["时之笛"], "recall_cues": [],
                        },
                    )

            provider = Provider()
            daemon.provider = provider  # type: ignore[assignment]
            self.assertTrue(await daemon._run_episode_annealing_once())
            self.assertEqual(
                [context["stage"] for context in provider.contexts],
                ["episode_consolidate", "episode_consolidate", "episode_anneal"],
            )
            self.assertTrue(
                all(context.get("turn_id") for context in provider.contexts)
            )
            self.assertTrue(
                all(context.get("call_id") for context in provider.contexts)
            )
            self.assertEqual(
                daemon.store._db.execute(
                    """SELECT action FROM episode_consolidation_decisions
                       WHERE turn_id='pending-6'"""
                ).fetchone()["action"],
                "deferred",
            )
            self.assertIsNone(daemon.store.claim_episode_consolidation_candidate())
            self.assertEqual(
                daemon.store.episode("episode-main")["narrative_summary"],
                "项目讨论仍在继续。",
            )
            daemon.store.close()

    async def test_consolidation_allows_any_number_of_valid_tool_rounds(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            for ordinal in range(1, 7):
                daemon.store.commit_turn(
                    [],
                    f"pending-{ordinal}",
                    AgentReply([]),
                    turn_id=f"pending-{ordinal}",
                )
            candidate = daemon.store.claim_episode_consolidation_candidate()
            self.assertIsNotNone(candidate)
            turn_ids = [str(turn["turn_id"]) for turn in candidate["turns"]]
            calls = 0

            class Provider:
                async def complete(
                    self,
                    _system: object,
                    _messages: object,
                    tools: list[dict[str, object]],
                    **kwargs: object,
                ) -> ProviderResponse:
                    nonlocal calls
                    calls += 1
                    assert tools == [EPISODE_CLASSIFY_TURNS_SPEC]
                    assert kwargs["require_tool"] is False
                    if calls == 7:
                        return ProviderResponse([], [])
                    action = "defer" if calls == 6 else "ignore"
                    return workflow_response(
                        "episode_classify_turns",
                        {
                            "decisions": [
                                {
                                    "action": action,
                                    "turn_ids": [f"T-{calls}"],
                                    "reason": "bounded test decision",
                                }
                            ]
                        },
                        call_id=f"classify-{calls}",
                    )

            daemon.provider = Provider()  # type: ignore[assignment]
            self.assertTrue(await daemon._consolidate_episode_turns(candidate))
            self.assertEqual(calls, 7)
            self.assertEqual(
                daemon.store.episode_consolidation_remaining(turn_ids), []
            )
            daemon.store.close()

    async def test_redeferred_turn_is_reconsolidated_with_a_fresh_turn(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            add_turn(daemon, 1)
            daemon.store.commit_turn([], "好 我去喝水", AgentReply([]), turn_id="pending-1")

            class Provider:
                def __init__(self) -> None:
                    self.rounds = 0

                async def complete(
                    self,
                    system: object,
                    messages: list[dict[str, object]],
                    _tools: list[dict[str, object]],
                    **_: object,
                ) -> ProviderResponse:
                    self.rounds += 1
                    if self.rounds % 2 == 1:
                        ids = re.findall(
                            r'<turn id="([^"]+)"',
                            prompt_section(
                                _content_text(messages[-1]["content"]), "pending_turns"
                            ),
                            re.MULTILINE,
                        )
                        return workflow_calls_response([
                            (
                                "episode_classify_turns",
                                {
                                    "decisions": [
                                        {
                                            "action": "defer",
                                            "turn_ids": ids,
                                            "reason": "等待更多语境",
                                        }
                                    ]
                                },
                            ),
                        ])
                    return ProviderResponse([], [])

            provider = Provider()
            daemon.provider = provider  # type: ignore[assignment]

            candidate = daemon.store.claim_episode_consolidation_candidate(minimum=1)
            self.assertIsNotNone(candidate)
            self.assertTrue(await daemon._consolidate_episode_turns(candidate))
            first_id = daemon.store._db.execute(
                "SELECT id FROM turns WHERE workflow_kind='episode_consolidate'"
            ).fetchone()["id"]

            # A newer completed owner Turn re-eligible the deferred one without
            # changing the consolidation context, so the deterministic id would
            # collide without decision marks in the seed.
            daemon.store.begin_turn("later-1", "owner", [])
            daemon.store.complete_background_turn("later-1")

            candidate = daemon.store.claim_episode_consolidation_candidate(minimum=1)
            self.assertIsNotNone(candidate)
            self.assertTrue(await daemon._consolidate_episode_turns(candidate))
            turn_ids = {
                row["id"]
                for row in daemon.store._db.execute(
                    "SELECT id FROM turns WHERE workflow_kind='episode_consolidate'"
                ).fetchall()
            }
            self.assertEqual(len(turn_ids), 2)
            self.assertIn(first_id, turn_ids)
            self.assertEqual(provider.rounds, 4)
            daemon.store.close()

    def test_content_starved_retry_episode_dismisses_its_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            daemon = MomoiDaemon(config(directory))
            daemon.store.create_episode("长期项目", episode_id="episode-main")
            for ordinal in range(1, 4):
                add_turn(daemon, ordinal)
            with daemon.store._db:
                daemon.store._db.execute(
                    """UPDATE conversation_episodes
                       SET summarized_through_ordinal=1, summary_failure_count=1,
                           summary_retry_at=?
                       WHERE id='episode-main'""",
                    (time.time() - 100,),
                )
            # Two new ordinals stay within the raw tail: nothing worth
            # summarizing, so the past failure retry is moot.
            self.assertIsNone(daemon.store.claim_episode_annealing_candidate(2, 10000))
            episode = daemon.store.episode("episode-main")
            self.assertIsNone(episode["summary_retry_at"])
            self.assertEqual(episode["summary_failure_count"], 1)
            self.assertIsNone(daemon.store.next_episode_annealing_retry_at())
            daemon.store.close()


def add_named_turn(
    daemon: MomoiDaemon, episode_id: str, ordinal: int, prefix: str
) -> None:
    event_id = f"{prefix}-event-{ordinal}"
    turn_id = f"{prefix}-turn-{ordinal}"
    event = IncomingMessage(
        event_id, event_id, f"{prefix}第{ordinal}轮主人消息", ordinal, ordinal
    )
    daemon.store.add_event(event)
    daemon.store.begin_turn(turn_id, "owner", [event_id])
    daemon.store.commit_turn(
        [event],
        event.text,
        AgentReply([f"{prefix}第{ordinal}轮桃衣回复"]),
        turn_id=turn_id,
    )
    outbox_id = daemon.store._db.execute(
        "SELECT id FROM outbox WHERE turn_id=?", (turn_id,)
    ).fetchone()["id"]
    daemon.store.mark_sent(int(outbox_id))
    daemon.store.link_turn_to_episode(episode_id, turn_id)


def test_archive_dialogue_preserves_speech_ids_and_delivery_without_tool_replay():
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo
    from momoi.runtime.transcript.maintenance import maintenance_dialogue
    from datetime import datetime

    store = SimpleNamespace(
        timezone=ZoneInfo("Asia/Shanghai"),
        context_timestamp=lambda value: datetime.fromtimestamp(value, ZoneInfo("Asia/Shanghai")).isoformat(),
    )
    rows = [
        {"id": 1, "turn_id": "a", "role": "user", "content": "A & B", "created_at": 1},
        {"id": 2, "turn_id": "a", "role": "assistant", "content": "reply", "created_at": 2,
         "delivery_state": "uncertain"},
        {"id": 3, "turn_id": "b", "role": "user", "content": "follow-up", "created_at": 3},
    ]
    messages, labels = maintenance_dialogue(store, rows, ["a", "b", "silent"])
    assert len(messages) == 1
    assert labels == {"a": "T-1", "b": "T-2", "silent": "T-3"}
    text = messages[0]["content"]
    assert 'message_id="1"' in text and "OWNER: A &amp; B" in text
    assert 'delivery="uncertain"' in text and "ASSISTANT: reply" in text
    assert '<turn id="T-3" evidence="none" />' in text
    assert text.index("A &amp; B") < text.index("reply") < text.index("follow-up")
    assert "tool_use" not in text


def test_summary_citation_follows_quote_to_its_unique_message():
    with tempfile.TemporaryDirectory() as directory:
        daemon = MomoiDaemon(config(directory))
        try:
            daemon.store.create_episode("话题", episode_id="episode-main")
            add_turn(daemon, 1)
            add_turn(daemon, 2)
            rows = daemon.store._db.execute(
                """SELECT m.id, m.turn_id, et.ordinal, m.content FROM messages AS m
                   JOIN episode_turns AS et ON et.turn_id=m.turn_id ORDER BY m.id"""
            ).fetchall()
            target = next(row for row in rows if row["content"] == "第2轮主人消息")
            wrong = next(row for row in rows if row["id"] == target["id"] - 1)
            claims = [{"message_id": wrong["id"], "turn_id": wrong["turn_id"],
                       "ordinal": wrong["ordinal"], "quote": "第2轮主人消息"}]
            cues = [{"text": "第二轮", "evidence_message_ids": [wrong["id"]]}]
            claims, cues = daemon.store.resolve_episode_summary_citations(
                "episode-main", 2, claims, cues
            )
            assert claims[0]["message_id"] == target["id"]
            assert claims[0]["turn_id"] == target["turn_id"]
            assert cues[0]["evidence_message_ids"] == [target["id"]]
            assert daemon.store.validate_episode_summary_claims("episode-main", 2, claims)
            unchanged, _ = daemon.store.resolve_episode_summary_citations(
                "episode-main", 2, [{**claims[0], "quote": "原文没有"}], []
            )
            assert unchanged[0]["quote"] == "原文没有"
        finally:
            daemon.store.close()


def test_annealing_truncates_single_oversized_turn_and_advances_watermark():
    with tempfile.TemporaryDirectory() as directory:
        daemon = MomoiDaemon(config(directory))
        try:
            daemon.store.create_episode("超大回合话题", episode_id="episode-big")
            # Turn 1: short user prompt + oversized assistant reply exceeding budget.
            huge_reply = "关键结论前缀。" + ("超长日志正文内容" * 300)
            event = IncomingMessage("ev-big-1", "ev-big-1", "请总结这份日志", 1, 1)
            daemon.store.add_event(event)
            daemon.store.begin_turn("turn-big-1", "owner", ["ev-big-1"])
            daemon.store.commit_turn(
                [event],
                event.text,
                AgentReply([huge_reply]),
                turn_id="turn-big-1",
            )
            outbox_id = daemon.store._db.execute(
                "SELECT id FROM outbox WHERE turn_id='turn-big-1'"
            ).fetchone()["id"]
            daemon.store.mark_sent(int(outbox_id))
            daemon.store.link_turn_to_episode("episode-big", "turn-big-1")
            for ordinal in range(2, 7):
                add_named_turn(daemon, "episode-big", ordinal, "after")

            raw_budget = 120
            candidate = daemon.store.claim_episode_annealing_candidate(2, raw_budget)
            assert candidate is not None
            assert candidate["through_ordinal"] == 1
            messages = candidate["messages"]
            assert len(messages) == 2
            assert (
                sum(estimate_tokens(str(msg["content"])) for msg in messages)
                <= raw_budget
            )
            # Short user message stays intact; oversized assistant message is truncated.
            user_msg = next(msg for msg in messages if msg["role"] == "user")
            assistant_msg = next(msg for msg in messages if msg["role"] == "assistant")
            assert user_msg["content"] == "请总结这份日志"
            assert not user_msg.get("truncated")
            assert assistant_msg.get("truncated") is True
            assert str(assistant_msg["content"]).startswith("关键结论前缀。")
            assert str(assistant_msg["content"]).endswith("…[truncated]")

            rendered = render_episode_annealing_request(
                candidate["episode"], messages, candidate["evidence"]
            )
            assert "truncated=true" in rendered

            # Quoting from the preserved verbatim prefix validates against raw DB content
            # and advances summarized_through_ordinal so subsequent turns can anneal.
            daemon.store.finish_episode_annealing(
                "episode-big",
                int(candidate["through_ordinal"]),
                [
                    {
                        "message_id": assistant_msg["id"],
                        "turn_id": assistant_msg["turn_id"],
                        "ordinal": assistant_msg["ordinal"],
                        "quote": "关键结论前缀。",
                    }
                ],
                narrative_summary="总结了首轮超大日志。",
                outcomes=["首轮已完成退火"],
                triggers=["超大回合日志"],
            )
            assert daemon.store.episode("episode-big")["summarized_through_ordinal"] == 1

            next_candidate = daemon.store.claim_episode_annealing_candidate(2, raw_budget)
            assert next_candidate is not None
            assert next_candidate["through_ordinal"] >= 2
            daemon.store.release_episode_annealing("episode-big", failed=False)
        finally:
            daemon.store.close()


def test_annealing_single_oversized_turn_tiny_budget_keeps_verbatim_prefix():
    with tempfile.TemporaryDirectory() as directory:
        daemon = MomoiDaemon(config(directory))
        try:
            daemon.store.create_episode("极小预算", episode_id="episode-tiny")
            event = IncomingMessage("ev-1", "ev-1", "ABCDEFGHIJKLMNOPQRST", 1, 1)
            daemon.store.add_event(event)
            daemon.store.begin_turn("turn-1", "owner", ["ev-1"])
            daemon.store.commit_turn(
                [event], event.text, AgentReply([]), turn_id="turn-1"
            )
            daemon.store.link_turn_to_episode("episode-tiny", "turn-1")
            with daemon.store._db:
                daemon.store._db.execute(
                    "UPDATE conversation_episodes SET status='closed' WHERE id='episode-tiny'"
                )
            # Budget=5 equals marker width of "…[truncated]"; must still keep verbatim chars.
            candidate = daemon.store.claim_episode_annealing_candidate(2, 5)
            assert candidate is not None
            assert candidate["through_ordinal"] == 1
            content = str(candidate["messages"][0]["content"])
            assert content and content != "…[truncated]"
            assert "ABCDEFGHIJKLMNOPQRST".startswith(content)
            assert estimate_tokens(content) <= 5
            daemon.store.release_episode_annealing("episode-tiny", failed=False)
        finally:
            daemon.store.close()


def test_maintenance_dialogue_enforces_token_budget_with_valid_xml_and_priority():
    from datetime import datetime
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo
    from momoi.runtime.transcript.maintenance import maintenance_dialogue

    store = SimpleNamespace(
        timezone=ZoneInfo("Asia/Shanghai"),
        context_timestamp=lambda value: datetime.fromtimestamp(
            value, ZoneInfo("Asia/Shanghai")
        ).isoformat(),
    )
    rows = [
        {
            "id": 1,
            "turn_id": "pending-1",
            "role": "user",
            "content": "短待归类消息 A & B <tag>",
            "created_at": 1,
        },
        {
            "id": 2,
            "turn_id": "pending-2",
            "role": "assistant",
            "content": ("待归类长回复 & <xml> " * 200),
            "created_at": 2,
            "delivery_state": "delivered",
        },
        {
            "id": 3,
            "turn_id": "ctx-1",
            "role": "user",
            "content": ("后续上下文超长消息 & <tag> " * 400),
            "created_at": 3,
        },
    ]
    budget = 220
    messages, labels = maintenance_dialogue(
        store,
        rows,
        ["pending-1", "pending-2", "ctx-1", "silent"],
        token_budget=budget,
        priority_turn_ids=["pending-1", "pending-2"],
    )
    assert set(labels) == {"pending-1", "pending-2", "ctx-1", "silent"}
    text = messages[0]["content"]
    assert estimate_tokens(text) <= budget
    # Must parse as valid XML (no split entities such as "&am").
    root = ElementTree.fromstring(text)
    assert root.tag == "conversation_history"
    # Short priority turn stays completely intact.
    assert "短待归类消息 A &amp; B &lt;tag&gt;" in text
    assert "…[truncated]" in text

    # Extreme tiny budget drops trailing secondary shells first and stays valid XML.
    tiny_messages, tiny_labels = maintenance_dialogue(
        store,
        rows,
        ["pending-1", "pending-2", "ctx-1"],
        token_budget=40,
        priority_turn_ids=["pending-1", "pending-2"],
    )
    assert set(tiny_labels) == {"pending-1", "pending-2", "ctx-1"}
    tiny_text = tiny_messages[0]["content"]
    assert estimate_tokens(tiny_text) <= 40
    assert ElementTree.fromstring(tiny_text).tag == "conversation_history"


def test_episode_consolidation_respects_context_budget_with_preserve_transcript():
    from momoi.runtime.agent.context_window import (
        _estimate_context_tokens,
        context_compaction_tokens,
    )

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(
                config(directory),
                max_input_tokens=8000,
                context_compaction_ratio=0.8,
            )
            daemon = MomoiDaemon(cfg)
            try:
                for index in range(1, 4):
                    event_id = f"oversize-ev-{index}"
                    turn_id = f"oversize-turn-{index}"
                    huge_user = f"第{index}轮讨论话题 & <detail> " + ("超长输入文本内容" * 400)
                    huge_reply = f"第{index}轮回复摘要 & <reply> " + ("超长模型回复内容" * 400)
                    event = IncomingMessage(event_id, event_id, huge_user, index, index)
                    daemon.store.add_event(event)
                    daemon.store.begin_turn(turn_id, "owner", [event_id])
                    daemon.store.commit_turn(
                        [event],
                        event.text,
                        AgentReply([huge_reply]),
                        turn_id=turn_id,
                    )
                    outbox_id = daemon.store._db.execute(
                        "SELECT id FROM outbox WHERE turn_id=?", (turn_id,)
                    ).fetchone()["id"]
                    daemon.store.mark_sent(int(outbox_id))

                captured: list[dict[str, object]] = []

                class Provider:
                    def __init__(self) -> None:
                        self.rounds = 0

                    async def complete(
                        self,
                        system,
                        messages,
                        tools,
                        *,
                        require_tool: bool = False,
                        required_tool: str | None = None,
                    ):
                        self.rounds += 1
                        if self.rounds == 1:
                            captured.append(
                                {
                                    "system": system,
                                    "messages": messages,
                                    "tools": tools,
                                }
                            )
                            return workflow_response(
                                "episode_classify_turns",
                                {
                                    "decisions": [
                                        {
                                            "turn_ids": ["T-1", "T-2", "T-3"],
                                            "action": "new",
                                            "key": "budget-topic",
                                            "title": "超大批次归类话题",
                                            "topics": ["预算保护"],
                                            "entities": [],
                                            "open_loops": [],
                                        }
                                    ]
                                },
                            )
                        return ProviderResponse(
                            [{"type": "text", "text": "done"}],
                            [],
                        )

                daemon.provider = Provider()  # type: ignore[assignment]
                candidate = daemon.store.claim_episode_consolidation_candidate(minimum=1)
                assert candidate is not None
                assert await daemon._consolidate_episode_turns(candidate)
                assert len(captured) == 1
                req = captured[0]
                estimated = _estimate_context_tokens(
                    req["system"], req["messages"], req["tools"]
                )
                assert estimated <= context_compaction_tokens(daemon.config)
                assert estimated <= daemon.config.max_input_tokens
                dialogue_xml = _content_text(req["messages"][0]["content"])
                assert ElementTree.fromstring(dialogue_xml).tag == "conversation_history"
                assert "…[truncated]" in dialogue_xml
            finally:
                daemon.store.close()

    asyncio.run(_run())
