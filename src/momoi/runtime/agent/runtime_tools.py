from collections.abc import Awaitable, Callable
from typing import Any

from ...config.heartbeat_activities import HeartbeatPlan, select_activity
from ...models import IncomingMessage, ToolCall, TurnDraft
from ..tool_contracts.context import recall_correction


def record_heartbeat_activity(
    call: ToolCall,
    *,
    heartbeat_turn: bool,
    draft: TurnDraft,
    minimum_seconds: int = 60,
    maximum_seconds: int = 86400,
) -> dict[str, object]:
    if not heartbeat_turn:
        return {"ok": False, "error": "tool_not_allowed"}
    args = call.arguments
    if (
        not isinstance(args, dict)
        or set(args) != {"activity", "result", "next_check_minutes", "reason"}
        or not isinstance(args["activity"], str)
        or not args["activity"].strip()
        or len(args["activity"]) > 300
        or not isinstance(args["result"], str)
        or len(args["result"]) > 2000
    ):
        return {"ok": False, "error": "invalid_heartbeat_activity"}
    if (
        type(args["next_check_minutes"]) is not int
        or not 1 <= args["next_check_minutes"] <= 1440
        or not minimum_seconds <= args["next_check_minutes"] * 60 <= maximum_seconds
        or not isinstance(args["reason"], str)
        or not args["reason"].strip()
        or len(args["reason"]) > 500
    ):
        return {
            "ok": False,
            "error": "invalid_heartbeat_schedule",
            "message": f"Supply next_check_minutes within {minimum_seconds}-{maximum_seconds} seconds and a nonempty reason (at most 500 characters).",
        }
    draft.heartbeat_activity = {
        key: value.strip() if isinstance(value, str) else value
        for key, value in args.items()
    }
    return {"ok": True, "state": "staged"}


async def begin_heartbeat(
    call: ToolCall,
    *,
    heartbeat_turn: bool,
    harness_started: bool,
    plan: HeartbeatPlan = HeartbeatPlan(),
) -> dict[str, object]:
    if not heartbeat_turn or harness_started:
        return {"ok": False, "error": "invalid_heartbeat_begin"}
    choice = call.arguments.get("choice")
    activity_id = call.arguments.get("activity_id")
    custom = call.arguments.get("activity")
    if choice not in {"pick", "random", "custom"}:
        return {"ok": False, "error": "invalid_heartbeat_begin", "message": "choice must be pick, random or custom."}
    if (choice == "pick") != (activity_id is not None) or (choice == "custom") != (custom is not None):
        return {"ok": False, "error": "invalid_heartbeat_begin",
                "message": "activity_id is only for pick and activity is only for custom; supply exactly the field the choice needs."}
    if choice == "custom":
        if not isinstance(custom, str) or not custom.strip():
            return {"ok": False, "error": "invalid_heartbeat_begin", "message": "custom requires a nonempty activity."}
        return {"ok": True, "state": "started", "choice": choice, "activity": {"title": " ".join(custom.split())}}
    selected, error = select_activity(plan, choice, activity_id)
    if selected is None:
        message = ("No activity has a random probability configured; choose pick, custom or rest."
                   if error == "random_heartbeat_disabled"
                   else "activity_id is not in the heartbeat activity catalog.")
        return {"ok": False, "error": error, "message": message}
    result: dict[str, object] = {
        "ok": True, "state": "started", "choice": choice,
        "activity": {"id": selected.id, "title": selected.title, "detail": selected.detail},
    }
    if choice == "random":
        result["probabilities"] = {item.id: item.probability for item in plan.activities if item.probability > 0}
    return result


async def recall_owner_context(
    call: ToolCall,
    *,
    current_events: list[IncomingMessage],
    turn_id: str,
    submit_context: Callable[
        [list[IncomingMessage], str, dict[str, Any]],
        Awaitable[dict[str, object]],
    ],
) -> dict[str, object]:
    try:
        recalled = await submit_context(current_events, turn_id, call.arguments)
    except ValueError as error:
        return {"ok": False, "error": "invalid_recall", **recall_correction(str(error))}
    return {
        "ok": True,
        "state": "recalled",
        "memory": recalled.get("memory_records", []),
        "reflection": recalled.get("reflection_records", []),
        **({"reflection_note": "复盘记忆可能过时，仅作辅助；以当前证据为准。"} if recalled.get("reflection_records") else {}),
        "episodes": recalled.get("episode_records", []),
    }
