import json
import re
import tempfile
import time
import unittest
from datetime import datetime
from importlib.resources import files as package_files
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from yarl import URL

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

from momoi.dashboard.app import create_dashboard_app
from momoi.dashboard.auth import (
    JWT_TTL_SECONDS,
    issue_dashboard_jwt,
    verify_dashboard_jwt,
)
from momoi.dashboard.settings import DashboardSettings, PromptFile
from momoi.storage import Store
from momoi.storage.memory.current_state import SlotInput


def _dashboard_frontend_built() -> bool:
    return (
        package_files("momoi.dashboard").joinpath("static", "index.html").is_file()
    )


class DashboardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.store = Store(self.root / "momoi.sqlite3", self.root)
        self.secret = "dashboard-secret"
        self.access_token = issue_dashboard_jwt(self.secret)
        now = time.time()

        self.store.create_episode("一次测试聊天", episode_id="episode-one")
        with self.store._db:
            self.store._db.execute(
                """INSERT INTO turns
                   (id, kind, source_ids_json, state, started_at, updated_at)
                   VALUES ('turn-one', 'owner', '[]', 'completed', ?, ?)""",
                (now, now),
            )
            self.store._db.execute(
                """INSERT INTO messages
                   (turn_id, role, content, created_at, source_event_ids_json)
                   VALUES ('turn-one', 'user', '你好，Momoi', ?, '[]')""",
                (now,),
            )
            self.store._db.execute(
                """INSERT INTO messages
                   (turn_id, role, content, created_at, source_event_ids_json,
                    delivery_state)
                   VALUES ('turn-one', 'assistant', '早上好。', ?, '[]',
                           'delivered')""",
                (now,),
            )
            self.store._db.execute(
                """INSERT INTO reflections
                   (id, local_date, state, scheduled_at, summary, memories_json,
                    created_at, completed_at)
                   VALUES ('reflection:2026-08-13', '2026-08-13', 'completed',
                           ?, '今天完成了测试。', ?, ?, ?)""",
                (
                    now,
                    json.dumps(
                        [
                            {
                                "kind": "practice",
                                "key": "testing",
                                "content": "保持验证。",
                            }
                        ],
                        ensure_ascii=False,
                    ),
                    now,
                    now,
                ),
            )
            self.store._db.execute(
                """INSERT INTO goals
                   (id, title, success_criteria, source_event_id, status,
                    plan_json, next_action, waiting_for, blocked_reason, latest_result,
                    schedule_json, next_review_at, created_at, updated_at)
                   VALUES ('goal-one', '整理桌面', '桌面干净', 'event',
                           'active', '[]', '收拾文件', '', '', '', '', ?, ?, ?)""",
                (now + 3600, now, now),
            )
        self.store.link_turn_to_episode("episode-one", "turn-one")
        self.store.save_context_plan(
            "turn-one",
            1,
            ["event-one"],
            {
                "version": 7,
                "intent_units": [
                    {
                        "id": "u1",
                        "intent": "延续测试聊天",
                        "recall_mode": "search",
                        "recall_queries": [
                            {
                                "semantic": "此前测试聊天的约定",
                                "keywords": ["测试聊天"],
                            }
                        ],
                        "recall_from_turn_id": "",
                    }
                ],
                "episode_links": [],
                "uncertainty": [],
            },
        )
        self.store.save_context_retrieval(
            "turn-one",
            1,
            {
                "version": 6,
                "episodes": [
                    {
                        "episode_id": "episode-one",
                        "relation": "recalled",
                    }
                ],
                "recall_memories": [
                    {
                        "kind": "shared",
                        "key": "game.ba",
                        "content": "一起补剧情。",
                        "unit_ids": ["u1"],
                    }
                ],
                "reflection_memories": [],
                "query_recall": (
                    "semantic_queries=此前测试聊天的约定\n"
                    "sparse_keywords=测试聊天\n"
                    "hits=此前测试聊天的约定"
                ),
                "topic_selection": {"candidates": [{
                    "episode_id": "episode-one", "cues": ["本次实际读取的线索"],
                }]},
                "semantic_recall": {
                    "fallback_reason": "",
                    "query_batch_size": 1,
                },
            },
            state="recalled",
        )
        with self.store._db:
            self.store._db.executemany(
                """INSERT INTO memories
                   (kind, key, content, activation, authority, source_event_id,
                    evidence_quote, importance, created_at, updated_at)
                   VALUES (?, ?, ?, ?, 'owner', 'event-one', ?, 0.8, ?, ?)""",
                [
                    (
                        "preference",
                        "food.no_cilantro",
                        "主人不吃香菜。",
                        "always",
                        "我不吃香菜",
                        now - 86400,
                        now - 3600,
                    ),
                    (
                        "routine",
                        "location.today",
                        "今天在公司，晚上才回家。",
                        "recent",
                        "我今天在公司",
                        now - 7200,
                        now - 1800,
                    ),
                    (
                        "shared",
                        "game.ba",
                        "一起在补《碧蓝档案》剧情。",
                        "recall",
                        "先把 BA 主线补一下",
                        now - 172800,
                        now - 86400,
                    ),
                ],
            )

        image = self.root / "reaction.gif"
        image.write_bytes(b"GIF89a")
        self.store.add_emotion("hello", image, "打招呼")

        prompt_root = self.root / "prompts"
        prompt_root.mkdir()
        self.soul_prompt = prompt_root / "SOUL.md"
        self.heartbeat_prompt = prompt_root / "HEARTBEAT.md"
        self.soul_prompt.write_text("原来的人格", encoding="utf-8")
        self.heartbeat_prompt.write_text("原来的心跳指引", encoding="utf-8")
        self.settings = DashboardSettings(
            (
                PromptFile("soul", self.soul_prompt, True),
                PromptFile("heartbeat", self.heartbeat_prompt, False),
                PromptFile("planner", prompt_root / "PLANNER.md", True),
                PromptFile("replyer", prompt_root / "REPLYER.md", True),
                PromptFile("image_recognition", prompt_root / "IMAGE_RECOGNITION.md", True),
            ),
        )

        self.client = TestClient(
            TestServer(
                create_dashboard_app(
                    self.store,
                    token=self.secret,
                    settings=self.settings,
                )
            )
        )
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.store.close()
        self.temporary.cleanup()

    def _auth(self, token: str | None = None) -> dict[str, str]:
        return {"Authorization": f"Bearer {token or self.access_token}"}

    @unittest.skipUnless(_dashboard_frontend_built(), "dashboard frontend is not built")
    async def test_episode_trigger_editor(self):
        path = "/api/conversations/episode/episode-one/triggers"
        self.assertEqual((await self.client.patch(path, json={"triggers": []})).status, 401)
        response = await self.client.patch(path, headers=self._auth(), json={"triggers": ["时之笛", "時之笛"]})
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["triggers"], ["时之笛", "時之笛"])
        saved = self.store.episode("episode-one")
        self.assertEqual(saved["triggers_manual"], 1)
        self.assertEqual(saved["topics"], [])
        for invalid in (None, "word", [""], ["a", "A"], ["a", "b", "c"], ["x"] * 9):
            response = await self.client.patch(path, headers=self._auth(), json={"triggers": invalid})
            self.assertEqual(response.status, 400)
        response = await self.client.patch(path.replace("episode-one", "missing"), headers=self._auth(), json={"triggers": []})
        self.assertEqual(response.status, 404)

    async def test_dashboard_serves_static_ui_with_security_headers(self) -> None:
        response = await self.client.get("/")
        self.assertEqual(response.status, 200)
        page = await response.text()
        self.assertIn("Momoi Dashboard", page)
        self.assertIn(
            "frame-ancestors 'none'", response.headers["Content-Security-Policy"]
        )

        script_path = re.search(r'src="(/assets/[^"]+\.js)"', page)
        self.assertIsNotNone(script_path)
        script = await self.client.get(script_path.group(1))
        self.assertEqual(script.status, 200)
        self.assertIn("javascript", script.content_type)

        icon = await self.client.get("/favicon.svg")
        self.assertEqual(icon.status, 200)
        self.assertEqual(icon.content_type, "image/svg+xml")
        self.assertIn(b"ff658d", await icon.read())
        shortcut = await self.client.get("/favicon.ico")
        self.assertEqual(shortcut.status, 200)
        self.assertEqual(shortcut.content_type, "image/svg+xml")
        manifest = await self.client.get("/manifest.webmanifest")
        self.assertEqual(manifest.status, 200)
        self.assertEqual(manifest.content_type, "application/manifest+json")
        self.assertEqual((await manifest.json())["display"], "standalone")
        touch = await self.client.get("/apple-touch-icon-v2.png")
        self.assertEqual(touch.status, 200)
        self.assertEqual(touch.content_type, "image/png")
        unknown = await self.client.get("/not-a-static-file")
        self.assertEqual(unknown.status, 404)

    async def test_static_assets_require_exact_contained_paths(self) -> None:
        static = self.root / "static-fixture"
        assets = static / "assets"
        (assets / "nested").mkdir(parents=True)
        (assets / "nested" / "App-main.js").write_bytes(b"public asset")
        (static / "secret.txt").write_bytes(b"private")
        with patch("momoi.dashboard.app.ASSET_ROOT", static):
            response = await self.client.get("/assets/nested/App-main.js")
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.read(), b"public asset")
            for path in (
                "nested/app-main.js", "NESTED/App-main.js", "nested/APP-MA~1.JS",
                "nested/App-main.js.", "nested/App-main.js%20", "nested/App-main.js:stream",
                "C:%5CWindows%5Cwin.ini", "C:/Windows/win.ini", "%5C%5Cserver%5Cshare",
                "..%5Csecret.txt", "../secret.txt", "%2e%2e/secret.txt", "%252e%252e/secret.txt",
                "nested//App-main.js", "nested/./App-main.js", "nested%5CApp-main.js",
                "nested/App-main.js/child", "%00", "CON", "NUL", "missing.js",
            ):
                with self.subTest(path=path):
                    url = URL(str(self.client.make_url("/assets/")) + path, encoded=True)
                    response = await self.client.session.get(url)
                    self.assertEqual(response.status, 404)
            try:
                (assets / "escape.txt").symlink_to(static / "secret.txt")
                (assets / "escape-dir").symlink_to(static, target_is_directory=True)
            except OSError:
                return  # Windows without symlink privileges still runs the path cases above.
            for path in ("escape.txt", "escape-dir/secret.txt"):
                response = await self.client.get("/assets/" + path)
                self.assertEqual(response.status, 404)

    async def test_dashboard_current_state_excludes_expired_slots_without_mutating(self) -> None:
        now = time.time()
        self.store.current_state._clock = lambda: now
        change = self.store.current_state.apply(
            add=[SlotInput("owner", "activity", "working", 3600),
                 SlotInput("owner", "location", "home", 1)],
            source_turn_id="turn-one", operation_id="dashboard-state", expected_revision=0,
        )
        self.store.current_state._clock = lambda: now + 2
        response = await self.client.get("/api/current-state", headers=self._auth())
        self.assertEqual(response.status, 200)
        state = await response.json()
        self.assertEqual(state["revision"], change.revision)
        self.assertEqual(len(state["slots"]), 1)
        self.assertEqual(state["slots"][0]["value"], "working")
        self.assertEqual(state["slots"][0]["expires_at"], now + 3600)
        overview = await (await self.client.get("/api/overview", headers=self._auth())).json()
        self.assertEqual(overview["current_state"], state)
        self.assertEqual(len(self.store.current_state.history()), 1)
        unauthorized = await self.client.get("/api/current-state")
        self.assertEqual(unauthorized.status, 401)

    async def test_dashboard_exposes_read_only_records(self) -> None:
        auth = self._auth()
        overview = await (await self.client.get("/api/overview", headers=auth)).json()
        self.assertEqual(overview["counts"]["conversations"], 1)
        self.assertEqual(overview["counts"]["messages"], 2)
        self.assertEqual(overview["counts"]["reflections"], 1)
        self.assertEqual(overview["counts"]["emotions"], 1)
        self.assertEqual(overview["counts"]["memories"], 3)
        self.assertEqual(overview["usage"]["today"]["requests"], 0)
        self.assertEqual(overview["balance"]["source"], "unavailable")
        self.assertEqual(overview["balance"]["total_balance"], "0")
        self.assertNotIn("mood", overview)
        session = await (await self.client.get("/api/session", headers=auth)).json()
        self.assertTrue(str(session["version"]).strip())
        self.assertEqual(session["timezone"], "UTC")
        self.assertEqual(
            overview["heartbeat"],
            {
                "next_at": None,
                "last_at": None,
                "running": False,
                "kind": None,
            },
        )

        conversations = await (
            await self.client.get("/api/conversations", headers=auth)
        ).json()
        self.assertEqual(conversations["items"][0]["title"], "一次测试聊天")
        conversation = await (
            await self.client.get(
                "/api/conversations/episode/episode-one", headers=auth
            )
        ).json()
        self.assertEqual(conversation["record_type"], "episode")
        self.assertEqual(
            [message["content"] for message in conversation["messages"]],
            ["你好，Momoi", "早上好。"],
        )

        memories = await (await self.client.get("/api/memories", headers=auth)).json()
        self.assertEqual(
            [item["activation"] for item in memories["items"]],
            ["always", "recent", "recall"],
        )
        self.assertEqual(memories["items"][0]["content"], "主人不吃香菜。")
        self.assertEqual(memories["items"][0]["access"]["total"], 0)
        access = await (await self.client.get("/api/memory-access", headers=auth)).json()
        self.assertEqual(access["unused_memories"], 3)
        self.assertEqual(access["tool_calls"]["memory_search"]["total"], 0)
        self.assertEqual(memories["items"][1]["evidence"], "我今天在公司")

        reflections = await (
            await self.client.get("/api/reflections", headers=auth)
        ).json()
        self.assertEqual(reflections["items"][0]["summary"], "今天完成了测试。")
        self.assertEqual(reflections["items"][0]["memories"][0]["key"], "testing")
        self.assertNotIn("next_cursor", reflections)

        emotions = await (await self.client.get("/api/emotions", headers=auth)).json()
        self.assertNotIn("path", emotions["items"][0])
        asset = await self.client.get(emotions["items"][0]["asset_url"])
        self.assertEqual(asset.status, 200)
        self.assertEqual(await asset.read(), b"GIF89a")

    async def test_dashboard_reads_and_updates_workspace_prompts(self) -> None:
        auth = self._auth()
        response = await self.client.get("/api/settings/prompts", headers=auth)
        self.assertEqual(response.status, 200)
        items = {item["id"]: item for item in (await response.json())["items"]}
        self.assertEqual(items["soul"]["content"], "原来的人格")
        self.assertEqual(items["soul"]["filename"], "SOUL.md")
        self.assertNotIn("required", items["soul"])
        for prompt_id in ("planner", "replyer", "image_recognition"):
            self.assertEqual(items[prompt_id]["filename"], prompt_id.upper() + ".md")
            self.assertTrue(items[prompt_id]["content"].strip())
            saved = await self.client.put(
                "/api/settings/prompts/" + prompt_id, headers=auth,
                json={"content": "测试提示词"},
            )
            self.assertEqual(saved.status, 200)
            self.assertEqual((self.soul_prompt.parent / (prompt_id.upper() + ".md")).read_text(), "测试提示词")

        updated = await self.client.put(
            "/api/settings/prompts/soul",
            headers=auth,
            json={"content": "新的人格\n会在下一轮生效。"},
        )
        self.assertEqual(updated.status, 200)
        self.assertEqual(
            self.soul_prompt.read_text(encoding="utf-8"),
            "新的人格\n会在下一轮生效。",
        )

        cleared = await self.client.put(
            "/api/settings/prompts/heartbeat",
            headers=auth,
            json={"content": ""},
        )
        self.assertEqual(cleared.status, 200)
        self.assertEqual(self.heartbeat_prompt.read_text(encoding="utf-8"), "")

        empty_soul = await self.client.put(
            "/api/settings/prompts/soul",
            headers=auth,
            json={"content": "  \n"},
        )
        self.assertEqual(empty_soul.status, 400)
        self.assertEqual(
            self.soul_prompt.read_text(encoding="utf-8"),
            "新的人格\n会在下一轮生效。",
        )
        missing = await self.client.put(
            "/api/settings/prompts/unknown",
            headers=auth,
            json={"content": "test"},
        )
        self.assertEqual(missing.status, 404)


    async def test_chat_log_includes_ignored_and_deferred_turns(self) -> None:
        now = time.time()
        with self.store._db:
            for index, (turn_id, action, owner_text) in enumerate(
                (
                    ("ignored-turn", "ignored", "微博最近有什么新消息"),
                    ("deferred-turn", "deferred", "让爱丽丝开始清扫"),
                ),
                1,
            ):
                updated_at = now + index
                self.store._db.execute(
                    """INSERT INTO turns
                       (id, kind, source_ids_json, state, started_at, updated_at)
                       VALUES (?, 'owner', '[]', 'completed', ?, ?)""",
                    (turn_id, updated_at, updated_at),
                )
                self.store._db.execute(
                    """INSERT INTO messages
                       (turn_id, role, content, created_at, source_event_ids_json)
                       VALUES (?, 'user', ?, ?, '[]')""",
                    (turn_id, owner_text, updated_at),
                )
                self.store._db.execute(
                    """INSERT INTO messages
                       (turn_id, role, content, created_at,
                        source_event_ids_json, delivery_state)
                       VALUES (?, 'assistant', '完成', ?, '[]', 'delivered')""",
                    (turn_id, updated_at),
                )
                self.store._db.execute(
                    """INSERT INTO episode_consolidation_decisions
                       (turn_id, action, reason, processed_at)
                       VALUES (?, ?, '测试归类', ?)""",
                    (turn_id, action, updated_at),
                )

        response = await self.client.get("/api/conversations", headers=self._auth())
        items = (await response.json())["items"]
        by_id = {item["id"]: item for item in items}
        self.assertEqual(by_id["ignored-turn"]["status"], "ignored")
        self.assertEqual(by_id["deferred-turn"]["status"], "deferred")
        self.assertEqual(by_id["ignored-turn"]["record_type"], "turn")

        detail = await (
            await self.client.get(
                "/api/conversations/turn/ignored-turn",
                headers=self._auth(),
            )
        ).json()
        self.assertEqual(detail["id"], "ignored-turn")
        self.assertEqual(detail["record_type"], "turn")
        self.assertEqual(detail["title"], "微博最近有什么新消息")
        self.assertEqual(
            [message["content"] for message in detail["messages"]],
            ["微博最近有什么新消息", "完成"],
        )

    async def test_usage_endpoint_counts_recorded_calls(self) -> None:
        self.store.record_llm_call(
            created_at=time.time(),
            turn_id="turn-one",
            stage="owner",
            model="deepseek-v4-flash",
            metrics={
                "input": 120,
                "uncached": 20,
                "cache_read": 100,
                "cache_write": 0,
                "output": 15,
                "cache_reported": True,
            },
        )
        usage = await (
            await self.client.get("/api/usage?days=7", headers=self._auth())
        ).json()
        self.assertEqual(usage["source"], "local")
        self.assertFalse(usage["cost_available"])
        self.assertEqual(usage["today"]["requests"], 1)
        self.assertEqual(usage["today"]["cache_read_tokens"], 100)
        self.assertIsNone(usage["today"]["estimated_cost"])
        self.assertEqual(len(usage["daily"]), 7)

    async def test_hourly_usage_endpoint_returns_24_hours_and_validates_date(self) -> None:
        now = time.time()
        local = datetime.fromtimestamp(now, self.store.timezone)
        self.store.record_llm_call(
            created_at=now, turn_id="hourly", stage="owner", model="test",
            metrics={"input": 100, "uncached": 20, "cache_read": 80,
                     "output": 5, "cache_reported": True},
        )
        response = await self.client.get(
            f"/api/usage?date={local.date().isoformat()}", headers=self._auth()
        )
        self.assertEqual(response.status, 200)
        usage = await response.json()
        self.assertEqual([row["hour"] for row in usage["hourly"]], list(range(24)))
        self.assertEqual(usage["totals"]["requests"], 1)
        self.assertEqual(usage["hourly"][local.hour]["cache_hit_rate"], 80.0)
        self.assertIsNone(usage["totals"]["estimated_cost"])
        for day in ("", "2026-02-30", "20260905", "9999-12-31", "bad-date"):
            with self.subTest(day=day):
                response = await self.client.get(
                    f"/api/usage?date={day}", headers=self._auth()
                )
                self.assertEqual(response.status, 400)

    async def test_reflections_paginate_older_pages(self) -> None:
        now = time.time()
        with self.store._db:
            for day in range(1, 21):
                local = f"2026-07-{day:02d}"
                self.store._db.execute(
                    """INSERT INTO reflections
                       (id, local_date, state, scheduled_at, summary, memories_json,
                        created_at, completed_at)
                       VALUES (?, ?, 'completed', ?, ?, '[]', ?, ?)""",
                    (
                        f"reflection:{local}",
                        local,
                        now,
                        f"复盘 {local}",
                        now,
                        now,
                    ),
                )
        first = await (
            await self.client.get("/api/reflections?limit=14", headers=self._auth())
        ).json()
        self.assertEqual(len(first["items"]), 14)
        self.assertEqual(first["items"][0]["local_date"], "2026-08-13")
        self.assertEqual(first["next_cursor"], first["items"][-1]["local_date"])
        second = await (
            await self.client.get(
                f"/api/reflections?limit=14&cursor={first['next_cursor']}",
                headers=self._auth(),
            )
        ).json()
        self.assertTrue(second["items"])
        self.assertLess(second["items"][0]["local_date"], first["next_cursor"])
        self.assertNotIn(
            first["items"][-1]["id"],
            [item["id"] for item in second["items"]],
        )
        bad = await self.client.get(
            "/api/reflections?cursor=nope", headers=self._auth()
        )
        self.assertEqual(bad.status, 400)

    async def test_overview_exposes_heartbeat_schedule(self) -> None:
        now = time.time()
        with self.store._db:
            self.store._db.execute(
                """UPDATE self_state SET next_heartbeat_at=?, last_heartbeat_at=? WHERE id=1""",
                (now + 1800, now - 600),
            )
        heartbeat = (
            await (await self.client.get("/api/overview", headers=self._auth())).json()
        )["heartbeat"]
        self.assertAlmostEqual(heartbeat["next_at"], now + 1800, places=3)
        self.assertAlmostEqual(heartbeat["last_at"], now - 600, places=3)
        self.assertFalse(heartbeat["running"])
        self.assertIsNone(heartbeat["kind"])
        self.assertNotIn("reply_check_at", heartbeat)

        with self.store._db:
            self.store._db.execute(
                """UPDATE self_state SET heartbeat_claimed_at=?,
                   heartbeat_claim_kind='ordinary' WHERE id=1""",
                (now,),
            )
        heartbeat = (
            await (await self.client.get("/api/overview", headers=self._auth())).json()
        )["heartbeat"]
        self.assertTrue(heartbeat["running"])
        self.assertEqual(heartbeat["kind"], "ordinary")

    async def test_followup_detail_reads_parent_and_child_calls(self):
        self.store.begin_turn("timeline-owner", "owner", [])
        self.store.begin_turn("timeline-follow", "reply_followup", [],
                              parent_turn_id="timeline-owner")
        for index, (turn, stage) in enumerate([
            ("timeline-owner", "owner"), ("timeline-follow", "reply_followup")
        ]):
            self.store.record_thinking_call(
                turn_id=turn, call_id=turn, stage=stage,
                created_at=time.time() + index, reasoning=turn,
            )
        for turn in ("timeline-owner", "timeline-follow"):
            response = await self.client.get("/api/thinking/" + turn, headers=self._auth())
            self.assertEqual(response.status, 200)
            detail = await response.json()
            self.assertEqual(detail["count"], 2)
            self.assertEqual([call["turn_id"] for call in detail["items"]],
                             ["timeline-owner", "timeline-follow"])

    async def test_chat_flow_links_dispatch_generation_and_delivery(self):
        from momoi.models import IncomingMessage
        now = time.time()
        event = IncomingMessage("flow-event", "flow-event", "测试输入", now, now, channel="onebot")
        self.store.add_event(event)
        self.store.begin_turn("flow-owner", "owner", [event.event_id])
        self.store.record_thinking_call(created_at=now, turn_id="flow-owner", call_id="planner-call", stage="owner",
            reasoning="先决定回应方向", trace={"tool_calls": [{"id": "reply-tool", "name": "reply", "arguments": {"intent": "直接回应"}}]})
        self.store.record_thinking_call(created_at=now+1, turn_id="flow-owner", call_id="replyer-call", stage="replyer",
            assistant_text="测试发言", trace={"parent_call_id": "planner-call", "tool_call_id": "reply-tool"})
        self.store.append_turn_journal("flow-owner", "assistant_exchange", {
            "call_id": "planner-call", "content": [], "results": [{"type": "tool_result", "tool_use_id": "reply-tool", "content": '{"ok":true,"bubbles":["测试发言"]}'}]})
        self.store.queue_progress("flow-owner", "reply-tool", ["测试发言"], "onebot")
        detail = await (await self.client.get("/api/thinking/flow-owner", headers=self._auth())).json()
        self.assertEqual(detail["items"][0]["actions"][0]["arguments"]["intent"], "直接回应")
        self.assertEqual(detail["items"][0]["actions"][0]["result"]["bubbles"], ["测试发言"])
        self.assertEqual(detail["items"][1]["trace"]["parent_call_id"], "planner-call")
        self.assertEqual(detail["flow"]["inputs"][0]["content"], "测试输入")
        update = IncomingMessage("flow-update", "flow-update", "等等改一下", now+2, now+2, channel="onebot")
        self.store.add_event(update)
        self.store.append_turn_journal("flow-owner", "owner_interjection",
                                       {"event_ids": [update.event_id], "before_round": 2}, trust="runtime")
        detail = await (await self.client.get("/api/thinking/flow-owner", headers=self._auth())).json()
        self.assertEqual(detail["flow"]["interjections"][0]["content"], "等等改一下")
        self.assertIsNone(detail["flow"]["interjections"][0]["before_call_id"])
        self.store.record_thinking_call(created_at=now+3, turn_id="flow-owner", call_id="planner-next",
                                       stage="owner", round=2, model="test", tools=[], reasoning="接住插话")
        detail = await (await self.client.get("/api/thinking/flow-owner", headers=self._auth())).json()
        self.assertEqual(detail["flow"]["interjections"][0]["before_call_id"], "planner-next")
        self.assertTrue(detail["flow"]["running"])
        self.assertEqual(detail["flow"]["deliveries"][0]["state"], "pending")
        self.assertEqual(detail["flow"]["deliveries"][0]["tool_call_id"], "reply-tool")
        self.store.queue_progress("flow-owner", "reply-next", ["插话后的发言"], "onebot")
        detail = await (await self.client.get("/api/thinking/flow-owner", headers=self._auth())).json()
        self.assertEqual([(row["tool_call_id"], row["text"]) for row in detail["flow"]["deliveries"]],
                         [("reply-tool", "测试发言"), ("reply-next", "插话后的发言")])
        self.store.mark_sent(detail["flow"]["deliveries"][0]["id"])
        detail = await (await self.client.get("/api/thinking/flow-owner", headers=self._auth())).json()
        self.assertEqual(detail["flow"]["deliveries"][0]["state"], "sent")

    async def test_webhook_turn_flow_includes_event_content(self):
        self.store.record_webhook_event("run", "webhook-turn", "GitHub 推送了新提交")
        self.store.record_thinking_call(created_at=time.time(), turn_id="webhook-turn",
                                       call_id="webhook-call", stage="webhook", reasoning="看看提交")
        detail = await (await self.client.get("/api/thinking/webhook-turn", headers=self._auth())).json()
        self.assertEqual([(item["kind"], item["content"]) for item in detail["flow"]["inputs"]],
                         [("webhook", "GitHub 推送了新提交")])

    async def test_interjections_stay_at_first_injection_when_turn_rounds_restart(self):
        from momoi.models import IncomingMessage
        now = time.time()
        for index, text in enumerate(("开始聊天", "等等", "等等")):
            self.store.add_event(IncomingMessage(f"resume-{index}", f"resume-{index}",
                text, now + index, now + index, channel="onebot"))
        self.store.begin_turn("resumed-flow", "owner", ["resume-0", "resume-1", "resume-2"])
        for call_id, offset, round_number in (("initial", 0, 1), ("next", 3, 2), ("resumed", 5, 1)):
            self.store.record_thinking_call(turn_id="resumed-flow", call_id=call_id,
                created_at=now + offset, stage="owner", round=round_number, reasoning=call_id)
        for offset, ids, round_number in ((2, ["resume-1"], 2),
                (4, ["resume-1", "resume-2"], 1), (6, ["resume-1", "resume-2"], 1)):
            self.store.append_turn_journal("resumed-flow", "owner_interjection",
                {"event_ids": ids, "before_round": round_number}, created_at=now + offset)
        detail = await (await self.client.get("/api/thinking/resumed-flow", headers=self._auth())).json()
        self.assertEqual([item["id"] for item in detail["flow"]["inputs"]], ["resume-0"])
        self.assertEqual([(item["id"], item["before_call_id"]) for item in detail["flow"]["interjections"]],
            [("resume-1", "next"), ("resume-2", "resumed")])

    async def test_thinking_recall_includes_filters_and_supplemental_queries(self) -> None:
        self.store.record_thinking_call(
            turn_id="turn-one", call_id="recall-display", stage="owner", round=1,
            created_at=time.time(), reasoning="Checking recall evidence.",
        )
        record = self.store.context_plan("turn-one")
        plan = {
            "version": 7,
            "intent_units": [{
                "id": "u1", "intent": "", "recall_queries": [],
                "memory_filters": {"scope": "heartbeat", "kinds": ["practice"],
                                   "tags_any": ["rules"]},
            }],
            "supplemental_queries": [{
                "version": 7,
                "intent_units": [
                    {"id": "u1", "recall_queries": [{
                        "semantic": "heartbeat rules", "keywords": ["heartbeat"],
                    }]},
                    {"id": "u2", "recall_queries": [{
                        "semantic": "how rules are recorded", "keywords": ["heartbeat"],
                    }]},
                ],
            }, {
                "version": 7,
                "intent_units": [{"id": "u1", "recall_queries": [{
                    "semantic": "", "keywords": ["rules"],
                }]}],
            }],
        }
        self.store.save_context_plan("turn-one", 2, ["event-one"], plan)
        self.store.save_context_retrieval("turn-one", 2, record["retrieval"], state="recalled")
        response = await self.client.get("/api/thinking/turn-one", headers=self._auth())
        recall = (await response.json())["recall"]
        units = recall["units"]
        self.assertEqual(len(units), 4)
        self.assertEqual(len({unit["id"] for unit in units}), 4)
        self.assertTrue(all(unit["mode"] == "search" for unit in units))
        self.assertEqual(units[0]["filters"], plan["intent_units"][0]["memory_filters"])
        self.assertEqual(units[0]["queries"], [])
        self.assertEqual(units[1]["queries"][0]["semantic"], "heartbeat rules")
        self.assertEqual(units[2]["queries"][0]["semantic"], "how rules are recorded")
        self.assertEqual(units[3]["queries"][0], {"semantic": "", "keywords": ["rules"]})
        self.assertEqual(recall["episodes"][0]["id"], "episode-one")

    async def test_thinking_endpoint_lists_and_reads_calls(self) -> None:
        now = time.time()
        self.store.record_thinking_call(
            created_at=now,
            turn_id="turn-one",
            call_id="call-think",
            stage="owner",
            round=1,
            model="test",
            tools=["end_turn"],
            reasoning="决定先说明为什么没有提醒。",
            assistant_text="查到没有发送记录，我会说明漏发。",
        )
        listed = await (
            await self.client.get("/api/thinking", headers=self._auth())
        ).json()
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["items"][0]["turn_id"], "turn-one")
        self.assertEqual(listed["items"][0]["call_count"], 1)
        self.assertEqual(listed["items"][0]["stages"], ["owner"])
        self.assertEqual(listed["items"][0]["episode_id"], "episode-one")
        self.assertEqual(listed["items"][0]["episode_title"], "一次测试聊天")
        self.assertIn("没有提醒", listed["items"][0]["excerpt"])
        detail = await (
            await self.client.get("/api/thinking/turn-one", headers=self._auth())
        ).json()
        self.assertEqual(detail["items"][0]["reasoning"], "决定先说明为什么没有提醒。")
        self.assertEqual(detail["items"][0]["assistant_text"], "查到没有发送记录，我会说明漏发。")
        self.assertEqual(detail["recall"]["revision"], 1)
        self.assertEqual(detail["recall"]["episodes"][0]["cues"], ["本次实际读取的线索"])
        self.assertEqual(detail["recall"]["units"][0]["mode"], "search")
        self.assertEqual(
            detail["recall"]["units"][0]["queries"][0]["semantic"],
            "此前测试聊天的约定",
        )
        self.assertEqual(
            detail["recall"]["memories"][0]["key"],
            "game.ba",
        )
        self.assertEqual(
            detail["recall"]["episodes"][0]["title"],
            "一次测试聊天",
        )
        call = await (
            await self.client.get(
                "/api/thinking/calls/call-think", headers=self._auth()
            )
        ).json()
        self.assertEqual(call["item"]["turn_id"], "turn-one")
        bad = await self.client.get("/api/thinking?month=2026-13", headers=self._auth())
        self.assertEqual(bad.status, 400)

    async def test_dashboard_rejects_invalid_limits(self) -> None:
        response = await self.client.get(
            "/api/conversations?limit=nope", headers=self._auth()
        )
        self.assertEqual(response.status, 400)
        usage = await self.client.get("/api/usage?days=nope", headers=self._auth())
        self.assertEqual(usage.status, 400)

    async def test_conversations_are_sorted_by_displayed_update_time(self) -> None:
        self.store.create_episode("较旧的开放聊天", episode_id="older-open")
        self.store.create_episode("较新的已关闭聊天", episode_id="newer-closed")
        with self.store._db:
            self.store._db.execute(
                """UPDATE conversation_episodes
                   SET status='open', updated_at=200 WHERE id='older-open'"""
            )
            self.store._db.execute(
                """UPDATE conversation_episodes
                   SET status='closed', updated_at=300 WHERE id='newer-closed'"""
            )
            self.store._db.execute(
                """UPDATE conversation_episodes
                   SET updated_at=100 WHERE id='episode-one'"""
            )

        conversations = await (
            await self.client.get("/api/conversations", headers=self._auth())
        ).json()

        self.assertEqual(
            [item["id"] for item in conversations["items"]],
            ["newer-closed", "older-open", "episode-one"],
        )

    async def test_request_metrics_requires_auth_and_validates_range(self):
        response = await self.client.get("/api/metrics/requests")
        self.assertEqual(response.status, 401)
        headers = {"Authorization": f"Bearer {self.access_token}"}
        response = await self.client.get("/api/metrics/requests", headers=headers)
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["totals"]["requests"], 0)
        response = await self.client.get("/api/metrics/requests?hours=invalid", headers=headers)
        self.assertEqual(response.status, 400)

    async def test_health_is_public_probe(self) -> None:
        response = await self.client.get("/api/health")
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True})

    async def test_api_requires_bearer_token_except_emotion_asset(self) -> None:
        memories = await (
            await self.client.get("/api/memories", headers=self._auth())
        ).json()
        memory_id = memories["items"][0]["id"]
        cases = [
            ("GET", "/api/overview", None),
            ("GET", "/api/usage", None),
            ("GET", "/api/session", None),
            ("GET", "/api/memories", None),
            ("PATCH", "/api/reflections/2026-08-13", {"summary": "改掉"}),
            ("GET", "/api/reflection-memories", None),
            ("PATCH", "/api/reflection-memories/1", {"content": "改掉"}),
            ("DELETE", "/api/reflection-memories/1", None),
            ("GET", "/api/emotions", None),
            ("GET", "/api/settings/prompts", None),
            ("GET", "/api/settings", None),
            ("PUT", "/api/settings/prompts/soul", {"content": "被改"}),
            ("PATCH", f"/api/memories/{memory_id}", {"content": "改掉"}),
            ("DELETE", f"/api/memories/{memory_id}", None),
            (
                "PATCH",
                "/api/goals/goal-one",
                {
                    "title": "被改",
                    "success_criteria": "x",
                    "next_action": "y",
                    "status": "active",
                },
            ),
            ("DELETE", "/api/goals/goal-one", {"reason": "nope"}),
            ("DELETE", "/api/emotions/hello", None),
        ]
        for method, path, body in cases:
            unauthorized = await self.client.request(method, path, json=body)
            self.assertEqual(unauthorized.status, 401, msg=f"{method} {path}")
            wrong = await self.client.request(
                method, path, json=body, headers=self._auth("wrong")
            )
            self.assertEqual(wrong.status, 401, msg=f"{method} {path} wrong token")
            raw_secret = await self.client.request(
                method, path, json=body, headers=self._auth(self.secret)
            )
            self.assertEqual(raw_secret.status, 401, msg=f"{method} {path} raw secret")

        asset = await self.client.get("/api/emotions/hello/asset")
        self.assertEqual(asset.status, 200)
        self.assertEqual(await asset.read(), b"GIF89a")

        still = await (
            await self.client.get("/api/goals?all=true", headers=self._auth())
        ).json()
        self.assertEqual(still["items"][0]["status"], "active")
        emotions = await (
            await self.client.get("/api/emotions", headers=self._auth())
        ).json()
        self.assertEqual(emotions["items"][0]["slug"], "hello")

    async def test_auth_token_issues_year_long_jwt(self) -> None:
        denied = await self.client.post("/api/auth/token", json={"token": "wrong"})
        self.assertEqual(denied.status, 401)

        issued = await self.client.post("/api/auth/token", json={"token": self.secret})
        self.assertEqual(issued.status, 200)
        payload = await issued.json()
        self.assertEqual(payload["token_type"], "Bearer")
        self.assertEqual(payload["expires_in"], JWT_TTL_SECONDS)
        self.assertTrue(verify_dashboard_jwt(payload["token"], self.secret))

        overview = await self.client.get(
            "/api/overview", headers=self._auth(payload["token"])
        )
        self.assertEqual(overview.status, 200)

        expired = issue_dashboard_jwt(
            self.secret, ttl_seconds=1, now=int(time.time()) - 10
        )
        self.assertFalse(verify_dashboard_jwt(expired, self.secret))
        rejected = await self.client.get("/api/overview", headers=self._auth(expired))
        self.assertEqual(rejected.status, 401)

    async def test_empty_dashboard_token_rejects_all_api(self) -> None:
        bare = TestClient(
            TestServer(
                create_dashboard_app(
                    self.store,
                    token="",
                    settings=self.settings,
                )
            )
        )
        await bare.start_server()
        try:
            login = await bare.post("/api/auth/token", json={"token": "anything"})
            self.assertEqual(login.status, 401)
            for method, path, body in (
                ("GET", "/api/overview", None),
                (
                    "DELETE",
                    "/api/goals/goal-one",
                    {"reason": "nope"},
                ),
            ):
                response = await bare.request(
                    method,
                    path,
                    json=body,
                    headers={"Authorization": "Bearer anything"},
                )
                self.assertEqual(response.status, 401, msg=f"{method} {path}")
            asset = await bare.get("/api/emotions/hello/asset")
            self.assertEqual(asset.status, 200)
        finally:
            await bare.close()

    async def test_memory_update_and_delete(self) -> None:
        auth = self._auth()
        memories = await (await self.client.get("/api/memories", headers=auth)).json()
        memory_id = memories["items"][0]["id"]
        updated = await (
            await self.client.patch(
                f"/api/memories/{memory_id}",
                json={"content": "主人非常不吃香菜。"},
                headers=auth,
            )
        ).json()
        self.assertEqual(updated["content"], "主人非常不吃香菜。")
        self.assertNotEqual(updated["id"], memory_id)
        memory_id = updated["id"]
        deleted = await self.client.delete(f"/api/memories/{memory_id}", headers=auth)
        self.assertEqual(deleted.status, 200)
        remaining = await (await self.client.get("/api/memories", headers=auth)).json()
        self.assertEqual(len(remaining["items"]), 2)

    async def test_scoped_memory_has_dashboard_scope_label(self) -> None:
        now = time.time()
        with self.store._db:
            self.store._db.execute(
                """INSERT INTO memories
                   (kind,key,content,activation,authority,source_event_id,
                    evidence_quote,created_at,updated_at,scope_key)
                   VALUES ('practice','water','先看是否喝过水',
                           'scoped','owner','event-one','记住',?,?,'goal:goal-one')""",
                (now, now),
            )
        response = await self.client.get("/api/memories", headers=self._auth())
        self.assertEqual(response.status, 200)
        items = (await response.json())["items"]
        scoped = next(item for item in items if item["activation"] == "scoped")
        self.assertEqual(scoped["scope"], "goal:goal-one")
        self.assertEqual(scoped["scope_label"], "Goal · 整理桌面")

    async def test_memory_metadata_is_visible_and_survives_content_edit(self) -> None:
        response = await self.client.get("/api/memories", headers=self._auth())
        original = (await response.json())["items"][0]
        self.assertEqual(original["meta"], {"tags": [], "triggers": [], "scope": ""})
        memory_id = original["id"]
        with self.store._db:
            self.store._db.execute(
                "UPDATE memories SET meta_json=?, scope_key=?, activation='scoped' WHERE id=?",
                (json.dumps({"tags": ["communication"], "triggers": ["喵"]}), "webhook", memory_id),
            )
        response = await self.client.get("/api/memories", headers=self._auth())
        item = next(row for row in (await response.json())["items"] if row["id"] == memory_id)
        expected = {"tags": ["communication"], "triggers": ["喵"], "scope": "webhook"}
        self.assertEqual(item["meta"], expected)
        self.assertEqual(item["scope"], "webhook")
        self.assertEqual(item["scope_label"], "Webhook")
        self.assertNotIn("meta_json", item)
        response = await self.client.patch(
            f"/api/memories/{memory_id}", headers=self._auth(), json={"content": "更新内容"},
        )
        self.assertEqual(response.status, 200)
        self.assertEqual((await response.json())["meta"], expected)
        self.assertEqual(json.loads(self.store._db.execute(
            "SELECT meta_json FROM memories WHERE id=?", (memory_id,),
        ).fetchone()[0]), {"tags": ["communication"], "triggers": ["喵"]})

    async def test_memory_trigger_edit_validation_and_clear(self):
        response = await self.client.get('/api/memories', headers=self._auth())
        original = (await response.json())['items'][0]
        path = f"/api/memories/{original['id']}"
        response = await self.client.patch(path, headers=self._auth(), json={'triggers': ['喵', '晚安']})
        self.assertEqual(response.status, 200)
        item = await response.json()
        self.assertEqual(item['meta']['triggers'], ['喵', '晚安'])
        self.assertEqual(item['content'], original['content'])
        self.assertNotEqual(item['id'], original['id'])
        path = f"/api/memories/{item['id']}"
        for invalid in [None, '喵', [''], ['a', 'Ａ'], ['x' * 41], list('123456789')]:
            response = await self.client.patch(path, headers=self._auth(), json={'content': '不应写入', 'triggers': invalid})
            self.assertEqual(response.status, 400)
        response = await self.client.patch(path, headers=self._auth(), json={'triggers': []})
        self.assertEqual(response.status, 200)
        item = await response.json()
        self.assertEqual(item['meta']['triggers'], [])
        self.assertEqual(item['content'], original['content'])
        self.assertEqual(item['meta']['tags'], original['meta']['tags'])
        self.assertEqual(item['meta']['scope'], original['meta']['scope'])

    async def test_reflection_memory_management_and_diary_link(self) -> None:
        now = time.time()
        with self.store._db:
            cursor = self.store._db.execute(
                """INSERT INTO reflection_memories
                   (kind, key, content, evidence, confidence, source_reflection_id,
                    created_at, updated_at) VALUES
                   ('self_insight', 'testing', '一起完成测试。', '今天完成了测试。',
                    0.8, 'reflection:2026-08-13', ?, ?)""",
                (now, now),
            )
        memory_id = cursor.lastrowid
        path = f"/api/reflection-memories/{memory_id}"
        auth = self._auth()
        response = await self.client.get("/api/reflection-memories", headers=auth)
        items = (await response.json())["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["local_date"], "2026-08-13")
        self.assertEqual(items[0]["confidence"], 0.8)

        for content in ["", "  ", "长" * 1001, None, ["text"]]:
            response = await self.client.patch(path, json={"content": content}, headers=auth)
            self.assertEqual(response.status, 400)

        self.store._db.execute("DELETE FROM semantic_dirty_sources")
        self.store._db.commit()
        response = await self.client.patch(
            path, json={"content": "  一起验证了复盘日记。  "}, headers=auth
        )
        self.assertEqual(response.status, 200)
        updated = await response.json()
        self.assertEqual(updated["content"], "一起验证了复盘日记。")
        self.assertEqual(updated["evidence"], items[0]["evidence"])
        self.assertEqual(updated["source_reflection_id"], items[0]["source_reflection_id"])
        self.assertIsNotNone(self.store._db.execute(
            "SELECT 1 FROM semantic_dirty_sources WHERE source_type='reflection_memory' AND source_id=?",
            (str(memory_id),),
        ).fetchone())
        from momoi.memory.retrieval.models import MemoryRecallQuery
        recalled = self.store.memories.rank(
            [MemoryRecallQuery("复盘日记", ("复盘日记",))], 6
        )
        self.assertEqual(recalled, [])

        self.store._db.execute("DELETE FROM semantic_dirty_sources")
        self.store._db.commit()
        response = await self.client.delete(path, headers=auth)
        self.assertEqual(response.status, 200)
        response = await self.client.get("/api/reflection-memories", headers=auth)
        self.assertEqual((await response.json())["items"], [])
        self.assertEqual(self.store.memories.rank(
            [MemoryRecallQuery("复盘日记", ("复盘日记",))], 6
        ), [])
        self.assertIsNotNone(self.store._db.execute(
            "SELECT 1 FROM semantic_dirty_sources WHERE source_type='reflection_memory' AND source_id=?",
            (str(memory_id),),
        ).fetchone())
        self.assertEqual((await self.client.delete(path, headers=auth)).status, 404)
        self.assertEqual((await self.client.patch(
            path, json={"content": "不存在"}, headers=auth
        )).status, 404)

        # Diary remains a historical snapshot, independently of current memories.
        response = await self.client.get("/api/reflections?date=2026-08-13", headers=auth)
        diary = await response.json()
        self.assertEqual([item["local_date"] for item in diary["items"]], ["2026-08-13"])
        self.assertEqual(diary["items"][0]["memories"][0]["content"], "保持验证。")
        self.assertNotIn("next_cursor", diary)
        response = await self.client.get("/api/reflections?date=2020-01-01", headers=auth)
        self.assertEqual((await response.json())["items"], [])
        response = await self.client.get("/api/reflections?date=invalid", headers=auth)
        self.assertEqual(response.status, 400)

    async def test_edit_completed_reflection_summary(self) -> None:
        auth = self._auth()
        path = "/api/reflections/2026-08-13"
        for invalid in (" ", 42, "日" * 6001):
            response = await self.client.patch(path, headers=auth, json={"summary": invalid})
            self.assertEqual(response.status, 400)
        response = await self.client.patch(path, headers=auth, json={"summary": " 修订正文。\n第二段。 "})
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"summary": "修订正文。\n第二段。"})
        response = await self.client.get("/api/reflections?date=2026-08-13", headers=auth)
        item = (await response.json())["items"][0]
        self.assertEqual(item["summary"], "修订正文。\n第二段。")
        self.assertEqual(item["memories"][0]["content"], "保持验证。")

        with self.store._db:
            self.store._db.execute("UPDATE reflections SET state='running' WHERE local_date='2026-08-13'")
        for date in ("2026-08-13", "2026-08-14"):
            response = await self.client.patch(f"/api/reflections/{date}", headers=auth, json={"summary": "不可覆盖"})
            self.assertEqual(response.status, 404)
        self.assertEqual(self.store.reflection("2026-08-13")["summary"], "修订正文。\n第二段。")

    async def test_goal_update_and_cancel(self) -> None:
        updated = await (
            await self.client.patch(
                "/api/goals/goal-one",
                json={
                    "title": "整理房间",
                    "success_criteria": "房间干净",
                    "next_action": "先收拾桌面",
                    "status": "active",
                },
                headers=self._auth(),
            )
        ).json()
        self.assertEqual(updated["title"], "整理房间")
        self.assertEqual(updated["next_action"], "先收拾桌面")
        cancelled = await (
            await self.client.delete(
                "/api/goals/goal-one",
                json={"reason": "先不做了"},
                headers=self._auth(),
            )
        ).json()
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["latest_result"], "先不做了")

    async def test_emotion_upload_accepts_five_mib_and_rejects_larger_files(self) -> None:
        for size, expected in ((5 * 1024 * 1024, 201), (5 * 1024 * 1024 + 1, 413)):
            form = FormData()
            form.add_field("slug", "large-wave")
            form.add_field("description", "挥手")
            form.add_field("file", BytesIO(b"x" * size), filename="wave.gif",
                           content_type="image/gif")
            response = await self.client.post("/api/emotions", data=form, headers=self._auth())
            self.assertEqual(response.status, expected)
            await response.read()

    async def test_emotion_zip_import_parses_slug_and_description(self) -> None:
        import zipfile

        buffer = BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("pack/shy-害羞的时候用.png", b"\x89PNG-shy")
            archive.writestr("Wave-挥手-打招呼.GIF", b"GIF89a")
            archive.writestr("noslug.png", b"x")
            archive.writestr("bad slug-描述.png", b"x")
            archive.writestr("readme.txt", b"x")
            archive.writestr("__MACOSX/._shy-害羞的时候用.png", b"x")
        form = FormData()
        form.add_field("file", BytesIO(buffer.getvalue()), filename="pack.zip",
                       content_type="application/zip")
        response = await self.client.post("/api/emotions/import", data=form,
                                          headers=self._auth())
        self.assertEqual(response.status, 200)
        result = await response.json()
        imported = {item["slug"]: item["description"] for item in result["imported"]}
        self.assertEqual(imported, {"shy": "害羞的时候用", "wave": "挥手-打招呼"})
        self.assertEqual(sorted(item["name"] for item in result["skipped"]),
                         ["bad slug-描述.png", "noslug.png", "readme.txt"])
        asset = await self.client.get(
            next(i for i in result["imported"] if i["slug"] == "shy")["asset_url"],
            headers=self._auth(),
        )
        self.assertEqual(await asset.read(), b"\x89PNG-shy")

        form = FormData()
        form.add_field("file", BytesIO(b"not a zip"), filename="pack.zip")
        response = await self.client.post("/api/emotions/import", data=form,
                                          headers=self._auth())
        self.assertEqual(response.status, 400)

    async def test_emotion_create_update_and_delete(self) -> None:
        form = FormData()
        form.add_field("slug", "wave")
        form.add_field("description", "挥手")
        form.add_field(
            "file",
            BytesIO(b"GIF89a\x01\x02"),
            filename="wave.gif",
            content_type="image/gif",
        )
        created = await self.client.post(
            "/api/emotions", data=form, headers=self._auth()
        )
        self.assertEqual(created.status, 201)
        item = await created.json()
        self.assertEqual(item["slug"], "wave")
        self.assertEqual(item["description"], "挥手")
        self.assertNotIn("path", item)

        replacement = FormData()
        replacement.add_field("file", BytesIO(b"GIF89a-new"), filename="wave.gif",
                              content_type="image/gif")
        response = await self.client.patch("/api/emotions/wave", data=replacement,
                                           headers=self._auth())
        self.assertEqual(response.status, 200)
        replaced = await response.json()
        self.assertNotEqual(item["asset_url"], replaced["asset_url"])
        asset = await self.client.get(replaced["asset_url"], headers=self._auth())
        self.assertEqual(await asset.read(), b"GIF89a-new")
        listed = await (await self.client.get("/api/emotions", headers=self._auth())).json()
        self.assertEqual(next(row for row in listed["items"] if row["slug"] == "wave")
                         ["asset_url"], replaced["asset_url"])

        patched = await (
            await self.client.patch(
                "/api/emotions/wave",
                json={"description": "热情挥手"},
                headers=self._auth(),
            )
        ).json()
        self.assertEqual(patched["description"], "热情挥手")

        deleted = await self.client.delete("/api/emotions/wave", headers=self._auth())
        self.assertEqual(deleted.status, 200)
        listed = await (
            await self.client.get("/api/emotions", headers=self._auth())
        ).json()
        self.assertEqual([row["slug"] for row in listed["items"]], ["hello"])


if __name__ == "__main__":
    unittest.main()
