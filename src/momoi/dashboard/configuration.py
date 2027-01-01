"""HTTP presentation for configuration management and runtime status."""

import asyncio
import base64
import io
import logging
from time import monotonic
import os

import qrcode
import qrcode.image.svg
from aiohttp import web

from ..channel.weixin.api import login
from ..channel.weixin.config import WeixinConfig
from ..config.manager import RevisionConflict
from ..config.models import ConfigError
from ..integrations.testing import failure, test_connection
from ..skills import Skills


class ChannelLogin:
    def __init__(self, configuration, runtime):
        self.configuration = configuration
        self.runtime = runtime
        self.task = None
        self.state = {"status": "idle"}
        self.codes = asyncio.Queue(maxsize=1)
        self.lock = asyncio.Lock()

    async def update(self, status, **data):
        self.state = {"status": status}
        if content := data.get("qr_content"):
            output = io.BytesIO()
            qrcode.make(content, image_factory=qrcode.image.svg.SvgPathImage).save(
                output
            )
            self.state["qr_image"] = (
                "data:image/svg+xml;base64,"
                + base64.b64encode(output.getvalue()).decode()
            )

    async def start(self):
        async with self.lock:
            return await self._start()

    async def _start(self):
        if self.task is not None and not self.task.done():
            return self.state
        config = self.configuration.validate()
        selected = next(
            (item for item in config.channel_configs if isinstance(item, WeixinConfig)),
            None,
        )
        if selected is None:
            raise ConfigError("enable the Weixin channel before logging in")
        await self.runtime.pause()
        self.codes = asyncio.Queue(maxsize=1)
        self.state = {"status": "starting"}

        async def authenticate():
            try:
                async with asyncio.timeout(480):
                    await login(
                        selected, on_update=self.update, verification=self.codes.get
                    )
            except asyncio.CancelledError:
                self.state = {"status": "cancelled"}
                raise
            except Exception as error:
                self.state = {"status": "error", "error": type(error).__name__}
            finally:
                self.runtime.resume()

        self.task = asyncio.create_task(authenticate())
        return self.state

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)


def register_configuration_routes(app, configuration, runtime):
    from .mcp_oauth import register_mcp_oauth_routes
    register_mcp_oauth_routes(app, configuration, runtime)
    channel_login = ChannelLogin(configuration, runtime)
    test_lock = asyncio.Lock()

    async def test_provider(request):
        capability = request.match_info["capability"]
        try:
            value = await request.json()
        except ValueError:
            value = None
        if not isinstance(value, dict):
            return web.json_response(
                failure(capability, None, "validation", "请求体必须是 JSON 对象。"),
                status=400,
            )
        if test_lock.locked():
            return web.json_response(
                failure(capability, value.get("adapter"), "busy", "已有连接测试正在进行，请稍后重试。"),
                status=429,
            )
        async with test_lock:
            status_code, result = await test_connection(capability, value)
        return web.json_response(result, status=status_code)

    async def body(request):
        try:
            value = await request.json()
        except ValueError:
            raise web.HTTPBadRequest(text="invalid JSON") from None
        if not isinstance(value, dict):
            raise web.HTTPBadRequest(text="JSON object required")
        return value

    async def snapshot(request):
        return web.json_response(configuration.snapshot())

    async def mcp_config(request):
        if request.method == "PATCH":
            value = await body(request)
            try:
                revision = request.headers.get("If-Match")
                result = configuration.save_mcp(value, revision.strip('"') if revision else None)
            except RevisionConflict as error:
                raise web.HTTPConflict(text=str(error)) from None
            except (ValueError, TypeError, KeyError, OSError) as error:
                raise web.HTTPBadRequest(text=f"invalid MCP configuration: {type(error).__name__}") from None
            runtime.request_apply()
            return web.json_response(result, status=202)
        reference = configuration.read_app().get("tools", {}).get("mcp_config", "mcp.json")
        path = configuration.mcp_path()
        headers = {"ETag": f'"{configuration.revision()}"'}
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            if reference and reference != "mcp.json":
                raise web.HTTPNotFound(text="MCP configuration file not found") from None
            return web.json_response({"mcpServers": {}}, headers=headers)
        except OSError:
            raise web.HTTPInternalServerError(text="Cannot read MCP configuration") from None
        return web.Response(body=content, content_type="application/json", headers=headers)

    skills = Skills(configuration.path.parent)

    async def skill_list(request):
        def listing():
            skills.initialize()
            items = []
            for directory in sorted(skills.root.iterdir()):
                if not directory.is_dir() or directory.name.startswith(".") or directory.is_symlink():
                    continue
                try:
                    item = skills.load(directory.name)
                    items.append({key: item[key] for key in ("name", "description", "directory", "resources")})
                except (OSError, ValueError, UnicodeError):
                    continue
            return {"skills": items}
        return web.json_response(await asyncio.to_thread(listing))

    async def skill_item(request):
        try:
            if request.method == "GET":
                result = await asyncio.to_thread(skills.load, request.match_info["name"])
            elif request.method == "DELETE":
                result = await asyncio.to_thread(skills.uninstall, request.match_info["name"])
            else:
                value = await body(request)
                result = await skills.install(value.get("source"), value.get("subdirectory", "."), value.get("ref") or None)
        except FileNotFoundError as error:
            raise web.HTTPNotFound(text=str(error)) from None
        except FileExistsError as error:
            raise web.HTTPConflict(text=str(error)) from None
        except (ValueError, TypeError, OSError) as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        return web.json_response(result, status=200 if result.get("ok") else 400)

    async def mcp_status(request):
        manager = getattr(runtime.daemon, "mcp", None)
        if request.method == "POST":
            if manager is None:
                raise web.HTTPConflict(text="聊天运行时未启动，请先完成基础配置。")
            async with runtime.lock:
                manager = getattr(runtime.daemon, "mcp", None)
                if manager is None:
                    raise web.HTTPConflict(text="聊天运行时未启动。")
                result = await manager.reload()
            return web.json_response(result)
        return web.json_response({"servers": [{
            "name": name, "connected": name in manager._sessions or getattr(manager, "managed_by_acp", False),
            "tools": [spec for spec in manager.tool_specs if manager.tool_group(spec["name"]) == name],
            "error": manager.errors.get(name),
        } for name in manager.configs] if manager else []})

    async def save(request):
        value = await body(request)
        try:
            if request.path == "/api/settings/model-providers":
                result = configuration.save_model_providers(value.get("document"), value.get("revision"))
            elif request.path == "/api/settings/providers":
                result = configuration.save_bindings(
                    value.get("document"), value.get("revision")
                )
            elif request.method == "PATCH":
                result = configuration.save_runtime(
                    value.get("document"), value.get("revision")
                )
            elif "capability" in request.match_info:
                result = configuration.save_binding(
                    request.match_info["capability"],
                    value.get("document"),
                    value.get("revision"),
                )
            else:
                result = configuration.save(
                    request.match_info["section"],
                    value.get("document"),
                    value.get("revision"),
                )
        except RevisionConflict as error:
            raise web.HTTPConflict(text=str(error)) from None
        except (ValueError, TypeError, KeyError, OSError) as error:
            message = (
                str(error)
                if isinstance(error, ConfigError)
                else f"invalid configuration: {type(error).__name__}"
            )
            raise web.HTTPBadRequest(text=message) from None
        runtime.request_apply()
        return web.json_response(result)

    async def status(request):
        channels = getattr(getattr(runtime, "daemon", None), "channels", {})
        wechaty_login = dict(getattr(channels.get("wechaty"), "login_state", {"status": "idle"}))
        if content := wechaty_login.pop("qr_content", ""):
            output = io.BytesIO()
            qrcode.make(content, image_factory=qrcode.image.svg.SvgPathImage).save(output)
            wechaty_login["qr_image"] = "data:image/svg+xml;base64," + base64.b64encode(output.getvalue()).decode()
        return web.json_response({**runtime.status(), "weixin_login": channel_login.state,
                                  "wechaty_login": wechaty_login})

    async def apply(request):
        runtime.request_apply()
        return web.json_response(runtime.status(), status=202)

    async def start_login(request):
        try:
            result = await channel_login.start()
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        return web.json_response(result, status=202)

    async def verify(request):
        value = await body(request)
        code = value.get("code")
        if (
            not isinstance(code, str)
            or not code.isascii()
            or not code.isdigit()
            or len(code) > 12
        ):
            raise web.HTTPBadRequest(text="verification code must contain digits")
        if (
            channel_login.state["status"] != "verification_required"
            or channel_login.codes.full()
        ):
            raise web.HTTPConflict(text="no verification code is expected")
        channel_login.codes.put_nowait(code)
        return web.json_response({"ok": True})

    async def cancel_login(request):
        await channel_login.close()
        return web.json_response(channel_login.state)

    async def start_wechaty_login(request):
        channel = getattr(getattr(runtime, "daemon", None), "channels", {}).get("wechaty")
        if channel is None:
            raise web.HTTPConflict(text="启用并保存个人微信渠道后再登录。")
        try:
            await channel.start_login()
        except RuntimeError as error:
            raise web.HTTPConflict(text=str(error)) from None
        return web.json_response(channel.login_state, status=202)

    async def cancel_wechaty_login(request):
        channel = getattr(getattr(runtime, "daemon", None), "channels", {}).get("wechaty")
        if channel is not None:
            await channel.cancel_login()
        return web.json_response(getattr(channel, "login_state", {"status": "cancelled"}))

    async def qq_call_audio_configuration(request):
        if not os.environ.get("MOMOI_QQ_CALL_MANAGED"):
            raise web.HTTPNotFound()
        def read():
            app = configuration.read_app()
            voice = app.get("channels", {}).get("enabled", {}).get("onebot", {}).get("voice_call", {})
            # Native routing needs no provider validation, MCP parsing, or credentials.
            options = {key: voice.get(key, default) for key, default in (
                ("enabled", False), ("input_device", ""), ("output_device", ""))}
            return {"revision": configuration.revision(), "app": {
                "channels": {"enabled": {"onebot": {"voice_call": options}}}}}
        return web.json_response(await asyncio.to_thread(read))

    async def qq_call_devices(request):
        if not os.environ.get("MOMOI_QQ_CALL_MANAGED"):
            raise web.HTTPNotFound()
        from pathlib import Path
        from ..channel.onebot.voice_call.windows_audio import read_device_catalog
        try:
            return web.json_response(await read_device_catalog(Path(__file__).resolve().parents[2] / "qq_call_bridge"))
        except (OSError, ImportError, RuntimeError) as error:
            return web.json_response({"inputs": [], "outputs": [], "errors": [str(error)]}, status=503)

    async def save_qq_call_devices(request):
        if not os.environ.get("MOMOI_QQ_CALL_MANAGED"):
            raise web.HTTPNotFound()
        value = await body(request)
        selected = {key: value.get(key, "") for key in ("input_device", "output_device")}
        if any(not isinstance(item, str) for item in selected.values()):
            raise web.HTTPBadRequest(text="设备标识无效")
        from pathlib import Path
        from ..channel.onebot.voice_call.windows_audio import read_device_catalog
        catalog = await read_device_catalog(Path(__file__).resolve().parents[2] / "qq_call_bridge")
        for key, group in (("input_device", "inputs"), ("output_device", "outputs")):
            if selected[key] and selected[key] not in {item["id"] for item in catalog[group]}:
                raise web.HTTPBadRequest(text="所选音频设备不可用，请刷新设备列表")
        current = configuration.read_app()
        channel = current.get("channels", {}).get("enabled", {}).get("onebot")
        if not isinstance(channel, dict):
            raise web.HTTPBadRequest(text="请先在 QQ 设置中启用 QQ 渠道")
        channel["voice_call"] = {**channel.get("voice_call", {}), **selected}
        try:
            result = configuration.save_runtime({"channels": current["channels"]}, value.get("revision"))
        except RevisionConflict as error:
            raise web.HTTPConflict(text=str(error)) from None
        except (ValueError, OSError) as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        runtime.request_apply()
        return web.json_response(result)

    async def test_qq_call(request):
        from ..channel.onebot.config import QQCallConfig
        from ..config.manager import restore_secrets
        from ..channel.onebot.voice_call.client import probe
        value = await body(request)
        channel = configuration.read_app().get("channels", {}).get("enabled", {}).get("onebot", {})
        previous = channel.get("voice_call", {})
        try:
            options = restore_secrets(value, previous)
            if os.environ.get("MOMOI_QQ_CALL_MANAGED"):
                options.update({key: previous[key] for key in ("bridge_url", "bridge_token")})
            config = QQCallConfig.from_mapping({**options, "enabled": True})
        except (ValueError, TypeError):
            return web.json_response({"ok": False, "error": "请填写有效的 Bridge 地址和认证 Token"}, status=400)
        started = monotonic()
        logger = logging.getLogger(__name__)
        logger.info("event=qq_call_connection_check_started")
        result = await probe(config)
        if not result['ok'] and os.environ.get('MOMOI_QQ_CALL_MANAGED'):
            from pathlib import Path
            try:
                status_path = Path(os.environ['MOMOI_QQ_CALL_MANAGED']).with_name('status.json')
                import json
                status = json.loads(status_path.read_text(encoding='utf-8'))
                if status.get('error'):
                    result['error'] = status['error']
            except (OSError, ValueError):
                pass
        logger.info("event=qq_call_connection_check_finished ok=%s elapsed_ms=%s error=%s",
                    result.get('ok'), round((monotonic() - started) * 1000),
                    str(result.get('error', '')).replace(config.bridge_token, '[redacted]') if config.bridge_token else result.get('error', ''))
        return web.json_response(result)

    async def cleanup(app):
        await channel_login.close()

    app.on_cleanup.append(cleanup)
    app.router.add_get("/api/settings/configuration", snapshot)
    app.router.add_post("/api/settings/providers/{capability}/test", test_provider)
    app.router.add_get("/api/settings/mcp", mcp_config)
    app.router.add_patch("/api/settings/mcp", mcp_config)
    app.router.add_get("/api/tools/mcp", mcp_status)
    app.router.add_post("/api/tools/mcp/reload", mcp_status)
    app.router.add_get("/api/tools/skills", skill_list)
    app.router.add_post("/api/tools/skills", skill_item)
    app.router.add_get("/api/tools/skills/{name}", skill_item)
    app.router.add_delete("/api/tools/skills/{name}", skill_item)
    app.router.add_put("/api/settings/configuration/{section}", save)
    app.router.add_put("/api/settings/providers/{capability}", save)
    app.router.add_put("/api/settings/providers", save)
    app.router.add_put("/api/settings/model-providers", save)
    app.router.add_patch("/api/settings/configuration/app", save)
    for channel_name in ("onebot", "napcat"):
        app.router.add_get(f"/api/settings/channels/{channel_name}/voice-call/audio-configuration", qq_call_audio_configuration)
        app.router.add_get(f"/api/settings/channels/{channel_name}/voice-call/devices", qq_call_devices)
        app.router.add_put(f"/api/settings/channels/{channel_name}/voice-call/devices", save_qq_call_devices)
        app.router.add_post(f"/api/settings/channels/{channel_name}/voice-call/test", test_qq_call)
    app.router.add_get("/api/settings/runtime", status)
    app.router.add_post("/api/settings/apply", apply)
    app.router.add_post("/api/settings/channels/weixin/login", start_login)
    app.router.add_post("/api/settings/channels/weixin/verify", verify)
    app.router.add_delete("/api/settings/channels/weixin/login", cancel_login)
    app.router.add_post("/api/settings/channels/wechaty/login", start_wechaty_login)
    app.router.add_delete("/api/settings/channels/wechaty/login", cancel_wechaty_login)
