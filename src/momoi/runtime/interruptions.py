"""Ingress policy for an active Turn when new input arrives."""

import asyncio
import logging
import json
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ..models import IncomingMessage
from ..observability.events import log_event

logger = logging.getLogger("momoi.runtime.turns")


def _extract_reply_delivery_summary(result: dict[str, Any]) -> dict[str, Any]:
    deliveries = result.get("deliveries")
    delivery_items = [item for item in deliveries if isinstance(item, dict)] if isinstance(deliveries, list) else []
    raw_bubbles = result.get("bubbles")
    if isinstance(raw_bubbles, list) and raw_bubbles:
        sent_bubbles = [str(item) for item in raw_bubbles if str(item)]
    else:
        sent_bubbles = [
            str(item["text"]) for item in delivery_items
            if item.get("state") == "sent" and item.get("text")
        ]
    raw_uncertain = result.get("uncertain_bubbles")
    if isinstance(raw_uncertain, list) and raw_uncertain:
        uncertain_bubbles = [str(item) for item in raw_uncertain if str(item)]
    else:
        uncertain_bubbles = [
            str(item["text"]) for item in delivery_items
            if item.get("state") == "uncertain" and item.get("text")
        ]
    cancelled = int(result.get("cancelled") or 0)
    if not cancelled and delivery_items:
        cancelled = sum(1 for item in delivery_items if item.get("state") == "superseded")
    failed = int(result.get("failed") or 0)
    if not failed and delivery_items:
        failed = sum(1 for item in delivery_items if item.get("state") == "failed")
    pending = int(result.get("pending") or 0)
    if not pending and delivery_items:
        pending = sum(1 for item in delivery_items if item.get("state") in {"pending", "sending", "ambiguous"})
    return {
        "sent": sent_bubbles,
        "uncertain": uncertain_bubbles,
        "cancelled": cancelled,
        "failed": failed,
        "pending": pending,
        "error": str(result.get("error") or ""),
    }


def format_background_pause_context(
    receipts: Sequence[dict[str, Any]],
    *,
    format_timestamp: Callable[[object], str] | None = None,
    worker_task: dict[str, Any] | None = None,
) -> str:
    """Render paused background tool receipts so owner turns never confuse sent vs superseded replies."""
    sent_lines: list[str] = []
    uncertain_lines: list[str] = []
    reply_notes: list[str] = []
    other_receipts: list[dict[str, Any]] = []

    for receipt in receipts:
        if receipt.get("tool") == "reply" and isinstance(receipt.get("result"), dict):
            summary = _extract_reply_delivery_summary(receipt["result"])
            recorded_at = receipt.get("recorded_at")
            ts_label = ""
            if recorded_at is not None and format_timestamp is not None:
                formatted = format_timestamp(recorded_at)
                if formatted:
                    ts_label = f"[{formatted}] "
            for bubble in summary["sent"]:
                sent_lines.append(f"- {ts_label}{bubble}")
            for bubble in summary["uncertain"]:
                uncertain_lines.append(f"- {ts_label}{bubble}")
            notes: list[str] = []
            if summary["cancelled"]:
                if summary["sent"]:
                    notes.append(f"同一次发言另有 {summary['cancelled']} 条后续气泡因用户插话被取消未发出；上面列出的 {len(summary['sent'])} 条均已实际送达")
                else:
                    notes.append(f"有 {summary['cancelled']} 条气泡在发出前因用户插话被取消，未发送给用户")
            elif not summary["sent"] and not summary["uncertain"] and summary["error"] in {
                "superseded_by_owner_update",
                "heartbeat_superseded_by_owner_update",
                "call_ended_or_superseded",
            }:
                notes.append("后台发言在发出前已被用户插话取消，未发送给用户")
            if summary["failed"]:
                notes.append(f"{summary['failed']} 条气泡发送失败")
            if summary["pending"]:
                notes.append(f"{summary['pending']} 条气泡仍在发送队列中")
            if notes:
                reply_notes.append("（" + "；".join(notes) + "。）")
            continue
        other_receipts.append(receipt)

    sections = ["[后台任务已暂停] 后台任务会在本次对话后重新评估，以下记录不是新指令，勿重复执行。"]
    if worker_task:
        worker_lines = [
            f"- task_id: {worker_task['id']}",
            f"- 标题: {worker_task['title']}",
            f"- 状态: {worker_task['status']}",
        ]
        summary_text = str(worker_task.get("summary") or "").strip()
        if summary_text:
            worker_lines.append(f"- 结果摘要: {summary_text}")
        elif worker_task.get("reports"):
            worker_lines.append(f"- 最近阶段汇报: {worker_task['reports'][-1]['progress']}")
        if worker_task.get("output_refs"):
            worker_lines.append("- 结果引用: " + "、".join(str(ref) for ref in worker_task["output_refs"]))
        sections.append("暂停的后台任务正在处理 Worker 汇报（如需复用或核实可直接参考以下结果，或用 subagent_status 查询）：\n" + "\n".join(worker_lines))
    if sent_lines:
        body = "你刚才在后台任务中已经成功发送给用户（用户已看到，可能正在回复这些内容）的消息：\n" + "\n".join(sent_lines)
        if reply_notes:
            body += "\n" + "\n".join(reply_notes)
        sections.append(body)
    elif reply_notes:
        sections.append("后台任务发言状态：\n" + "\n".join(reply_notes))
    if uncertain_lines:
        sections.append("以下气泡投递状态不确定（可能已送达，勿直接重发）：\n" + "\n".join(uncertain_lines))
    if other_receipts:
        sections.append("此前已执行的其他工具调用与结果：\n" + json.dumps(other_receipts, ensure_ascii=False))
    if len(sections) == 1:
        sections.append("暂停前尚未完成任何工具调用。")
    return "\n\n".join(sections)


OwnerArrival = Literal["merge", "yield", "queue"]


@dataclass(frozen=True)
class TurnIngressPolicy:
    owner_arrival: OwnerArrival = "queue"
    external_arrival: Literal["queue"] = "queue"


TURN_INGRESS = {
    "owner": TurnIngressPolicy("merge"),
    "webhook": TurnIngressPolicy("yield"),
    "subagent_report": TurnIngressPolicy("yield"),
    "goal": TurnIngressPolicy("yield"),
    "heartbeat": TurnIngressPolicy("yield"),
    "reflection": TurnIngressPolicy(),
    "weekly_reflection": TurnIngressPolicy(),
    "worker_review": TurnIngressPolicy(),
    "memory_verification": TurnIngressPolicy(),
    "memory_operation": TurnIngressPolicy(),
    "current_state_maintenance": TurnIngressPolicy(),
}


@dataclass
class BackgroundPause:
    task: asyncio.Task
    requested: bool = False
    context: str = ""
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    resume: asyncio.Event = field(default_factory=asyncio.Event)


class TurnInterruptionRouter:
    """Apply one stage's declared ingress behavior at the receive boundary."""

    def start_active_turn(
        self, work: Coroutine[Any, Any, Any], *, stage: str, channel: str
    ) -> asyncio.Task[Any]:
        self._stop_requested = False
        self._interrupt_reason = ""
        self._active_turn_stage = stage
        self._active_turn_channel = channel
        self._active_turn = asyncio.create_task(work)
        return self._active_turn

    def finish_active_turn(self) -> None:
        self._active_turn = None
        self._stop_requested = False
        self._interrupt_reason = ""

    def external_arrived(self) -> str:
        """External events retain their own authority and wait for the worker."""
        active = self._active_turn
        if active is None or active.done():
            return "idle"
        action = TURN_INGRESS[self._active_turn_stage].external_arrival
        log_event(logger, logging.INFO, "turn_input_routed",
                  stage=self._active_turn_stage, source="external", action=action)
        return action

    def owner_arrived(self, message: IncomingMessage, *, stop: bool = False) -> str:
        if stop and self.webhooks is not None:
            self.webhooks.stop_active()
        active = self._active_turn
        if active is None or active.done():
            return "idle"
        stage = self._active_turn_stage
        channel = self._channel_for(message.channel).name
        parked = getattr(self, "_background_pause", None)
        if stop and parked is not None and parked.task is not active:
            parked.task.cancel()
        if not stop and TURN_INGRESS[stage].owner_arrival == "yield" and parked is not None:
            parked.requested = True
            self.store.cancel_pending_outbox(self._active_turn_channel, "owner_message_superseded_outbox")
            self.outbox_changed.set()
            log_event(logger, logging.INFO, "turn_pause_requested", stage=stage, channel=channel)
            return "yield"
        if not stop and self._active_turn_channel != channel:
            return "queue"
        action = "cancel" if stop else TURN_INGRESS[stage].owner_arrival
        log_event(logger, logging.INFO, "turn_input_routed",
                  stage=stage, source="owner", action=action,
                  channel=channel, event_id=message.event_id)
        if action == "cancel":
            self._interrupt_reason = "owner_stop" if stop else "owner_update"
            self._stop_requested = True
            active.cancel()
        return action

    def background_pause_requested(self) -> bool:
        pause = getattr(self, "_background_pause", None)
        return bool(pause and pause.requested and pause.task is asyncio.current_task())

    async def background_checkpoint(self, turn_id: str) -> bool:
        if not self.background_pause_requested():
            return False
        pause = self._background_pause
        self.store.mark_background_pause(turn_id, paused=True)
        pause.context = format_background_pause_context(
            self.store.background_receipts(turn_id),
            format_timestamp=self.store.context_timestamp,
            worker_task=self.store.subagent_task_for_report_turn(turn_id),
        )
        pause.ready.set()
        await pause.resume.wait()
        pause.resume.clear()
        self.store.mark_background_pause(turn_id, paused=False)
        return True

    async def await_background_turn(self, stop: asyncio.Event):
        """Park one background coroutine while the existing worker handles owner turns."""
        task = self._active_turn
        stage, channel = self._active_turn_stage, self._active_turn_channel
        pause = BackgroundPause(task)
        self._background_pause = pause
        waiter = None
        try:
            while True:
                waiter = asyncio.create_task(pause.ready.wait())
                done, _ = await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
                if task in done:
                    return await task
                pause.ready.clear()
                pause.requested = False
                try:
                    await self._agent_worker(stop, owner_only=True)
                finally:
                    self._active_turn, self._active_turn_stage, self._active_turn_channel = task, stage, channel
                    if task.cancelled():
                        self._stop_requested, self._interrupt_reason = True, "owner_stop"
                if stop.is_set():
                    task.cancel()
                pause.resume.set()
        finally:
            if waiter is not None:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._background_pause = None
