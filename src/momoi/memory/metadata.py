"""Controlled topic metadata. Catalog IDs and descriptions belong to the caller."""
from collections.abc import Mapping
from types import MappingProxyType
from typing import NotRequired, TypedDict
import unicodedata
import re
from re import _parser, _constants


TRIGGER_SELECTION_DESCRIPTION = (
    "触发词的定义：看到用户说这个词，就会想起来的事情。判断用户下次说什么时需要想起这条记忆，选择这样的日常聊天入口，而不是从记忆正文提取内容关键词或分类标签。"
    "通常只选1个；仅当第二个覆盖明显不同的聊天入口时才选2个，不凑数，无合适词可为空。"
    "优先从用户原话选择，结合所提供的附近对话和用户解释判断这个词的实际用法；不能只看记忆摘要。没有附近对话时，不臆造上下文。原话是理解用法的依据，不是必须照抄的词表。先考虑相关话题刚开始时用户会怎样说，不要等用户复述记忆结论、明确指出问题或使用专业分类名后才能想起。"
    "选择能覆盖相关日常说法的最简入口：细分类别、做法或状态若会漏掉同一话题的普通说法，优先其自然领域词；但不能扩大到无关领域。词脱离原对话后仍应指向适用话题，不用跨领域的抽象词代替具体主题。不要选‘小桃’‘老师’等跨话题通用称呼或虚词。"
    "允许自然口语、简称和拟声词，不要求逐字出现在证据中；不堆叠同义词，不推测原因、后果或无关场景。"
    "触发词应稳定：即使具体数值或当前状态变化，仍能让人想起这件事；不因某个词出现在原话中就照搬易变细节。选择所谈事情的稳定入口，例如体重记录用‘体重’，不用‘70kg’。禁止测量值、日期、时刻、数量、金额及其带单位形式，固定专名除外。"
)


# Model-authored triggers share one contract; storage still accepts legacy lists.
TRIGGER_INPUT_SCHEMA = {
    "type": "array", "maxItems": 4, "uniqueItems": True,
    "items": {"type": "string", "minLength": 1, "maxLength": 40},
    "examples": [["体重"], ["（$"], ["猫", "狗"], ["洗衣", "烘干", "洗好"], [r"\|$"]],
    "description": (
        TRIGGER_SELECTION_DESCRIPTION
        + "对于 webhook 或 goal:<ID> 等领域（scoped）记忆，triggers 作为注入闸门词，匹配当前事件正文或 Goal 任务文本：留空 [] 表示该领域常驻（每次进入该领域都注入，仅用于通用规则）；填写具体稳定的设备名、来源名或事件关键词（1–4 个，如 [\"洗衣\",\"烘干\",\"洗好\"]）则仅在命中时注入，避免无关事件混入噪声。全局 recall 记忆仍保持精简（通常 1–2 个）。"
        "支持 Python 正则搜索（中文和 Unicode），例如‘（$’匹配中文左括号结尾；普通词仍可直接填写。正则元字符作为字面字符时需转义。"
        "不支持正则‘或者’分支：例如猫|狗应拆成数组 [\"猫\",\"狗\"]，因为多个触发词已经表示任一命中。符号 | 可单独填写，或用 \\|、[|] 匹配。禁止匹配空文本或几乎任意文本的宽泛规则，例如 .*、.+、^、$；它们会让无关聊天也注入记忆。"
        "为避免阻塞，只支持一个针对单个字符或字符组的重复；不支持嵌套重复、多个重复、前后查找或反向引用。单个重复最多匹配1000个字符。"
        "命中仅提供相关记忆，当前意图仍由上下文判断。工具名或内部流程名不是日常聊天入口；没有自然入口的全局规则或需要域内常驻的领域规则可为空，不为每条记忆强配触发词。"
    ),
}


PRACTICE_META_FIELDS = ("verification", "basis", "pitfalls")
PRACTICE_META_SCHEMA = {
    "verification": {"type": "string", "enum": ["verified", "unverified"]},
    "basis": {"type": "string", "minLength": 1, "maxLength": 500,
              "description": "验证依据：必须填写所提供 execution_evidence 中的完整 ID；用户口述不构成执行验证。"},
    "pitfalls": {"type": "array", "maxItems": 3,
                 "items": {"type": "string", "minLength": 1, "maxLength": 200}},
}


def validate_practice_meta(meta):
    if "verification" in meta and meta["verification"] not in ("verified", "unverified"):
        raise ValueError("verification must be verified or unverified")
    if "basis" in meta and (not isinstance(meta["basis"], str) or not meta["basis"].strip()
                            or len(meta["basis"]) > 500):
        raise ValueError("basis must be a nonempty string of at most 500 characters")
    if meta.get("verification") == "verified" and not meta.get("basis"):
        raise ValueError("verified practice requires basis")
    if "pitfalls" in meta and (not isinstance(meta["pitfalls"], list) or len(meta["pitfalls"]) > 3
            or any(not isinstance(item, str) or not item.strip() or len(item) > 200
                   for item in meta["pitfalls"])):
        raise ValueError("pitfalls must contain at most three short nonempty strings")


class MemoryMeta(TypedDict):
    tags: list[str]
    scope: str
    triggers: NotRequired[list[str]]
    verification: NotRequired[str]
    basis: NotRequired[str]
    pitfalls: NotRequired[list[str]]


class MemoryFilters(TypedDict, total=False):
    tags_any: list[str]
    kinds: list[str]
    scope: str


# Worker practices reach Workers through their task; the Planner never searches them.
WORKER_SCOPE = "worker"


def validate_scope(scope):
    if not isinstance(scope, str) or len(scope) > 200 or scope != scope.strip() or any(ord(c) < 32 for c in scope):
        raise ValueError("invalid memory scope")
    return scope


def normalize_trigger(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def validate_trigger_pattern(word):
    escaped = False
    in_class = False
    for char in word:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "[":
            in_class = True
        elif char == "]":
            in_class = False
        elif char == "|" and not in_class and word != "|":
            raise ValueError(f"触发正则 {word!r} 被拒绝：‘或者’分支重复了多个触发词的功能。请拆成多个触发词，例如猫|狗改为 [\"猫\",\"狗\"]；匹配符号 | 请使用 \\| 或 [|]，也可单独填写 |")
    if word == "|":
        return
    try:
        pattern = re.compile(word, re.IGNORECASE)
    except re.error:
        # Preserve existing literal phrases with unescaped punctuation.
        return
    repeats = 0

    def check(nodes):
        nonlocal repeats
        for operation, argument in nodes:
            if operation in {_constants.MAX_REPEAT, _constants.MIN_REPEAT, _constants.POSSESSIVE_REPEAT}:
                repeats += 1
                minimum, maximum, child = argument
                if (repeats > 1 or len(child) != 1
                        or child[0][0] not in {_constants.LITERAL, _constants.NOT_LITERAL, _constants.IN, _constants.ANY}
                        or minimum > 1000 or (maximum != _constants.MAXREPEAT and maximum > 1000)):
                    raise ValueError(f"触发正则 {word!r} 被拒绝：重复结构可能产生大量回溯。只支持一个针对单个字符或字符组的重复，例如 你好\\s*，不支持嵌套重复或多个重复")
            elif operation == _constants.SUBPATTERN:
                check(argument[3])
            elif operation == _constants.ATOMIC_GROUP:
                check(argument)
            elif operation in {_constants.ASSERT, _constants.ASSERT_NOT, _constants.GROUPREF, _constants.GROUPREF_EXISTS, _constants.BRANCH}:
                raise ValueError(f"触发正则 {word!r} 被拒绝：不支持前后查找、反向引用或分支，请改用具体词语和简单字符匹配")

    check(_parser.parse(word, re.IGNORECASE))
    if pattern.search("") is not None:
        raise ValueError(f"触发正则 {word!r} 过于宽泛：它能匹配空文本，任何消息都可能命中并注入记忆。请加入具体词语或字符，例如匹配中文左括号结尾使用 （$，不要使用 .*")
    probes = ("你好", "今天下雨", "hello", "12345", "abc中文", "🌸🐈", "。！？", " \n")
    if sum(pattern.search(text) is not None for text in probes) >= 5:
        raise ValueError(f"触发正则 {word!r} 过于宽泛：它能匹配大量无关文本，会导致无关聊天注入记忆。请限定具体词语、字符或句式，例如 （$ 或 ^你好$，不要使用 .+")


def validate_triggers(value):
    if (not isinstance(value, list) or len(value) > 8
            or any(not isinstance(word, str) or not word.strip() or word != word.strip()
                   or len(word) > 40 or any(ord(c) < 32 for c in word) for word in value)):
        raise ValueError("triggers must be at most eight nonempty phrases of at most 40 characters")
    if len({normalize_trigger(word) for word in value}) != len(value):
        raise ValueError("memory triggers must be distinct")
    for word in value:
        validate_trigger_pattern(word)
    return list(value)


def inherited_triggers(records):
    words = {}
    for record in records:
        for word in record.get("meta", {}).get("triggers", []):
            words.setdefault(normalize_trigger(word), word)
    return validate_triggers(list(words.values()))


class TagCatalog:
    def __init__(self, tags: Mapping[str, str] | None = None) -> None:
        values = dict(tags or {})
        if any(not isinstance(key, str) or not key.strip()
               or not isinstance(description, str) or not description.strip()
               for key, description in values.items()):
            raise ValueError("tag IDs and descriptions must be nonempty strings")
        self.tags = MappingProxyType(values)

    @staticmethod
    def _values(values, allowed, name):
        if (not isinstance(values, list)
                or any(not isinstance(value, str) or value not in allowed for value in values)
                or len(set(values)) != len(values)):
            raise ValueError(f"{name} must be an array of distinct predefined values")
        return sorted(values)

    def validate(self, meta: object) -> MemoryMeta:
        if not isinstance(meta, dict) or set(meta) - {"tags", "scope", "triggers", *PRACTICE_META_FIELDS}:
            raise ValueError("invalid memory meta fields")
        tags = self._values(meta.get("tags", []), self.tags, "tags")
        if len(tags) > 3:
            raise ValueError("memory accepts at most three tags")
        result = {"tags": tags, "scope": validate_scope(meta.get("scope", ""))}
        if "triggers" in meta:
            result["triggers"] = validate_triggers(meta["triggers"])
        validate_practice_meta(meta)
        result.update({key: meta[key] for key in PRACTICE_META_FIELDS if key in meta})
        return result

    def filters(self, filters: object) -> MemoryFilters:
        from .storage.records import MEMORY_KINDS

        if filters is None:
            return {"tags_any": [], "kinds": [], "scope": ""}
        if not isinstance(filters, dict) or set(filters) - {"tags_any", "kinds", "scope"}:
            raise ValueError("memory filters only accept tags_any, kinds and scope")
        return {
            "tags_any": self._values(filters.get("tags_any", []), self.tags, "tags_any"),
            "kinds": self._values(filters.get("kinds", []), MEMORY_KINDS, "kinds"),
            "scope": validate_scope(filters.get("scope", "")),
        }


# Episode triggers recall facts from generated replies, not user-message entry points.
EPISODE_TRIGGER_INPUT_SCHEMA = {
    "type": "array", "maxItems": 2, "uniqueItems": True,
    "items": {"type": "string", "minLength": 1, "maxLength": 40},
    "description": "\n".join((
        "话题触发词是条件反射式的联想钩子，用来减少主动 recall 的成本：当后续对话或回复自然提到这个词时，系统自动把本话题浮现出来。只按普通文本包含匹配，忽略英文大小写和全半角差异，不支持正则表达式。",
        "",
        "原则：宁缺毋滥，不要误写。误写的词会在无关对话里反复刷屏、挤占名额；如果本话题不属于值得自动浮现的类型，直接留空交给记忆或主动 recall。但对明确符合条件的高价值话题，应当果断填写。",
        "",
        "第一步，判断是否值得设触发词。设想几个月后，对话里自然提到某个词时，一个熟悉双方的人会不会立刻联想到本话题，而且这段联想能帮上忙或自然接上话？",
        "应当填写的核心内容：",
        "- 印象深刻、有记忆点的共同经历（不必包含规则或结论）；",
        "- 对方作出的承诺或约定、明确的长期偏好或健康/行为禁忌、被纠正过的错误认识或词义、专属暗语，以及仍需跟进的事项或安排；",
        "- 围绕特定稀缺对象（具体作品、产品、软件、服务、工具、项目、药物、财务事项等）作出的决定，以及查询、排查、设置或计算得出、之后仍会用到的结论。",
        "应当留空的核心内容：",
        "- 某个时刻的状态播报、数量/库存记录、日常饮食行程与琐事；",
        "- 家中日常高频设备与物品的提醒、告警、误报、排查经过或使用规则（这类交给记忆或需要时主动 recall）；",
        "- 玩笑、调情和亲密互动，以及对分享的图片、视频、文章、梗的即时反应。",
        "判断只看话题的核心内容；核心属于留空类型时，即使中间顺带提到了数字、物件或结论，也返回空数组。",
        "",
        "第二步，选「联想钩子」。默认只填一个词；只有当话题里确实包含两个彼此独立的对象或关键要素、缺了第二个就会漏掉另一条线索时，才填第二个。同一个对象的属性、特性、俗称、同义词、外文写法、域名、原因、背景、数值或附带动作，绝不占第二个词。",
        "对每个候选词做反向指向检验：在双方的全部对话里，提到这个词时，脑海里会直接浮现出“这一件事”，还是会浮现出一大堆别的话题或日常琐事？",
        "- 排除常驻背景：双方的自称与称呼、高频提及的作品系列或常聊人物、家中日常使用的设备和物品、宽泛地名、泛化动作与情绪。不要给常驻背景硬拼后缀去生造复合词；只有当话题本身天然存在另一个独立、稀缺、日常会自然说出口的具体切面（例如一段经历里独特的载体或角色）时，才改选那个切面，否则直接留空。",
        "- 命名形式：围绕具体事物展开时，用该事物本身的简短规范名（保留区分不同对象的品牌、型号、平台或作品限定，不加书名号，不带版本、礼盒、预购、订单、地点、时间、频率等尾缀，也不要丢掉本体只写尾缀）；围绕共同经历且背景属于高频词时，选这段经历里最有辨识度、日常会自然说出口的具体名词（不必是主语）。",
        "",
        "禁止作为触发词：照抄的标题、长称、视频名或原话句子；用户的口误或被纠正前的叫法；助手或系统自身的架构术语、设计概念、功能名、模块名、配置键、文件名、域名、编号；单独的数值或时间。",
        "",
        "触发词不能作为证据去补造事实；保留事实中的归属、承诺、纠正和不确定性。",
    )),
}


def validate_episode_triggers(value):
    if (not isinstance(value, list) or len(value) > 2
            or any(not isinstance(word, str) or not word.strip() or word != word.strip()
                   or len(word) > 40 or any(ord(c) < 32 for c in word) for word in value)):
        raise ValueError("episode triggers must be at most two nonempty phrases of at most 40 characters")
    if len({normalize_trigger(word) for word in value}) != len(value):
        raise ValueError("episode triggers must be distinct")
    return list(value)


def blacklisted_triggers(triggers, blacklist):
    blocked = {normalize_trigger(word) for word in blacklist}
    return [word for word in triggers if normalize_trigger(word) in blocked]
