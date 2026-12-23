"""Recover a request the provider refused as larger than the context window,
inside the turn that sent it (design/context-overflow-recovery.md, step 2).

Before this, a refused request ended a person's turn in ``context_size_error``
and the work of the turn's tool calls was lost.  On a machine measured in
November 2026, 117 of 182 refusals came mid-turn, at a median 4.4k tokens
over a 1M window, and 126 were the last call their conversation ever made.

``recover`` is called by the streaming executor when a request is refused.
In order:

  1. Fold.  ``rewrite_tool_history`` stashes, each turn, the spans of older
     tool output it left unfolded (``stash``).  They are folded in the live
     message list, oldest first, only until the prompt is projected to fit.
     Lossless: each placeholder carries its ``recall_tributary`` handle.
  2. Move tools the conversation never called within reach
     (app/utils/overflow_tool_move.py), when folding is not enough and the
     caller passes its tool list.  Conversation layer only.  The result
     carries ``retool``: the caller rebuilds its tool list before sending.
  3. Set aside the tool results of the turn in progress that the model has
     already answered after, oldest first: each is kept whole in the
     retained-result store (app/utils/tool_result_store.py) and replaced by
     a stub naming its ``tr-`` handle, which ``tool_result_read`` pages
     back.  Lossless.  The results the refused request added (the ones the
     model has not read yet) are not touched by this step.  Needs the
     caller's ``project_root`` and the reader tool in the request.
  4. Shed, for a turn a person sent, when that is not enough: the tool
     results the refused request added are replaced by a stub and the model
     is told to fetch what it needs in smaller pieces.  A server-started turn
     is left to ``auto_handoff.on_rejection``, which sheds and hands off.

Nothing is changed unless the projection fits.  At most ``MAX_PER_TURN``
recoveries per turn.  Returns what was done, with a line for the user that
is never replayed to the model (``tool_history_rewrite._NOTICE_HEADERS``).

Not here yet: the card, muting, moving skills.
"""
from __future__ import annotations

import copy
import os
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logging_utils import logger

MAX_PER_TURN = 3
# Estimates of what a fold saves are inflated by this before they are
# trusted: a re-send that lands slightly over is refused again.
SAFETY = 1.25
FALLBACK_CHARS_PER_TOKEN = 4.0
LINE_HEADER = "Context Recovery"
_MAX_CONVERSATIONS = 1024

Alternate = Tuple[str, str, str]          # rendered span, placeholder, handle

_alternates: Dict[str, List[Alternate]] = {}
_attempts: Dict[str, int] = {}
# conversation_id -> the turn's refused requests so far, oldest first:
# ``{"iteration", "tokens", "outcome": "refused", "recovery"}``.  Fed to
# the planner as ``prior_attempts`` so a second refusal's record (and the
# card's strip) carries the whole history, not only the latest request.
_history: Dict[str, List[Dict[str, Any]]] = {}
# Conversations with a recover_async call in flight.  Changed on the event
# loop only.
_recovering: set = set()

SHED_NOTICE = (
    "Added by Ziya; the user did not type this. The model provider refused "
    "the last request because the prompt was larger than the context window. "
    "{n} of the most recent tool result(s) ({chars:,} characters) were removed "
    "from your context to make room; the calls ran. If you still need that "
    "output, get it in a smaller piece (a line range, a narrower search, "
    "head or tail), not with the same call. The user has been shown a note "
    "about this; do not explain it again."
)


def enabled() -> bool:
    return os.environ.get("ZIYA_OVERFLOW_RECOVERY", "").strip().lower() not in (
        "0", "false", "off", "no")


def stash(conversation_id: Optional[str], alternates: List[Alternate]) -> None:
    """Called once per turn, when its history is prepared: what a refused
    request may still fold, and a fresh recovery count."""
    if not conversation_id:
        return
    if len(_alternates) > _MAX_CONVERSATIONS:
        # A recovery in flight (recover_async, on a store-pool thread) reads
        # its conversation's entries: those are kept, and nothing is cleared
        # and re-added, so the thread never sees its key missing.
        for table in (_alternates, _attempts, _history):
            for key in [k for k in table if k not in _recovering]:
                del table[key]
    _alternates[conversation_id] = list(alternates)
    _attempts[conversation_id] = 0
    _history[conversation_id] = []


def record_attempt(conversation_id: Optional[str], iteration: int, tokens: int,
                   recovery: str) -> None:
    """Note a refused request of the current turn and what was done about
    it (``fold``, ``fold+shed``, ``hold:mute+files``, ...)."""
    if conversation_id:
        _history.setdefault(conversation_id, []).append(
            {"iteration": int(iteration), "tokens": int(tokens), "outcome": "refused",
             "recovery": recovery})


def attempt_history(conversation_id: Optional[str]) -> List[Dict[str, Any]]:
    """The current turn's refused requests so far, oldest first."""
    return [dict(a) for a in (_history.get(conversation_id or "") or [])]


def _reset_for_tests() -> None:
    _alternates.clear()
    _attempts.clear()
    _history.clear()


# ── the live message list ─────────────────────────────────────────────────

def _replace_in_message(msg: Dict[str, Any], old: str, new: str) -> bool:
    content = msg.get("content")
    if isinstance(content, str):
        if old in content:
            msg["content"] = content.replace(old, new, 1)
            return True
        return False
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str) \
                    and old in block["text"]:
                block["text"] = block["text"].replace(old, new, 1)
                return True
    return False


def _locate(conversation: List[Any], alternates: List[Alternate]) -> List[Tuple[int, Alternate]]:
    """Each alternate that is present in ``conversation``, with the index of
    the assistant message holding it.  Alternates and messages are both in
    history order, so one forward pass is enough."""
    found: List[Tuple[int, Alternate]] = []
    start = 0
    for alt in alternates:
        for i in range(start, len(conversation)):
            msg = conversation[i]
            if not isinstance(msg, dict) or msg.get("role") != "assistant":
                continue
            content = msg.get("content")
            texts = ([content] if isinstance(content, str) else
                     [b.get("text") for b in content
                      if isinstance(b, dict) and isinstance(b.get("text"), str)]
                     if isinstance(content, list) else [])
            if any(alt[0] in t for t in texts):
                found.append((i, alt))
                start = i
                break
    return found


def fold_all(conversation_id: Optional[str], conversation: List[Any]) -> Tuple[int, int]:
    """Fold every span stashed for the turn, in place; ``(spans, chars saved)``.
    For the unattended ladder (app/utils/overflow_unattended.py), whose
    plan folds everything eligible before it takes a lossy rung."""
    located = _locate(conversation, _alternates.get(conversation_id or "") or [])
    saved = 0
    first: Optional[int] = None
    taken: List[Alternate] = []
    for i, alt in located:
        if _replace_in_message(conversation[i], alt[0], alt[1]):
            saved += len(alt[0]) - len(alt[1])
            taken.append(alt)
            first = i if first is None else min(first, i)
    if taken:
        from app.utils import tool_history_rewrite as thr
        from app.utils.image_result_compaction import strip_signed_thinking_after
        _alternates[conversation_id] = [a for a in _alternates[conversation_id] if a not in taken]
        thr.record_fold_savings(conversation_id, thr._fold_savings.get(conversation_id, 0) + saved)
        strip_signed_thinking_after(conversation, first)
    return len(taken), saved


def _sheddable(conversation: List[Any]) -> int:
    """Characters ``shed_latest_tool_results`` would remove; changes nothing."""
    from app.utils.auto_handoff import _ASSISTANT_ROLES, shed_latest_tool_results
    last = next((i for i in range(len(conversation) - 1, -1, -1)
                 if isinstance(conversation[i], dict)
                 and conversation[i].get("role") in _ASSISTANT_ROLES), -1)
    if last < 0:
        return 0
    return sum(shed_latest_tool_results(copy.deepcopy(conversation[last:])))


# ── this turn's earlier tool results ──────────────────────────────────────

TURN_FOLD_STUB = (
    "[Ziya: this tool result ({chars:,} characters) was set aside because the "
    "prompt no longer fit in the model's context window. The call ran and you "
    "have already replied after reading it. Its full text is kept as {handle}: "
    "read the part you need with tool_result_read(handle='{handle}', offset=0). "
    "Do not repeat the call to get it back.]"
)
_STUB_CHARS = len(TURN_FOLD_STUB) + 80

# (message index, dict whose "content" is replaced, format, text, call id, tool name)
TurnResult = Tuple[int, Dict[str, Any], str, str, str, str]


def _result_text(content: Any) -> Optional[str]:
    """The text of a tool result, or None when it holds anything but text
    (an image, a JSON block): those are left as they are."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not content:
        return None
    parts: List[str] = []
    for block in content:
        if not (isinstance(block, dict) and isinstance(block.get("text"), str)
                and block.get("type", "text") == "text"):
            return None
        parts.append(block["text"])
    return "\n".join(parts)


def _tool_names(conversation: List[Any]) -> Dict[str, str]:
    """Call id -> tool name, from the assistant messages of all three formats."""
    names: Dict[str, str] = {}
    for msg in conversation:
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("id"):
                fn = call.get("function")
                names[str(call["id"])] = str((fn.get("name") if isinstance(fn, dict) else "") or "")
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("id"):
                names[str(block["id"])] = str(block.get("name") or "")
            elif isinstance(block.get("toolUse"), dict) and block["toolUse"].get("toolUseId"):
                names[str(block["toolUse"]["toolUseId"])] = str(block["toolUse"].get("name") or "")
    return names


def _turn_results(conversation: List[Any]) -> List[TurnResult]:
    """Tool results the model has already replied after (those before the
    last assistant message), oldest first.  Text only, and only from
    SHED_MIN_CHARS up.  The results after the last assistant message are
    the ones the refused request added; shedding handles those."""
    from app.utils.auto_handoff import _ASSISTANT_ROLES, SHED_MIN_CHARS
    last = next((i for i in range(len(conversation) - 1, -1, -1)
                 if isinstance(conversation[i], dict)
                 and conversation[i].get("role") in _ASSISTANT_ROLES), -1)
    if last <= 0:
        return []
    names = _tool_names(conversation[:last + 1])
    out: List[TurnResult] = []

    def offer(i: int, target: Dict[str, Any], fmt: str, use_id: Any) -> None:
        text = _result_text(target.get("content"))
        if text is None or len(text) < SHED_MIN_CHARS or text.startswith("[Ziya:"):
            return
        use_id = str(use_id or "")
        out.append((i, target, fmt, text, use_id, names.get(use_id, "")))

    for i, msg in enumerate(conversation[:last]):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "tool":                       # OpenAI format
            offer(i, msg, "openai", msg.get("tool_call_id"))
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":          # Anthropic format
                offer(i, block, "anthropic", block.get("tool_use_id"))
            elif isinstance(block.get("toolResult"), dict):  # Converse format
                offer(i, block["toolResult"], "converse", block["toolResult"].get("toolUseId"))
    return out


def _reader_ok(tools: Optional[List[Any]]) -> bool:
    """Whether the model can page a retained result back in this request."""
    try:
        from app.utils.retained_result_presentation import reader_available
        return reader_available(tools or None)
    except Exception:  # noqa: BLE001
        return False


def _retain_result(text: str, project_root: str, conversation_id: str,
                   tool_use_id: str, tool_name: str) -> Optional[str]:
    """Keep ``text`` in the retained-result store; its handle, or None when
    it could not be kept (the result is then left in the prompt)."""
    try:
        from app.utils.tool_result_store import retain
        return retain(text, project_root=project_root, conversation_id=conversation_id,
                      tool_use_id=tool_use_id or "overflow", tool_name=tool_name or "tool")["handle"]
    except Exception:  # noqa: BLE001 - never expose store errors; the result stays
        return None


def _chars_per_token(tokens: int, payload_chars: int) -> float:
    """Chars per token of the refused payload, erring high (a high figure
    folds more)."""
    if tokens <= 0 or payload_chars <= 0:
        return FALLBACK_CHARS_PER_TOKEN
    try:
        from app.utils.tool_history_rewrite import _payload_ratio
        own = _payload_ratio(tokens, payload_chars)
    except Exception:  # noqa: BLE001
        own = None
    if own:
        return own
    raw = payload_chars / tokens
    return raw if 1.0 <= raw <= 8.0 else FALLBACK_CHARS_PER_TOKEN


def _k(tokens: float) -> str:
    return f"{tokens / 1000:,.0f}k"


def _line(tokens: int, limit: int, folded: int, fold_tokens: int,
          shed: int, shed_tokens: int, moved: Any = (), move_tokens: int = 0,
          aside: int = 0, aside_tokens: int = 0) -> str:
    did = []
    if folded:
        did.append(f"folded {folded} older tool hunt{'s' if folded != 1 else ''} "
                   f"(about {_k(fold_tokens)} tokens; the model can recall them)")
    if moved:
        n = sum(len(m.moved) for m in moved)
        did.append(f"moved {n} unused tool{'s' if n != 1 else ''} from "
                   f"{', '.join(m.server for m in moved)} within reach for this conversation "
                   f"(about {_k(move_tokens)} tokens; the model can still find and call them)")
    if aside:
        did.append(f"set aside {aside} earlier tool result{'s' if aside != 1 else ''} of this turn "
                   f"(about {_k(aside_tokens)} tokens; kept whole, the model can read them back)")
    if shed:
        did.append(f"removed this turn's {shed} newest tool result{'s' if shed != 1 else ''} "
                   f"(about {_k(shed_tokens)} tokens; the model was told to fetch smaller pieces)")
    return (f"\n\n⚠️ **{LINE_HEADER}:** The model refused the prompt as too large "
            f"({_k(tokens)} of {_k(limit)} tokens). Ziya {'; '.join(did)}, "
            f"then sent it again.\n\n")


# ── entry point ───────────────────────────────────────────────────────────

def recover(conversation_id: Optional[str], conversation: List[Any], iteration: int,
            error: Any = "", *, system_content: Any = None, limit: Optional[int] = None,
            server_turn: Optional[bool] = None, background: bool = False,
            all_tools: Optional[List[Any]] = None, tools: Optional[List[Any]] = None,
            project_root: Optional[str] = None, allow_tool_move: bool = True
            ) -> Optional[Dict[str, Any]]:
    """Make room in ``conversation`` (in place) for a refused request.
    Returns ``{"line", "steps", "tokens", "limit", "projectedTokens",
    "retool"}`` when the request should be sent again, None when nothing was
    changed.  ``all_tools`` (tool objects) and ``tools`` (the request's
    tools array) allow the tool move; with ``retool`` true the caller must
    rebuild both before it sends.  Never raises."""
    try:
        return _recover(conversation_id, conversation, iteration, error,
                        system_content, limit, server_turn, background,
                        all_tools, tools, project_root, allow_tool_move)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"🧯 OVERFLOW_RECOVERY: failed for {str(conversation_id)[:8]}: {exc!r}")
        return None


async def recover_async(conversation_id: Optional[str], conversation: List[Any],
                        iteration: int, error: Any = "", **kwargs: Any
                        ) -> Optional[Dict[str, Any]]:
    """``recover`` for a caller on the event loop: the same arguments and
    result, run on the retained-result store's pool.

    Setting results aside writes each one to the store, and every write
    waits for the store's file lock, which the periodic sweep and other Ziya
    processes also take.  Called on the loop, that wait stopped the server
    for every conversation (stall report of 2026-12-18: 17 results set
    aside while the sweep was evicting).  The caller's turn is suspended
    for the duration, so nothing else changes ``conversation`` meanwhile.
    Never raises.
    """
    from app.utils.tool_result_store import run_on_store_pool
    if conversation_id:
        _recovering.add(conversation_id)
    try:
        return await run_on_store_pool(recover, conversation_id, conversation, iteration,
                                       error, **kwargs)
    except Exception as exc:  # noqa: BLE001 -- e.g. the pool is shut down
        logger.warning(f"🧯 OVERFLOW_RECOVERY: failed for {str(conversation_id)[:8]}: {exc!r}")
        return None
    finally:
        _recovering.discard(conversation_id)


def _recover(conversation_id, conversation, iteration, error, system_content,
             limit, server_turn, background, all_tools=None, tools=None,
             project_root=None, allow_tool_move=True) -> Optional[Dict[str, Any]]:
    if background or not conversation_id or not enabled():
        return None
    if conversation_id not in _attempts or _attempts[conversation_id] >= MAX_PER_TURN:
        return None
    from app.utils import tool_history_rewrite as thr
    from app.utils.context_debug import (
        _measure_conversation_chars, _measure_system_chars, parse_provider_token_rejection)
    from app.utils.overflow_recovery import FIT_MARGIN

    reported = parse_provider_token_rejection(str(error))
    if reported:
        tokens, limit = reported
    else:
        if not limit:
            # The executor records the refusal (against the user's ceiling)
            # just before it calls here.
            from app.utils.handoff_prelude import get_context_pressure_detail
            hit = get_context_pressure_detail(conversation_id)
            limit = hit[1] if hit else None
        if not limit:
            return None
        tokens = int(limit)                 # at least the limit was sent
    limit = int(limit)
    payload_chars = _measure_system_chars(system_content) + _measure_conversation_chars(conversation)
    cpt = _chars_per_token(tokens, payload_chars)
    # ``must_chars`` is the overshoot itself: what has to leave for the
    # projection to be under the fit margin, which is the planner's test
    # (overflow_recovery.plan).  ``need_chars`` pads it: how much is taken
    # when that much is available.
    must_chars = (tokens - FIT_MARGIN * limit) * cpt
    need_chars = must_chars * SAFETY
    if need_chars <= 0:
        return None

    located = _locate(conversation, _alternates.get(conversation_id) or [])
    fold_avail = sum(len(a[0]) - len(a[1]) for _i, a in located)
    if server_turn is None:
        from app.utils import chat_spawn
        server_turn = chat_spawn.is_server_turn(conversation_id)
    moves: List[Any] = []
    if fold_avail < need_chars and allow_tool_move and all_tools and tools:
        from app.utils import overflow_tool_move
        moves = overflow_tool_move.plan_for(project_root, conversation_id, conversation,
                                            all_tools, tools)
    move_avail = sum(m.chars for m in moves)
    # This turn's results the model has already replied after: kept whole
    # behind a handle, so taking them loses nothing either.
    aside: List[TurnResult] = []
    if fold_avail + move_avail < need_chars and project_root and _reader_ok(tools):
        aside = _turn_results(conversation)
    aside_avail = sum(max(0, len(r[3]) - _STUB_CHARS) for r in aside)
    shed_avail = 0
    # Folding and the tool move lose nothing.  When they cover the overshoot
    # but not the padded target, all of them are taken and the request is
    # sent again: the planner calls that prompt recovered, so declining here
    # left the refusal with no recovery and no card (2026-12-04: 137k
    # movable characters against a padded target of 154k ended a turn in the
    # bare error).  Only below the overshoot is anything lossy considered.
    if fold_avail + move_avail + aside_avail < must_chars:
        # A server-started turn that folding and the tool move cannot save
        # is handed off (auto_handoff.on_rejection); at a turn's start
        # nothing can be shed.
        if server_turn or iteration <= 0:
            return None
        shed_avail = _sheddable(conversation)
        if fold_avail + move_avail + aside_avail + shed_avail < need_chars:
            return None

    steps: List[Dict[str, Any]] = []
    saved = 0
    first_changed: Optional[int] = None
    taken: List[Alternate] = []
    for i, alt in located:
        if saved >= need_chars:
            break
        if _replace_in_message(conversation[i], alt[0], alt[1]):
            saved += len(alt[0]) - len(alt[1])
            taken.append(alt)
            first_changed = i if first_changed is None else min(first_changed, i)
    if taken:
        _alternates[conversation_id] = [a for a in _alternates[conversation_id] if a not in taken]
        steps.append({"kind": "fold", "summary": f"Folded {len(taken)} older tool hunts",
                      "items": [a[2] for a in taken], "savedTokens": int(saved / cpt),
                      "undoable": False})
        # Next turn's gate adds these back to find the unfolded size.
        thr.record_fold_savings(conversation_id, thr._fold_savings.get(conversation_id, 0) + saved)
        # Replies of this turn were signed over the unfolded history.
        from app.utils.image_result_compaction import strip_signed_thinking_after
        strip_signed_thinking_after(conversation, first_changed)

    moved: List[Any] = []
    moved_chars = 0
    if saved < need_chars and moves:
        from app.utils import overflow_tool_move
        from app.utils.auto_handoff import _append_notice
        from app.utils.mcp_ondemand import is_native_search_request
        wanted = []
        for m in moves:
            if saved + sum(w.chars for w in wanted) >= need_chars:
                break
            wanted.append(m)
        moved = overflow_tool_move.apply(project_root, conversation_id, wanted)
        if moved:
            moved_chars = sum(m.chars for m in moved)
            _append_notice(conversation, overflow_tool_move.notice(
                moved, is_native_search_request(tools)))
            steps.append({
                "kind": "tools_within_reach",
                "summary": f"Moved {sum(len(m.moved) for m in moved)} unused tools within reach",
                "items": [{"key": f"mcp:{m.server}", "count": len(m.moved),
                           "kept": list(m.keep), "tokens": int(m.chars / cpt)} for m in moved],
                "savedTokens": int(moved_chars / cpt), "undoable": True})

    set_aside: List[str] = []
    aside_chars = 0
    first_aside: Optional[int] = None
    for i, target, fmt, text, use_id, name in aside:
        if saved + moved_chars + aside_chars >= need_chars:
            break
        handle = _retain_result(text, project_root, conversation_id, use_id, name)
        if not handle:
            continue
        stub = TURN_FOLD_STUB.format(chars=len(text), handle=handle)
        target["content"] = [{"text": stub}] if fmt == "converse" else stub
        aside_chars += len(text) - len(stub)
        set_aside.append(handle)
        first_aside = i if first_aside is None else min(first_aside, i)
    if set_aside:
        steps.append({"kind": "fold_turn_results",
                      "summary": f"Set aside {len(set_aside)} earlier tool results of this turn",
                      "items": list(set_aside), "savedTokens": int(aside_chars / cpt),
                      "undoable": False})
        # Replies after the first changed result were signed over its full text.
        from app.utils.image_result_compaction import strip_signed_thinking_after
        strip_signed_thinking_after(conversation, first_aside)

    lossless = saved + moved_chars + aside_chars
    shed: List[int] = []
    # Results are shed when the lossless steps fell short of the overshoot
    # (a move or a retention that could not be written), or when shedding
    # was the plan.
    if lossless < must_chars or (shed_avail and lossless < need_chars):
        from app.utils.auto_handoff import _append_notice, shed_latest_tool_results
        shed = shed_latest_tool_results(conversation)
        if shed:
            _append_notice(conversation, SHED_NOTICE.format(n=len(shed), chars=sum(shed)))
            steps.append({"kind": "shed_results",
                          "summary": f"Removed {len(shed)} of this turn's newest tool results",
                          "items": [], "savedTokens": int(sum(shed) / cpt), "undoable": False})
    if not steps:
        return None

    _attempts[conversation_id] += 1
    record_attempt(conversation_id, iteration, tokens, "+".join(s["kind"] for s in steps))
    # Handled here: after_turn must not treat the turn as ended by overflow.
    from app.utils.handoff_prelude import pop_context_overflow
    pop_context_overflow(conversation_id)
    fold_tokens, shed_tokens = int(saved / cpt), int(sum(shed) / cpt)
    move_tokens = int(moved_chars / cpt)
    aside_tokens = int(aside_chars / cpt)
    projected = max(0, tokens - fold_tokens - move_tokens - aside_tokens - shed_tokens)
    logger.warning(
        f"🧯 OVERFLOW_RECOVERY: {conversation_id[:8]} refused at {tokens:,}/{limit:,} "
        f"(iteration {iteration}); folded {len(taken)} span(s) (~{fold_tokens:,} tokens), "
        f"moved {len(moved)} server(s) within reach (~{move_tokens:,} tokens), "
        f"set aside {len(set_aside)} earlier result(s) (~{aside_tokens:,} tokens), "
        f"shed {len(shed)} result(s) (~{shed_tokens:,} tokens); re-sending at ~{projected:,}")
    return {"line": _line(tokens, limit, len(taken), fold_tokens, len(shed), shed_tokens,
                          moved, move_tokens, len(set_aside), aside_tokens),
            "retool": bool(moved), "steps": steps, "tokens": tokens, "limit": limit, "projectedTokens": projected,
            "attempt": _attempts[conversation_id]}
