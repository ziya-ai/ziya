"""Recognise the API error for a signed thinking block whose binding changed.

A signed ``thinking`` block is bound to the system prompt, the messages
before it and the tools array of the request that produced it.  If any of
them differs when the block is echoed back, the API rejects the whole
request:

    messages.N.content.M: Invalid `signature` in `thinking` block. The block
    is bound to a different conversation. ... Content before this block
    differs from when it was created ... / The tools list differs from the
    one this block was created with.

"A different conversation" is the API's wording for any of these; it does
not mean the block came from another Ziya conversation.  Echoed thinking is
only ever this turn's (StreamingToolExecutor), and the tools array changes
mid-turn whenever ``load_server_tools`` rebuilds it.

The tool loop removes echoed thinking before a request whose tools array
differs from the previous one (``tools_fingerprint``), and on this error
retries with echoed thinking removed
(``StreamingToolExecutor._strip_thinking_blocks``), a request shape the API
accepts.
"""
import hashlib
import json
from typing import Any


def is_thinking_signature_error(message: Any) -> bool:
    """True when ``message`` is the API's thinking-signature rejection."""
    if not isinstance(message, str):
        return False
    low = message.lower()
    return "signature" in low and "thinking" in low and "invalid" in low


def tools_fingerprint(tools: Any) -> str:
    """A digest of the tools array as sent, in order.

    Order is kept (the API binds the array as sent); keys inside each
    definition are sorted so two equal definitions built in a different key
    order compare equal.
    """
    blob = json.dumps(list(tools or []), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
