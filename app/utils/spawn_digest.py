"""Tree status for a person watching a spawn tree (design/spawn-supervisor.md,
"Tree status").

Children of a chat_spawn(report=true) tree can work for hours or days, and
the parent hears nothing until a join wake (reported 2026-12-06).  ``digest``
says, for every conversation under one parent at any depth, what state it is
in and when something last happened in it.  The composer's wait indicator
shows it (GET /api/v1/chats/{id}/supervisor/wait).

Ephemeral by decision (2026-12-06): built on request, never written to a
transcript or a record, and no model call.  What the supervisor did is
already in its action log; the digest quotes the newest lines of it.

The activity time is not the record's ``lastActiveAt``: that moves only when
a message is appended, so a child inside a six-hour ``job_wait``, or waiting
on children of its own, looks idle on its record.  It is the newest of

  the running turn's last frame        the relay; current while it streams
  what this process last saw of it     a report it posted, its turn ending,
                                       a supervisor action on it
  the record's lastActiveAt            read once per node, and only when
                                       neither of the above is known

Only trees whose joins live in this process are seen, as with
``spawn_supervisor.status``.
"""
from __future__ import annotations

import json
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from app.utils.logging_utils import logger

MAX_NODES = 500
RECENT = 6
_LOG_TAIL_BYTES = 32_768
_ACTIVITY_MAX = 50_000

# conversation id -> epoch seconds of the last thing this process saw of it.
_activity: "OrderedDict[str, float]" = OrderedDict()
# conversation id -> its record's lastActiveAt in epoch seconds (0: unknown).
_record_at: Dict[str, float] = {}


def _reset_for_tests() -> None:
    _activity.clear()
    _record_at.clear()


def note_activity(conversation_id: Optional[str], at: Optional[float] = None) -> None:
    """Something happened in ``conversation_id``.  Never raises."""
    if not conversation_id:
        return
    at = time.time() if at is None else float(at)
    if at <= _activity.get(conversation_id, 0.0):
        return
    _activity.pop(conversation_id, None)
    _activity[conversation_id] = at
    while len(_activity) > _ACTIVITY_MAX:
        _activity.popitem(last=False)


def _seconds(value: Any) -> float:
    try:
        v = float(value or 0)
    except (TypeError, ValueError):
        return 0.0
    return v / 1000.0 if v > 1e12 else v


def _default_frame(conversation_id: str) -> Optional[Tuple[float, List[str]]]:
    from app.agents import chat_turn_relay
    return chat_turn_relay.frame_info(conversation_id)


def _default_record_at(conversation_id: str) -> float:
    from app.utils import chat_post
    loaded = chat_post._load(conversation_id)
    return _seconds((loaded[1] if loaded else {}).get("lastActiveAt"))


def _activity_of(cid: str, frame: Callable[[str], Any],
                 record_at: Callable[[str], float]) -> Tuple[float, List[str]]:
    """``(epoch seconds or 0, hold reasons of its running turn)``."""
    at = _activity.get(cid, 0.0)
    holds: List[str] = []
    info = frame(cid)
    if info:
        at = max(at, float(info[0]))
        holds = [str(h) for h in info[1]]
    if not at:
        if cid not in _record_at:
            try:
                _record_at[cid] = float(record_at(cid) or 0.0)
            except Exception as exc:  # noqa: BLE001 -- a status read must not fail
                logger.debug(f"spawn_digest: record read failed for {cid[:8]}: {exc!r}")
                _record_at[cid] = 0.0
        at = _record_at[cid]
    return at, holds


def _ms(at: float) -> Optional[int]:
    return int(at * 1000) if at > 0 else None


def _recent(root_id: str, wanted: Set[str], titles: Dict[str, str],
            with_unnamed: bool) -> List[Dict[str, Any]]:
    """The newest supervisor actions on ``wanted`` from the tree's action
    log; actions on no node (an outage, the tree closing) only for the
    tree's root."""
    from app.utils.spawn_supervisor import _log_path
    try:
        path = _log_path(root_id)
        if not path.exists():
            return []
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _LOG_TAIL_BYTES))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = tail.splitlines()
    if size > _LOG_TAIL_BYTES:
        lines = lines[1:]                  # the first line was cut
    out: List[Dict[str, Any]] = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict):
            continue
        node = rec.get("node")
        if not (node in wanted or (not node and with_unnamed)):
            continue
        item: Dict[str, Any] = {"at": rec.get("at"), "action": str(rec.get("action") or ""),
                                "node": node or None, "title": titles.get(node, "") if node else ""}
        for key in ("cause", "reason", "kind", "how"):
            if rec.get(key):
                item[key] = str(rec[key])[:120]
        out.append(item)
    return out[-RECENT:]


def digest(conversation_id: Optional[str], *, active: Optional[List[str]] = None,
           frame: Optional[Callable[[str], Any]] = None,
           record_at: Optional[Callable[[str], float]] = None) -> Optional[Dict[str, Any]]:
    """The conversations under ``conversation_id``, depth first, with their
    state and last activity; None when it waits on no children.  Reads
    only: creates no join and starts nothing."""
    from app.utils import spawn_join as sj
    cid = conversation_id or ""
    if cid not in sj._joins:
        return None
    frame = frame or _default_frame
    record_at = record_at or _default_record_at
    live = set(sj._default_active() if active is None else active)
    nodes: List[Dict[str, Any]] = []
    seen: Set[str] = {cid}

    def visit(parent_id: str, depth: int) -> None:
        join = sj._joins.get(parent_id)
        if join is None or depth > 64:
            return
        for child_id, child in list(join.children.items()):
            if child_id in seen or len(nodes) >= MAX_NODES:
                continue
            seen.add(child_id)
            at, holds = _activity_of(child_id, frame, record_at)
            nodes.append({
                "id": child_id, "parent": parent_id, "depth": depth, "title": child.title,
                "state": sj.child_state(child_id, child, live),
                "activityAt": _ms(at), "held": holds, "waitingOn": list(child.busy),
                "pokes": child.pokes, "reason": child.reason, "lastCause": child.last_cause,
            })
            visit(child_id, depth + 1)

    visit(cid, 1)
    # How many conversations are under each one, at any depth.  The list is
    # depth first, so a node's descendants are the deeper nodes that follow.
    for i, n in enumerate(nodes):
        below: List[str] = []
        for m in nodes[i + 1:]:
            if m["depth"] <= n["depth"]:
                break
            below.append(m["state"])
        n["under"] = len(below)
        n["underRunning"] = below.count("running")
        n["underPaused"] = below.count("paused")
    counts: Dict[str, int] = {}
    for n in nodes:
        counts[n["state"]] = counts.get(n["state"], 0) + 1
    newest = max((n for n in nodes if n["activityAt"]), key=lambda n: n["activityAt"], default=None)
    root_id = sj.root_of(cid)
    titles = {n["id"]: n["title"] for n in nodes}
    return {
        "conversationId": cid, "nodes": nodes, "counts": counts,
        "latest": ({"id": newest["id"], "title": newest["title"], "at": newest["activityAt"]}
                   if newest else None),
        "recent": _recent(root_id, seen, titles, with_unnamed=root_id == cid),
        "truncated": len(nodes) >= MAX_NODES,
    }
