import json
import logging
import mimetypes
import re
from importlib.metadata import PackageNotFoundError, version as package_version
from importlib.resources import files
from pathlib import Path

from aiohttp import web

from .auth import (
    DASHBOARD_TOKEN,
    JWT_TTL_SECONDS,
    _auth,
    _token_matches,
    issue_dashboard_jwt,
)
from .settings import DashboardSettings
from ..storage.delivery.emotions import (
    managed_emotion_bytes,
    read_emotion_archive,
    remove_unreferenced_emotion_asset,
    valid_emotion_slug,
)
from ..integrations.contracts.balance import BalanceProvider
from ..integrations.errors import error_category
from ..observability.events import log_event
from ..storage import Store

ASSET_ROOT = files("momoi.dashboard").joinpath("static")
BALANCE_PROVIDER = web.AppKey("balance_provider", BalanceProvider | None)


def momoi_version() -> str:
    try:
        return package_version("momoi")
    except PackageNotFoundError:
        return "0.0.0"


_ROOT_STATIC = {
    "favicon.svg": ("favicon.svg", "image/svg+xml"),
    "favicon.ico": ("favicon.svg", "image/svg+xml"),
    "manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    "apple-touch-icon-v2.png": ("apple-touch-icon.png", "image/png"),
    "icon-192.png": ("icon-192.png", "image/png"),
    "icon-192-v2.png": ("icon-192.png", "image/png"),
    "icon-512.png": ("icon-512.png", "image/png"),
    "icon-512-v2.png": ("icon-512.png", "image/png"),
}


def _bounded_int(
    request: web.Request, name: str, default: int, minimum: int, maximum: int
) -> int:
    try:
        value = int(request.query.get(name, default))
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(text=f"invalid {name}") from None
    return min(maximum, max(minimum, value))


_LOCAL_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _optional_local_date(request: web.Request, name: str) -> str | None:
    raw = str(request.query.get(name) or "").strip()
    if not raw:
        return None
    if not _LOCAL_DATE.fullmatch(raw):
        raise web.HTTPBadRequest(text=f"invalid {name}")
    return raw


async def _json_body(request: web.Request) -> dict[str, object]:
    try:
        payload = await request.json()
    except json.JSONDecodeError as error:
        raise web.HTTPBadRequest(text="invalid json") from error
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text="json object required")
    return payload


def _public_emotion(item: dict[str, object]) -> dict[str, object]:
    public = {key: value for key, value in item.items() if key != "path"}
    public["asset_url"] = f"/api/emotions/{item['slug']}/asset?v={Path(str(item['path'])).stem}"
    return public


def _dashboard_recall(store: Store, turn_id: str) -> dict[str, object] | None:
    record = store.context_plan(turn_id)
    if record is None:
        return None
    plan = record.get("plan")
    retrieval = record.get("retrieval")
    if (
        not isinstance(plan, dict)
        or plan.get("version") != 7
        or not isinstance(retrieval, dict)
    ):
        return None
    plans = [plan, *[
        supplemental
        for supplemental in plan.get("supplemental_queries") or []
        if isinstance(supplemental, dict)
    ]]
    units = [
        {
            "id": (f"supplemental:{plan_index}:" if plan_index else "")
            + str(unit.get("id") or ""),
            "intent": str(unit.get("intent") or ""),
            "mode": str(unit.get("recall_mode") or "search"),
            "filters": unit.get("memory_filters")
            if isinstance(unit.get("memory_filters"), dict) else {},
            "queries": [
                {
                    "semantic": str(query.get("semantic") or ""),
                    "keywords": [
                        str(keyword) for keyword in query.get("keywords") or []
                    ],
                }
                for query in unit.get("recall_queries") or []
                if isinstance(query, dict)
            ],
            "reused_from": str(unit.get("recall_from_turn_id") or ""),
        }
        for plan_index, query_plan in enumerate(plans)
        for unit in query_plan.get("intent_units") or []
        if isinstance(unit, dict)
    ]
    selection = retrieval.get("topic_selection") or {}
    topics = [
        {
            "episode_id": str(item.get("episode_id") or ""),
            "cues": [str(cue) for cue in item.get("cues") or []],
        }
        for item in selection.get("candidates", [])
        if isinstance(item, dict) and item.get("episode_id")
    ] if isinstance(selection, dict) else []
    cue_snapshots = {
        str(item.get("episode_id")): item.get("cues", [])
        for item in selection.get("candidates", []) if isinstance(item, dict)
    } if isinstance(selection, dict) else {}
    episodes: list[dict[str, object]] = []
    seen_episodes: set[str] = set()
    for selected in retrieval.get("episodes") or []:
        if not isinstance(selected, dict):
            continue
        episode_id = str(selected.get("episode_id") or "")
        if not episode_id or episode_id in seen_episodes:
            continue
        seen_episodes.add(episode_id)
        episode = store.episode(episode_id) or {}
        episodes.append(
            {
                "id": episode_id,
                "title": str(episode.get("title") or ""),
                "relation": str(selected.get("relation") or ""),
                "cues": cue_snapshots.get(episode_id, selected.get("recall_cues", [])),
                "summary": str(
                    episode.get("narrative_summary")
                    or ""
                ),
            }
        )
    semantic = retrieval.get("semantic_recall")
    return {
        "revision": int(record.get("revision") or 0),
        "state": str(record.get("state") or ""),
        "units": units,
        "status": str(retrieval.get("query_recall") or ""),
        "memories": [
            item
            for item in retrieval.get("recall_memories") or []
            if isinstance(item, dict)
        ],
        "reflections": [
            item
            for item in retrieval.get("reflection_memories") or []
            if isinstance(item, dict)
        ],
        "episodes": episodes,
        "topics": topics,
        "semantic": semantic if isinstance(semantic, dict) else {},
    }


@web.middleware
async def _headers(
    request: web.Request, handler: web.RequestHandler
) -> web.StreamResponse:
    response = await handler(request)
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: blob:; "
        "style-src 'self'; script-src 'self'; connect-src 'self'; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
    )
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def create_dashboard_app(
    store: Store,
    *,
    token: str = "",
    balance_provider: BalanceProvider | None = None,
    settings: DashboardSettings,
    configuration=None,
    runtime=None,
) -> web.Application:
    app = web.Application(middlewares=[_auth, _headers], client_max_size=6 * 1024 * 1024)
    app[DASHBOARD_TOKEN] = token
    app[BALANCE_PROVIDER] = balance_provider
    if configuration is not None and runtime is not None:
        from .configuration import register_configuration_routes

        register_configuration_routes(app, configuration, runtime)
        from .backup_routes import register_backup_routes
        register_backup_routes(app, store, configuration, runtime)
    if runtime is not None:
        from .chat import register_chat_routes
        register_chat_routes(app, store, runtime)
    workspace = store._workspace

    async def index(_request: web.Request) -> web.Response:
        page = ASSET_ROOT.joinpath("index.html")
        if not page.is_file():
            raise web.HTTPServiceUnavailable(text="dashboard frontend is not built")
        return web.Response(
            body=page.read_bytes(),
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-cache"},
        )

    async def asset(request: web.Request) -> web.Response:
        name = request.match_info["path"]
        parts = name.split("/")
        if any(
            not part or part in {".", ".."} or "\\" in part or ":" in part
            or part.endswith((".", " ")) or any(ord(c) < 32 for c in part)
            for part in parts
        ):
            raise web.HTTPNotFound()
        root = ASSET_ROOT.joinpath("assets")
        resource = root
        try:
            for part in parts:
                # Exact directory entries avoid Windows case folding and 8.3 aliases.
                resource = next(
                    (child for child in resource.iterdir() if child.name == part), None
                )
                if resource is None:
                    raise web.HTTPNotFound()
                if isinstance(resource, Path) and not resource.resolve().is_relative_to(
                    root.resolve()
                ):
                    raise web.HTTPNotFound()
            if not resource.is_file():
                raise web.HTTPNotFound()
        except (OSError, ValueError, RuntimeError):
            raise web.HTTPNotFound() from None
        content_type, _ = mimetypes.guess_type(name)
        return web.Response(
            body=resource.read_bytes(),
            content_type=content_type or "application/octet-stream",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    async def root_static(request: web.Request) -> web.Response:
        spec = _ROOT_STATIC.get(request.match_info["name"])
        if spec is None:
            raise web.HTTPNotFound()
        filename, content_type = spec
        resource = ASSET_ROOT.joinpath(filename)
        if not resource.is_file():
            raise web.HTTPNotFound()
        return web.Response(
            body=resource.read_bytes(),
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=3600"},
        )

    async def health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "version": momoi_version(),
                "timezone": getattr(store.timezone, "key", str(store.timezone)),
            }
        )

    async def issue_token(request: web.Request) -> web.Response:
        secret = str(request.app[DASHBOARD_TOKEN] or "")
        payload = await _json_body(request)
        provided = str(payload.get("token") or "").strip()
        if not _token_matches(provided, secret):
            raise web.HTTPUnauthorized(
                text="unauthorized",
                headers={"WWW-Authenticate": 'Bearer realm="momoi-dashboard"'},
            )
        return web.json_response(
            {
                "token": issue_dashboard_jwt(secret),
                "token_type": "Bearer",
                "expires_in": JWT_TTL_SECONDS,
            }
        )

    async def current_state(request: web.Request) -> web.Response:
        return web.json_response(store.dashboard_current_state())

    async def overview(request: web.Request) -> web.Response:
        plugin = request.app[BALANCE_PROVIDER]
        store.set_usage_accounting(plugin.accounting if plugin is not None else None)
        data = store.dashboard_overview()
        if configuration is not None:
            data["affinity"]["enabled"] = configuration.read_app().get("affinity", {}).get("enabled", False) is True
        else:
            config = getattr(getattr(runtime, "daemon", None), "config", None)
            data["affinity"]["enabled"] = bool(getattr(config, "affinity_enabled", False))
        data["budget"] = runtime.budget_status() if runtime is not None and hasattr(runtime, "budget_status") else {"enabled": False}
        if plugin is not None:
            try:
                data["balance"] = await plugin.balance()
            except Exception as error:
                log_event(
                    logging.getLogger(__name__),
                    logging.WARNING,
                    "balance_query_failed",
                    category=error_category(error),
                    error_type=type(error).__name__,
                )
                data["balance"] = {
                    "source": "unavailable",
                    "currency": "CNY",
                    "is_available": False,
                    "total_balance": "0",
                }
        else:
            data["balance"] = {
                "source": "unavailable",
                "currency": "CNY",
                "is_available": False,
                "total_balance": "0",
            }
        return web.json_response(data)

    async def usage(request: web.Request) -> web.Response:
        plugin = request.app[BALANCE_PROVIDER]
        store.set_usage_accounting(plugin.accounting if plugin is not None else None)
        if "date" in request.query:
            try:
                return web.json_response(
                    store.dashboard_hourly_usage(request.query["date"])
                )
            except (ValueError, OverflowError):
                raise web.HTTPBadRequest(text="date must be a valid YYYY-MM-DD")
        days = _bounded_int(request, "days", 30, 1, 366)
        return web.json_response(store.dashboard_usage(days=days))

    async def request_metrics(request: web.Request) -> web.Response:
        plugin = request.app[BALANCE_PROVIDER]
        store.set_usage_accounting(plugin.accounting if plugin is not None else None)
        return web.json_response(store.dashboard_request_metrics(
            hours=_bounded_int(request, "hours", 24, 1, 168),
            limit=_bounded_int(request, "limit", 50, 1, 100),
            before=_bounded_int(request, "before", 0, 0, 2**63-1) or None,
            stage=request.query.get("stage", ""), model=request.query.get("model", ""),
        ))

    async def thinking(request: web.Request) -> web.Response:
        try:
            return web.json_response(
                store.dashboard_thinking(
                    month=str(request.query.get("month") or ""),
                    limit=_bounded_int(request, "limit", 64, 1, 200),
                    cursor=_bounded_int(request, "cursor", 0, 0, 100_000),
                )
            )
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None

    async def thinking_turn(request: web.Request) -> web.Response:
        turn_id = request.match_info["turn_id"]
        call_id = str(request.query.get("call_id") or "").strip()
        item = (
            store.read_thinking(turn_id, call_id)
            if call_id else store.dashboard_thinking_detail(turn_id)
        )
        turn_id = str(item.get("turn_id") or turn_id)
        if not item.get("ok"):
            raise web.HTTPNotFound(text="thinking not found")
        payload = {
            "ok": True,
            "items": item.get("calls") or [],
            "count": item.get("count") or 0,
            "flow": item.get("flow") or {},
        }
        episode = store.episodes_for_turns([turn_id]).get(turn_id)
        if episode:
            payload.update(episode)
        recall = _dashboard_recall(store, turn_id)
        if recall is not None:
            payload["recall"] = recall
        return web.json_response(payload)

    async def thinking_call(request: web.Request) -> web.Response:
        item = store.read_thinking("", request.match_info["call_id"])
        if not item.get("ok"):
            raise web.HTTPNotFound(text="thinking not found")
        calls = item.get("calls") or []
        if not calls:
            raise web.HTTPNotFound(text="thinking not found")
        store.enrich_thinking_calls(calls)
        return web.json_response({"ok": True, "item": calls[0]})

    async def conversations(request: web.Request) -> web.Response:
        limit = _bounded_int(request, "limit", 64, 1, 200)
        return web.json_response({"items": store.list_dashboard_conversations(limit)})

    async def episode_conversation(request: web.Request) -> web.Response:
        token_budget = _bounded_int(request, "token_budget", 100_000, 1_000, 250_000)
        before = request.query.get("before_ordinal")
        try:
            before_ordinal = int(before) if before else None
        except ValueError:
            raise web.HTTPBadRequest(text="invalid before_ordinal") from None
        item = store.conversation_episode(
            request.match_info["record_id"],
            token_budget,
            before_ordinal=before_ordinal,
        )
        if item is None:
            raise web.HTTPNotFound(text="conversation not found")
        item["messages"] = store.dashboard_message_timeline(item["messages"])
        item["record_type"] = "episode"
        return web.json_response(item)

    async def edit_episode_triggers(request: web.Request) -> web.Response:
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {"triggers"}:
                raise ValueError("expected triggers")
            config = (getattr(runtime, "last_config", None) or getattr(runtime, "active_config", None)) if runtime else None
            item = store.set_episode_triggers(request.match_info["record_id"], body["triggers"],
                                              blacklist=getattr(config, "trigger_blacklist", ()))
        except (ValueError, TypeError) as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        except KeyError:
            raise web.HTTPNotFound(text="conversation not found") from None
        return web.json_response({"triggers": item["triggers"]})

    async def turn_conversation(request: web.Request) -> web.Response:
        item = store.dashboard_conversation_turn(request.match_info["record_id"])
        if item is None:
            raise web.HTTPNotFound(text="conversation not found")
        item["messages"] = store.dashboard_message_timeline(item["messages"])
        return web.json_response(item)

    async def reflection_candidates(request: web.Request) -> web.Response:
        return web.json_response({'items': store.reflection_candidates()})

    async def change_reflection_candidate(request: web.Request) -> web.Response:
        payload = await _json_body(request)
        editing = request.method == 'PATCH'
        expected = {'revision', 'content'} if editing else {'revision'}
        if set(payload) != expected or type(payload.get('revision')) is not int:
            raise web.HTTPBadRequest(text='revision is required')
        try:
            identifier = int(request.match_info['candidate_id'])
        except ValueError:
            raise web.HTTPBadRequest(text='invalid candidate id') from None
        if editing and (not isinstance(payload['content'], str) or not 1 <= len(payload['content'].strip()) <= 1000):
            raise web.HTTPBadRequest(text='content must contain between 1 and 1000 characters')
        try:
            result = store.change_reflection_candidate(
                identifier, payload['revision'], content=payload.get('content'),
                delete=request.method == 'DELETE', admit=request.method == 'POST',
            )
        except LookupError:
            raise web.HTTPNotFound(text='candidate not found') from None
        except ValueError as error:
            raise web.HTTPConflict(text=str(error)) from None
        return web.json_response(result)

    async def reflections(request: web.Request) -> web.Response:
        return web.json_response(
            store.list_reflections(
                _bounded_int(request, "limit", 14, 1, 90),
                before=_optional_local_date(request, "cursor"),
                local_date=_optional_local_date(request, "date"),
            )
        )

    async def update_reflection(request: web.Request) -> web.Response:
        local_date = request.match_info["local_date"]
        payload = await _json_body(request)
        if set(payload) != {"summary"} or not isinstance(payload["summary"], str):
            raise web.HTTPBadRequest(text="summary must be a string")
        try:
            summary = store.update_reflection_summary(local_date, payload["summary"])
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if summary is None:
            raise web.HTTPNotFound(text="completed reflection not found")
        return web.json_response({"summary": summary})

    async def reflection_memories(request: web.Request) -> web.Response:
        return web.json_response({"items": store.list_reflection_memories()})

    async def update_reflection_memory(request: web.Request) -> web.Response:
        try:
            memory_id = int(request.match_info["memory_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="invalid memory id") from None
        payload = await _json_body(request)
        if set(payload) != {"content"} or not isinstance(payload["content"], str):
            raise web.HTTPBadRequest(text="content must be a string")
        try:
            item = store.update_reflection_memory_content(memory_id, payload["content"])
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if item is None:
            raise web.HTTPNotFound(text="reflection memory not found")
        return web.json_response(item)

    async def delete_reflection_memory(request: web.Request) -> web.Response:
        try:
            memory_id = int(request.match_info["memory_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="invalid memory id") from None
        if not store.delete_reflection_memory(memory_id):
            raise web.HTTPNotFound(text="reflection memory not found")
        return web.json_response({"ok": True})

    def sync_memory_budget():
        config = (getattr(runtime, 'last_config', None) or getattr(runtime, 'active_config', None)) if runtime else None
        if config is not None:
            store.memories.repository.always_token_budget = config.memory.always_token_budget

    async def memories(request: web.Request) -> web.Response:
        limit = _bounded_int(request, "limit", 200, 1, 500)
        return web.json_response({"items": store.list_memories(limit)})

    async def memory_access(request: web.Request) -> web.Response:
        return web.json_response(store.memory_access_summary())

    async def memory_activation_suggestions(request: web.Request) -> web.Response:
        sync_memory_budget()
        return web.json_response(store.memory_activation_suggestions())

    async def review_memory_activation(request: web.Request) -> web.Response:
        sync_memory_budget()
        payload = await _json_body(request)
        if set(payload) - {'approve', 'demote_ids'} or type(payload.get('approve')) is not bool:
            raise web.HTTPBadRequest(text='approve must be boolean')
        try:
            result = store.review_memory_activation_suggestion(
                int(request.match_info['suggestion_id']), approve=payload['approve'],
                demote_ids=payload.get('demote_ids', []))
        except LookupError:
            raise web.HTTPNotFound(text='suggestion not found') from None
        except (ValueError, TypeError) as error:
            raise web.HTTPConflict(text=str(error)) from None
        return web.json_response(result)

    async def memory_verifications(request: web.Request) -> web.Response:
        return web.json_response(store.memory_verification_reviews())

    async def keep_verified_memory(request: web.Request) -> web.Response:
        try:
            return web.json_response(store.keep_verified_memory(int(request.match_info['verification_id'])))
        except ValueError:
            raise web.HTTPBadRequest(text='invalid verification id') from None
        except LookupError:
            raise web.HTTPNotFound(text='verification not found') from None

    async def update_memory(request: web.Request) -> web.Response:
        sync_memory_budget()
        try:
            memory_id = int(request.match_info["memory_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="invalid memory id") from None
        payload = await _json_body(request)
        if not payload or set(payload) - {'content', 'triggers', 'activation'}:
            raise web.HTTPBadRequest(text="content, triggers or activation is required")
        if 'content' in payload and not isinstance(payload['content'], str):
            raise web.HTTPBadRequest(text="content must be a string")
        if 'activation' in payload and payload['activation'] not in ('always', 'recall'):
            raise web.HTTPBadRequest(text="activation must be 'always' or 'recall'")
        try:
            item = store.update_memory_content(memory_id, **payload)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if item is None:
            raise web.HTTPNotFound(text="memory not found")
        return web.json_response(item)

    async def delete_memory(request: web.Request) -> web.Response:
        try:
            memory_id = int(request.match_info["memory_id"])
        except ValueError:
            raise web.HTTPBadRequest(text="invalid memory id") from None
        reason = request.query.get("reason") or "Deleted from dashboard"
        try:
            forgotten = store.forget_memory_by_id(memory_id, reason)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if not forgotten:
            raise web.HTTPNotFound(text="memory not found")
        return web.json_response({"ok": True})

    async def goals(request: web.Request) -> web.Response:
        include_closed = request.query.get("all", "").lower() in {
            "1",
            "true",
            "yes",
        }
        return web.json_response(
            {"items": store.list_goals(include_closed=include_closed)}
        )

    async def update_goal(request: web.Request) -> web.Response:
        payload = await _json_body(request)
        fields = {
            name: str(payload[name])
            for name in (
                "title",
                "success_criteria",
                "next_action",
                "status",
                "waiting_for",
                "blocked_reason",
            )
            if name in payload
        }
        if not fields:
            raise web.HTTPBadRequest(text="no updatable fields provided")
        try:
            item = store.update_goal_owner(request.match_info["goal_id"], **fields)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if item is None:
            raise web.HTTPNotFound(text="goal not found")
        return web.json_response(item)

    async def delete_goal(request: web.Request) -> web.Response:
        reason = request.query.get("reason")
        if reason is None and request.can_read_body:
            try:
                payload = await request.json()
            except json.JSONDecodeError:
                payload = None
            if isinstance(payload, dict) and "reason" in payload:
                reason = str(payload["reason"])
        reason = reason or "Cancelled from dashboard"
        try:
            item = store.cancel_goal(request.match_info["goal_id"], reason)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if item is None:
            raise web.HTTPNotFound(text="goal not found")
        return web.json_response(item)

    async def prompts(_request: web.Request) -> web.Response:
        return web.json_response({"items": settings.prompts()})

    async def dashboard_settings(_request: web.Request) -> web.Response:
        return web.json_response({"prompts": settings.prompts(), "heartbeat_plan": settings.heartbeat_plan()})

    async def update_heartbeat_activities(request: web.Request) -> web.Response:
        payload = await _json_body(request)
        try:
            plan = settings.update_heartbeat_plan(payload)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        return web.json_response(plan)

    async def update_prompt(request: web.Request) -> web.Response:
        payload = await _json_body(request)
        content = payload.get("content")
        if not isinstance(content, str):
            raise web.HTTPBadRequest(text="content must be a string")
        try:
            item = settings.update(request.match_info["prompt_id"], content)
        except KeyError:
            raise web.HTTPNotFound(text="prompt not found") from None
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        return web.json_response(item)

    async def emotions(_request: web.Request) -> web.Response:
        items = [_public_emotion(item) for item in store.list_emotions()]
        return web.json_response({"items": items})

    async def emotion_asset(request: web.Request) -> web.StreamResponse:
        slug = request.match_info["slug"]
        if not valid_emotion_slug(slug):
            raise web.HTTPNotFound()
        item = store.emotion(slug)
        if item is None:
            raise web.HTTPNotFound()
        path = Path(str(item["path"]))
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(
            path,
            headers={"Cache-Control": "private, max-age=3600"},
        )

    async def _read_emotion_multipart(
        request: web.Request, *, require_file: bool
    ) -> tuple[str | None, str | None, Path | None]:
        reader = await request.multipart()
        slug: str | None = None
        description: str | None = None
        managed: Path | None = None
        async for part in reader:
            name = part.name or ""
            if name == "slug":
                slug = (await part.text()).strip()
            elif name == "description":
                description = (await part.text()).strip()
            elif name == "file":
                data = bytearray()
                while chunk := await part.read_chunk():
                    data.extend(chunk)
                    if len(data) > 5 * 1024 * 1024:
                        raise web.HTTPRequestEntityTooLarge(
                            max_size=5 * 1024 * 1024, actual_size=len(data)
                        )
                filename = part.filename or "emotion.bin"
                try:
                    managed = managed_emotion_bytes(workspace, bytes(data), filename)
                except ValueError as error:
                    raise web.HTTPBadRequest(text=str(error)) from None
        if require_file and managed is None:
            raise web.HTTPBadRequest(text="file is required")
        return slug, description, managed

    async def create_emotion(request: web.Request) -> web.Response:
        content_type = request.content_type or ""
        if "multipart/" not in content_type:
            raise web.HTTPBadRequest(text="multipart form required")
        slug, description, managed = await _read_emotion_multipart(
            request, require_file=True
        )
        if not slug or not valid_emotion_slug(slug):
            raise web.HTTPBadRequest(text="invalid slug")
        if not description:
            raise web.HTTPBadRequest(text="description is required")
        assert managed is not None
        previous = store.emotion(slug)
        try:
            item = store.add_emotion(slug, managed, description)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if previous and previous["path"] != item["path"]:
            remove_unreferenced_emotion_asset(store, str(previous["path"]), workspace)
        return web.json_response(_public_emotion(item), status=201)

    async def import_emotions(request: web.Request) -> web.Response:
        if "multipart/" not in (request.content_type or ""):
            raise web.HTTPBadRequest(text="multipart form required")
        limit = 50 * 1024 * 1024
        data: bytearray | None = None
        reader = await request.multipart()
        async for part in reader:
            if part.name != "file":
                continue
            data = bytearray()
            while chunk := await part.read_chunk():
                data.extend(chunk)
                if len(data) > limit:
                    raise web.HTTPRequestEntityTooLarge(max_size=limit, actual_size=len(data))
        if not data:
            raise web.HTTPBadRequest(text="file is required")
        try:
            entries, skipped = read_emotion_archive(bytes(data))
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        imported: list[dict[str, object]] = []
        for name, slug, description, content in entries:
            previous = store.emotion(slug)
            try:
                managed = managed_emotion_bytes(workspace, content, name)
                item = store.add_emotion(slug, managed, description)
            except ValueError as error:
                skipped.append({"name": name, "reason": str(error)})
                continue
            if previous and previous["path"] != item["path"]:
                remove_unreferenced_emotion_asset(store, str(previous["path"]), workspace)
            public = _public_emotion(item)
            public["replaced"] = previous is not None
            imported.append(public)
        return web.json_response({"imported": imported, "skipped": skipped})

    async def update_emotion(request: web.Request) -> web.Response:
        slug = request.match_info["slug"]
        if not valid_emotion_slug(slug):
            raise web.HTTPNotFound()
        existing = store.emotion(slug)
        if existing is None:
            raise web.HTTPNotFound(text="emotion not found")
        content_type = request.content_type or ""
        description: str | None = None
        managed: Path | None = None
        if "multipart/" in content_type:
            _, description, managed = await _read_emotion_multipart(
                request, require_file=False
            )
        else:
            payload = await _json_body(request)
            if "description" in payload:
                description = str(payload["description"]).strip()
        if description is None and managed is None:
            raise web.HTTPBadRequest(text="description or file is required")
        path = managed if managed is not None else Path(str(existing["path"]))
        desc = description if description is not None else str(existing["description"])
        try:
            item = store.add_emotion(slug, path, desc)
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error)) from None
        if managed is not None and existing["path"] != item["path"]:
            remove_unreferenced_emotion_asset(store, str(existing["path"]), workspace)
        return web.json_response(_public_emotion(item))

    async def delete_emotion(request: web.Request) -> web.Response:
        slug = request.match_info["slug"]
        if not valid_emotion_slug(slug):
            raise web.HTTPNotFound()
        item = store.emotion(slug)
        if item is None:
            raise web.HTTPNotFound(text="emotion not found")
        referenced = store.emotion_path_referenced(str(item["path"]), exclude_slug=slug)
        if not store.delete_emotion(slug):
            raise web.HTTPNotFound(text="emotion not found")
        if not referenced:
            remove_unreferenced_emotion_asset(store, str(item["path"]), workspace)
        return web.json_response({"ok": True})

    app.router.add_get("/", index)
    app.router.add_get("/assets/{path:.+}", asset)
    app.router.add_get(
        "/{name:" + "|".join(re.escape(name) for name in _ROOT_STATIC) + "}",
        root_static,
    )
    app.router.add_post("/api/auth/token", issue_token)
    app.router.add_get("/api/health", health)
    app.router.add_get("/api/overview", overview)
    app.router.add_get("/api/current-state", current_state)
    app.router.add_get("/api/usage", usage)
    app.router.add_get("/api/metrics/requests", request_metrics)
    app.router.add_get("/api/thinking", thinking)
    app.router.add_get("/api/thinking/calls/{call_id}", thinking_call)
    app.router.add_get("/api/thinking/{turn_id}", thinking_turn)
    app.router.add_patch("/api/conversations/episode/{record_id}/triggers", edit_episode_triggers)
    app.router.add_get("/api/conversations", conversations)
    app.router.add_get("/api/conversations/episode/{record_id}", episode_conversation)
    app.router.add_get("/api/conversations/turn/{record_id}", turn_conversation)
    app.router.add_get('/api/memory-activation-suggestions', memory_activation_suggestions)
    app.router.add_get('/api/memory-verifications', memory_verifications)
    app.router.add_post('/api/memory-verifications/{verification_id}/keep', keep_verified_memory)
    app.router.add_post('/api/memory-activation-suggestions/{suggestion_id}/review', review_memory_activation)
    app.router.add_get('/api/reflection-candidates', reflection_candidates)
    app.router.add_patch('/api/reflection-candidates/{candidate_id}', change_reflection_candidate)
    app.router.add_delete('/api/reflection-candidates/{candidate_id}', change_reflection_candidate)
    app.router.add_post('/api/reflection-candidates/{candidate_id}/admit', change_reflection_candidate)
    app.router.add_get("/api/reflections", reflections)
    app.router.add_patch("/api/reflections/{local_date}", update_reflection)
    app.router.add_get("/api/reflection-memories", reflection_memories)
    app.router.add_patch("/api/reflection-memories/{memory_id}", update_reflection_memory)
    app.router.add_delete("/api/reflection-memories/{memory_id}", delete_reflection_memory)
    app.router.add_get("/api/memories", memories)
    app.router.add_get("/api/memory-access", memory_access)
    app.router.add_patch("/api/memories/{memory_id}", update_memory)
    app.router.add_delete("/api/memories/{memory_id}", delete_memory)
    app.router.add_get("/api/goals", goals)
    app.router.add_patch("/api/goals/{goal_id}", update_goal)
    app.router.add_delete("/api/goals/{goal_id}", delete_goal)
    app.router.add_get("/api/settings", dashboard_settings)
    app.router.add_get("/api/settings/prompts", prompts)
    app.router.add_put("/api/settings/prompts/{prompt_id}", update_prompt)
    app.router.add_put("/api/settings/heartbeat-activities", update_heartbeat_activities)
    app.router.add_get("/api/emotions", emotions)
    app.router.add_post("/api/emotions", create_emotion)
    app.router.add_post("/api/emotions/import", import_emotions)
    app.router.add_patch("/api/emotions/{slug}", update_emotion)
    app.router.add_delete("/api/emotions/{slug}", delete_emotion)
    app.router.add_get("/api/emotions/{slug}/asset", emotion_asset)
    return app
