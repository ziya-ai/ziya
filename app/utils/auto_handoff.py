"""Automatic handoff for turns nobody is watching
(design/conversation-handoff.md, "Automatic handoff for unattended turns").

An interactive conversation is never handed off automatically: the user
commits a handoff.  A server-started turn (a ``chat_spawn`` child, a parent
resumed by its children's join, a turn started by a post) has nobody to
commit one, and such a turn is long: a research child's whole assignment is
one turn of many tool iterations.  The tributary fold only acts on replay,
between turns, so nothing relieved a turn that grew past its model's window;
it ended with the provider's "prompt is too long" and the child's role (its
report to the conversation that started it, the children it was waiting on)
ended with it.

What happens instead, per server-started turn:

  before the turn's  pressure >= 0.80: the model is told, once, to write
  first model call   the handoff draft (``NOTICE``).  Nothing in-turn
                     exists to lose yet.  Withdrawn (``WITHDRAWN``) if the
                     reading falls 5 points under that
  while it runs      nothing, at any reading.  What a turn read and
                     reasoned over does not survive a handoff
  provider refuses   the tool results the refused request added are
  a request          removed and the model is told to write the draft
  mid-turn           (``on_rejection``); the request is sent once more
  draft written      at the next iteration boundary the turn is ended and
                     the conversation is continued (``hand_off``)
  the notice         the same, with whatever draft exists, or with a
  ignored for        document the harness writes that points the successor
  PATIENCE iterations  at the transcript
  provider rejected  the same, once the turn has ended (``after_turn``,
  the prompt         called from ``ServerTurnWriter``)

``hand_off`` creates the continuation (the record a handoff commit writes,
with an instruction as its first message), starts a turn in it, and moves
the source's role to it:

* ``spawnedBy`` and ``researchContext``, so ``chat_post(chat_id="parent")``
  from the continuation reaches the conversation that is waiting and the
  continuation runs at the source's rigor;
* the source's entry in its parent's pending join, so the parent keeps
  waiting, on the continuation (``spawn_join.transfer``);
* the source's own pending join, so its children's reports are counted for
  the continuation and the continuation is what is resumed.  ``chat_post``
  follows an automatic handoff when it resolves ``"parent"``.

The continuation's turn is running before the source's ends, so a join that
is watching never sees a moment with neither.

A context reading (``handoff_prelude.get_context_pressure``) decides only
the turn-start request.  A running turn is ended by the provider's refusal,
never by a reading.  What triggered each handoff is saved on the
continuation as ``handoff.auto.trigger``.
"""
from __future__ import annotations

import asyncio
import copy
import os
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from app.utils.logging_utils import logger

# A turn's working context (what it read and reasoned over since it began)
# does not survive a handoff, so a RUNNING turn is never cut on a context
# reading.  It runs until the provider refuses its prompt; that refusal is
# the trigger (``on_rejection``).  The ratio below applies only before a
# turn's first model call, where the prompt is the replayed record and
# nothing in-turn exists to lose.
DEFAULT_TURN_START_RATIO = 0.80
# Tool results of the refused request smaller than this are left in place.
SHED_MIN_CHARS = 2_000
# Iterations after the notice with no draft written before the harness
# stops waiting for one.
PATIENCE = 3
# Continuations in one chain.  A guard against a loop, not a working limit.
MAX_GENERATIONS = 10
MAX_ASSIGNMENT_CHARS = 20_000
# Smallest gap between the conversation's size and the prompt as sent that
# is reported; the same value as FOLD_VISIBLE_GAP in
# frontend/src/utils/handoffPressure.ts, so the bar and this line agree.
FOLD_VISIBLE_GAP = 0.02
# A turn that was asked for a draft is cut only while its reading is still
# within this of the soft ratio.  Below that the request is withdrawn: the
# reading that asked was wrong or no longer holds, and a conversation is
# never continued elsewhere on a reading that says it has room.
CLEAR_MARGIN = 0.05
AUTO_KEY = "auto"                  # inside the continuation's ``handoff``
REPORTS_KEY = "reports"            # inside ``auto``: where earlier reports are
# Unread reports copied into the continuation's record; past this they are
# listed with their location instead.
CARRY_MAX_CHARS = 300_000
# continuation id -> ids of the reports in the source when it was read.
_snapshot_ids: Dict[str, set] = {}
_ERROR_PREFIX = "⚠️ This turn ended with an error"
_HUMAN = ("human", "user")

NOTICE = (
    "Automatic handoff, added by Ziya; the user did not type this. This "
    "conversation is working unattended and its context window is nearly "
    "full. It is about to be continued in a fresh conversation that takes "
    "over your role and has none of this transcript in view. Call "
    "handoff_write(mode='replace', sections={...}) NOW, as your only tool "
    "call, written for that successor:\n"
    "- objective: your assignment as it was given, and who is waiting for "
    "the result\n"
    "- state: what is finished, with the findings themselves and their "
    "evidence, not a pointer to them; what is in progress; what remains, "
    "in order\n"
    "- decisions: avenues closed or rejected, and why\n"
    "- gotchas: dead ends, and things that looked true and were not\n"
    "- references: the files, commands and queries that mattered; status "
    "files under .ziya/; each child conversation you started (id, avenue, "
    "whether its report has arrived); message indices worth re-reading "
    "with chat_read\n"
    "Do not post a report to the conversation that started you, do not "
    "start children and do not begin new work: the continuation finishes "
    "the assignment and reports. This turn ends when the draft is saved."
)


WITHDRAWN = (
    "Automatic handoff withdrawn, added by Ziya; the user did not type "
    "this. The context reading is now {pct}% of the window, so this "
    "conversation is NOT being continued elsewhere. Disregard the earlier "
    "instruction to stop: carry on with your assignment here, start "
    "children and report as you normally would. Any handoff draft you "
    "saved is kept and does no harm."
)


REJECTED_NOTICE = (
    "Automatic handoff, added by Ziya; the user did not type this. The model "
    "provider refused this turn's last request because the prompt was larger "
    "than the context window, so this turn cannot go on. {shed} of the most "
    "recent tool result(s) ({chars:,} characters) were removed from your "
    "context to make room for this one reply; the calls ran, and the "
    "continuation can run them again. "
    + NOTICE.split("nearly full. ", 1)[1].replace("{", "{{").replace("}", "}}")
)

SHED_STUB = (
    "[Ziya: this tool result ({chars:,} characters) was removed because the "
    "prompt no longer fit in the model's context window. The call ran. Do "
    "not repeat it in this turn.]"
)


class AutoHandoffRefused(RuntimeError):
    """This conversation is not handed off automatically; nothing was created."""


@dataclass
class Step:
    """What the executor does at an iteration boundary."""
    notice: str = ""               # for the model, into the conversation
    action: str = "continue"       # or "handoff": end the turn now
    text: str = ""                 # shown in the source's transcript
    continuation_id: str = ""


@dataclass
class _Turn:
    armed_at_ms: int = 0
    armed_iteration: int = -1
    armed_pressure: Optional[float] = None   # the reading that asked for the draft
    armed_threshold: float = 0.0             # the ratio that reading crossed
    rejected: bool = False         # armed by the provider refusing the prompt
    evidence: Optional[Dict[str, Any]] = None    # why; saved on the continuation
    done: bool = False             # handed off, or refused: no more checks
    continuation_id: str = ""
    stopped: bool = False          # nothing fits: reported to the parent, not continued


_turns: Dict[str, _Turn] = {}
_TURNS_MAX = 4096
# conversation_id -> the files the next automatic continuation carries, set
# by the unattended overflow ladder (app/utils/overflow_unattended.py) when
# the source's whole selection would not fit a continuation's start.
_handoff_files: Dict[str, List[str]] = {}


def set_handoff_files(conversation_id: str, files: List[str]) -> None:
    if conversation_id:
        _handoff_files[conversation_id] = list(files)


def mark_stopped(conversation_id: str) -> None:
    """The unattended ladder found nothing that fits and reported to the
    parent: this turn is not continued by ``after_turn``."""
    if conversation_id:
        _turns[conversation_id] = _Turn(done=True, stopped=True)


def _reset_for_tests() -> None:
    _turns.clear()
    _handoff_files.clear()



# ── settings ──────────────────────────────────────────────────────────────

def enabled() -> bool:
    return os.environ.get("ZIYA_AUTO_HANDOFF", "").strip().lower() not in (
        "0", "false", "off", "no")


def _ratio(name: str, default: float) -> float:
    try:
        v = float(os.environ.get(name) or "")
    except ValueError:
        return default
    return v if 0 < v <= 1 else default


def turn_start_ratio() -> float:
    """The ratio that asks for a draft before a turn's first model call.
    There is no ratio for a running turn."""
    return _ratio("ZIYA_AUTO_HANDOFF_TURN_START_RATIO", DEFAULT_TURN_START_RATIO)


# ── reading the source ────────────────────────────────────────────────────

def _load(conversation_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    from app.utils import chat_spawn
    return chat_spawn._load(conversation_id)


def _auto(record: Dict[str, Any]) -> Dict[str, Any]:
    from app.utils.handoff_prelude import HANDOFF_FIELD
    handoff = record.get(HANDOFF_FIELD)
    auto = handoff.get(AUTO_KEY) if isinstance(handoff, dict) else None
    return auto if isinstance(auto, dict) else {}


def _has_answer(record: Dict[str, Any]) -> bool:
    """Whether the conversation has said anything of its own."""
    for m in record.get("messages") or []:
        if not isinstance(m, dict) or m.get("role") not in ("assistant", "ai"):
            continue
        content = m.get("content")
        if isinstance(content, str) and content.strip() \
                and not content.startswith(_ERROR_PREFIX):
            return True
    return False


def refusal(record: Optional[Dict[str, Any]], progressed: bool) -> str:
    """Why ``record`` is not handed off automatically, or ""."""
    from app.utils.handoff_prelude import DRAFT_FOR_FIELD
    if not record:
        return "the conversation has no saved record"
    if record.get(DRAFT_FOR_FIELD):
        return "it drafts another conversation's handoff"
    auto = _auto(record)
    if int(auto.get("generation") or 0) >= MAX_GENERATIONS:
        return f"it is continuation {auto.get('generation')} of its chain (limit {MAX_GENERATIONS})"
    # A continuation that is over the limit before it has done anything
    # would hand off to another that is over the limit too.
    if auto and not progressed and not _has_answer(record):
        return "it is a continuation that has not produced anything yet"
    return ""


def assignment_of(record: Dict[str, Any]) -> str:
    """The instruction this conversation was started with, when it was
    started by chat_spawn (or continues one that was); "" otherwise."""
    carried = _auto(record).get("assignment")
    if isinstance(carried, str) and carried.strip():
        return carried
    if not record.get("spawnedBy"):
        return ""
    messages = [m for m in (record.get("messages") or []) if isinstance(m, dict)]
    # The human message the first spawn turn answered; before that turn has
    # saved anything, the last human message.
    end = next((i for i, m in enumerate(messages)
                if isinstance(m.get("serverTurn"), dict)
                and m["serverTurn"].get("kind") == "spawn"), len(messages))
    for m in reversed(messages[:end]):
        if m.get("role") in _HUMAN and isinstance(m.get("content"), str) and m["content"].strip():
            return m["content"][:MAX_ASSIGNMENT_CHARS]
    return ""


def _draft_document(record: Dict[str, Any]) -> str:
    from app.utils.handoff_prelude import DRAFT_FIELD
    draft = record.get(DRAFT_FIELD)
    return (draft.get("document") or "").strip() if isinstance(draft, dict) else ""


def _draft_written_since(conversation_id: str, since_ms: int) -> bool:
    from app.utils.handoff_prelude import DRAFT_FIELD
    loaded = _load(conversation_id)
    draft = loaded[1].get(DRAFT_FIELD) if loaded else None
    if not isinstance(draft, dict) or not (draft.get("document") or "").strip():
        return False
    return int(draft.get("updatedAt") or 0) >= since_ms


# ── what the continuation is given ────────────────────────────────────────

def fallback_document(record: Dict[str, Any], assignment: str) -> str:
    """The handoff document when the source wrote none."""
    sid = record.get("id")
    count = len(record.get("messages") or [])
    objective = assignment or (
        "Not recorded. Read the first turn of the previous segment: "
        f'chat_read(chat_id="{sid}", turn_start=1, turn_end=1).')
    return (
        f"## Objective\n{objective}\n\n"
        "## State\nThe previous segment reached its context limit before it wrote a "
        "handoff. Nothing here was summarised by it. Read its most recent turn first "
        f'(chat_read(chat_id="{sid}", turn_start=-1, tool_results="summary")), then '
        "earlier turns as far as you need.\n\n"
        f"## References\n- previous segment: {sid} ({count} messages)"
    )


_REASON_TEXT = {
    "drafted": "reached the end of its context window",
    "forced": "reached the end of its context window before it finished its handoff document",
    "overflow": "was stopped when its prompt exceeded the model's context window",
}


def _is_report(message: Any, record_id: Optional[str]) -> bool:
    """A post another conversation made into this record.  The join's and
    the supervisor's notices are peer messages too; they name the record
    itself as their source."""
    post = message.get("peerPost") if isinstance(message, dict) else None
    return (isinstance(post, dict) and message.get("role") == "peer"
            and bool(post.get("fromChatId")) and post.get("fromChatId") != record_id)


def _turn_start(messages: List[Any]) -> int:
    """Index of the first assistant message of the record's latest turn, or
    -1 when it has none.  A post after it arrived while that turn was
    running, and the turn's model never read it."""
    last = next((i for i in range(len(messages) - 1, -1, -1)
                 if isinstance(messages[i], dict)
                 and messages[i].get("role") in ("assistant", "ai")), -1)
    if last < 0:
        return -1
    turn = messages[last].get("serverTurn")
    turn_id = turn.get("turnId") if isinstance(turn, dict) else None
    if not turn_id:
        return last
    return next(i for i, m in enumerate(messages)
                if isinstance(m, dict) and isinstance(m.get("serverTurn"), dict)
                and m["serverTurn"].get("turnId") == turn_id)


def reports_for(record: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], set]:
    """What becomes of the reports in ``record`` when it is handed off:
    ``(carried, index, known_ids)``.

    ``carried`` are copies of the reports its model never read (they arrived
    during its latest turn), up to CARRY_MAX_CHARS; they go into the
    continuation's record.  ``index`` locates every other report this chain
    has received (segment id and message index), carried from segment to
    segment, so a report read sixteen segments ago can still be found."""
    rid = record.get("id")
    messages = record.get("messages") or []
    start = _turn_start(messages)
    index = [dict(e) for e in (_auto(record).get(REPORTS_KEY) or []) if isinstance(e, dict)]
    indexed = {e.get("postId") for e in index}
    carried: List[Dict[str, Any]] = []
    known: set = set()
    used = 0

    def entry(i: int, m: Dict[str, Any], read: bool) -> Dict[str, Any]:
        post = m["peerPost"]
        return {"postId": m.get("id"), "chatId": rid, "messageIndex": i, "read": read,
                "fromChatId": post.get("fromChatId"), "fromTitle": post.get("fromTitle") or "untitled",
                "chars": len(m.get("content") or "")}

    for i, m in enumerate(messages):
        if not _is_report(m, rid):
            continue
        known.add(m.get("id"))
        if m.get("id") in indexed:
            continue
        size = len(m.get("content") or "")
        if i > start and used + size <= CARRY_MAX_CHARS:
            carried.append(copy.deepcopy(m))
            used += size
        else:
            index.append(entry(i, m, i <= start))
    return carried, index, known


def _locate_line(e: Dict[str, Any]) -> str:
    """One list line naming a report and the call that returns its text."""
    return (f"- from \u201c{e.get('fromTitle')}\u201d"
            + ("" if e.get("read") else " (never read by any segment)")
            + f': chat_read(chat_id="{e.get("chatId")}", message_start={e.get("messageIndex")}, '
              f'message_end={e.get("messageIndex")}, '
              f'max_chars_per_message={int(e.get("chars") or 0) + 200})')


RECOVERED_FLAG = "reportsRecovered"
RECOVERED_PREFIX = "[Ziya: reports recovered"


def _predecessors(holder: Dict[str, Any], project_id: str) -> List[Dict[str, Any]]:
    """The segments ``holder`` continues, nearest first: automatic handoffs
    (``handoff.auto.sourceId``) and handoffs a person committed (the source
    names this record in ``handedOffTo``).  A chat_spawn child built from a
    handoff document has the same lineage fields and is NOT a continuation;
    its parent's ``handedOffTo`` does not name it."""
    chain: List[Dict[str, Any]] = []
    cur, seen = holder, {holder.get("id")}
    while len(chain) < 50:
        source = _auto(cur).get("sourceId")
        pid = source or (cur.get("branchedFrom") if cur.get("lineageKind") == "handoff" else None)
        if not pid or pid in seen:
            break
        loaded = _load(str(pid))
        if loaded is None or loaded[0] != project_id:
            break
        if not source and loaded[1].get("handedOffTo") != cur.get("id"):
            break
        seen.add(pid)
        chain.append(loaded[1])
        cur = loaded[1]
    return chain


def recover_stranded(holder_id: str) -> Dict[str, int]:
    """Bring ``holder_id`` the reports left in the segments it continues
    (handoffs made before reports were carried, or followed by the
    supervisor).  A report no segment read is copied into its record; one a
    segment read is located in a notice and added to the index later
    handoffs carry.  Idempotent.  Sync; run off the loop.  Returns
    ``{"carried", "located"}``."""
    from app.storage.chats import ChatStorage
    from app.utils.chat_message_ops import chat_record_lock
    from app.utils.paths import get_project_dir
    from app.utils.ziya_links import chat_link
    none = {"carried": 0, "located": 0}
    loaded = _load(holder_id)
    if loaded is None:
        return none
    project_id, holder = loaded
    chain = _predecessors(holder, project_id)
    if not chain:
        return none
    later = {m.get("id") for m in (holder.get("messages") or []) if isinstance(m, dict)}
    indexed = {e.get("postId") for e in (_auto(holder).get(REPORTS_KEY) or [])
               if isinstance(e, dict)}
    carried: List[Dict[str, Any]] = []
    located: List[Dict[str, Any]] = []
    used = 0
    for seg in chain:
        messages = seg.get("messages") or []
        start = _turn_start(messages)
        for i, m in enumerate(messages):
            if not _is_report(m, seg.get("id")) or m.get("id") in later or m.get("id") in indexed:
                continue
            size = len(m.get("content") or "")
            if i > start and used + size <= CARRY_MAX_CHARS:
                carried.append(copy.deepcopy(m))
                used += size
            else:
                post = m["peerPost"]
                located.append({"postId": m.get("id"), "chatId": seg.get("id"), "messageIndex": i,
                                "read": i <= start, "fromChatId": post.get("fromChatId"),
                                "fromTitle": post.get("fromTitle") or "untitled", "chars": size})
        # A copy in a nearer segment was judged there.
        later |= {m.get("id") for m in messages if isinstance(m, dict)}
    if not carried and not located:
        return none
    carried.sort(key=lambda m: m.get("timestamp") or 0)

    storage = ChatStorage(get_project_dir(project_id))
    with chat_record_lock(storage):
        path = storage._chat_file(holder_id)
        raw = storage._read_json(path)
        if not raw:
            return none
        have = {m.get("id") for m in (raw.get("messages") or []) if isinstance(m, dict)}
        carried = [m for m in carried if m.get("id") not in have]
        handoff = raw.get("handoff")
        auto = handoff.get(AUTO_KEY) if isinstance(handoff, dict) else None
        if isinstance(auto, dict):
            known = {e.get("postId") for e in (auto.get(REPORTS_KEY) or []) if isinstance(e, dict)}
            located = [e for e in located if e["postId"] not in known]
            auto[REPORTS_KEY] = list(auto.get(REPORTS_KEY) or []) + located
        elif any(isinstance(m, dict) and m.get(RECOVERED_FLAG) for m in raw.get("messages") or []):
            located = []                   # no index to dedupe by: told once
        if not carried and not located:
            return none
        lines = [f"{RECOVERED_PREFIX}. The user did not type this.]"]
        if carried:
            lines += [f"{len(carried)} report(s) addressed to this line of work were left in "
                      "earlier segments when it was continued, and no segment read them. They "
                      "are the posts directly above, in full:"]
            lines += [f"- from \u201c{(m.get('peerPost') or {}).get('fromTitle') or 'untitled'}\u201d"
                      for m in carried]
        if located:
            lines += [f"{len(located)} earlier report(s) are not in your context. The handoff "
                      "document may summarise them; you read one with the call shown:"]
            lines += [_locate_line(e) for e in located]
        lines.append("If any of this changes what you have concluded or reported, act on it.")
        text = "\n".join(lines)
        now = int(time.time() * 1000)
        notice = {
            "id": f"recovered-{now}-{len(have)}", "role": "peer", "content": text,
            "timestamp": now, "_serverAuthored": True, RECOVERED_FLAG: True,
            "peerPost": {"fromChatId": holder_id, "fromTitle": "Ziya supervisor",
                         "fromProjectId": project_id, "fromMessageIndex": None,
                         "link": chat_link(holder_id), "mode": "context",
                         "text": text.split("]\n", 1)[1]},
        }
        raw.setdefault("messages", []).extend(carried + [notice])
        raw["lastActiveAt"] = now
        raw["_version"] = max(now, int(raw.get("_version") or 0) + 1)
        storage._write_json(path, raw)
    return {"carried": len(carried), "located": len(located)}


def instruction_text(record: Dict[str, Any], reason: str, assignment: str,
                     has_draft: bool, waiting_on: List[Dict[str, str]],
                     carried: Optional[List[Dict[str, Any]]] = None,
                     earlier: Optional[List[Dict[str, Any]]] = None) -> str:
    """The continuation's first message."""
    from app.utils.ziya_links import chat_link
    sid = record.get("id")
    title = (record.get("title") or "").strip() or "untitled"
    lines = [
        "[Ziya: automatic handoff. The user did not type this.]",
        f"You are continuing \u201c{title}\u201d ({chat_link(sid)}), which was working "
        f"unattended and {_REASON_TEXT.get(reason, _REASON_TEXT['forced'])}. You have taken "
        "over its role. The handoff document in your context is what it left you; its whole "
        "transcript is still on record.",
    ]
    if reason != "drafted":
        lines.append(
            ("The handoff document may be older than its latest work. " if has_draft else
             "It did not write a handoff document; the one you have was written by the "
             "harness. ")
            + f'Start by reading its last turn: chat_read(chat_id="{sid}", turn_start=-1, '
              'tool_results="summary").')
    if assignment:
        lines += ["", "Its assignment, which is now yours:", "<<<", assignment, ">>>"]
    if record.get("spawnedBy"):
        lines += ["", "The conversation that started it is now waiting for YOUR report: "
                      'chat_post(chat_id="parent", mode="context") reaches it. Report once, '
                      "when the assignment is finished."]
    if waiting_on:
        lines += ["", f"It was waiting on {len(waiting_on)} child conversation(s). They report "
                      "to you from now on, and you are resumed when the ones still running "
                      "have finished:"]
        lines += [f"- \u201c{c['title']}\u201d ({chat_link(c['id'])}): {c['state']}"
                  for c in waiting_on]
    if carried:
        lines += ["", f"{len(carried)} report(s) from other conversations reached the previous "
                      "segment while it was working, and it never read them. They follow this "
                      "message in full and are yours to use:"]
        lines += [f"- from \u201c{(m.get('peerPost') or {}).get('fromTitle') or 'untitled'}\u201d"
                  for m in carried]
    if earlier:
        lines += ["", f"{len(earlier)} report(s) that this line of work received earlier are NOT "
                      "in your context. The handoff document may summarise them; the text of "
                      "each is on record, and you read one with the call shown:"]
        lines += [_locate_line(e) for e in earlier]
    lines += ["", "Carry on from where it stopped. Do not redo what the handoff document "
                  "records as finished."]
    return "\n".join(lines)


def cut_text(continuation: Dict[str, Any], pressure: Optional[float],
             armed: Optional[float] = None, unfolded: Optional[float] = None,
             rejected: bool = False) -> str:
    """Appended to the source's transcript where its turn is ended.

    ``armed`` is the reading that asked for the draft, one to PATIENCE model
    calls before the cut; ``pressure`` is the reading at the cut.  The cut
    used to print only the second, so a handoff asked for at 85% whose next
    reading was 42% said "nearly out of context (42%)".  Both are shown when
    they differ by more than a few points.

    Both of those measure the prompt as sent, after the tributary fold.
    ``unfolded`` is the conversation with folded tool output counted (what
    the token bar shows); it is named when folding made the prompt smaller,
    the same pair the bar and the handoff drawer show."""
    from app.utils.ziya_links import chat_link
    if rejected:
        # No reading: the trigger was the provider's refusal, not a figure.
        return ("\n\n---\n⛓ *Working unattended; the model provider refused this turn's "
                "prompt as larger than its context window. Continued automatically in "
                f"[{continuation['title']}]({chat_link(continuation['id'])}), "
                "which has taken over this conversation's role.*\n")
    parts: List[str] = []
    if armed and pressure and abs(armed - pressure) >= 0.05:
        parts += [f"handoff asked for at {int(armed * 100)}% of the context window",
                  f"the reading at the cut was {int(pressure * 100)}%"]
    elif pressure or armed:
        parts.append(f"{int((pressure or armed) * 100)}% of the context window")
    sent = pressure or armed
    if unfolded and sent and unfolded - sent >= FOLD_VISIBLE_GAP:
        parts.append(f"{int(unfolded * 100)}% before older tool output was folded")
    pct = f" ({'; '.join(parts)})" if parts else ""
    return (f"\n\n---\n⛓ *Working unattended and nearly out of context{pct}. Continued "
            f"automatically in [{continuation['title']}]({chat_link(continuation['id'])}), "
            "which has taken over this conversation's role.*\n")


# ── the handoff ───────────────────────────────────────────────────────────

def _prepare(conversation_id: str, reason: str, progressed: bool,
             waiting_on: List[Dict[str, str]],
             evidence: Optional[Dict[str, Any]] = None) -> Tuple[str, Dict[str, Any]]:
    """Build the continuation's record; hand_off writes it once the
    source's retained tool results are inherited.  Sync; runs in a worker
    thread."""
    from app.api.handoff import continuation_title
    from app.utils import chat_spawn
    from app.utils.conversation_selection import get_selection
    from app.utils.handoff_prelude import HANDOFF_FIELD
    from app.utils.research_mode import CHILD_FIELD

    loaded = _load(conversation_id)
    why = refusal(loaded[1] if loaded else None, progressed)
    if why:
        raise AutoHandoffRefused(why)
    project_id, src = loaded
    assignment = assignment_of(src)
    draft = _draft_document(src)
    document = draft or fallback_document(src, assignment)
    carried, report_index, known = reports_for(src)
    item = {
        "title": continuation_title(src.get("title") or ""),
        "instruction": instruction_text(src, reason, assignment, bool(draft), waiting_on,
                                        carried=carried, earlier=report_index),
        "files": [], "model": None,
    }
    trimmed = _handoff_files.pop(conversation_id, None)
    if trimmed is not None:
        files = trimmed                   # the set whose start fits
    else:
        stored = get_selection(src)
        files = stored if stored is not None else chat_spawn.turn_files(conversation_id)
    now = int(time.time() * 1000)
    child = chat_spawn.build_handoff_child(src, project_id, item, files, document, now)
    # The role, not the parentage: the continuation answers to whoever the
    # source answered to, at the source's depth.
    if src.get(chat_spawn.SPAWNED_BY_FIELD):
        child[chat_spawn.SPAWNED_BY_FIELD] = src[chat_spawn.SPAWNED_BY_FIELD]
    else:
        child.pop(chat_spawn.SPAWNED_BY_FIELD, None)
    if isinstance(src.get(CHILD_FIELD), dict):
        child[CHILD_FIELD] = dict(src[CHILD_FIELD])
    child[HANDOFF_FIELD][AUTO_KEY] = {
        "sourceId": conversation_id, "reason": reason, "at": now,
        "generation": int(_auto(src).get("generation") or 0) + 1,
        "assignment": assignment,
        REPORTS_KEY: report_index,
        # What made this handoff happen, as it was read at the time, so the
        # question "why was this handed off" is answered by the record.
        "trigger": dict(evidence or {}),
    }
    # After the instruction: the request history folds a peer post into the
    # human message before it, so the continuation's first turn reads them.
    child["messages"].extend(carried)
    _snapshot_ids[child["id"]] = known
    return project_id, child


def _carry_late(project_id: str, source_id: str, child_id: str, known: set) -> int:
    """Reports that reached the source after its record was read for the
    continuation (the continuation's turn was being started) are appended
    to the continuation.  Called once the joins and aliases have moved, so
    nothing lands on the source afterwards.  Returns how many were moved."""
    from app.storage.chats import ChatStorage
    from app.utils.chat_message_ops import chat_record_lock
    from app.utils.paths import get_project_dir
    storage = ChatStorage(get_project_dir(project_id))
    with chat_record_lock(storage):
        src = storage._read_json(storage._chat_file(source_id)) or {}
        late = [copy.deepcopy(m) for m in (src.get("messages") or [])
                if _is_report(m, source_id) and m.get("id") not in known]
        if not late:
            return 0
        path = storage._chat_file(child_id)
        raw = storage._read_json(path)
        if not raw:
            return 0
        have = {m.get("id") for m in (raw.get("messages") or []) if isinstance(m, dict)}
        late = [m for m in late if m.get("id") not in have]
        if not late:
            return 0
        raw.setdefault("messages", []).extend(late)
        now = int(time.time() * 1000)
        raw["_version"] = max(now, int(raw.get("_version") or 0) + 1)
        storage._write_json(path, raw)
    return len(late)


def _discard(project_id: str, chat_id: str) -> None:
    from app.storage.chats import ChatStorage
    from app.utils.paths import get_project_dir
    try:
        ChatStorage(get_project_dir(project_id)).delete(chat_id)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"auto handoff: could not remove unused continuation {chat_id[:8]}: {e}")


def _mark_source(project_id: str, source_id: str, child_id: str) -> None:
    """``handedOffTo`` on the source, re-read under the record lock: its own
    turn is still saving checkpoints."""
    from app.storage.chats import ChatStorage
    from app.utils.chat_message_ops import chat_record_lock
    from app.utils.paths import get_project_dir
    storage = ChatStorage(get_project_dir(project_id))
    with chat_record_lock(storage):
        path = storage._chat_file(source_id)
        raw = storage._read_json(path)
        if not raw:
            return
        now = int(time.time() * 1000)
        raw["handedOffTo"] = child_id
        raw["_version"] = max(now, int(raw.get("_version") or 0) + 1)
        storage._write_json(path, raw)


async def _default_start(conversation_id: str, trigger: Dict[str, Any],
                         research_mode: Optional[Dict[str, str]]) -> str:
    from app.utils.server_turn import start_server_turn
    return await start_server_turn(conversation_id, trigger, research_mode=research_mode)


StartTurn = Callable[[str, Dict[str, Any], Optional[Dict[str, str]]], Awaitable[str]]


async def hand_off(conversation_id: str, reason: str, *, progressed: bool = True,
                   start_turn: Optional[StartTurn] = None,
                   evidence: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Continue ``conversation_id`` in a new conversation that takes over
    its role, and start a turn there.  Returns the continuation's record, or
    None when the conversation is not handed off (refused, or the
    continuation's turn could not be started); nothing is left behind then.
    """
    from app.utils import chat_spawn, spawn_join
    waiting_on = spawn_join.describe(conversation_id)
    try:
        project_id, child = await asyncio.to_thread(
            _prepare, conversation_id, reason, progressed, waiting_on, evidence)
    except AutoHandoffRefused as e:
        logger.warning(f"⛓ AUTO_HANDOFF: {conversation_id[:8]} not handed off: {e}")
        return None
    # The continuation reads its predecessor's transcript, which names tr-
    # handles; without this snapshot none of them could be read from it.  On
    # the store's pool, before the record is written, as chat_spawn does.
    from app.utils.tool_result_store import run_on_store_pool
    await run_on_store_pool(chat_spawn._inherit_retained, [child])
    await asyncio.to_thread(chat_spawn._write_children, project_id, [child])
    known = _snapshot_ids.pop(child["id"], set())
    # Before the continuation's turn starts, so its first prompt carries the
    # applies the source's model was never shown; an Apply click in the
    # source from here on is reported to the continuation.
    from app.utils import apply_ledger
    apply_ledger.hand_off(conversation_id, child["id"])
    try:
        await (start_turn or _default_start)(
            child["id"],
            {"kind": "auto_handoff", "sourceId": conversation_id, "reason": reason},
            spawn_join.turn_mode(conversation_id))
    except Exception as exc:  # noqa: BLE001 -- the source carries on as it was
        logger.warning(f"⛓ AUTO_HANDOFF: could not start the continuation of "
                       f"{conversation_id[:8]}: {exc!r}")
        apply_ledger.undo_hand_off(conversation_id, child["id"])
        await asyncio.to_thread(_discard, project_id, child["id"])
        return None
    # No await between the continuation's turn starting and the joins moving
    # to it: a join tick sees the source running, or the continuation.
    spawn_join.transfer(conversation_id, child["id"], child["title"])
    chat_spawn.transfer_root(conversation_id, child["id"])
    try:
        await asyncio.to_thread(_mark_source, project_id, conversation_id, child["id"])
    except Exception as exc:  # noqa: BLE001 -- the continuation is running regardless
        logger.warning(f"⛓ AUTO_HANDOFF: could not mark {conversation_id[:8]} handed off: {exc!r}")
    try:
        late = await asyncio.to_thread(_carry_late, project_id, conversation_id, child["id"], known)
        if late:
            logger.info(f"⛓ AUTO_HANDOFF: {late} report(s) that reached {conversation_id[:8]} "
                        f"during the handoff were moved to {child['id'][:8]}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"⛓ AUTO_HANDOFF: reports that reached {conversation_id[:8]} during the "
                       f"handoff were not moved to {child['id'][:8]}: {exc!r}")
    logger.info(f"⛓ AUTO_HANDOFF: {conversation_id[:8]} -> {child['id'][:8]} ({reason}; "
                f"{len(waiting_on)} children moved; generation "
                f"{child['handoff'][AUTO_KEY]['generation']})")
    return child


# ── the two call sites ────────────────────────────────────────────────────

def _is_server_turn(conversation_id: str) -> bool:
    from app.utils import chat_spawn
    return chat_spawn.is_server_turn(conversation_id)


async def at_iteration(conversation_id: Optional[str], iteration: int, *,
                       pressure: Optional[float] = None,
                       server_turn: Optional[bool] = None,
                       start_turn: Optional[StartTurn] = None,
                       background: bool = False) -> Step:
    """Called by the streaming executor before each model call of a turn.
    Never raises; a failure leaves the turn as it was.

    A background turn (app/utils/background_turn.py) is not the
    conversation's turn: it is never handed off, and its first iteration
    must not clear the state of the turn it runs beside."""
    if background:
        return Step()
    try:
        return await _at_iteration(conversation_id, iteration, pressure, server_turn, start_turn)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"⛓ AUTO_HANDOFF: check failed for {str(conversation_id)[:8]}: {exc!r}")
        return Step()


async def _at_iteration(conversation_id: Optional[str], iteration: int,
                        pressure: Optional[float], server_turn: Optional[bool],
                        start_turn: Optional[StartTurn]) -> Step:
    if not conversation_id:
        return Step()
    if iteration == 0:
        _turns.pop(conversation_id, None)          # a new turn
        from app.utils.handoff_prelude import pop_context_overflow
        pop_context_overflow(conversation_id)
    if not enabled():
        return Step()
    st = _turns.get(conversation_id)
    if st is not None and st.done:
        return Step()
    if not (_is_server_turn(conversation_id) if server_turn is None else server_turn):
        return Step()
    if pressure is None:
        from app.utils.handoff_prelude import get_context_pressure
        pressure = get_context_pressure(conversation_id)

    if st is None:
        # Only before the turn's first model call.  The prompt is then the
        # replayed record and no in-turn context exists; past it the turn
        # runs until the provider refuses its prompt (on_rejection), whatever
        # the reading says.
        if iteration != 0:
            return Step()
        threshold = turn_start_ratio()
        if pressure is None or pressure < threshold:
            return Step()
        if len(_turns) > _TURNS_MAX:
            _turns.clear()
        st = _turns[conversation_id] = _Turn()
        loaded = await asyncio.to_thread(_load, conversation_id)
        why = refusal(loaded[1] if loaded else None, False)
        if why:
            st.done = True
            logger.warning(f"⛓ AUTO_HANDOFF: {conversation_id[:8]} is at "
                           f"{int(pressure * 100)}% and is not handed off: {why}")
            return Step()
        st.armed_at_ms = int(time.time() * 1000)
        st.armed_iteration = iteration
        st.armed_pressure = pressure
        st.armed_threshold = threshold
        st.evidence = _evidence(conversation_id, "turn_start", iteration,
                                reading=pressure, threshold=threshold)
        logger.info(f"⛓ AUTO_HANDOFF: {conversation_id[:8]} at {int(pressure * 100)}% "
                    "before its first model call; asked for a handoff draft")
        return Step(notice=NOTICE)
    elif (not st.rejected and pressure is not None
          and pressure < (st.armed_threshold or turn_start_ratio()) - CLEAR_MARGIN):
        # Checked before the draft and the patience count: neither is a
        # reason to move a conversation whose prompt has room.  Not for a
        # turn the provider refused: its reading fell because results were
        # removed, and it cannot go on.
        _turns.pop(conversation_id, None)
        logger.warning(
            f"⛓ AUTO_HANDOFF: {conversation_id[:8]} was asked to hand off at "
            f"{int((st.armed_pressure or 0) * 100)}% (iteration {st.armed_iteration}) and "
            f"reads {int(pressure * 100)}% at iteration {iteration}; withdrawn, not handed off")
        return Step(notice=WITHDRAWN.format(pct=int(pressure * 100)))
    elif await asyncio.to_thread(_draft_written_since, conversation_id, st.armed_at_ms):
        reason = "drafted"
    elif iteration - st.armed_iteration >= PATIENCE:
        reason = "forced"
    else:
        return Step()

    st.done = True
    evidence = dict(st.evidence or {})
    evidence.update({"cutIteration": iteration, "cutReading": pressure, "cutReason": reason})
    child = await hand_off(conversation_id, reason, progressed=iteration > 0,
                           start_turn=start_turn, evidence=evidence)
    if child is None:
        return Step()
    st.continuation_id = child["id"]
    logger.info(f"⛓ AUTO_HANDOFF: {conversation_id[:8]} cut: {evidence}")
    unfolded = None
    try:
        from app.utils.handoff_prelude import get_handoff_pressure
        unfolded = get_handoff_pressure(conversation_id)
    except Exception as exc:  # noqa: BLE001 -- the line is printed without it
        logger.debug(f"auto handoff: unfolded pressure unavailable: {exc!r}")
    return Step(action="handoff",
                text=cut_text(child, pressure, st.armed_pressure, unfolded,
                              rejected=st.rejected),
                continuation_id=child["id"])


def _evidence(conversation_id: str, by: str, iteration: int, **extra: Any) -> Dict[str, Any]:
    """What was known when a handoff was asked for.  Saved on the
    continuation (``handoff.auto.trigger``) and logged at the cut."""
    out: Dict[str, Any] = {"by": by, "iteration": iteration,
                           "at": int(time.time() * 1000),
                           "turnStartRatio": turn_start_ratio()}
    try:
        from app.utils.handoff_prelude import get_context_pressure_detail
        hit = get_context_pressure_detail(conversation_id)
        if hit:
            out["tokens"], out["limit"] = hit
    except Exception:  # noqa: BLE001
        pass
    out.update(extra)
    return out


# ── the provider refused the prompt mid-turn ──────────────────────────────

_ASSISTANT_ROLES = ("assistant", "ai", "model")


def _text_size(content: Any) -> int:
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(_text_size(b.get("text") if isinstance(b, dict) and "text" in b
                              else (b.get("content") if isinstance(b, dict) else b))
                   for b in content)
    return 0


def shed_latest_tool_results(conversation: List[Any]) -> List[int]:
    """Replace the tool results that follow the last assistant message with
    a one-line stub, in place.  They are what the refused request added to a
    prompt that was accepted one call earlier.  Results under SHED_MIN_CHARS
    stay.  Returns the size of each result removed."""
    last = next((i for i in range(len(conversation) - 1, -1, -1)
                 if isinstance(conversation[i], dict)
                 and conversation[i].get("role") in _ASSISTANT_ROLES), -1)
    if last < 0:
        return []
    shed: List[int] = []
    for msg in conversation[last + 1:]:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if msg.get("role") == "tool":                       # OpenAI format
            size = _text_size(content)
            if size >= SHED_MIN_CHARS:
                msg["content"] = SHED_STUB.format(chars=size)
                shed.append(size)
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":          # Anthropic format
                size = _text_size(block.get("content"))
                if size >= SHED_MIN_CHARS or (
                        isinstance(block.get("content"), list)
                        and any(isinstance(b, dict) and b.get("type") == "image"
                                for b in block["content"])):
                    block["content"] = SHED_STUB.format(chars=size)
                    shed.append(size)
            elif isinstance(block.get("toolResult"), dict):  # Converse format
                inner = block["toolResult"]
                size = _text_size(inner.get("content"))
                if size >= SHED_MIN_CHARS:
                    inner["content"] = [{"text": SHED_STUB.format(chars=size)}]
                    shed.append(size)
    return shed


def _append_notice(conversation: List[Any], text: str) -> None:
    """Add ``text`` for the model at the end of the conversation, the way
    the executor adds its own notices."""
    notice = f"[System: {text}]"
    last = conversation[-1] if conversation else None
    if isinstance(last, dict) and last.get("role") == "user":
        prev = last.get("content")
        if isinstance(prev, list):
            prev.append({"type": "text", "text": notice})
            return
        if isinstance(prev, str):
            last["content"] = prev + "\n\n" + notice
            return
    conversation.append({"role": "user", "content": notice})


async def on_rejection(conversation_id: Optional[str], conversation: List[Any],
                       iteration: int, error: Any = "", *,
                       server_turn: Optional[bool] = None,
                       background: bool = False) -> bool:
    """Called by the streaming executor when the provider refuses a request
    as larger than the context window.  This is the one thing that ends a
    running unattended turn: it cannot go on.

    The refused request is the previous one, which was accepted, plus the
    model's reply and the tool results that followed.  Those results are
    removed from ``conversation`` and the model is told to write its handoff
    draft; the next ``at_iteration`` after the draft is saved continues the
    conversation elsewhere.  Returns True when the caller should send the
    (now smaller) request again, once per turn.  False leaves everything as
    it was: the error is surfaced and ``after_turn`` continues the
    conversation with a harness-written document.  Never raises."""
    try:
        if background or not conversation_id or iteration <= 0 or not enabled():
            return False
        if not (_is_server_turn(conversation_id) if server_turn is None else server_turn):
            return False
        st = _turns.get(conversation_id)
        if st is not None and (st.done or st.rejected):
            return False
        loaded = await asyncio.to_thread(_load, conversation_id)
        why = refusal(loaded[1] if loaded else None, True)
        if why:
            logger.warning(f"⛓ AUTO_HANDOFF: {conversation_id[:8]} was refused by the "
                           f"provider and is not handed off: {why}")
            return False
        shed = shed_latest_tool_results(conversation)
        if not shed:
            return False
        _append_notice(conversation, REJECTED_NOTICE.format(shed=len(shed), chars=sum(shed)))
        if len(_turns) > _TURNS_MAX:
            _turns.clear()
        _turns[conversation_id] = _Turn(
            armed_at_ms=int(time.time() * 1000), armed_iteration=iteration, rejected=True,
            evidence=_evidence(conversation_id, "rejection", iteration,
                               error=str(error)[:300], shedResults=len(shed),
                               shedChars=sum(shed)))
        # This rejection is being handled here; after_turn acts only on one
        # that ends the turn.
        from app.utils.handoff_prelude import pop_context_overflow
        pop_context_overflow(conversation_id)
        logger.warning(f"⛓ AUTO_HANDOFF: {conversation_id[:8]} was refused by the provider at "
                       f"iteration {iteration}; removed {len(shed)} tool result(s) "
                       f"({sum(shed):,} chars) and asked for a handoff draft")
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"⛓ AUTO_HANDOFF: rejection handling failed for "
                       f"{str(conversation_id)[:8]}: {exc!r}")
        return False


async def after_turn(conversation_id: Optional[str], error: Any = None, *,
                     progressed: bool = True, server_turn: Optional[bool] = None,
                     start_turn: Optional[StartTurn] = None) -> Optional[Dict[str, Any]]:
    """Called when a server-started turn has ended and its message is saved.
    If the provider rejected the prompt as too long, the conversation is
    continued.  Never raises."""
    try:
        if not conversation_id or not enabled():
            return None
        from app.utils.context_debug import is_context_overflow_error
        from app.utils.handoff_prelude import pop_context_overflow
        overflowed = pop_context_overflow(conversation_id)
        if not overflowed and not (error and is_context_overflow_error(error)):
            return None
        if not (_is_server_turn(conversation_id) if server_turn is None else server_turn):
            return None
        st = _turns.get(conversation_id)
        if st is not None and (st.continuation_id or st.stopped):
            return None                 # already continued, or reported as stopped
        child = await hand_off(conversation_id, "overflow", progressed=progressed,
                               start_turn=start_turn)
        if child is not None:
            _turns[conversation_id] = _Turn(done=True, continuation_id=child["id"])
        return child
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"⛓ AUTO_HANDOFF: rescue failed for {str(conversation_id)[:8]}: {exc!r}")
        return None
