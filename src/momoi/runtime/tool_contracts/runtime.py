from typing import Any


READ_TOOL_RESULT_SPEC: dict[str, Any] = {
    "name": "read_tool_result",
    "description": (
        '读取完整原始工具结果快照，无需重新运行工具。省略 cursor 从头读取，按 next_cursor 续读；content 为原始 JSON 文本分片，按顺序拼接可还原。omitted_fields 表示展示省略路径；完整参数深读结果也可通过其 result_ref 读取。无法读取工作区文件。'
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "result_ref": {
                "type": "string",
                "pattern": "^tr_[0-9a-f]{32}$",
                "description": '从截断的结果中复制未更改的 result_ref。',
            },
            "cursor": {
                "type": "string",
                "minLength": 1,
                "description": '前一个分片中的最新 next_cursor；首个分片可省略。',
            },
        },
        "required": ["result_ref"],
        "additionalProperties": False,
    },
}


WAIT_TOOL_SPEC = {
    "name": "wait",
    "description": "用户话未说完时，等待指定秒数再继续当前 turn；期间新消息不打断等待，暂停后台 turn 调度。结束后统一接入当前渠道的文字、图片、表情和动作。不是定时提醒工具。",
    "input_schema": {
        "type": "object", "additionalProperties": False,
        "properties": {"seconds": {
            "type": "integer", "minimum": 1, "maximum": 60,
            "description": "等待秒数：语音模式建议 5 秒，文字模式建议 10 秒；特殊情况不限定建议时长，根据上下文判断，单次最长 60 秒。",
        }},
        "required": ["seconds"],
    },
}
