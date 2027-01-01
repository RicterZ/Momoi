from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..integrations.configuration import ProviderCatalog

from ..policies import RuntimePolicies


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class NotificationConfig:
    quiet_start: str | None = None
    quiet_end: str | None = None


@dataclass(frozen=True)
class WebhookConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8787
    token: str = ""
    workflows: Path | None = None
    executors: Path | None = None
    video_max_bytes: int = 50 * 1024 * 1024
    video_concurrency: int = 2
    video_allow_transcode: bool = False
    video_retention_days: float = 1
    video_failed_retention_days: float = 7


@dataclass(frozen=True)
class DashboardConfig:
    token: str = ""


@dataclass(frozen=True)
class HeartbeatConfig:
    enabled: bool = True
    initial_delay_seconds: float = 900
    min_interval_seconds: float = 1800
    max_interval_seconds: float = 5400


@dataclass(frozen=True)
class ReflectionConfig:
    enabled: bool = False
    at: str = "03:00"


@dataclass(frozen=True)
class EpisodeAnnealingConfig:
    enabled: bool = True
    relations_enabled: bool = True
    idle_seconds: float = 60
    max_seconds: float = 650


@dataclass(frozen=True)
class CurrentStateConfig:
    max_seconds: float = 180


@dataclass(frozen=True)
class BudgetConfig:
    enabled: bool = False
    daily_amount: float = 0
    monthly_amount: float = 0


@dataclass(frozen=True)
class MemoryConfig:
    always_token_budget: int = 3000


@dataclass(frozen=True)
class WorkerConfig:
    command: str = "dsh"
    args: tuple[str, ...] = ("--profile", "acp")
    env: tuple[tuple[str, str], ...] = ()
    model: str = ""
    reasoning_effort: str = ""
    timeout_seconds: float = 600.0
    block_timeout_seconds: float = 600.0
    permission_policy: str = "workspace"


@dataclass(frozen=True)
class AppConfig:
    providers: "ProviderCatalog"
    channel: object
    system_prompt: str
    transcript_turns_min: int
    transcript_turns_max: int
    episode_unsummarized_tail_turns: int
    memory_results: int
    database: Path
    log_level: str
    deepseek_web_enabled: bool = False
    thinking_stages: dict[str, str] = field(default_factory=dict)
    owner_continuation_seconds: float = 5.0
    timezone: str = "UTC"
    max_input_tokens: int = 142222
    transcript_idle_compaction_seconds: int = 1800
    context_compaction_ratio: float = 0.9
    summary_results: int = 8
    summary_tokens: int = 6000
    soul_prompt: str = ""
    mcp_config: Path | None = None
    affinity_enabled: bool = False
    exec_enabled: bool = False
    # Validated snapshot retained with a runtime generation for reliable rollback.
    mcp_servers: dict | None = field(default=None, repr=False)
    memory: MemoryConfig = MemoryConfig()
    budget: BudgetConfig = BudgetConfig()
    notifications: NotificationConfig = NotificationConfig()
    tool_result_max_chars: int = 12000
    tool_result_retention_days: float = 30
    turn_max_seconds: float = 0
    turn_max_total_tokens: int = 0
    turn_max_protocol_retries: int = 3
    webhooks: WebhookConfig = WebhookConfig()
    dashboard: DashboardConfig = DashboardConfig()
    heartbeat: HeartbeatConfig = HeartbeatConfig()
    reflection: ReflectionConfig = ReflectionConfig()
    episode_annealing: EpisodeAnnealingConfig = EpisodeAnnealingConfig()
    trigger_blacklist: tuple[str, ...] = ()
    current_state: CurrentStateConfig = CurrentStateConfig()
    workspace: Path | None = None
    heartbeat_prompt: str = ""
    soul_prompt_path: Path | None = None
    heartbeat_prompt_path: Path | None = None
    thinking: Path | None = None
    channels: tuple[object, ...] = ()
    policies: RuntimePolicies = RuntimePolicies()
    worker: WorkerConfig = WorkerConfig()

    @property
    def channel_configs(self) -> tuple[object, ...]:
        return self.channels or ((self.channel,) if self.channel is not None else ())
