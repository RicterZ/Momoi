"""End-to-end tests for ACP Worker client, MCP bridge, permissions, and SubagentWorkflow."""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from momoi.config.loading import parse_config
from momoi.config.models import ConfigError, WorkerConfig
from momoi.models import AgentReply
from momoi.runtime import MomoiDaemon
from momoi.runtime.acp import (
    AcpClient,
    build_acp_mcp_servers,
    evaluate_permission,
    parse_worker_result,
)
from tests.support import config


MOCK_ACP_SERVER = textwrap.dedent(
    """
    import json
    import os
    import sys
    import time

    sessions = {}
    counter = 0

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def request_client(req_id, method, params):
        send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
        while True:
            line = sys.stdin.readline()
            if not line:
                sys.exit(0)
            msg = json.loads(line)
            if msg.get("id") == req_id and "result" in msg:
                return msg["result"]
            if msg.get("method") == "session/cancel":
                return {"cancelled": True}

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        msg = json.loads(raw)
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "mock-acp", "version": "1.0.0", "pid": os.getpid()},
                    "agentCapabilities": {"mcpCapabilities": {"http": True}},
                    "authMethods": [],
                },
            })
            continue

        if method == "session/new":
            mcp_servers = params.get("mcpServers") or []
            names = [s.get("name") for s in mcp_servers]
            if "broken_mcp" in names:
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32603,
                        "message": "Internal error",
                        "data": {"details": "mcp-client(broken_mcp): initial connection failed"},
                    },
                })
                continue
            counter += 1
            sid = f"sess-{os.getpid()}-{counter}"
            sessions[sid] = {
                "cwd": params.get("cwd", ""),
                "mcp_servers": mcp_servers,
                "turns": 0,
                "config": {},
            }
            send({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": sid}})
            continue

        if method == "session/set_config_option":
            sid = params.get("sessionId")
            if sid in sessions:
                sessions[sid]["config"][params.get("configId")] = params.get("value")
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        if method == "session/close":
            sessions.pop(params.get("sessionId"), None)
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            continue

        if method == "session/cancel":
            log_path = os.environ.get("MOCK_ACP_CANCEL_LOG")
            if log_path:
                with open(log_path, "a", encoding="utf-8") as fh:
                    fh.write(str(params.get("sessionId")) + "\\n")
            continue

        if method == "session/prompt":
            sid = params.get("sessionId")
            sess = sessions[sid]
            sess["turns"] += 1
            text = "\\n".join(
                block.get("text", "") for block in (params.get("prompt") or []) if isinstance(block, dict)
            )

            if "MODE:CRASH" in text:
                sys.exit(1)

            if "MODE:HANG" in text and sess["turns"] == 1:
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "Downloading video stream now"},
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-hang",
                            "title": "bash",
                            "kind": "other",
                            "status": "in_progress",
                            "rawInput": {"command": "ffmpeg -i input.mp4 out.gif"},
                        },
                    },
                })
                # Wait for cancel notification or exit.
                for follow in sys.stdin:
                    follow = follow.strip()
                    if not follow:
                        continue
                    fmsg = json.loads(follow)
                    if fmsg.get("method") == "session/cancel":
                        log_path = os.environ.get("MOCK_ACP_CANCEL_LOG")
                        if log_path:
                            with open(log_path, "a", encoding="utf-8") as fh:
                                fh.write(str(fmsg.get("params", {}).get("sessionId")) + "\\n")
                        send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "cancelled"}})
                        break
                continue

            if "MODE:PLAIN" in text:
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"plain ok pid={os.getpid()}"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            if "MODE:PERMISSION" in text:
                protected_path = os.environ.get("MOCK_PROTECTED_PATH", "/tmp/momoi.sqlite3")
                perm_res = request_client(
                    "perm-1",
                    "session/request_permission",
                    {
                        "sessionId": sid,
                        "toolCall": {
                            "toolCallId": "tc-perm",
                            "title": "write_file",
                            "kind": "edit",
                            "locations": [{"path": protected_path}],
                        },
                        "options": [
                            {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
                            {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
                        ],
                    },
                )
                decision = perm_res.get("outcome", {}).get("optionId", "unknown")
                payload = json.dumps({"status": "succeeded", "summary": f"perm={decision}"})
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"```momoi-result\\n{payload}\\n```"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            if "MODE:BLOCK_THEN_RESUME" in text and sess["turns"] == 1:
                qr_path = os.path.join(sess["cwd"], "artifacts", "qr.png")
                with open(qr_path, "wb") as fh:
                    fh.write(b"fake-png-bytes")
                payload = json.dumps({
                    "status": "blocked",
                    "block_reason": "需要用户扫码登录",
                    "artifacts": [{"kind": "image", "path": "artifacts/qr.png", "label": "登录二维码"}],
                }, ensure_ascii=False)
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"```momoi-result\\n{payload}\\n```"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            if sess["turns"] >= 2:
                payload = json.dumps({
                    "status": "succeeded",
                    "summary": f"resumed sid={sid} turn={sess['turns']} msg={text[-40:]}",
                }, ensure_ascii=False)
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": sid,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": f"```momoi-result\\n{payload}\\n```"},
                        },
                    },
                })
                send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
                continue

            # Default structured success with tool call, usage, and valid + invalid artifacts.
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "tc-1",
                        "title": "bash",
                        "kind": "other",
                        "status": "in_progress",
                        "rawInput": {"command": "echo hi"},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "tc-1",
                        "status": "completed",
                        "content": [{"type": "content", "content": {"type": "text", "text": "hi\\n"}}],
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {"sessionUpdate": "usage_update", "used": 1234, "size": 1048576},
                },
            })
            out_file = os.path.join(sess["cwd"], "artifacts", "report.txt")
            with open(out_file, "w", encoding="utf-8") as fh:
                fh.write("artifact content")
            mcp_names = [s.get("name") for s in sess["mcp_servers"]]
            payload = json.dumps({
                "status": "succeeded",
                "summary": f"done pid={os.getpid()} mcps={','.join(mcp_names)} cfg={sess['config']}",
                "artifacts": [
                    {"kind": "file", "path": out_file, "label": "有效报告"},
                    {"kind": "file", "path": "/etc/passwd", "label": "越界文件"},
                ],
            }, ensure_ascii=False)
            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": sid,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": f"```momoi-result\\n{payload}\\n```"},
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"stopReason": "end_turn"}})
    """
)


def _write_mock_server(tmp_path: Path) -> Path:
    script = tmp_path / "mock_acp_server.py"
    script.write_text(MOCK_ACP_SERVER, encoding="utf-8")
    return script


def _make_daemon(
    tmp_path: Path,
    script: Path,
    *,
    env: dict[str, str] | None = None,
    mcp_servers: dict | None = None,
    worker_overrides: dict | None = None,
) -> MomoiDaemon:
    worker = WorkerConfig(
        command=sys.executable,
        args=("-u", str(script)),
        env=tuple(sorted((env or {}).items())),
        **(worker_overrides or {}),
    )
    app_cfg = replace(config(str(tmp_path)), worker=worker, mcp_servers=mcp_servers)
    return MomoiDaemon(app_cfg)


def test_acp_normal_completion_mcp_passthrough_artifacts_and_reuse(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_MCP_TOKEN", "secret-token")
    script = _write_mock_server(tmp_path)
    mcp_servers = {
        "good_http": {
            "url": "https://example.test/mcp",
            "headers": {"Authorization": "Bearer ${TEST_MCP_TOKEN}"},
            "description": "Good HTTP MCP",
        },
        "broken_mcp": {
            "command": "echo",
            "args": ["nope"],
            "description": "Broken MCP",
        },
    }

    async def run():
        daemon = _make_daemon(
            tmp_path,
            script,
            mcp_servers=mcp_servers,
            worker_overrides={"model": '["deepseek-official","deepseek-v4-flash"]', "reasoning_effort": "low"},
        )
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        try:
            t1 = daemon.store.create_subagent_task("turn-1", channel, "查状态", "查一下状态")
            await daemon._run_subagent_task(daemon.store.claim_subagent_task())
            await asyncio.gather(*daemon._subagent_wakeups)

            r1 = daemon.store.subagent_task(t1["id"])
            assert r1["status"] == "succeeded"
            assert "mcps=good_http" in r1["summary"]
            assert "broken_mcp" not in r1["summary"]
            assert "reasoning_effort" in r1["summary"]
            # Only the valid workdir artifact is kept; /etc/passwd is rejected.
            assert len(r1["artifacts"]) == 1
            assert r1["artifacts"][0]["label"] == "有效报告"
            assert Path(r1["artifacts"][0]["path"]).is_file()

            # Journal recorded tool_call, tool_result, and acp_usage.
            journal = daemon.store._db.execute(
                "SELECT item_type FROM turn_journal WHERE turn_id=? ORDER BY sequence",
                (r1["turn_id"],),
            ).fetchall()
            types = [row[0] for row in journal]
            assert "tool_call" in types and "tool_result" in types and "acp_usage" in types

            # Dashboard trajectory receives Worker thinking calls linked to turn_id with enriched tool_results.
            detail = daemon.store.dashboard_thinking_detail(r1["turn_id"])
            assert detail["ok"] and detail["calls"]
            worker_calls = [c for c in detail["calls"] if c.get("stage") == "subagent"]
            assert worker_calls
            assert any(
                action.get("name") == "bash" and action.get("result")
                for c in worker_calls
                for action in (c.get("actions") or [])
            )

            # Second task reuses the exact same ACP subprocess PID.
            t2 = daemon.store.create_subagent_task("turn-2", channel, "纯文本", "MODE:PLAIN")
            await daemon._run_subagent_task(daemon.store.claim_subagent_task())
            await asyncio.gather(*daemon._subagent_wakeups)
            r2 = daemon.store.subagent_task(t2["id"])
            assert r2["status"] == "succeeded"
            pid1 = r1["summary"].split("pid=")[1].split()[0]
            pid2 = r2["summary"].split("pid=")[1].split()[0]
            assert pid1 == pid2
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_acp_block_and_resume_same_session_with_artifact(tmp_path):
    script = _write_mock_server(tmp_path)

    async def run():
        daemon = _make_daemon(tmp_path, script)
        channel = next(iter(daemon.channels))
        task = daemon.store.create_subagent_task("turn-1", channel, "登录微博", "MODE:BLOCK_THEN_RESUME")
        seen_prompts: list[str] = []

        async def wake(prompt, *_args, **_kwargs):
            seen_prompts.append(prompt)
            if "需要用户扫码登录" in prompt:
                assert "登录二维码" in prompt
                await asyncio.sleep(0.05)
                daemon.message_running_subagent(task["id"], "已经扫码完成")
            return AgentReply([])

        daemon._request_webhook_turn = wake
        try:
            await asyncio.wait_for(daemon._run_subagent_task(daemon.store.claim_subagent_task()), 10)
            await asyncio.gather(*daemon._subagent_wakeups)
            finished = daemon.store.subagent_task(task["id"])
            assert finished["status"] == "succeeded"
            assert "turn=2" in finished["summary"]
            assert any("已挂起等你回复" in p for p in seen_prompts)
            assert any("已结束" in p for p in seen_prompts)
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_acp_block_timeout_marks_task_blocked(tmp_path):
    script = _write_mock_server(tmp_path)

    async def run():
        daemon = _make_daemon(
            tmp_path, script, worker_overrides={"block_timeout_seconds": 0.1},
        )
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        task = daemon.store.create_subagent_task("turn-1", channel, "登录微博", "MODE:BLOCK_THEN_RESUME")
        try:
            await daemon._run_subagent_task(daemon.store.claim_subagent_task())
            await asyncio.gather(*daemon._subagent_wakeups)
            finished = daemon.store.subagent_task(task["id"])
            assert finished["status"] == "blocked"
            assert "需要用户扫码登录" in finished["summary"]
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_acp_cancel_sends_session_cancel(tmp_path):
    script = _write_mock_server(tmp_path)
    cancel_log = tmp_path / "cancels.log"

    async def run():
        daemon = _make_daemon(tmp_path, script, env={"MOCK_ACP_CANCEL_LOG": str(cancel_log)})
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        task = daemon.store.create_subagent_task("turn-1", channel, "长任务", "MODE:HANG")
        claimed = daemon.store.claim_subagent_task()
        try:
            run_task = asyncio.create_task(daemon._run_subagent_task(claimed))
            daemon._running_subagent = (task["id"], run_task)
            await asyncio.sleep(0.25)
            daemon.cancel_running_subagent(task["id"])
            with pytest.raises(asyncio.CancelledError):
                await run_task
            assert cancel_log.exists() and cancel_log.read_text(encoding="utf-8").strip()
            assert daemon.store.subagent_task(task["id"])["status"] == "failed"
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_acp_timeout_cancels_and_fails_task(tmp_path):
    script = _write_mock_server(tmp_path)
    cancel_log = tmp_path / "cancels.log"

    async def run():
        daemon = _make_daemon(
            tmp_path,
            script,
            env={"MOCK_ACP_CANCEL_LOG": str(cancel_log)},
            worker_overrides={"timeout_seconds": 0.3},
        )
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        task = daemon.store.create_subagent_task("turn-1", channel, "超时任务", "MODE:HANG")
        try:
            await daemon._run_subagent_task(daemon.store.claim_subagent_task())
            await asyncio.gather(*daemon._subagent_wakeups)
            finished = daemon.store.subagent_task(task["id"])
            assert finished["status"] == "failed"
            assert "超时" in finished["summary"]
            assert cancel_log.exists()
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_acp_crash_recovery_restarts_process_for_next_task(tmp_path):
    script = _write_mock_server(tmp_path)

    async def run():
        daemon = _make_daemon(tmp_path, script)
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        try:
            t1 = daemon.store.create_subagent_task("turn-1", channel, "会崩溃", "MODE:CRASH")
            await daemon._run_subagent_task(daemon.store.claim_subagent_task())
            await asyncio.gather(*daemon._subagent_wakeups)
            r1 = daemon.store.subagent_task(t1["id"])
            assert r1["status"] == "failed"
            assert not daemon.acp_worker.is_running

            # Next task automatically respawns ACP and succeeds.
            t2 = daemon.store.create_subagent_task("turn-2", channel, "恢复后", "MODE:PLAIN")
            await daemon._run_subagent_task(daemon.store.claim_subagent_task())
            await asyncio.gather(*daemon._subagent_wakeups)
            r2 = daemon.store.subagent_task(t2["id"])
            assert r2["status"] == "succeeded"
            assert daemon.acp_worker.is_running
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_acp_permission_callback_protects_momoi_state_files(tmp_path):
    script = _write_mock_server(tmp_path)
    protected = tmp_path / "momoi.sqlite3"

    async def run():
        daemon = _make_daemon(tmp_path, script, env={"MOCK_PROTECTED_PATH": str(protected)})
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        task = daemon.store.create_subagent_task("turn-1", channel, "写保护文件", "MODE:PERMISSION")
        try:
            await daemon._run_subagent_task(daemon.store.claim_subagent_task())
            await asyncio.gather(*daemon._subagent_wakeups)
            finished = daemon.store.subagent_task(task["id"])
            assert finished["status"] == "succeeded"
            assert "perm=reject_once" in finished["summary"]
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_permission_policy_modes(tmp_path):
    workdir = tmp_path / "artifacts" / "t1"
    workdir.mkdir(parents=True)
    options = [
        {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    ]

    # read_only mode allows read and configured readOnlyTools, denies edit.
    d_read = evaluate_permission(
        {"toolCall": {"title": "read_file", "kind": "read"}, "options": options},
        policy="read_only",
        workdir=workdir,
    )
    assert d_read.allowed and d_read.response["outcome"]["optionId"] == "allow_once"

    d_ro_mcp = evaluate_permission(
        {"toolCall": {"title": "GetLiveContext", "kind": "other"}, "options": options},
        policy="read_only",
        workdir=workdir,
        read_only_tools={"GetLiveContext"},
    )
    assert d_ro_mcp.allowed

    d_edit = evaluate_permission(
        {"toolCall": {"title": "write_file", "kind": "edit", "locations": [{"path": str(workdir / "a.txt")}]}, "options": options},
        policy="read_only",
        workdir=workdir,
    )
    assert not d_edit.allowed and d_edit.response["outcome"]["optionId"] == "reject_once"

    # workspace mode allows edit inside workdir, rejects outside workspace.
    d_ws_ok = evaluate_permission(
        {"toolCall": {"title": "write_file", "kind": "edit", "locations": [{"path": str(workdir / "a.txt")}]}, "options": options},
        policy="workspace",
        workdir=workdir,
        workspace=tmp_path,
    )
    assert d_ws_ok.allowed

    d_ws_out = evaluate_permission(
        {"toolCall": {"title": "write_file", "kind": "edit", "locations": [{"path": "/etc/hosts"}]}, "options": options},
        policy="workspace",
        workdir=workdir,
        workspace=tmp_path,
    )
    assert not d_ws_out.allowed


def test_mcp_bridge_translation_and_missing_env_skip(monkeypatch):
    monkeypatch.setenv("API_KEY", "k123")
    monkeypatch.delenv("MISSING_KEY", raising=False)
    monkeypatch.setattr(
        "momoi.runtime.acp.mcp_bridge.shutil.which",
        lambda cmd: "/usr/local/bin/uvx" if cmd == "uvx" else None,
    )
    servers = {
        "ha": {
            "url": "https://ha.local/mcp",
            "headers": {"Authorization": "Bearer ${API_KEY}"},
            "description": "HA",
        },
        "weibo": {
            "command": "uvx",
            "args": ["mcp-weibo", "--token", "${API_KEY}"],
            "env": {"WEIBO_TOKEN": "${API_KEY}"},
            "description": "Weibo",
        },
        "missing_bin": {
            "command": "nonexistent_mcp_binary_xyz",
            "description": "missing binary",
        },
        "disabled_one": {"command": "echo", "disabled": True, "description": "off"},
        "broken_env": {"url": "https://x.local/${MISSING_KEY}", "description": "bad"},
    }
    translated = build_acp_mcp_servers(servers)
    assert len(translated) == 2
    by_name = {item["name"]: item for item in translated}
    assert by_name["ha"] == {
        "type": "http",
        "name": "ha",
        "url": "https://ha.local/mcp",
        "headers": [{"name": "Authorization", "value": "Bearer k123"}],
    }
    assert by_name["weibo"] == {
        "name": "weibo",
        "command": "/usr/local/bin/uvx",
        "args": ["mcp-weibo", "--token", "k123"],
        "env": [{"name": "WEIBO_TOKEN", "value": "k123"}],
    }


def test_parse_worker_result_variants():
    structured = parse_worker_result(
        '前文说明\n```momoi-result\n{"status": "succeeded", "summary": "已完成", "artifacts": []}\n```'
    )
    assert structured.structured and structured.status == "succeeded" and structured.summary == "已完成"

    plain = parse_worker_result("直接输出的结果")
    assert not plain.structured and plain.status == "succeeded" and plain.summary == "直接输出的结果"

    empty = parse_worker_result("   ")
    assert empty.status == "failed"


def test_worker_config_parsing_and_validation(tmp_path):
    (tmp_path / "prompts").mkdir()
    (tmp_path / "prompts" / "SOUL.md").write_text("soul", encoding="utf-8")
    base = {
        "channels": {"primary": "", "enabled": {}},
        "context": {"soul_prompt": "prompts/SOUL.md"},
        "storage": {"database": "momoi.sqlite3"},
        "logging": {"level": "INFO"},
        "thinking": {"stages": {"subagent": "high", "owner": "low"}},
        "worker": {
            "command": "dsh",
            "args": ["--profile", "acp"],
            "env": {"FOO": "bar"},
            "model": '["deepseek-official","deepseek-v4-flash"]',
            "reasoning_effort": "low",
            "timeout_seconds": 300,
            "block_timeout_seconds": 120,
            "permission_policy": "read_only",
        },
    }
    cfg = parse_config(base, tmp_path / "config.json", providers=config(str(tmp_path)).providers)
    assert cfg.worker.command == "dsh"
    assert cfg.worker.args == ("--profile", "acp")
    assert cfg.worker.env == (("FOO", "bar"),)
    assert cfg.worker.reasoning_effort == "low"
    assert cfg.worker.permission_policy == "read_only"
    assert "subagent" not in cfg.thinking_stages

    bad = {**base, "worker": {"permission_policy": "invalid"}}
    with pytest.raises(ConfigError):
        parse_config(bad, tmp_path / "config.json", providers=config(str(tmp_path)).providers)


def test_dsh_mcp_overlay_generation_and_planner_stays_clean(tmp_path, monkeypatch):
    import stat
    import yaml
    from momoi.runtime.acp import write_dsh_mcp_overlay

    monkeypatch.setenv("HA_TOKEN", "tok-1")
    monkeypatch.setattr(
        "momoi.runtime.acp.mcp_bridge.shutil.which",
        lambda cmd: "/usr/local/bin/npx" if cmd == "npx" else None,
    )
    mcp_servers = {
        "homeassistant": {
            "url": "https://ha.test/mcp",
            "headers": {"Authorization": "Bearer ${HA_TOKEN}"},
            "description": "HomeAssistant 智能家居",
        },
        "brave-search": {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-brave-search"],
            "env": {"BRAVE_API_KEY": "${HA_TOKEN}"},
            "description": "搜索",
        },
        "disabled_one": {"command": "echo", "disabled": True, "description": "off"},
    }
    overlay = tmp_path / "dsh" / "mcp-overlay.yml"
    mounted = write_dsh_mcp_overlay(mcp_servers, overlay)
    assert mounted == ["homeassistant", "brave-search"]
    assert stat.S_IMODE(overlay.stat().st_mode) == 0o600
    docs = yaml.safe_load(overlay.read_text(encoding="utf-8"))
    assert len(docs) == 1 and "insert" in docs[0]
    inserted = docs[0]["insert"]
    assert len(inserted) == 2
    assert inserted[0]["name"] == "@deepseek-ai/dsh-mcp-client"
    assert inserted[0]["config"]["toolLoading"] == "on-demand"
    assert inserted[0]["config"]["failOnStartupError"] is False
    assert inserted[0]["config"]["transport"] == "streamable-http"
    assert inserted[1]["config"]["transport"] == "stdio"
    assert inserted[1]["config"]["command"] == "/usr/local/bin/npx"

    # Default dsh worker auto-attaches --patch <overlay>, and Planner system stays clean (no MCP/Skill catalog).
    daemon = MomoiDaemon(replace(config(str(tmp_path)), mcp_servers=mcp_servers))
    try:
        assert "--patch" in daemon.acp_worker.args
        assert str(daemon._acp_mcp_overlay_path) in daemon.acp_worker.args
        system_text = "\n".join(b["text"] for b in daemon._system(planner=True))
        assert "HomeAssistant 智能家居" not in system_text
        assert "mcp-install" not in system_text
    finally:
        daemon.store.close()


def test_acp_in_flight_steer_cancels_and_resumes_same_session(tmp_path):
    from momoi.models import ToolCall

    script = _write_mock_server(tmp_path)
    cancel_log = tmp_path / "steer_cancels.log"

    async def run():
        daemon = _make_daemon(tmp_path, script, env={"MOCK_ACP_CANCEL_LOG": str(cancel_log)})
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        channel = next(iter(daemon.channels))
        task = daemon.store.create_subagent_task("turn-1", channel, "运行中插话", "MODE:HANG")
        claimed = daemon.store.claim_subagent_task()
        req = type("R", (), {
            "turn_id": "turn-status",
            "delivery_channel": type("C", (), {"name": channel})(),
        })()
        try:
            run_task = asyncio.create_task(daemon._run_subagent_task(claimed))
            daemon._running_subagent = (task["id"], run_task)
            # Wait until the in-flight tool_call update arrives.
            for _ in range(100):
                live = daemon.subagent_progress_snapshot(task, detail=True)
                if live and live.get("current_tools"):
                    break
                await asyncio.sleep(0.02)

            # Query subagent_status (both detail and list) while running.
            status_detail = daemon.tool_batch._subagent_tool(
                ToolCall("st-1", "subagent_status", {"task_id": task["id"]}), req,
            )
            assert status_detail["ok"] and status_detail["progress"]["current_tools"][0]["tool"] == "bash"
            assert "ffmpeg" in status_detail["progress"]["current_tools"][0]["input"]
            assert "Downloading video stream" in status_detail["progress"]["latest_note"]

            status_list = daemon.tool_batch._subagent_tool(
                ToolCall("st-2", "subagent_status", {}), req,
            )
            assert status_list["ok"] and status_list["tasks"][0]["progress"]["current_tools"][0]["tool"] == "bash"

            sid_before = daemon._subagent_in_flight_sessions[task["id"]]
            res = daemon.steer_running_subagent(task["id"], "改用新方向继续")
            assert res["ok"] and res["state"] == "steering"

            await asyncio.wait_for(run_task, 10)
            await asyncio.gather(*daemon._subagent_wakeups)

            finished = daemon.store.subagent_task(task["id"])
            assert finished["status"] == "succeeded"
            assert f"sid={sid_before}" in finished["summary"]
            assert "turn=2" in finished["summary"]
            assert cancel_log.exists() and sid_before in cancel_log.read_text(encoding="utf-8")

            # After completion, subagent_status(task_id) still shows journal steps.
            after_detail = daemon.tool_batch._subagent_tool(
                ToolCall("st-3", "subagent_status", {"task_id": task["id"]}), req,
            )
            assert after_detail["ok"] and after_detail["progress"]["recent_steps"][0]["tool"] == "bash"
        finally:
            await daemon.acp_worker.close()
            daemon.store.close()

    asyncio.run(run())


def test_dsh_skills_link_sync_and_planner_stays_skill_free(tmp_path):
    from momoi.runtime.acp import sync_dsh_skills_link

    workspace = tmp_path / "ws"
    (workspace / "skills" / "my-skill").mkdir(parents=True)
    (workspace / "skills" / "my-skill" / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: Custom test skill.\n---\nBody\n",
        encoding="utf-8",
    )

    # 1. Fresh DSH_HOME -> symlinks $DSH_HOME/skills directly to <workspace>/skills.
    dsh_home = workspace / "dsh"
    target = sync_dsh_skills_link(dsh_home, workspace)
    assert target.is_symlink()
    assert target.resolve() == (workspace / "skills").resolve()
    assert (target / "my-skill" / "SKILL.md").is_file()
    assert (target / "mcp-install" / "SKILL.md").is_file()

    # 2. Pre-existing real $DSH_HOME/skills dir -> links individual skill subdirs without clobbering.
    dsh_home2 = tmp_path / "dsh2"
    (dsh_home2 / "skills" / "existing-skill").mkdir(parents=True)
    (dsh_home2 / "skills" / "existing-skill" / "SKILL.md").write_text("keep", encoding="utf-8")
    target2 = sync_dsh_skills_link(dsh_home2, workspace)
    assert target2.is_dir() and not target2.is_symlink()
    assert (target2 / "existing-skill" / "SKILL.md").read_text(encoding="utf-8") == "keep"
    assert (target2 / "my-skill").is_symlink()
    assert (target2 / "mcp-install").is_symlink()

    # 3. Planner system prompt does not include skills.
    daemon = MomoiDaemon(config(str(tmp_path)))
    try:
        system_text = "\n".join(b["text"] for b in daemon._system(planner=True))
        assert "mcp-install" not in system_text
        assert (Path(daemon.acp_worker.env["DSH_HOME"]) / "skills").is_symlink()
    finally:
        daemon.store.close()


