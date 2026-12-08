"""Serves a conversation's rendered images (app/utils/image_store.py).

The transcript names an image by this URL instead of carrying its bytes.
Ids are validated by the store, which opens files only inside
``<ZIYA_HOME>/chat_images/<conversation>/``.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from app.utils import image_store

router = APIRouter(prefix="/api/chat-images", tags=["chat-images"])

_SERVED_TYPES = frozenset({
    "image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml"})


@router.get("/{conversation_id}/{image_id}")
def get_chat_image(
    conversation_id: str, image_id: str,
    size: str = Query("view", pattern="^(view|full)$"),
) -> Response:
    # A plain def: file read and decryption run on a worker thread.
    got = image_store.read(conversation_id, image_id, size)
    if got is None:
        raise HTTPException(status_code=404, detail="Unknown image")
    body, media_type = got
    if media_type not in _SERVED_TYPES:
        media_type = "application/octet-stream"
    return Response(content=body, media_type=media_type, headers={
        # An image never changes under its id.
        "Cache-Control": "private, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
        # An SVG opened by its URL must not run script in this origin.
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
    })


__all__ = ["router"]
