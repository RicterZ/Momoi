import copy
import json
from importlib.resources import files
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..channel import load_channel_config
from .environment import apply_env_overrides
from .runtime_fields import LOG_LEVELS, runtime_fields, migrate_budget
from .models import (
    AppConfig,
    BudgetConfig,
    MemoryConfig,
    ConfigError,
    DashboardConfig,
    EpisodeAnnealingConfig,
    CurrentStateConfig,
    HeartbeatConfig,
    NotificationConfig,
    ReflectionConfig,
    WebhookConfig,
    WorkerConfig,
)
from .validation import boolean, clock, integer, mapping, nonnegative, positive


def migrate_qq_channel(raw: dict) -> None:
    """The QQ channel is the OneBot protocol, whether the gateway is NapCat or SnowLuma."""
    channels = raw.get("channels")
    if not isinstance(channels, dict):
        return
    enabled = channels.get("enabled")
    if isinstance(enabled, dict) and "napcat" in enabled and "onebot" not in enabled:
        enabled["onebot"] = enabled.pop("napcat")
    if channels.get("primary") == "napcat":
        channels["primary"] = "onebot"


def remove_retired_thinking_stages(raw: dict) -> None:
    thinking = raw.get("thinking")
    stages = thinking.get("stages") if isinstance(thinking, dict) else None
    if isinstance(stages, dict):
        stages.pop("reply_followup", None)
        stages.pop("memory_maintenance", None)
        stages.pop("plan_step", None)
        stages.pop("weekly_reflection", None)
        stages.pop("worker_review", None)
        stages.pop("subagent", None)


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    with config_path.open("r", encoding="utf-8") as file:
        raw = json.load(file)
    return parse_config(raw, config_path)


def parse_config(raw, config_path: Path, *, providers=None) -> AppConfig:
    raw = copy.deepcopy(raw)
    if not isinstance(raw, dict):
        raise ConfigError("config.json must be a table/object")
    remove_retired_thinking_stages(raw)
    allowed = {
        "affinity", "budget", "memory",
        "providers",
        "timezone",
        "channels",
        "context",
        "storage",
        "logging",
        "notifications",
        "tools",
        "turn",
        "webhooks",
        "dashboard",
        "heartbeat",
        "reflection",
        "episode_annealing",
        "triggers",
        "current_state",
        "thinking",
        "worker",
    }
    if unknown := set(raw) - allowed:
        raise ConfigError(f"unknown configuration field: {sorted(unknown)[0]}")
    from ..integrations.configuration import resolve_provider_config

    if providers is None:
        providers = resolve_provider_config(raw, config_path)
    migrate_qq_channel(raw)
    apply_env_overrides(raw)

    try:
        channel_section = mapping(raw.get("channels"), "channels")
        primary_name = str(channel_section.get("primary") or "")
        enabled = mapping(channel_section.get("enabled"), "channels.enabled")
        if (enabled or primary_name) and primary_name not in enabled:
            raise ConfigError("channels.primary must name an enabled channel")
        channel_configs = tuple(
            load_channel_config(
                str(name),
                mapping(settings, f"channels.enabled.{name}"),
                config_path.parent,
            )
            for name, settings in enabled.items()
        )
        channel_config = next(
            (
                item
                for item in channel_configs
                if getattr(item, "plugin", "") == primary_name
            ),
            None,
        )
    except (TypeError, ValueError) as error:
        raise ConfigError(str(error)) from None

    context_raw = mapping(raw.get("context"), "context")
    storage_raw = mapping(raw.get("storage"), "storage")
    logging_raw = mapping(raw.get("logging"), "logging")
    notification_raw = mapping(raw.get("notifications", {}), "notifications")
    if "timezone" in notification_raw:
        raise ConfigError(
            "notifications.timezone was removed; use the top-level timezone"
        )
    app_timezone = str(raw.get("timezone", "UTC"))
    try:
        ZoneInfo(app_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("timezone must be a valid IANA timezone") from None
    quiet_start = clock(
        notification_raw.get("quiet_start"), "notifications.quiet_start"
    )
    quiet_end = clock(notification_raw.get("quiet_end"), "notifications.quiet_end")
    if (quiet_start is None) != (quiet_end is None) or (
        quiet_start is not None and quiet_start == quiet_end
    ):
        raise ConfigError(
            "notifications quiet_start and quiet_end must be distinct or both omitted"
        )
    soul_path = (
        config_path.parent / str(context_raw.get("soul_prompt", "prompts/SOUL.md"))
    ).resolve()
    heartbeat_path = (
        config_path.parent
        / str(context_raw.get("heartbeat_prompt", "prompts/HEARTBEAT.md"))
    ).resolve()
    from .workspace import seed_image_recognition_prompt
    seed_image_recognition_prompt(soul_path.parent)
    system_prompt = (
        files("momoi").joinpath("prompts/system.md").read_text(encoding="utf-8").strip()
    )
    soul_prompt = soul_path.read_text(encoding="utf-8").strip()
    heartbeat_prompt = (
        heartbeat_path.read_text(encoding="utf-8").strip()
        if heartbeat_path.is_file()
        else ""
    )
    if not system_prompt or not soul_prompt:
        raise ConfigError("system and soul prompts must not be empty")

    database = Path(str(storage_raw["database"])).expanduser()
    if not database.is_absolute():
        database = (config_path.parent / database).resolve()
    database.parent.mkdir(parents=True, exist_ok=True)
    thinking_value = storage_raw.get("thinking")
    if thinking_value in (None, ""):
        thinking_dir = database.parent
    else:
        thinking_dir = Path(str(thinking_value)).expanduser()
        if not thinking_dir.is_absolute():
            thinking_dir = (config_path.parent / thinking_dir).resolve()
    thinking_dir.mkdir(parents=True, exist_ok=True)
    tools_raw = mapping(raw.get("tools", {}), "tools")
    turn_raw = mapping(raw.get("turn", {}), "turn")
    webhook_raw = mapping(raw.get("webhooks", {}), "webhooks")
    dashboard_raw = mapping(raw.get("dashboard", {}), "dashboard")
    heartbeat_raw = mapping(raw.get("heartbeat", {}), "heartbeat")
    reflection_raw = mapping(raw.get("reflection", {}), "reflection")
    annealing_raw = mapping(raw.get("episode_annealing", {}), "episode_annealing")
    current_state_raw = mapping(raw.get("current_state", {}), "current_state")
    worker_raw = mapping(raw.get("worker", {}), "worker")
    from ..integrations.fields import normalize_fields

    budget = normalize_fields(runtime_fields()["budget"]["fields"], migrate_budget(raw.get("budget", {})), path="budget")
    budget["enabled"] = budget["daily_amount"] > 0 or budget["monthly_amount"] > 0
    thinking = normalize_fields(
        runtime_fields()["thinking"]["fields"],
        raw.get("thinking", {}),
        path="thinking",
    )
    trigger_blacklist = normalize_fields(
        runtime_fields()["triggers"]["fields"], raw.get("triggers", {}), path="triggers",
    )["blacklist"]
    if any(not word.strip() or word != word.strip() or len(word) > 40 for word in trigger_blacklist):
        raise ConfigError("triggers.blacklist entries must be trimmed nonempty phrases of at most 40 characters")
    for name, section, allowed in (
        ("logging", logging_raw, {"level"}),
        ("heartbeat", heartbeat_raw, {"enabled", "initial_delay_seconds", "min_interval_seconds", "max_interval_seconds"}),
        ("reflection", reflection_raw, {"enabled", "at"}),
        ("episode_annealing", annealing_raw, {"enabled", "relations_enabled", "idle_seconds", "max_seconds"}),
        ("current_state", current_state_raw, {"max_seconds"}),
        ("worker", worker_raw, {
            "command", "args", "env", "model", "reasoning_effort",
            "timeout_seconds", "block_timeout_seconds", "permission_policy",
        }),
    ):
        if unknown := section.keys() - allowed:
            raise ConfigError(f"unknown {name} field: {sorted(unknown)[0]}")
    log_level = logging_raw.get("level", "DEBUG")
    if not isinstance(log_level, str) or log_level not in LOG_LEVELS:
        raise ConfigError(f"logging.level must be one of {', '.join(LOG_LEVELS)}")
    reflection_at = clock(reflection_raw.get("at", "03:00"), "reflection.at")
    if reflection_at is None:
        raise ConfigError("reflection.at must use HH:MM")
    dashboard_token = str(dashboard_raw.get("token") or "")
    mcp_value = tools_raw.get("mcp_config", "mcp.json")
    mcp_config = (config_path.parent / str(mcp_value)).resolve() if mcp_value else None
    webhook_enabled = boolean(webhook_raw.get("enabled", False), "webhooks.enabled")
    webhook_token = str(webhook_raw.get("token") or "")
    if webhook_enabled and not webhook_token:
        raise ConfigError("webhooks.token is required when webhooks are enabled")
    webhook_port = int(webhook_raw.get("port", 8787))
    if not 1 <= webhook_port <= 65535:
        raise ConfigError("webhooks.port must be between 1 and 65535")
    workflow_path = (
        config_path.parent / str(webhook_raw.get("workflows", "workflows"))
    ).resolve()
    executor_path = (
        config_path.parent
        / str(webhook_raw.get("executors", "workflows/workflow-executors.yaml"))
    ).resolve()
    heartbeat_min = positive(
        heartbeat_raw.get("min_interval_seconds", 1800),
        "heartbeat.min_interval_seconds",
    )
    heartbeat_max = positive(
        heartbeat_raw.get("max_interval_seconds", 5400),
        "heartbeat.max_interval_seconds",
    )
    if heartbeat_max < heartbeat_min:
        raise ConfigError(
            "heartbeat.max_interval_seconds must be at least min_interval_seconds"
        )
    max_input_tokens = integer(
        context_raw.get("max_input_tokens", 142222),
        "context.max_input_tokens",
        minimum=1000,
    )
    context_compaction_ratio = float(context_raw.get("context_compaction_ratio", 0.9))
    if not 0 < context_compaction_ratio <= 1:
        raise ConfigError("context.context_compaction_ratio must be between 0 and 1")
    transcript_turns_min = integer(
        context_raw.get("transcript_turns_min", 32),
        "context.transcript_turns_min",
        minimum=1,
    )
    transcript_turns_max = integer(
        context_raw.get("transcript_turns_max", 80),
        "context.transcript_turns_max",
        minimum=transcript_turns_min,
    )
    episode_unsummarized_tail_turns = integer(
        context_raw.get(
            "episode_unsummarized_tail_turns",
            context_raw.get("episode_raw_tail_turns", 6),
        ),
        "context.episode_unsummarized_tail_turns",
        minimum=1,
    )
    memory_results = integer(
        context_raw.get("memory_results", 6),
        "context.memory_results",
        minimum=0,
        maximum=6,
    )
    summary_results = integer(
        context_raw.get("summary_results", 8),
        "context.summary_results",
        minimum=0,
        maximum=12,
    )
    summary_tokens = integer(
        context_raw.get("summary_tokens", 6000),
        "context.summary_tokens",
        minimum=0,
    )
    tool_result_max_chars = integer(
        tools_raw.get("result_max_chars", 12000),
        "tools.result_max_chars",
        minimum=1000,
    )
    turn_max_total_tokens = integer(
        turn_raw.get("max_total_tokens", 0),
        "turn.max_total_tokens",
        minimum=0,
    )
    turn_max_protocol_retries = integer(
        turn_raw.get("max_protocol_retries", 3),
        "turn.max_protocol_retries",
        minimum=1,
    )
    worker_command = worker_raw.get("command", "dsh")
    if not isinstance(worker_command, str) or not worker_command.strip():
        raise ConfigError("worker.command must be a non-empty string")
    worker_args_raw = worker_raw.get("args", ["--profile", "acp"])
    if not isinstance(worker_args_raw, list) or not all(isinstance(a, str) for a in worker_args_raw):
        raise ConfigError("worker.args must be a list of strings")
    worker_env_raw = worker_raw.get("env", {})
    if not isinstance(worker_env_raw, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in worker_env_raw.items()
    ):
        raise ConfigError("worker.env must be a string-to-string mapping")
    worker_model = worker_raw.get("model", "")
    if not isinstance(worker_model, str):
        raise ConfigError("worker.model must be a string")
    worker_effort = worker_raw.get("reasoning_effort", "")
    if not isinstance(worker_effort, str) or worker_effort not in {"", "off", "low", "high", "max"}:
        raise ConfigError("worker.reasoning_effort must be '', 'off', 'low', 'high', or 'max'")
    worker_policy = worker_raw.get("permission_policy", "workspace")
    if not isinstance(worker_policy, str) or worker_policy not in {"workspace", "auto_allow", "read_only"}:
        raise ConfigError("worker.permission_policy must be 'workspace', 'auto_allow', or 'read_only'")
    worker_config = WorkerConfig(
        command=worker_command.strip(),
        args=tuple(worker_args_raw),
        env=tuple(sorted(worker_env_raw.items())),
        model=worker_model.strip(),
        reasoning_effort=worker_effort,
        timeout_seconds=nonnegative(worker_raw.get("timeout_seconds", 600.0), "worker.timeout_seconds"),
        block_timeout_seconds=positive(worker_raw.get("block_timeout_seconds", 600.0), "worker.block_timeout_seconds"),
        permission_policy=worker_policy,
    )

    return AppConfig(
        memory=MemoryConfig(**normalize_fields(runtime_fields()["memory"]["fields"],
                                               raw.get("memory", {}), path="memory")),
        affinity_enabled=normalize_fields(runtime_fields()["affinity"]["fields"], raw.get("affinity", {}), path="affinity")["enabled"],
        budget=BudgetConfig(**budget),
        channel=channel_config,
        system_prompt=system_prompt,
        transcript_turns_min=transcript_turns_min,
        transcript_turns_max=transcript_turns_max,
        transcript_idle_compaction_seconds=integer(
            context_raw.get("transcript_idle_compaction_seconds", 1800),
            "context.transcript_idle_compaction_seconds", minimum=0,
        ),
        episode_unsummarized_tail_turns=episode_unsummarized_tail_turns,
        memory_results=memory_results,
        database=database,
        log_level=log_level,
        # Keep explicit follow-model distinct from the selector's missing-key low default.
        owner_continuation_seconds=normalize_fields(runtime_fields()["turn"]["fields"],
            {"continuation_seconds": turn_raw.get("continuation_seconds", 5)}, path="turn")["continuation_seconds"],
        thinking_stages={
            stage: effort for stage, effort in thinking["stages"].items()
            if effort or stage in {"topic_selection", "phone_replyer"}
        },
        timezone=app_timezone,
        max_input_tokens=max_input_tokens,
        context_compaction_ratio=context_compaction_ratio,
        summary_results=summary_results,
        summary_tokens=summary_tokens,
        soul_prompt=soul_prompt,
        heartbeat_prompt=heartbeat_prompt,
        mcp_config=mcp_config,
        deepseek_web_enabled=boolean(tools_raw.get("deepseek_web_enabled", False), "tools.deepseek_web_enabled"),
        exec_enabled=boolean(tools_raw.get("exec_enabled", False), "tools.exec_enabled"),
        notifications=NotificationConfig(
            quiet_start=quiet_start,
            quiet_end=quiet_end,
        ),
        tool_result_max_chars=tool_result_max_chars,
        tool_result_retention_days=nonnegative(
            tools_raw.get("result_retention_days", 30),
            "tools.result_retention_days",
        ),
        turn_max_seconds=nonnegative(
            turn_raw.get("max_seconds", 0), "turn.max_seconds"
        ),
        turn_max_total_tokens=turn_max_total_tokens,
        turn_max_protocol_retries=turn_max_protocol_retries,
        webhooks=WebhookConfig(
            enabled=webhook_enabled,
            host=str(webhook_raw.get("host", "127.0.0.1")),
            port=webhook_port,
            token=webhook_token,
            workflows=workflow_path,
            executors=executor_path,
            video_max_bytes=integer(webhook_raw.get("video_max_bytes", 50 * 1024 * 1024), "webhooks.video_max_bytes", minimum=1),
            video_concurrency=integer(webhook_raw.get("video_concurrency", 2), "webhooks.video_concurrency", minimum=1),
            video_allow_transcode=boolean(webhook_raw.get("video_allow_transcode", False), "webhooks.video_allow_transcode"),
            video_retention_days=positive(webhook_raw.get("video_retention_days", 1), "webhooks.video_retention_days"),
            video_failed_retention_days=positive(webhook_raw.get("video_failed_retention_days", 7), "webhooks.video_failed_retention_days"),
        ),
        dashboard=DashboardConfig(token=dashboard_token),
        heartbeat=HeartbeatConfig(
            enabled=boolean(heartbeat_raw.get("enabled", True), "heartbeat.enabled"),
            initial_delay_seconds=positive(
                heartbeat_raw.get("initial_delay_seconds", 900),
                "heartbeat.initial_delay_seconds",
            ),
            min_interval_seconds=heartbeat_min,
            max_interval_seconds=heartbeat_max,
        ),
        reflection=ReflectionConfig(
            enabled=boolean(reflection_raw.get("enabled", False), "reflection.enabled"),
            at=reflection_at,
        ),
        episode_annealing=EpisodeAnnealingConfig(
            enabled=boolean(
                annealing_raw.get("enabled", True),
                "episode_annealing.enabled",
            ),
            relations_enabled=boolean(
                annealing_raw.get("relations_enabled", True),
                "episode_annealing.relations_enabled",
            ),
            idle_seconds=nonnegative(
                annealing_raw.get("idle_seconds", 60),
                "episode_annealing.idle_seconds",
            ),
            max_seconds=positive(
                annealing_raw.get("max_seconds", 650),
                "episode_annealing.max_seconds",
            ),
        ),
        trigger_blacklist=tuple(dict.fromkeys(trigger_blacklist)),
        current_state=CurrentStateConfig(
            max_seconds=positive(
                current_state_raw.get("max_seconds", 180),
                "current_state.max_seconds",
            ),
        ),
        workspace=config_path.parent,
        soul_prompt_path=soul_path,
        heartbeat_prompt_path=heartbeat_path,
        thinking=thinking_dir,
        channels=channel_configs,
        providers=providers,
        worker=worker_config,
    )
