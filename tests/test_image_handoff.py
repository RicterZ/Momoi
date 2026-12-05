import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from momoi.channel import SendRejected, normalize_channel_message
from momoi.models import AgentReply, IncomingMessage, ProviderResponse, ToolCall
from momoi.runtime import MomoiDaemon
from momoi.runtime.agent.delivery import BubbleDelivery, DeliveryPolicy
from momoi.runtime.dispatch.delivery import materialize_stored_images
from momoi.runtime.workflows.subagent import format_artifacts
from momoi.storage import Store
from momoi.storage.core.migrations import MIGRATIONS, _add_subagent_artifacts
from tests.support import config, install_scripted_replyer, reply_call, with_owner_recall

PNG = b"\x89PNG\r\n\x1a\nfake-qr"


def register(store, raw=PNG):
    with store._db:
        return store.register_images([{"type": "image", "data": {
            "file": "base64://" + base64.b64encode(raw).decode("ascii"), "media_type": "image/png"}}])[0]


def test_image_store_reads_bytes_by_id(tmp_path):
    store = Store(tmp_path / "db")
    try:
        identifier = register(store)
        assert store.has_image(identifier) and not store.has_image("img_missing")
        assert store.read_image_bytes(identifier) == ("image/png", PNG)
        assert store.read_image_bytes("img_missing") is None
    finally:
        store.close()


@pytest.mark.parametrize(("segment", "error"), [
    ({"type": "image", "data": {}}, "media_segment_requires_file"),
    ({"type": "image", "data": {"image_id": " "}}, "media_segment_requires_file"),
    ({"type": "image", "data": {"image_id": "img_a", "file": "/x.png"}}, "image_segment_file_and_image_id_conflict"),
    ({"type": "file", "data": {"image_id": "img_a"}}, "image_id_only_supported_for_image"),
    ({"type": "video", "data": {"file": ""}}, "media_segment_requires_file"),
])
def test_image_id_segment_validation(segment, error):
    with pytest.raises(ValueError, match=error):
        normalize_channel_message({"segments": [segment]})


def test_image_id_segment_is_normalized():
    message = normalize_channel_message({"segments": [{"type": "image", "data": {"image_id": " img_a "}}]})
    assert message["segments"][0]["data"] == {"image_id": "img_a"}


def test_validate_media_checks_store_and_local_files(tmp_path):
    store = Store(tmp_path / "db")
    try:
        policy = DeliveryPolicy(None, store)
        identifier = register(store)
        local = tmp_path / "a.png"
        local.write_bytes(PNG)
        image = lambda data: {"segments": [{"type": "image", "data": data}]}
        assert policy.validate_media(["文字", image({"image_id": identifier}), image({"file": str(local)}),
                                      image({"file": "https://example.com/a.png"})]) is None
        assert policy.validate_media([image({"image_id": "img_missing"})]) == "unknown_image_id"
        assert policy.validate_media([image({"file": str(tmp_path / "missing.png")})]) == "media_file_not_found"
        forward = {"forward": [{"nickname": "桃", "content": [{"type": "image", "data": {"image_id": "img_missing"}}]}]}
        assert policy.validate_media([forward]) == "unknown_image_id"
    finally:
        store.close()


def test_outbox_materializes_image_ids_including_forward_nodes(tmp_path):
    store = Store(tmp_path / "db")
    try:
        identifier = register(store)
        payload = normalize_channel_message({"forward": [{"nickname": "桃", "content": [
            {"type": "image", "data": {"image_id": identifier}}, {"type": "text", "data": {"text": "扫码"}}]}]})
        sent = materialize_stored_images(payload, store)
        data = sent["nodes"][0]["data"]["content"][0]["data"]
        assert data == {"file": "base64://" + base64.b64encode(PNG).decode("ascii"), "media_type": "image/png"}
        assert payload["nodes"][0]["data"]["content"][0]["data"] == {"image_id": identifier}
        with pytest.raises(SendRejected, match="image_not_found"):
            materialize_stored_images(normalize_channel_message(
                {"segments": [{"type": "image", "data": {"image_id": "img_missing"}}]}), store)
    finally:
        store.close()


@pytest.mark.parametrize("valid", [True, False])
def test_reply_sends_stored_image_or_rejects_before_speaking(tmp_path, valid):
    daemon = MomoiDaemon(config(str(tmp_path)))
    install_scripted_replyer(daemon)
    daemon.bubble_delivery.wait_reply = BubbleDelivery.wait_reply.__get__(daemon.bubble_delivery)
    identifier = register(daemon.store) if valid else "img_missing"
    media = {"segments": [{"type": "image", "data": {"image_id": identifier}}]}
    sent, results = [], []
    stop = asyncio.Event()
    event = IncomingMessage("qr-request", "qr-request", "发码", 1, 1, channel="onebot")

    async def send(payload):
        sent.append(payload)
        return f"qq-{len(sent)}"

    async def complete(system, messages, tools, **kwargs):
        replies = [json.loads(block["content"]) for message in messages if isinstance(message.get("content"), list)
                   for block in message["content"] if block.get("type") == "tool_result"
                   and block.get("tool_use_id") == "qr-reply"]
        if replies:
            results.append(replies[0])
            return ProviderResponse([], [])
        call = reply_call("qr-reply", bubbles=["二维码发你啦", media])
        return ProviderResponse([{"type": "tool_use", "id": call.id, "name": call.name,
                                  "input": call.arguments}], [call])

    async def run():
        daemon.provider = with_owner_recall(SimpleNamespace(complete=complete))
        daemon.store.add_event(event)
        worker = asyncio.create_task(daemon._outbox_worker(stop))
        try:
            with patch.object(daemon.channel, "send_message", side_effect=send), patch(
                    "momoi.runtime.dispatch.delivery.random.uniform", return_value=0):
                await asyncio.wait_for(daemon._complete_batch_turn([event], stop, "qr-turn"), 3)
        finally:
            stop.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    try:
        asyncio.run(run())
        result = results[0]
        if valid:
            assert result["state"] == "sent"
            assert [item["kind"] for item in result["deliveries"]] == ["text", "image"]
            assert sent[1]["segments"][0]["data"]["file"] == "base64://" + base64.b64encode(PNG).decode("ascii")
            stored = daemon.store._db.execute(
                "SELECT payload_json FROM outbox WHERE kind<>'text'").fetchone()[0]
            assert "base64" not in stored and identifier in stored
        else:
            assert result["ok"] is False and result["error"] == "unknown_image_id"
            assert sent == []
            daemon.tool_batch.replyer.generate.assert_not_awaited()
            assert daemon.store._db.execute("SELECT COUNT(*) FROM outbox").fetchone()[0] == 0
    finally:
        daemon.store.close()


def test_subagent_artifacts_migration_is_idempotent(tmp_path):
    store = Store(tmp_path / "db")
    with store._db:
        store._db.execute("ALTER TABLE subagent_tasks DROP COLUMN artifacts_json")
        store._db.execute(f"PRAGMA user_version={MIGRATIONS.index(_add_subagent_artifacts)}")
    store.close()
    store = Store(tmp_path / "db")
    try:
        task = store.create_subagent_task("turn", "onebot", "码", "生成二维码")
        assert task["artifacts"] == []
        _add_subagent_artifacts(store._db)
    finally:
        store.close()


def test_worker_artifacts_are_validated_persisted_and_handed_to_planner(tmp_path):
    async def run():
        daemon = MomoiDaemon(config(str(tmp_path)))
        daemon._request_webhook_turn = AsyncMock(return_value=AgentReply([]))
        identifier = register(daemon.store)
        workdir = daemon.tool_executor.artifact_root
        workdir.mkdir(parents=True, exist_ok=True)
        exported = workdir / "timeline.txt"
        exported.write_text("ok")
        outside = tmp_path / "outside.txt"
        outside.write_text("no")
        steps = [
            ("subagent_report", {"progress": "请扫码", "artifacts": [{"kind": "image", "image_id": "img_missing", "label": "码"}]}),
            ("subagent_report", {"progress": "请扫码", "artifacts": [{"kind": "file", "path": str(outside), "label": "外部"}]}),
            ("subagent_report", {"progress": "请扫码", "artifacts": [{"kind": "file", "path": str(workdir / "none.txt"), "label": "缺"}]}),
            ("subagent_report", {"progress": "请扫码", "artifacts": [{"kind": "image", "image_id": identifier, "path": str(exported), "label": "冲突"}]}),
            ("subagent_report", {"progress": "请扫码", "artifacts": [{"kind": "image", "image_id": identifier, "label": "微博\n登录二维码"}]}),
            ("subagent_finish", {"outcome": "succeeded", "summary": "已导出", "output_refs": [],
                                 "artifacts": [{"kind": "file", "path": str(exported), "label": "时间线"}]}),
        ]
        results = []

        async def complete(_system, messages, *_args, **_kwargs):
            results[:] = [json.loads(block["content"]) for message in messages
                          if isinstance(message.get("content"), list)
                          for block in message["content"] if block.get("type") == "tool_result"]
            name, arguments = steps[len(results)]
            return ProviderResponse([], [ToolCall(f"c{len(results)}", name, arguments)])

        daemon.provider = type("P", (), {"complete": staticmethod(complete)})()
        task_id = daemon.store.create_subagent_task("turn", next(iter(daemon.channels)), "微博", "刷微博")["id"]
        await daemon._run_subagent_task(daemon.store.claim_subagent_task())
        await asyncio.gather(*daemon._subagent_wakeups)
        assert [item.get("error") for item in results[:4]] == [
            "invalid_artifact_image_id", "artifact_outside_workdir", "artifact_file_not_found",
            "artifact_requires_image_id_or_path",
        ]
        task = daemon.store.subagent_task(task_id)
        assert task["reports"][-1]["artifacts"] == [{"kind": "image", "image_id": identifier, "label": "微博 登录二维码"}]
        assert task["artifacts"] == [{"kind": "file", "path": str(exported.resolve()), "label": "时间线"}]
        prompts = [call.args[0] for call in daemon._request_webhook_turn.await_args_list]
        assert len(prompts) == 2
        assert json.dumps({"segments": [{"type": "image", "data": {"image_id": identifier}}]}) in prompts[0]
        assert json.dumps({"segments": [{"type": "file", "data": {"file": str(exported.resolve())}}]},
                          ensure_ascii=False) in prompts[1]
        daemon.store.close()
    asyncio.run(run())


def test_format_artifacts_gives_reply_attachment_snippets():
    lines = format_artifacts([{"kind": "image", "image_id": "img_a", "label": "二维码"}])
    assert "attachments" in lines[0]
    assert lines[1] == '- [image] 二维码：{"segments": [{"type": "image", "data": {"image_id": "img_a"}}]}'
    assert format_artifacts([]) == []
