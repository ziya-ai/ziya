"""Where an Apply click is reported once its conversation was handed off,
when the apply ledger has forgotten the handoff.

``apply_ledger.hand_off`` is called when a handoff happens, and the ledger
is in memory.  After a server restart an Apply click in a handed-off
conversation would be recorded for that conversation again, where no turn
is going to start, and the continuation's model would never hear of it.
The chat records still say what happened: ``restore`` reads them once per
conversation and gives the ledger the handoff back.

A source the user went on working in after the handoff keeps its own
applies, as it does in memory (``apply_ledger.begin_turn``): the test here
is a user message in the source newer than the continuation.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from app.utils import apply_ledger
from app.utils.logging_utils import logger

_HUMAN = ("human", "user")
_MAX_HOPS = 50
# Conversations whose records were read by this process.
_checked: set = set()


def _reset_for_tests() -> None:
    _checked.clear()


def _user_spoke_after(record: Dict[str, Any], since_ms: Any) -> bool:
    since = since_ms if isinstance(since_ms, (int, float)) else 0
    for m in record.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") not in _HUMAN:
            continue
        ts = m.get("timestamp") or m.get("_timestamp") or 0
        if isinstance(ts, (int, float)) and ts > since:
            return True
    return False


def continuation_on_disk(conversation_id: str) -> Optional[str]:
    """The conversation that continues ``conversation_id`` according to the
    chat records, following every handoff after which the user did not
    write in the source again.  None when it has not been handed off."""
    from app.mcp.tools.chat_history_tools import _load_chat
    from app.utils.paths import get_ziya_home
    home = get_ziya_home()
    cur, seen = conversation_id, set()
    while cur not in seen and len(seen) < _MAX_HOPS:
        seen.add(cur)
        loaded = _load_chat(home, cur)
        nxt = loaded[1].get("handedOffTo") if loaded else None
        cont = _load_chat(home, nxt) if isinstance(nxt, str) and nxt else None
        if not cont or _user_spoke_after(loaded[1], cont[1].get("createdAt")):
            break
        cur = nxt
    return cur if cur != conversation_id else None


def restore(conversation_id: Optional[str]) -> Optional[str]:
    """Called before an apply is recorded.  Returns the continuation the
    ledger was told about, or None.  Reads the records only for a
    conversation this process knows nothing about: no turn began in it, no
    handoff of it was noted, and it was not read before.  Never raises."""
    if not conversation_id or conversation_id in _checked:
        return None
    if (apply_ledger.turn_start_seq(conversation_id) is not None
            or apply_ledger.handed_off_to(conversation_id)):
        return None
    try:
        target = continuation_on_disk(conversation_id)
    except Exception as exc:  # noqa: BLE001 -- the apply is recorded where it was made
        logger.debug(f"apply handoff: records unreadable for {conversation_id[:8]}: {exc!r}")
        return None
    if len(_checked) > 4096:
        _checked.clear()
    _checked.add(conversation_id)
    if target:
        apply_ledger.hand_off(conversation_id, target)
        logger.info(f"⧗ DIFF_APPLY: {conversation_id[:8]} was handed off; its applies are "
                    f"reported to {target[:8]}")
    return target
