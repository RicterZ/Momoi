import copy
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ...observability.context import log_context, new_trace_id
from ...models import ProviderResponse, TurnDraft
from ...integrations.request_context import model_request, prompt_cache_key_for_stage
from ...memory.text import estimate_tokens
from ..turn_support import place_moving_cache_breakpoint
from .context_window import ContextWindow
from .protocol import owner_request_messages


Complete = Callable[
    [
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        bool,
        str | None,
    ],
    Awaitable[ProviderResponse],
]
SystemPolicy = Callable[
    [list[dict[str, Any]], list[dict[str, Any]]], list[dict[str, Any]]
]


@dataclass(frozen=True)
class ModelRoundResult:
    response: ProviderResponse
    request_tools: list[dict[str, Any]]
    call_id: str
    history_messages: int
    request_system: list[dict[str, Any]]
    request_messages: list[dict[str, Any]]


class ModelRoundRunner:
    """Build, execute, and account for one provider request."""

    def __init__(
        self, context_window: ContextWindow, store: Any,
        *, thinking_stages: dict[str, str] | None = None,
    ):
        self.context_window = context_window
        self.store = store
        self.thinking_stages = dict(thinking_stages or {})

    async def run(
        self,
        system: list[dict[str, Any]],
        messages: list[dict[str, Any]],
        request_tools: list[dict[str, Any]],
        *,
        complete: Complete,
        system_policy: SystemPolicy | None,
        authority: str,
        require_tool: bool,
        required_tool: str | None,
        history_messages: int,
        stage: str,
        turn_id: str,
        round_number: int,
        channel: str,
        goal_id: str | None,
        preserve_transcript: bool = False,
        draft: TurnDraft | None = None,
    ) -> ModelRoundResult:
        request_system = (
            system_policy(system, request_tools)
            if system_policy is not None
            else system
        )
        call_id = new_trace_id()
        with log_context(
            stage=stage,
            turn_id=turn_id,
            call_id=call_id,
            round=round_number,
            channel=channel,
            goal_id=goal_id,
        ), model_request(
            thinking_effort=self.thinking_stages.get(stage, "low" if stage in {"episode_memory_maintenance", "worker_review", "memory_verification"} else None),
            prompt_cache_key=prompt_cache_key_for_stage(stage),
        ):
            if not preserve_transcript:
                history_messages = self.context_window.fit(
                    request_system,
                    messages,
                    request_tools,
                    history_messages,
                )
            place_moving_cache_breakpoint(messages, start_index=history_messages)
            request_messages = (
                owner_request_messages(messages)
                if authority == "owner"
                else messages
            )
            # Workers use a round limit, not cumulative time or token budgets.
            # Context fitting above still protects the input window.
            if stage != "subagent":
                self.context_window.check_budget(
                    turn_id, request_system, request_messages, request_tools
                )
            if draft is not None:
                for message in messages:
                    snapshot = message.get("_memory_snapshot", {})
                    if snapshot.get("access_generation"):
                        draft.record_memory_access(
                            "always", snapshot["access_ids"],
                            event_key=snapshot["access_generation"],
                        )
            response = await complete(
                request_system,
                request_messages,
                request_tools,
                require_tool,
                required_tool,
            )

        metrics = response.usage or {}
        input_tokens = int(
            metrics.get(
                "input",
                estimate_tokens(
                    json.dumps(
                        {
                            "system": request_system,
                            "messages": request_messages,
                            "tools": request_tools,
                        },
                        ensure_ascii=False,
                        default=str,
                    )
                ),
            )
        )
        output_tokens = int(
            metrics.get(
                "output",
                estimate_tokens(
                    json.dumps(response.content, ensure_ascii=False, default=str)
                ),
            )
        )
        self.store.record_turn_usage(turn_id, input_tokens, output_tokens)
        return ModelRoundResult(
            request_system=request_system,
            request_messages=copy.deepcopy(request_messages),
            response=response,
            request_tools=request_tools,
            call_id=call_id,
            history_messages=history_messages,
        )
