import asyncio
import logging
import os
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ..tools.agenda import AgendaTools
from ..integrations.contracts.tts import TTSProvider
from ..integrations.registry import ServiceRegistry
from ..tools.builtin import BuiltinTools
from ..channel import (
    Channel,
    create_channel,
)
from ..config.models import AppConfig
from ..observability.events import log_event
from ..tools.memory import MemoryTools
from ..mcp.manager import MCPManager
from ..models import AgentReply, IncomingMessage
from .retrieval.service import SemanticRecallService
from ..storage import Store
from ..webhooks.service import WebhookService
from .jobs import AutonomousJob
from .interruptions import TurnInterruptionRouter
from .agent.result_store import ToolResultStore
from .agent.context_window import ContextWindow
from .agent.delivery import BubbleDelivery, DeliveryPolicy
from .agent.model_round import ModelRoundRunner
from .agent.tool_batch import ToolBatchExecutor
from .agent.tool_executor import ToolExecutor, artifact_root, tool_result_root
from .agent.tool_surface import ToolSurface
from .acp import AcpClient, sync_dsh_skills_link, write_dsh_mcp_overlay
from .dispatch import AgentWorker, CommandRouter, OutboxWorker, Scheduler
from .turns import TurnRunner
from .workflows.owner import OwnerUpdateController

logger = logging.getLogger(__name__)


class MomoiDaemon(
    CommandRouter,
    AgentWorker,
    Scheduler,
    OutboxWorker,
    TurnRunner,
    TurnInterruptionRouter,
):
    def __init__(
        self,
        config: AppConfig,
        channel: Channel | None = None,
        tts_provider: TTSProvider | None = None,
    ) -> None:
        self.store = None
        try:
            self._compose(config, channel, tts_provider)
        except BaseException:
            if self.store is not None:
                self.store.close()
            raise

    def _compose(self, config, channel, tts_provider):
        if not config.providers.enabled("llm"):
            raise ValueError("runtime requires an enabled LLM")
        heartbeat_path = config.heartbeat_prompt_path
        if config.heartbeat.enabled and (
            heartbeat_path is None or not heartbeat_path.is_file()
        ):
            log_event(
                logger,
                logging.WARNING,
                "heartbeat_disabled_missing_prompt",
                heartbeat_prompt_path=str(heartbeat_path or ""),
                reason="HEARTBEAT.md 不存在，已停用自主心跳",
            )
            config = replace(config, heartbeat=replace(config.heartbeat, enabled=False))
        self.config = config
        self.ready = asyncio.Event()
        self._loaded_workspace_prompts: dict[str, str] = {}
        self.daemon_policy = config.policies.daemon
        artifact_root(config).mkdir(parents=True, exist_ok=True)
        self.tool_results = ToolResultStore(
            tool_result_root(config),
            retention_days=config.tool_result_retention_days,
        )
        self.store = Store(
            config.database,
            config.workspace,
            thinking=config.thinking,
            timezone=config.timezone,
        )
        self.services = ServiceRegistry(
            config.providers,
            dump_dir=config.workspace / "llm-dumps" if config.workspace else None,
            semantic_policy=config.policies.semantic,
            overrides={"tts": tts_provider} if tts_provider is not None else {},
            image_prompt_path=config.soul_prompt_path.parent / "IMAGE_RECOGNITION.md" if config.soul_prompt_path else None,
        )
        self.semantic_recall = SemanticRecallService(
            self.store,
            self.services.embedding_config,
            policy=config.policies.semantic,
            client=self.services.embedding,
        )
        self.semantic_recall.start()
        self.memory = self.store.memories
        self.memory.repository.always_token_budget = config.memory.always_token_budget
        accounting = self.services.billing.accounting
        self.store.set_usage_accounting(accounting)
        legacy_pricing = self.services.legacy_pricing
        if legacy_pricing:
            self.store.backfill_usage_pricing(legacy_pricing)
        self.store.recover_subagent_tasks()
        self.store.ensure_heartbeat(config.heartbeat)
        self.agenda_tools = AgendaTools(self.store)
        self.memory_tools = MemoryTools(
            self.store, self.semantic_recall, memory=self.memory,
        )
        self.builtin_tools = BuiltinTools(
            config.workspace or config.database.parent,
            private_roots=(tool_result_root(config),),
        )
        created = (
            (channel,)
            if channel is not None
            else tuple(create_channel(item) for item in config.channel_configs)
        )
        self.channels = {item.name: item for item in created}
        if len(self.channels) != len(created):
            raise ValueError("channel plugin names must be unique")
        from ..channel.dashboard import DashboardChannel
        self.channels["dashboard"] = DashboardChannel()
        if channel is not None:
            self.channel = channel
        else:
            primary_name = str(getattr(config.channel, "plugin", "dashboard"))
            self.channel = self.channels[primary_name]
        for item in config.channel_configs:
            phone = getattr(item, "voice_call", None)
            if phone is not None and phone.enabled:
                from ..channel.onebot.voice_call.channel import QQCallChannel
                self.channels["qq_call"] = QQCallChannel(phone, item.owner_qq, self.services.asr,
                    tts_enabled=self.services.tts is not None, interrupt=self._interrupt_qq_call)
        emotion_channels = [item for item in self.channels.values()
                            if callable(getattr(item, "configure_emotions", None))]
        for item in emotion_channels:
            item.configure_emotions(self.store.list_emotions)
            item.is_message_recalled = self.store.message_recalled
            item.is_quote_target = self.store.qq_quote_target_available
            item.is_own_outbound = self.store.owns_outbound_message
        def emotions_changed():
            for item in emotion_channels:
                item.emotions_changed()
        self.store.emotions_changed = emotions_changed
        # Reply generation keeps the primary model; every other stage may use a background model.
        background = self.services.background
        self._reply_provider = self.services.llm if background is not None else None
        self.provider = background or self.services.llm
        from .budget import BudgetGuard
        self.budget_guard = BudgetGuard(config, accounting)
        vision_pricing = self.services.pricing_for("vision") if self.services.catalog.enabled("vision") else None
        for provider, capability in ((self.provider, "background" if background is not None else "llm"),
                                     (self._reply_provider, "llm")):
            if provider is not None:
                self._attach_provider_sinks(provider, accounting, self.services.pricing_for(capability), vision_pricing)
        self.mcp = MCPManager(
            config.mcp_config,
            servers=config.mcp_servers,
            connect_in_background=True,
            managed_by_acp=True,
        )
        acp_env = self._build_acp_env(config)
        acp_args = tuple(config.worker.args)
        self._acp_mcp_overlay_path: Path | None = None
        self._acp_mcp_overlay_generation: int = -1
        if "DSH_HOME" in acp_env:
            dsh_home = Path(acp_env["DSH_HOME"])
            try:
                sync_dsh_skills_link(dsh_home, config.workspace or config.database.parent)
            except OSError:
                log_event(logger, logging.WARNING, "acp_skills_link_failed", exc_info=True)
            if Path(config.worker.command).name == "dsh" and "--patch" not in acp_args:
                overlay_path = (dsh_home / "mcp-overlay.yml").resolve()
                try:
                    write_dsh_mcp_overlay(self.mcp.configs, overlay_path)
                    self._acp_mcp_overlay_path = overlay_path
                    self._acp_mcp_overlay_generation = getattr(self.mcp, "generation", 0)
                    acp_args = (*acp_args, "--patch", str(overlay_path))
                except OSError:
                    log_event(logger, logging.WARNING, "acp_mcp_overlay_write_failed", exc_info=True)
        self.acp_worker = AcpClient(
            config.worker.command,
            acp_args,
            env=acp_env,
        )
        self.tool_surface = ToolSurface(
            self.mcp,
            self.channels,
            voice_enabled=self.services.tts is not None,
            emotion_catalog=lambda: bool(self.store.emotion_context().strip()),
            store=self.store,
            affinity_enabled=lambda: self.config.affinity_enabled,
        )
        self.delivery_policy = DeliveryPolicy(config, self.store)
        self.tool_executor = ToolExecutor(
            config,
            self.store,
            self.mcp,
            self.builtin_tools,
            self.agenda_tools,
            self.tool_results,
        )
        self.context_window = ContextWindow(config, self.store, self.tool_results)
        self.model_round = ModelRoundRunner(
            self.context_window, self.store, thinking_stages=config.thinking_stages
        )
        self.incoming: asyncio.Queue[IncomingMessage] = asyncio.Queue()
        self._deferred_incoming: deque[IncomingMessage] = deque()
        self._owner_quiet_until: dict[str, float] = {}
        self._last_owner_activity_at = 0.0
        self._owner_activity_changed = asyncio.Event()
        self._owner_message_changed = asyncio.Event()
        self.owner_updates = OwnerUpdateController(
            self.incoming,
            self._deferred_incoming,
            self._owner_quiet_until,
            self._owner_activity_changed,
            self._owner_message_changed,
            self._channel_for,
        )
        self._pending_webhook_jobs: dict[str, Any] = {}
        self.webhook_requests: asyncio.Queue[
            tuple[str, str, asyncio.Future[AgentReply]]
        ] = asyncio.Queue()
        self.autonomous: asyncio.Queue[AutonomousJob] = asyncio.Queue()
        self._episode_annealing_dirty = False
        self.outbox_changed = asyncio.Event()
        self.bubble_delivery = BubbleDelivery(
            self.store,
            self.channels,
            self.delivery_policy,
            self.outbox_changed,
            tts_provider=self.services.tts,
        )
        from .agent.replyer import Replyer
        self.tool_batch = ToolBatchExecutor(
            config,
            self.store,
            self.tool_surface,
            self.tool_executor,
            self.bubble_delivery,
            self.agenda_tools,
            self.memory_tools,
            self.tool_results,
            self.outbox_changed,
            replyer=Replyer(config, self.store, self.reply_provider),
            memory=self.memory,
            provider=self.provider,
        )
        self.agenda_changed = asyncio.Event()
        self._owner_continuation_waiting = False
        self._owner_continuation_preempted = False
        self._active_turn: asyncio.Task[Any] | None = None
        self._active_turn_stage = "owner"
        self._active_turn_channel = self.channel.name
        self._interrupt_reason = ""
        self._interruption_notices: dict[str, list[str]] = {}
        self._active_annealing: asyncio.Task[None] | None = None
        self._webhook_turn_active = False
        self._stop_requested = False
        self._manual_heartbeat_channel: str | None = None
        self._queued_memory_operations: set[str] = set()
        self._queued_current_state: set[str] = set()
        self._queued_episode_memory_maintenance: bool = False
        self._webhook_commits: dict[str, asyncio.Future[None]] = {}
        self._webhook_routes: dict[str, tuple[str | None, str | None, str]] = {}
        self._subagent_changed = asyncio.Event()
        self._running_subagent: tuple[str, asyncio.Task[None]] | None = None
        self._subagent_wakeups: set[asyncio.Task[None]] = set()
        self._subagent_inboxes: dict[str, list[dict[str, str]]] = {}
        self._subagent_message_times: dict[str, deque[float]] = {}
        self._subagent_inbox_signals: dict[str, asyncio.Event] = {}
        self._subagent_in_flight_sessions: dict[str, str] = {}
        self._subagent_steered: set[str] = set()
        self._subagent_live_progress: dict[str, dict[str, Any]] = {}
        self.tool_batch.subagent_changed = self.notify_subagents_changed
        self.tool_batch.subagent_cancelled = self.cancel_running_subagent
        self.tool_batch.subagent_messaged = self.steer_running_subagent
        self.tool_batch.subagent_progress = self.subagent_progress_snapshot
        self.webhooks = (
            WebhookService(
                config.webhooks,
                self._workflow_variables(),
                self.store,
                self._request_webhook_turn,
                self.outbox_changed.set,
                self.channel.name,
                turn_settled=self._webhook_turn_settled,
            )
            if config.webhooks.enabled
            else None
        )

    @staticmethod
    def _build_acp_env(config: AppConfig) -> dict[str, str]:
        env = dict(config.worker.env)
        if "DSH_HOME" not in env and "DSH_HOME" not in os.environ:
            env["DSH_HOME"] = str(((config.workspace or config.database.parent) / "dsh").resolve())
        if "DEEPSEEK_API_KEY" not in env and "DEEPSEEK_API_KEY" not in os.environ:
            for capability in ("background", "balance", "llm"):
                if not config.providers.enabled(capability):
                    continue
                options = config.providers.options_for(capability)
                host = urlsplit(str(options.get("base_url") or "")).hostname
                if host == "api.deepseek.com" or (
                    capability == "balance" and config.providers.adapter_for(capability) == "deepseek"
                ):
                    key = options.get("api_key")
                    if isinstance(key, str) and key.strip():
                        env["DEEPSEEK_API_KEY"] = key.strip()
                        break
        return env

    @property
    def reply_provider(self):
        return getattr(self, "_reply_provider", None) or self.provider

    def _attach_provider_sinks(self, provider, accounting, pricing=None, vision_pricing=None):
        from ..integrations.image_routing import ImageRoutingModel
        from ..integrations.pricing import priced_metrics_sink, priced_usage_sink
        original_complete = provider.complete
        async def budgeted_complete(*args, **kwargs):
            self.budget_guard.check()
            return await original_complete(*args, **kwargs)
        provider.complete = budgeted_complete
        provider.usage_sink = priced_usage_sink(self.store.record_llm_call, pricing)
        if hasattr(provider, "request_metrics_sink"):
            provider.request_metrics_sink = priced_metrics_sink(self.store.record_request_metric, pricing)
        provider.thinking_sink = self.store.record_thinking_call
        provider.usage_parser = accounting.strategy(pricing).parse_usage
        if isinstance(provider, ImageRoutingModel):
            provider.vision_pricing = vision_pricing

    async def run(self, stop: asyncio.Event) -> None:
        if self.config.episode_annealing.enabled:
            self._episode_annealing_dirty = True
        self.store.recover_memory_operations()
        self.store.recover_current_state_tasks()
        for event in self.store.pending_events():
            self.incoming.put_nowait(event)
        try:
            async with self.mcp, self.acp_worker, self.services:
                tasks: list[asyncio.Task[None]] = []
                async with asyncio.TaskGroup() as group:
                    tasks.extend(
                        group.create_task(self._run_channel(item, stop))
                        for item in self.channels.values()
                    )
                    tasks.extend(group.create_task(item.sync_emotions(stop))
                                 for item in self.channels.values()
                                 if callable(getattr(item, "sync_emotions", None)))
                    tasks.append(group.create_task(self._agent_worker(stop)))
                    tasks.append(group.create_task(self._scheduler_worker(stop)))
                    tasks.append(group.create_task(self._subagent_worker(stop)))
                    tasks.append(group.create_task(self._outbox_worker(stop)))
                    tasks.append(
                        group.create_task(
                            self.semantic_recall.run_worker(
                                stop,
                                busy=lambda: (
                                    self._active_turn is not None
                                    or self._webhook_turn_active
                                    or self._active_annealing is not None
                                ),
                            )
                        )
                    )
                    if self.webhooks is not None:
                        tasks.append(group.create_task(self.webhooks.run_api(stop)))
                        tasks.append(group.create_task(self.webhooks.run_worker(stop)))
                    self.ready.set()
                    await stop.wait()
                    for task in tasks:
                        task.cancel()
        finally:
            self.store.close()

    def _interrupt_qq_call(self, reason):
        self.store.cancel_pending_outbox("qq_call", reason)
        self.outbox_changed.set()
        if getattr(self, "_active_turn_channel", "") == "qq_call":
            active = getattr(self, "_active_turn", None)
            if active and not active.done():
                self._stop_requested = True
                self._interrupt_reason = reason
                active.cancel()

    def _message_current(self, message):
        if (not message.delivery_context.get("channel_notice")
                and self.store.message_recalled(message.channel, message.message_id)):
            return False
        target = self._channel_for(message.channel)
        check = getattr(target, "message_current", None)
        return check(message) if callable(check) else True

    async def _run_channel(self, channel: Channel, stop: asyncio.Event) -> None:
        log_event(logger, logging.INFO, "channel_start", channel=channel.name)
        try:
            await channel.run(self._receive, stop)
            if not stop.is_set():
                log_event(
                    logger,
                    logging.ERROR,
                    "channel_stop",
                    channel=channel.name,
                    reason="unexpected_return",
                )
                await stop.wait()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log_event(
                logger,
                logging.ERROR,
                "channel_stop",
                channel=channel.name,
                error_type=type(error).__name__,
                exc_info=True,
            )
            await stop.wait()

    def _channel_for(self, name: str) -> Channel:
        if name in self.channels:
            return self.channels[name]
        if name in {"", "unknown"}:
            return self.channel
        raise ValueError(f"message references an unconfigured channel: {name}")

    def _workflow_variables(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for channel in self.channels.values():
            values.update(
                {
                    key: value
                    for key, value in channel.workflow_variables().items()
                    if key not in {"owner_id", "channel_url"}
                }
            )
        values.update(self.channel.workflow_variables())
        return values
