import asyncio
import logging
import uuid
from typing import Any

from ....observability.events import log_event
from ....models import ToolCall
from .cue_verifier import verify_episode_cues
from ....storage import EPISODE_CONSOLIDATION_BATCH_SIZE
from ....memory.text import estimate_tokens
from ...agent import AgentWorkflow
from ...turn_support import EPISODE_SUMMARY_SYSTEM_PROMPT
from .contracts import EPISODE_SUMMARY_FINISH_SPEC
from .rendering import render_episode_annealing_request

logger = logging.getLogger(__name__)


class EpisodeAnnealingWorkflow:
    async def _run_episode_annealing_once(
        self,
        *,
        consolidation_minimum: int = EPISODE_CONSOLIDATION_BATCH_SIZE,
    ) -> bool:
        pending_count = self.store.episode_consolidation_pending_count()
        log_event(
            logger,
            logging.DEBUG,
            "episode_maintenance_selection",
            stage="episode_anneal",
            consolidation_minimum=consolidation_minimum,
            consolidation_pending=pending_count,
        )
        consolidation = self.store.claim_episode_consolidation_candidate(
            minimum=consolidation_minimum
        )
        if consolidation is not None:
            log_event(
                logger,
                logging.DEBUG,
                "episode_consolidation_selected",
                stage="episode_consolidate",
                turns=len(consolidation.get("turns") or []),
                context_turns=len(consolidation.get("context_turns") or []),
            )
            archived = await self._consolidate_episode_turns(consolidation)
            if archived and self.store.episode_consolidation_pending_count() > 0:
                return True
        candidate = self.store.claim_episode_annealing_candidate(
            self.config.episode_unsummarized_tail_turns, self._episode_raw_token_budget()
        )
        if candidate is None:
            if self.config.episode_annealing.relations_enabled:
                return await self._run_episode_relation_once()
            log_event(
                logger,
                logging.DEBUG,
                "episode_maintenance_no_candidate",
                stage="episode_anneal",
                consolidation_pending=self.store.episode_consolidation_pending_count(),
            )
            return False
        return await self._anneal_episode_candidate(candidate)

    async def _anneal_episode_candidate(self, candidate: dict[str, Any]) -> bool:
        episode = candidate["episode"]
        episode_id = str(episode["id"])
        through_ordinal = int(candidate["through_ordinal"])
        log_event(
            logger,
            logging.DEBUG,
            "episode_anneal_selected",
            stage="episode_anneal",
            episode_id=episode_id,
            through_ordinal=through_ordinal,
        )
        turn_id = self._turn_id("episode-anneal", episode_id, through_ordinal)
        state = self.store.begin_turn(
            turn_id,
            "episode_anneal",
            [f"episode-anneal:{episode_id}:{through_ordinal}"],
        )
        if state == "cancelled":
            # The range identifies the work, not an execution attempt. Preserve
            # the failed/cancelled turn and give an eligible retry its own audit.
            previous_turn_id = turn_id
            turn_id = self._turn_id("episode-anneal", episode_id, through_ordinal, uuid.uuid4().hex)
            state = self.store.begin_turn(
                turn_id, "episode_anneal",
                [f"episode-anneal:{episode_id}:{through_ordinal}"],
            )
            log_event(logger, logging.INFO, "episode_anneal_retry_started",
                      stage="episode_anneal", episode_id=episode_id,
                      turn_id=turn_id, previous_turn_id=previous_turn_id,
                      through_ordinal=through_ordinal)
        if state != "running":
            # A completed range should no longer be claimable. Do not silently
            # release it into an immediate re-selection loop or advance evidence.
            self.store.release_episode_annealing(episode_id, failed=True)
            log_event(logger, logging.WARNING, "episode_anneal_state_conflict",
                      stage="episode_anneal", episode_id=episode_id,
                      turn_id=turn_id, state=state, through_ordinal=through_ordinal)
            return False
        try:
            completed = await self._anneal_episode_history(
                turn_id,
                candidate=candidate,
                max_seconds=self.config.episode_annealing.max_seconds,
            )
        except asyncio.CancelledError:
            self.store.cancel_turn(turn_id, reason="episode_anneal_interrupted")
            raise
        except Exception as error:
            self.store.cancel_turn(turn_id, reason=type(error).__name__)
            raise
        if completed:
            self.store.complete_background_turn(turn_id)
        return completed

    async def _anneal_episode_history(
        self,
        turn_id: str,
        *,
        candidate: dict[str, object] | None = None,
        max_seconds: float | None = None,
    ) -> bool:
        candidate = candidate or self.store.claim_episode_annealing_candidate(
            self.config.episode_unsummarized_tail_turns, self._episode_raw_token_budget()
        )
        if candidate is None:
            return False
        episode = candidate["episode"]
        episode_id = str(episode["id"])
        user_prompt = render_episode_annealing_request(
            episode, candidate["messages"], candidate["evidence"],
            trigger_blacklist=self.config.trigger_blacklist,
        )
        request = [{"role": "user", "content": user_prompt}]
        workflow_complete = False
        workflow_result: dict[str, object] | None = None

        async def execute_tool(call: ToolCall) -> dict[str, Any]:
            nonlocal workflow_complete, workflow_result
            try:
                raw_claims, raw_cues = self.store.resolve_episode_summary_citations(
                    episode_id, int(candidate["through_ordinal"]),
                    call.arguments.get("claims", []), call.arguments.get("recall_cues"),
                )
                claims = self.store.validate_episode_summary_claims(
                    episode_id, int(candidate["through_ordinal"]), raw_claims,
                )
                cues = await verify_episode_cues(
                    self.provider, raw_cues, claims,
                )
                narrative_summary = self.store.finish_episode_annealing(
                    episode_id,
                    int(candidate["through_ordinal"]),
                    raw_claims,
                    narrative_summary=str(
                        call.arguments.get("narrative_summary") or ""
                    ),
                    emotional_context=call.arguments.get("emotional_context"),
                    outcomes=call.arguments.get("outcomes"),
                    recall_cues=cues,
                    triggers=call.arguments.get("triggers"),
                    trigger_blacklist=self.config.trigger_blacklist,
                )
            except (TypeError, ValueError) as error:
                return {
                    "ok": False,
                    "error": "invalid_episode_summary",
                    "message": str(error),
                }
            log_event(logger, logging.INFO, "episode_cues_archived",
                      stage="episode_anneal", episode_id=episode_id,
                      cue_count=len(cues), cues=cues)
            workflow_complete = True
            workflow_result = {
                "ok": True,
                "narrative_summary": narrative_summary,
            }
            return {
                "ok": True,
                "state": "completed",
                "summary_tokens": estimate_tokens(narrative_summary),
            }

        workflow = AgentWorkflow(
            stage="episode_anneal",
            tool_names=frozenset({"episode_summary_finish"}),
            execute_tool=execute_tool,
            is_complete=lambda: workflow_complete,
            completion_result=lambda: workflow_result,
            no_tool_correction=(
                "[Trusted runtime protocol error. Plain assistant text is not stored. "
                "Call episode_summary_finish with the complete evidence-backed result.]"
            ),
        )
        try:
            completion = self._run_agent_workflow(
                EPISODE_SUMMARY_SYSTEM_PROMPT,
                request,
                [EPISODE_SUMMARY_FINISH_SPEC],
                turn_id=turn_id,
                workflow=workflow,
            )
            result = (
                await asyncio.wait_for(completion, timeout=max_seconds)
                if max_seconds is not None
                else await completion
            )
            if not isinstance(result, dict) or not workflow_complete:
                raise RuntimeError("episode summary ended before completion")
            narrative_summary = str(result.get("narrative_summary") or "")
            log_event(
                logger,
                logging.DEBUG,
                "episode_anneal_complete",
                stage="episode_anneal",
                turn_id=turn_id,
                episode_id=episode_id,
                through_ordinal=candidate["through_ordinal"],
                summary_tokens=estimate_tokens(narrative_summary),
            )
            return True
        except asyncio.CancelledError:
            self.store.release_episode_annealing(episode_id, failed=False)
            raise
        except Exception:
            self.store.release_episode_annealing(episode_id)
            raise
