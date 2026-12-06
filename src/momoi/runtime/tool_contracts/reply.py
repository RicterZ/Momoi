import copy

from .conversation import CHANNEL_BUBBLE_SCHEMA


MEDIA_BUBBLE_SCHEMA = copy.deepcopy(CHANNEL_BUBBLE_SCHEMA["oneOf"][1:])
# A text-only segment would bypass expression generation; captions may accompany media.
MEDIA_BUBBLE_SCHEMA[0]["properties"]["segments"]["contains"] = {
    "properties": {"type": {"not": {"enum": ["text", "reply", "at"]}}},
    "required": ["type"],
}

REPLY_TOOL_SPEC = {
    "name": "reply",
    "description": "将回应意图与必要依据交给 Replyer 生成并发送，等待完成或被打断后返回。bubbles 为确认发出的内容（[image: …]/[file: …] 为媒体摘要）；deliveries 含 outbox_id、kind、text、segment_types、state 及频道 message_id（sent 仅表示频道已发出，failed/superseded 为失败/取消，uncertain/pending/ambiguous 仍可能已发或排队重试，超时勿重复发送）。",
    "input_schema": {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "minLength": 1, "maxLength": 500,
                       "description": "本次回应的唯一核心方向，简短明确、不写台词；指称规则见系统提示词（涉及双方处境或承诺时写明主语）。"},
            "tone_guidance": {"type": "string", "minLength": 1, "maxLength": 200,
                              "description": "语气与篇幅指导（如“轻松简短，1句话”、“只发表情/戳一戳”、“认真简明汇报”）；随对话自然变换节奏。"},
            "facts": {"type": "array", "maxItems": 16,
                      "items": {"type": "string", "minLength": 1, "maxLength": 500},
                      "description": "可选，仅填 Replyer 不可见且必须说准的外部事实（注明来源，未核实标“未核实”）；日常闲聊省略。"},
            "used_memory_ids": {"type": "array", "uniqueItems": True, "maxItems": 32,
                "items": {"type": "integer", "minimum": 1},
                "description": "本次回应实际遵守或引用的已见记忆 ID（含隐式遵守）；未用到填空数组，不计入仅注入未使用的记忆。"},
            "mode": {"type": "string", "enum": ["text", "voice"], "default": "text",
                     "description": "发送形式：text（文字气泡）或 voice（语音）；可用性以当前渠道能力为准。"},
            "reply_to_message_id": {"type": "string", "minLength": 1,
                "description": "可选，仅 QQ 文字回应：引用目标的 QQ message_id（非数据库 id），只作用于首个文字气泡；普通回应省略。"},
            "attachments": {
                "type": "array", "minItems": 1,
                "description": "随文字回应原样发送的媒体或附件（仅 mode=text，不放普通发言文本）。",
                "items": {"oneOf": [
                    *MEDIA_BUBBLE_SCHEMA,
                ]},
            },
        },
        "required": ["intent", "tone_guidance"],
        "additionalProperties": False,
        "allOf": [{"if": {"properties": {"mode": {"const": "voice"}}, "required": ["mode"]},
                   "then": {"not": {"anyOf": [{"required": ["attachments"]}, {"required": ["reply_to_message_id"]}]}}}],
    },
}
