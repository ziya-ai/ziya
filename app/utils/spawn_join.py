"""Join for chat_spawn(report=true): count the children's reports and resume
the parent (design/research-modes.md, "Join").

A parent that spawns children with ``report=true`` is waiting for them.
Each child is told to post its findings into the parent with ``chat_post``
in ``context`` mode: the post is saved on the parent's record and starts no
turn.  This module records who is waiting on whom
and writes the notice that resumes a parent; the supervisor
(app/utils/spawn_supervisor.py, design/spawn-supervisor.md) decides when.

When every child is settled a notice is appended to the parent's record
(how many reported, which failed and why) and a turn is started there from
the record.  The reports are already in the record as
peer posts, so the resumed turn reads them as history.

A child's state, as its parent sees it:

  queued    created, not started: the lineage's running cap is reached
            (app/utils/chat_spawn.py); it starts when a running turn ends
  running   its turn is running
  waiting   its turn has ended and it is waiting on children of its own
  reported  it posted to the parent at least once.  The parent stops
            waiting on it then, whether or not its turn has ended: what it
            adds later is another post on the parent's record, and the
            supervisor follows it until its turn ends cleanly
  silent    its turn ended without a post; the supervisor restarts or
            reminds it
  failed    the supervisor gave up on it (stopped by a person, out of
            context, or over its budget); the reason is kept
  paused    held by "pause all children" (spawn_supervisor.pause_children):
            not started, restarted, reminded or resumed until the pause is
            lifted; its parent goes on waiting for it

``reported`` and ``failed`` are settled.  A child that has reported and is
still ``running`` (or ``waiting``) does not hold its parent either
(``owes_nothing``).

``waiting`` is what makes several levels work: a child that spawned its own
reporting children ends its first turn without a report, is resumed by its
own join, and reports then.  Reports climb one level per join; no
``submit`` post is involved, so ``chat_post``'s depth guard does not apply.

A parent whose turn is running is not interrupted: the wake is made once
that turn has ended.

State is in memory, like the turns it watches, and the supervisor mirrors
it to ``<ZIYA_HOME>/supervisor/`` so a pending join survives a restart.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from app.utils.logging_utils import logger

JOIN_PREFIX = "[Ziya: child conversations"
REPORT_TARGET = "parent"

_SETTLED = ("reported", "failed")
# How the reason of a child stopped on purpose begins ("stopped by the
# user", "stopped by the conversation 1a2b3c4d").  The parent's notice
# tells it not to bring such a child back.
STOPPED_PREFIX = "stopped by "


@dataclass
class _Child:
    title: str
    started: bool = True
    reported: bool = False
    error: str = ""
    # Created but waiting for a free slot under the lineage's running cap
    # (chat_spawn._queue).  Not restarted or reminded while it waits.
    queued: bool = False
    # Supervisor bookkeeping (spawn_supervisor._follow_up).
    pokes: int = 0                     # restarts and reminders so far
    # Turns started to see whether the model service is back after its
    # turn died of an outage (spawn_supervisor, cause "infra").  Not
    # counted against MAX_POKES: the failure was not the node's.
    probes: int = 0
    since: Optional[float] = None      # when it was first seen ended, unsettled
    last_cause: str = ""
    failed: bool = False
    reason: str = ""
    # Background work (jobs, Task Card runs) it left running when its turn
    # ended, and how often it was resumed because such work finished.
    busy: List[str] = field(default_factory=list)
    resumes: int = 0
    # After its report: "" (its turn has not been looked at since), "open"
    # (it is still working, or its turn was cut off and is being restarted;
    # the parent does not wait for it), "done" (nothing more to follow).
    after: str = ""
    # Id of its turn that was running when the server was stopped
    # (spawn_supervisor.note_shutdown).  After the restart that turn is
    # resumed at once, with no restart counted.
    halted: str = ""
    # Held by "pause all children" (spawn_supervisor.pause_children).
    paused: bool = False
    # The pause cancelled its running turn.  When the pause is lifted that
    # turn is carried on at once, with no restart counted.
    pause_cut: bool = False


def owes_nothing(state: str, child: "_Child") -> bool:
    """Whether a parent need not wait on this child any longer: it is
    settled, or it has reported and is carrying on (anything it adds reaches
    the parent as a later post)."""
    return state in _SETTLED or child.reported


def still_working(state: str, child: "_Child") -> bool:
    return child.reported and (state in ("running", "waiting") or child.after == "open")


@dataclass
class _Join:
    parent_id: str
    children: "OrderedDict[str, _Child]" = field(default_factory=OrderedDict)
    root_id: str = ""                  # the tree's top conversation
    wakes: int = 0                     # wake attempts that raised
    next_wake_at: float = 0.0
    mode: Optional[Dict[str, str]] = None

    def __post_init__(self) -> None:
        self.root_id = self.root_id or self.parent_id


_joins: Dict[str, _Join] = {}
# conversation id -> the continuation that took over its role (transfer).
_aliases: Dict[str, str] = {}
_turn_modes: "OrderedDict[str, Dict[str, str]]" = OrderedDict()
_TURN_MODES_MAX = 256


def _reset_for_tests() -> None:
    _joins.clear()
    _aliases.clear()
    _turn_modes.clear()
    from app.utils import spawn_supervisor
    spawn_supervisor._reset_for_tests()
    from app.utils import spawn_digest
    spawn_digest._reset_for_tests()


def root_of(conversation_id: Optional[str]) -> str:
    """The top conversation of the tree ``conversation_id`` is in: the root
    of the join that waits on it or that it waits with, else itself."""
    cid = conversation_id or ""
    for join in _joins.values():
        if cid in join.children:
            return join.root_id
    own = _joins.get(cid)
    return own.root_id if own is not None else cid


# ── the spawning turn's research mode ─────────────────────────────────────
# A resumed parent turn is server-started and would read only the saved
# preference.  The mode of the turn that spawned (possibly tab-only, or an
# armed Exhaustive) is kept here and handed to the resumed turn.

def note_turn_mode(conversation_id: Optional[str], mode: Any) -> None:
    if not conversation_id:
        return
    _turn_modes.pop(conversation_id, None)
    if mode is not None and hasattr(mode, "to_dict"):
        _turn_modes[conversation_id] = mode.to_dict()
        while len(_turn_modes) > _TURN_MODES_MAX:
            _turn_modes.popitem(last=False)


def turn_mode(conversation_id: Optional[str]) -> Optional[Dict[str, str]]:
    mode = _turn_modes.get(conversation_id or "")
    return dict(mode) if mode else None


# ── registration and reports ──────────────────────────────────────────────

def register(parent_id: str, started: List[Dict[str, Any]], *, watch: bool = True) -> None:
    """Called by chat_spawn for a ``report=true`` call.  ``started`` is its
    per-child result list.  A second call from the same parent while a join
    is pending adds to it."""
    if not parent_id or not started:
        return
    # Under the conversation that holds the parent's role now.  A child's
    # report is written to that conversation (chat_post._spawner_of) and
    # counted for its join (note_report), and it is the one resumed.  Kept
    # under a parent whose role had moved (automatic handoff, replace), the
    # join never saw a report and the parent waited for ever (2026-12-08).
    holder = _current(parent_id)
    join = _joins.get(holder)
    if join is None:
        join = _joins[holder] = _Join(holder, root_id=root_of(holder))
    # The mode of the turn that spawned, which ran in ``parent_id``.
    join.mode = turn_mode(parent_id) or join.mode
    for s in started:
        cid = s.get("conversationId")
        if cid:
            join.children[cid] = _Child(title=s.get("title") or "untitled",
                                        started=not s.get("turnError") and not s.get("queued"),
                                        error=str(s.get("turnError") or ""),
                                        queued=bool(s.get("queued")))
    from app.utils import spawn_supervisor
    spawn_supervisor.on_register(join, watch=watch)


def pending(conversation_id: Optional[str]) -> bool:
    return bool(conversation_id) and conversation_id in _joins


def wait_status(parent_id: str) -> Dict[str, Any]:
    """Composer status, using the same settlement rule as the supervisor."""
    join = _joins.get(parent_id)
    children = list(join.children.items()) if join else []
    active = set(_default_active())
    remaining = sum(
        not owes_nothing(child_state(cid, child, active), child)
        for cid, child in children
    )
    return {"conversationId": parent_id, "remaining": remaining}


def _current(conversation_id: str) -> str:
    """``conversation_id``, or the conversation that took over its role."""
    seen = set()
    while conversation_id in _aliases and conversation_id not in seen:
        seen.add(conversation_id)
        conversation_id = _aliases[conversation_id]
    return conversation_id


def transfer(old_id: str, new_id: str, title: Optional[str] = None) -> None:
    """``new_id`` takes over ``old_id``'s place in every pending join
    (automatic handoff, app/utils/auto_handoff.py): as a child some parent
    is waiting on, and as a parent waiting on its own children.  A report
    addressed to ``old_id`` afterwards is counted for ``new_id``.

    Synchronous, and called while ``old_id``'s turn is still running and
    ``new_id``'s has started, so no tick sees a child that is neither."""
    if not old_id or not new_id or old_id == new_id:
        return
    for join in _joins.values():
        if join.root_id == old_id:
            join.root_id = new_id
        if old_id in join.children:
            if title:
                join.children[old_id].title = title
            join.children = OrderedDict(
                (new_id if cid == old_id else cid, child)
                for cid, child in join.children.items())
    own = _joins.pop(old_id, None)
    if own is not None:
        own.parent_id = new_id
        _joins[new_id] = own
    mode = _turn_modes.get(old_id)
    if mode:
        _turn_modes[new_id] = dict(mode)
    _aliases[old_id] = new_id
    from app.utils import spawn_supervisor
    spawn_supervisor.on_transfer(old_id, new_id)


def describe(parent_id: Optional[str]) -> List[Dict[str, str]]:
    """The children ``parent_id`` is waiting on: id, title and state text."""
    join = _joins.get(parent_id or "")
    if join is None:
        return []
    st = states(join, set(_default_active()))
    return [{"id": cid, "title": child.title, "state": _STATE_TEXT[st[cid]]}
            for cid, child in join.children.items()]


def note_report(source_id: str, target_id: str) -> Optional[Dict[str, int]]:
    """A post from ``source_id`` landed on ``target_id``.  If that is a
    child reporting to a parent with a pending join, count it."""
    source_id, target_id = _current(source_id), _current(target_id)
    from app.utils import spawn_digest
    spawn_digest.note_activity(source_id)
    from app.utils import spawn_supervisor
    spawn_supervisor.on_addendum(source_id, target_id)
    join = _joins.get(target_id)
    child = join.children.get(source_id) if join else None
    if child is None:
        return None
    child.reported = True
    from app.utils import spawn_supervisor
    spawn_supervisor.on_change(join.root_id)
    return {"reported": sum(1 for c in join.children.values() if c.reported),
            "total": len(join.children)}


def note_started(child_id: str, error: str = "") -> None:
    """A queued child's turn was started (chat_spawn.drain_queue), or the
    attempt raised.  One that did not start is "silent" from here on, and
    the supervisor restarts it."""
    for join in _joins.values():
        child = join.children.get(child_id)
        if child is None:
            continue
        child.queued, child.started, child.error = False, not error, error
        from app.utils import spawn_supervisor
        spawn_supervisor.on_change(join.root_id)
        return


# ── state ─────────────────────────────────────────────────────────────────

def child_state(child_id: str, child: _Child, active: Any) -> str:
    if child.paused and not child.failed:
        return "paused"
    if child.queued:
        return "queued"
    if child.started and child_id in active:
        return "running"
    if child_id in _joins:
        return "waiting"
    if child.reported:
        return "reported"
    return "failed" if child.failed else "silent"


def states(join: _Join, active: Any) -> Dict[str, str]:
    return {cid: child_state(cid, c, active) for cid, c in join.children.items()}


_STATE_TEXT = {
    "reported": "finished; reported",
    "silent": "ended without reporting; being restarted or reminded",
    "failed": "did not deliver; read it with chat_read",
    "running": "still running",
    "waiting": "waiting on its own children",
    "queued": "created; waiting for a free slot to start",
    "paused": "paused; carries on when its pause is lifted",
}


def notice_text(join: _Join, st: Dict[str, str], final: bool = True) -> str:
    """The notice a resumed parent reads.  Written when no child is owed a
    wait any longer; ``final`` is kept for callers that pass it."""
    from app.utils.ziya_links import chat_link
    total = len(st)
    reported = sum(1 for c in join.children.values() if c.reported)
    stopped = sum(1 for cid, s in st.items() if s == "failed"
                  and (join.children[cid].reason or "").startswith(STOPPED_PREFIX))
    failed = sum(1 for s in st.values() if s == "failed") - stopped
    working = 0
    lines = []
    for cid, child in join.children.items():
        why = _STATE_TEXT[st[cid]]
        if st[cid] == "failed" and (child.reason or "").startswith(STOPPED_PREFIX):
            why = f"did not deliver ({child.reason}); it is not restarted"
        elif st[cid] == "failed":
            why = f"did not deliver ({child.reason or 'no report'}); read it with chat_read"
        elif still_working(st[cid], child):
            working += 1
            why = ("reported; still working after its report (or being restarted because "
                   "that work was cut off). Anything it adds will be posted here later")
        lines.append(f"- \u201c{child.title}\u201d ({chat_link(cid)}): {why}")
    if working:
        head = (f"{JOIN_PREFIX}: {reported} of {total} reported; {working} of them "
                f"{'is' if working == 1 else 'are'} still working. The user did not type this.]")
    else:
        head = (f"{JOIN_PREFIX}: all {total} have finished; {reported} of {total} reported. "
                "The user did not type this.]")
    tail = ("Their reports are the posts above in this conversation. Carry on with the "
            "work that was waiting on them.")
    if working:
        tail += (" Do not wait for the ones still working: a later post from one of them is "
                 "an addendum to its report. Once all children finish their follow-up work, "
                 "you are resumed once more if any addendum arrived.")
    if failed:
        tail += (f" {failed} did not deliver, so what you have is incomplete: say so in your "
                 "own report, naming them. For each one, decide whether to do its part "
                 "yourself, have it restarted in place with its transcript kept "
                 "(chat_supervise(action=\"retry\", chat_id=<its id>); you are resumed again "
                 "when it reports), start a replacement with chat_spawn, or record the "
                 "avenue as blocked with the reason given. A reason that names a closed "
                 "connection or expired credentials is an outage, not a fault of the work: "
                 "retry it.")
    if stopped:
        tail += (f" {stopped} {'was' if stopped == 1 else 'were'} stopped on purpose. Do not "
                 "restart, retry or replace a stopped child, and do not do its part yourself "
                 "unless the user asks for that. Say in your answer which parts were stopped "
                 "and are missing.")
    return head + "\n" + "\n".join(lines) + "\n" + tail


# ── waking the parent ─────────────────────────────────────────────────────

def _write_notice(parent_id: str, text: str, *, title: str = "Child conversations",
                  flag: str = "spawnJoin", action: Optional[Dict[str, str]] = None) -> str:
    """Append a notice to ``parent_id``'s record as a peer message.  The
    supervisor writes its own with another ``title`` and ``flag``.
    ``action`` is something the reader can do about the notice; the
    transcript shows it as a button (frontend PeerPostNotice)."""
    from app.utils import chat_post
    from app.utils.chat_message_ops import chat_record_lock
    from app.utils.ziya_links import chat_link
    loaded = chat_post._load(parent_id)
    if loaded is None:
        raise RuntimeError(f"parent conversation {parent_id!r} not found")
    project_id, _raw = loaded
    now = int(time.time() * 1000)
    body = text.split("]\n", 1)[1] if "]\n" in text else text
    message = {
        "id": str(uuid.uuid4()), "role": chat_post.PEER_ROLE, "content": text,
        "timestamp": now, "_serverAuthored": True, flag: True,
        "peerPost": {"fromChatId": parent_id, "fromTitle": title,
                     "fromProjectId": project_id, "fromMessageIndex": None,
                     "link": chat_link(parent_id), "mode": "context", "text": body},
    }
    if action:
        message["peerPost"]["action"] = dict(action)
    storage = chat_post._storage(project_id)
    with chat_record_lock(storage):
        path = storage._chat_file(parent_id)
        raw = storage._read_json(path)
        if not raw:
            raise RuntimeError(f"parent conversation {parent_id!r} vanished")
        raw.setdefault("messages", []).append(message)
        raw["lastActiveAt"] = now
        raw["_version"] = max(now, int(raw.get("_version") or 0) + 1)
        storage._write_json(path, raw)
    return message["id"]


async def _default_wake(join: _Join, text: str, final: bool) -> None:
    from app.utils.server_turn import start_server_turn
    message_id = await asyncio.to_thread(_write_notice, join.parent_id, text)
    await start_server_turn(
        join.parent_id,
        {"kind": "spawn_join", "final": final, "messageId": message_id},
        research_mode=join.mode)


def _default_active() -> List[str]:
    from app.agents import chat_turn_relay
    return chat_turn_relay.active_conversation_ids()


async def tick(**kw: Any) -> List[str]:
    """One supervisor pass; returns the parents resumed.  The join's own
    entry point: it takes ``run_pass``'s arguments, and unless a ``judge``
    is given the root completion check makes no model call."""
    from app.utils import spawn_supervisor
    kw.setdefault("judge", spawn_supervisor.no_judge)
    return (await spawn_supervisor.run_pass(**kw))["woken"]


# ── the instruction footer ────────────────────────────────────────────────

def report_footer(parent_title: str, parent_id: str) -> str:
    from app.utils.ziya_links import chat_link
    title = (parent_title or "").strip() or "untitled"
    return (
        f"\n\n[Reporting, added by Ziya: this conversation was started by \u201c{title}\u201d "
        f"({chat_link(parent_id)}), which is waiting for your result. When you have finished, "
        f"post your findings to it with chat_post(chat_id=\"{REPORT_TARGET}\", mode=\"context\"): "
        "what you established, the evidence for each point (file and line, command, query), "
        "anything blocked and why, and any further avenues you recommend. Write it to stand "
        "alone. Post once, at the end. The conversation that started you stops waiting for "
        "you when you post; if you go on working after that, post only what is new, as an "
        "addendum. For long work, keep progress in a status file under "
        ".ziya/ and name it in the post. If you start a long background job or Task Card "
        "run, wait on it inside this turn where you can (job_wait). If you end the turn "
        "while it is still running, you are left alone until it ends and are resumed then "
        "with its result. If you start children of your own with report=true, "
        "end your turn after starting them; you are resumed when they have finished, and you "
        "report then. The conversation that started you is resumed when all its children "
        "have finished.]"
    )
