import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from aiohttp import web
from aiohttp.test_utils import TestServer

from momoi.config.runtime_fields import THINKING_STAGES
from momoi.integrations.adapters.anthropic import AnthropicProvider
from momoi.integrations.adapters.openai import OpenAIProvider
from momoi.integrations.adapters.openai_responses import OpenAIResponsesProvider
from momoi.integrations.models import LLMConfig, ThinkingConfig
from momoi.integrations.request_context import (
    model_request,
    prompt_cache_key_for_stage,
    requested_prompt_cache_key,
    requested_thinking_effort,
)
from momoi.models import ProviderResponse
from momoi.runtime.agent.harness import TURN_HARNESS_SPECS
from momoi.runtime.agent.model_round import ModelRoundRunner


class ModelRequestTest(unittest.IsolatedAsyncioTestCase):
    def runner(self, stages):
        return ModelRoundRunner(
            SimpleNamespace(fit=lambda *args: 0, check_budget=lambda *args: None),
            SimpleNamespace(record_turn_usage=Mock()),
            thinking_stages=stages,
        )

    async def run_round(self, runner, stage, complete):
        return await runner.run(
            [], [{"role": "user", "content": "Hello"}], [], complete=complete,
            system_policy=None, authority="agent",
            require_tool=False, required_tool=None,
            history_messages=0, stage=stage, turn_id="turn", round_number=1,
            channel="test", goal_id=None,
        )

    def test_all_runtime_stages_have_metadata(self):
        self.assertEqual(set(THINKING_STAGES), set(TURN_HARNESS_SPECS) | {"topic_selection", "replyer", "phone_replyer"})

    async def test_runtime_stage_overrides_reach_both_provider_wire_formats(self):
        payloads = []

        async def handler(request):
            payload = await request.json()
            payloads.append(payload)
            if request.path == "/v1/messages":
                return web.json_response({"content": [{"type": "text", "text": "OK"}]})
            return web.json_response({"choices": [{"message": {"content": "OK"}}]})

        app = web.Application()
        app.router.add_post("/v1/messages", handler)
        app.router.add_post("/v1/chat/completions", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        config = LLMConfig(
            base_url=str(server.make_url("/v1")), api_key="test", model="test",
            max_tokens=100, temperature=0.6, timeout_seconds=2, max_retries=0,
            thinking=ThinkingConfig(effort="high"),
        )
        stage_efforts = {
            "episode_anneal": "low", "webhook": "max",
            "reflection": "medium", "goal": "xhigh",
        }
        runner = self.runner(stage_efforts)
        for cls in (OpenAIProvider, AnthropicProvider):
            async with cls(config) as provider:
                async def complete(system, messages, tools, required, selected):
                    return await provider.complete(system, messages, tools, require_tool=required, required_tool=selected)

                for stage, expected in {**stage_efforts, "owner": "high"}.items():
                    await self.run_round(runner, stage, complete)
                    payload = payloads[-1]
                    actual = payload.get("reasoning_effort") if cls is OpenAIProvider else payload["output_config"]["effort"]
                    self.assertEqual(actual, expected)
                    self.assertNotIn("temperature", payload)
                self.assertEqual(provider.config.thinking.effort, "high")
                self.assertFalse(hasattr(provider.config.thinking, "stages"))
                await provider.complete("", [{"role": "user", "content": "Probe"}])
                last = payloads[-1]
                self.assertEqual(last.get("reasoning_effort", last.get("output_config", {}).get("effort")), "high")

    async def test_off_is_explicit_and_different_from_provider_default(self):
        payloads = []
        async def handler(request):
            payloads.append(await request.json())
            if request.path == "/v1/messages":
                return web.json_response({"content": [{"type": "text", "text": "OK"}]})
            return web.json_response({"choices": [{"message": {"content": "OK"}}]})
        app = web.Application()
        app.router.add_post("/v1/messages", handler)
        app.router.add_post("/v1/chat/completions", handler)
        async with TestServer(app) as server:
            for cls, model in ((OpenAIProvider, "deepseek-flash"), (AnthropicProvider, "claude-test"), (OpenAIProvider, "gpt-test")):
                for effort in ("off", ""):
                    config = LLMConfig(base_url=str(server.make_url("/v1")), api_key="test", model=model,
                        max_tokens=100, temperature=.6, timeout_seconds=2, max_retries=0,
                        thinking=ThinkingConfig(effort=effort))
                    async with cls(config) as provider:
                        await provider.complete("", [{"role": "user", "content": "Hello"}])
                        payload = payloads[-1]
                        self.assertNotIn("output_config", payload)
                        if not effort:
                            self.assertNotIn("thinking", payload)
                            self.assertNotIn("reasoning_effort", payload)
                        elif model == "gpt-test":
                            self.assertEqual(payload["reasoning_effort"], "none")
                            self.assertNotIn("thinking", payload)
                        else:
                            self.assertEqual(payload["thinking"], {"type": "disabled"})
                            self.assertNotIn("reasoning_effort", payload)
                        with model_request(thinking_effort="off"):
                            await provider.complete("", [{"role": "user", "content": "Stage override"}])
                        self.assertEqual(payloads[-1].get("thinking", {}).get("type", payloads[-1].get("reasoning_effort")),
                                         "none" if model == "gpt-test" else "disabled")

    async def test_gemini_compatible_endpoint_gets_only_supported_reasoning_effort(self):
        payloads = []
        async def handler(request):
            payloads.append(await request.json())
            return web.json_response({"choices": [{"message": {"content": "OK"}}]})
        app = web.Application()
        app.router.add_post("/v1beta/openai/chat/completions", handler)
        async with TestServer(app) as server:
            for effort, expected in (("off", "none"), ("low", "low"), ("high", "high"), ("xhigh", "high"), ("max", "high"), ("", None)):
                config = LLMConfig(base_url=str(server.make_url("/v1beta/openai")), api_key="test", model="gemini-3.8-flash",
                    max_tokens=100, temperature=.6, timeout_seconds=2, max_retries=0,
                    thinking=ThinkingConfig(effort=effort))
                async with OpenAIProvider(config) as provider:
                    await provider.complete("", [{"role": "user", "content": "Hello"}])
                payload = payloads[-1]
                self.assertNotIn("thinking", payload)
                self.assertEqual(payload.get("reasoning_effort"), expected)

    async def test_overrides_are_isolated_across_concurrent_requests_and_child_tasks(self):
        runner = self.runner({"episode_anneal": "low", "webhook": "max"})
        ready = asyncio.Event()
        arrived = 0
        observed = []

        async def complete(*_):
            nonlocal arrived
            initial = requested_thinking_effort("default")
            arrived += 1
            if arrived == 3:
                ready.set()
            await ready.wait()

            async def child():
                return requested_thinking_effort("default")

            observed.append((initial, await asyncio.create_task(child())))
            return ProviderResponse([], [])

        with model_request(thinking_effort="outer"):
            await asyncio.gather(*(self.run_round(runner, stage, complete) for stage in ("episode_anneal", "webhook", "owner")))
            self.assertEqual(requested_thinking_effort(), "outer")
        self.assertCountEqual(observed, [("low", "low"), ("max", "max"), ("default", "default")])
        self.assertEqual(requested_thinking_effort("default"), "default")

    async def test_failed_or_cancelled_request_resets_override(self):
        runner = self.runner({"episode_anneal": "low"})
        for error in (RuntimeError, asyncio.CancelledError):
            async def complete(*_):
                self.assertEqual(requested_thinking_effort(), "low")
                raise error()

            with self.assertRaises(error):
                await self.run_round(runner, "episode_anneal", complete)
            self.assertEqual(requested_thinking_effort("high"), "high")

    async def test_prompt_cache_key_routes_by_role_and_skips_gemini(self):
        for planner_stage in ("owner", "heartbeat", "webhook", "subagent_report", "goal"):
            self.assertEqual(prompt_cache_key_for_stage(planner_stage), "momoi:planner")
        self.assertEqual(prompt_cache_key_for_stage("subagent"), "momoi:worker")
        self.assertEqual(prompt_cache_key_for_stage("replyer"), "momoi:replyer")
        self.assertEqual(prompt_cache_key_for_stage("phone_replyer"), "momoi:phone_replyer")
        self.assertEqual(prompt_cache_key_for_stage("reflection"), "momoi:reflection")
        self.assertIsNone(prompt_cache_key_for_stage(None))

        payloads = []

        async def handler(request):
            payloads.append((request.path, await request.json()))
            if request.path.endswith("/responses"):
                return web.json_response({"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "OK"}]}]})
            return web.json_response({"choices": [{"message": {"content": "OK"}}]})

        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        app.router.add_post("/v1/responses", handler)
        app.router.add_post("/v1beta/openai/chat/completions", handler)
        async with TestServer(app) as server:
            runner = self.runner({})
            openai_cfg = LLMConfig(
                base_url=str(server.make_url("/v1")), api_key="test", model="gpt-5",
                max_tokens=100, temperature=0.6, timeout_seconds=2, max_retries=0,
            )
            async with OpenAIProvider(openai_cfg) as provider:
                async def complete(system, messages, tools, required, selected):
                    return await provider.complete(system, messages, tools, require_tool=required, required_tool=selected)

                await self.run_round(runner, "owner", complete)
                self.assertEqual(payloads[-1][1].get("prompt_cache_key"), "momoi:planner")
                await self.run_round(runner, "heartbeat", complete)
                self.assertEqual(payloads[-1][1].get("prompt_cache_key"), "momoi:planner")
                await self.run_round(runner, "subagent", complete)
                self.assertEqual(payloads[-1][1].get("prompt_cache_key"), "momoi:worker")
                await provider.complete("", [{"role": "user", "content": "Unscoped"}])
                self.assertNotIn("prompt_cache_key", payloads[-1][1])

            async with OpenAIResponsesProvider(openai_cfg) as provider:
                with model_request(prompt_cache_key=prompt_cache_key_for_stage("replyer")):
                    self.assertEqual(requested_prompt_cache_key(), "momoi:replyer")
                    await provider.complete("sys", [{"role": "user", "content": "Hi"}])
                self.assertEqual(payloads[-1][1].get("prompt_cache_key"), "momoi:replyer")
                self.assertIsNone(requested_prompt_cache_key())
                await provider.complete("sys", [{"role": "user", "content": "Unscoped"}])
                self.assertNotIn("prompt_cache_key", payloads[-1][1])

            gemini_cfg = LLMConfig(
                base_url=str(server.make_url("/v1beta/openai")), api_key="test", model="gemini-2.5-flash",
                max_tokens=100, temperature=0.6, timeout_seconds=2, max_retries=0,
            )
            async with OpenAIProvider(gemini_cfg) as provider:
                with model_request(prompt_cache_key="momoi:planner"):
                    await provider.complete("", [{"role": "user", "content": "Hi"}])
                self.assertNotIn("prompt_cache_key", payloads[-1][1])
