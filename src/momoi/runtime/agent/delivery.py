import asyncio
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from ...channel import (
    MEDIA_TYPES, Channel, ChannelMessage, iter_segments, normalize_channel_message,
    render_channel_message,
)
from ...integrations.contracts.tts import AudioOutput, TTSError, TTSProvider
from ...storage.delivery.emotions import EMOTION_PREFIX, emotion_slug
from ...storage.delivery.actions import QQ_POKE_MARKER
from ...observability.events import log_event
from ...models import ToolCall
from ..parsing import parse_bubbles

SIMILAR_BUBBLES_THRESHOLD = 0.75
logger = logging.getLogger("momoi.runtime.turns")


def latest_delivery_context(events: list[Any] | None, channel_name: str) -> dict | None:
    return next((event.delivery_context for event in reversed(events or [])
                 if event.channel == channel_name and event.delivery_context
                 and not event.delivery_context.get("channel_notice")), None)


def _bubble_text(bubbles: list[ChannelMessage]) -> str:
    rendered = [
        bubble
        if isinstance(bubble, str)
        else render_channel_message(normalize_channel_message(bubble))
        for bubble in bubbles
    ]
    text = unicodedata.normalize("NFKC", "\n".join(rendered)).casefold()
    return re.sub(r"[^\w]+", "", text)


class DeliveryPolicy:
    """Validates owner-visible delivery without performing channel I/O."""

    def __init__(self, config: Any, store: Any):
        self.config = config
        self.store = store

    @staticmethod
    def similarity(
        previous: list[ChannelMessage], current: list[ChannelMessage]
    ) -> float:
        previous_text = _bubble_text(previous)
        current_text = _bubble_text(current)
        if not previous_text or not current_text:
            return 0.0
        return SequenceMatcher(
            None, previous_text, current_text, autojunk=False
        ).ratio()

    def heartbeat_contact_error(
        self, owner_event_revision: int
    ) -> str | None:
        snapshot = self.store.heartbeat_conversation_snapshot()
        if int(snapshot["owner_event_revision"]) != owner_event_revision:
            return "heartbeat_superseded_by_owner_update"
        if snapshot["owner_busy"]:
            return "heartbeat_contact_unavailable"
        window = self.store.heartbeat_contact_window(
            self.config.notifications,
        )
        return None if window["allowed"] else "heartbeat_contact_unavailable"

    def validate_emotions(self, messages: list[ChannelMessage]) -> str | None:
        for message in messages:
            rendered = message if isinstance(message, str) else render_channel_message(normalize_channel_message(message))
            if QQ_POKE_MARKER in rendered and message != QQ_POKE_MARKER:
                return "poke_directive_must_be_a_standalone_bubble"
            if not isinstance(message, str):
                if EMOTION_PREFIX in render_channel_message(
                    normalize_channel_message(message)
                ):
                    return "emotion_directive_must_be_a_standalone_bubble"
                continue
            if EMOTION_PREFIX not in message:
                continue
            slug = emotion_slug(message)
            if slug is None:
                return "emotion_directive_must_be_a_standalone_bubble"
            if self.store.emotion(slug) is None:
                return "unknown_emotion_slug"
        return None

    def validate_media(self, messages: list[ChannelMessage]) -> str | None:
        """Reject attachments that cannot be delivered before any words are queued."""
        for message in messages:
            if isinstance(message, str):
                continue
            for segment in iter_segments(normalize_channel_message(message)):
                if segment.get("type") not in MEDIA_TYPES:
                    continue
                data = segment.get("data") or {}
                if "image_id" in data:
                    if not self.store.has_image(data["image_id"]):
                        return "unknown_image_id"
                    continue
                source = data.get("file")
                if (isinstance(source, str)
                        and not source.startswith(("http://", "https://", "base64://"))
                        and not Path(source.removeprefix("file://")).expanduser().is_file()):
                    return "media_file_not_found"
        return None


@dataclass(frozen=True)
class BubbleDeliveryResult:
    result: dict[str, object]
    bubbles: list[ChannelMessage] | None = None
    channel: str = ""


class BubbleDelivery:
    """Validate and persist one send_bubbles call without performing channel I/O."""

    def __init__(
        self,
        store: Any,
        channels: dict[str, Channel],
        policy: DeliveryPolicy,
        outbox_changed: Any,
        tts_provider: TTSProvider | None = None,
    ) -> None:
        self.store = store
        self.channels = channels
        self.policy = policy
        self.outbox_changed = outbox_changed
        self.tts_provider = tts_provider
        self.phone_prefetch = {}
        self.voice_audio: OrderedDict[tuple[str, str], AudioOutput] = OrderedDict()

    def _similar_to_previous(
        self,
        previous_tool_name: str | None,
        previous_bubbles: list[ChannelMessage] | None,
        previous_channel: str,
        channel_name: str,
        bubbles: list[ChannelMessage],
    ) -> float:
        return (
            self.policy.similarity(previous_bubbles, bubbles)
            if previous_tool_name in {"reply", "send_bubbles", "send_voice"}
            and previous_bubbles is not None
            and previous_channel == channel_name
            else 0.0
        )

    def _heartbeat_contact_error(
        self, heartbeat_turn: bool, heartbeat_owner_event_revision: int | None,
    ) -> str | None:
        if heartbeat_turn and heartbeat_owner_event_revision is not None:
            return self.policy.heartbeat_contact_error(heartbeat_owner_event_revision)
        return None

    async def prepare_voice(self, turn_id: str, text: str, channel: str) -> dict[str, object] | None:
        revision = self.store.owner_channel_revision(channel)
        started = time.monotonic()
        try:
            if self.tts_provider is None:
                raise TTSError("tts_not_configured")
            audio = await self.tts_provider.synthesize(text)
            log_event(logger, logging.INFO, "voice_synthesis_completed", turn_id=turn_id,
                      channel=channel, elapsed_ms=round((time.monotonic() - started) * 1000))
        except TTSError as error:
            log_event(
                logger, logging.WARNING, "voice_synthesis_failure",
                turn_id=turn_id, error_type=type(error).__name__, reason=str(error),
            )
            return {
                "ok": False, "error": "voice_synthesis_failed", "detail": str(error),
                "message": (
                    "语音合成失败，没有排队或发送语音。请改用 reply(mode=text) 发送文字；"
                    "本次回应不要再尝试语音，TTS 已处理重试。"
                ),
            }
        if self.store.owner_channel_revision(channel) != revision:
            return {"ok": False, "error": "superseded_by_owner_update",
                    "message": "语音合成期间收到用户新消息，本次语音未排队、未发送。请结合新消息决定是否重新回应。"}
        self.voice_audio[(turn_id, text)] = audio
        self.voice_audio.move_to_end((turn_id, text))
        # Bound memory for queued or subsequently cancelled messages. Evicted
        # audio can be synthesized again by the durable outbox, as on restart.
        while len(self.voice_audio) > 8:
            self.voice_audio.popitem(last=False)
        return None

    async def send_voice(
        self, text: str, *, tool_call_id: str, turn_id: str,
        delivery_channel: Channel,
        heartbeat_turn: bool,
        heartbeat_owner_event_revision: int | None,
        current_events: list[Any] | None = None,
        delivery_context: dict | None = None,
    ) -> BubbleDeliveryResult:
        """Speak a complete string; only the channel payload is audio."""
        def failure(error: str) -> BubbleDeliveryResult:
            return BubbleDeliveryResult({"ok": False, "error": error})

        if not isinstance(text, str) or not text.strip():
            return failure("invalid_voice_text")
        if QQ_POKE_MARKER in text:
            return failure("voice_cannot_include_poke")
        if EMOTION_PREFIX in text:
            return failure("voice_cannot_include_emotion")
        if not tool_call_id:
            return failure("missing_tool_call_id")
        if not callable(getattr(delivery_channel, "send_voice", None)):
            return failure("voice_not_supported")
        if self.tts_provider is None:
            return failure("tts_not_configured")

        call_check = getattr(delivery_channel, "context_valid", None)
        if callable(call_check) and not call_check(delivery_context):
            return failure("call_ended_or_superseded")
        error = self._heartbeat_contact_error(heartbeat_turn, heartbeat_owner_event_revision)
        if error:
            return failure(error)
        existing = self.store.progress_delivery(turn_id, tool_call_id)
        if existing is not None:
            if (existing["text"] != text or existing["target_channel"] != delivery_channel.name
                    or existing["kind"] != "voice"):
                return failure("tool_call_id_conflict")
            if existing["state"] in {"failed", "superseded"}:
                return BubbleDeliveryResult({
                    "ok": False, "error": "voice_delivery_failed",
                    "detail": str(existing["last_error"] or existing["state"]),
                    "message": "This voice message failed or was cancelled; do not report it as sent.",
                })
        else:
            streaming = callable(getattr(delivery_channel, "send_call_stream", None)) and callable(getattr(self.tts_provider, "stream_pcm", None))
            if not streaming:
                synthesis_error = await self.prepare_voice(turn_id, text, delivery_channel.name)
                if synthesis_error is not None:
                    return BubbleDeliveryResult(synthesis_error)
            error = self._heartbeat_contact_error(heartbeat_turn, heartbeat_owner_event_revision)
            if callable(call_check) and not call_check(delivery_context):
                error = "call_ended_or_superseded"
            if error:
                self.voice_audio.pop((turn_id, text), None)
                return failure(error)
            self.store.queue_progress(
                turn_id, tool_call_id, [text], delivery_channel.name, voice=True,
                **({"delivery_context": delivery_context} if delivery_context else {}),
            )
            self.outbox_changed.set()
        return BubbleDeliveryResult(
            {"ok": True, "state": "committed", "channel": delivery_channel.name, "bubbles": 1},
            bubbles=[text], channel=delivery_channel.name,
        )

    async def wait_reply(self, turn_id: str, tool_call_id: str, *, timeout: float = 120):
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            result = self.store.reply_delivery(turn_id, tool_call_id)
            if result is None:
                return {'ok': False, 'error': 'reply_delivery_missing', 'bubbles': []}
            if not result['pending']:
                return result
            if asyncio.get_running_loop().time() >= deadline:
                return {**result, 'ok': False, 'error': 'reply_delivery_timeout',
                        'message': 'Delivery is still pending or uncertain. Do not resend queued content.'}
            # Observe delivery without consuming the outbox worker's wake-up event.
            await asyncio.sleep(0.1)

    async def dispatch_voice(self, call: ToolCall, **context: Any) -> BubbleDeliveryResult:
        if set(call.arguments) != {"text"}:
            return BubbleDeliveryResult({"ok": False, "error": "invalid_voice_arguments"})
        text = call.arguments["text"]
        if (isinstance(text, str) and self._similar_to_previous(
                context.get("previous_tool_name"), context.get("previous_bubbles"),
                context.get("previous_channel"), context["delivery_channel"].name, [text],
        ) >= SIMILAR_BUBBLES_THRESHOLD):
            return BubbleDeliveryResult({"ok": False, "error": "similar_bubbles_already_sent"})
        return await self.send_voice(
            call.arguments["text"], tool_call_id=call.id,
            delivery_context=context.get("delivery_context"),
            **{key: context[key] for key in (
                "turn_id", "delivery_channel", "heartbeat_turn",
                "heartbeat_owner_event_revision",
            )},
        )

    def dispatch(
        self,
        call: ToolCall,
        *,
        turn_id: str,
        stage: str,
        round_number: int,
        delivery_channel: Channel,
        heartbeat_turn: bool,
        heartbeat_owner_event_revision: int | None,
        current_events: list[Any] | None = None,
        previous_tool_name: str | None,
        previous_bubbles: list[ChannelMessage] | None,
        previous_channel: str,
        allow_paragraphs: bool = False,
        start_index: int = 0,
    ) -> BubbleDeliveryResult:
        if not call.id:
            return BubbleDeliveryResult(
                {"ok": False, "error": "missing_tool_call_id"}
            )
        bubbles, error = parse_bubbles(call.arguments, allow_paragraphs=allow_paragraphs)
        if bubbles is not None:
            error = self.policy.validate_emotions(bubbles) or self.policy.validate_media(bubbles)
            if error is not None:
                bubbles = None
        if bubbles is None:
            return BubbleDeliveryResult({"ok": False, "error": error})
        contact_error = self._heartbeat_contact_error(heartbeat_turn, heartbeat_owner_event_revision)
        if contact_error is not None:
            return BubbleDeliveryResult({"ok": False, "error": contact_error})
        target = self.channels.get(
            str(call.arguments.get("channel") or delivery_channel.name)
        )
        if target is None:
            return BubbleDeliveryResult({"ok": False, "error": "invalid_channel"})
        if QQ_POKE_MARKER in bubbles and not callable(getattr(target, "poke_owner", None)):
            return BubbleDeliveryResult({"ok": False, "error": "poke_not_supported"})
        similarity = self._similar_to_previous(
            previous_tool_name, previous_bubbles, previous_channel, target.name, bubbles,
        )
        if similarity >= SIMILAR_BUBBLES_THRESHOLD:
            log_event(
                logger,
                logging.WARNING,
                "similar_send_bubbles_skipped",
                stage=stage,
                turn_id=turn_id,
                round=round_number,
                channel=target.name,
                tool_call_id=call.id,
                similarity=round(similarity, 3),
                threshold=SIMILAR_BUBBLES_THRESHOLD,
            )
            return BubbleDeliveryResult(
                {
                    "ok": False,
                    "error": "similar_bubbles_already_sent",
                    "message": (
                        "A very similar set of bubbles was already sent successfully. "
                        "Do not repeat it; continue the work or end the Turn."
                    ),
                }
            )
        delivery_context = latest_delivery_context(current_events, target.name)
        self.store.queue_progress(
            turn_id, call.id, bubbles, target.name,
            start_index=start_index,
            **({"delivery_context": delivery_context} if delivery_context else {}),
        )
        self.outbox_changed.set()
        return BubbleDeliveryResult(
            {
                "ok": True,
                "state": "committed",
                "channel": target.name,
                "bubbles": len(bubbles),
            },
            bubbles=bubbles,
            channel=target.name,
        )
