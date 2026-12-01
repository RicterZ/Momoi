from tests.support import install_scripted_replyer
import asyncio
import copy
import json
import tempfile
import unittest
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer

from momoi.channel.onebot import OneBotConfig
from momoi.config.models import AppConfig
from momoi.integrations.adapters.anthropic import merge_adjacent_roles
from momoi.llm.errors import ProviderContentFiltered, ProviderUnsupportedLocation
from momoi.integrations.adapters.anthropic import AnthropicProvider
from momoi.integrations.adapters.openai import OpenAIProvider, openai_messages
from momoi.integrations.models import LLMConfig, ThinkingConfig
from momoi.models import IncomingMessage
from momoi.runtime import MomoiDaemon
from momoi.runtime.agent.protocol import (
    assistant_history_message, handle_no_tool_response, owner_request_messages,
)
from tests.support import provider_catalog, recall_response


class ReasoningContinuationTest(unittest.IsolatedAsyncioTestCase):
    async def test_owner_loop_replays_reasoning_after_tools_and_protocol_corrections(self):
        requests = []
        violations = []
        # Include empty and whitespace-only values: replay must be lossless.
        thoughts = [" first thought\n", "", "  ", "send reply", "done"]
        recall = recall_response().tool_calls[0]
        actions = [
            ("heartbeat_activity", "{}"),  # Rejected: unavailable in Owner stage.
            (recall.name, json.dumps(recall.arguments)),
            ("reply", "{"),  # Invalid tool arguments return an error to the model.
            ("reply", json.dumps({"intent": json.dumps(["修复后的回复"], ensure_ascii=False), "tone_guidance": "自然回应"})),
            None,  # Saying the turn is done must not invalidate the reply receipt.
        ]

        async def completion(request):
            payload = await request.json()
            index = len(requests)
            requests.append(payload)
            assistants = [m for m in payload["messages"] if m["role"] == "assistant"]
            actual = [m.get("reasoning_content") for m in assistants]
            if actual != thoughts[:index]:
                violations.append((index, actual))
                return web.json_response({"error": {"message": "The reasoning_content in the thinking mode must be passed back to the API."}}, status=400)
            message = {"role": "assistant", "content": "Plain response" if actions[index] is None else None,
                       "reasoning_content": thoughts[index]}
            if actions[index] is not None:
                name, arguments = actions[index]
                message["tool_calls"] = [{"id": f"call-{index}", "type": "function",
                                          "function": {"name": name, "arguments": arguments}}]
            return web.json_response({"choices": [{"message": message}]})

        app = web.Application()
        app.router.add_post("/v1/chat/completions", completion)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        with tempfile.TemporaryDirectory() as directory:
            config = AppConfig(
                providers=provider_catalog(LLMConfig(
                    str(server.make_url("/v1")), "test", "deepseek-v4-flash", 1000, 0.6, 2, 0,
                    "openai", thinking=ThinkingConfig(effort="high"),
                )),
                channel=OneBotConfig("ws://127.0.0.1", "123", 1, 60, 30, 30, 20),
                system_prompt="You are Momoi.", transcript_turns_min=4, transcript_turns_max=4,
                episode_unsummarized_tail_turns=2, memory_results=2, database=Path(directory)/"momoi.sqlite3",
                log_level="INFO",
            )
            daemon = MomoiDaemon(config)
            install_scripted_replyer(daemon)
            try:
                async with daemon.services:
                    event = IncomingMessage("continuation-test", "continuation-test", "测试", 1, 1)
                    daemon.store.add_event(event)
                    await daemon._complete_batch_turn([event], asyncio.Event(), daemon._turn_id(event.event_id))
                self.assertEqual(violations, [])
                self.assertEqual(len(requests), len(actions))
                self.assertEqual([row.text for row in daemon.store.due_outbox()], ["修复后的回复"])
                receipts = [m for m in requests[-1]["messages"] if m.get("tool_call_id") == "call-3"]
                self.assertIn("修复后的回复", json.dumps(receipts, ensure_ascii=False))
                exchanges = daemon.store.turn_exchanges([daemon._turn_id(event.event_id)])
                corrections = [result["text"] for items in exchanges.values() for item in items
                               for result in item.get("results", []) if result.get("type") == "text"]
                self.assertEqual(corrections, [])
                self.assertIn("invalid_tool_arguments_json", json.dumps(requests[3]))
                self.assertNotIn("provider_continuation", json.dumps(requests))
            finally:
                daemon.store.close()

    async def test_provider_carries_reasoning_for_text_and_tool_responses(self):
        async def completion(request):
            return web.json_response({"choices": [{"message": {
                "content": "answer", "reasoning_content": "\nprivate thought\n",
            }}]})

        app = web.Application()
        app.router.add_post("/v1/chat/completions", completion)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        config = LLMConfig(str(server.make_url("/v1")), "test", "test", 100, 0, 2, 0)
        async with OpenAIProvider(config) as provider:
            response = await provider.complete("", [{"role": "user", "content": "question"}])
        self.assertNotIn("private thought", json.dumps(response.content))
        history = assistant_history_message(response.content, response.continuation)
        self.assertEqual(openai_messages("", [history])[0]["reasoning_content"], "\nprivate thought\n")
        history["provider_continuation"]["openai"]["reasoning_content"] = "changed"
        self.assertEqual(response.continuation["openai"]["reasoning_content"], "\nprivate thought\n")

    async def test_gemini_thought_signature_round_trips_on_tool_calls(self):
        signed = {"google": {"thought_signature": "sig-1"}}
        async def completion(request):
            return web.json_response({"choices": [{"message": {"content": None, "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "recall", "arguments": "{}"}, "extra_content": signed},
                {"id": "c2", "type": "function", "function": {"name": "recall", "arguments": "{}"}},
            ]}}]})
        app = web.Application()
        app.router.add_post("/v1beta/openai/chat/completions", completion)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        config = LLMConfig(str(server.make_url("/v1beta/openai")), "test", "gemini-test", 100, 0, 2, 0)
        async with OpenAIProvider(config) as provider:
            response = await provider.complete("", [{"role": "user", "content": "question"}])
        history = assistant_history_message(response.content, response.continuation)
        calls = openai_messages("", [history], gemini=True)[0]["tool_calls"]
        self.assertEqual(calls[0]["extra_content"], signed)
        self.assertNotIn("extra_content", calls[1])
        replayed = assistant_history_message(response.content)
        calls = openai_messages("", [replayed], gemini=True)[0]["tool_calls"]
        self.assertEqual(calls[0]["extra_content"]["google"]["thought_signature"], "skip_thought_signature_validator")
        self.assertNotIn("extra_content", openai_messages("", [replayed])[0]["tool_calls"][0])

    async def test_provider_policy_errors_are_not_retried(self):
        requests = []
        cases = [
            (200, {"choices": [{"finish_reason": "content_filter: PROHIBITED_CONTENT", "index": 0}]},
             ProviderContentFiltered, "PROHIBITED_CONTENT"),
            (200, {"choices": [{"finish_reason": "content_filter", "message": {"content": None}}]},
             ProviderContentFiltered, "content_filter"),
            (400, {"error": {"code": "content_policy_violation", "message": "Blocked by policy"}},
             ProviderContentFiltered, "Blocked by policy"),
            (400, {"error": {"message": "User location is not supported for the API use."}},
             ProviderUnsupportedLocation, "User location is not supported"),
        ]
        replies = iter(cases)

        async def chat(request):
            requests.append(await request.json())
            status, payload, _, _ = next(replies)
            return web.json_response(payload, status=status)
        app = web.Application()
        app.router.add_post("/v1/chat/completions", chat)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        config = LLMConfig(str(server.make_url("/v1")), "test", "gemini-3.6-flash", 100, 0, 5, 3, "openai")
        async with OpenAIProvider(config) as provider:
            for _, _, error_type, detail in cases:
                with self.subTest(detail=detail), self.assertRaisesRegex(error_type, detail):
                    await provider.complete("", [{"role": "user", "content": "question"}])
        self.assertEqual(len(requests), len(cases))

    async def test_anthropic_signed_thinking_is_replayed_before_tool_use(self):
        thinking = {"type": "thinking", "thinking": "private", "signature": "sig-a"}
        tool_use = {"type": "tool_use", "id": "t1", "name": "recall", "input": {}}
        requests = []
        async def messages_endpoint(request):
            requests.append(await request.json())
            return web.json_response({"content": [thinking, tool_use]})
        app = web.Application()
        app.router.add_post("/v1/messages", messages_endpoint)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        config = LLMConfig(str(server.make_url("/v1")), "test", "claude-test", 100, 0, 2, 0)
        async with AnthropicProvider(config) as provider:
            response = await provider.complete("", [{"role": "user", "content": "question"}])
            history = assistant_history_message(response.content, response.continuation)
            self.assertNotIn("thinking", [block["type"] for block in history["content"]])
            result = {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}
            await provider.complete("", [{"role": "user", "content": "question"}, history, result])
        self.assertEqual(requests[-1]["messages"][1]["content"], [thinking, tool_use])
        self.assertNotIn("provider_continuation", requests[-1]["messages"][1])

    def test_all_text_correction_paths_preserve_provider_continuation(self):
        continuation = {"openai": {"reasoning_content": "private thought"}}
        for stage in ("workflow", "heartbeat", "goal", "owner", "webhook"):
            messages = []
            handle_no_tool_response(
                messages, [{"type": "text", "text": "answer"}],
                continuation=continuation, workflow_correction="retry" if stage == "workflow" else None,
                heartbeat_turn=stage == "heartbeat", harness_started=False,
                goal_turn=stage == "goal", require_response=True, owner_turn=stage == "owner",
                failed_rounds=0, last_tool_error="",
            )
            request = owner_request_messages(messages)
            self.assertEqual(request, messages)
            self.assertIsNot(request, messages)
            self.assertEqual(openai_messages("", request)[0]["reasoning_content"], "private thought")
            self.assertEqual(messages[0]["content"], [{"type": "text", "text": "answer"}])

    def test_metadata_is_not_sent_to_other_protocol_or_added_to_unrelated_messages(self):
        messages = [assistant_history_message("answer", {"openai": {"reasoning_content": "thought"}})]
        before = copy.deepcopy(messages)
        self.assertEqual(merge_adjacent_roles(messages), [{"role": "assistant", "content": "answer"}])
        self.assertEqual(messages, before)
        self.assertEqual(openai_messages("", [{"role": "assistant", "content": "old answer"}]),
                         [{"role": "assistant", "content": "old answer"}])
