"""The copy of a tool's image that goes into the transcript.

A tool result with an image block (render_diagram, view_image, recall_image)
is shown in the chat as an ``<img>`` whose source is a base64 data URI, and
that URI is part of the assistant message's text.  At full size, a turn that
renders many large diagrams carried each one in its text: a flight report of
2026-12-07 showed one in-flight turn at 96.8 MB, growing by 6.2 and 3.4 MB
per render, and the browser tab died.

The model's copy and any file the tool saved are not touched.  Only the
transcript copy is bounded here.
"""
from __future__ import annotations

import base64
import io
from typing import Optional

from app.utils.logging_utils import logger

# Base64 characters an inline image may have.  Smaller images pass unchanged.
MAX_INLINE_CHARS = 400_000
# Longest edge, in pixels, of a scaled copy; reduced until the copy fits.
MAX_EDGE = 1600
MIN_EDGE = 400


def display_data_uri(media_type: str, data: str) -> Optional[str]:
    """The data URI to show for a base64 image.

    An image within ``MAX_INLINE_CHARS`` is returned as it is.  A larger one
    is scaled to fit ``MAX_EDGE`` and re-encoded as WebP (alpha kept).  None
    when it cannot be decoded or brought under the limit: the tool block is
    then shown without a picture.  Decoding is CPU work; call it off the
    event loop.
    """
    if len(data) <= MAX_INLINE_CHARS:
        return f"data:{media_type};base64,{data}"
    try:
        from PIL import Image
        with Image.open(io.BytesIO(base64.b64decode(data))) as src:
            src.load()
            image = src if src.mode in ("RGB", "RGBA") else src.convert("RGBA")
            edge = MAX_EDGE
            while True:
                small = image.copy()
                small.thumbnail((edge, edge))
                out = io.BytesIO()
                small.save(out, "WEBP", quality=80)
                encoded = base64.b64encode(out.getvalue()).decode("ascii")
                if len(encoded) <= MAX_INLINE_CHARS or edge <= MIN_EDGE:
                    break
                edge = int(edge * 0.75)
        if len(encoded) > MAX_INLINE_CHARS:
            return None
        return f"data:image/webp;base64,{encoded}"
    except Exception as e:  # noqa: BLE001 -- a picture must not fail the tool call
        logger.warning(f"display image: could not scale a {len(data)}-char image: {e}")
        return None
