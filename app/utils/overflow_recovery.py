"""Planner for context overflow recovery (design/context-overflow-recovery.md).

When a provider refuses a request as larger than the model's window, ``plan``
turns what is known about the prompt into one *recovery record*: what was
sent, which steps are taken automatically, where the tokens are, which
further options exist and what each would leave, and one recommendation.

A turn a person sent gets the record as a card and the person chooses.  A
turn the server started (a spawned child, a turn started by a post, a batch
root, a join-resumed turn) has the record's plan applied for it.

``plan`` is pure: every figure it uses is in ``Inputs``, in tokens of the
prompt as sent.  It reads no storage and changes nothing.  The helpers at the
end derive some of those figures from a conversation; applying a plan is the
executor's work (build order step 2 onwards) and is not in this module.

Ladder, each rung taken only while the projection does not fit:

  every turn        fold older tool output; move unused MCP tools and unused
                    skills within reach
  server-started    system-owned files to handles; mute the largest finished
                    turns; shed this turn's newest tool results; drop
                    person-selected files; hand off with a trimmed file set;
                    stop and report
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

# A projection "fits" when it is under this share of the limit.  Projections
# are estimates; a re-send that lands a few thousand tokens over is refused
# again and costs the one retry a turn gets.
FIT_MARGIN = 0.95
# There is deliberately no lower "comfortable" ratio: the planner makes only
# as much room as it takes to fit.  A 65% target was tried and rejected
# (2026-11-30): most useful work happens between 85% and 95% of the window.
# A spender is "dominant" from this share of the prompt.
DOMINANT_SHARE = 0.5
LARGEST_ITEMS = 4

SYSTEM_OWNERS = ("model", "auto", "inherited")
# In ladder order.
RUNGS = ("fold", "tools_within_reach", "files_to_handles", "mute",
         "shed_results", "drop_selected_files", "handoff")


@dataclass(frozen=True)
class Settings:
    fit_margin: float = FIT_MARGIN
    auto_tool_move: bool = True
    # False: a server-started turn gets the card and waits, like a person's.
    server_decides: bool = True
    allow_drop_selected_files: bool = True
    allow_handoff: bool = True


@dataclass(frozen=True)
class FileItem:
    path: str
    tokens: int
    owner: Optional[str] = None          # None/'user', or one of SYSTEM_OWNERS
    last_touch: Optional[int] = None     # turn it was last used in; None = never


@dataclass(frozen=True)
class TurnItem:
    """One earlier turn as it is sent (after folding)."""
    turn: int
    tokens: int
    preview: str = ""
    # Never muted automatically or pre-selected: the turn that carries the
    # assignment, a report the model has not read.
    protected: bool = False
    # The message that started the turn being recovered.
    current: bool = False


@dataclass(frozen=True)
class Capability:
    """An MCP server (``mcp:<name>``), a skill (``skill:<name>``) or a
    builtin category (``builtin:<name>``, never moved)."""
    key: str
    movable_tokens: int                  # definitions of what was never used
    movable_count: int = 0
    kept: Tuple[str, ...] = ()           # tools already called; stay loaded
    used: bool = False                   # a skill that was exercised


@dataclass(frozen=True)
class Inputs:
    limit: int
    sent_tokens: int                     # the refused request
    turn_started_by: str = "person"      # 'person' | 'server'
    iteration: int = 0
    error: str = ""
    prior_attempts: Tuple[Dict[str, Any], ...] = ()
    files: Tuple[FileItem, ...] = ()
    turns: Tuple[TurnItem, ...] = ()
    capabilities: Tuple[Capability, ...] = ()
    # What a fold of every eligible span would save beyond what the sent
    # prompt already had folded.
    fold_saving_tokens: int = 0
    fold_count: int = 0
    tool_output_this_turn: int = 0
    tool_output_earlier: int = 0
    chat_tokens: int = 0
    ast_tokens: int = 0
    overhead_tokens: int = 0             # tool and skill definitions, fixed system text
    # This turn's newest tool results (the ones the refused request added).
    shed_tokens: int = 0
    shed_count: int = 0
    handoff_document_tokens: int = 0
    has_draft: bool = False
    largest_tool_results: Tuple[Tuple[str, int], ...] = ()


# ── small helpers ─────────────────────────────────────────────────────────

def _is_system(f: FileItem) -> bool:
    return f.owner in SYSTEM_OWNERS


def _drop_order(files: Iterable[FileItem]) -> List[FileItem]:
    """Never referenced first, then longest unreferenced, larger first."""
    return sorted(files, key=lambda f: (0 if f.last_touch is None else 1,
                                        f.last_touch or 0, -f.tokens, f.path))


def _carry_order(files: Iterable[FileItem]) -> List[FileItem]:
    """Most recently referenced first; never referenced last."""
    return sorted(files, key=lambda f: (0 if f.last_touch is not None else 1,
                                        -(f.last_touch or 0), f.tokens, f.path))


def _file_dict(f: FileItem) -> Dict[str, Any]:
    return {"path": f.path, "tokens": f.tokens, "owner": f.owner or "user",
            "lastTouch": f.last_touch}


def _turn_dict(t: TurnItem) -> Dict[str, Any]:
    return {"turn": t.turn, "tokens": t.tokens, "preview": t.preview}


def _movable(caps: Iterable[Capability]) -> List[Capability]:
    out = []
    for c in caps:
        kind = c.key.partition(":")[0]
        if kind == "builtin" or c.movable_tokens <= 0:
            continue
        if kind == "skill" and c.used:
            continue
        out.append(c)
    return out


def _step(kind: str, summary: str, saved: int, items: List[Any],
          undoable: bool = True) -> Dict[str, Any]:
    return {"kind": kind, "summary": summary, "items": items,
            "savedTokens": int(saved), "undoable": undoable}


def _pct(tokens: float, limit: int) -> int:
    return int(round(100 * tokens / limit)) if limit > 0 else 0


_SPENDER_TEXT = {
    "one_message": "one message is most of the prompt; nothing but editing it, "
                   "or attaching it as a file, makes room",
    "tool_output_this_turn": "tool output from the turn in progress is most of the prompt, "
                             "and it is not folded while the model is still using it",
    "history": "earlier turns and their tool output are most of the prompt",
    "files_auto": "files Ziya added are most of the prompt; a continuation that "
                  "carried them would be as full",
    "files_selected": "files you selected are most of the prompt; folding, muting and "
                      "handing off do not remove them",
    "tools_and_skills": "tool and skill definitions are most of the prompt",
    "mixed": "no single spender is most of the prompt",
}


def dominant_spender(breakdown: Dict[str, Any], turns: Sequence[TurnItem], limit: int) -> str:
    current = max((t.tokens for t in turns if t.current), default=0)
    if current >= DOMINANT_SHARE * limit:
        return "one_message"
    total = sum(breakdown[k] for k in ("filesSelected", "filesAuto", "toolOutputEarlier",
                                      "toolOutputThisTurn", "chat", "toolsAndSkills", "ast"))
    if total <= 0:
        return "mixed"
    shares = {
        "tool_output_this_turn": breakdown["toolOutputThisTurn"],
        "history": breakdown["toolOutputEarlier"] + breakdown["chat"],
        "files_selected": breakdown["filesSelected"],
        "files_auto": breakdown["filesAuto"],
        "tools_and_skills": breakdown["toolsAndSkills"],
    }
    files = shares["files_selected"] + shares["files_auto"]
    name, value = max(shares.items(), key=lambda kv: kv[1])
    if value >= DOMINANT_SHARE * total:
        return name
    if files >= DOMINANT_SHARE * total:
        return ("files_selected" if shares["files_selected"] >= shares["files_auto"]
                else "files_auto")
    return "mixed"


# ── the planner ───────────────────────────────────────────────────────────

def plan(inp: Inputs, settings: Settings = Settings()) -> Dict[str, Any]:
    """The recovery record for one refusal.  Pure."""
    limit = max(1, int(inp.limit))
    fit = settings.fit_margin * limit
    decided_by = ("server" if inp.turn_started_by == "server" and settings.server_decides
                  else "person")

    attempts = [dict(a) for a in inp.prior_attempts]
    attempts.append({"iteration": inp.iteration, "tokens": int(inp.sent_tokens),
                     "outcome": "refused", **({"error": inp.error[:300]} if inp.error else {})})

    # Automatic, lossless rungs: taken on every turn.
    steps: List[Dict[str, Any]] = []
    size = int(inp.sent_tokens)
    fold_saved = max(0, int(inp.fold_saving_tokens))
    if fold_saved:
        steps.append(_step("fold", f"Folded {inp.fold_count} older tool results",
                           fold_saved, [], undoable=False))
        size -= fold_saved
    moved = _movable(inp.capabilities) if settings.auto_tool_move else []
    moved_tokens = sum(c.movable_tokens for c in moved)
    if moved:
        n_tools = sum(c.movable_count for c in moved if c.key.startswith("mcp:"))
        n_skills = sum(1 for c in moved if c.key.startswith("skill:"))
        steps.append(_step(
            "tools_within_reach",
            f"Moved {n_tools} unused tools and {n_skills} skills within reach",
            moved_tokens,
            [{"key": c.key, "tokens": c.movable_tokens, "count": c.movable_count,
              "kept": list(c.kept)} for c in moved]))
        size -= moved_tokens
    size = max(0, size)
    overhead = max(0, int(inp.overhead_tokens) - moved_tokens)

    system_files = [f for f in inp.files if _is_system(f)]
    user_files = [f for f in inp.files if not _is_system(f)]
    auto_tokens = sum(f.tokens for f in system_files)
    user_tokens = sum(f.tokens for f in user_files)
    mutable = sorted((t for t in inp.turns if not t.protected and not t.current and t.tokens > 0),
                     key=lambda t: (-t.tokens, t.turn))

    largest = sorted(
        [{"kind": "file", "ref": f.path, "tokens": f.tokens} for f in inp.files]
        + [{"kind": "turn", "ref": t.turn, "tokens": t.tokens} for t in inp.turns]
        + [{"kind": "tool_result", "ref": label, "tokens": int(tok)}
           for label, tok in inp.largest_tool_results],
        key=lambda d: -d["tokens"])[:LARGEST_ITEMS]
    breakdown = {
        "filesSelected": user_tokens, "filesAuto": auto_tokens,
        "toolOutputEarlier": max(0, int(inp.tool_output_earlier) - fold_saved),
        "toolOutputThisTurn": int(inp.tool_output_this_turn),
        "chat": int(inp.chat_tokens), "toolsAndSkills": overhead,
        "ast": int(inp.ast_tokens), "largest": largest,
    }
    dominant = dominant_spender(breakdown, inp.turns, limit)
    breakdown["dominant"] = dominant

    def handoff_start(file_tokens: int) -> int:
        return file_tokens + overhead + int(inp.ast_tokens) + int(inp.handoff_document_tokens)

    record: Dict[str, Any] = {
        "turnStartedBy": inp.turn_started_by, "decidedBy": decided_by, "limit": limit,
        # The size a projection must be under to count as fitting.
        "fitTokens": int(fit),
        # How many turns the planner counted; the client maps a turn number
        # to its messages only when it counts the same.
        "turnCount": len(inp.turns),
        "attempts": attempts, "steps": steps, "breakdown": breakdown,
        "options": [], "destinations": {}, "recommendation": None, "notNeeded": [],
    }

    def finish(outcome: str, projected: int, recommendation: Dict[str, Any]) -> Dict[str, Any]:
        used = {s["kind"] for s in record["steps"]}
        record.update(outcome=outcome, projectedTokens=int(projected),
                      recommendation=recommendation,
                      notNeeded=[r for r in RUNGS if r not in used])
        return record

    if size <= fit:
        return finish("recovered", size, {
            "destination": "resume", "optionIds": [],
            "because": "folding and moving unused tools made enough room"})

    if decided_by == "person":
        return _card(inp, settings, record, finish, size, limit, fit, dominant,
                     system_files, user_files, auto_tokens, user_tokens, mutable,
                     handoff_start)
    return _unattended(inp, settings, record, finish, size, limit, fit, dominant,
                       system_files, user_files, auto_tokens, mutable, handoff_start)


def _card(inp, settings, record, finish, size, limit, fit, dominant,
          system_files, user_files, auto_tokens, user_tokens, mutable, handoff_start):
    """Options, projections and a recommendation for a person to choose from.
    Nothing here is applied."""
    resume = size - auto_tokens
    picked: List[TurnItem] = []
    for t in mutable:
        if resume <= fit:
            break
        picked.append(t)
        resume -= t.tokens
    picked_ids = {t.turn for t in picked}
    muted = sum(t.tokens for t in picked)

    options = [
        {"id": "remove_auto_files", "appliesTo": "either", "savedTokens": auto_tokens,
         "preselected": auto_tokens > 0, "items": [_file_dict(f) for f in system_files]},
        # A file a person selected is never pre-checked.
        {"id": "remove_selected_files", "appliesTo": "either", "savedTokens": 0,
         "preselected": False, "items": [_file_dict(f) for f in _drop_order(user_files)]},
        {"id": "mute_turns", "appliesTo": "resume", "savedTokens": muted,
         "preselected": bool(picked),
         "items": [{**_turn_dict(t), "preselected": t.turn in picked_ids} for t in mutable]},
    ]
    record["options"] = [o for o in options if o["items"]]
    preselected = [o["id"] for o in record["options"] if o["preselected"]]

    start = handoff_start(user_tokens)
    start_all = handoff_start(user_tokens + auto_tokens)
    resume_fits = resume <= fit
    handoff_ok = settings.allow_handoff and start <= fit
    record["destinations"] = {
        "resume": {"projectedTokens": int(resume), "fits": resume_fits},
        "handoff": {"projectedTokens": int(start), "fits": handoff_ok,
                    "projectedWithAllFiles": int(start_all),
                    "projectedWithNoFiles": int(handoff_start(0)),
                    "hasDraft": bool(inp.has_draft)},
    }
    why = _SPENDER_TEXT[dominant]
    if dominant == "one_message":
        return finish("card", resume, {"destination": None, "optionIds": [], "because": why})
    # Resuming keeps what the turn read and reasoned over, so it is
    # recommended whenever it fits, however full that leaves the window.
    if resume_fits:
        return finish("card", resume, {
            "destination": "resume", "optionIds": preselected,
            "because": f"{why}; the suggested changes leave {_pct(resume, limit)}% here"})
    # A continuation carries the files, so it is not the answer when files
    # are the spender, even if its start would fit.
    if handoff_ok and dominant not in ("files_selected", "files_auto"):
        ids = [i for i in preselected if i != "mute_turns"]
        return finish("card", start, {
            "destination": "handoff", "optionIds": ids,
            "because": (f"{why}; making room here still leaves {_pct(resume, limit)}%, "
                        f"a continuation starts at {_pct(start, limit)}%")})
    return finish("card", resume, {
        "destination": None, "optionIds": preselected,
        "because": (f"{why}; after the suggested changes the prompt is still "
                    f"{_pct(resume, limit)}% here and a continuation would start at "
                    f"{_pct(start, limit)}%. Choose files to remove")})


def _unattended(inp, settings, record, finish, size, limit, fit, dominant,
                system_files, user_files, auto_tokens, mutable, handoff_start):
    """Take rungs in order until the projection fits; then hand off; then stop."""
    steps = record["steps"]
    automatic = list(steps)
    why = _SPENDER_TEXT[dominant]

    if size > fit and system_files:
        steps.append(_step("files_to_handles",
                           f"Moved {len(system_files)} added files to handles",
                           auto_tokens, [_file_dict(f) for f in system_files]))
        size -= auto_tokens
    taken: List[TurnItem] = []
    for t in mutable:
        if size <= fit:
            break
        taken.append(t)
        size -= t.tokens
    if taken:
        steps.append(_step("mute", f"Muted {len(taken)} earlier turns",
                           sum(t.tokens for t in taken), [_turn_dict(t) for t in taken]))
    if size > fit and inp.shed_tokens > 0:
        steps.append(_step("shed_results",
                           f"Removed {inp.shed_count} of this turn's newest tool results",
                           inp.shed_tokens, [], undoable=False))
        size -= int(inp.shed_tokens)
    dropped: List[FileItem] = []
    if settings.allow_drop_selected_files:
        for f in _drop_order(user_files):
            if size <= fit:
                break
            dropped.append(f)
            size -= f.tokens
    if dropped:
        steps.append(_step("drop_selected_files",
                           f"Removed {len(dropped)} selected files",
                           sum(f.tokens for f in dropped), [_file_dict(f) for f in dropped]))
    if size <= fit:
        return finish("applied", size, {
            "destination": "resume", "optionIds": [s["kind"] for s in steps],
            "because": why})

    # Making room here is not enough.  The in-place rungs are not applied:
    # the source keeps its files and turns, the continuation carries less.
    record["steps"] = steps = automatic
    carried: List[FileItem] = []
    carried_tokens = 0
    for f in _carry_order(user_files):
        if handoff_start(carried_tokens + f.tokens) > fit:
            continue
        carried.append(f)
        carried_tokens += f.tokens
    start = handoff_start(carried_tokens)
    record["destinations"] = {"handoff": {
        "projectedTokens": int(start), "fits": start <= fit,
        "hasDraft": bool(inp.has_draft), "files": [f.path for f in carried],
        "leftBehind": [f.path for f in inp.files if f not in carried]}}
    if settings.allow_handoff and start <= fit:
        steps.append(_step("handoff", f"Handed off with {len(carried)} of "
                                      f"{len(inp.files)} files", 0,
                           [_file_dict(f) for f in carried], undoable=False))
        return finish("handoff", start, {
            "destination": "handoff", "optionIds": [],
            "because": f"{why}; nothing left to remove here made the prompt fit"})
    return finish("stopped", size, {
        "destination": None, "optionIds": [],
        "because": (f"{why}; the prompt is {_pct(size, limit)}% after every step allowed, "
                    + ("and handing off is not allowed" if not settings.allow_handoff else
                       f"and a continuation with no files would start at {_pct(start, limit)}%"))})


# ── deriving inputs ───────────────────────────────────────────────────────

def fold_dry_run(history: List[Any], chars_per_token: Optional[float] = None,
                 already_folded_chars: int = 0, settings: Any = None) -> Tuple[int, int]:
    """``(spans, tokens)`` a fold of every eligible span of ``history`` would
    save, beyond ``already_folded_chars`` (what the sent prompt's folds had
    removed).  Changes nothing.  The fold's grace period still applies: a
    span followed by fewer than ``grace_turns`` human messages is not
    eligible."""
    from app.utils import tool_history_rewrite as thr
    base = settings if settings is not None else thr.resolve_fold_settings()
    if not base.enabled:
        return 0, 0
    spans = thr.plan_folds(history, dataclasses.replace(base, pressure_ratio=0.0), None)
    chars = sum(thr.fold_saving_chars(s) for s in spans.values()) - max(0, already_folded_chars)
    if chars <= 0:
        return len(spans), 0
    pressure = (thr.FoldPressure(tokens=0, limit=0, chars_per_token=chars_per_token)
                if chars_per_token else None)
    return len(spans), thr._saved_tokens(chars, pressure)


def used_tool_names(assistant_texts: Iterable[str],
                    live_calls: Iterable[str] = ()) -> Set[str]:
    """Names (without ``mcp_`` prefixes) of every tool called: the blocks in
    the saved assistant messages plus the calls of the turn in progress.
    Saved text is read as stored, so muting and folding do not hide a call."""
    from app.utils import tool_history_rewrite as thr
    names = {thr._norm_tool(n) for n in live_calls if n}
    for text in assistant_texts:
        if isinstance(text, str) and text:
            names |= {thr._norm_tool(b.tool) for b in thr.find_tool_blocks(text) if b.tool}
    return names


def tool_result_chars(conversation: Sequence[Any], start: int = 0) -> int:
    """Characters of tool results in ``conversation[start:]`` (the executor's
    live message list), in any of the three provider formats."""
    from app.utils.auto_handoff import _text_size
    total = 0
    for msg in conversation[start:]:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if msg.get("role") == "tool":
            total += _text_size(content)
        elif isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_result":
                    total += _text_size(block.get("content"))
                elif isinstance(block.get("toolResult"), dict):
                    total += _text_size(block["toolResult"].get("content"))
    return total
