from dataclasses import replace
import logging

from ...channel import Channel
from ...models import AgentReply, TurnDraft
from ...observability.events import log_event
from ..agent import TurnExecutionSpec
from ..agent.replyer import reply_rhythm_hint
from ..context.current_state import pack_current_turn_context
from ..turn_support import (
    SUBAGENT_REPORT_PROMPT_PATH,
    SUBAGENT_REPORT_SYSTEM_PROMPT,
    WEBHOOK_PROMPT_PATH,
    WEBHOOK_SYSTEM_PROMPT,
    live_prompt as _live_prompt,
)

logger = logging.getLogger("momoi.runtime.turns")


class WebhookWorkflow:
    async def _complete_webhook_turn(
        self, prompt: str, turn_id: str, channel: Channel | None = None,
        *, parent_turn_id: str | None = None,
    ) -> AgentReply:
        scoped_memories, gate_stats = self.store.gated_scoped_memory_context("webhook", prompt)
        if gate_stats["total"]:
            log_event(
                logger,
                logging.INFO,
                "scoped_memory_gated",
                stage="webhook",
                turn_id=turn_id,
                scope="webhook",
                **gate_stats,
            )
        return await self._complete_event_turn(
            "webhook", prompt, turn_id, channel, parent_turn_id=parent_turn_id,
            contract_prompt=(WEBHOOK_PROMPT_PATH, WEBHOOK_SYSTEM_PROMPT),
            task_section="current_webhook_task",
            scoped_memories=scoped_memories,
        )

    async def _complete_subagent_report_turn(
        self, prompt: str, turn_id: str, channel: Channel | None = None,
        *, parent_turn_id: str | None = None, heartbeat_turn_id: str = "",
    ) -> AgentReply:
        required = frozenset({"heartbeat_activity"}) if heartbeat_turn_id else frozenset()
        return await self._complete_event_turn(
            "subagent_report", prompt, turn_id, channel, parent_turn_id=parent_turn_id,
            contract_prompt=(SUBAGENT_REPORT_PROMPT_PATH, SUBAGENT_REPORT_SYSTEM_PROMPT),
            task_section="worker_report",
            scoped_memories="",
            required_before_end=required,
        )

    async def _complete_event_turn(
        self, stage: str, prompt: str, turn_id: str, channel: Channel | None,
        *, parent_turn_id: str | None, contract_prompt: tuple, task_section: str,
        scoped_memories: str, required_before_end: frozenset[str] = frozenset(),
    ) -> AgentReply:
        channel = channel or self.channel
        state = self.store.begin_turn(turn_id, stage, [turn_id], parent_turn_id=parent_turn_id)
        if state in {"completed", "cancelled", "needs_reconciliation"}:
            raise RuntimeError(f"{stage} turn is {state}")
        shared = self.shared_turn_context(turn_id)
        recent_events = self.recent_message_refs(shared, "event", "E")
        def build_input():
            return pack_current_turn_context(
                self.store, stage,
                ("scoped_memories", scoped_memories),
                ("workflow_contract", _live_prompt(*contract_prompt)),
                (task_section, "\n".join(filter(None, (prompt, self.owner_idle_gap(shared))))),
                ("reply_rhythm", reply_rhythm_hint(self.store, channel.name)),
                self.self_state_section(),
                ("recent_events", recent_events),
            )

        current_input = build_input()
        system = self._system(planner=True)
        messages = self.autonomous_turn_messages(shared, current_input)
        draft = TurnDraft()
        reply = await self._run_tool_loop(
            system,
            messages,
            self.tool_surface.conversation_specs(),
            [],
            draft,
            execution=TurnExecutionSpec(
                stage,
                permitted_tools=self.tool_surface.permitted_names(stage) | required_before_end,
                required_before_end=required_before_end,
            ),
            source_event_id=turn_id,
            turn_id=turn_id,
            delivery_channel=channel,
        )
        if not isinstance(reply, AgentReply):
            raise RuntimeError(f"{stage} Turn ended without completing")
        return replace(
            reply, memory_access=draft.memory_access,
            heartbeat_activity=draft.heartbeat_activity, goals=dict(draft.goals),
        )
