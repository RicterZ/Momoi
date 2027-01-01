import copy
import json
import logging
from typing import Any, Callable

from ...tools.contracts.agenda import AGENDA_TOOL_SPECS
from ...tools.contracts.builtin import BUILTIN_TOOL_SPECS, PLANNER_BUILTIN_NAMES
from ...observability.events import TRACE, log_event
from ...tools.contracts.memory import MEMORY_TOOL_SPECS
from ...tools.contracts.images import IMAGE_TOOL_SPECS
from ...memory.text import estimate_tokens
from ..tool_contracts.context import RECALL_TOOL_SPEC, heartbeat_begin_spec
from ..tool_contracts.episode_relations import EPISODE_RELATIONS_TOOL_SPEC
from ..tool_contracts.current_state import current_state_finish_spec
from ..tool_contracts.conversation import (
    HEARTBEAT_ACTIVITY_TOOL_SPEC, GOAL_REVIEW_TOOL_SPEC,
)
from ..tool_contracts.runtime import (
    READ_TOOL_RESULT_SPEC, WAIT_TOOL_SPEC,
)
from ..tool_contracts.subagent import PLANNER_SUBAGENT_TOOLS
from ..tool_contracts.affinity import AFFINITY_TOOLS
from .progress import public_tool_spec
from ..tool_contracts.reply import REPLY_TOOL_SPEC
from ..tool_contracts.qq_call import QQ_CALL_STATUS_SPEC
from ..tool_contracts.qq_message import QQ_RECALL_MESSAGE_SPEC

PHONE_RESULT_SPEC = {
    "name": "phone_result",
    "description": "电话后台执行者向电话 Replyer 提交真实操作结果或失败原因；纯聊天 result 留空。非电话边车阶段不使用。",
    "input_schema": {"type": "object", "properties": {
        "result": {"type": "string", "maxLength": 6000}},
        "required": ["result"], "additionalProperties": False},
}

logger = logging.getLogger("momoi.runtime.turns")

# The Planner reads and writes files but never executes commands; external work is delegated to the ACP Worker.
PLANNER_BUILTINS = PLANNER_BUILTIN_NAMES


class ToolSurface:
    """Projects the resident tool catalog exposed to the Planner."""

    def __init__(
        self,
        mcp: Any,
        channels: dict[str, Any],
        *,
        voice_enabled: bool = False,
        emotion_catalog: Callable[[], bool] | None = None,
        store: Any = None,
        affinity_enabled: Callable[[], bool] | None = None,
    ):
        self.affinity_enabled = affinity_enabled or (lambda: False)
        self.mcp = mcp
        self.store = store
        self.channel_names = list(channels)
        self.voice_channels = [name for name, channel in channels.items()
                               if callable(getattr(channel, "send_voice", None))]
        self.voice_enabled = voice_enabled and bool(self.voice_channels)
        self.emotion_catalog = emotion_catalog or (lambda: True)
        self.builtin_specs = list(BUILTIN_TOOL_SPECS)

    @staticmethod
    def public_specs(specs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [public_tool_spec(spec) for spec in specs]

    def planner_resident_specs(self) -> list[dict[str, Any]]:
        history = [EPISODE_RELATIONS_TOOL_SPEC]
        if "onebot" in self.channel_names:
            history.append(QQ_RECALL_MESSAGE_SPEC)
        if "qq_call" in self.channel_names:
            history.append(QQ_CALL_STATUS_SPEC)
        return self.public_specs(history)

    @staticmethod
    def _schema_tokens(specs: list[dict[str, Any]]) -> int:
        return estimate_tokens(
            json.dumps(specs, ensure_ascii=False, separators=(",", ":"), default=str)
        )

    def _log_conversation_surface(self, tools: list[dict[str, Any]]) -> None:
        log_event(
            logger,
            TRACE,
            "conversation_tool_surface",
            tool_count=len(tools),
            tool_schema_tokens=self._schema_tokens(tools),
            tool_names=[str(spec.get("name") or "") for spec in tools],
        )

    def conversation_specs(self) -> list[dict[str, Any]]:
        reply_spec = copy.deepcopy(REPLY_TOOL_SPEC)
        reply_spec["input_schema"]["properties"]["channel"] = {
            "type": "string", "enum": self.channel_names,
            "description": "目标渠道；省略时回复当前消息所在渠道。",
        }
        if "onebot" in self.channel_names:
            reply_spec["description"] += " QQ 文字回复中，Replyer 也能选择戳一戳用户；需要这种互动时在 intent 中说明意图。"
        if not self.voice_enabled:
            reply_spec["input_schema"]["properties"]["mode"]["enum"] = ["text"]
        tools = [
            copy.deepcopy(PHONE_RESULT_SPEC),
            copy.deepcopy(RECALL_TOOL_SPEC),
            copy.deepcopy(WAIT_TOOL_SPEC),
            *(copy.deepcopy(AFFINITY_TOOLS) if self.affinity_enabled() else []),
            heartbeat_begin_spec(),
            copy.deepcopy(HEARTBEAT_ACTIVITY_TOOL_SPEC),
            copy.deepcopy(GOAL_REVIEW_TOOL_SPEC),
            {**reply_spec, "description": reply_spec["description"] + (" 已配置语音合成；语音渠道：" + "、".join(self.voice_channels) + "。在这些渠道可选 mode=voice，其他渠道使用 mode=text。" if self.voice_enabled else " 当前仅支持 mode=text，语音合成或渠道语音能力不可用。")},
            READ_TOOL_RESULT_SPEC,
            *copy.deepcopy([spec for spec in MEMORY_TOOL_SPECS if spec["name"] != "memory_search"]),
            *copy.deepcopy(IMAGE_TOOL_SPECS),
            *self.public_specs(AGENDA_TOOL_SPECS),
            *copy.deepcopy(PLANNER_SUBAGENT_TOOLS),
            *self.public_specs([spec for spec in BUILTIN_TOOL_SPECS if spec["name"] in PLANNER_BUILTINS]),
            *self.planner_resident_specs(),
            current_state_finish_spec(),
        ]
        self._log_conversation_surface(tools)
        return tools

    def permitted_names(self, stage: str) -> frozenset[str]:
        agenda = {str(spec["name"]) for spec in AGENDA_TOOL_SPECS}
        memory = {str(spec["name"]) for spec in MEMORY_TOOL_SPECS} - {"memory_search"}
        channel_tools = {spec["name"] for spec in self.planner_resident_specs()
                         if spec["name"] in {"qq_recall_message", "qq_call_status"}}
        delegation = {spec["name"] for spec in PLANNER_SUBAGENT_TOOLS}
        delegation.update(PLANNER_BUILTINS)
        shared = {"phone_result", "reply", "read_tool_result", *(spec["name"] for spec in IMAGE_TOOL_SPECS)}
        if self.affinity_enabled():
            shared.update(spec["name"] for spec in AFFINITY_TOOLS)
        general_chat = {
            "recall",
            "episode_relations",
            *shared,
            *agenda,
            *memory,
            *channel_tools,
            *delegation,
        }
        if stage == "owner":
            return frozenset(general_chat | {"wait"})
        if stage == "heartbeat":
            return frozenset(general_chat | {"heartbeat_begin", "heartbeat_activity"})
        if stage in {"webhook", "subagent_report"}:
            return frozenset(general_chat)
        if stage == "goal":
            return frozenset(
                {
                    "goal_review",
                    "reply",
                    *channel_tools,
                    *delegation,
                    "goal_create",
                    "read_tool_result",
                }
            )
        raise ValueError(f"stage does not use the conversation tool surface: {stage}")
