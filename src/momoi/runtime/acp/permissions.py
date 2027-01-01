"""Permission policy for ACP session/request_permission callbacks."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

READ_ONLY_TOOL_KINDS = frozenset({"read", "search", "fetch", "think"})
PROTECTED_FILENAMES = frozenset({
    "momoi.sqlite3",
    "momoi.sqlite3-wal",
    "momoi.sqlite3-shm",
    "providers.yaml",
    "config.json",
    "mcp.json",
    ".credentials.yaml",
})


@dataclass(frozen=True)
class PermissionDecision:
    allowed: bool
    reason: str
    response: dict[str, Any]


def _pick_option(options: list[dict[str, Any]], *, allow: bool) -> str | None:
    preferred = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
    for kind in preferred:
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") == kind and isinstance(opt.get("optionId"), str):
                return opt["optionId"]
    # Fallback to first/last option if agent uses custom kinds.
    if options and isinstance(options[0], dict) and isinstance(options[0].get("optionId"), str):
        return options[0]["optionId"] if allow else options[-1].get("optionId")
    return None


def _extract_paths(tool_call: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, dict) and isinstance(loc.get("path"), str):
                paths.append(loc["path"])
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, dict):
        for key in ("path", "file_path", "target_path", "source", "destination"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val.strip())
    return paths


def _touches_protected_path(paths: list[str], *, workspace: Path | None) -> str | None:
    ws_root = workspace.resolve() if workspace is not None else None
    for raw in paths:
        try:
            resolved = Path(raw).expanduser().resolve()
        except OSError:
            continue
        if resolved.name in PROTECTED_FILENAMES:
            if ws_root is None or resolved.is_relative_to(ws_root):
                return str(resolved)
    return None


def evaluate_permission(
    params: dict[str, Any],
    *,
    policy: str = "workspace",
    workdir: Path,
    workspace: Path | None = None,
    read_only_tools: set[str] | None = None,
) -> PermissionDecision:
    """Evaluate an ACP session/request_permission payload under the configured policy."""
    options = params.get("options") if isinstance(params.get("options"), list) else []
    tool_call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
    kind = str(tool_call.get("kind") or "other").lower()
    title = str(tool_call.get("title") or "").strip()

    def decide(allow: bool, reason: str) -> PermissionDecision:
        opt_id = _pick_option(options, allow=allow)
        if opt_id is None:
            return PermissionDecision(allow, reason, {"outcome": {"outcome": "cancelled"}})
        return PermissionDecision(
            allow,
            reason,
            {"outcome": {"outcome": "selected", "optionId": opt_id}},
        )

    if policy == "auto_allow":
        return decide(True, "policy_auto_allow")

    if policy == "read_only":
        if kind in READ_ONLY_TOOL_KINDS or (read_only_tools and title in read_only_tools):
            return decide(True, "policy_read_only_allowed")
        return decide(False, f"policy_read_only_denied:{kind}:{title}")

    # Default "workspace" policy: allow reads and normal work, protect Momoi's own state files.
    if kind in READ_ONLY_TOOL_KINDS:
        return decide(True, "read_only_kind")

    paths = _extract_paths(tool_call)
    protected = _touches_protected_path(paths, workspace=workspace)
    if protected is not None:
        return decide(False, f"protected_path:{protected}")

    # If the tool call targets explicit file paths for edit/delete, require them inside workdir or workspace.
    if kind in {"edit", "delete"} and paths:
        allowed_roots = [workdir.resolve()]
        if workspace is not None:
            allowed_roots.append(workspace.resolve())
        for raw in paths:
            try:
                resolved = Path(raw).expanduser().resolve()
            except OSError:
                return decide(False, f"invalid_path:{raw}")
            if not any(resolved.is_relative_to(root) for root in allowed_roots):
                return decide(False, f"path_outside_workspace:{resolved}")

    return decide(True, "workspace_policy_allowed")
