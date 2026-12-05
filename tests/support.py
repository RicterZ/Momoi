from pathlib import Path
from types import SimpleNamespace
from typing import Any

from momoi.models import ProviderResponse, ToolCall
from momoi.observability.context import current_log_context
from momoi.runtime.tool_contracts.context import RECALL_TOOL_SPEC


def recall_response(units: int = 1) -> ProviderResponse:
    call = ToolCall(
        "submit-context",
        RECALL_TOOL_SPEC["name"],
        {"semantic": [f"test owner intent {_index}" for _index in range(max(1, units))],
         "keyword": ["test owner intent"]},
    )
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
    )


class ContextAwareProvider:
    """Answer the Owner Turn's opening context decision, then delegate.

    Owner Turns must submit a recall decision before acting, so a fake provider
    that goes straight to send_bubbles would spend its first rounds being
    refused. This keeps that protocol out of every individual test.
    """

    def __init__(self, delegate: object) -> None:
        self.delegate = delegate
        self.recalled_turns: set[str] = set()

    @property
    def config(self) -> object:
        return getattr(self.delegate, "config", SimpleNamespace(api_format="anthropic"))

    async def complete(
        self,
        system: object,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **kwargs: object,
    ) -> ProviderResponse:
        names = {str(spec.get("name") or "") for spec in tools or []}
        context = current_log_context()
        turn_id = str(context.get("turn_id", ""))
        if (RECALL_TOOL_SPEC["name"] in names and context.get("stage") in {"owner", "subagent_report"}
                and turn_id not in self.recalled_turns):
            self.recalled_turns.add(turn_id)
            return recall_response()
        return await self.delegate.complete(  # type: ignore[attr-defined,no-any-return]
            system, messages, tools, **kwargs
        )


def with_owner_recall(provider: object) -> ContextAwareProvider:
    return ContextAwareProvider(provider)


def provider_catalog(config):
    """Build the catalog used by runtime tests from explicit adapter options."""
    from dataclasses import asdict
    from pathlib import Path
    from momoi.integrations.configuration import ProviderCatalog, ProviderBinding

    options = asdict(config)
    adapter = options.pop("api_format")
    return ProviderCatalog(
        Path("providers.yaml"),
        {
            "llm": ProviderBinding("chat", adapter, True, options),
        },
    )


def write_app_config(path, value):
    """Write a main config and the default provider fixture for app-only tests."""
    import json

    path.write_text(json.dumps(value))
    catalog = path.parent / "providers.yaml"
    if not catalog.exists():
        catalog.write_text("""version: 1
services:
  chat:
    adapter: anthropic
    base_url: https://example.com
bindings:
  llm:
    service: chat
    options:
      api_key: key
      model: model
""")


def seed_memory(store, event, *, key, content, kind='preference', activation='recall', expires_at=None):
    """Insert an effective memory fixture, independent of foreground request tools."""
    import time
    now = time.time()
    with store._db:
        cursor = store._db.execute(
            """INSERT INTO memories(kind,key,content,activation,authority,source_event_id,
               evidence_quote,created_at,updated_at,expires_at)
               VALUES (?,?,?,?,'owner',?,?,?,?,?)""",
            (kind,key,content,activation,event.event_id,event.text,now,now,expires_at),
        )
        store.memories.repository.add_evidence(cursor.lastrowid,event.event_id,event.text,now)
    return cursor.lastrowid


def reply_call(identifier, *, bubbles=None, text=None, mode="text", channel=None):
    """Script a Planner dispatch with separately generated speech for delivery tests."""
    import json
    content = bubbles if bubbles is not None else [text]
    speech = [value for value in content if isinstance(value, str) ]
    attachments = [value for value in content if value not in speech]
    arguments = {"intent": json.dumps(speech, ensure_ascii=False), "tone_guidance": "自然回应", "mode": mode}
    if channel:
        arguments["channel"] = channel
    if attachments:
        arguments["attachments"] = attachments
    return ToolCall(identifier, "reply", arguments)


def install_scripted_replyer(daemon):
    """Stub expression and delivery acknowledgement; keep queue/writeback real."""
    import json
    from unittest.mock import AsyncMock

    async def generate(call, request):
        return json.loads(call.arguments["intent"])

    daemon.tool_batch.replyer.generate = AsyncMock(side_effect=generate)
    stub_reply_delivery_wait(daemon)


def stub_reply_delivery_wait(daemon):
    """Queue-focused tests have no network worker; synchronous delivery has separate integration coverage."""
    from unittest.mock import AsyncMock
    daemon.bubble_delivery.wait_reply = AsyncMock(side_effect=daemon.store.committed_reply)


def config(directory, *, max_tokens: int = 100, **overrides):
    from momoi.channel.onebot import OneBotConfig
    from momoi.config.models import AppConfig
    from momoi.integrations.models import LLMConfig

    values = {
        "providers": provider_catalog(LLMConfig("http://127.0.0.1", "test", "test", max_tokens, 0, 1, 0)),
        "channel": OneBotConfig("ws://127.0.0.1", "20000", 1, 60, 30, 30, 20),
        "system_prompt": "test",
        "transcript_turns_min": 4,
        "transcript_turns_max": 4,
        "episode_unsummarized_tail_turns": 2,
        "memory_results": 2,
        "database": Path(directory) / "momoi.sqlite3",
        "log_level": "INFO",
    }
    values.update(overrides)
    return AppConfig(**values)
