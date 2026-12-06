import json
import unittest
import math
from types import SimpleNamespace
from unittest.mock import patch

from momoi.memory.text import (
    IMAGE_BLOCK_TOKEN_ESTIMATE,
    MemoryTextFitter,
    NON_ASCII_TOKENS_PER_CHAR,
    estimate_tokens,
    strip_embedded_image_data,
    truncate_tokens,
)
from momoi.runtime.agent.budget import (
    SectionBudgetAllocator,
    TextSizer,
    ToolResultFitter,
)
from momoi.runtime.agent.context_window import (
    _estimate_context_tokens,
    _without_embedded_image_data,
)
from momoi.runtime.turn_support import truncate_tool_result_json


class BudgetTests(unittest.TestCase):
    def test_text_sizer_preserves_character_weights(self):
        samples = ("", "a" * 10000, "中文" * 1000, "a你\x00\x7f\x80🙂é\ud800\udfff")
        for text in samples:
            with self.subTest(text_length=len(text)):
                ascii_chars = sum(ord(char) < 128 for char in text)
                non_ascii_chars = len(text) - ascii_chars
                expected = max(
                    1,
                    (non_ascii_chars * 36 + ascii_chars * 5 + 19) // 20,
                )
                self.assertEqual(estimate_tokens(text), expected)
        self.assertGreaterEqual(NON_ASCII_TOKENS_PER_CHAR, 1.7)
        self.assertEqual(estimate_tokens("中文" * 1000), 3600)

    def test_disabled_token_budget_skips_estimation_but_enforces_time(self):
        from momoi.runtime.agent.context_window import ContextWindow
        from momoi.runtime.turn_support import TurnBudgetExceeded
        config = SimpleNamespace(turn_max_seconds=0, turn_max_total_tokens=0)
        store = SimpleNamespace(turn_usage=lambda _: {"started_at": 0, "input": 0, "output": 0})
        window = ContextWindow(config, store, None)
        with patch("momoi.runtime.agent.context_window._estimate_context_tokens",
                   side_effect=AssertionError("disabled token budget must not estimate")):
            window.check_budget("turn", [], [], [])
            config.turn_max_seconds = 1
            with self.assertRaises(TurnBudgetExceeded):
                window.check_budget("turn", [], [], [])
        config.turn_max_seconds = 0
        config.turn_max_total_tokens = 1
        with self.assertRaises(TurnBudgetExceeded):
            window.check_budget("turn", [], [], [])

    def test_memory_text_boundaries(self):
        sizer = TextSizer()
        fitter = MemoryTextFitter(sizer)
        self.assertEqual(estimate_tokens(""), 1)
        self.assertEqual(estimate_tokens("abcd你"), 3)
        self.assertEqual(sizer.estimate("abcd你"), estimate_tokens("abcd你"))
        self.assertEqual(truncate_tokens("abc", 0), "")
        self.assertEqual(truncate_tokens("abc", 1), "abc")
        self.assertEqual(truncate_tokens("abcd", 1), "abcd")
        self.assertEqual(truncate_tokens("abcde", 1), "abcd")
        self.assertEqual(truncate_tokens("你好", 4), "你好")
        self.assertEqual(truncate_tokens("你好", 2), "你")
        self.assertEqual(fitter.truncate("abcde", 1), truncate_tokens("abcde", 1))
        excerpt = fitter.excerpt("前文 关键字 后文" * 20, {"关键字"}, 16)
        self.assertIn("关键字", excerpt)
        self.assertLessEqual(estimate_tokens(excerpt), 16)

    def test_image_block_token_estimation_strips_base64_and_counts_images(self):
        base64_payload = "A" * 80000
        messages_without_images = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
        messages_with_images = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "hello"},
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": base64_payload,
                        },
                    },
                    {
                        "type": "image",
                        "source": {"type": "url", "url": "https://example.com/a.png"},
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{base64_payload}"},
                    },
                ],
            }
        ]
        # Tool schemas may contain a property literally named "type" whose value is a dict.
        tools = [
            {
                "name": "reply",
                "input_schema": {
                    "type": "object",
                    "properties": {"type": {"type": "string"}},
                },
            }
        ]
        sanitized, image_count = strip_embedded_image_data(messages_with_images)
        self.assertEqual(image_count, 3)
        self.assertEqual(sanitized[0]["content"][1]["source"]["data"], "")
        self.assertEqual(
            sanitized[0]["content"][3]["image_url"]["url"],
            "data:image/jpeg;base64,",
        )
        self.assertEqual(_without_embedded_image_data(messages_with_images), sanitized)

        base_tokens = _estimate_context_tokens([], messages_without_images, tools)
        image_tokens = _estimate_context_tokens([], messages_with_images, tools)
        self.assertGreaterEqual(
            image_tokens - base_tokens,
            3 * IMAGE_BLOCK_TOKEN_ESTIMATE,
        )
        # Base64 payload bytes must not inflate the token estimate.
        self.assertLess(image_tokens - base_tokens, 3 * IMAGE_BLOCK_TOKEN_ESTIMATE + 200)

    def test_tool_result_truncation_preserves_envelope(self):
        value = json.dumps(
            {
                "ok": False,
                "error": "upstream_error",
                "message": "specific reason",
                "provenance": {"source": "mcp"},
                "result": {"content": "x" * 5000},
            }
        )
        rendered = truncate_tool_result_json(value, 1000)
        parsed = json.loads(rendered)
        self.assertEqual(
            {key: parsed[key] for key in ("ok", "error", "message", "provenance")},
            {
                "ok": False,
                "error": "upstream_error",
                "message": "specific reason",
                "provenance": {"source": "mcp"},
            },
        )
        self.assertTrue(parsed["truncated"])
        self.assertGreater(parsed["original_chars"], 5000)
        self.assertEqual(ToolResultFitter().fit(value, 1000), rendered)

    def test_tool_result_truncation_preserves_file_continuation_metadata(self):
        value = json.dumps(
            {
                "ok": True,
                "provenance": {"source": "builtin", "tool": "read_file"},
                "path": "/workspace/article.txt",
                "total_lines": 100,
                "sha256": "abc",
                "content_offset": 500,
                "next_content_offset": 5000,
                "content": "原文" * 5000,
            },
            ensure_ascii=False,
        )
        parsed = json.loads(truncate_tool_result_json(value, 1000))
        for key in (
            "path",
            "total_lines",
            "sha256",
            "content_offset",
        ):
            self.assertEqual(parsed[key], json.loads(value)[key])
        self.assertEqual(
            parsed["next_content_offset"],
            parsed["content_offset"] + len(parsed["content"]),
        )
        self.assertLess(parsed["next_content_offset"], 5000)
        self.assertLessEqual(
            len(json.dumps(parsed, ensure_ascii=False)),
            1000,
        )

    def test_section_allocator_keeps_round_robin_order(self):
        rows = [
            ("u1", [{"id": "a", "text": "aa"}, {"id": "c", "text": "cc"}]),
            ("u2", [{"id": "b", "text": "bb"}, {"id": "d", "text": "dd"}]),
        ]
        selected = SectionBudgetAllocator().select(
            rows,
            lambda row: row["id"],
            lambda row: str(row["text"]),
            dict,
            lambda _target, _source: None,
            4,
            4,
        )
        self.assertEqual([item["id"] for item in selected], ["a", "b", "c", "d"])
        self.assertEqual(
            [item["unit_ids"] for item in selected],
            [["u1"], ["u2"], ["u1"], ["u2"]],
        )


if __name__ == "__main__":
    unittest.main()
