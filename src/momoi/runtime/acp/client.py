"""Standard stdio JSON-RPC 2.0 client for Agent Client Protocol (ACP)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

from ...observability.events import TRACE, log_event

logger = logging.getLogger("momoi.runtime.acp")

ACP_PROTOCOL_VERSION = 1
STREAM_LIMIT = 16 * 1024 * 1024  # 16 MiB per JSON-RPC line
DEFAULT_RPC_TIMEOUT = 30.0
DEFAULT_CLOSE_TIMEOUT = 5.0

UpdateHandler = Callable[[dict[str, Any]], Awaitable[None] | None]
PermissionHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]] | dict[str, Any]]


class AcpError(RuntimeError):
    """Base error for ACP client operations."""


class AcpProcessExitedError(AcpError):
    """Raised when the underlying ACP subprocess exits unexpectedly."""


class AcpRpcError(AcpError):
    """Raised when the ACP server returns a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        self.code = code
        self.rpc_message = message
        self.data = data
        detail = ""
        if isinstance(data, dict) and data.get("details"):
            detail = f": {data['details']}"
        elif data is not None:
            detail = f": {data}"
        super().__init__(f"ACP RPC error {code}: {message}{detail}")


class AcpClient:
    """Manages a persistent stdio ACP subprocess with automatic crash recovery."""

    def __init__(
        self,
        command: str,
        args: tuple[str, ...] | list[str] = (),
        *,
        env: dict[str, str] | None = None,
        client_name: str = "momoi",
        client_version: str = "1.0.0",
        rpc_timeout: float = DEFAULT_RPC_TIMEOUT,
    ) -> None:
        self.command = command
        self.args = tuple(args)
        self.env = dict(env or {})
        self.client_name = client_name
        self.client_version = client_version
        self.rpc_timeout = rpc_timeout

        self._proc: asyncio.subprocess.Process | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._session_update_handlers: dict[str, UpdateHandler] = {}
        self._session_permission_handlers: dict[str, PermissionHandler] = {}
        self._agent_info: dict[str, Any] = {}
        self._agent_capabilities: dict[str, Any] = {}
        self._closed = False

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def agent_info(self) -> dict[str, Any]:
        return dict(self._agent_info)

    @property
    def agent_capabilities(self) -> dict[str, Any]:
        return dict(self._agent_capabilities)

    async def __aenter__(self) -> "AcpClient":
        self._closed = False
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()

    async def ensure_started(self) -> None:
        async with self._lock:
            if self.is_running:
                return
            await self._cleanup_dead_process()
            merged_env = dict(os.environ)
            merged_env.update(self.env)
            log_event(
                logger,
                logging.INFO,
                "acp_process_starting",
                command=self.command,
                args=list(self.args),
            )
            self._proc = await asyncio.create_subprocess_exec(
                self.command,
                *self.args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=merged_env,
                limit=STREAM_LIMIT,
            )
            self._next_id = 0
            self._reader_task = asyncio.create_task(self._read_stdout(self._proc))
            self._stderr_task = asyncio.create_task(self._read_stderr(self._proc))
            try:
                init = await self._request(
                    "initialize",
                    {
                        "protocolVersion": ACP_PROTOCOL_VERSION,
                        "clientCapabilities": {},
                        "clientInfo": {
                            "name": self.client_name,
                            "version": self.client_version,
                        },
                    },
                    timeout=self.rpc_timeout,
                )
            except BaseException:
                await self._terminate_process()
                raise
            if isinstance(init, dict):
                self._agent_info = dict(init.get("agentInfo") or {})
                self._agent_capabilities = dict(init.get("agentCapabilities") or {})
            log_event(
                logger,
                logging.INFO,
                "acp_process_ready",
                pid=self._proc.pid,
                agent_info=self._agent_info,
            )

    async def restart(self) -> None:
        async with self._lock:
            await self._terminate_process()
        await self.ensure_started()

    async def close(self) -> None:
        self._closed = True
        async with self._lock:
            await self._terminate_process()

    async def session_new(
        self,
        cwd: str,
        mcp_servers: list[dict[str, Any]] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        await self.ensure_started()
        result = await self._request(
            "session/new",
            {"cwd": cwd, "mcpServers": list(mcp_servers or [])},
            timeout=timeout or max(self.rpc_timeout, 60.0),
        )
        if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str):
            raise AcpError(f"invalid session/new response: {result!r}")
        return result

    async def session_set_config_option(
        self,
        session_id: str,
        config_id: str,
        value: str,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        result = await self._request(
            "session/set_config_option",
            {"sessionId": session_id, "configId": config_id, "value": value},
            timeout=timeout or self.rpc_timeout,
        )
        return result if isinstance(result, dict) else {}

    async def session_prompt(
        self,
        session_id: str,
        prompt: list[dict[str, Any]],
        *,
        on_update: UpdateHandler | None = None,
        on_permission: PermissionHandler | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        if on_update is not None:
            self._session_update_handlers[session_id] = on_update
        if on_permission is not None:
            self._session_permission_handlers[session_id] = on_permission
        try:
            result = await self._request(
                "session/prompt",
                {"sessionId": session_id, "prompt": prompt},
                timeout=timeout,
            )
            return result if isinstance(result, dict) else {}
        finally:
            self._session_update_handlers.pop(session_id, None)
            self._session_permission_handlers.pop(session_id, None)

    async def session_cancel(self, session_id: str) -> None:
        if not self.is_running:
            return
        try:
            await self._notify("session/cancel", {"sessionId": session_id})
        except Exception:
            log_event(logger, logging.DEBUG, "acp_cancel_notify_failed", session_id=session_id, exc_info=True)

    async def session_close(self, session_id: str, *, timeout: float = DEFAULT_CLOSE_TIMEOUT) -> None:
        if not self.is_running:
            return
        try:
            await self._request("session/close", {"sessionId": session_id}, timeout=timeout)
        except Exception:
            log_event(logger, logging.DEBUG, "acp_session_close_failed", session_id=session_id, exc_info=True)

    async def _request(
        self,
        method: str,
        params: dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> Any:
        if not self.is_running:
            raise AcpProcessExitedError("ACP subprocess is not running")
        self._next_id += 1
        req_id = self._next_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending[req_id] = future
        try:
            await self._write_message(
                {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            )
            if timeout is not None and timeout > 0:
                return await asyncio.wait_for(future, timeout)
            return await future
        finally:
            self._pending.pop(req_id, None)

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        if not self.is_running:
            raise AcpProcessExitedError("ACP subprocess is not running")
        await self._write_message({"jsonrpc": "2.0", "method": method, "params": params})

    async def _write_message(self, payload: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise AcpProcessExitedError("ACP subprocess stdin is closed")
        encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        async with self._write_lock:
            proc.stdin.write(encoded)
            await proc.stdin.drain()

    async def _read_stdout(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    log_event(logger, logging.WARNING, "acp_non_json_stdout", line=line[:300])
                    continue
                if not isinstance(message, dict):
                    continue
                await self._dispatch_message(message)
        except asyncio.CancelledError:
            raise
        except Exception:
            log_event(logger, logging.WARNING, "acp_stdout_reader_error", exc_info=True)
        finally:
            rc = proc.returncode
            if rc is None:
                try:
                    rc = await asyncio.wait_for(proc.wait(), timeout=1.0)
                except TimeoutError:
                    rc = None
            if not self._closed:
                log_event(logger, logging.WARNING, "acp_process_exited", returncode=rc)
            self._fail_pending(AcpProcessExitedError(f"ACP subprocess exited (returncode={rc})"))
            if self._proc is proc:
                self._proc = None

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        try:
            while True:
                raw_line = await proc.stderr.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip()
                if line:
                    log_event(logger, logging.DEBUG, "acp_stderr", line=line[:500])
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _dispatch_message(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        has_id = "id" in message and message["id"] is not None

        # Response to one of our outgoing requests.
        if method is None and has_id:
            future = self._pending.get(message["id"])
            if future is None or future.done():
                return
            if "error" in message and message["error"] is not None:
                err = message["error"]
                if isinstance(err, dict):
                    future.set_exception(
                        AcpRpcError(
                            int(err.get("code", -32603)),
                            str(err.get("message") or "RPC error"),
                            err.get("data"),
                        )
                    )
                else:
                    future.set_exception(AcpRpcError(-32603, str(err)))
            else:
                future.set_result(message.get("result"))
            return

        # Notification from agent (e.g. session/update).
        if method is not None and not has_id:
            if method == "session/update":
                params = message.get("params")
                if isinstance(params, dict):
                    session_id = str(params.get("sessionId") or "")
                    handler = self._session_update_handlers.get(session_id)
                    if handler is not None:
                        try:
                            outcome = handler(params)
                            if asyncio.iscoroutine(outcome):
                                await outcome
                        except Exception:
                            log_event(logger, logging.WARNING, "acp_update_handler_error", exc_info=True)
            else:
                log_event(logger, TRACE, "acp_notification_ignored", method=method)
            return

        # Request from agent to client (e.g. session/request_permission).
        if method is not None and has_id:
            asyncio.create_task(self._handle_server_request(message["id"], str(method), message.get("params")))

    async def _handle_server_request(self, req_id: Any, method: str, params: Any) -> None:
        if method == "session/request_permission" and isinstance(params, dict):
            session_id = str(params.get("sessionId") or "")
            handler = self._session_permission_handlers.get(session_id)
            if handler is not None:
                try:
                    outcome = handler(params)
                    if asyncio.iscoroutine(outcome):
                        outcome = await outcome
                    await self._write_message({"jsonrpc": "2.0", "id": req_id, "result": outcome})
                    return
                except Exception as error:
                    log_event(logger, logging.WARNING, "acp_permission_handler_error", error=str(error), exc_info=True)
                    await self._write_message(
                        {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}}
                    )
                    return
            await self._write_message(
                {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}}
            )
            return

        # Reject unsupported client methods cleanly so the agent never deadlocks.
        try:
            await self._write_message(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not supported by client: {method}"},
                }
            )
        except Exception:
            pass

    def _fail_pending(self, error: Exception) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def _cleanup_dead_process(self) -> None:
        for task in (self._reader_task, self._stderr_task):
            if task is not None and not task.done():
                task.cancel()
        if self._reader_task is not None or self._stderr_task is not None:
            await asyncio.gather(
                *(t for t in (self._reader_task, self._stderr_task) if t is not None),
                return_exceptions=True,
            )
        self._reader_task = None
        self._stderr_task = None
        self._proc = None

    async def _terminate_process(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.returncode is None:
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=DEFAULT_CLOSE_TIMEOUT)
            except TimeoutError:
                try:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
            except ProcessLookupError:
                pass
        await self._cleanup_dead_process()
        self._fail_pending(AcpProcessExitedError("ACP subprocess closed"))
