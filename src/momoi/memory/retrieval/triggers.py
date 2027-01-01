"""Deterministic phrase recall, independent of embeddings and LLM selection."""
from ..metadata import normalize_trigger, validate_trigger_pattern
import re
from re import _parser, _compiler, _constants
from functools import lru_cache
from ..text import estimate_tokens


def triggered_memories(repository, text, *, limit, token_budget, scope=""):
    texts = [text] if isinstance(text, str) else list(text)
    if any(not isinstance(value, str) for value in texts):
        raise ValueError("trigger input must contain only strings")
    if limit <= 0 or token_budget <= 0:
        return []
    texts = [value for value in texts if value.strip()]
    if not texts:
        return []
    matches = []
    rows = (repository.search_rows(activation="scoped", filters={"scope": scope}) if scope
            else repository.search_rows(activation="recall"))
    for row in rows:
        words = [word for word in row["meta"].get("triggers", [])
                 if word and any(matches_trigger(word, value) for value in texts)]
        if words:
            matches.append({**row, "matched_triggers": words})
    matches.sort(key=lambda row: (
        max(len(normalize_trigger(word)) for word in row["matched_triggers"]),
        row["importance"], row["updated_at"], row["id"],
    ), reverse=True)
    selected = []
    for row in matches:
        cost = 64 + estimate_tokens(str(row["content"]) + row["key"] + " ".join(row["matched_triggers"]))
        if cost > token_budget:
            continue
        selected.append(row)
        token_budget -= cost
        if len(selected) >= limit:
            break
    return selected


def gated_scoped_memories(repository, scope, text, *, limit=12, token_budget=2400):
    """Dual-layer gate for scoped memories: empty triggers stay always-in-scope; non-empty triggers gate on text."""
    texts = [text] if isinstance(text, str) else list(text)
    if any(not isinstance(value, str) for value in texts):
        raise ValueError("trigger input must contain only strings")
    rows = repository.search_rows(activation="scoped", filters={"scope": scope})
    total = len(rows)
    if limit <= 0 or token_budget <= 0 or not rows:
        return {
            "rows": [],
            "always": [],
            "triggered": [],
            "total": total,
            "always_count": 0,
            "triggered_count": 0,
            "skipped_count": total,
        }
    active_texts = [value for value in texts if value.strip()]
    always_candidates = []
    matched_candidates = []
    for row in rows:
        triggers = [word for word in row["meta"].get("triggers", []) if word]
        if not triggers:
            always_candidates.append(row)
        elif active_texts:
            words = [word for word in triggers if any(matches_trigger(word, value) for value in active_texts)]
            if words:
                matched_candidates.append({**row, "matched_triggers": words})
    always_candidates.sort(key=lambda row: (row["kind"], row["key"], row["id"]))
    matched_candidates.sort(key=lambda row: (
        max(len(normalize_trigger(word)) for word in row["matched_triggers"]),
        row["importance"], row["updated_at"], row["id"],
    ), reverse=True)
    selected_always = []
    selected_triggered = []
    remaining_budget = token_budget
    for row in always_candidates:
        if len(selected_always) >= limit:
            break
        cost = 64 + estimate_tokens(str(row["content"]) + row["key"])
        if cost > remaining_budget:
            continue
        selected_always.append(row)
        remaining_budget -= cost
    for row in matched_candidates:
        if len(selected_always) + len(selected_triggered) >= limit:
            break
        cost = 64 + estimate_tokens(str(row["content"]) + row["key"] + " ".join(row["matched_triggers"]))
        if cost > remaining_budget:
            continue
        selected_triggered.append(row)
        remaining_budget -= cost
    selected = [*selected_always, *selected_triggered]
    return {
        "rows": selected,
        "always": selected_always,
        "triggered": selected_triggered,
        "total": total,
        "always_count": len(selected_always),
        "triggered_count": len(selected_triggered),
        "skipped_count": total - len(selected),
    }


def matches_trigger(pattern, text):
    if pattern == "|":
        return "|" in text
    try:
        validate_trigger_pattern(pattern)
    except ValueError:
        return False
    try:
        if bounded_pattern(pattern).search(text):
            return True
    except re.error:
        # Existing literal triggers may contain unescaped parentheses or brackets.
        return normalize_trigger(pattern) in normalize_trigger(text)
    if not any(char in pattern for char in r".\^$*+?{}[]|()"):
        return normalize_trigger(pattern) in normalize_trigger(text)
    return False


@lru_cache(maxsize=512)
def bounded_pattern(pattern):
    nodes = _parser.parse(pattern, re.IGNORECASE)

    def bound(items):
        for index, (operation, argument) in enumerate(items):
            if operation in {_constants.MAX_REPEAT, _constants.MIN_REPEAT, _constants.POSSESSIVE_REPEAT}:
                minimum, maximum, child = argument
                if maximum == _constants.MAXREPEAT:
                    items[index] = (operation, (minimum, max(minimum, 1000), child))
            elif operation == _constants.SUBPATTERN:
                bound(argument[3])
            elif operation == _constants.ATOMIC_GROUP:
                bound(argument)
    bound(nodes)
    return _compiler.compile(nodes, re.IGNORECASE)
