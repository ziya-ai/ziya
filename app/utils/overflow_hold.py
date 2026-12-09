"""Hold a refused turn open while a person chooses how to make room
(design/context-overflow-recovery.md, build step 4).

A request refused mid-turn, on a turn a person sent, that folding, the tool
move and shedding could not recover used to end the turn in the error.  The
card then resent the question from its start, and the work of the turn's
tool calls was lost.  With a hold the turn stays open:

  1. ``hold_turn`` yields ``{"type": "context_recovery", "state": "opened",
     "hold_id", "recovery"}``; the client shows the recovery card under the
     live response.
  2. The person answers through ``POST /api/context-recovery/{hold_id}``
     (``answer``): resume with choices, hand off, or dismiss.
  3. On resume the choices are applied to the executor's live message list
     and system content (``apply``): the chosen turns are removed, the
     chosen files' sections are cut from the system text, and signed
     thinking is stripped.  The request is sent again and the turn goes on.
  4. Anything else (hand off, dismiss, Stop, a typed message, nobody
     attached, ``TTL_S``) closes the hold.  Hand off ends the turn quietly;
     the rest end it in the error that carries the record, as before.

The client also mutes the turns and unchecks the files in its own state, so
the saved conversation and the next turn agree with what was sent.

State is in memory.  A reload during a hold loses the card until the hold
ends; the turn then ends in the error with the record.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Sequence, Tuple

from app.utils.logging_utils import logger

EVENT = "context_recovery"
DECISION = "_context_recovery_decision"
ACTIONS = ("resume", "handoff", "dismiss")
TTL_S = 30 * 60
# Holds in one turn.  A resume that is refused again is held again with the
# whole history on its card; past this the turn ends in the error.
MAX_HOLDS_PER_TURN = 3
HOLD_RECOVERY = "hold"
POLL_S = 0.3
HEARTBEAT_S = 15
END_MARKERS = ("\n<!-- TEMPLATE EXAMPLE END -->", "\nCodebase ends here.")
_MAX_HOLDS = 256


@dataclass
class Hold:
    id: str
    conversation_id: str
    record: Dict[str, Any]
    opened_at: float = field(default_factory=time.time)
    choices: Optional[Dict[str, Any]] = None
    closed: bool = False


_holds: Dict[str, Hold] = {}

RESUME_NOTICE = (
    "Added by Ziya; the user did not type this. The model provider refused "
    "the last request because the prompt was larger than the context window, "
    "and the user chose to make room: {what}. Those are no longer in your "
    "context; do not refer to them as if they were in view. A removed file "
    "can still be read with file_read. The user has been shown a note about "
    "this; do not explain it again."
)


def _reset_for_tests() -> None:
    _holds.clear()


def _has_viewer(conversation_id: Optional[str]) -> bool:
    try:
        from app.agents import chat_turn_relay
        return chat_turn_relay.has_viewer(conversation_id)
    except Exception:  # noqa: BLE001
        return True


# ── the registry ──────────────────────────────────────────────────────────

def open_hold(conversation_id: str, record: Dict[str, Any]) -> Hold:
    """A new hold for the conversation; an earlier open one is closed."""
    for h in _holds.values():
        if h.conversation_id == conversation_id:
            h.closed = True
    if len(_holds) > _MAX_HOLDS:
        for hid in [k for k, h in _holds.items() if h.closed]:
            _holds.pop(hid, None)
    hold = Hold(uuid.uuid4().hex, conversation_id, record)
    _holds[hold.id] = hold
    return hold


def get(hold_id: str) -> Optional[Hold]:
    return _holds.get(hold_id)


def open_for(conversation_id: Optional[str]) -> Optional[Hold]:
    return next((h for h in _holds.values()
                 if h.conversation_id == conversation_id and not h.closed), None)


def _option_items(record: Dict[str, Any], option_id: str) -> List[Dict[str, Any]]:
    for o in record.get("options") or []:
        if isinstance(o, dict) and o.get("id") == option_id:
            return [i for i in (o.get("items") or []) if isinstance(i, dict)]
    return []


def normalize(body: Dict[str, Any], record: Dict[str, Any]) -> Dict[str, Any]:
    """The answer reduced to what the record offered.  Raises ValueError on
    an unknown action.  A turn or file the card did not offer is dropped."""
    action = str((body or {}).get("action") or "")
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {list(ACTIONS)}")
    offered_turns = {i.get("turn"): int(i.get("tokens") or 0)
                     for i in _option_items(record, "mute_turns")}
    selected = {i.get("path"): int(i.get("tokens") or 0)
                for i in _option_items(record, "remove_selected_files")}
    auto = {i.get("path"): int(i.get("tokens") or 0)
            for i in _option_items(record, "remove_auto_files")}
    turns = sorted({t for t in (body.get("muteTurns") or [])
                    if isinstance(t, int) and t in offered_turns})
    files = [p for p in dict.fromkeys(body.get("removeFiles") or [])
             if isinstance(p, str) and p in selected]
    saved = sum(offered_turns[t] for t in turns) + sum(selected[p] for p in files)
    if body.get("removeAutoFiles"):
        files += [p for p in auto if p and p not in files]
        saved += sum(auto.values())
    return {"action": action, "muteTurns": turns, "removeFiles": files, "savedTokens": saved}


def answer(hold_id: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Record a person's answer.  None when the hold is unknown or no longer
    waiting.  Raises ValueError on a malformed answer."""
    hold = _holds.get(hold_id)
    if hold is None or hold.closed or hold.choices is not None:
        return None
    hold.choices = normalize(body, hold.record)
    return hold.choices


# ── applying the choices to the live turn ─────────────────────────────────

def _cut_file(text: str, path: str) -> Tuple[str, int]:
    """``text`` without the ``File: <path>`` section, and the characters
    removed.  A section whose end cannot be found is left alone."""
    header = f"File: {path}\n"
    start = 0 if text.startswith(header) else text.find("\n" + header)
    if start < 0:
        return text, 0
    if start > 0:
        start += 1
    body = start + len(header)
    ends = [e for e in ([text.find("\nFile: ", body)]
                        + [text.find(m, body) for m in END_MARKERS]) if e >= 0]
    if not ends:
        return text, 0
    end = min(ends) + 1                      # keep the newline before what follows
    return text[:start] + text[end:], end - start


def strip_files(system_content: Any, paths: Sequence[str]) -> Tuple[Any, List[str], int]:
    """System content without the given files' sections: ``(content,
    paths removed, characters removed)``.  Handles a string or a list of
    text blocks; the input is not mutated."""
    removed: List[str] = []
    chars = 0

    def cut(text: str) -> str:
        nonlocal chars
        for p in paths:
            text, n = _cut_file(text, p)
            if n:
                chars += n
                if p not in removed:
                    removed.append(p)
        return text

    if isinstance(system_content, str):
        return cut(system_content), removed, chars
    if isinstance(system_content, list):
        out = [({**b, "text": cut(b["text"])}
                if isinstance(b, dict) and isinstance(b.get("text"), str) else b)
               for b in system_content]
        return out, removed, chars
    return system_content, removed, chars


def mute_turns(conversation: List[Any], turns: Sequence[int]) -> Tuple[List[int], int]:
    """Remove the messages of the given turns (numbered as the collector
    numbers them) from ``conversation``, in place.  The turn in progress is
    never removed.  Returns ``(turns removed, characters removed)``."""
    from app.utils.overflow_collect import _chars, turn_spans
    spans = turn_spans(conversation)
    done: List[int] = []
    chars = 0
    for n in sorted(set(turns), reverse=True):
        if not 1 <= n < len(spans):          # len(spans) is the turn in progress
            continue
        s, e = spans[n - 1]
        chars += sum(_chars(m) for m in conversation[s:e])
        del conversation[s:e]
        done.append(n)
    return sorted(done), chars


def apply(conversation: List[Any], system_content: Any,
          choices: Dict[str, Any]) -> Tuple[Any, Dict[str, Any]]:
    """Apply a resume answer to the live turn.  ``conversation`` is changed
    in place; the new system content is returned with a summary."""
    muted, muted_chars = mute_turns(conversation, choices.get("muteTurns") or [])
    system_content, files, file_chars = strip_files(system_content, choices.get("removeFiles") or [])
    if muted or files:
        # This turn's replies were signed over the prompt as it was.
        from app.utils.image_result_compaction import strip_signed_thinking_after
        strip_signed_thinking_after(conversation, -1)
        # Shedding and the tool move each tell the model what left; so must
        # this, or it cites turns and files it no longer has.
        from app.utils.auto_handoff import _append_notice
        _append_notice(conversation, RESUME_NOTICE.format(what=_what(muted, files)))
    return system_content, {"mutedTurns": muted, "removedFiles": files,
                            "savedChars": muted_chars + file_chars}


def apply_automatic(conversation_id: Optional[str], conversation: List[Any],
                    record: Dict[str, Any], *, project_root: Optional[str] = None,
                    all_tools: Optional[Sequence[Any]] = None,
                    tools: Optional[Sequence[Any]] = None) -> Tuple[List[str], bool]:
    """Take the record's automatic steps (fold, tools within reach) on the
    live turn: ``(kinds taken, tools moved)``.

    The card's projection and its pre-selected turns count these as taken,
    but the executor's recovery takes them only when they are enough by
    themselves.  A resume that skipped them sent more than the person chose
    against and was refused again."""
    kinds = {s.get("kind") for s in (record.get("steps") or []) if isinstance(s, dict)}
    taken: List[str] = []
    retool = False
    if "fold" in kinds and conversation_id:
        from app.utils import overflow_resend
        n, _chars = overflow_resend.fold_all(conversation_id, conversation)
        if n:
            taken.append("fold")
    if "tools_within_reach" in kinds and conversation_id and all_tools and tools:
        from app.utils import overflow_tool_move
        from app.utils.auto_handoff import _append_notice
        from app.utils.mcp_ondemand import is_native_search_request
        moved = overflow_tool_move.apply(project_root, conversation_id, overflow_tool_move.plan_for(
            project_root, conversation_id, conversation, all_tools, tools))
        if moved:
            _append_notice(conversation, overflow_tool_move.notice(
                moved, is_native_search_request(tools)))
            taken.append("tools")
            retool = True
    return taken, retool


def _what(muted: Sequence[int], files: Sequence[str]) -> str:
    parts = []
    if muted:
        parts.append("earlier turn" + ("s " if len(muted) != 1 else " ")
                     + ", ".join(str(t) for t in muted) + " were muted")
    if files:
        parts.append("file" + ("s " if len(files) != 1 else " ") + ", ".join(files)
                     + " were removed from context")
    return "; ".join(parts)


def holds_this_turn(conversation_id: Optional[str]) -> int:
    from app.utils import overflow_resend
    return sum(1 for a in overflow_resend.attempt_history(conversation_id)
               if str(a.get("recovery", "")).startswith(HOLD_RECOVERY))


def _line(summary: Dict[str, Any], saved_tokens: int) -> str:
    did = []
    if "fold" in summary.get("automatic", ()):
        did.append("folded older tool hunts")
    if "tools" in summary.get("automatic", ()):
        did.append("moved unused tools within reach")
    if summary["mutedTurns"]:
        n = len(summary["mutedTurns"])
        did.append(f"muted {n} earlier turn{'s' if n != 1 else ''}")
    if summary["removedFiles"]:
        n = len(summary["removedFiles"])
        did.append(f"removed {n} file{'s' if n != 1 else ''}")
    what = " and ".join(did) or "changed nothing"
    return (f"\n\n⚠️ **Context Recovery:** As chosen, Ziya {what} "
            f"(about {saved_tokens / 1000:,.0f}k tokens) and sent the request again.\n\n")


# ── the hold ──────────────────────────────────────────────────────────────

async def hold_turn(conversation_id: Optional[str], conversation: List[Any],
                    system_content: Any, chunk: Dict[str, Any], *,
                    cancel_requested: Optional[Callable[[], bool]] = None,
                    ttl_s: float = TTL_S, project_root: Optional[str] = None,
                    all_tools: Optional[Sequence[Any]] = None,
                    tools: Optional[Sequence[Any]] = None) -> AsyncGenerator[Dict[str, Any], None]:
    """Yield stream events while a person decides, ending with a
    ``DECISION`` item: ``{"resume": bool, "quiet": bool, "outcome",
    "system_content", "line", "retool"}``.  ``resume``: the choices and the
    record's automatic steps were applied, send again; ``retool``: tools were
    moved, rebuild the tool list first.  ``quiet``: end the turn without the
    error (hand off).  Never raises; a failure is a decision not to resume."""
    record = chunk.get("recovery") if isinstance(chunk, dict) else None
    if not conversation_id or not isinstance(record, dict):
        yield {"type": DECISION, "resume": False, "quiet": False, "outcome": "no_record"}
        return
    if holds_this_turn(conversation_id) >= MAX_HOLDS_PER_TURN:
        logger.warning(f"🧯 OVERFLOW_HOLD: {conversation_id[:8]} held {MAX_HOLDS_PER_TURN} "
                       "times this turn; ending in the error")
        yield {"type": DECISION, "resume": False, "quiet": False, "outcome": "hold_limit"}
        return
    hold = open_hold(conversation_id, record)
    outcome = "expired"
    try:
        yield {"type": EVENT, "state": "opened", "hold_id": hold.id, "recovery": record}
        logger.info(f"🧯 OVERFLOW_HOLD: {conversation_id[:8]} held for a decision ({hold.id[:8]})")
        from app.agents.chat_turn_relay import held
        beat = time.time()
        async with held(conversation_id, f"context_recovery:{hold.id}"):
            while time.time() - hold.opened_at < ttl_s:
                if hold.choices is not None:
                    outcome = hold.choices["action"]
                    break
                if hold.closed:
                    outcome = "superseded"
                    break
                if cancel_requested is not None and cancel_requested():
                    outcome = "cancelled"
                    break
                if not _has_viewer(conversation_id):
                    outcome = "no_viewer"
                    break
                if time.time() - beat > HEARTBEAT_S:
                    beat = time.time()
                    yield {"type": "heartbeat", "heartbeat": True}
                await asyncio.sleep(POLL_S)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"🧯 OVERFLOW_HOLD: wait failed for {conversation_id[:8]}: {exc!r}")
        outcome = "failed"
    finally:
        hold.closed = True

    decision: Dict[str, Any] = {"type": DECISION, "resume": False,
                                "quiet": outcome == "handoff", "outcome": outcome}
    if outcome == "resume":
        try:
            new_system, summary = apply(conversation, system_content, hold.choices or {})
            taken, retool = apply_automatic(conversation_id, conversation, record,
                                            project_root=project_root,
                                            all_tools=all_tools, tools=tools)
            summary["automatic"] = taken
            if summary["mutedTurns"] or summary["removedFiles"] or taken:
                from app.utils.handoff_prelude import pop_context_overflow
                pop_context_overflow(conversation_id)
                from app.utils import overflow_resend
                last = (record.get("attempts") or [{}])[-1]
                overflow_resend.record_attempt(
                    conversation_id, int(last.get("iteration") or 0), int(last.get("tokens") or 0),
                    HOLD_RECOVERY + ":" + "+".join(
                        [k for k, v in (("mute", summary["mutedTurns"]),
                                        ("files", summary["removedFiles"])) if v] + taken))
                decision.update(resume=True, system_content=new_system, summary=summary,
                                retool=retool,
                                line=_line(summary, int((hold.choices or {}).get("savedTokens") or 0)))
            else:
                decision["outcome"] = outcome = "nothing_applied"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"🧯 OVERFLOW_HOLD: apply failed for {conversation_id[:8]}: {exc!r}")
            decision["outcome"] = outcome = "failed"
    logger.info(f"🧯 OVERFLOW_HOLD: {conversation_id[:8]} hold ended: {outcome}")
    yield {"type": EVENT, "state": "closed", "hold_id": hold.id, "outcome": outcome}
    yield decision
