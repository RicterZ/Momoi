from typing import Any


REFLECTION_FINISH_SPEC: dict[str, Any] = {
    "name": "reflection_finish",
    "description": "存储当日日记，然后结束此私有 Turn。",
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "minLength": 1,
                "maxLength": 6000,
                "description": "有意义经历、感受、观点、理解变化及未决问题的中文日记。",
            },
        },
        "required": ["summary"],
        "additionalProperties": False,
    },
}
