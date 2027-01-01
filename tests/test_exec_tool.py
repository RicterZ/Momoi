import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

from momoi.config.manager import ConfigurationManager, RevisionConflict
from momoi.config.models import ConfigError
from momoi.config.workspace import bootstrap
from momoi.models import ToolCall
from momoi.tools.builtin import BuiltinTools
from momoi.webhooks.service import WebhookService


class WebhookExecTest(unittest.IsolatedAsyncioTestCase):
    async def test_webhook_exec_keeps_argv_semantics_independent_of_agent_switch(self):
        # Executor commands remain configured argv, without Bash interpolation.
        service = object.__new__(WebhookService)
        step = {"argv": [sys.executable, "-c", "import sys; print(sys.argv[1])", "$(touch unexpected)"], "env": {}, "timeout_seconds": 5}
        state, result, error = await service._run_exec(step)
        self.assertEqual(state, "succeeded")
        self.assertEqual(result["stdout_tail"].strip(), "$(touch unexpected)")
        self.assertIsNone(error)
        step["argv"] = [sys.executable, "-c", "raise SystemExit(3)"]
        self.assertEqual((await service._run_exec(step))[2], "executor_exit_3")
        step["argv"] = [sys.executable, "-c", "import time; time.sleep(3)"]
        step["timeout_seconds"] = 0.1
        self.assertEqual((await service._run_exec(step))[::2], ("ambiguous", "executor_timeout"))


class ExecConfigTest(unittest.TestCase):
    def test_default_strict_boolean_and_partial_tools_patch(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            bootstrap(path)
            manager = ConfigurationManager(path)
            self.assertFalse(manager.validate().exec_enabled)
            app = manager.read_app()
            app["tools"].update({"result_max_chars": 9999, "result_retention_days": 10})
            path.write_text(json.dumps(app))
            revision = manager.revision()
            result = manager.save_runtime({"tools": {"exec_enabled": True}}, revision)
            self.assertTrue(manager.validate().exec_enabled)
            self.assertEqual(result["app"]["tools"]["mcp_config"], "mcp.json")
            self.assertEqual(result["app"]["tools"]["result_max_chars"], 9999)
            with self.assertRaises(RevisionConflict):
                manager.save_runtime({"tools": {"exec_enabled": False}}, revision)
            for invalid in ("true", 1, None):
                with self.assertRaises(ConfigError):
                    manager.save_runtime({"tools": {"exec_enabled": invalid}}, manager.revision())
                self.assertTrue(manager.validate().exec_enabled)
            manager.save_runtime({"tools": {"exec_enabled": False}}, manager.revision())
            self.assertFalse(manager.validate().exec_enabled)


def test_planner_file_tools_run_cleanly(tmp_path):
    tools = BuiltinTools(tmp_path)
    written = asyncio.run(tools.execute(ToolCall("w", "write_file", {"path": "note.md", "content": "草稿"})))
    assert written["ok"] is True
    read = asyncio.run(tools.execute(ToolCall("r", "read_file", {"path": "note.md"})))
    assert read["ok"] is True and "草稿" in str(read)
    rejected = asyncio.run(tools.execute(ToolCall("e", "exec", {"command": "echo nope"})))
    assert rejected["ok"] is False and rejected["error"] == "tool_not_allowed"
