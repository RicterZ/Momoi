import copy
from typing import Any

CUE_QUERY_TOOL_DESCRIPTION = (
    '自然语言语义查询列表：每项用简短句子或带关系的短语描述要找的内容，不堆砌或拆成单词'
    '（例如 ["用户通常如何安排晚餐来控制饮食"]，而非 ["用户 晚餐 饮食 控制"]；'
    '["用户对助手主动联系的态度"]，而非 ["用户", "助手", "主动", "联系"]）。'
    '只依据已知上下文解析指代，不猜答案、不加“此前”“之前讨论过”等前缀；时间是条件时再写具体时间。同时检索记忆、话题摘要与 CUES。'
)
from ...tools.contracts.memory import MEMORY_TOOL_SPECS
from ...memory.storage.records import MEMORY_KINDS

_MEMORY_FILTERS = copy.deepcopy(next(s for s in MEMORY_TOOL_SPECS if s["name"] == "memory_search")["input_schema"]["properties"]["filters"])
_MEMORY_FILTERS["properties"].pop("kinds")
_EPISODE_TIME_RANGE = next(s for s in MEMORY_TOOL_SPECS if s["name"] == "episode_search")["input_schema"]["properties"]["time_range"]


RECALL_SCOPE_CONTRACT = (
    '至少提供一个查询或筛选条件；仅指定 kind/tags/scope 时只查记忆、按主题全量拉取（不受语义阈值过滤）、不查 Episode；'
    'tags/scope/kind 仅过滤记忆，time_range 仅过滤 Episode。'
    '重要：不要把 semantic 与 tags 混在同一次调用里——普通语义/话题检索请只传 semantic 并省略 tags；'
    '需要拉取某领域偏好或隐含约束时，单独发一次只传 tags（省略 semantic 和 keyword）的 recall；'
    '两者都需要时，在同一轮并行发起两次 recall。需要原文时用 episode_read。'
)


def recall_correction(message: str) -> dict[str, Any]:
    return {
        "message": message + " 请重新以原生 recall 工具调用；本次检索尚未成功。",
        "hint": "semantic、keyword、tags、kind、scope、time_range 均可省略，至少提供一个有效查询或筛选条件。"
                "不传 units、intent、mode 或来源轮次，不把数组编码为字符串。",
    }


RECALL_TOOL_SPEC: dict[str, Any] = {
    "name": "recall",
    "description": (
        "检索已确认记忆和话题摘要；同一回合可追加搜索，每次只返回本次证据。"
        "原文中 USER 为用户、ASSISTANT 为助手，消息里的“我”指该条说话人。"
        + RECALL_SCOPE_CONTRACT
        + "相连话题合并展示最新活跃项：revises 指向被替代旧话题，revised_by 表示已被修订（当前状态以修订者为准），"
        "supplements 为同组并列/较早话题，follows_up/followed_by/context 为未展开关联指针，按需用 episode_read 读取。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "semantic": {
                "type": "array", "minItems": 0, "maxItems": 6, "uniqueItems": True,
                "items": {"type": "string", "minLength": 1, "maxLength": 240, "pattern": r"\S"},
                "description": CUE_QUERY_TOOL_DESCRIPTION,
            },
            "keyword": {
                "type": "array", "maxItems": 6, "uniqueItems": True,
                "items": {"type": "string", "minLength": 1, "maxLength": 60, "pattern": r"\S"},
                "description": '可选，共用字面关键词 OR 锚点；项内空格分词与项间均为 OR（例如 ["通勤 地铁", "早高峰"]）。仅做字面匹配，无可靠关键词时省略。',
            },
            "kind": {
                "type": "array", "uniqueItems": True, "maxItems": len(MEMORY_KINDS),
                "items": {"type": "string", "enum": sorted(MEMORY_KINDS)},
                "description": "可选记忆性质白名单（OR）：profile 档案习惯，preference 偏好，relationship 关系约定，third_party 他人，practice 方法，world_knowledge 知识，self_insight 自我洞见，cross_event_state 跨事件状态。默认不限制；不影响 Episode。",
            },
            "tags": {
                **copy.deepcopy(_MEMORY_FILTERS["properties"]["tags_any"]),
                "description": (
                    "仅用于单独按主题拉取领域偏好与隐含约束（此时请省略 semantic/keyword）；"
                    "与 semantic 同传会变成硬过滤且仍受语义门槛限制，普通语义搜索请省略此字段。"
                    + _MEMORY_FILTERS["properties"]["tags_any"]["description"]
                ),
            },
            "scope": copy.deepcopy(_MEMORY_FILTERS["properties"]["scope"]),
            "time_range": {
                **copy.deepcopy(_EPISODE_TIME_RANGE),
                "description": (
                    '可选，只限定 Episode 话题：保留在该时间窗口内有消息的话题，不过滤已确认记忆。默认不限时间。'
                    '“今天”“昨晚”“某天”等时间本身是条件时使用，不要把日期写进 keyword。'
                    'range 的 from/to 为 ISO 8601 本地时间，例如 {"kind":"range","from":"2026-11-11T00:00","to":"2026-11-12T00:00"}；'
                    '仅提供 time_range 时按时间倒序浏览该窗口内的话题。'
                ),
            },
        },
        "additionalProperties": False,
        "anyOf": [
            {"required": [name], "properties": {name: {"minItems": 1}}}
            for name in ("semantic", "keyword", "kind", "tags")
        ] + [{"required": ["scope"], "properties": {"scope": {"minLength": 1}}},
             {"required": ["time_range"]}],
    },
}


def recall_search_arguments(arguments):
    """One validation boundary for owner, heartbeat and relation lookup."""
    from ...tools.validation import validate_tool_arguments
    parsed, error = validate_tool_arguments("recall", arguments, RECALL_TOOL_SPEC["input_schema"])
    if error:
        raise ValueError("recall requires a query or filter; invalid fields or values")
    from ...tools.time_range import parse_history_time_range
    window = None
    if "time_range" in parsed:
        try:
            _after, _before, window = parse_history_time_range(parsed["time_range"])
        except ValueError:
            raise ValueError("recall time_range must be recent with optional days, range with from/to, or all") from None
        if window["kind"] == "all":
            window = None
    from ...memory.metadata import WORKER_SCOPE
    if parsed.get("scope") == WORKER_SCOPE:
        raise ValueError("worker memories are injected into Worker tasks, not searchable by recall")
    search = {
        "time_range": window,
        "semantic": list(dict.fromkeys(" ".join(value.split()) for value in parsed.get("semantic", []))),
        "keyword": list(dict.fromkeys(" ".join(value.split()) for value in parsed.get("keyword", []))),
        "filters": {"tags_any": parsed.get("tags", []), "kinds": parsed.get("kind", []), "scope": parsed.get("scope", "")},
    }
    if window is None and not (search["semantic"] or search["keyword"] or any(search["filters"].values())):
        raise ValueError("recall requires a query or filter; time_range all alone does not narrow anything")
    return search


def heartbeat_begin_spec() -> dict[str, Any]:
    return {
        "name": "heartbeat_begin",
        "description": (
            '选定本次自主活动并开始。pick 手选目录中的活动，random 按用户分配的概率抽取一项，'
            'custom 做目录之外的事。pick 和 random 返回该活动的详情，'
            '读完详情再规划执行；需要外部工具时用 create_subagent 交给 Worker。'
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "choice": {
                    "type": "string",
                    "enum": ["pick", "random", "custom"],
                },
                "activity_id": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 40,
                    "description": 'choice=pick 时必填，取心跳活动目录中的 ID。',
                },
                "activity": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 300,
                    "description": 'choice=custom 时必填，说明本次要做的事。',
                },
            },
            "required": ["choice"],
            "additionalProperties": False,
        },
    }
