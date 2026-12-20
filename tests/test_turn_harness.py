import unittest

from momoi.models import ToolCall
from momoi.runtime.agent import TURN_HARNESS_SPECS, TurnHarness
from momoi.runtime.agent.protocol import (
    MAX_CONSECUTIVE_THOUGHT_ROUNDS,
    assistant_history_content,
    handle_no_tool_response,
)
from momoi.runtime.turn_support import ExternalToolTurnError
from momoi.runtime.agent.workflow import WorkflowProtocolError


class TurnHarnessTest(unittest.TestCase):
    def test_automatic_completion_preserves_stage_requirements(self):
        self.assertIsNone(TurnHarness.for_stage("owner").completion_error())
        heartbeat = TurnHarness.for_stage("heartbeat")
        self.assertEqual(heartbeat.completion_error(), "heartbeat_begin_required")
        heartbeat.started = True
        self.assertEqual(heartbeat.completion_error(), "heartbeat_activity_required")
        heartbeat.completed_tools.add("heartbeat_activity")
        self.assertIsNone(heartbeat.completion_error())
        goal = TurnHarness.for_stage("goal")
        self.assertEqual(goal.completion_error(), "goal_review_required")
        goal.completed_tools.add("goal_review")
        self.assertIsNone(goal.completion_error())

    def test_thought_rounds_have_their_own_limit(self) -> None:
        for stage in TURN_HARNESS_SPECS:
            for started in (False, True):
                for external_effect in (False, True):
                    with self.subTest(stage=stage, started=started, external_effect=external_effect):
                        workflow = stage in {
                            "subagent", "reflection", "episode_memory_maintenance", "worker_review", "memory_verification", "memory_operation",
                            "episode_consolidate", "episode_anneal", "episode_relation",
                            "current_state_maintenance",
                        }
                        messages = []
                        failed_rounds = 0
                        error_type = (
                            ExternalToolTurnError
                            if external_effect and not workflow
                            else WorkflowProtocolError
                        )
                        for attempt in range(1, MAX_CONSECUTIVE_THOUGHT_ROUNDS + 1):
                            arguments = dict(
                                workflow_correction="Use native tools" if workflow else None,
                                heartbeat_turn=stage == "heartbeat",
                                harness_started=started,
                                goal_turn=stage == "goal",
                                require_response=stage in {
                                    "owner", "heartbeat", "webhook", "subagent_report",
                                },
                                owner_turn=stage == "owner",
                                failed_rounds=failed_rounds,
                                last_tool_error="",
                                external_effect=external_effect,
                            )
                            if attempt == MAX_CONSECUTIVE_THOUGHT_ROUNDS:
                                with self.assertRaises(error_type):
                                    handle_no_tool_response(messages, "hello", **arguments)
                            else:
                                resolution = handle_no_tool_response(
                                    messages, "hello", **arguments,
                                )
                                failed_rounds = resolution.failed_rounds
                                self.assertEqual(failed_rounds, attempt)

    def test_owner_text_corrections_preserve_response_and_request_retry(self) -> None:
        for started in (False, True):
            with self.subTest(started=started):
                messages = []
                resolution = handle_no_tool_response(
                    messages, "hello", workflow_correction=None, heartbeat_turn=False,
                    harness_started=started, goal_turn=False, require_response=True,
                    owner_turn=True, failed_rounds=0, last_tool_error="",
                )
                self.assertEqual(resolution.action, "retry")
                self.assertEqual(messages[0], {"role": "assistant", "content": "hello"})
                self.assertEqual(messages[-1]["role"], "user")

    def test_private_reasoning_is_not_replayed_between_rounds(self) -> None:
        content = [
            {"type": "reasoning", "text": "openai private thought"},
            {"type": "thinking", "thinking": "anthropic private thought"},
            {"type": "redacted_thinking", "data": "opaque"},
            {"type": "tool_use", "id": "1", "name": "web_fetch", "input": {}},
        ]

        self.assertEqual(
            assistant_history_content(content),
            [{"type": "tool_use", "id": "1", "name": "web_fetch", "input": {}}],
        )

    def test_owner_can_open_and_finish_without_recall(self) -> None:
        harness = TurnHarness.for_stage("owner")
        self.assertIsNone(harness.spec.first_tool)
        self.assertTrue(harness.started)
        recall = ToolCall("recall", "recall", {})
        send = ToolCall("send", "reply", {"bubbles": ["ok"]})
        search = ToolCall("search", "memory_search", {"query": "x"})
        for calls in ([send], [search], [recall], [recall, send]):
            self.assertIsNone(harness.validate(calls))
        harness.accept_owner_update()
        self.assertIsNone(harness.validate([send]))

    def test_conversation_stages_complete_automatically_without_end_turn(self) -> None:
        for stage in ("owner", "heartbeat", "webhook", "goal"):
            with self.subTest(stage=stage):
                harness = TurnHarness.for_stage(stage)
                self.assertTrue(harness.spec.auto_complete)
                self.assertIsNone(harness.spec.terminal_tool)

    def test_webhook_harness_admits_general_tools(self) -> None:
        harness = TurnHarness.for_stage("webhook")

        self.assertIsNone(
            harness.validate([ToolCall("memory", "memory_search", {"query": "x"})])
        )
        self.assertIsNone(
            harness.validate([ToolCall("web_fetch", "web_fetch", {"url": "https://x"})])
        )

    def test_webhook_can_schedule_reminder_but_not_write_current_state(self):
        harness = TurnHarness.for_stage("webhook")
        self.assertIsNone(harness.validate([ToolCall("later", "goal_create", {})]))
        self.assertEqual(harness.validate([ToolCall("state", "current_state_finish", {})]), "tool_not_allowed")

    def test_current_state_harness_allows_optional_recall(self) -> None:
        harness = TurnHarness.for_stage("current_state_maintenance")
        self.assertIsNone(harness.validate([ToolCall("recall", "recall", {})]))
        self.assertIsNone(harness.validate([ToolCall("finish", "current_state_finish", {})]))
        self.assertEqual(
            harness.validate([ToolCall("send", "reply", {})]),
            "tool_not_allowed",
        )

    def test_required_tool_is_enforced_without_surface_projection(self) -> None:
        harness = TurnHarness.for_stage("goal")

        self.assertEqual(
            harness.validate(
                [ToolCall("work", "goal_update", {})],
                required_tool="goal_review",
            ),
            "goal_review_required",
        )
        self.assertIsNone(
            harness.validate(
                [ToolCall("review", "goal_review", {})],
                required_tool="goal_review",
            )
        )

    def test_harness_requires_its_boundary_tools_on_the_surface(self) -> None:
        harness = TurnHarness.for_stage("owner")

        harness.validate_surface({"recall", "reply"})
        with self.assertRaisesRegex(ValueError, "heartbeat_activity"):
            TurnHarness.for_stage("heartbeat").validate_surface({"heartbeat_begin"})

    def test_heartbeat_requires_separate_recall_before_first_reply(self) -> None:
        harness = TurnHarness.for_stage("heartbeat")
        begin = ToolCall("begin", "heartbeat_begin", {})
        recall = ToolCall("recall", "recall", {})
        send = ToolCall("send", "reply", {})
        voice = ToolCall("voice", "reply", {})

        self.assertIsNone(harness.validate([begin]))
        harness.accept("heartbeat_begin")
        self.assertEqual(harness.validate([send]), "recall_required_before_reply")
        self.assertEqual(harness.validate([recall, send]), "recall_required_before_reply")
        harness.accept("recall")
        self.assertEqual(harness.validate([recall, send]), "recall_required_before_reply")
        self.assertIsNone(harness.validate([send, voice]))
        harness.accept("reply")
        self.assertIsNone(harness.validate([voice]))
        harness.accept_owner_update()
        self.assertEqual(harness.validate([send]), "recall_required_before_reply")

    def test_subagent_report_requires_recall_before_first_reply(self) -> None:
        harness = TurnHarness.for_stage("subagent_report")
        send = ToolCall("send", "reply", {})

        self.assertEqual(harness.validate([send]), "recall_required_before_reply")
        self.assertIsNone(harness.completion_error())
        harness.accept("recall")
        self.assertIsNone(harness.validate([send]))
        harness.accept("reply")
        self.assertIsNone(harness.validate([send]))

    def test_owner_webhook_and_goal_reply_without_recall(self) -> None:
        for stage in ("owner", "webhook", "goal"):
            with self.subTest(stage=stage):
                harness = TurnHarness.for_stage(stage)
                self.assertNotEqual(
                    harness.validate([ToolCall("send", "reply", {})]),
                    "recall_required_before_reply",
                )


    def test_terminal_tool_must_be_alone_for_every_stage(self) -> None:
        work = ToolCall("work", "work", {})
        for stage, spec in TURN_HARNESS_SPECS.items():
            if spec.auto_complete:
                continue
            if spec.terminal_tool is None:
                harness = TurnHarness.for_stage(stage)
                harness.validate_surface({"episode_classify_turns"})
                self.assertIsNone(harness.validate([
                    ToolCall("classify", "episode_classify_turns", {"decisions": []}),
                ]))
                continue
            with self.subTest(stage=stage):
                harness = TurnHarness.for_stage(stage)
                if spec.first_tool is not None:
                    harness.accept(spec.first_tool)
                terminal = ToolCall("terminal", spec.terminal_tool, {})
                self.assertEqual(
                    harness.validate([work, terminal]),
                    f"{spec.terminal_tool}_must_be_alone" if spec.terminal_alone else None,
                )

    def test_unknown_stage_cannot_fall_back_to_an_empty_harness(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing Turn harness"):
            TurnHarness.for_stage("unknown")


if __name__ == "__main__":
    unittest.main()
