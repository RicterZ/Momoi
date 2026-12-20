"""Dashboard field descriptions for editable application controls."""

import copy

from ..integrations.request_context import THINKING_EFFORTS
LOG_LEVELS = ("TRACE", "DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
THINKING_STAGES = {
    "owner": "用户对话（Planner）",
    "replyer": "发言生成（Replyer）",
    "phone_replyer": "语音电话",
    "topic_selection": "话题召回筛选",
    "heartbeat": "心跳",
    "webhook": "Webhook",
    "subagent_report": "处理 Worker 汇报",
    "goal": "目标执行",
    "subagent": "后台 Worker",
    "reflection": "每日复盘",
    "episode_memory_maintenance": "话题记忆维护",
    "worker_review": "Worker 执行复盘",
    "memory_verification": "每周记忆核对",
    "memory_operation": "记忆操作",
    "episode_consolidate": "话题整理",
    "episode_anneal": "话题归档",
    "episode_relation": "话题关联",
    "current_state_maintenance": "当前状态维护",
}

_FIELDS = {
    "memory": {"label": "记忆预算", "fields": {
        "always_token_budget": {"type": "integer", "label": "常驻记忆 token 预算", "default": 3000,
                                "minimum": 0, "description": "常驻记忆 token 上限数量，默认 3000"},
    }},
    "context": {"label": "闲时压缩", "fields": {
        "transcript_idle_compaction_seconds": {
            "type": "integer", "label": "空闲时长（秒）", "default": 1800,
            "minimum": 0,
            "description": "设为 0 关闭。",
        },
    }},
    "affinity": {"label": "好感度", "fields": {
        "enabled": {"type": "boolean", "label": "启用好感度", "default": False},
    }},
    "budget": {"label": "费用预算", "fields": {
        "daily_amount": {"type": "number", "label": "日预算（元）", "minimum": 0, "default": 0, "description": "金额设为 0 或留空，则不限制预算。"},
        "monthly_amount": {"type": "number", "label": "月预算（元）", "minimum": 0, "default": 0},
    }},
    "turn": {
        "label": "聊天续接",
        "fields": {
            "continuation_seconds": {
                "type": "number", "label": "续接等待（秒）", "default": 5,
                "minimum": 0, "maximum": 60,
                "description": "自然结束后等待快速补充；其他任务需要运行时立即让出。0 表示关闭。",
            },
        },
    },
    "tools": {
        "label": "工具",
        "fields": {
            "deepseek_web_enabled": {"type": "boolean", "label": "DeepSeek 网页搜索", "default": False,
                "description": "启用搜索与网页读取，使用 DeepSeek 凭据。"},
            "exec_enabled": {"type": "boolean", "label": "命令执行（exec）", "default": False},
        },
    },
    "thinking": {
        "label": "阶段思考强度",
        "fields": {
            "stages": {
                "type": "object",
                "label": "运行阶段",
                "default": {},
                "description": "覆盖各运行阶段的思考强度；留空跟随当前模型设置。切换模型不会清空。",
                "properties": {
                    stage: {
                        "type": "string",
                        "label": label,
                        "enum": ["", *THINKING_EFFORTS],
                        "default": "off" if stage == "phone_replyer" else "low" if stage in {"topic_selection", "replyer"} else "",
                        "advanced": False,
                        "description": ("Replyer 留空时使用 low。" if stage == "replyer" else "空字符串表示跟随模型；") + "off 表示关闭思考；low / medium / high / xhigh / max 表示该阶段的思考强度，原样交给服务端处理。",
                    }
                    for stage, label in THINKING_STAGES.items()
                },
            },
        },
    },
    "heartbeat": {
        "label": "心跳",
        "fields": {
            "enabled": {"type": "boolean", "label": "启用心跳", "default": True},
        },
    },
    "logging": {
        "label": "日志",
        "fields": {
            "level": {
                "type": "string",
                "label": "日志级别",
                "default": "DEBUG",
                "enum": list(LOG_LEVELS),
            },
        },
    },
    "reflection": {
        "label": "复盘",
        "fields": {
            "enabled": {"type": "boolean", "label": "启用复盘", "default": False},
            "at": {
                "type": "string",
                "label": "复盘时间",
                "default": "03:00",
                "format": "time",
                "pattern": r"^(?:[01]\d|2[0-3]):[0-5]\d$",
                "description": "每天执行复盘的时间（HH:MM），使用应用配置的时区。",
            },
        },
    },
    "episode_annealing": {
        "label": "话题维护",
        "fields": {
            "enabled": {"type": "boolean", "label": "启用 Episode 退火", "default": True},
            "relations_enabled": {"type": "boolean", "label": "启用话题关联", "default": True},
        },
    },
    "triggers": {
        "label": "触发词黑名单",
        "fields": {
            "blacklist": {
                "type": "array", "label": "禁用触发词", "default": [],
                "items": {"type": "string"},
                "description": "每行一个。与名单完全一致的词不能被设为话题触发词；不影响已有触发词和召回。",
            },
        },
    },
}


def runtime_fields() -> dict:
    result = copy.deepcopy(_FIELDS)
    for section in result.values():
        for spec in section["fields"].values():
            spec["advanced"] = False
    return result


def migrate_budget(value):
    """Keep previously saved single-period limits when exposing both controls."""
    if not isinstance(value, dict):
        return value
    value = {key: item for key, item in value.items() if key != "enabled"}
    if not {"period", "amount"}.intersection(value):
        return value
    period = value.get("period", "daily")
    if period not in {"daily", "monthly"}:
        return value
    result = {key: item for key, item in value.items() if key not in {"period", "amount"}}
    result.setdefault(f"{period}_amount", value.get("amount", 0))
    return result
