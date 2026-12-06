"""Bounded protocol repair for semantic selection; data validation stays strict."""
import asyncio

from ..integrations.request_context import model_request, prompt_cache_key_for_stage
from ..observability.context import log_context, new_trace_id


from ..memory.retrieval.rerank import SelectionProtocolError


async def select_structured(provider, system, messages, spec, parse, *, timeout, thinking_effort="low", stage=None):
    async def run():
        conversation = list(messages)
        for attempt in range(2):
            # This selection is a distinct model call nested in an Owner turn.
            # Keep the inherited turn id, but never reuse the Owner call id:
            # the thinking store keys calls by call_id and would otherwise
            # overwrite the Owner's preceding reasoning.
            with log_context(
                stage=stage,
                call_id=new_trace_id(),
            ), model_request(
                thinking_effort=thinking_effort,
                prompt_cache_key=prompt_cache_key_for_stage(stage),
            ):
                response = await provider.complete(
                    system, conversation, [spec], required_tool=spec["name"],
                )
            try:
                if len(response.tool_calls) != 1 or response.tool_calls[0].name != spec["name"]:
                    raise SelectionProtocolError("exactly one selection tool response required")
                return parse(response.tool_calls[0].arguments), attempt + 1
            except SelectionProtocolError as error:
                if attempt:
                    raise
                conversation.append({"role": "user", "content": (
                    "Runtime protocol correction: " + str(error) + ". "
                    "Submit the complete result using only " + spec["name"] +
                    ". Copy local references from the supplied data; do not return plain text."
                )})
        raise AssertionError("unreachable selection state")
    return await asyncio.wait_for(run(), timeout=timeout)
