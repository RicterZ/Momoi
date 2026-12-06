import json
from collections.abc import Mapping, Sequence
from xml.etree.ElementTree import Element, SubElement, tostring
from xml.sax.saxutils import escape, quoteattr


def _attributes(values: dict[str, object]) -> str:
    return "".join(
        f" {key}={quoteattr(str(value))}"
        for key, value in values.items()
        if value is not None and value != ""
    )


def turn_label_ranges(values: list[str]) -> str:
    numbers = sorted(
        {
            int(value[2:])
            for value in values
            if value.startswith("T-") and value[2:].isdigit()
        }
    )
    ranges: list[str] = []
    start = previous = 0
    for number in numbers:
        if not start:
            start = previous = number
            continue
        if number == previous + 1:
            previous = number
            continue
        ranges.append(f"T-{start}" if start == previous else f"T-{start}..T-{previous}")
        start = previous = number
    if start:
        ranges.append(f"T-{start}" if start == previous else f"T-{start}..T-{previous}")
    return ",".join(ranges)


def recent_episode_lines(
    items: list[dict[str, object]], labels: dict[str, str]
) -> str:
    lines: list[str] = []
    for episode in items:
        episode_labels = turn_label_ranges(
            [
                labels[turn_id]
                for turn_id in episode.get("turn_ids") or []
                if turn_id in labels
            ]
        )
        attributes = _attributes({
            "id": episode["id"], "turns": episode_labels,
            "last_activity": episode.get("last_activity_timestamp"),
            "summary_state": episode.get("summary_state") if episode.get("summary_state") != "ready" else None,
        })
        summary = str(episode.get("narrative_summary") or "").strip()
        body = f"<title>{escape(str(episode['title'])[:120])}</title>"
        if episode.get("summary_state") == "partial":
            summary = "此话题的早期对话已移出 transcript，后续对话仍在近期记录中；需要早期细节时用 episode_read 读取。"
        elif episode.get("summary_state") == "pending":
            summary = "话题摘要尚未生成，原始对话仍可通过 episode_read 读取。"
        body += f"<summary>{escape(summary)}</summary>"
        lines.append(f"<episode{attributes}>{body}</episode>")
    return "\n".join(lines)


def due_goal_lines(
    goal: Mapping[str, object],
    *,
    scheduled_review_at: str,
    owner_idle_gap: str = "",
) -> str:
    attributes = {
        key: str(goal[key])
        for key in ("id", "status")
        if goal.get(key) not in (None, "")
    }
    if scheduled_review_at:
        attributes["review_at"] = scheduled_review_at
    record = Element("goal", attributes)
    for tag, field in (
        ("title", "title"),
        ("success_criteria", "success_criteria"),
        ("next_action", "next_action"),
        ("waiting_for", "waiting_for"),
        ("result", "latest_result"),
    ):
        value = goal.get(field)
        if value is not None and str(value).strip():
            SubElement(record, tag).text = str(value)

    schedule = goal.get("schedule")
    if isinstance(schedule, Mapping):
        schedule_attributes = (
            {"kind": str(schedule["kind"])}
            if schedule.get("kind") not in (None, "")
            else {}
        )
        times = (
            [str(value) for value in schedule.get("times") or () if str(value)]
            if schedule.get("kind") == "daily"
            and isinstance(schedule.get("times"), Sequence)
            and not isinstance(schedule.get("times"), (str, bytes))
            else []
        )
        if schedule.get("kind") != "daily" and schedule.get("every_seconds") is not None:
            schedule_attributes["every_seconds"] = str(schedule["every_seconds"])
        if schedule_attributes or times:
            schedule_node = SubElement(
                record,
                "schedule",
                schedule_attributes,
            )
            for value in times:
                SubElement(schedule_node, "time").text = value
    xml = tostring(record, encoding="unicode")
    if owner_idle_gap:
        gap_node = Element("owner_idle_gap")
        gap_node.text = owner_idle_gap
        xml += "\n" + tostring(gap_node, encoding="unicode")
    return xml


def heartbeat_self_state_lines(value: str = "{}", *, current_time: str = "") -> str:
    try:
        state = json.loads(value)
    except (TypeError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    lines: list[str] = [f"<time now={quoteattr(current_time)} />"] if current_time else []
    if "affinity" in state:
        lines.append(f"<affinity>{escape(str(state["affinity"]))}/100</affinity>")
    if state.get("last_heartbeat_at"):
        lines.append(f'<heartbeat at={quoteattr(str(state["last_heartbeat_at"]))} />')
    return "\n".join(lines)


