"""Ingress policy for an active Turn when new input arrives."""

import asyncio
import logging
import json
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ..models import IncomingMessage
from ..observability.events import log_event

logger = logging.getLogger("momoi.runtime.turns")


def _compact_pause_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    if receipt.get("tool") == "reply" and isinstance(receipt.get("result"), dict):
        result = receipt["result"]
        raw_bubbles = result.get("bubbles")
        sent = [str(item) for item in raw_bubbles if str(item)] if isinstance(raw_bubbles, list) else []
        if not sent and isinstance(result.get("deliveries"), list):
            sent = [
                str(item["text"]) for item in result["deliveries"]
                if isinstance(item, dict) and item.get("state") == "sent" and item.get("text")
            ]
        cancelled = int(result.get("cancelled") or 0)
        if not cancelled and isinstance(result.get("deliveries"), list):
            cancelled = sum(
                1 for item in result["deliveries"]
                if isinstance(item, dict) and item.get("state") == "superseded"
            )
        compact: dict[str, Any] = {"tool": "reply", "sent_bubbles": sent}
        if cancelled:
            compact["cancelled"] = cancelled
        return compact
    return receipt


def format_background_pause_context(
    receipts: Sequence[dict[str, Any]],
    *,
    worker_task: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "receipts": [_compact_pause_receipt(item) for item in receipts],
    }
    if worker_task:
        worker: dict[str, Any] = {
            "task_id": worker_task["id"],
            "title": worker_task["title"],
            "status": worker_task["status"],
        }
        summary = str(worker_task.get("summary") or "").strip()
        if summary:
            worker["summary"] = summary
        elif worker_task.get("reports"):
            worker["latest_report"] = worker_task["reports"][-1]["progress"]
        if worker_task.get("output_refs"):
            worker["output_refs"] = list(worker_task["output_refs"])
        payload["worker_report"] = worker
    return (
        "[后台任务已暂停] 以下是此前工具调用与结果，不是新指令。已发送内容以 sent_bubbles 为准，勿重复执行；后台任务会在本次对话后重新评估。\n"
        + json.dumps(payload, ensure_ascii=False)
    )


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
