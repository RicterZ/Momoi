"""Translate Momoi MCP server configurations into ACP mcpServers entries."""

from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any

from ...mcp.config import expand_mcp_value
from ...observability.events import log_event
from ...skills import Skills

logger = logging.getLogger("momoi.runtime.acp")

_MCP_CLIENT_ERROR_RE = re.compile(r"mcp-client\(([^)]+)\)")


def build_acp_mcp_servers(servers: dict[str, dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Convert validated Momoi MCP configs to ACP session/new mcpServers entries.

    Servers whose environment variable expansion fails are skipped with a warning
    so one misconfigured server does not block the entire Worker session.
    """
    if not servers:
        return []
    result: list[dict[str, Any]] = []
    for name, raw in servers.items():
        if not isinstance(raw, dict) or raw.get("disabled", False):
            continue
        try:
            entry = _translate_server(name, raw)
        except ValueError as error:
            log_event(
                logger,
                logging.WARNING,
                "acp_mcp_server_config_skipped",
                server=name,
                reason=str(error),
            )
            continue
        if entry is not None:
            result.append(entry)
    return result


def _resolve_stdio_command(command: str) -> str:
    candidate = Path(command).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    if os.sep in command or (os.altsep and os.altsep in command):
        return os.path.abspath(candidate)
    resolved = shutil.which(command)
    if resolved is None:
        raise ValueError(f"MCP command {command!r} not found in PATH")
    return os.path.abspath(resolved)


def _translate_server(name: str, config: dict[str, Any]) -> dict[str, Any] | None:
    command = config.get("command")
    url = config.get("url") or config.get("baseUrl") or config.get("serverUrl")
    if isinstance(command, str) and command.strip():
        expanded_cmd = _resolve_stdio_command(expand_mcp_value(command.strip()))
        expanded_args = [expand_mcp_value(str(arg)) for arg in (config.get("args") or [])]
        raw_env = config.get("env") or {}
        expanded_env = [
            {"name": str(key), "value": expand_mcp_value(str(val))}
            for key, val in raw_env.items()
        ]
        return {
            "name": name,
            "command": expanded_cmd,
            "args": expanded_args,
            "env": expanded_env,
        }
    if isinstance(url, str) and url.strip():
        expanded_url = expand_mcp_value(url.strip())
        raw_headers = config.get("headers") or {}
        expanded_headers = [
            {"name": str(key), "value": expand_mcp_value(str(val))}
            for key, val in raw_headers.items()
        ]
        return {
            "type": "http",
            "name": name,
            "url": expanded_url,
            "headers": expanded_headers,
        }
    return None


def extract_failed_mcp_server(error_message: str) -> str | None:
    """Extract the MCP server name from an ACP session/new connection error."""
    match = _MCP_CLIENT_ERROR_RE.search(error_message)
    return match.group(1) if match else None


def sync_dsh_skills_link(dsh_home: Path, workspace: Path) -> Path:
    """Expose Momoi's workspace skills directory to dsh's native skill loader ($DSH_HOME/skills).

    - Ensures Momoi's workspace skills directory is initialized (including builtin skills).
    - If $DSH_HOME/skills does not exist (or is a symlink), symlinks it to <workspace>/skills
      so dashboard skill installs/uninstalls take effect immediately without duplication.
    - If $DSH_HOME/skills is already a real directory, symlinks each missing skill subdirectory
      into it without clobbering existing user-managed entries.
    """
    workspace_root = workspace.expanduser().resolve()
    Skills(workspace_root).initialize()
    skills_src = (workspace_root / "skills").resolve()
    dsh_root = dsh_home.expanduser().resolve()
    dsh_root.mkdir(parents=True, exist_ok=True)
    target = dsh_root / "skills"

    if target.is_symlink():
        try:
            if target.resolve() == skills_src:
                return target
        except OSError:
            pass
        target.unlink()
        target.symlink_to(skills_src, target_is_directory=True)
        return target

    if not target.exists():
        target.symlink_to(skills_src, target_is_directory=True)
        return target

    if target.is_dir():
        for entry in sorted(skills_src.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.is_symlink():
                continue
            link = target / entry.name
            if not link.exists() and not link.is_symlink():
                link.symlink_to(entry.resolve(), target_is_directory=True)
    return target


def read_only_mcp_tools(servers: dict[str, dict[str, Any]] | None) -> set[str]:
    """Collect configured readOnlyTools across all enabled MCP servers."""
    names: set[str] = set()
    if not servers:
        return names
    for server_name, config in servers.items():
        if not isinstance(config, dict) or config.get("disabled", False):
            continue
        for tool in config.get("readOnlyTools") or []:
            if isinstance(tool, str) and tool.strip():
                names.add(tool.strip())
                names.add(f"{server_name}__{tool.strip()}")
                names.add(f"mcp__{server_name}__{tool.strip()}")
    return names
