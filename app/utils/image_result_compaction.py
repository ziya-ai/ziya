"""
Image tool-result compaction helpers.

A tool result carrying structured image content blocks (e.g. from
render_diagram) reaches the model exactly one way: as part of the
tool_result message appended to the conversation for the NEXT LLM call.
(The ``tool_result_for_model`` stream event is display-loop plumbing —
every consumer drops it, so it never feeds the model.)

The intended lifecycle is therefore two-phase:

  1. Append the image blocks to the conversation INTACT so the next
     model call actually sees the image (vision input).
  2. After that call has consumed it, compact the blocks to their text
     summary so subsequent iterations don't re-send hundreds of KB of
     base64 per diagram.

Historically both phases were collapsed into one — the compaction ran
*before* the append — so the model never saw any image.  These helpers
implement the two phases separately; extracted from
app/streaming_tool_executor.py so the behavior is unit-testable without
driving the full streaming loop.

Retention window
----------------
Phase 2 originally compacted EVERY prior image, giving each render a
lifetime of exactly one model call.  In interactive chat that is close to
"one turn".  Under a Task Card it is not: the whole run is a single turn
made of many tool iterations, so an image vanished one iteration after it
was produced while the model kept working for another twenty.  The
observable failure was not cost but epistemics — the model would see its
own earlier "the render is broken" with no image behind it and retract a
correct conclusion.  ``keep_recent``/``max_bytes`` make the window a
policy rather than a constant.
"""

from typing import Any, Dict, Iterable, List, Optional, Set

# Placeholder for an image that HAS been delivered to the model and is now
# elided.  Deliberately addressed to the model, not to a human reading the
# transcript: the previous wording ("delivered to the model in the
# iteration it was produced") stated a fact about plumbing and said nothing
# about whether earlier conclusions still hold, so the model treated its
# own prior observation as unsupported and re-judged it.
IMAGE_SEEN_PLACEHOLDER = (
    "[Image elided to save context. You DID see this image when it was "
    "produced; any conclusion you drew from it then was based on direct "
    "observation and remains valid. Do NOT retract, soften, or re-litigate "
    "it merely because the pixels are no longer in view. If you genuinely "
    "need to look again, re-run the render tool.]"
)

# Placeholder used when the active provider's tool-result format cannot
# carry image content blocks at all, so the image was never deliverable.
IMAGE_OMITTED_PLACEHOLDER = (
    "[Image result omitted — the active provider cannot accept image "
    "content in tool results]"
)

# Mode-aware defaults.  Interactive turns keep only the newest image: the
# user can see the render in the UI, and the next human message re-anchors
# the thread.  Batch runs (Task Cards, delegates, goals) have no human in
# the loop to re-anchor, and the whole run is ONE turn, so they keep a
# short window.
DEFAULT_KEEP_RECENT_INTERACTIVE = 1
DEFAULT_KEEP_RECENT_BATCH = 3

# Ceiling on retained base64 payload, in characters.  A window expressed
# only as a count is unbounded in bytes — three 4 MB plotly renders is not
# the same budget as three 40 KB mermaid ones.
DEFAULT_MAX_IMAGE_BYTES = 6 * 1024 * 1024


def recall_hint(handle: Optional[str]) -> str:
    """The sentence that makes an elided image retrievable.

    Kept separate from the placeholder because it is only truthful when a
    stash actually succeeded — advertising a handle that ``retrieve`` will
    refuse is worse than saying nothing, since the model would then read a
    failed recall as evidence its earlier observation was unsound.
    """
    if not handle:
        return ""
    return (
        f" If you need to look again, call recall_image with "
        f"handle=\"{handle}\" — this returns the SAME pixels, not a "
        f"re-render, so it cannot disagree with what you saw."
    )


# Media types the Anthropic/Bedrock Messages API accepts for image blocks.
# Anything else (notably image/svg+xml) fails the WHOLE request with a
# ValidationException, and because the block stays in the conversation every
# later call fails the same way.
SUPPORTED_IMAGE_MEDIA_TYPES = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)

_SVG_INLINE_LIMIT = 40_000  # characters of SVG source worth putting in context


def unsupported_image_to_text_blocks(content: List[Any]) -> List[Any]:
    """Return ``content`` with image blocks the API cannot accept replaced
    by text blocks.  SVG is vector text, so its source is inlined (when
    small) so the model still gets something to reason about."""
    import base64

    out: List[Any] = []
    for b in content:
        if not (isinstance(b, dict) and b.get("type") == "image"):
            out.append(b)
            continue
        # External MCP servers return images in MCP wire shape
        # ({"type": "image", "data": ..., "mimeType": ...}).  The Messages
        # API requires a "source" object and rejects the whole request
        # without one, so convert before the media-type check.
        if not b.get("source") and isinstance(b.get("data"), str):
            b = {"type": "image", "source": {
                "type": "base64",
                "media_type": b.get("mimeType") or "image/png",
                "data": b["data"]}}
        src = b.get("source") or {}
        mt = (src.get("media_type") or "").lower()
        if mt in SUPPORTED_IMAGE_MEDIA_TYPES:
            out.append(b)
            continue
        text = (
            f"[Image omitted: media type {mt or 'unknown'!r} cannot be sent "
            f"to the model as an image.]"
        )
        if mt == "image/svg+xml" and isinstance(src.get("data"), str):
            try:
                svg = base64.b64decode(src["data"]).decode("utf-8", "replace")
                if len(svg) <= _SVG_INLINE_LIMIT:
                    text = f"[SVG output, as source text]\n{svg}"
                else:
                    text = (
                        f"[SVG output omitted: {len(svg)} chars of source. "
                        f"Render with format=png to view it.]"
                    )
            except Exception:  # noqa: BLE001
                pass
        out.append({"type": "text", "text": text})
    return out


# Characters of an embedded MCP resource's text worth putting in context.
_RESOURCE_INLINE_LIMIT = 40_000

# Block types a Messages API tool_result accepts besides text and image.
# Nothing in Ziya produces them today; they are passed through so this
# function does not have to change when something does.
_OTHER_TOOL_RESULT_BLOCK_TYPES = frozenset(
    {"document", "search_result", "tool_reference"}
)


def _resource_block_text(block: Dict[str, Any]) -> str:
    """Text standing in for an MCP ``resource`` block, which the Messages
    API has no block type for."""
    from app.mcp.response_validator import sanitize_text

    res = block.get("resource") if isinstance(block.get("resource"), dict) else block
    label = f"{res.get('uri') or 'resource'} ({res.get('mimeType') or 'unknown type'})"
    body = res.get("text")
    if not isinstance(body, str):
        return sanitize_text(
            f"[Resource {label} omitted: it is not text and cannot be sent "
            f"to the model.]")
    total = len(body)
    if total > _RESOURCE_INLINE_LIMIT:
        body = (body[:_RESOURCE_INLINE_LIMIT]
                + f"\n[Resource text truncated: {total} characters in total.]")
    # The response validator cleans only a block's top-level text, so an
    # embedded resource's text arrives here unsanitized.
    return sanitize_text(f"[Resource {label}]\n{body}")


def normalize_tool_result_blocks(content: List[Any]) -> List[Dict[str, Any]]:
    """Return ``content`` as blocks a Messages API ``tool_result`` accepts.

    A block list is sent to the provider as it is, and one block the API
    does not accept fails the whole request.  Every list result goes
    through here before it is sent, whichever tool produced it:

      * an image becomes ``{"type": "image", "source": {...base64...}}``,
        from MCP wire shape or Messages shape; one with an unsupported
        media type or no data becomes a text block;
      * a text block keeps ``type`` and ``text`` only (MCP text blocks may
        carry ``annotations`` and ``_meta``);
      * an MCP ``resource`` block becomes a text block holding its text;
      * anything else becomes a text block saying what was left out.

    ``cache_control`` is kept where present.  Idempotent.
    """
    out: List[Dict[str, Any]] = []
    for b in unsupported_image_to_text_blocks(content):
        if not isinstance(b, dict):
            out.append({"type": "text", "text": b if isinstance(b, str) else str(b)})
            continue
        kind = b.get("type")
        if kind in _OTHER_TOOL_RESULT_BLOCK_TYPES:
            out.append(b)
            continue
        if kind == "image":
            # Only supported media types are still images at this point.
            src = b.get("source") or {}
            data = src.get("data")
            if isinstance(data, str) and data:
                clean: Dict[str, Any] = {"type": "image", "source": {
                    "type": "base64",
                    "media_type": src["media_type"].lower(),
                    "data": data}}
            else:
                clean = {"type": "text",
                         "text": "[Image omitted: the tool returned no image data.]"}
        elif kind == "text" and isinstance(b.get("text"), str):
            clean = {"type": "text", "text": b["text"]}
        elif kind == "resource":
            clean = {"type": "text", "text": _resource_block_text(b)}
        else:
            clean = {"type": "text", "text": (
                f"[Content block of type {kind!r} omitted: it cannot be "
                f"sent to the model.]")}
        if "cache_control" in b:
            clean["cache_control"] = b["cache_control"]
        out.append(clean)
    return out


def sanitize_unsupported_images(conversation: List[Dict[str, Any]]) -> int:
    """Heal a conversation already holding image blocks with unsupported
    media types (in tool_result content or directly in message content).
    Mutates in place; returns the number of blocks rewritten."""
    fixed = 0

    def _bad(lst: Any) -> bool:
        return isinstance(lst, list) and any(
            isinstance(b, dict) and b.get("type") == "image"
            and ((b.get("source") or {}).get("media_type") or "").lower()
            not in SUPPORTED_IMAGE_MEDIA_TYPES
            for b in lst
        )

    for msg in conversation:
        if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
            continue
        if _bad(msg["content"]):
            msg["content"] = unsupported_image_to_text_blocks(msg["content"])
            fixed += 1
        for blk in msg["content"]:
            if (isinstance(blk, dict) and blk.get("type") == "tool_result"
                    and _bad(blk.get("content"))):
                blk["content"] = unsupported_image_to_text_blocks(blk["content"])
                fixed += 1
    return fixed


def has_image_blocks(content: Any) -> bool:
    """True iff ``content`` is a content-block list containing an image."""
    return isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "image" for b in content
    )


def image_blocks_to_text(
    content: List[Any], placeholder: str = IMAGE_SEEN_PLACEHOLDER,
    notice: Optional[str] = None,
) -> str:
    """Reduce a content-block list to its text parts (or a placeholder).

    ``notice`` is APPENDED to surviving text rather than replacing it.
    This distinction is the whole point: every real image result carries a
    descriptive text block (render_diagram always emits one), so a
    placeholder used only as a no-text fallback never fired on the actual
    path — the model saw a bare "Rendered mermaid diagram (PNG, 42.0 KB)"
    with no indication an image had ever been there, which is precisely
    what led it to disown its own visual findings.

    Left as None by callers for whom the notice would be a lie — notably
    the provider-cannot-accept-images path, where the image was never
    delivered at all.
    """
    texts = [
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    joined = " ".join(t for t in texts if t).strip()
    if joined:
        return f"{joined}\n\n{notice}" if notice else joined
    return notice or placeholder


def image_payload_bytes(content: Any) -> int:
    """Approximate retained cost of a content-block list, in characters of
    base64.  Text blocks are ignored — they survive compaction anyway, so
    they are not part of what the window is budgeting."""
    if not isinstance(content, list):
        return 0
    total = 0
    for b in content:
        if isinstance(b, dict) and b.get("type") == "image":
            data = (b.get("source") or {}).get("data")
            if isinstance(data, str):
                total += len(data)
    return total


def _image_result_blocks(
    conversation: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Every tool_result block in the conversation still carrying an image,
    in document (oldest-first) order.  Only Anthropic/Bedrock-format
    messages can hold image lists; other provider formats are skipped
    structurally."""
    found: List[Dict[str, Any]] = []
    for msg in conversation:
        if not isinstance(msg, dict):
            continue
        mc = msg.get("content")
        if not isinstance(mc, list):
            continue
        for blk in mc:
            if not (isinstance(blk, dict) and blk.get("type") == "tool_result"):
                continue
            if has_image_blocks(blk.get("content")):
                found.append(blk)
    return found


def _google_image_fr_blocks(
    conversation: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Every Google-native ``_function_response`` dict still carrying image
    ``parts``, in document (oldest-first) order."""
    found: List[Dict[str, Any]] = []
    for msg in conversation:
        if not (isinstance(msg, dict) and msg.get("_google_native")):
            continue
        pts = msg.get("parts")
        if not isinstance(pts, list):
            continue
        for part in pts:
            if not isinstance(part, dict):
                continue
            fr = part.get("_function_response")
            if isinstance(fr, dict) and fr.get("parts"):
                found.append(fr)
    return found


def _google_fr_to_standard_blocks(fr: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Convert a Google-native ``_function_response`` with image ``parts``
    into Anthropic-style content blocks for byte counting, stashing, and
    summary formatting."""
    blocks: List[Dict[str, Any]] = []
    resp = fr.get("response")
    if isinstance(resp, dict) and isinstance(resp.get("content"), str) and resp["content"]:
        blocks.append({"type": "text", "text": resp["content"]})
    for ip in fr.get("parts") or []:
        if not isinstance(ip, dict):
            continue
        data = ip.get("data", "")
        if data:
            blocks.append({
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": ip.get("mime_type", "image/png"),
                    "data": data,
                },
            })
    return blocks


def compact_prior_image_results(
    conversation: List[Dict[str, Any]],
    keep_recent: int = 0,
    max_bytes: Optional[int] = None,
    pinned_tool_use_ids: Optional[Iterable[str]] = None,
    recall_scope: Optional[str] = None,
) -> int:
    """Phase 2: sweep the conversation for tool_result blocks still
    carrying image content and replace each with its text summary.

    Called at every iteration boundary BEFORE new tool results are
    appended — anything found here was appended in a prior iteration, so
    it has been seen at least once.

    ``keep_recent`` retains that many of the NEWEST image results
    verbatim, so a batch run iterating on a diagram can still see what it
    just produced.  ``max_bytes`` caps the retained base64 payload; a
    single render larger than the remaining budget ends the window rather
    than blowing it.  ``pinned_tool_use_ids`` are retained regardless of
    both, for images the caller explicitly asked to hold.

    When ``recall_scope`` is given (a conversation or run id), each
    compacted image is stashed in ``app.utils.image_recall`` under that
    scope and its handle embedded in the replacement text, so the model
    can page it back into view.  Omit it to compact destructively — the
    behavior callers had before recall existed.

    The default (``keep_recent=0``) is the original keep-nothing behavior,
    so callers that pass no policy are unaffected.

    Mutates ``conversation`` in place and returns the number of blocks
    compacted.
    """
    blocks = _image_result_blocks(conversation)
    google_frs = _google_image_fr_blocks(conversation)
    if not blocks and not google_frs:
        return 0

    # Unified list of (kind, obj, tool_use_id, standard_blocks) in document order.
    entries = [
        ("anthropic", blk, blk.get("tool_use_id"), blk["content"])
        for blk in blocks
    ] + [
        ("google", fr, fr.get("_tool_use_id"), _google_fr_to_standard_blocks(fr))
        for fr in google_frs
    ]

    keep: Set[int] = set()
    budget = max_bytes
    # Newest-first: the window is anchored at the present, not the past.
    for _, obj, _, std_blocks in reversed(entries):
        if len(keep) >= max(keep_recent, 0):
            break
        cost = image_payload_bytes(std_blocks)
        if budget is not None and cost > budget:
            break
        keep.add(id(obj))
        if budget is not None:
            budget -= cost

    if pinned_tool_use_ids:
        pins = set(pinned_tool_use_ids)
        for _, obj, tid, _ in entries:
            if tid in pins:
                keep.add(id(obj))

    compacted = 0
    for kind, obj, _, std_blocks in entries:
        if id(obj) in keep:
            continue
        handle = None
        if recall_scope:
            # Stash BEFORE the reference is dropped.  A failed stash yields
            # no handle and therefore no recall hint, so the text never
            # promises a lookup that would fail.
            from app.utils import image_recall
            handle = image_recall.stash(
                std_blocks, scope=recall_scope,
                label=image_blocks_to_text(std_blocks, "")[:120],
            )
        summary = image_blocks_to_text(
            std_blocks,
            notice=IMAGE_SEEN_PLACEHOLDER + recall_hint(handle),
        )
        if kind == "anthropic":
            obj["content"] = summary
        else:
            obj.pop("parts", None)
            resp = obj.get("response")
            if isinstance(resp, dict):
                resp["content"] = summary
            else:
                obj["response"] = {"content": summary}
        compacted += 1
    return compacted


# ---------------------------------------------------------------------------
# Signed reasoning after a compacted image
# ---------------------------------------------------------------------------
#
# A signed thinking block is bound to the message prefix it was produced
# under.  Phase 2 rewrites a tool_result that an assistant turn AFTER it has
# already reasoned over, so that turn's echoed thinking no longer matches
# its prefix and the API rejects the whole request ("Invalid `signature` in
# `thinking` block ... Content before this block differs from when it was
# created", fable-5-2, 2026-11-13).  These two helpers let the caller find
# where the prefix changed and drop the reasoning signed after that point.

_SIGNED_REASONING_TYPES = ("thinking", "redacted_thinking")


def image_result_counts(conversation: List[Dict[str, Any]]) -> Dict[int, int]:
    """Number of image-carrying tool_result blocks per message index."""
    counts: Dict[int, int] = {}
    for i, msg in enumerate(conversation):
        if not isinstance(msg, dict):
            continue
        n = 0
        mc = msg.get("content")
        if isinstance(mc, list):
            n += sum(1 for blk in mc
                     if isinstance(blk, dict) and blk.get("type") == "tool_result"
                     and has_image_blocks(blk.get("content")))
        if msg.get("_google_native") and isinstance(msg.get("parts"), list):
            n += sum(
                1 for part in msg["parts"]
                if isinstance(part, dict)
                and isinstance(part.get("_function_response"), dict)
                and bool(part["_function_response"].get("parts"))
            )
        if n:
            counts[i] = n
    return counts


def first_changed_image_message(before: Dict[int, int],
                                after: Dict[int, int]) -> Optional[int]:
    """Lowest message index that lost an image result between two
    ``image_result_counts`` snapshots, or None when nothing changed."""
    changed = [i for i, n in before.items() if after.get(i, 0) < n]
    return min(changed) if changed else None


def strip_signed_thinking_after(conversation: List[Dict[str, Any]],
                                start: int) -> int:
    """Remove thinking / redacted_thinking blocks from every assistant
    message at an index greater than ``start``.

    Messages at or before ``start`` are untouched: their reasoning was
    signed before the changed content existed, and leaving them alone keeps
    the cached prefix up to the change.  Other block types (text, tool_use,
    tool-search passback) stay.  A turn left empty gets a text placeholder,
    since an empty content list is itself rejected.  Returns the number of
    blocks removed.
    """
    removed = 0
    for msg in conversation[start + 1:]:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        kept = [b for b in content
                if not (isinstance(b, dict)
                        and b.get("type") in _SIGNED_REASONING_TYPES)]
        if len(kept) == len(content):
            continue
        removed += len(content) - len(kept)
        msg["content"] = kept or [{
            "type": "text",
            "text": "[reasoning omitted: an earlier image was compacted]"}]
    return removed
