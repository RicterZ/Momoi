from collections.abc import Mapping, Sequence
from typing import Any
from xml.sax.saxutils import escape, quoteattr
import json

NON_ASCII_TOKENS_PER_CHAR = 1.8
IMAGE_BLOCK_TOKEN_ESTIMATE = 1600


class TextSizer:
    def estimate(self, text: str) -> int:
        ascii_chars = len(text.encode("ascii", errors="ignore"))
        non_ascii_chars = len(text) - ascii_chars
        # Exact ceiling of (non_ascii_chars * 1.8 + ascii_chars / 4) without float drift.
        return max(1, (non_ascii_chars * 36 + ascii_chars * 5 + 19) // 20)


def strip_embedded_image_data(
    value: Any, *, _in_image_block: bool = False
) -> tuple[Any, int]:
    """Remove transport-only image bytes and count image blocks for token estimates."""
    if isinstance(value, list):
        sanitized_list = []
        image_count = 0
        for item in value:
            cleaned, count = strip_embedded_image_data(
                item, _in_image_block=_in_image_block
            )
            sanitized_list.append(cleaned)
            image_count += count
        return sanitized_list, image_count
    if not isinstance(value, dict):
        return value, 0

    block_type = value.get("type")
    is_image_block = isinstance(block_type, str) and (
        (block_type == "image" and ("source" in value or "data" in value))
        or (block_type in {"image_url", "input_image"} and "image_url" in value)
    )
    embedded_source = block_type == "base64" and isinstance(
        value.get("data"), str
    )
    child_in_image = _in_image_block or is_image_block
    image_count = 1 if (is_image_block and not _in_image_block) else 0
    if embedded_source and not child_in_image:
        image_count += 1

    sanitized: dict[Any, Any] = {}
    for key, item in value.items():
        if isinstance(key, str) and key.startswith("_"):
            continue
        if embedded_source and key == "data":
            sanitized[key] = ""
        elif (
            key in {"url", "file", "image_url"}
            and isinstance(item, str)
            and item.startswith("data:image/")
            and ";base64," in item[:100]
        ):
            sanitized[key] = item.split(";base64,", 1)[0] + ";base64,"
            if not child_in_image:
                image_count += 1
        else:
            cleaned, count = strip_embedded_image_data(
                item, _in_image_block=child_in_image
            )
            sanitized[key] = cleaned
            image_count += count
    return sanitized, image_count


class MemoryTextFitter:
    def __init__(self, sizer: TextSizer = TextSizer()) -> None:
        self.sizer = sizer

    def truncate(self, text: str, token_budget: int) -> str:
        if token_budget <= 0:
            return ""
        if self.sizer.estimate(text) <= token_budget:
            return text
        marker = "…[truncated]"
        if self.sizer.estimate(marker) > token_budget:
            marker = ""
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if self.sizer.estimate(text[:middle] + marker) <= token_budget:
                low = middle
            else:
                high = middle - 1
        return text[:low] + marker

    def excerpt(self, text: str, terms: set[str], token_budget: int) -> str:
        if token_budget <= 0:
            return ""
        if self.sizer.estimate(text) <= token_budget:
            return text
        folded = text.casefold()
        matches = [
            (folded.find(term.casefold()), term)
            for term in terms
            if term and folded.find(term.casefold()) >= 0
        ]
        if not matches:
            return self.truncate(text, token_budget)
        anchor = max(
            matches,
            key=lambda match: (
                sum(
                    len(term)
                    for position, term in matches
                    if abs(position - match[0]) <= 500
                ),
                len(match[1]),
                -match[0],
            ),
        )[0]
        marker = "…"
        marker_tokens = self.sizer.estimate(marker)
        left_budget = max(0, (token_budget - marker_tokens) // 3)
        left = text[:anchor]
        low, high = 0, len(left)
        while low < high:
            middle = (low + high) // 2
            if self.sizer.estimate(left[middle:]) <= left_budget:
                high = middle
            else:
                low = middle + 1
        prefix = left[low:]
        remaining = max(
            1,
            token_budget
            - self.sizer.estimate(prefix)
            - (marker_tokens if low else 0),
        )
        suffix = self.truncate(text[anchor:], remaining)
        return (marker if low else "") + prefix + suffix


TEXT_SIZER = TextSizer()
MEMORY_TEXT_FITTER = MemoryTextFitter(TEXT_SIZER)


def estimate_tokens(text: str) -> int:
    return TEXT_SIZER.estimate(text)


def estimate_structured_tokens(value: Any) -> int:
    sanitized, image_count = strip_embedded_image_data(value)
    text_tokens = estimate_tokens(
        json.dumps(sanitized, ensure_ascii=False, default=str)
    )
    return text_tokens + image_count * IMAGE_BLOCK_TOKEN_ESTIMATE

def truncate_tokens(text: str, token_budget: int) -> str:
    return MEMORY_TEXT_FITTER.truncate(text, token_budget)


def allocate_token_budgets(
    token_counts: Sequence[int], total_budget: int
) -> list[int]:
    """Distribute total_budget via water-filling so shorter items stay intact."""
    count = len(token_counts)
    if count == 0 or total_budget <= 0:
        return [0] * count
    alloc = [0] * count
    remaining = list(range(count))
    budget_left = int(total_budget)
    while remaining and budget_left > 0:
        share = budget_left // len(remaining)
        if share == 0:
            for index in remaining:
                if budget_left <= 0:
                    break
                if token_counts[index] > 0:
                    alloc[index] = 1
                    budget_left -= 1
            break
        fitting = [index for index in remaining if token_counts[index] <= share]
        if fitting:
            fitting_set = set(fitting)
            for index in fitting:
                alloc[index] = max(0, int(token_counts[index]))
                budget_left -= alloc[index]
            remaining = [index for index in remaining if index not in fitting_set]
        else:
            extra = budget_left - share * len(remaining)
            for position, index in enumerate(remaining):
                alloc[index] = share + (1 if position < extra else 0)
            break
    return alloc

def token_chunk(text: str, offset: int, token_budget: int) -> tuple[str, int | None]:
    if token_budget <= 0:
        raise ValueError("token budget must be positive")
    if offset < 0 or offset > len(text):
        raise ValueError("content offset is outside the message")
    remaining = text[offset:]
    if estimate_tokens(remaining) <= token_budget:
        return remaining, None
    marker = "…[continued]"
    if estimate_tokens(marker) >= token_budget:
        marker = ""
    low, high = 0, len(remaining)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(remaining[:middle] + marker) <= token_budget:
            low = middle
        else:
            high = middle - 1
    if low == 0:
        low = 1
    return remaining[:low] + marker, offset + low


def format_memory(row: Mapping[str, object]) -> str:
    meta = row.get("meta") or {}
    header = f"id={quoteattr(str(row['id']))}"
    content = escape(str(row['content']))
    if row["kind"] == "practice":
        status = meta.get("verification")
        if status:
            content += f'<verification>{escape(status)}</verification>'
        if status == "unverified":
            content += "<caution>此方法尚未验证，执行前先向用户确认。</caution>"
        if meta.get("basis"):
            content += f'<basis>{escape(meta["basis"])}</basis>'
        for pitfall in meta.get("pitfalls", []):
            content += f'<pitfall>{escape(pitfall)}</pitfall>'
    for trigger in row.get("matched_triggers") or ():
        content += f"<trigger>{escape(str(trigger))}</trigger>"
    return f"<memory {header}>{content}</memory>"
