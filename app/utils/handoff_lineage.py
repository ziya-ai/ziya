"""Which conversations a conversation continues by handoff.

Used where something bound to one conversation id (a shadow control lease,
a shadow attachment, a spawned session's owner) should follow the track
into its handoff continuation.  Continuations are what
``auto_handoff._predecessors`` walks: automatic handoffs
(``handoff.auto.sourceId``) and handoffs a person committed (the source
names the continuation in ``handedOffTo``).  Forks, and chat_spawn children
built from a handoff document, are not continuations.

The cache exists for the per-turn shadow context, which may ask on every
request.  A conversation's predecessors are fixed once its handoff is
committed, so a found chain is kept long; an empty answer is kept briefly,
since the source's ``handedOffTo`` may be written just after the
continuation first asks.
"""
from __future__ import annotations

import threading
import time
from typing import Dict, List, Tuple

FOUND_TTL_S = 3600.0
EMPTY_TTL_S = 30.0
MAX_CACHED = 512

_cache: Dict[str, Tuple[float, List[str]]] = {}
_lock = threading.Lock()


def _walk(conversation_id: str) -> List[str]:
    try:
        from app.utils import auto_handoff
        loaded = auto_handoff._load(conversation_id)
        if loaded is None:
            return []
        return [str(r["id"]) for r in auto_handoff._predecessors(loaded[1], loaded[0])
                if r.get("id")]
    except Exception:  # noqa: BLE001 -- no lineage means nothing to inherit
        return []


def predecessor_ids(conversation_id: str, *, use_cache: bool = True) -> List[str]:
    """Ids of the segments ``conversation_id`` continues, nearest first.
    Sync (reads chat records on a miss); never raises."""
    if not conversation_id:
        return []
    now = time.monotonic()
    if use_cache:
        with _lock:
            hit = _cache.get(conversation_id)
        if hit is not None:
            at, ids = hit
            if now - at < (FOUND_TTL_S if ids else EMPTY_TTL_S):
                return list(ids)
    ids = _walk(conversation_id)
    with _lock:
        _cache[conversation_id] = (now, ids)
        if len(_cache) > MAX_CACHED:
            for k, _v in sorted(_cache.items(), key=lambda kv: kv[1][0])[:len(_cache) - MAX_CACHED]:
                _cache.pop(k, None)
    return list(ids)


def clear_cache() -> None:
    with _lock:
        _cache.clear()
