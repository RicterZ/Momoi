import asyncio
import base64
import copy
import logging
import random
from time import monotonic

from ...channel import (
    AmbiguousSend, NotConnected, SendInterrupted, SendRejected, iter_segments, stored_image_ids,
)
from ...observability.events import TRACE, log_event
from ...observability.values import safe_preview
from ...policies import DaemonPolicy
from ...integrations.contracts.tts import TTSError

logger = logging.getLogger("momoi.runtime.daemon")
_DEFAULT_DAEMON_POLICY = DaemonPolicy()


def message_gap_bounds(
    text: str, policy: DaemonPolicy = _DEFAULT_DAEMON_POLICY
) -> tuple[float, float]:
    ratio = min(
        1.0,
        max(
            0.0,
            (len(text.strip()) - policy.message_gap_min_chars)
            / (policy.message_gap_saturation_chars - policy.message_gap_min_chars),
        ),
    )
    lower = policy.message_gap_min_seconds + 2 * ratio
    upper = lower + 1
    return lower, min(policy.message_gap_max_seconds, upper)


def _is_attachment(payload: dict | None) -> bool:
    if not payload or payload.get("emotion_slug"):
        return False
    if payload.get("action") == "forward":
        return True
    return any(segment.get("type") not in {"text", "reply", "at"} for segment in payload.get("segments") or [])


def materialize_stored_images(payload: dict, store) -> dict:
    """Resolve image-store references just before sending; the outbox keeps only ids."""
    if not stored_image_ids(payload):
        return payload
    payload = copy.deepcopy(payload)
    for segment in iter_segments(payload):
        data = segment.get("data") or {}
        if segment.get("type") != "image" or "image_id" not in data:
            continue
        stored = store.read_image_bytes(data["image_id"])
        if stored is None:
            raise SendRejected(f"image_not_found: {data['image_id']}")
        media_type, raw = stored
        segment["data"] = {
            **{key: value for key, value in data.items() if key != "image_id"},
            "file": "base64://" + base64.b64encode(raw).decode("ascii"),
            "media_type": media_type,
        }
    return payload


class OutboxWorker:
    async def _wait_outbox_gap(self, outbox_id: int, delay: float) -> None:
        deadline = monotonic() + delay
        while self.store.outbox_dispatchable(outbox_id):
            remaining = deadline - monotonic()
            if remaining <= 0:
                return
            self.outbox_changed.clear()
            try:
                await asyncio.wait_for(self.outbox_changed.wait(), timeout=remaining)
            except TimeoutError:
                return

    async def _outbox_worker(self, stop: asyncio.Event) -> None:
        previous_delivery: tuple[str, str] | None = None
        disconnected_since: dict[int, float] = {}
        abandoned_channels: set[str] = set()
        while not stop.is_set():
            self.outbox_changed.clear()
            rows = self.store.due_outbox()
            if not rows:
                try:
                    await asyncio.wait_for(self.outbox_changed.wait(), timeout=5)
                except TimeoutError:
                    pass
                continue
            for row in rows:
                try:
                    channel = self._channel_for(row.channel)
                except ValueError:
                    log_event(
                        logger,
                        logging.ERROR,
                        "outbox_failure",
                        stage="delivery",
                        turn_id=row.turn_id,
                        channel=row.channel,
                        outbox_id=row.id,
                        reason="channel_not_configured",
                    )
                    self.store.mark_not_dispatched(row.id, "ChannelNotConfigured")
                    continue
                delivery = (row.channel, row.turn_id)
                if delivery == previous_delivery and channel.name != "qq_call" and not _is_attachment(row.payload):
                    if (row.payload or {}).get("emotion_slug"):
                        delay = self.daemon_policy.emotion_gap_seconds
                    else:
                        delay = random.uniform(
                            *message_gap_bounds(row.text, self.daemon_policy)
                        )
                        if channel.name == "dashboard":
                            delay /= 2
                    log_event(
                        logger,
                        TRACE,
                        "outbox_delay",
                        stage="delivery",
                        turn_id=row.turn_id,
                        channel=channel.name,
                        outbox_id=row.id,
                        delay_ms=int(delay * 1000),
                    )
                    typing = getattr(channel, "set_typing", None) if row.kind == "text" and delay > 0 else None
                    if callable(typing):
                        await typing(True)
                    try:
                        await self._wait_outbox_gap(row.id, delay)
                    finally:
                        if callable(typing):
                            await typing(False)
                if not self.store.outbox_dispatchable(row.id):
                    continue
                check = getattr(channel, "context_valid", None)
                if callable(check) and not check((row.payload or {}).get("delivery_context")):
                    self.store.mark_failed(row.id, "Call ended or reply superseded")
                    continue
                audio = None
                if row.kind == "voice":
                    try:
                        if not callable(getattr(channel, "send_voice", None)):
                            raise TTSError("voice_not_supported")
                        provider = self.bubble_delivery.phone_prefetch.get(row.turn_id, self.bubble_delivery.tts_provider)
                        if provider is None:
                            raise TTSError("tts_not_configured")
                        audio = self.bubble_delivery.voice_audio.get((row.turn_id, row.text))
                        streaming = callable(getattr(channel, "send_call_stream", None)) and callable(getattr(provider, "stream_pcm", None))
                        if audio is None and not streaming:
                            audio = await provider.synthesize(row.text)
                    except TTSError as error:
                        if self.store.mark_sending(row.id):
                            self.store.mark_failed(row.id, str(error))
                        log_event(
                            logger, logging.WARNING, "voice_synthesis_failure",
                            stage="delivery", turn_id=row.turn_id, channel=channel.name,
                            outbox_id=row.id, error_type=type(error).__name__, reason=str(error),
                        )
                        continue
                # Synthesis may take time; respect messages cancelled during it.
                if stop.is_set():
                    return
                if not self.store.mark_sending(row.id):
                    continue
                attempt = row.attempts + 1
                send_started = monotonic()
                native_message_id = None
                try:
                    log_event(
                        logger,
                        TRACE,
                        "outbox_send",
                        stage="delivery",
                        turn_id=row.turn_id,
                        channel=channel.name,
                        outbox_id=row.id,
                        attempt=attempt,
                        kind=row.kind,
                        content=safe_preview(row.text, 500),
                    )
                    if row.kind == "voice":
                        if streaming:
                            await channel.send_call_stream(provider, row.text, (row.payload or {}).get("delivery_context", {}), str(row.id))
                        elif callable(getattr(channel, "send_call_voice", None)):
                            await channel.send_call_voice(audio, (row.payload or {}).get("delivery_context", {}), str(row.id))
                        else:
                            native_message_id = await channel.send_voice(audio)
                    else:
                        payload = row.payload
                        if row.text.startswith("emotion://") and payload is not None:
                            payload = {**payload, "emotion_slug": row.text[len("emotion://"):]}
                        if payload is not None:
                            payload = materialize_stored_images(payload, self.store)
                        native_message_id = await channel.send_message(
                            payload
                            or {
                                "action": "message",
                                "segments": [{"type": "text", "data": {"text": row.text}}],
                            }
                        )
                except NotConnected as error:
                    first_failure = disconnected_since.setdefault(row.id, send_started)
                    give_up = self.daemon_policy.delivery_disconnect_give_up_seconds
                    if row.channel in abandoned_channels or monotonic() - first_failure >= give_up:
                        disconnected_since.pop(row.id, None)
                        self.store.mark_failed(row.id, "NotConnected retry limit exceeded")
                        if row.channel not in abandoned_channels:
                            abandoned_channels.add(row.channel)
                            self.store.record_delivery_abandoned(row.channel, row.id, row.text)
                        log_event(
                            logger,
                            logging.WARNING,
                            "outbox_abandoned",
                            stage="delivery",
                            turn_id=row.turn_id,
                            channel=channel.name,
                            outbox_id=row.id,
                            attempt=attempt,
                            error_type=type(error).__name__,
                        )
                        continue
                    self.store.mark_not_dispatched(row.id, type(error).__name__)
                    log_event(
                        logger,
                        logging.WARNING,
                        "outbox_retry",
                        stage="delivery",
                        turn_id=row.turn_id,
                        channel=channel.name,
                        outbox_id=row.id,
                        attempt=attempt,
                        error_type=type(error).__name__,
                        duration_ms=int((monotonic() - send_started) * 1000),
                    )
                    continue
                except AmbiguousSend as error:
                    self.store.mark_ambiguous(row.id, attempt, type(error).__name__)
                    log_event(
                        logger,
                        logging.WARNING,
                        "outbox_ambiguous",
                        stage="delivery",
                        turn_id=row.turn_id,
                        channel=channel.name,
                        outbox_id=row.id,
                        attempt=attempt,
                        error_type=type(error).__name__,
                        duration_ms=int((monotonic() - send_started) * 1000),
                    )
                except SendInterrupted as error:
                    if row.kind == "voice":
                        self.bubble_delivery.voice_audio.pop((row.turn_id, row.text), None)
                    self.store.mark_failed(row.id, str(error))
                    log_event(logger, logging.INFO, "outbox_interrupted", stage="delivery",
                              turn_id=row.turn_id, channel=channel.name, outbox_id=row.id,
                              attempt=attempt, reason=str(error),
                              duration_ms=int((monotonic() - send_started) * 1000))
                except SendRejected as error:
                    if row.kind == "voice":
                        self.bubble_delivery.voice_audio.pop((row.turn_id, row.text), None)
                    self.store.mark_failed(row.id, str(error))
                    log_event(
                        logger,
                        logging.WARNING,
                        "outbox_failure",
                        stage="delivery",
                        turn_id=row.turn_id,
                        channel=channel.name,
                        outbox_id=row.id,
                        attempt=attempt,
                        error_type=type(error).__name__,
                        reason=safe_preview(str(error), 300),
                        duration_ms=int((monotonic() - send_started) * 1000),
                    )
                except Exception as error:
                    if row.kind == "voice":
                        self.bubble_delivery.voice_audio.pop((row.turn_id, row.text), None)
                    self.store.mark_ambiguous(row.id, attempt, type(error).__name__, retry=False)
                    log_event(
                        logger, logging.ERROR, "outbox_unexpected_send_error",
                        stage="delivery", turn_id=row.turn_id, channel=channel.name,
                        outbox_id=row.id, attempt=attempt, error_type=type(error).__name__,
                        exc_info=True,
                    )
                else:
                    if row.kind == "voice":
                        self.bubble_delivery.voice_audio.pop((row.turn_id, row.text), None)
                    if isinstance(native_message_id, str) and native_message_id:
                        self.store.record_delivery_receipt(row.id, native_message_id)
                    self.store.mark_sent(row.id)
                    disconnected_since.pop(row.id, None)
                    abandoned_channels.discard(row.channel)
                    previous_delivery = delivery
                    log_event(
                        logger,
                        logging.DEBUG,
                        "outbox_sent",
                        stage="delivery",
                        turn_id=row.turn_id,
                        channel=channel.name,
                        outbox_id=row.id,
                        attempt=attempt,
                        duration_ms=int((monotonic() - send_started) * 1000),
                    )
