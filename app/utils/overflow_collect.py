"""Fill the overflow recovery planner's ``Inputs`` from a refused turn
(design/context-overflow-recovery.md, build step 1: the collector).

``collect`` reads the executor's live message list, the system content, the
request's tools and the chat record, and returns
``overflow_recovery.Inputs``; ``record_for`` is ``plan(collect(...))``.
Nothing is changed.  Every figure is in tokens of the refused prompt: sizes
are measured in characters and divided by the refused payload's own
characters per token.

What is measured, and how:

  turns       a turn starts at a user message that is not a tool result and
              not a harness notice.  The last one is the turn being
              recovered (``current``); its ``tokens`` are the message alone.
  protected   turn 1 of a spawned conversation or an automatic continuation
              (it carries the assignment).  A report the model has not read
              is always in the current turn: posts that precede a human
              message are folded into it (chat_post.fold_peer_posts), and
              the current turn is never muted.
  tool output this turn: tool_result blocks from the current turn's start.
              Earlier: the re-encoded result envelopes in assistant text.
  files       the record's files plus the turn's selection, with owner
              (context_budget.system_owner), size and last touch.
  overhead    tool definitions in the prompt, plus system text that is not
              file content.  The AST index is not separated from it.

Not exact: file sizes are the fast estimate, so ``overhead`` absorbs the
difference between that estimate and the system text actually sent.
"""
from __future__ import annotations

import copy
import dataclasses
import json
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.utils.logging_utils import logger
from app.utils.overflow_recovery import (
    Capability, FileItem, Inputs, Settings, TurnItem, plan,
)

_ENVELOPE_RE = re.compile(r'[‹\[]tool_result\b[^›\n]*›\n(.*?)\n[‹\[]/tool_result›', re.DOTALL)
_NOTICE_PREFIXES = ("[System:", "[User feedback]:")
PREVIEW_CHARS = 80
LARGEST_RESULTS = 4


# ── the live message list ─────────────────────────────────────────────────

def _is_tool_result_block(b: Any) -> bool:
    return isinstance(b, dict) and (b.get("type") == "tool_result" or isinstance(b.get("toolResult"), dict))


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def is_human_message(msg: Any) -> bool:
    """A user message a person (or a post) wrote: not tool results, not a
    notice the harness appended."""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return False
    content = msg.get("content")
    if isinstance(content, list) and any(_is_tool_result_block(b) for b in content):
        return False
    text = _text_of(content).lstrip()
    return bool(text) and not text.startswith(_NOTICE_PREFIXES)


def _chars(msg: Any) -> int:
    try:
        return len(str(msg.get("content", "") if isinstance(msg, dict) else msg))
    except Exception:  # noqa: BLE001
        return 0


def turn_spans(conversation: Sequence[Any]) -> List[Tuple[int, int]]:
    """``(start, end)`` index pairs, one per turn, in order.  Messages before
    the first human message belong to no turn."""
    starts = [i for i, m in enumerate(conversation) if is_human_message(m)]
    return [(s, starts[k + 1] if k + 1 < len(starts) else len(conversation))
            for k, s in enumerate(starts)]


def _envelope_chars(conversation: Sequence[Any], end: int) -> int:
    total = 0
    for msg in conversation[:end]:
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            text = _text_of(msg.get("content"))
            if "tool_result" in text:
                total += sum(len(b) for b in _ENVELOPE_RE.findall(text))
    return total


def _largest_results(conversation: Sequence[Any], start: int, cpt: float) -> Tuple[Tuple[str, int], ...]:
    """The largest tool results of the current turn, labelled by tool name."""
    from app.utils.auto_handoff import _text_size
    names: Dict[str, str] = {}
    sized: List[Tuple[str, int]] = []
    for msg in conversation[start:]:
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and call.get("id"):
                names[call["id"]] = str(fn.get("name") or "")
        content = msg.get("content")
        if msg.get("role") == "tool":
            sized.append((names.get(msg.get("tool_call_id"), "tool"), _text_size(content)))
        if not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("id"):
                names[b["id"]] = str(b.get("name") or "")
            elif isinstance(b.get("toolUse"), dict):
                names[b["toolUse"].get("toolUseId")] = str(b["toolUse"].get("name") or "")
            elif b.get("type") == "tool_result":
                sized.append((names.get(b.get("tool_use_id"), "tool"), _text_size(b.get("content"))))
            elif isinstance(b.get("toolResult"), dict):
                inner = b["toolResult"]
                sized.append((names.get(inner.get("toolUseId"), "tool"), _text_size(inner.get("content"))))
    sized.sort(key=lambda t: -t[1])
    return tuple((name or "tool", int(chars / cpt)) for name, chars in sized[:LARGEST_RESULTS] if chars)


# ── the record ────────────────────────────────────────────────────────────

def _files(record: Optional[Dict[str, Any]], selection: Sequence[str],
           project_root: Optional[str]) -> Tuple[FileItem, ...]:
    from app.utils import context_budget as cb
    record = record or {}
    paths: List[str] = []
    for p in list(cb._strs(record.get("additionalFiles"))) + list(selection or []):
        if isinstance(p, str) and p and p not in paths:
            paths.append(p)
    touches = cb._dict(record.get(cb.TOUCH_FIELD))
    out = []
    for p in paths:
        tokens = cb._file_tokens(p, project_root)
        if tokens <= 0:
            continue                       # a folder, or a file that is gone
        touch = touches.get(p)
        out.append(FileItem(p, int(tokens), cb.system_owner(record, p),
                            int(touch) if isinstance(touch, (int, float)) and touch else None))
    return tuple(out)


def _selection(conversation_id: str, record: Optional[Dict[str, Any]]) -> List[str]:
    try:
        from app.utils import chat_spawn
        from app.utils.conversation_selection import get_selection
        stored = get_selection(record) if record else None
        return list(stored) if stored is not None else chat_spawn.turn_files(conversation_id)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"overflow collect: selection unavailable: {e}")
        return []


def _carries_assignment(record: Optional[Dict[str, Any]]) -> bool:
    if not record:
        return False
    handoff = record.get("handoff")
    return bool(record.get("spawnedBy")) or (
        isinstance(handoff, dict) and isinstance(handoff.get("auto"), dict))


# ── entry points ──────────────────────────────────────────────────────────

def refused_size(conversation_id: Optional[str], error: Any,
                 limit: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """``(tokens, limit)`` of the refused request: the provider's own figures
    when its message carries them, else the limit the executor recorded the
    refusal against (the limit is then the floor of what was sent)."""
    from app.utils.context_debug import parse_provider_token_rejection
    reported = parse_provider_token_rejection(str(error))
    if reported:
        return int(reported[0]), int(reported[1])
    if not limit:
        from app.utils.handoff_prelude import get_context_pressure_detail
        hit = get_context_pressure_detail(conversation_id)
        limit = hit[1] if hit else None
    return (int(limit), int(limit)) if limit else None


def collect(conversation_id: Optional[str], conversation: Sequence[Any],
            system_content: Any = None, iteration: int = 0, error: Any = "", *,
            limit: Optional[int] = None, project_root: Optional[str] = None,
            all_tools: Optional[Sequence[Any]] = None, tools: Optional[Sequence[Any]] = None,
            server_turn: Optional[bool] = None,
            prior_attempts: Sequence[Dict[str, Any]] = (),
            record: Optional[Dict[str, Any]] = None,
            selection: Optional[Sequence[str]] = None) -> Optional[Inputs]:
    """The planner's inputs for a refused request, or None when its size is
    unknown.  ``record`` and ``selection`` override the lookups (tests)."""
    from app.utils import overflow_resend, overflow_tool_move
    from app.utils.auto_handoff import shed_latest_tool_results, _ASSISTANT_ROLES
    from app.utils.context_debug import _measure_conversation_chars, _measure_system_chars
    from app.utils.overflow_recovery import tool_result_chars

    size = refused_size(conversation_id, error, limit)
    if size is None:
        return None
    tokens, limit = size
    if not prior_attempts:
        # The turn's earlier refusals and what recovered them, so a second
        # refusal's record shows the whole strip.
        prior_attempts = overflow_resend.attempt_history(conversation_id)
    system_chars = _measure_system_chars(system_content)
    conv_chars = _measure_conversation_chars(list(conversation))
    cpt = overflow_resend._chars_per_token(tokens, system_chars + conv_chars)

    def tok(chars: float) -> int:
        return int(max(0, chars) / cpt)

    if record is None and conversation_id:
        try:
            from app.utils import auto_handoff
            loaded = auto_handoff._load(conversation_id)
            record = loaded[1] if loaded else None
        except Exception as e:  # noqa: BLE001
            logger.debug(f"overflow collect: record unreadable: {e}")
    if server_turn is None:
        from app.utils import chat_spawn
        server_turn = chat_spawn.is_server_turn(conversation_id)

    located = overflow_resend._locate(list(conversation),
                                      overflow_resend._alternates.get(conversation_id or "") or [])
    # Chars the plan's fold (taken first) removes from each message, so a
    # turn holding a foldable hunt is not priced for muting at its unfolded
    # size and then muted as well as folded.
    fold_in_msg: Dict[int, int] = {}
    for i, a in located:
        fold_in_msg[i] = fold_in_msg.get(i, 0) + len(a[0]) - len(a[1])

    spans = turn_spans(conversation)
    current_start = spans[-1][0] if spans else len(conversation)
    protect_first = _carries_assignment(record)
    turns: List[TurnItem] = []
    for n, (s, e) in enumerate(spans, start=1):
        is_current = (s == current_start)
        chars = _chars(conversation[s]) if is_current else (
            sum(_chars(m) for m in conversation[s:e]) - sum(fold_in_msg.get(i, 0) for i in range(s, e)))
        # No backticks or tool-display brackets: the client skips error
        # detection on a frame that contains them (chatApi.ts).
        preview = " ".join(_text_of(conversation[s].get("content")).split())[:PREVIEW_CHARS]
        preview = preview.replace("`", "'").replace("\u27e8", "<").replace("\u27e9", ">")
        turns.append(TurnItem(n, tok(chars), preview,
                              protected=(n == 1 and protect_first), current=is_current))

    this_turn_chars = tool_result_chars(conversation, current_start)
    earlier_chars = _envelope_chars(conversation, current_start)
    chat_chars = conv_chars - this_turn_chars - earlier_chars

    files = _files(record, selection if selection is not None
                   else _selection(conversation_id or "", record), project_root)
    file_tokens = sum(f.tokens for f in files)

    payload = list(tools or [])
    try:
        from app.utils.mcp_ondemand import in_context_tools
        tool_def_chars = len(json.dumps(in_context_tools(payload), default=str)) if payload else 0
    except Exception:  # noqa: BLE001
        tool_def_chars = 0
    overhead = tok(tool_def_chars) + max(0, tok(system_chars) - file_tokens)

    capabilities: List[Capability] = []
    if all_tools and payload:
        for m in overflow_tool_move.plan_for(project_root, conversation_id, conversation,
                                             all_tools, payload):
            capabilities.append(Capability(f"mcp:{m.server}", tok(m.chars), len(m.moved), m.keep))

    fold_chars = sum(len(a[0]) - len(a[1]) for _i, a in located)

    last = next((i for i in range(len(conversation) - 1, -1, -1)
                 if isinstance(conversation[i], dict)
                 and conversation[i].get("role") in _ASSISTANT_ROLES), -1)
    shed = (shed_latest_tool_results(copy.deepcopy(list(conversation[last:])))
            if last >= 0 and iteration > 0 else [])

    draft = (record or {}).get("handoffDraft")
    document = (draft.get("document") or "") if isinstance(draft, dict) else ""

    return Inputs(
        limit=limit, sent_tokens=tokens,
        turn_started_by="server" if server_turn else "person",
        iteration=int(iteration), error=str(error or ""),
        prior_attempts=tuple(dict(a) for a in prior_attempts),
        files=files, turns=tuple(turns), capabilities=tuple(capabilities),
        fold_saving_tokens=tok(fold_chars), fold_count=len(located),
        tool_output_this_turn=tok(this_turn_chars), tool_output_earlier=tok(earlier_chars),
        chat_tokens=tok(chat_chars), ast_tokens=0, overhead_tokens=overhead,
        shed_tokens=tok(sum(shed)), shed_count=len(shed),
        handoff_document_tokens=max(0, len(document) // 4), has_draft=bool(document.strip()),
        largest_tool_results=_largest_results(conversation, current_start, cpt),
    )


def record_for(conversation_id: Optional[str], conversation: Sequence[Any],
               system_content: Any = None, iteration: int = 0, error: Any = "",
               settings: Optional[Settings] = None, automatic: bool = True,
               **kw: Any) -> Optional[Dict[str, Any]]:
    """The recovery record for a refused request (``plan(collect(...))``),
    or None.  ``automatic=False`` plans as if nothing can be folded and no
    tool can be moved.  Never raises."""
    try:
        inputs = collect(conversation_id, conversation, system_content, iteration, error, **kw)
        if inputs is None:
            return None
        if not automatic:
            inputs = dataclasses.replace(inputs, fold_saving_tokens=0, fold_count=0,
                                         capabilities=())
        return plan(inputs, settings or Settings())
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"🧯 OVERFLOW_RECOVERY: no record for {str(conversation_id)[:8]}: {exc!r}")
        return None


FALLBACK_DETAIL = ("The prompt was larger than the model's context window. "
                   "Choose what to keep below, or hand off to a new conversation.")


def error_chunk(conversation_id: Optional[str], conversation: Sequence[Any],
                system_content: Any = None, iteration: int = 0, error: Any = "",
                **kw: Any) -> Optional[Dict[str, Any]]:
    """The error chunk for a refusal that was not recovered, carrying the
    recovery record so the client shows the recovery card in place of the
    bare error.  None when no record can be built: the caller then yields
    the error as it did before.  Never raises."""
    record = record_for(conversation_id, conversation, system_content, iteration, error, **kw)
    if record and record.get("outcome") == "recovered":
        # The planner found that folding and the tool move make room, but
        # this is reached only after the executor's recovery took neither
        # (a move that could not be written, the per-turn limit, a caller
        # that may not move tools).  A plan that counts on them would end
        # the turn in the bare error; plan again without them.
        record = record_for(conversation_id, conversation, system_content, iteration, error,
                            automatic=False, **kw)
    # A turn a person decides gets the card.  A server-started turn's plan
    # is applied by the unattended ladder (app/utils/overflow_unattended.py);
    # its error carries the record only when nothing fitted ("stopped").
    if not record or record.get("outcome") not in ("card", "stopped"):
        return None
    return {"type": "error", "error": "context_size_error", "error_type": "context_size_error",
            "content": str(error or FALLBACK_DETAIL), "can_retry": True, "recovery": record}


def relay_fields(chunk: Dict[str, Any]) -> Dict[str, Any]:
    """Extra keys the server adds to the error frame it sends the client:
    the recovery record of a refused prompt, and the record of a provider
    refusal (app/utils/refusal_details.py).  server.py calls only this."""
    from app.utils.refusal_details import relay_fields as refusal_fields
    recovery = chunk.get("recovery") if isinstance(chunk, dict) else None
    out: Dict[str, Any] = {"recovery": recovery} if isinstance(recovery, dict) else {}
    out.update(refusal_fields(chunk))
    return out
