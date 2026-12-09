"""Rendered images of a conversation, kept on disk and shown by reference.

A tool result with an image block (render_diagram, view_image, recall_image)
used to be written into the assistant message's text as a base64 data URI.
The text of one turn reached 102 MB and one stored message 77 MB with 311
images, and browser tabs holding such text died (flight reports of
2026-12-07).  The image is now saved here once and the transcript carries a
short URL (GET /api/chat-images/{conversation}/{id}).

Layout: ``<ZIYA_HOME>/chat_images/<conversation_id>/<id>.{json,full,view}``.
``full`` is the image as the tool returned it; ``view`` is a copy scaled to
VIEW_EDGE for the chat, written only when the original is large.  Files are
encrypted like chat records when encryption is on.

An id (``img-`` and 16 hex digits) is random and is also the handle
``recall_image`` takes.  A fork or a spawned child carries its parent's
transcript, so ``find`` looks in the asking conversation first and then in
every other one: whoever holds the transcript text holds the id.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logging_utils import logger

_CATEGORY = "conversation_data"
_ID_RE = re.compile(r"^img-[0-9a-f]{16}$")
SIZES = ("view", "full")

# An original at most this many bytes is shown as it is.
VIEW_PASSTHROUGH_BYTES = 300_000
# Longest edge of the scaled copy.
VIEW_EDGE = 1600
# Longest edge of the copy the model is given on later turns.
THUMB_EDGE = 400
# Per conversation; the oldest images go first.
MAX_IMAGES = 2000
MAX_BYTES = 1024 * 1024 * 1024


def is_image_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


def _root() -> Path:
    from app.utils.paths import get_ziya_home
    return get_ziya_home() / "chat_images"


def _dir(conversation_id: str) -> Path:
    from app.storage.base import contained_path
    return contained_path(_root(), conversation_id)


def url(conversation_id: str, image_id: str, size: str = "view") -> str:
    return f"/api/chat-images/{conversation_id}/{image_id}?size={size}"


def _write(path: Path, data: bytes) -> None:
    from app.utils.encryption import get_encryptor
    enc = get_encryptor()
    if enc.is_enabled(_CATEGORY):
        data = enc.encrypt(data, _CATEGORY)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _read(path: Path) -> Optional[bytes]:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    from app.utils.encryption import get_encryptor, is_encrypted
    if is_encrypted(raw):
        raw = get_encryptor().decrypt(raw)
    return raw


def _scaled(raw: bytes) -> Optional[bytes]:
    """A WebP copy within VIEW_EDGE, or None to show the original."""
    if len(raw) <= VIEW_PASSTHROUGH_BYTES:
        return None
    try:
        from PIL import Image
        with Image.open(io.BytesIO(raw)) as src:
            src.load()
            image = src if src.mode in ("RGB", "RGBA") else src.convert("RGBA")
            image = image.copy()
            image.thumbnail((VIEW_EDGE, VIEW_EDGE))
            out = io.BytesIO()
            image.save(out, "WEBP", quality=80)
        scaled = out.getvalue()
        return scaled if len(scaled) < len(raw) else None
    except Exception as e:  # noqa: BLE001 -- the original is shown instead
        logger.warning(f"chat image: could not scale a {len(raw)}-byte image: {e}")
        return None


def _evict(directory: Path) -> None:
    # One listing of the directory.  A glob per image made a save cost one
    # directory scan per image already there: 9.6 s for 1,500 images, on a
    # default-executor worker (stall reports of 2026-12-08).
    groups: Dict[str, List[Any]] = {}      # image id -> [meta mtime, bytes, paths]
    with os.scandir(directory) as entries:
        for entry in entries:
            if not entry.name.startswith("img-"):
                continue
            try:
                st = entry.stat()
            except OSError:                # removed by another save's eviction
                continue
            stem, _, ext = entry.name.partition(".")
            group = groups.setdefault(stem, [None, 0, []])
            group[1] += st.st_size
            group[2].append(entry.path)
            if ext == "json":
                group[0] = st.st_mtime
    images = sorted((g for g in groups.values() if g[0] is not None), key=lambda g: g[0])
    total = sum(g[1] for g in images)
    count = len(images)
    for _mtime, size, paths in images:     # oldest first
        if count <= MAX_IMAGES and total <= MAX_BYTES:
            break
        count -= 1
        total -= size
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass


def put(conversation_id: Optional[str], media_type: str, data: str,
        label: str = "", by_content: bool = False) -> Optional[Dict[str, str]]:
    """Save a base64 image; ``{"id", "url"}``, or None when it cannot be
    saved (the caller then inlines a bounded copy as before).  Decodes and
    scales: call it off the event loop.

    ``by_content``: the id is derived from the data, so the same image gets
    the same id on every call and is saved once (an image the user attached,
    which arrives again with every request)."""
    if not conversation_id or not data:
        return None
    try:
        directory = _dir(conversation_id)
        if by_content:
            image_id = "img-" + hashlib.sha256(data.encode("ascii", "replace")).hexdigest()[:16]
            if (directory / f"{image_id}.json").exists():
                return {"id": image_id, "url": url(conversation_id, image_id)}
        else:
            image_id = "img-" + secrets.token_hex(8)
        raw = base64.b64decode(data)
        directory.mkdir(parents=True, exist_ok=True)
        view = _scaled(raw)
        _write(directory / f"{image_id}.full", raw)
        if view is not None:
            _write(directory / f"{image_id}.view", view)
        meta = {"id": image_id, "media_type": media_type or "image/png",
                "view_media_type": "image/webp" if view is not None else None,
                "label": (label or "")[:200], "created": time.time(), "bytes": len(raw)}
        _write(directory / f"{image_id}.json", json.dumps(meta).encode("utf-8"))
        _evict(directory)
        return {"id": image_id, "url": url(conversation_id, image_id)}
    except Exception as e:  # noqa: BLE001 -- a picture must not fail the tool call
        logger.warning(f"chat image: not saved for {str(conversation_id)[:8]}: {e}")
        return None


def read(conversation_id: str, image_id: str, size: str = "view") -> Optional[Tuple[bytes, str]]:
    """``(bytes, media type)`` of one image, or None."""
    if not is_image_id(image_id) or size not in SIZES:
        return None
    try:
        directory = _dir(conversation_id)
    except ValueError:
        return None
    raw_meta = _read(directory / f"{image_id}.json")
    if raw_meta is None:
        return None
    try:
        meta = json.loads(raw_meta)
    except ValueError:
        return None
    if size == "view" and meta.get("view_media_type"):
        body = _read(directory / f"{image_id}.view")
        if body is not None:
            return body, meta["view_media_type"]
    body = _read(directory / f"{image_id}.full")
    return (body, meta.get("media_type") or "image/png") if body is not None else None


def find(image_id: str, conversation_id: Optional[str] = None) -> Optional[str]:
    """The conversation that holds ``image_id``: the asking one, else any."""
    if not is_image_id(image_id):
        return None
    root = _root()
    if conversation_id:
        try:
            if (_dir(conversation_id) / f"{image_id}.json").exists():
                return conversation_id
        except ValueError:
            pass
    for hit in root.glob(f"*/{image_id}.json"):
        return hit.parent.name
    return None


def recall_blocks(image_id: str, conversation_id: Optional[str] = None) -> Optional[Tuple[List[Any], str]]:
    """The full image as a tool-result content block, and its label."""
    owner = find(image_id, conversation_id)
    got = read(owner, image_id, "full") if owner else None
    if got is None:
        return None
    body, media = got
    meta = json.loads(_read(_dir(owner) / f"{image_id}.json") or b"{}")
    block = {"type": "image", "source": {"type": "base64", "media_type": media,
                                         "data": base64.b64encode(body).decode("ascii")}}
    return [block], str(meta.get("label") or "")


def thumbnail_block(image_id: str, conversation_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """A copy within THUMB_EDGE as an image content block, or None.

    Made on first use and kept as ``<id>.thumb``.  None for an image that is
    gone or that Pillow cannot read (SVG).  Call it off the event loop.
    """
    try:
        owner = find(image_id, conversation_id)
        if not owner:
            return None
        path = _dir(owner) / f"{image_id}.thumb"
        thumb = _read(path)
        if thumb is None:
            got = read(owner, image_id, "full")
            if got is None:
                return None
            from PIL import Image
            with Image.open(io.BytesIO(got[0])) as src:
                src.load()
                image = (src if src.mode in ("RGB", "RGBA") else src.convert("RGBA")).copy()
                image.thumbnail((THUMB_EDGE, THUMB_EDGE))
                out = io.BytesIO()
                image.save(out, "WEBP", quality=70)
            thumb = out.getvalue()
            _write(path, thumb)
        return {"type": "image", "source": {
            "type": "base64", "media_type": "image/webp",
            "data": base64.b64encode(thumb).decode("ascii")}}
    except Exception as e:  # noqa: BLE001 -- a thumbnail must not fail a turn
        logger.debug(f"chat image: no thumbnail for {image_id}: {e}")
        return None


def delete_owner(conversation_id: str) -> None:
    """Remove every image of a deleted conversation."""
    try:
        shutil.rmtree(_dir(conversation_id), ignore_errors=True)
    except ValueError:
        pass
