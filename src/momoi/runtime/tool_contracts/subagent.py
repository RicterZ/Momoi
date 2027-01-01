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
    }, "required": ["title", "task"], "additionalProperties": False},
}
SUBAGENT_STATUS = {
    "name": "subagent_status",
    "description": (
        "查询 Worker 任务的状态、排队位置、实时执行进展（当前正在跑的工具、已运行/静默耗时、最近步骤与思考摘要）和结果。"
        "当用户询问后台任务跑到哪一步、是否卡住、或刚完成的任务具体做了什么时，先调用本工具查看再回答。"
        "省略 task_id 时列出当前渠道最近的任务（含运行中任务的实时进展）。"
    ),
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
SUBAGENT_STEER = {
    "name": "subagent_steer",
    "description": (
        "向运行中或阻塞等待回复的 Worker 发送 steer 指令（补充信息、调整方向、纠偏或回复其阻塞提问）。"
        "若 Worker 正在执行，会中断当前步并在同一会话中带着你的指令继续；若 Worker 处于阻塞态，会立即恢复执行。"
        "用户在后台任务运行期间发来新话时，由你自行判断是否需要调用 steer 干预，无关闲聊不必打扰 Worker。"
        "Worker 看不到聊天记录，指令要写清楚；要彻底终止任务用 subagent_cancel。"
    ),
    "input_schema": {"type": "object", "properties": {
        "task_id": {"type": "string", "minLength": 1},
        "message": {"type": "string", "minLength": 1, "maxLength": 2000},
    }, "required": ["task_id", "message"], "additionalProperties": False},
}
ARTIFACT_KINDS = ("image", "file", "video", "audio")
MAX_ARTIFACTS = 10

PLANNER_SUBAGENT_TOOLS = [CREATE_SUBAGENT, SUBAGENT_STATUS, SUBAGENT_STEER, SUBAGENT_CANCEL]
PLANNER_SUBAGENT_TOOL_NAMES = frozenset(spec["name"] for spec in PLANNER_SUBAGENT_TOOLS)
