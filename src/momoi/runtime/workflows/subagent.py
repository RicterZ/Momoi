"""Persona-free background Worker driven over Agent Client Protocol (ACP).

One Worker runs at a time, concurrently with Planner turns. Momoi acts as a thin
orchestration shell: spawning/reusing a persistent ACP subprocess, creating an
isolated session + workdir per task, passing MCP servers, enforcing permission
boundaries, validating artifacts, and waking the Planner on block or completion.
"""
import asyncio
import json
import logging
import math
from collections import deque
from datetime import datetime
from pathlib import Path
from time import monotonic, time
from typing import Any
from uuid import uuid4

from ...observability.events import TRACE, log_event
from ...observability.values import compact_log_value, safe_preview
from ..acp import (
    AcpProcessExitedError,
    AcpRpcError,
    build_acp_mcp_servers,
    build_planner_followup_prompt,
    build_worker_prompt,
    evaluate_permission,
    extract_failed_mcp_server,
    parse_worker_result,
    read_only_mcp_tools,
    write_dsh_mcp_overlay,
)
from ..tool_contracts.subagent import ARTIFACT_KINDS, MAX_ARTIFACTS

logger = logging.getLogger("momoi.runtime.turns")

SUBAGENT_IDLE_POLL_SECONDS = 5
SUBAGENT_RESEND_MAX_AGE_SECONDS = 24 * 3600
SUBAGENT_MESSAGE_LIMIT = 5
SUBAGENT_MESSAGE_WINDOW_SECONDS = 60
SUBAGENT_BLOCK_DEFAULT_SECONDS = 600
SUBAGENT_BLOCK_MAX_SECONDS = 900
ACP_CANCEL_GRACE_SECONDS = 5.0


def validate_worker_artifacts(raw: Any, store: Any, workdir: Path) -> tuple[list[dict[str, str]], dict | None]:
    """Normalize Worker artifacts; each must already be deliverable by the sending layer."""
    if raw is None:
        return [], None
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_ARTIFACTS:
        return [], {"ok": False, "error": "invalid_artifacts"}
    root = workdir.resolve()
    artifacts = []
    for item in raw:
        if not isinstance(item, dict) or set(item) - {"kind", "image_id", "path", "label"}:
            return [], {"ok": False, "error": "invalid_artifact"}
        kind, label = item.get("kind"), item.get("label")
        label = " ".join(label.split()) if isinstance(label, str) else ""
        if kind not in ARTIFACT_KINDS or not label or len(label) > 200:
            return [], {"ok": False, "error": "invalid_artifact"}
        if ("image_id" in item) == ("path" in item):
            return [], {"ok": False, "error": "artifact_requires_image_id_or_path"}
        if "image_id" in item:
            image_id = item["image_id"]
            if kind != "image" or not isinstance(image_id, str) or not store.has_image(image_id):
                return [], {"ok": False, "error": "invalid_artifact_image_id", "image_id": image_id}
            artifacts.append({"kind": kind, "image_id": image_id, "label": label})
            continue
        if not isinstance(item["path"], str) or not item["path"].strip():
            return [], {"ok": False, "error": "artifact_file_not_found", "path": item["path"]}
        candidate = Path(item["path"]).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root):
            return [], {"ok": False, "error": "artifact_outside_workdir", "path": item["path"],
                        "workdir": str(root)}
        if not resolved.is_file():
            return [], {"ok": False, "error": "artifact_file_not_found", "path": item["path"]}
        artifacts.append({"kind": kind, "path": str(resolved), "label": label})
    return artifacts, None


def _collect_valid_artifacts(raw: list[dict[str, Any]], store: Any, workdir: Path, *, task_id: str) -> list[dict[str, str]]:
    """Validate each declared artifact individually, keeping valid ones and logging rejected ones."""
    valid: list[dict[str, str]] = []
    for item in raw[:MAX_ARTIFACTS]:
        checked, error = validate_worker_artifacts([item], store, workdir)
        if error is not None:
            log_event(logger, logging.WARNING, "acp_artifact_rejected", task_id=task_id, error=error)
            continue
        valid.extend(checked)
    return valid


def artifact_attachment(artifact: dict[str, str]) -> dict[str, Any]:
    data = {"image_id": artifact["image_id"]} if "image_id" in artifact else {"file": artifact["path"]}
    return {"segments": [{"type": artifact["kind"], "data": data}]}


def format_artifacts(artifacts: list[dict[str, str]]) -> list[str]:
    if not artifacts:
        return []
    return ["交回产物（发给用户时把对应片段原样放进 reply 的 attachments；没放进去就没有发送）："] + [
        f"- [{item['kind']}] {item['label']}："
        + json.dumps(artifact_attachment(item), ensure_ascii=False)
        for item in artifacts
    ]


def _format_worker_transcript_record(task: dict[str, Any]) -> str:
    lines = [
        f"Task: {task['id']} 「{task['title']}」 ({task['status']})",
        "Result: " + (str(task.get("summary") or "").strip() or "(no summary recorded)"),
    ]
    if task.get("output_refs"):
        lines.append("Output refs: " + ", ".join(str(ref) for ref in task["output_refs"]))
    if task.get("artifacts"):
        lines.append("Artifacts: " + json.dumps(task["artifacts"], ensure_ascii=False))
    return "\n".join(lines)


def _extract_tool_update_preview(update: dict[str, Any]) -> str:
    content = update.get("content")
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        inner = item.get("content")
        if isinstance(inner, dict) and isinstance(inner.get("text"), str):
            parts.append(inner["text"])
        elif isinstance(item.get("text"), str):
            parts.append(item["text"])
    return safe_preview("\n".join(parts), 800)


def _compact_tool_input_preview(raw_input: Any) -> str:
    if isinstance(raw_input, dict):
        for key in ("command", "query", "path", "url", "description", "title"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                return safe_preview(" ".join(val.split()), 160)
        return safe_preview(json.dumps(compact_log_value(raw_input, string_limit=120, item_limit=6), ensure_ascii=False), 160)
    if isinstance(raw_input, str) and raw_input.strip():
        return safe_preview(" ".join(raw_input.split()), 160)
    return ""


class SubagentWorkflow:
    def subagent_progress_snapshot(self, task: dict[str, Any], detail: bool = False) -> dict[str, Any] | None:
        """Return live in-flight progress for running tasks, or journal step summary for finished tasks."""
        task_id = str(task.get("id") or "")
        live = getattr(self, "_subagent_live_progress", {}).get(task_id)
        if live is not None:
            now = monotonic()
            snapshot: dict[str, Any] = {
                "elapsed_seconds": round(max(0.0, now - live["started_at"]), 1),
                "idle_seconds": round(max(0.0, now - live["last_activity_at"]), 1),
            }
            active = [
                {
                    "tool": item["tool"],
                    **({"input": item["input"]} if item["input"] else {}),
                    "elapsed_seconds": round(max(0.0, now - item["started_at"]), 1),
                }
                for item in live["active_tools"].values()
            ]
            if active:
                snapshot["current_tools"] = active
            if live["recent_steps"]:
                snapshot["recent_steps"] = list(live["recent_steps"])
            if live["latest_note"]:
                snapshot["latest_note"] = live["latest_note"]
            if live["usage"]:
                snapshot["context_tokens"] = dict(live["usage"])
            return snapshot
        if not detail:
            return None
        turn_id = task.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            return None
        steps = self._subagent_journal_steps(turn_id)
        return {"recent_steps": steps} if steps else None

    def _subagent_journal_steps(self, turn_id: str, *, limit: int = 8) -> list[dict[str, Any]]:
        rows = self.store._db.execute(
            "SELECT item_type, payload_json FROM turn_journal WHERE turn_id=? AND item_type IN ('tool_call', 'tool_result') ORDER BY sequence",
            (turn_id,),
        ).fetchall()
        by_id: dict[str, dict[str, Any]] = {}
        ordered: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            call_id = str(payload.get("tool_call_id") or "")
            if row["item_type"] == "tool_call":
                step: dict[str, Any] = {"tool": str(payload.get("name") or "acp_tool")}
                inp = _compact_tool_input_preview(payload.get("arguments"))
                if inp:
                    step["input"] = inp
                if call_id:
                    by_id[call_id] = step
                ordered.append(step)
            elif row["item_type"] == "tool_result" and call_id in by_id:
                step = by_id[call_id]
                step["ok"] = bool(payload.get("ok"))
                res = payload.get("result")
                if isinstance(res, str) and res.strip():
                    step["result"] = safe_preview(" ".join(res.split()), 160)
        return ordered[-limit:]
    def notify_subagents_changed(self) -> None:
        self._subagent_changed.set()

    def cancel_running_subagent(self, task_id: str) -> None:
        running = self._running_subagent
        if running is not None and running[0] == task_id and not running[1].done():
            running[1].cancel()

    def steer_running_subagent(self, task_id: str, message: str) -> dict[str, Any]:
        inbox = self._subagent_inboxes.get(task_id)
        if inbox is None:
            return {"ok": False, "error": "task_not_running",
                    "message": "Worker 没有在运行这个任务，steer 指令未发送。"}
        now = time()
        sent = self._subagent_message_times.setdefault(task_id, deque())
        while sent and now - sent[0] >= SUBAGENT_MESSAGE_WINDOW_SECONDS:
            sent.popleft()
        if len(sent) >= SUBAGENT_MESSAGE_LIMIT:
            return {"ok": False, "error": "subagent_steer_rate_limited", "message": (
                f"{SUBAGENT_MESSAGE_WINDOW_SECONDS} 秒内已给这个 Worker 发了 {SUBAGENT_MESSAGE_LIMIT} 条 steer 指令，"
                "先等它消化或汇报。"
            )}
        sent.append(now)
        message_id = f"m_{uuid4().hex[:10]}"
        inbox.append({"id": message_id, "message": message.strip()})
        if task_id in self._subagent_inbox_signals:
            self._subagent_inbox_signals[task_id].set()
        in_flight = getattr(self, "_subagent_in_flight_sessions", {})
        session_id = in_flight.get(task_id)
        if session_id is not None:
            self._subagent_steered.add(task_id)
            asyncio.create_task(self.acp_worker.session_cancel(session_id))
            log_event(logger, logging.INFO, "subagent_steer_cancel_sent",
                      task_id=task_id, message_id=message_id, session_id=session_id)
            return {"ok": True, "task_id": task_id, "message_id": message_id, "state": "steering",
                    "message": "已发送 steer 指令，Worker 会中断当前步并在同一会话中按新要求继续。"}
        log_event(logger, logging.INFO, "subagent_steer_queued", task_id=task_id, message_id=message_id)
        return {"ok": True, "task_id": task_id, "message_id": message_id, "state": "queued",
                "message": "已发送 steer 指令，Worker 会立即恢复并按新要求继续。"}

    message_running_subagent = steer_running_subagent

    def _subagent_reply_channel(self, name: str) -> str:
        channel = self.channels.get(name)
        fallback = getattr(channel, "dialogue_channel", None)
        if fallback in self.channels and fallback != name and callable(getattr(channel, "session_valid", None)):
            if not channel.session_valid(channel.routing_context()):
                return fallback
        return name

    def _resend_subagent_wakeups(self) -> None:
        for task in self.store.unnotified_subagent_tasks(max_age_seconds=SUBAGENT_RESEND_MAX_AGE_SECONDS):
            log_event(logger, logging.INFO, "subagent_wake_resent", task_id=task["id"])
            self._wake_planner_for_subagent(task, task.get("turn_id") or task["source_turn_id"], "finished", "")

    async def _subagent_worker(self, stop: asyncio.Event) -> None:
        self._resend_subagent_wakeups()
        while not stop.is_set():
            if self.config.budget.enabled and self.budget_guard.status()["blocked"]:
                try:
                    await asyncio.wait_for(stop.wait(), 1)
                except TimeoutError:
                    pass
                continue
            self._subagent_changed.clear()
            task = self.store.claim_subagent_task()
            if task is None:
                try:
                    await asyncio.wait_for(self._subagent_changed.wait(), SUBAGENT_IDLE_POLL_SECONDS)
                except TimeoutError:
                    pass
                continue
            run = asyncio.create_task(self._run_subagent_task(task))
            self._running_subagent = (task["id"], run)
            try:
                await asyncio.wait({run})
            except asyncio.CancelledError:
                run.cancel()
                await asyncio.gather(run, return_exceptions=True)
                raise
            finally:
                self._running_subagent = None
            if not run.cancelled() and run.exception() is not None:
                log_event(logger, logging.ERROR, "subagent_worker_error", task_id=task["id"],
                          error_type=type(run.exception()).__name__)

    def _configured_mcp_servers(self) -> dict[str, dict[str, Any]]:
        if hasattr(self, "mcp") and isinstance(getattr(self.mcp, "configs", None), dict):
            return dict(self.mcp.configs)
        if isinstance(self.config.mcp_servers, dict):
            return dict(self.config.mcp_servers)
        return {}

    async def _sync_dsh_mcp_overlay_if_changed(self, mcp_configs: dict[str, dict[str, Any]]) -> bool:
        """Return True if MCP servers are managed via dsh --patch root overlay."""
        overlay_path = getattr(self, "_acp_mcp_overlay_path", None)
        if overlay_path is None:
            return False
        current_gen = getattr(getattr(self, "mcp", None), "generation", 0)
        if current_gen != getattr(self, "_acp_mcp_overlay_generation", -1):
            write_dsh_mcp_overlay(mcp_configs, overlay_path)
            self._acp_mcp_overlay_generation = current_gen
            if self.acp_worker.is_running:
                log_event(logger, logging.INFO, "acp_process_restarting_for_mcp_reload")
                await self.acp_worker.close()
        return True

    async def _open_acp_session(
        self,
        workdir: Path,
        mcp_configs: dict[str, dict[str, Any]],
        *,
        task_id: str,
    ) -> tuple[str, list[str]]:
        """Create an ACP session with resilient MCP passthrough and crash recovery."""
        uses_overlay = await self._sync_dsh_mcp_overlay_if_changed(mcp_configs)
        mcp_servers = [] if uses_overlay else build_acp_mcp_servers(mcp_configs)
        unavailable: list[str] = []
        restarted = False
        while True:
            try:
                created = await self.acp_worker.session_new(str(workdir.resolve()), mcp_servers)
                session_id = created["sessionId"]
                break
            except AcpProcessExitedError:
                if restarted:
                    raise
                restarted = True
                log_event(logger, logging.WARNING, "acp_session_new_process_restarted", task_id=task_id)
                continue
            except AcpRpcError as error:
                failed = extract_failed_mcp_server(str(error))
                if failed and any(entry.get("name") == failed for entry in mcp_servers):
                    log_event(
                        logger,
                        logging.WARNING,
                        "acp_mcp_server_unavailable",
                        task_id=task_id,
                        server=failed,
                        error=str(error)[:300],
                    )
                    unavailable.append(failed)
                    mcp_servers = [entry for entry in mcp_servers if entry.get("name") != failed]
                    continue
                raise

        worker_cfg = self.config.worker
        if worker_cfg.model:
            try:
                await self.acp_worker.session_set_config_option(session_id, "model", worker_cfg.model)
            except AcpRpcError as error:
                log_event(logger, logging.WARNING, "acp_set_model_failed", task_id=task_id,
                          model=worker_cfg.model, error=str(error)[:200])
        if worker_cfg.reasoning_effort:
            try:
                await self.acp_worker.session_set_config_option(
                    session_id, "reasoning_effort", worker_cfg.reasoning_effort,
                )
            except AcpRpcError as error:
                log_event(logger, logging.WARNING, "acp_set_reasoning_effort_failed", task_id=task_id,
                          reasoning_effort=worker_cfg.reasoning_effort, error=str(error)[:200])
        return session_id, unavailable

    async def _run_subagent_task(self, task: dict[str, Any]) -> None:
        task_id = task["id"]
        turn_id = self._turn_id("subagent", task_id)
        parent = task["source_turn_id"]
        if self.store._db.execute("SELECT 1 FROM turns WHERE id=?", (parent,)).fetchone() is None:
            parent = None
        self.store.begin_turn(turn_id, "subagent", [f"subagent:{task_id}"], parent_turn_id=parent)
        self.store.attach_subagent_turn(task_id, turn_id)

        workdir = (self.tool_executor.artifact_root / task_id).resolve()
        (workdir / "artifacts").mkdir(parents=True, exist_ok=True)
        inbox: list[dict[str, str]] = []
        self._subagent_inboxes[task_id] = inbox
        inbox_signal = self._subagent_inbox_signals[task_id] = asyncio.Event()
        mcp_configs = self._configured_mcp_servers()
        requested_mcps = task.get("mcp_servers")
        if requested_mcps is not None:
            mcp_configs = {name: mcp_configs[name] for name in requested_mcps if name in mcp_configs}
        ro_tools = read_only_mcp_tools(mcp_configs)
        worker_cfg = self.config.worker
        timeout_seconds = float(worker_cfg.timeout_seconds)
        deadline = (monotonic() + timeout_seconds) if timeout_seconds > 0 else None

        session_id: str | None = None
        finished: dict[str, Any] | None = None
        latest_usage: dict[str, Any] = {}
        thinking_round = 0
        acp_model_label = (
            worker_cfg.model
            or str((getattr(self.acp_worker, "agent_info", None) or {}).get("name") or "").strip()
            or "deepseek-acp"
        )
        live_progress: dict[str, Any] = {
            "started_at": monotonic(),
            "last_activity_at": monotonic(),
            "active_tools": {},
            "recent_steps": deque(maxlen=8),
            "latest_note": "",
            "usage": {},
        }
        self._subagent_live_progress[task_id] = live_progress
        log_event(logger, logging.INFO, "subagent_started", task_id=task_id, turn_id=turn_id,
                  title=task["title"], workdir=str(workdir),
                  mcp_servers=sorted(mcp_configs), mcp_count=len(mcp_configs))

        def remaining_timeout() -> float | None:
            if deadline is None:
                return None
            left = deadline - monotonic()
            if left <= 0:
                raise TimeoutError("worker task timeout exceeded")
            return left

        try:
            session_id, unavailable_mcps = await self._open_acp_session(
                workdir, mcp_configs, task_id=task_id,
            )
            now = datetime.now(self.store.timezone).isoformat(timespec="seconds")
            next_prompt = build_worker_prompt(
                task,
                workdir=workdir,
                now=now,
                unavailable_mcps=unavailable_mcps,
            )

            while True:
                current = self.store.subagent_task(task_id)
                if current is None or current["status"] != "running":
                    break

                chunks: list[str] = []
                round_state: dict[str, Any] = {
                    "message_id": "",
                    "started_at": monotonic(),
                    "reasoning": [],
                    "assistant": [],
                    "tool_calls": [],
                    "saw_tool_result": False,
                }

                def flush_thinking_round() -> None:
                    nonlocal thinking_round
                    if not (
                        round_state["reasoning"]
                        or round_state["assistant"]
                        or round_state["tool_calls"]
                    ):
                        return
                    thinking_round += 1
                    duration_ms = int(max(0.0, (monotonic() - round_state["started_at"]) * 1000))
                    tool_calls = list(round_state["tool_calls"])
                    try:
                        self.store.record_thinking_call(
                            created_at=time(),
                            turn_id=turn_id,
                            call_id=f"acp-{task_id}-r{thinking_round}",
                            stage="subagent",
                            round=thinking_round,
                            model=acp_model_label,
                            tools=[str(tc["name"]) for tc in tool_calls],
                            reasoning="".join(round_state["reasoning"]),
                            assistant_text="".join(round_state["assistant"]),
                            trace={"tool_calls": tool_calls, "duration_ms": duration_ms},
                        )
                    except Exception:
                        log_event(logger, logging.WARNING, "acp_thinking_record_failed",
                                  task_id=task_id, turn_id=turn_id, exc_info=True)
                    round_state["message_id"] = ""
                    round_state["started_at"] = monotonic()
                    round_state["reasoning"].clear()
                    round_state["assistant"].clear()
                    round_state["tool_calls"].clear()
                    round_state["saw_tool_result"] = False

                def maybe_roll_round(message_id: str) -> None:
                    if round_state["saw_tool_result"] or (
                        message_id
                        and round_state["message_id"]
                        and message_id != round_state["message_id"]
                    ):
                        flush_thinking_round()
                    if message_id and not round_state["message_id"]:
                        round_state["message_id"] = message_id

                def on_update(params: dict[str, Any]) -> None:
                    update = params.get("update")
                    if not isinstance(update, dict):
                        return
                    kind = str(update.get("sessionUpdate") or "")
                    live_progress["last_activity_at"] = monotonic()
                    if kind == "agent_message_chunk":
                        content = update.get("content")
                        if isinstance(content, dict) and isinstance(content.get("text"), str):
                            maybe_roll_round(str(update.get("messageId") or ""))
                            round_state["assistant"].append(content["text"])
                            chunks.append(content["text"])
                            joined = " ".join("".join(chunks).split())
                            if joined:
                                live_progress["latest_note"] = joined[-240:]
                    elif kind == "agent_thought_chunk":
                        content = update.get("content")
                        if isinstance(content, dict) and isinstance(content.get("text"), str):
                            maybe_roll_round(str(update.get("messageId") or ""))
                            round_state["reasoning"].append(content["text"])
                            log_event(logger, TRACE, "acp_thought_chunk", task_id=task_id,
                                      text=safe_preview(content["text"], 300))
                            snippet = " ".join(content["text"].split())
                            if snippet:
                                live_progress["latest_note"] = snippet[-240:]
                    elif kind == "tool_call":
                        call_id = str(update.get("toolCallId") or "")
                        title = str(update.get("title") or "acp_tool")
                        raw_input = compact_log_value(update.get("rawInput"), string_limit=600, item_limit=20)
                        if round_state["saw_tool_result"]:
                            flush_thinking_round()
                        round_state["tool_calls"].append({
                            "id": call_id,
                            "name": title,
                            "arguments": raw_input if isinstance(raw_input, dict) else {"input": raw_input},
                        })
                        live_progress["active_tools"][call_id or f"anon-{len(live_progress['active_tools'])}"] = {
                            "tool": title,
                            "input": _compact_tool_input_preview(update.get("rawInput")),
                            "started_at": monotonic(),
                        }
                        log_event(logger, logging.DEBUG, "acp_tool_call", task_id=task_id,
                                  turn_id=turn_id, tool_call_id=call_id, tool_name=title)
                        self.store.append_turn_journal(
                            turn_id,
                            "tool_call",
                            {"tool_call_id": call_id, "name": title, "source": "acp", "arguments": raw_input},
                            visibility="internal",
                            trust="runtime",
                        )
                    elif kind == "tool_call_update":
                        status = str(update.get("status") or "")
                        if status in {"completed", "failed"}:
                            call_id = str(update.get("toolCallId") or "")
                            preview = _extract_tool_update_preview(update)
                            round_state["saw_tool_result"] = True
                            active = live_progress["active_tools"].pop(call_id, None)
                            step_entry: dict[str, Any] = {
                                "tool": active["tool"] if active else str(update.get("title") or "acp_tool"),
                                "ok": status == "completed",
                            }
                            if active and active["input"]:
                                step_entry["input"] = active["input"]
                            if preview:
                                step_entry["result"] = safe_preview(" ".join(preview.split()), 160)
                            live_progress["recent_steps"].append(step_entry)
                            log_event(logger, logging.DEBUG, "acp_tool_call_update", task_id=task_id,
                                      turn_id=turn_id, tool_call_id=call_id, status=status)
                            self.store.append_turn_journal(
                                turn_id,
                                "tool_result",
                                {
                                    "tool_call_id": call_id,
                                    "ok": status == "completed",
                                    "status": status,
                                    "result": preview,
                                },
                                visibility="internal",
                                trust="untrusted_tool_data",
                            )
                    elif kind == "usage_update":
                        used = update.get("used")
                        size = update.get("size")
                        if isinstance(used, int):
                            latest_usage["used"] = used
                            live_progress["usage"]["used"] = used
                        if isinstance(size, int):
                            latest_usage["size"] = size
                            live_progress["usage"]["size"] = size
                        log_event(logger, logging.DEBUG, "acp_usage_update", task_id=task_id,
                                  turn_id=turn_id, used=used, size=size)

                def on_permission(params: dict[str, Any]) -> dict[str, Any]:
                    decision = evaluate_permission(
                        params,
                        policy=worker_cfg.permission_policy,
                        workdir=workdir,
                        workspace=self.config.workspace,
                        read_only_tools=ro_tools,
                    )
                    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
                    tool_name = tool_call.get("title") or tool_call.get("toolCallId") or None
                    raw_preview = compact_log_value(tool_call.get("rawInput"), string_limit=200, item_limit=10)
                    log_event(
                        logger,
                        logging.INFO if not decision.allowed else logging.DEBUG,
                        "acp_permission_decision",
                        task_id=task_id,
                        turn_id=turn_id,
                        allowed=decision.allowed,
                        reason=decision.reason,
                        tool_name=tool_name,
                        tool_kind=tool_call.get("kind"),
                        raw_input=raw_preview or None,
                    )
                    self.store.append_turn_journal(
                        turn_id,
                        "acp_permission",
                        {
                            "allowed": decision.allowed,
                            "reason": decision.reason,
                            "tool": tool_call.get("title"),
                            "kind": tool_call.get("kind"),
                        },
                        visibility="internal",
                        trust="runtime",
                    )
                    return decision.response

                self._subagent_in_flight_sessions[task_id] = session_id
                try:
                    prompt_result = await self.acp_worker.session_prompt(
                        session_id,
                        [{"type": "text", "text": next_prompt}],
                        on_update=on_update,
                        on_permission=on_permission,
                        timeout=remaining_timeout(),
                    )
                finally:
                    flush_thinking_round()
                    self._subagent_in_flight_sessions.pop(task_id, None)

                steered = task_id in self._subagent_steered
                self._subagent_steered.discard(task_id)
                stop_reason = str(prompt_result.get("stopReason") or "end_turn")
                if stop_reason == "cancelled":
                    current = self.store.subagent_task(task_id)
                    if steered and inbox and current is not None and current["status"] == "running":
                        batch = list(inbox)
                        inbox.clear()
                        for item in batch:
                            log_event(logger, logging.INFO, "subagent_steer_delivered",
                                      task_id=task_id, message_id=item["id"], mode="in_flight")
                        next_prompt = build_planner_followup_prompt(batch)
                        continue
                    finished = self.store.finish_subagent_task(
                        task_id, "failed", "Worker 被取消，可能已有部分操作生效。", [],
                    )
                    break

                # If a steer arrived right as the prompt finished, continue on the same session.
                if inbox:
                    current = self.store.subagent_task(task_id)
                    if current is not None and current["status"] == "running":
                        batch = list(inbox)
                        inbox.clear()
                        for item in batch:
                            log_event(logger, logging.INFO, "subagent_steer_delivered",
                                      task_id=task_id, message_id=item["id"], mode="post_turn")
                        next_prompt = build_planner_followup_prompt(batch)
                        continue

                parsed = parse_worker_result("".join(chunks))
                valid_artifacts = _collect_valid_artifacts(
                    parsed.artifacts, self.store, workdir, task_id=task_id,
                )

                if parsed.status == "blocked":
                    try:
                        self.store.add_subagent_report(task_id, "阻塞：" + parsed.block_reason, valid_artifacts)
                    except ValueError:
                        break
                    inbox_signal.clear()
                    self._wake_planner_for_subagent(
                        task, turn_id, "blocked", parsed.block_reason, artifacts=valid_artifacts,
                    )
                    if not inbox:
                        wait_budget = float(worker_cfg.block_timeout_seconds)
                        if deadline is not None:
                            wait_budget = min(wait_budget, max(0.0, deadline - monotonic()))
                        try:
                            await asyncio.wait_for(inbox_signal.wait(), wait_budget)
                        except TimeoutError:
                            finished = self.store.finish_subagent_task(
                                task_id,
                                "blocked",
                                f"等待 {int(worker_cfg.block_timeout_seconds)} 秒未收到派发者回复。阻塞原因：{parsed.block_reason}",
                                [],
                                valid_artifacts,
                            )
                            break
                    batch = list(inbox)
                    inbox.clear()
                    for item in batch:
                        log_event(logger, logging.INFO, "subagent_message_delivered",
                                  task_id=task_id, message_id=item["id"])
                    next_prompt = build_planner_followup_prompt(batch)
                    continue

                finished = self.store.finish_subagent_task(
                    task_id, parsed.status, parsed.summary, [], valid_artifacts,
                )
                break
        except asyncio.CancelledError:
            if session_id is not None:
                await self._cancel_acp_session(session_id, task_id=task_id)
                session_id = None
            self.store.cancel_turn(turn_id, reason="subagent_cancelled")
            self.store.finish_subagent_task(task_id, "failed", "Worker 被中断，可能已有部分操作生效。", [])
            log_event(logger, logging.INFO, "subagent_cancelled", task_id=task_id, turn_id=turn_id)
            raise
        except TimeoutError:
            if session_id is not None:
                await self._cancel_acp_session(session_id, task_id=task_id, recycle_on_hang=True)
                session_id = None
            reason = f"Worker 执行超时（超过 {int(timeout_seconds)} 秒），任务已中止。"
            self.store.record_turn_failure(turn_id, "subagent_timeout")
            finished = self.store.finish_subagent_task(task_id, "failed", reason, []) or finished
            log_event(logger, logging.WARNING, "subagent_timeout", task_id=task_id, turn_id=turn_id,
                      timeout_seconds=timeout_seconds)
        except Exception as error:
            reason = type(error).__name__ + (f": {error}" if str(error) else "")
            self.store.record_turn_failure(turn_id, reason)
            reports = (self.store.subagent_task(task_id) or {}).get("reports") or []
            summary = f"Worker 执行异常（{reason[:300]}），任务未完成。"
            if reports:
                summary += "最近进展：" + reports[-1]["progress"]
            finished = self.store.finish_subagent_task(task_id, "failed", summary, []) or finished
            log_event(logger, logging.ERROR, "subagent_failed", task_id=task_id, turn_id=turn_id,
                      reason=reason[:300])
        else:
            if latest_usage:
                self.store.append_turn_journal(
                    turn_id, "acp_usage", latest_usage, visibility="internal", trust="runtime",
                )
            self.store.complete_background_turn(turn_id)
            if finished is None:
                finished = self.store.finish_subagent_task(
                    task_id, "failed", "Worker 未提交结果就结束了。", [],
                )
        finally:
            if session_id is not None:
                try:
                    await asyncio.shield(self.acp_worker.session_close(session_id))
                except Exception:
                    pass
            self._subagent_inboxes.pop(task_id, None)
            self._subagent_message_times.pop(task_id, None)
            self._subagent_inbox_signals.pop(task_id, None)
            self._subagent_in_flight_sessions.pop(task_id, None)
            self._subagent_steered.discard(task_id)
            self._subagent_live_progress.pop(task_id, None)

        unread = [item["message"] for item in inbox]
        current = self.store.subagent_task(task_id)
        log_event(logger, logging.INFO, "subagent_finished", task_id=task_id, turn_id=turn_id,
                  status=current["status"] if current else None, usage=latest_usage or None)
        if current is not None and current["status"] != "cancelled":
            self._wake_planner_for_subagent(task, turn_id, "finished", "", unread=unread)

    async def _cancel_acp_session(
        self,
        session_id: str,
        *,
        task_id: str,
        recycle_on_hang: bool = False,
    ) -> None:
        try:
            await asyncio.wait_for(self.acp_worker.session_cancel(session_id), timeout=2.0)
            await asyncio.wait_for(
                self.acp_worker.session_close(session_id, timeout=ACP_CANCEL_GRACE_SECONDS),
                timeout=ACP_CANCEL_GRACE_SECONDS + 1.0,
            )
        except Exception:
            if recycle_on_hang:
                log_event(logger, logging.WARNING, "acp_process_recycled_after_timeout", task_id=task_id)
                try:
                    await self.acp_worker.close()
                except Exception:
                    pass

    def _wake_planner_for_subagent(
        self, task: dict[str, Any], worker_turn_id: str, kind: str, progress: str,
        *, question: str = "", unread: list[str] | None = None,
        artifacts: list[dict[str, str]] | None = None,
    ) -> None:
        current = self.store.subagent_task(task["id"]) or task
        if kind == "finished":
            artifacts = current.get("artifacts") or []
            lines = [
                f"Worker 任务「{current['title']}」（task_id={current['id']}）已结束，状态：{current['status']}。",
                "结果：" + str(current.get("summary") or ""),
            ]
            if current.get("output_refs"):
                lines.append("结果引用：" + "、".join(current["output_refs"]))
            if unread:
                lines.append("Worker 结束前没有读到你发的消息：" + "；".join(unread))
            lines.append("根据结果决定如何告知用户；需要继续时可以再派发 Worker。")
        elif kind == "blocked":
            lines = [
                f"Worker 任务「{current['title']}」（task_id={current['id']}）被阻塞，已挂起等你回复：{progress}",
                "能补充时用 subagent_steer 回复，Worker 会恢复并继续原任务，不要另派新的 Worker；"
                "需要问用户时先用 reply 提问，拿到回答再转给 Worker。无法补充或不值得继续时用 subagent_cancel 结束。",
            ]
        elif kind == "reply":
            lines = [
                f"Worker 任务「{current['title']}」（task_id={current['id']}）回答了你的消息，仍在执行。",
                f"你的消息：{question}",
                f"Worker 回答：{progress}",
                "根据回答决定是否告知用户或继续给 Worker 发消息。",
            ]
        else:
            lines = [
                f"Worker 任务「{current['title']}」（task_id={current['id']}）仍在执行，阶段汇报：{progress}",
                "判断是否值得告诉用户这条进展；没有必要时不回复，Worker 会继续执行。",
            ]
        lines.extend(format_artifacts(artifacts or []))
        heartbeat_turn_id = (
            current["source_turn_id"]
            if kind == "finished" and self.store.heartbeat_awaiting_worker(current["source_turn_id"]) else ""
        )
        if heartbeat_turn_id:
            lines.append(
                "这项任务是心跳时派发的，那次心跳的活动等结果回来才记录：处理完后调用 heartbeat_activity，"
                "写明这次心跳实际做了什么、结果和下次检查时间（next_check_minutes 为 "
                f"{max(1, math.ceil(self.config.heartbeat.min_interval_seconds / 60))}-"
                f"{min(1440, math.floor(self.config.heartbeat.max_interval_seconds / 60))} 分钟）。"
            )
        prompt = "\n".join(lines)
        turn_id = self._turn_id("subagent-report", current["id"], kind, len(current.get("reports") or []))
        if kind == "finished":
            row = self.store._db.execute("SELECT state FROM turns WHERE id=?", (turn_id,)).fetchone()
            if row is not None and row["state"] in {"completed", "cancelled", "needs_reconciliation"}:
                self.store.mark_subagent_notified(current["id"])
                return

        async def wake():
            try:
                reply = await self._request_webhook_turn(
                    prompt, turn_id, channel=self._subagent_reply_channel(current["channel"]),
                    parent_turn_id=worker_turn_id, contract="subagent",
                    heartbeat_turn_id=heartbeat_turn_id,
                )
                try:
                    target = self._subagent_reply_channel(current["channel"]) if current["channel"] else ""
                    latest_task = self.store.subagent_task(current["id"]) or current
                    worker_record = _format_worker_transcript_record(latest_task) if kind == "finished" else ""
                    if self.store.commit_subagent_report_reply(
                        turn_id, reply, target, heartbeat_turn_id, worker_record,
                    ):
                        self.outbox_changed.set()
                    if kind == "finished":
                        self.store.mark_subagent_notified(current["id"])
                finally:
                    self._webhook_turn_settled(turn_id)
            except Exception as error:
                log_event(logger, logging.WARNING, "subagent_report_failed", task_id=current["id"],
                          kind=kind, error_type=type(error).__name__)

        self._subagent_wakeups.add(asyncio.create_task(wake()))
        self._subagent_wakeups = {item for item in self._subagent_wakeups if not item.done()}
