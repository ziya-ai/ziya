"""Reduced copies of a conversation's images, for the model on later turns.

In the turn an image is rendered or attached the model sees it whole.
Afterwards:

  attached by the user   a note with its handle and a reduced copy, on its
                         own message, for the rest of the conversation
                         (it used to be sent whole on every turn)
  rendered by a tool     a note with its handle.  The images of the reply
                         the user is answering (at most KEEP_LAST_REPLY)
                         also ride on the current question, reduced, for
                         that one turn.  Before, the model had none.

``recall_image`` returns any original.  A message changes at most once
after it is sent, on the following turn, and reads the same from then on,
so the provider's prompt cache keeps serving it.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from app.utils.logging_utils import logger

KEEP_LAST_REPLY = 8
_ASSISTANT = ("ai", "assistant")
_HUMAN = ("human", "user")

HEADER = (
    "[Ziya: reduced copies of the images rendered in the reply before this "
    "message follow, each after its handle. The user did not attach them. "
    "They are for orientation only; call recall_image with a handle to see "
    "the original pixels.]"
)


def _role_and_content(msg: Any) -> tuple:
    if isinstance(msg, dict):
        return msg.get("type") or msg.get("role"), msg.get("content")
    if isinstance(msg, (list, tuple)) and len(msg) >= 2:
        return msg[0], msg[1]
    return None, None


def client_image_note(image_id: str, filename: Any = None, reduced: bool = False) -> str:
    name = f" ({filename})" if isinstance(filename, str) and filename else ""
    shown = "is shown here as a reduced copy" if reduced else "is not shown on replay"
    return (
        f"[Ziya: image {image_id}{name}, attached to this message by the user, "
        f"{shown}. You saw it at full size in the turn it was "
        "sent and any conclusion you drew from it then stands. To look again, "
        f"call recall_image with handle=\"{image_id}\": the same pixels.]"
    )


def age_client_images(chat_history: Any, conversation_id: Optional[str]) -> List[Any]:
    """Images the user attached to messages that have since been answered
    become a handle note and a reduced copy on the same message; each is
    saved once in the image store.  A message no assistant reply follows
    keeps its images: that is the turn they were sent in.  Returns a new
    list, the same for the same input on every turn.  An image that cannot
    be saved stays on its message."""
    from app.utils import image_store
    history = list(chat_history or [])
    last_reply = max((i for i, m in enumerate(history)
                      if _role_and_content(m)[0] in _ASSISTANT), default=-1)
    for i in range(max(last_reply, 0)):
        msg = history[i]
        if not isinstance(msg, dict) or msg.get("type", msg.get("role")) in _ASSISTANT:
            continue
        images = msg.get("images")
        if not isinstance(images, list) or not images:
            continue
        kept, notes = [], []
        for img in images:
            ref = None
            if isinstance(img, dict) and isinstance(img.get("data"), str):
                ref = image_store.put(
                    conversation_id, img.get("mediaType") or "image/jpeg", img["data"],
                    img.get("filename") or "attached by the user", by_content=True)
            if ref is None:
                kept.append(img)
                continue
            small = image_store.thumbnail_block(ref["id"], conversation_id)
            if small is not None:
                kept.append({"data": small["source"]["data"],
                             "mediaType": small["source"]["media_type"],
                             "filename": img.get("filename")})
            notes.append(client_image_note(ref["id"], img.get("filename"),
                                           reduced=small is not None))
        if not notes:
            continue
        content = msg.get("content") or ""
        history[i] = {**msg, "images": kept or None,
                      "content": (f"{content}\n\n" if content else "") + "\n".join(notes)}
    return history


def _texts(content: Any) -> List[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b["text"] for b in content
                if isinstance(b, dict) and b.get("type") == "text"
                and isinstance(b.get("text"), str)]
    return []


def last_reply_image_ids(history: Any, keep: int = KEEP_LAST_REPLY) -> List[str]:
    """Ids of the images rendered in the reply the user is answering: the
    assistant messages at the end of ``history``, a trailing copy of the
    current question aside.  The last ``keep``, oldest first, each once."""
    from app.utils.tool_history_rewrite import image_ref_ids
    msgs = list(history or [])
    while msgs and _role_and_content(msgs[-1])[0] in _HUMAN:
        msgs.pop()
    ids: List[str] = []
    for msg in reversed(msgs):
        role, content = _role_and_content(msg)
        if role not in _ASSISTANT:
            break
        found = [i for text in _texts(content) for i in image_ref_ids(text)]
        ids = list(dict.fromkeys(found + ids))
    return ids[-keep:] if keep > 0 else []


def thumbnail_blocks(image_ids: List[str], conversation_id: Optional[str]) -> List[Dict[str, Any]]:
    """Content blocks for the images that still have a thumbnail: the
    header, then a handle line and an image per id.  [] when none do."""
    from app.utils import image_store
    blocks: List[Dict[str, Any]] = []
    for image_id in image_ids:
        block = image_store.thumbnail_block(image_id, conversation_id)
        if block is None:
            continue
        blocks.append({"type": "text", "text": f"{image_id}:"})
        blocks.append(block)
    return [{"type": "text", "text": HEADER}] + blocks if blocks else []


def attach_to_last_user(messages: List[Any], blocks: List[Dict[str, Any]]) -> bool:
    """Append ``blocks`` to the last user message, whichever shape its
    content has."""
    if not blocks:
        return False
    for msg in reversed(messages):
        if isinstance(msg, dict) and msg.get("role") == "user":
            content = msg.get("content", "")
            if isinstance(content, list):
                head = list(content)
            else:
                head = [{"type": "text", "text": str(content)}] if content else []
            msg["content"] = head + blocks
            return True
    return False


def model_sees_images(model_info: Dict[str, Any]) -> bool:
    """Whether the model this turn runs on takes image input."""
    try:
        from app.agents.models import ModelManager
        cfg = ModelManager.get_model_config(
            model_info.get("endpoint"), model_info.get("model_name")) or {}
        return bool(cfg.get("supports_vision"))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"image thumbnails: model capability unknown: {e}")
        return False
