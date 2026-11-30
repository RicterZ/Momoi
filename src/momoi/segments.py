"""Channel-neutral helpers for image segments carried in message payloads."""

import base64
import binascii
from collections.abc import Iterator, Sequence
import io
from typing import Any

from PIL import Image, ImageOps

# Keep both edges below common vision-model limits (Anthropic 8000 px, OpenAI/DeepSeek 8192 px).
MAX_IMAGE_DIMENSION = 7680


def visual_segments(segments: Sequence[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    for segment in segments:
        if not isinstance(segment, dict):
            continue
        data = segment.get("data")
        if not isinstance(data, dict):
            continue
        if segment.get("type") == "image" and str(data.get("sub_type", "0")) != "1":
            yield data
        quoted = data.get("_quoted")
        if isinstance(quoted, dict):
            yield from visual_segments(quoted.get("segments") or [])
        for node in data.get("_forward") or []:
            if isinstance(node, dict):
                yield from visual_segments(node.get("segments") or [])


def fit_image_base64(
    media_type: str, data: str, *, max_dimension: int = MAX_IMAGE_DIMENSION
) -> tuple[str, str]:
    """Proportionally downscale base64 image bytes when either edge exceeds max_dimension."""
    try:
        raw = base64.b64decode(data, validate=True)
    except (ValueError, binascii.Error):
        return media_type, data
    if not raw:
        return media_type, data
    try:
        with Image.open(io.BytesIO(raw)) as opened:
            width, height = opened.size
            if max(width, height) <= max_dimension:
                return media_type, data
            image = ImageOps.exif_transpose(opened)
            width, height = image.size
            scale = max_dimension / max(width, height)
            new_size = (max(1, round(width * scale)), max(1, round(height * scale)))
            resized = image.resize(new_size, Image.Resampling.LANCZOS)
            out = io.BytesIO()
            if media_type == "image/jpeg":
                if resized.mode != "RGB":
                    resized = resized.convert("RGB")
                resized.save(out, format="JPEG", quality=85, optimize=True)
                out_media_type = "image/jpeg"
            elif media_type == "image/webp":
                if resized.mode not in {"RGB", "RGBA"}:
                    resized = resized.convert("RGBA" if "A" in resized.mode else "RGB")
                resized.save(out, format="WEBP", quality=85)
                out_media_type = "image/webp"
            else:
                resized.save(out, format="PNG", optimize=True)
                out_media_type = "image/png"
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        return media_type, data
    return out_media_type, base64.b64encode(out.getvalue()).decode("ascii")


def image_block(media_type: str, data: str) -> dict[str, Any]:
    media_type, data = fit_image_base64(media_type, data)
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}
