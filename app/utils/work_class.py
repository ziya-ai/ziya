"""Whether a piece of work is something a person is waiting on right now.

Two classes.  ``UI``: a request the browser made, and the turn of a
conversation that is on screen.  ``BACKGROUND``: every other running turn,
however it was started, and Task Card tasks and delegates.

The class is decided per operation and never fixed for a turn: turns run
for hours, many at once, so "a hand-sent turn is running" is always true
and says nothing.  A turn is UI while its conversation is on screen and
background the moment the user looks elsewhere.

What is on screen comes from the browser, over the mux socket
(``chat_turn_mux.viewed_conversations``).  When no browser has said (no
socket open, or an older client), a turn the browser started counts as UI
and one the server started as background.

Used by the worker pools to keep capacity for UI work
(app/utils/turn_executor.py) and by the wait measurements
(app/utils/responsiveness.py).  ``classify`` runs on the event loop: it
reads memory only and never raises.
"""
from __future__ import annotations

import contextvars
from typing import Optional

UI = "ui"
BACKGROUND = "background"

_override: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "work_class_override", default=None)


def set_class(cls: Optional[str]) -> contextvars.Token:
    """Fix the class for work started from this context (tests, and code
    that knows better than the rules below)."""
    return _override.set(cls)


def reset_class(token: contextvars.Token) -> None:
    _override.reset(token)


def classify(conversation_id: Optional[str] = None) -> str:
    try:
        return _classify(conversation_id)
    except Exception:  # noqa: BLE001 -- unknown is treated as someone waiting
        return UI


def _classify(conversation_id: Optional[str]) -> str:
    forced = _override.get()
    if forced in (UI, BACKGROUND):
        return forced
    from app import context
    attribution = context.get_usage_attribution() or {}
    if attribution.get("source") == "task" or attribution.get("run_id"):
        return BACKGROUND
    cid = conversation_id or context.get_conversation_id_or_none()
    if not cid:
        return UI                          # a browser request outside any turn
    from app.utils import priority_hold
    if priority_hold.is_active():
        # Hold other work: the owner's work is what the user is waiting on.
        return UI if priority_hold.has_priority(cid) else BACKGROUND
    if priority_hold.is_child(cid):
        return BACKGROUND                  # a delegate
    from app.agents import chat_turn_relay
    server_authored = chat_turn_relay.running_turn_origin(cid)
    if server_authored is None:
        return UI                          # no turn yet: the request that starts one
    from app.agents import chat_turn_mux
    if cid in chat_turn_mux.viewed_conversations():
        return UI
    if chat_turn_mux.view_known():
        return BACKGROUND
    return BACKGROUND if server_authored else UI
