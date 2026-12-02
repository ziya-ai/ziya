"""Applying a ``continuation_rewind`` event to the text a consumer holds.

When a response is cut off (output limit inside a code block, or a
transient fault mid-stream) the executor drops the incomplete last line and
continues from there.  It tells consumers with a ``continuation_rewind``
event so they drop the same text.

``rewind_line`` is the number of lines kept, counted in the executor's
``assistant_text``.  That text is reset at the start of every model
iteration and never holds tool blocks or thinking markers, so the number is
only a valid index into a consumer's text when the turn has had no tool
call and no reasoning block.  After a tool call a consumer that cut at
``rewind_line`` deleted everything but the first few lines of the turn.

``drop_tail`` is the text the executor removed: the incomplete last line,
with the newline before it when there was one, or ``""`` when the text
already ended on a line boundary.  A consumer removes exactly that from the
END of what it holds, which is right wherever the iteration's text starts.

Consumers: the browser (frontend/src/apis/continuationProtocol.ts, the twin
of ``apply_rewind``), ``stream_chunks`` in app/server.py, and
``TurnAssembler`` in app/utils/server_turn.py.
"""
from __future__ import annotations

from typing import Any, Dict, Tuple


def dropped_tail(before: str, after: str) -> str:
    """What a trim from ``before`` to its prefix ``after`` removed."""
    return before[len(after):]


def apply_rewind(content: str, event: Dict[str, Any], *,
                 line_offset: int = 0) -> Tuple[str, bool]:
    """``(content, applied)`` after the rewind ``event``.

    With ``drop_tail``: that text is removed from the end.  If ``content``
    does not end with it the consumer's text has diverged from the
    executor's; nothing is removed, since a wrong cut loses more than a
    dangling partial line costs.

    Without it (an event from an older server): ``rewind_line`` lines are
    kept, as before.  ``line_offset`` is added for lines the consumer knows
    it holds ahead of the model's text.
    """
    tail = event.get("drop_tail")
    if isinstance(tail, str):
        if not tail:
            return content, True
        if content.endswith(tail):
            return content[:len(content) - len(tail)], True
        return content, False
    target = event.get("rewind_line")
    if not isinstance(target, int) or isinstance(target, bool):
        return content, False
    target += line_offset
    lines = content.split("\n")
    if not 0 <= target <= len(lines):
        return content, False
    return "\n".join(lines[:target]), True
