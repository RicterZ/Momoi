"""Planner delegation to the persona-free background Worker."""

CREATE_SUBAGENT = {
    "name": "create_subagent",
    "description": (
        "把需要外部工具或耗时执行的任务派发给后台 Worker（联网搜索、MCP 服务、网页读取、命令执行、Skill、批量文件处理等）。"
        "立即返回，不等待结果；同一时间只运行一个 Worker，其余排队。"
        "Worker 没有人格、记忆和聊天记录，只能看到 task 文本，所以 task 要写清目标、已知信息、约束和需要交回的结果。"
        "派发后可先 reply 告诉用户正在处理；Worker 汇报进展或完成时，运行时会唤醒你再处理结果。"
    ),
    "input_schema": {"type": "object", "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 80,
                  "description": "任务短标题，用于状态查询和轨迹展示。"},
        "task": {"type": "string", "minLength": 1, "maxLength": 6000,
                 "description": "交给 Worker 的完整任务说明。"},
        "mcp_servers": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "maxItems": 20,
            "description": (
                "本次任务需要挂载给 Worker 的 MCP 服务名列表（见系统提示中的可用 MCP 服务目录）。"
                "按需选择以大幅缩短启动耗时并节省上下文：纯命令/脚本/文件/HTTP/联网搜索任务传 []；"
                "只需特定外部服务时只列对应服务名；不确定时可省略（默认挂载全部）。"
            ),
        },
    }, "required": ["title", "task"], "additionalProperties": False},
}
SUBAGENT_STATUS = {
    "name": "subagent_status",
    "description": "查询 Worker 任务的状态、排队位置、阶段汇报和结果。省略 task_id 时列出当前渠道最近的任务。",
    "input_schema": {"type": "object", "properties": {
        "task_id": {"type": "string", "minLength": 1},
    }, "additionalProperties": False},
}
SUBAGENT_CANCEL = {
    "name": "subagent_cancel",
    "description": "取消排队中或运行中的 Worker 任务。运行中的任务可能已有操作生效，取消后以已汇报内容为准。",
    "input_schema": {"type": "object", "properties": {
        "task_id": {"type": "string", "minLength": 1},
    }, "required": ["task_id"], "additionalProperties": False},
}
SUBAGENT_MESSAGE = {
    "name": "subagent_message",
    "description": (
        "给运行中的 Worker 发一条消息：补充信息、调整要求或询问当前进展。"
        "消息在 Worker 下一步之前插入，立即返回，不等待回答；Worker 回答时运行时会唤醒你。"
        "Worker 看不到聊天记录，消息要写清楚，不要直接转述用户原话。要停止任务用 subagent_cancel。"
    ),
    "input_schema": {"type": "object", "properties": {
        "task_id": {"type": "string", "minLength": 1},
        "message": {"type": "string", "minLength": 1, "maxLength": 2000},
    }, "required": ["task_id", "message"], "additionalProperties": False},
}
ARTIFACT_KINDS = ("image", "file", "video", "audio")
MAX_ARTIFACTS = 10

PLANNER_SUBAGENT_TOOLS = [CREATE_SUBAGENT, SUBAGENT_STATUS, SUBAGENT_MESSAGE, SUBAGENT_CANCEL]
PLANNER_SUBAGENT_TOOL_NAMES = frozenset(spec["name"] for spec in PLANNER_SUBAGENT_TOOLS)
