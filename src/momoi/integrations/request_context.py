"""Request-scoped model options, independent of providers and runtime stages."""

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

THINKING_EFFORTS = ("off", "low", "medium", "high", "xhigh", "max")
PLANNER_CACHE_STAGES = frozenset({"owner", "heartbeat", "webhook", "subagent_report", "goal"})

_THINKING_EFFORT: ContextVar[str | None] = ContextVar("thinking_effort", default=None)
_PROMPT_CACHE_KEY: ContextVar[str | None] = ContextVar("prompt_cache_key", default=None)


def prompt_cache_key_for_stage(stage: str | None) -> str | None:
    """Map runtime stages that share a prompt prefix onto one stable cache key."""
    if not stage:
        return None
    if stage in PLANNER_CACHE_STAGES:
        return "momoi:planner"
    if stage == "subagent":
        return "momoi:worker"
    return f"momoi:{stage}"[:64]


@contextmanager
def model_request(
    *, thinking_effort: str | None = None, prompt_cache_key: str | None = None
) -> Iterator[None]:
    """Scope request-level options to one call, including tasks spawned within it."""
    effort_token = _THINKING_EFFORT.set(thinking_effort or None)
    cache_token = _PROMPT_CACHE_KEY.set(prompt_cache_key or None)
    try:
        yield
    finally:
        _PROMPT_CACHE_KEY.reset(cache_token)
        _THINKING_EFFORT.reset(effort_token)


def requested_thinking_effort(default: str = "") -> str:
    """Providers encode this resolved value into their own wire format."""
    return _THINKING_EFFORT.get() or default


def requested_prompt_cache_key() -> str | None:
    """Stable routing key for providers that support prompt_cache_key."""
    return _PROMPT_CACHE_KEY.get()
