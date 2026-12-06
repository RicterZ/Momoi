"""One standard transcript and one local ID mapping for maintenance requests."""

from collections.abc import Sequence
from xml.sax.saxutils import escape, quoteattr

from ...memory.text import allocate_token_budgets, estimate_tokens
from .building import build_transcript
from .rendering import render_messages, turn_labels


def _truncate_escaped_tokens(text: str, token_budget: int) -> str:
    if token_budget <= 0 or not text:
        return ""
    if estimate_tokens(escape(text)) <= token_budget:
        return text
    marker = "…[truncated]"
    if estimate_tokens(escape(marker)) > token_budget:
        marker = ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(escape(text[:middle] + marker)) <= token_budget:
            low = middle
        else:
            high = middle - 1
    if low == 0 and marker:
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            if estimate_tokens(escape(text[:middle])) <= token_budget:
                low = middle
            else:
                high = middle - 1
        return text[:low]
    return text[:low] + marker


def maintenance_dialogue(
    store,
    rows,
    required_turn_ids,
    *,
    token_budget: int | None = None,
    priority_turn_ids: Sequence[str] | set[str] | None = None,
):
    """One chronological evidence message from persisted speech, without journals."""
    transcript = build_transcript(rows, timezone=store.timezone, tool_activity={})
    labels = turn_labels([*transcript.orphaned, *transcript.groups])
    for identifier in required_turn_ids:
        labels.setdefault(identifier, f"T-{len(labels) + 1}")
    entries: list[dict[str, str]] = []
    seen = set()
    for row in rows:
        identifier = str(row["turn_id"])
        role = str(row.get("role") or "")
        if role not in {"user", "assistant"} or identifier not in labels:
            continue
        if role == "assistant" and str(row.get("delivery_state") or "delivered") not in {
            "delivered", "uncertain", "queued"
        }:
            continue
        seen.add(identifier)
        attrs = f' turn={quoteattr(labels[identifier])} message_id={quoteattr(str(row["id"]))}'
        attrs += ' time=' + quoteattr(store.context_timestamp(float(row["created_at"])))
        if role == "assistant":
            attrs += ' delivery=' + quoteattr(str(row.get("delivery_state") or "unknown"))
        speaker = "OWNER" if role == "user" else "ASSISTANT"
        entries.append({
            "turn_id": identifier,
            "prefix": f"<speech{attrs}>{speaker}: ",
            "suffix": "</speech>",
            "content": str(row.get("content") or ""),
        })
    empty_turns = [
        f'<turn id={quoteattr(labels[identifier])} evidence="none" />'
        for identifier in required_turn_ids
        if identifier not in seen
    ]

    def _render(items: Sequence[dict[str, str]]) -> str:
        lines = ["<conversation_history>"]
        for item in items:
            lines.append(f"{item['prefix']}{escape(item['content'])}{item['suffix']}")
        lines.extend(empty_turns)
        lines.append("</conversation_history>")
        return "\n".join(lines)

    rendered = _render(entries)
    if token_budget is None:
        return [{"role": "user", "content": rendered}], labels

    budget = max(1, int(token_budget))
    if estimate_tokens(rendered) <= budget:
        return [{"role": "user", "content": rendered}], labels

    priority_set = (
        set(priority_turn_ids)
        if priority_turn_ids is not None
        else {item["turn_id"] for item in entries}
    )

    def _shell_tokens(items: Sequence[dict[str, str]]) -> int:
        return estimate_tokens(
            _render([{**item, "content": ""} for item in items])
        )

    while entries and _shell_tokens(entries) >= budget:
        drop_index = next(
            (
                index
                for index in range(len(entries) - 1, -1, -1)
                if entries[index]["turn_id"] not in priority_set
            ),
            len(entries) - 1,
        )
        entries.pop(drop_index)

    if not entries:
        return [{"role": "user", "content": _render(entries)}], labels

    content_budget = max(0, budget - _shell_tokens(entries))
    escaped_tokens = [estimate_tokens(escape(item["content"])) for item in entries]
    primary_indices = [
        index for index, item in enumerate(entries) if item["turn_id"] in priority_set
    ]
    secondary_indices = [
        index
        for index, item in enumerate(entries)
        if item["turn_id"] not in priority_set
    ]
    allocated = [0] * len(entries)
    if primary_indices and secondary_indices:
        primary_need = sum(escaped_tokens[index] for index in primary_indices)
        secondary_need = sum(escaped_tokens[index] for index in secondary_indices)
        primary_cap = max(content_budget - secondary_need, (content_budget * 3) // 4)
        primary_budget = min(primary_need, primary_cap)
        secondary_budget = max(0, content_budget - primary_budget)
        primary_alloc = allocate_token_budgets(
            [escaped_tokens[index] for index in primary_indices], primary_budget
        )
        secondary_alloc = allocate_token_budgets(
            [escaped_tokens[index] for index in secondary_indices], secondary_budget
        )
        for index, limit in zip(primary_indices, primary_alloc, strict=True):
            allocated[index] = limit
        for index, limit in zip(secondary_indices, secondary_alloc, strict=True):
            allocated[index] = limit
    else:
        allocated = allocate_token_budgets(escaped_tokens, content_budget)

    trimmed_entries = [
        {
            **item,
            "content": (
                _truncate_escaped_tokens(item["content"], limit)
                if escaped_tokens[index] > limit
                else item["content"]
            ),
        }
        for index, (item, limit) in enumerate(zip(entries, allocated, strict=True))
    ]
    return [{"role": "user", "content": _render(trimmed_entries)}], labels


def maintenance_transcript(store, rows, required_turn_ids, *, window=None, include_activity=True,
                           replay_native=False):
    activity = store.turn_activity(list(dict.fromkeys(
        [str(row["turn_id"]) for row in rows] + list(required_turn_ids)
    ))) if include_activity else {}
    if window is not None:
        activity = {
            turn_id: [record for record in records if window[0] <= record["at"] < window[1]]
            for turn_id, records in activity.items()
        }
        if replay_native:
            activity = {key: [record for record in records if record.get("name") != "recall"]
                        for key, records in activity.items()}
    transcript = build_transcript(rows, timezone=store.timezone, tool_activity=activity)
    groups = [*transcript.orphaned, *transcript.groups]
    labels = turn_labels(groups)
    messages = render_messages(
        groups, timezone=store.timezone, tool_activity=activity, labels=labels,
        # Partial boundary turns retain their window-filtered speech fallback.
        native_exchanges=(
            (store.turn_exchanges(list(labels), window=window) if window is not None
             else store.turn_exchanges(list(labels)))
            if replay_native
            else None
        ),
    )
    if messages and messages[0]["role"] == "assistant":
        messages.insert(0, {"role": "user", "content": "<conversation_history />"})
    # Silent background Turns can have no visible timeline record at all.
    # Give them an explicit empty reference, never fabricate speech or replay tools.
    for turn_id in required_turn_ids:
        if turn_id not in labels:
            labels[turn_id] = f"T-{len(labels) + 1}"
            messages.append({
                "role": "user",
                "content": f"<turn id={quoteattr(labels[turn_id])} evidence=\"none\" />",
            })
    return messages, labels
