"""The unattended recovery ladder (design/context-overflow-recovery.md, step 5).

A server-started turn (a spawned child, a turn started by a post, a batch
root, a person's conversation resumed by its children's join) has nobody to
choose on the recovery card.  When the provider refuses its request and the
lossless recovery (``overflow_resend.recover``: fold, tool move) was not
enough, this module applies the planner's recommendation for it:

  applied   the plan's rungs are taken on the live request, in order: fold
            every eligible span, move unused tools within reach, set
            system-added files aside as handles, mute the largest finished
            turns, shed this turn's newest tool results, drop the user's
            files largest-unreferenced first.  Each is written to the chat
            record as well, so the next turn does not undo it; the model is
            told what left; the request is sent again.
  handoff   making room here would not fit.  The file set whose start fits
            is left for ``auto_handoff`` (``set_handoff_files``), and the
            caller goes on to ``auto_handoff.on_rejection``, which asks the
            model for its draft and hands off.
  stopped   not even a continuation with no files would fit.  The record is
            posted to the conversation that started this one, the turn is
            marked so ``after_turn`` does not continue it, and it ends in
            the error (which carries the record).

Everything a person's turn gets on the card is decided here by the planner
(``overflow_recovery._unattended``); the figures and the recommendation are
the same.  ``ZIYA_OVERFLOW_RECOVERY=0`` turns this off with the rest.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List, Optional, Sequence

from app.utils.logging_utils import logger

RECOVERY_TAG = "unattended"
MAX_REPORT_CHARS = 20_000

NOTICE = (
    "Added by Ziya; the user did not type this. The model provider refused "
    "the last request because the prompt was larger than the context window. "
    "This conversation is working unattended, so Ziya made room itself: {what}. "
    "What left is no longer in your context; do not refer to it as if it were "
    "in view. A file set aside or removed can still be read with file_read. "
    "Carry on with your assignment."
)

REPORT = (
    "[Ziya: context overflow, reported automatically. The user did not type this.]\n"
    "\u201c{title}\u201d ({link}) could not continue: the model provider refused its "
    "prompt as larger than the context window ({tokens:,} of {limit:,} tokens), and "
    "no recovery fitted. {because}\n"
    "Where the tokens were: {breakdown}.\n"
    "Its turn has ended; it has not reported. Decide what to do about its "
    "assignment: start a fresh child with a smaller brief and fewer files, or "
    "finish that part yourself. The full recovery record follows.\n"
    "```json\n{record}\n```"
)


def enabled() -> bool:
    from app.utils import overflow_resend
    return overflow_resend.enabled()


# ── entry point ───────────────────────────────────────────────────────────

async def recover(conversation_id: Optional[str], conversation: List[Any], iteration: int,
                  error: Any = "", *, system_content: Any = None,
                  project_root: Optional[str] = None,
                  all_tools: Optional[Sequence[Any]] = None, tools: Optional[Sequence[Any]] = None,
                  background: bool = False, server_turn: Optional[bool] = None
                  ) -> Optional[Dict[str, Any]]:
    """Apply the planner's plan for an unattended turn.  Returns
    ``{"action": "resume", "system_content", "line", "retool", "record"}``,
    ``{"action": "handoff", "files", "record"}``,
    ``{"action": "stop", "reported", "record"}``, or None when this is not an
    unattended turn or no plan could be made.  Never raises."""
    try:
        return await _recover(conversation_id, conversation, iteration, error, system_content,
                              project_root, all_tools, tools, background, server_turn)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"🧯 OVERFLOW_UNATTENDED: failed for {str(conversation_id)[:8]}: {exc!r}")
        return None


async def _recover(conversation_id, conversation, iteration, error, system_content,
                   project_root, all_tools, tools, background, server_turn):
    if background or not conversation_id or not enabled():
        return None
    if server_turn is None:
        from app.utils import chat_spawn
        server_turn = chat_spawn.is_server_turn(conversation_id)
    if not server_turn:
        return None
    from app.utils import overflow_collect
    record = await asyncio.to_thread(
        overflow_collect.record_for, conversation_id, conversation, system_content, iteration,
        error, project_root=project_root, all_tools=all_tools, tools=tools, server_turn=True)
    if not record:
        return None
    outcome = record.get("outcome")
    if outcome in ("recovered", "applied"):
        # Off the loop: applying a plan reads every skill file (the tool
        # move), writes bench placements under a file lock and rewrites the
        # chat record.  The turn is suspended here, so nothing else touches
        # its conversation meanwhile.
        return await asyncio.to_thread(
            _apply, conversation_id, conversation, system_content, record, iteration,
            project_root, all_tools, tools)
    from app.utils import auto_handoff
    if outcome == "handoff":
        files = list((record.get("destinations") or {}).get("handoff", {}).get("files") or [])
        auto_handoff.set_handoff_files(conversation_id, files)
        logger.warning(f"🧯 OVERFLOW_UNATTENDED: {conversation_id[:8]} cannot fit here; "
                       f"handing off with {len(files)} file(s)")
        return {"action": "handoff", "files": files, "record": record}
    if outcome == "stopped":
        reported = await report_to_parent(conversation_id, record)
        auto_handoff.mark_stopped(conversation_id)
        logger.warning(f"🧯 OVERFLOW_UNATTENDED: {conversation_id[:8]} stopped: nothing fits "
                       f"(reported to parent: {reported})")
        return {"action": "stop", "reported": reported, "record": record}
    return None


# ── applying the plan ─────────────────────────────────────────────────────

def _apply(conversation_id, conversation, system_content, record, iteration,
           project_root, all_tools, tools) -> Dict[str, Any]:
    from app.utils import overflow_hold, overflow_resend
    from app.utils.auto_handoff import _append_notice, shed_latest_tool_results
    from app.utils.overflow_collect import turn_spans

    spans = turn_spans(conversation)      # before anything moves
    did: List[str] = []
    kinds: List[str] = []
    retool = False
    for step in record.get("steps") or []:
        kind = step.get("kind")
        items = [i for i in (step.get("items") or []) if isinstance(i, dict)]
        if kind == "fold":
            n, _chars = overflow_resend.fold_all(conversation_id, conversation)
            if n:
                did.append(f"folded {n} older tool result(s); the model can recall them")
        elif kind == "tools_within_reach" and all_tools and tools:
            from app.utils import overflow_tool_move
            from app.utils.mcp_ondemand import is_native_search_request
            moves = overflow_tool_move.plan_for(project_root, conversation_id, conversation,
                                                all_tools, tools)
            moved = overflow_tool_move.apply(project_root, conversation_id, moves)
            if moved:
                _append_notice(conversation, overflow_tool_move.notice(
                    moved, is_native_search_request(tools)))
                retool = True
                did.append("moved unused tools within reach: "
                           + ", ".join(f"{m.server} ({len(m.moved)})" for m in moved))
        elif kind == "files_to_handles":
            paths = [i["path"] for i in items if i.get("path")]
            system_content, removed, _c = overflow_hold.strip_files(system_content, paths)
            from app.utils import context_budget
            context_budget.set_aside(conversation_id, paths, project_root,
                                     turn=len(spans) or None)
            if removed or paths:
                did.append("set aside added file(s) as handles: " + ", ".join(removed or paths))
        elif kind == "mute":
            turns = [int(i["turn"]) for i in items if isinstance(i.get("turn"), int)]
            openings = _openings(conversation, spans, turns)     # before the messages go
            muted, _c = overflow_hold.mute_turns(conversation, turns)
            if muted:
                _mute_on_record(conversation_id, project_root,
                                [openings[n] for n in muted if openings.get(n)])
                did.append("muted earlier turn(s) " + ", ".join(str(t) for t in muted))
        elif kind == "shed_results":
            shed = shed_latest_tool_results(conversation)
            if shed:
                did.append(f"removed this turn's {len(shed)} newest tool result(s) "
                           f"({sum(shed):,} characters); the calls ran")
        elif kind == "drop_selected_files":
            paths = [i["path"] for i in items if i.get("path")]
            system_content, removed, _c = overflow_hold.strip_files(system_content, paths)
            from app.utils import context_budget
            context_budget.exclude(conversation_id, paths, project_root)
            if removed or paths:
                did.append("removed the user's file(s) from context: " + ", ".join(removed or paths))
        else:
            continue
        kinds.append(str(kind))

    if did:
        from app.utils.image_result_compaction import strip_signed_thinking_after
        strip_signed_thinking_after(conversation, -1)
        _append_notice(conversation, NOTICE.format(what="; ".join(did)))
    last = (record.get("attempts") or [{}])[-1]
    overflow_resend.record_attempt(conversation_id, iteration, int(last.get("tokens") or 0),
                                   RECOVERY_TAG + ":" + "+".join(kinds))
    from app.utils.handoff_prelude import pop_context_overflow
    pop_context_overflow(conversation_id)
    logger.warning(f"🧯 OVERFLOW_UNATTENDED: {conversation_id[:8]} applied {kinds}; "
                   f"re-sending at ~{int(record.get('projectedTokens') or 0):,}")
    return {"action": "resume", "system_content": system_content, "retool": retool,
            "record": record, "line": _line(record, did)}


def _openings(conversation: List[Any], spans: List[Any], turns: Sequence[int]) -> Dict[int, str]:
    """The text each turn opens with, read while the messages are still there."""
    from app.utils.overflow_collect import _text_of
    out: Dict[int, str] = {}
    for n in turns:
        if 1 <= n <= len(spans):
            msg = conversation[spans[n - 1][0]]
            text = _text_of(msg.get("content")) if isinstance(msg, dict) else ""
            if text.strip():
                out[n] = text
    return out


def _mute_on_record(conversation_id: str, project_root: Optional[str],
                    openings: Sequence[str]) -> None:
    """Best effort: mark the muted turns on the chat record so the next turn
    does not send them again.  A turn is found by the exact text of its
    opening message; one that cannot be found uniquely is left alone."""
    from app.utils import context_budget

    def edit(chat: Dict[str, Any]) -> List[str]:
        msgs = chat.get("messages") or []
        done: List[str] = []
        for text in openings:
            hits = [i for i, m in enumerate(msgs) if isinstance(m, dict)
                    and m.get("role") in ("human", "user", "peer") and not m.get("muted")
                    and (m.get("content") or "") == text]
            if len(hits) != 1:
                continue
            i = hits[0]
            msgs[i]["muted"] = True
            for m in msgs[i + 1:]:
                if not isinstance(m, dict) or m.get("role") in ("human", "user", "peer"):
                    break
                m["muted"] = True
            done.append(text[:40])
        return done
    if openings:
        context_budget._rewrite_record(conversation_id, project_root, edit)


def _line(record: Dict[str, Any], did: Sequence[str]) -> str:
    from app.utils.overflow_resend import LINE_HEADER, _k
    last = (record.get("attempts") or [{}])[-1]
    rec = record.get("recommendation") or {}
    not_needed = [k.replace("_", " ") for k in (record.get("notNeeded") or [])]
    tail = ""
    if not_needed:
        tail += f" Not needed: {', '.join(not_needed)}."
    if rec.get("because"):
        tail += f" Chosen because {rec['because']}."
    return (f"\n\n⚠️ **{LINE_HEADER}:** The model refused the prompt as too large "
            f"({_k(int(last.get('tokens') or 0))} of {_k(int(record.get('limit') or 0))} tokens). "
            f"Working unattended, Ziya {'; '.join(did) or 'changed nothing'}, then sent it "
            f"again (about {_k(int(record.get('projectedTokens') or 0))}).{tail}\n\n")


# ── stop and report ───────────────────────────────────────────────────────

def report_text(record: Dict[str, Any], title: str, link: str) -> str:
    last = (record.get("attempts") or [{}])[-1]
    b = record.get("breakdown") or {}
    parts = [f"{label} {int(b.get(key) or 0) // 1000}k" for key, label in (
        ("filesSelected", "files the user selected"), ("filesAuto", "added files"),
        ("toolOutputEarlier", "earlier tool output"), ("toolOutputThisTurn", "this turn's tool output"),
        ("chat", "chat"), ("toolsAndSkills", "tools and skills")) if int(b.get(key) or 0) > 0]
    because = (record.get("recommendation") or {}).get("because") or ""
    body = json.dumps(record, default=str, indent=1)
    if len(body) > MAX_REPORT_CHARS:
        body = body[:MAX_REPORT_CHARS] + "\n… (truncated)"
    return REPORT.format(title=title or "untitled", link=link, tokens=int(last.get("tokens") or 0),
                         limit=int(record.get("limit") or 0),
                         because=(because[0].upper() + because[1:] + ".") if because else "",
                         breakdown=", ".join(parts) or "unknown", record=body)


async def report_to_parent(conversation_id: str, record: Dict[str, Any]) -> bool:
    """Post the record to the conversation that started this one.  False
    when there is none, or the post fails."""
    from app.utils import chat_post
    from app.utils.ziya_links import chat_link
    title = ""
    try:
        loaded = await asyncio.to_thread(chat_post._load, conversation_id)
        if loaded is not None:
            title = str(loaded[1].get("title") or "")
    except Exception:  # noqa: BLE001
        pass
    text = report_text(record, title, chat_link(conversation_id))
    try:
        await chat_post.post_to_chat(conversation_id, "parent", text, "context")
        return True
    except chat_post.ChatPostError as e:
        logger.info(f"🧯 OVERFLOW_UNATTENDED: {conversation_id[:8]} has no parent to report to: {e}")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"🧯 OVERFLOW_UNATTENDED: report from {conversation_id[:8]} failed: {exc!r}")
        return False
