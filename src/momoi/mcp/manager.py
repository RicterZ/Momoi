import asyncio
import copy
import logging
import os
import re
from contextlib import AsyncExitStack
from pathlib import Path
from time import monotonic
from typing import Any

import httpx2
from mcp import ClientSession, StdioServerParameters
from mcp.shared.exceptions import MCPError
from mcp.types import PaginatedRequestParams
from mcp.types import CONNECTION_CLOSED
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

from ..contracts import OWNER_PROGRESS_BEFORE_FIRST_CALL, OWNER_PROGRESS_FIELD
from ..observability.context import (
    captured_log_context,
    current_log_context,
)
from ..observability.events import TRACE, log_event
from ..observability.values import safe_preview
from .config import expand_mcp_value, load_mcp_servers
from .oauth import oauth_provider

logger = logging.getLogger(__name__)
MCPRequest = tuple[
    str,
    dict[str, Any],
    asyncio.Future[dict[str, Any]],
    dict[str, Any],
]


def _mcp_error_message(payload: dict[str, Any]) -> str:
    structured = payload.get("structuredContent")
    detail = ""
    if isinstance(structured, dict):
        detail = next((str(structured[key]) for key in ("message", "error", "detail") if structured.get(key)), "")
    if not detail:
        detail = next((str(item["text"]) for item in payload.get("content", [])
                       if isinstance(item, dict) and item.get("text")), "")
    if "SSLError" in detail or "SSL:" in detail or "TLS" in detail:
        return "工具访问上游服务时安全连接失败，未取得结果。"
    if "Timeout" in detail or "timed out" in detail:
        return "工具访问上游服务超时，未取得结果。"
    return safe_preview(detail, 200) or "工具执行失败，未取得结果。"


class MCPManager:
    def __init__(
        self, path: Path | None, *, servers: dict[str, dict[str, Any]] | None = None,
        connect_in_background: bool = False,
        managed_by_acp: bool = False,
    ) -> None:
        self.path = path
        self.connect_in_background = connect_in_background
        self.managed_by_acp = managed_by_acp
        self._reload_lock = asyncio.Lock()
        self._calls = asyncio.Condition()
        self._active_calls = 0
        self.errors: dict[str, str] = {}
        self.generation = 0
        self.configs = load_mcp_servers(path) if servers is None else copy.deepcopy(servers)
        log_event(
            logger,
            logging.INFO,
            "mcp_config_loaded",
            servers=len(self.configs),
            names=",".join(sorted(self.configs)) or None,
        )
        self.tool_specs: list[dict[str, Any]] = []
        self._tools: dict[str, tuple[str, str]] = {}
        self._capabilities: dict[str, str] = {}
        self._sessions: dict[str, ClientSession] = {}
        self._stacks: dict[str, AsyncExitStack] = {}
        self._queues: dict[str, asyncio.Queue[MCPRequest]] = {}
        self._workers: dict[str, asyncio.Task[None]] = {}
        self._closing = False

    async def __aenter__(self) -> "MCPManager":
        return await self._start(wait_for_connections=not self.connect_in_background)

    async def _start(self, *, wait_for_connections: bool) -> "MCPManager":
        self._closing = False
        self.errors.clear()
        if self.managed_by_acp:
            return self
        loop = asyncio.get_running_loop()
        for name, config in self.configs.items():
            queue: asyncio.Queue[MCPRequest] = asyncio.Queue()
            ready: asyncio.Future[None] = loop.create_future()
            self._queues[name] = queue
            self._workers[name] = asyncio.create_task(
                self._serve(name, config, queue, ready),
                name=f"momoi-mcp-{name}",
            )
            if not wait_for_connections:
                ready.add_done_callback(lambda result, name=name: self._connection_ready(name, result))
                continue
            try:
                await ready
            except asyncio.CancelledError:
                await self.__aexit__()
                raise
            except Exception as error:
                self.errors[name] = str(error)
                log_event(
                    logger,
                    logging.ERROR,
                    "mcp_connect_failure",
                    server=name,
                    error_type=type(error).__name__,
                    action="skip_server",
                )
                # Each failed worker owns its transport cleanup. Keep healthy
                # workers running and continue discovering the remaining servers.
                await asyncio.gather(self._workers[name], return_exceptions=True)
                self._workers.pop(name)
                self._queues.pop(name)
        return self

    def _connection_ready(self, name: str, ready: asyncio.Future[None]) -> None:
        try:
            ready.result()
        except asyncio.CancelledError:
            pass
        except Exception as error:
            if not self._closing:
                self.errors[name] = str(error)
                log_event(logger, logging.ERROR, "mcp_connect_failure", server=name,
                          error_type=type(error).__name__, action="skip_server")

    async def __aexit__(self, *_: object) -> None:
        self._closing = True
        workers = list(self._workers.values())
        for worker in workers:
            worker.cancel()
        results = await asyncio.gather(*workers, return_exceptions=True)
        for name, result in zip(self._workers, results, strict=False):
            if isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError
            ):
                log_event(
                    logger,
                    logging.WARNING,
                    "mcp_worker_failure",
                    server=name,
                    error_type=type(result).__name__,
                )
        self._workers.clear()
        self._queues.clear()
        if not workers:
            for name in list(self._stacks):
                await self._disconnect(name)

    async def _serve(
        self,
        name: str,
        config: dict[str, Any],
        queue: asyncio.Queue[MCPRequest],
        ready: asyncio.Future[None],
    ) -> None:
        future = None
        try:
            try:
                async with asyncio.timeout(60):
                    await self._connect(name, config)
            except (KeyboardInterrupt, SystemExit):
                raise
            except BaseException as error:
                if not ready.done():
                    ready.set_exception(RuntimeError(type(error).__name__))
                return
            if not ready.done():
                ready.set_result(None)
            connected = True
            while True:
                try:
                    request = await queue.get()
                except asyncio.CancelledError:
                    if self._closing:
                        raise
                    log_event(
                        logger,
                        logging.WARNING,
                        "mcp_connection_interrupted",
                        server=name,
                    )
                    await self._disconnect(name)
                    connected = False
                    continue
                tool, arguments, future, log_snapshot = request
                started = monotonic()
                if future.cancelled():
                    continue
                if not connected:
                    connected = await self._try_connect(name, config)
                    if not connected:
                        if not future.done():
                            future.set_result(
                                {
                                    "ok": False,
                                    "error": "mcp_unavailable",
                                    "message": (
                                        "The MCP server is unavailable after a "
                                        "reconnect attempt."
                                    ),
                                    "ambiguous": True,
                                    "connection_recovered": False,
                                }
                            )
                        with captured_log_context(log_snapshot):
                            log_event(
                                logger,
                                logging.WARNING,
                                "mcp_call_end",
                                server=name,
                                tool_name=self._wire_name(name, tool),
                                ok=False,
                                error_type="mcp_unavailable",
                                duration_ms=int((monotonic() - started) * 1000),
                            )
                        continue
                with captured_log_context(log_snapshot):
                    try:
                        result = await self._invoke(name, tool, arguments)
                    except (KeyboardInterrupt, SystemExit):
                        raise
                    except BaseException as error:
                        if self._closing:
                            raise
                        log_event(
                            logger,
                            logging.WARNING,
                            "mcp_call_failure",
                            server=name,
                            tool_name=self._wire_name(name, tool),
                            error_type=type(error).__name__,
                        )
                        await self._disconnect(name)
                        connected = await self._try_connect(name, config)
                        result = {
                            "ok": False,
                            "error": "mcp_transport_error",
                            "message": (
                                safe_preview(str(error), 500) or type(error).__name__
                            ),
                            "upstream_error_type": type(error).__name__,
                            "ambiguous": True,
                            "connection_recovered": connected,
                        }
                    if not future.done():
                        future.set_result(result)
                    log_event(
                        logger,
                        TRACE,
                        "mcp_call_end",
                        server=name,
                        tool_name=self._wire_name(name, tool),
                        ok=bool(result["ok"]),
                        duration_ms=int((monotonic() - started) * 1000),
                    )
        finally:
            # Runtime replacement must not leave callers waiting on abandoned queues.
            if future is not None and not future.done():
                future.set_result({"ok": False, "error": "mcp_stopped", "ambiguous": True})
            while not queue.empty():
                _, _, pending, _ = queue.get_nowait()
                if not pending.done():
                    pending.set_result({"ok": False, "error": "mcp_stopped", "ambiguous": False})
            await self._disconnect(name)

    async def _try_connect(self, name: str, config: dict[str, Any]) -> bool:
        try:
            await self._connect(name, config)
            return True
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            log_event(
                logger,
                logging.WARNING,
                "mcp_reconnect_failure",
                server=name,
                error_type=type(error).__name__,
            )
            return False

    async def _disconnect(self, name: str) -> None:
        self._sessions.pop(name, None)
        stack = self._stacks.pop(name, None)
        if stack is None:
            return
        await self._close_stack(name, stack, "disconnect")

    @staticmethod
    async def _close_stack(name: str, stack: AsyncExitStack, phase: str) -> None:
        try:
            await stack.aclose()
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            log_event(
                logger,
                logging.WARNING,
                "mcp_cleanup_failure",
                server=name,
                phase=phase,
                error_type=type(error).__name__,
            )

    async def _invoke(
        self, server: str, tool: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            result = await self._sessions[server].call_tool(tool, arguments)
        except MCPError as error:
            # The SDK also uses MCPError for local timeouts/closed connections.
            if error.error.code in {httpx2.codes.REQUEST_TIMEOUT, CONNECTION_CLOSED}:
                raise
            return {
                "ok": False,
                "error": "mcp_protocol_error",
                "message": safe_preview(error.error.message, 200),
                "protocol_error": error.error.model_dump(mode="json", exclude_none=True),
            }
        payload = result.model_dump(mode="json", by_alias=True, exclude_none=True)
        is_error = bool(result.is_error)
        message = _mcp_error_message(payload) if is_error else None
        response = {
            "ok": not is_error,
            "error": "mcp_tool_error" if is_error else None,
            "truncated": bool(payload.get("truncated", False)),
            "result": payload,
        }
        if message is not None:
            response["message"] = message
        return response

    async def _connect(self, name: str, config: dict[str, Any]) -> None:
        stack = AsyncExitStack()
        try:
            configured_read_only = config.get("readOnlyTools", [])
            if not isinstance(configured_read_only, list) or not all(
                isinstance(item, str) for item in configured_read_only
            ):
                raise ValueError("readOnlyTools must be an array of tool names")
            read_only_tools = set(configured_read_only)
            if command := config.get("command"):
                env = {
                    **os.environ,
                    **{
                        str(key): expand_mcp_value(str(value))
                        for key, value in (config.get("env") or {}).items()
                    },
                }
                transport = await stack.enter_async_context(
                    stdio_client(
                        StdioServerParameters(
                            command=expand_mcp_value(str(command)),
                            args=[expand_mcp_value(str(item)) for item in config.get("args", [])],
                            env=env,
                            cwd=expand_mcp_value(config["cwd"]) if config.get("cwd") else None,
                        )
                    )
                )
                read, write = transport
            elif url := config.get("url") or config.get("baseUrl") or config.get("serverUrl"):
                headers = {
                    str(key): expand_mcp_value(str(value))
                    for key, value in (config.get("headers") or {}).items()
                }
                client = await stack.enter_async_context(
                    httpx2.AsyncClient(
                        headers=headers, timeout=60,
                        auth=oauth_provider(self.path, name, config) if config.get("oauth") is not None else None,
                    )
                )
                read, write = await stack.enter_async_context(
                    streamable_http_client(
                        expand_mcp_value(str(url)), http_client=client
                    )
                )
            else:
                raise ValueError("server requires command or url")

            session = await stack.enter_async_context(
                ClientSession(read, write, read_timeout_seconds=60)
            )
            await session.initialize()
            tools = []
            cursor = None
            while True:
                page = await session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
                tools.extend(page.tools)
                cursor = page.next_cursor
                if not cursor:
                    break
            configured_tools = config.get(
                "enabled_tools",
                config.get("enabledTools", ["*"]),
            )
            if not isinstance(configured_tools, list) or not all(
                isinstance(item, str) and item for item in configured_tools
            ):
                raise ValueError(
                    f"MCP server {name} enabled_tools must be an array of names"
                )
            enabled_tools = set(configured_tools)
            allow_all_tools = "*" in enabled_tools
            matched_enabled_tools: set[str] = set()
            available_raw_names = sorted(str(tool.name) for tool in tools)
            available_wire_names = sorted(
                self._wire_name(name, str(tool.name)) for tool in tools
            )
            discovered: dict[str, tuple[str, dict[str, Any]]] = {}
            discovered_capabilities: dict[str, str] = {}
            for tool in sorted(tools, key=lambda item: str(item.name)):
                wire_name = self._wire_name(name, tool.name)
                if (
                    not allow_all_tools
                    and tool.name not in enabled_tools
                    and wire_name not in enabled_tools
                ):
                    continue
                if tool.name in enabled_tools:
                    matched_enabled_tools.add(tool.name)
                if wire_name in enabled_tools:
                    matched_enabled_tools.add(wire_name)
                existing = self._tools.get(wire_name)
                if wire_name in discovered or (existing and existing[0] != name):
                    raise ValueError(f"duplicate MCP tool name: {wire_name}")
                discovered[wire_name] = (
                    tool.name,
                    {
                        "name": wire_name,
                        OWNER_PROGRESS_FIELD: OWNER_PROGRESS_BEFORE_FIRST_CALL,
                        "description": f"[MCP:{name}] {tool.description or tool.name}",
                        "input_schema": tool.input_schema,
                    },
                )
                annotations = getattr(tool, "annotations", None)
                values = (
                    annotations.model_dump(mode="json", by_alias=True)
                    if annotations is not None
                    else {}
                )
                discovered_capabilities[wire_name] = (
                    "read"
                    if values.get("readOnlyHint") or tool.name in read_only_tools
                    else "external_effect"
                )
            if enabled_tools and not allow_all_tools:
                unmatched = sorted(enabled_tools - matched_enabled_tools)
                if unmatched:
                    log_event(
                        logger,
                        logging.WARNING,
                        "mcp_enabled_tools_unmatched",
                        server=name,
                        unmatched=unmatched,
                        available_raw_names=available_raw_names,
                        available_wire_names=available_wire_names,
                    )
            old_names = {
                wire_name
                for wire_name, target in self._tools.items()
                if target[0] == name
            }
            self.tool_specs = [
                spec for spec in self.tool_specs if spec["name"] not in old_names
            ]
            for wire_name in old_names:
                self._tools.pop(wire_name, None)
                self._capabilities.pop(wire_name, None)
            for wire_name, (tool_name, spec) in discovered.items():
                self._tools[wire_name] = (name, tool_name)
                self._capabilities[wire_name] = discovered_capabilities[wire_name]
                self.tool_specs.append(spec)
            self.tool_specs.sort(key=lambda item: str(item.get("name") or ""))
            if self.connect_in_background:
                self.generation += 1
            old_stack = self._stacks.get(name)
            self._sessions[name] = session
            self._stacks[name] = stack
            if old_stack is not None:
                await self._close_stack(name, old_stack, "replace")
            log_event(
                logger,
                logging.INFO,
                "mcp_connected",
                server=name,
                tools=len(discovered),
                discovered_tools=len(tools),
            )
        except BaseException:
            await self._close_stack(name, stack, "failed_connect")
            raise

    def _wire_name(self, server: str, tool: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_-]", "_", f"mcp__{server}__{tool}")[:64]
        if not base:
            raise ValueError("invalid MCP tool name")
        return base

    def has_tool(self, name: str) -> bool:
        return name in self._tools

    def tool_group(self, name: str) -> str:
        return self._tools[name][0]

    def capability(self, name: str) -> str:
        return self._capabilities.get(name, "external_effect")

    async def reload(self, *, servers=None) -> dict[str, Any]:
        """Validate before touching connections; keep this manager's identity stable."""
        async with self._reload_lock:
            try:
                configs = load_mcp_servers(self.path) if servers is None else copy.deepcopy(servers)
            except (OSError, ValueError) as error:
                return {"ok": False, "error": "invalid_mcp_config", "message": str(error)}
            async with self._calls:
                await self._calls.wait_for(lambda: self._active_calls == 0)
                await self.__aexit__()
                self.tool_specs.clear()
                self._tools.clear()
                self._capabilities.clear()
                self.configs = configs
                await self._start(wait_for_connections=True)
                self.generation += 1
            return {
                "ok": not self.errors,
                "error": "mcp_connect_failed" if self.errors else None,
                "servers": [{
                    "name": name, "description": config.get("description", ""),
                    "connected": name in self._sessions or self.managed_by_acp,
                    "tools": [spec["name"] for spec in self.tool_specs
                              if self.tool_group(spec["name"]) == name],
                    "error": self.errors.get(name),
                } for name, config in self.configs.items()],
            }

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with self._calls:
            self._active_calls += 1
        try:
            return await self._call(name, arguments)
        finally:
            async with self._calls:
                self._active_calls -= 1
                self._calls.notify_all()

    async def _call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._closing:
            return {"ok": False, "error": "mcp_stopped", "ambiguous": False}
        target = self._tools.get(name)
        if target is None:
            return {"ok": False, "error": "tool_not_allowed"}
        server, tool = target
        queue = self._queues.get(server)
        worker = self._workers.get(server)
        if queue is None or worker is None or worker.done():
            return {"ok": False, "error": "mcp_unavailable"}
        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        await queue.put((tool, arguments, future, current_log_context()))
        return await asyncio.shield(future)
