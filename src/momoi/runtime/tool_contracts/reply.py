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
    "description": "把本次回应意图和必要依据交给 Replyer 生成并发送实际发言；等待发送完成或被打断后返回。bubbles 只含确认发出的内容，其 [image: …]、[file: …] 等是媒体摘要，不代表发送了路径文字。deliveries 逐条返回 outbox_id、kind、已发送条目的内容 text、segment_types、state 及频道返回的 message_id（如有）；sent 表示频道确认发送，不能据此判断对方已查看或图片具体内容；failed/superseded 为失败/取消，uncertain 为投递不确定，pending/ambiguous 仍可能排队重试。发送超时仍可能在队列中，不要重复发送。",
    "input_schema": {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "minLength": 1, "maxLength": 500,
                       "description": "本次回应的唯一核心方向或反应本身，简短明确（尽量一句说清，不打包多个无关事项，不写具体台词）；称呼对方写“用户”或 SOUL 中对用户的称呼，称呼角色自己写“助手”或“我”，不用“他/她”；涉及双方处境、要求或承诺时写明主语。"},
            "tone_guidance": {"type": "string", "minLength": 1, "maxLength": 200,
                              "description": "语气与篇幅指导，例如：“轻松简短，1句话即可”、“撒娇得意，1~2句，不追问”、“只发表情或戳一戳”、“认真汇报结果，简明说清即可”；注意根据对话自然变换节奏，避免连续沿用固定气泡条数。"},
            "facts": {"type": "array", "maxItems": 16,
                      "items": {"type": "string", "minLength": 1, "maxLength": 500},
                      "description": "可选。仅填写 Replyer 看不到又必须说准的外部事实（工具结果、旧记录、时间数字、承诺边界，注明来源，未核实的标明“未核实”）。Replyer 已看到对话、本轮消息、图片和长期记忆，日常闲聊省略。"},
            "used_memory_ids": {"type": "array", "uniqueItems": True, "maxItems": 32,
                "items": {"type": "integer", "minimum": 1},
                "description": "本次回应实际遵守或引用的已见记忆 ID（包括称呼、忌口等隐式遵守）；没用到填空数组，不要把仅注入的记忆计入。"},
            "mode": {"type": "string", "enum": ["text", "voice"], "default": "text",
                     "description": "发送形式：text 为文字气泡，voice 为语音；可用能力见工具描述。"},
            "reply_to_message_id": {"type": "string", "minLength": 1,
                "description": "可选，仅 QQ 文字回应：需要突出回应某条消息时，填写当前输入或 recall、episode_read 原文 quote_targets 中的 QQ message_id（不是数据库记录 id）；普通回应省略。支持历史原文，只引用第一个文字气泡。"},
            "attachments": {
                "type": "array", "minItems": 1,
                "description": "随文字回应发送的媒体或附件，原样交给发送层；不放普通发言文本，仅用于 mode=text。",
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
