"""Budget for the files the system put in a conversation's context, and what
a spawned child inherits (design/context-scopes.md, steps 1 and 2).

Owners of a file on the chat record's ``additionalFiles``:

  user       no tag.  Never demoted.
  model      ``_modelAddedFiles``  (context_add_file)
  auto       ``_autoAddedFiles``   (the conversation wrote it)
  inherited  ``_inheritedFiles``   (copied from the parent at spawn)

The last three are *system-owned*.  Together they may fill
``contextManagement.system_context_ratio`` (default 0.5) of the model's
input window.  The check runs when a prompt is assembled
(``apply_for_turn``, called by ``build_messages_for_streaming``):

  1. Over the ratio: the stalest system-owned files are demoted to
     *handles* until the set is under the ratio less ``HYSTERESIS``.  Files
     touched in this or the previous turn are skipped.
  2. The whole prompt is still estimated over the window: every
     system-owned file is demoted, and the user's files that make up the
     remainder are named in the notice.  They are never demoted.

A handle is an entry in ``_contextHandles``: the path leaves
``additionalFiles`` and the model is shown one line for it.  Nothing is
summarised; ``file_read`` reads it and ``context_add_file`` puts it back.

Staleness is ``_fileTouches[path]``, the last turn of this conversation in
which the file was written, read by a tool, named in the user's message or
the reply, or added.  An inherited file starts untouched; ``_inheritedRank``
(its place in the parent's order, 0 = most recently touched there, copied
once at spawn) orders untouched files only.

Every entry point swallows its own errors: a failure here leaves the turn's
files as they were.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from app.utils.logging_utils import logger

INHERITED_OWNER_FIELD = "_inheritedFiles"
HANDLES_FIELD = "_contextHandles"
TOUCH_FIELD = "_fileTouches"
RANK_FIELD = "_inheritedRank"
MODEL_OWNER_FIELD = "_modelAddedFiles"
AUTO_OWNER_FIELD = "_autoAddedFiles"
TRACKED_FIELD = "_autoTrackedFiles"
SERVER_OWNED_FIELDS = (INHERITED_OWNER_FIELD, HANDLES_FIELD, TOUCH_FIELD, RANK_FIELD)

DEFAULT_RATIO = 0.5
# Once over the ratio, demote to this far under it, so one file is not
# demoted per turn (each demotion changes the prompt prefix).
HYSTERESIS = 0.15
MAX_HANDLE_LINES = 50
MAX_BRIEF_FILES = 50


def _strs(value: Any) -> List[str]:
    return [p for p in value if isinstance(p, str) and p] if isinstance(value, list) else []


def _dict(value: Any) -> Dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


def system_owner(chat: Dict[str, Any], path: str) -> Optional[str]:
    """'model', 'auto', 'inherited', or None for a user file."""
    if path in _strs(chat.get(MODEL_OWNER_FIELD)):
        return "model"
    if path in _strs(chat.get(AUTO_OWNER_FIELD)):
        return "auto"
    if path in _strs(chat.get(INHERITED_OWNER_FIELD)):
        return "inherited"
    return None


# ── touches ───────────────────────────────────────────────────────────────

def touch(chat: Dict[str, Any], paths: Iterable[str], turn: int) -> bool:
    """Record that ``paths`` were used in ``turn``.  True when anything changed."""
    touches = _dict(chat.get(TOUCH_FIELD))
    changed = False
    for p in paths:
        if isinstance(p, str) and p and int(touches.get(p) or 0) < turn:
            touches[p] = int(turn)
            changed = True
    if changed:
        chat[TOUCH_FIELD] = touches
    return changed


def named_in(paths: Iterable[str], text: str) -> List[str]:
    """The paths whose full path or file name appears in ``text``."""
    if not text:
        return []
    out = []
    for p in paths:
        base = os.path.basename(p)
        if p in text or (len(base) > 3 and base in text):
            out.append(p)
    return out


def touch_from_turn(chat: Dict[str, Any], pickups: Iterable[Dict[str, Any]],
                    assistant_text: str, turn: int) -> bool:
    """Touches from a finished turn: files a tool read, and files the reply
    names (which covers the paths of its diffs).  Only files in context: the
    record's and the user's selection, which conversation_selection keeps
    apart from them (a selected file would otherwise never be touched)."""
    from app.utils.conversation_selection import get_selection
    in_context = _strs(_strs(chat.get("additionalFiles")) + (get_selection(chat) or []))
    if not in_context:
        return False
    read = {p.get("locator") for p in pickups
            if isinstance(p, dict) and p.get("kind") in ("file", "pdf")}
    used = [p for p in in_context if p in read] + named_in(in_context, assistant_text or "")
    return touch(chat, used, turn)


# ── what a spawned child inherits ─────────────────────────────────────────

def clean_brief(files: Any) -> List[str]:
    """The ``files`` of a chat_spawn item.  Raises ValueError when malformed."""
    if files is None:
        return []
    if not isinstance(files, list) or not all(isinstance(f, str) and f.strip() for f in files):
        raise ValueError("files must be a list of paths.")
    if len(files) > MAX_BRIEF_FILES:
        raise ValueError(f"files has {len(files)} paths; the limit is {MAX_BRIEF_FILES}.")
    out: List[str] = []
    for f in files:
        f = f.strip()
        if f.startswith("./"):
            f = f[2:]
        if f not in out:
            out.append(f)
    return out


def inherit_for_child(parent: Dict[str, Any], selection: Iterable[str],
                      brief: Iterable[str], turn: int) -> Dict[str, Any]:
    """The context fields of a child spawned from ``parent``.

    ``selection`` is the file selection of the spawning turn; ``brief`` the
    files named for this child.  Included, owner ``inherited``: the brief,
    then the parent's user files (its untagged record files and the
    selection) in the parent's order.  As handles: the parent's
    system-owned files, its own handles, and the large files it wrote.
    The child owns nothing as ``model`` or ``auto`` yet.
    """
    record = _strs(parent.get("additionalFiles"))
    excluded = set(_strs(parent.get("_modelRemovedFiles")))
    user: List[str] = [p for p in record if system_owner(parent, p) is None]
    for p in selection or []:
        if isinstance(p, str) and p and p not in excluded and p not in record and p not in user:
            user.append(p)

    touches = _dict(parent.get(TOUCH_FIELD))
    by_recency = sorted(range(len(user)), key=lambda i: (-int(touches.get(user[i]) or 0), i))
    rank = {user[i]: n for n, i in enumerate(by_recency)}

    brief = [p for p in brief or []]
    included = brief + [p for p in user if p not in brief]

    handles: Dict[str, Any] = {}

    def add_handle(path: str, tokens: Any = None) -> None:
        if path in included or path in handles:
            return
        entry: Dict[str, Any] = {"reason": "inherited", "from": parent.get("id")}
        if isinstance(tokens, int) and tokens > 0:
            entry["tokens"] = tokens
        handles[path] = entry

    for p in record:
        if system_owner(parent, p) is not None:
            add_handle(p)
    for p, entry in _dict(parent.get(HANDLES_FIELD)).items():
        add_handle(p, (entry or {}).get("tokens") if isinstance(entry, dict) else None)
    for p, entry in _dict(parent.get(TRACKED_FIELD)).items():
        add_handle(p, (entry or {}).get("tokens") if isinstance(entry, dict) else None)

    return {
        "additionalFiles": included,
        INHERITED_OWNER_FIELD: list(included),
        RANK_FIELD: {p: rank[p] for p in included if p in rank and p not in brief},
        TOUCH_FIELD: {p: int(turn) for p in brief},
        HANDLES_FIELD: handles,
    }


def apply_inheritance(child: Dict[str, Any], inherited: Dict[str, Any]) -> None:
    """Write ``inherit_for_child``'s result onto a child record, dropping
    the owner fields a copy of the parent carried."""
    for key in (MODEL_OWNER_FIELD, AUTO_OWNER_FIELD, TRACKED_FIELD, *SERVER_OWNED_FIELDS):
        child.pop(key, None)
    for key, value in inherited.items():
        if value or key == "additionalFiles":
            child[key] = value


# ── the plan ──────────────────────────────────────────────────────────────

@dataclass
class Plan:
    demote: List[str] = field(default_factory=list)
    everything: bool = False                 # pass 2 ran
    estimated: int = 0                       # prompt estimate after demotion
    limit: int = 0
    user_remainder: List[Tuple[str, int]] = field(default_factory=list)
    # The two halves of ``estimated`` once every system file is set aside:
    # the prompt without context files, and the user's files.  The notice
    # names whichever is the spender.
    other_tokens: int = 0
    user_total: int = 0


def demotion_order(paths: List[str], touches: Dict[str, Any], rank: Dict[str, Any],
                   tokens: Dict[str, int]) -> List[str]:
    """Stalest first.  Never touched here: stalest in the parent first (no
    rank last), then largest.  Then by last touch, oldest first; ties largest."""
    def key(p: str):
        last = int(touches.get(p) or 0)
        if not last:
            r = rank.get(p)
            return (0, 0 if isinstance(r, int) else 1, -(r if isinstance(r, int) else 0), -tokens.get(p, 0))
        return (1, last, 0, -tokens.get(p, 0))
    return sorted(paths, key=key)


def plan(system_files: List[str], tokens: Dict[str, int], touches: Dict[str, Any],
         rank: Dict[str, Any], *, turn: int, limit: int, ratio: float,
         other_tokens: int, user_files: List[Tuple[str, int]]) -> Plan:
    """Pure.  ``other_tokens`` is everything in the prompt that is not a
    context file; ``user_files`` are ``(path, tokens)`` never demoted."""
    out = Plan(limit=limit)
    if limit <= 0 or ratio <= 0:
        return out
    order = demotion_order(system_files, touches, rank, tokens)
    held = sum(tokens.get(p, 0) for p in system_files)
    budget = ratio * limit
    if held > budget:
        target = budget * (1 - HYSTERESIS)
        for p in order:
            if held <= target:
                break
            last = int(touches.get(p) or 0)
            if last and last >= turn - 1:
                continue                      # used this turn or the last
            out.demote.append(p)
            held -= tokens.get(p, 0)
    user_total = sum(t for _p, t in user_files)
    out.other_tokens, out.user_total = int(other_tokens), int(user_total)
    out.estimated = other_tokens + user_total + held
    if out.estimated > limit:
        out.everything = True
        out.demote = list(order)
        out.estimated = other_tokens + user_total
        if out.estimated > limit:
            out.user_remainder = sorted(user_files, key=lambda f: -f[1])
    return out


# ── settings and sizes ────────────────────────────────────────────────────

def resolve_ratio(project_root: Optional[str]) -> float:
    try:
        from app.storage.projects import ProjectStorage
        from app.utils.paths import get_ziya_home
        if project_root:
            project = ProjectStorage(get_ziya_home()).get_by_path(project_root)
            cm = getattr(getattr(project, "settings", None), "contextManagement", None)
            value = getattr(cm, "system_context_ratio", None)
            if isinstance(value, (int, float)):
                return max(0.0, min(1.0, float(value)))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"context_budget: ratio lookup failed: {e}")
    return DEFAULT_RATIO


def resolve_limit(model_override: Optional[str] = None) -> int:
    """The input ceiling the context bar uses: the Max Input Tokens setting,
    else the model's ``token_limit``.  0 when unknown."""
    try:
        from app.agents.models import ModelManager
        from app.agents.prompts_manager import get_model_info_from_config
        info = get_model_info_from_config()
        if model_override:
            from app.utils.model_override import apply_model_info_override
            info = apply_model_info_override(info, model_override)
        cfg = ModelManager.get_model_config(info.get("endpoint"), info.get("model_name")) or {}
        return int(ModelManager.get_model_settings().get("max_input_tokens")
                   or cfg.get("token_limit") or 0)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"context_budget: limit lookup failed: {e}")
        return 0


def _file_tokens(path: str, project_root: Optional[str]) -> int:
    from app.utils.chat_context_files import _context_file_tokens
    return _context_file_tokens(path, project_root)


def _text_chars(question: str, chat_history: Any) -> int:
    chars = len(question or "")
    for m in chat_history or []:
        content = m.get("content") if isinstance(m, dict) else (
            m[1] if isinstance(m, (list, tuple)) and len(m) > 1 else None)
        if isinstance(content, str):
            chars += len(content)
        elif isinstance(content, list):
            chars += sum(len(b.get("text") or "") for b in content if isinstance(b, dict))
    return chars


def _other_tokens(question: str, chat_history: Any) -> int:
    from app.utils.context_debug import estimate_payload_tokens
    return int(estimate_payload_tokens(_text_chars(question, chat_history)))


# ── the notice ────────────────────────────────────────────────────────────

def _handle_line(path: str, entry: Dict[str, Any]) -> str:
    size = f"~{int(entry.get('tokens') or 0):,} tokens" if entry.get("tokens") else "size unknown"
    if entry.get("reason") == "inherited":
        why = "from the conversation that started this one"
    else:
        last = entry.get("last_touch")
        why = f"set aside at turn {entry.get('turn')}" + (f", last used turn {last}" if last else ", not used here")
    return f"- {path} ({size}; {why})"


def format_notice(handles: Dict[str, Any], demoted_now: List[str], result: Optional[Plan],
                  ratio: float) -> str:
    """The per-turn text for the model.  "" when there is nothing to say."""
    parts: List[str] = []
    if handles:
        ordered = sorted(handles.items(), key=lambda kv: (
            0 if kv[0] in demoted_now else 1, -int((kv[1] or {}).get("turn") or 0)))
        lines = [_handle_line(p, e or {}) for p, e in ordered[:MAX_HANDLE_LINES]]
        if len(ordered) > MAX_HANDLE_LINES:
            lines.append(f"... and {len(ordered) - MAX_HANDLE_LINES} more "
                         "(context_list_files lists all)")
        head = ("Files within reach of this conversation but NOT in context (their content "
                "is not shown). Read the part you need with file_read; context_add_file "
                "puts a file back in context.")
        if demoted_now:
            head += (f" Set aside this turn to keep system-added files within "
                     f"{int(ratio * 100)}% of the context window"
                     + (" (the whole prompt was over the window)" if result and result.everything else "")
                     + ": " + ", ".join(demoted_now) + ".")
        parts.append(head + "\n" + "\n".join(lines))
    if result and result.user_remainder:
        parts.append(over_limit_notice(result))
    return "\n\n".join(parts)


def over_limit_notice(result: Plan) -> str:
    """The prompt is estimated over the window with every system file set
    aside.  Name the spender that is actually responsible.

    Before 2026-11-30 this always listed the user's files as "what remains",
    whatever their share: a conversation that was 85% history and 5% files
    had its model telling the user to unselect eleven scripts, and removing
    every one of them would not have made the prompt fit.  Files are named
    only when removing them could fit the prompt; otherwise the history is,
    and the way out is muting earlier turns or a handoff, which the model
    is told to put to the user.
    """
    est, limit = result.estimated, result.limit
    files_share = int(round(100 * result.user_total / est)) if est else 0
    history_share = max(0, 100 - files_share)
    head = (f"This prompt is estimated at ~{est:,} tokens against a limit of {limit:,} "
            f"after every system-added file was set aside: conversation history and "
            f"prompt {history_share}%, files the user selected {files_share}%. ")
    if result.other_tokens > limit:
        # Dropping every file would still be over: files are not the problem.
        return head + (
            "Removing files cannot make it fit; do not remove or ask the user to unselect "
            "them. Tell the user plainly that this conversation has outgrown the model's "
            "context window because of its history, and suggest the two things that help: "
            "muting earlier turns that are no longer needed (the mute button on a message), "
            "or handing off to a new conversation (\u201cHand off\u2026\u201d in the "
            "conversation's menu), which carries a handoff document and keeps this transcript "
            "readable. If a handoff draft exists, keep it current with handoff_write.")
    listed = ", ".join(f"{p} (~{t:,})" for p, t in result.user_remainder[:12])
    return head + (
        f"What can be removed to fit is files the user selected, largest first: {listed}. "
        "They are never removed automatically. Tell the user which ones, or drop one with "
        "context_remove_file.")


# ── the entry point ───────────────────────────────────────────────────────

def apply_for_turn(conversation_id: Optional[str], files: Optional[List[str]],
                   question: str = "", chat_history: Any = None, *,
                   model_override: Optional[str] = None,
                   project_root: Optional[str] = None,
                   limit: Optional[int] = None, ratio: Optional[float] = None,
                   token_of: Optional[Callable[[str], int]] = None,
                   other_tokens: Optional[int] = None) -> Tuple[List[str], str]:
    """``(files, notice)`` for a turn whose merged file list is ``files``.

    Demotions are written to the chat record.  Never raises; on any failure
    the list is returned unchanged with no notice.
    """
    files = [f for f in (files or [])]
    if not conversation_id:
        return files, ""
    try:
        from app.utils.conversation_references import _open_chat, turn_index
        if not project_root:
            from app.context import get_project_root_or_none
            project_root = get_project_root_or_none() or os.environ.get("ZIYA_USER_CODEBASE_DIR")
        # Files the sending window's overlay leaves out of this turn, the
        # record's included (app/utils/conversation_selection.py).
        from app.utils.conversation_selection import turn_overlay_removed
        _overlay_out = set(turn_overlay_removed(conversation_id))
        if _overlay_out:
            files = [f for f in files if f not in _overlay_out]
        opened = _open_chat(conversation_id, project_root)
        if opened is None:
            return files, ""
        storage, chat_file, chat = opened
        from app.utils.chat_message_ops import record_fields, save_changed_fields
        before = record_fields(chat)
        turn = turn_index(chat_history)
        record = _strs(chat.get("additionalFiles"))
        handles = _dict(chat.get(HANDLES_FIELD))
        touches = _dict(chat.get(TOUCH_FIELD))
        rank = _dict(chat.get(RANK_FIELD))
        changed = False

        # A handle that is back on the record.  With an owner, the model
        # added it or the conversation wrote it: it is a file again.  With
        # none, a stale copy of the record was pushed over the demotion;
        # taking it as a user file would make it permanent.
        for p in [p for p in handles if p in record]:
            if system_owner(chat, p) is not None:
                handles.pop(p)
            else:
                record = [r for r in record if r != p]
                chat["additionalFiles"] = record
                files = [f for f in files if f != p]
            changed = True

        system = [p for p in record if system_owner(chat, p) is not None]
        # First sight of a file the model added or the conversation wrote.
        inherited = set(_strs(chat.get(INHERITED_OWNER_FIELD)))
        fresh = [p for p in system if p not in touches and p not in inherited]
        named = named_in(system, question or "")
        if fresh or named:
            chat[TOUCH_FIELD] = touches
            changed = touch(chat, fresh + named, turn) or changed
            touches = _dict(chat.get(TOUCH_FIELD))

        ratio = resolve_ratio(project_root) if ratio is None else ratio
        limit = resolve_limit(model_override) if limit is None else limit
        size = token_of or (lambda p: _file_tokens(p, project_root))
        result: Optional[Plan] = None
        demoted: List[str] = []
        if system and limit > 0 and ratio > 0:
            tokens = {p: int(size(p) or 0) for p in system}
            user = [(p, int(size(p) or 0)) for p in files if p not in system]
            result = plan(system, tokens, touches, rank, turn=turn, limit=limit, ratio=ratio,
                          other_tokens=(_other_tokens(question, chat_history)
                                        if other_tokens is None else other_tokens),
                          user_files=user)
            demoted = result.demote
            for p in demoted:
                handles[p] = {"reason": "budget", "owner": system_owner(chat, p), "turn": turn,
                              "tokens": tokens.get(p, 0), "last_touch": int(touches.get(p) or 0)}
        if demoted:
            gone = set(demoted)
            # The record's owner decides, also for a file the sending window
            # has checked: the window's selection is one list for every
            # conversation it submits, and a child's inherited set is that
            # list.  Recorded as removed so the selection does not put the
            # file back next turn; unchecking and re-checking it does.
            from app.utils.chat_context_files import EXCLUDED_FIELD
            from app.utils.chat_spawn import turn_files
            selected = set(turn_files(conversation_id))
            excluded = _strs(chat.get(EXCLUDED_FIELD))
            for p in demoted:
                if p in selected and p not in excluded:
                    excluded.append(p)
            if excluded:
                chat[EXCLUDED_FIELD] = excluded
            chat["additionalFiles"] = [p for p in record if p not in gone]
            for owner_field in (MODEL_OWNER_FIELD, AUTO_OWNER_FIELD, INHERITED_OWNER_FIELD):
                if isinstance(chat.get(owner_field), list):
                    chat[owner_field] = [p for p in chat[owner_field] if p not in gone]
            files = [f for f in files if f not in gone]
            changed = True
            logger.info(f"📎 CONTEXT_BUDGET: {conversation_id[:8]} turn {turn}: set aside "
                        f"{len(demoted)} system-added file(s)"
                        f"{' (prompt over the window)' if result and result.everything else ''}: {demoted}")
        if changed:
            chat[HANDLES_FIELD] = handles
            now = int(time.time() * 1000)
            chat["lastActiveAt"] = now
            chat["_version"] = now
            # Only the fields changed above, onto the record as it is now:
            # the sizes were counted since the read, and a report posted
            # meanwhile must not be written over.
            save_changed_fields(storage, chat_file, chat, before)
        # A handle the window has selected is in context this turn.
        sent = set(files)
        notice = format_notice({p: e for p, e in handles.items() if p not in sent},
                               demoted, result, ratio)
        # What the rest of this conversation's tree has written, as handles.
        from app.utils import peer_files
        peers = peer_files.format_notice(peer_files.peers_for(
            storage, chat, project_root, exclude=sent | set(handles)))
        return files, "\n\n".join(p for p in (notice, peers) if p)
    except Exception as e:  # noqa: BLE001 -- the turn goes ahead with its files
        logger.warning(f"context_budget: apply_for_turn failed (non-fatal): {e}")
        return files, ""


def _rewrite_record(conversation_id: str, project_root: Optional[str], edit) -> List[str]:
    """Open the chat record under its lock, apply ``edit(chat) -> paths``,
    write it back.  ``[]`` when the record cannot be found; never raises."""
    try:
        from app.utils.chat_message_ops import chat_record_lock
        from app.utils.conversation_references import _open_chat
        opened = _open_chat(conversation_id, project_root)
        if opened is None:
            return []
        storage, chat_file, _chat = opened
        with chat_record_lock(storage):
            chat = storage._read_json(chat_file)
            if not isinstance(chat, dict):
                return []
            done = edit(chat)
            if done:
                now = int(time.time() * 1000)
                chat["_version"] = max(now, int(chat.get("_version") or 0) + 1)
                storage._write_json(chat_file, chat)
            return done
    except Exception as e:  # noqa: BLE001
        logger.warning(f"context_budget: record edit failed (non-fatal): {e}")
        return []


def set_aside(conversation_id: str, paths: Iterable[str], project_root: Optional[str], *,
              reason: str = "overflow", turn: Optional[int] = None) -> List[str]:
    """Move system-owned files of the record to handles, as the budget does
    when a prompt is over the ratio, but on request (the unattended overflow
    ladder, design/context-overflow-recovery.md).  A path the record does
    not hold, or that the user owns, is left alone.  Returns the paths moved."""
    wanted = [p for p in paths if isinstance(p, str) and p]

    def edit(chat: Dict[str, Any]) -> List[str]:
        record = _strs(chat.get("additionalFiles"))
        handles = _dict(chat.get(HANDLES_FIELD))
        touches = _dict(chat.get(TOUCH_FIELD))
        moved = [p for p in wanted if p in record and system_owner(chat, p) is not None]
        if not moved:
            return []
        for p in moved:
            handles[p] = {"reason": reason, "owner": system_owner(chat, p), "turn": turn,
                          "tokens": _file_tokens(p, project_root), "last_touch": int(touches.get(p) or 0)}
        gone = set(moved)
        chat["additionalFiles"] = [p for p in record if p not in gone]
        for owner_field in (MODEL_OWNER_FIELD, AUTO_OWNER_FIELD, INHERITED_OWNER_FIELD):
            if isinstance(chat.get(owner_field), list):
                chat[owner_field] = [p for p in chat[owner_field] if p not in gone]
        chat[HANDLES_FIELD] = handles
        return moved
    return _rewrite_record(conversation_id, project_root, edit)


def exclude(conversation_id: str, paths: Iterable[str], project_root: Optional[str]) -> List[str]:
    """Take files the user selected out of the conversation's next prompts
    (``_modelRemovedFiles``, the same field context_remove_file writes) and
    off the record.  Returns the paths newly excluded."""
    from app.utils.chat_context_files import EXCLUDED_FIELD
    wanted = [p for p in paths if isinstance(p, str) and p]

    def edit(chat: Dict[str, Any]) -> List[str]:
        excluded = _strs(chat.get(EXCLUDED_FIELD))
        added = [p for p in wanted if p not in excluded]
        if not added:
            return []
        chat[EXCLUDED_FIELD] = excluded + added
        gone = set(added)
        if isinstance(chat.get("additionalFiles"), list):
            chat["additionalFiles"] = [p for p in chat["additionalFiles"] if p not in gone]
        return added
    return _rewrite_record(conversation_id, project_root, edit)


def describe_handles(chat: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Handles for context_list_files: ``[{path, tokens, reason}]``."""
    return [{"path": p, "tokens": (e or {}).get("tokens"), "reason": (e or {}).get("reason")}
            for p, e in _dict(chat.get(HANDLES_FIELD)).items()]


def forget(chat: Dict[str, Any], path: str) -> bool:
    """Drop every trace of ``path`` this module keeps.  True when it was a handle."""
    was_handle = False
    for key in (HANDLES_FIELD, TOUCH_FIELD, RANK_FIELD):
        store = chat.get(key)
        if isinstance(store, dict) and path in store:
            was_handle = was_handle or key == HANDLES_FIELD
            chat[key] = {k: v for k, v in store.items() if k != path}
    if isinstance(chat.get(INHERITED_OWNER_FIELD), list):
        chat[INHERITED_OWNER_FIELD] = [p for p in chat[INHERITED_OWNER_FIELD] if p != path]
    return was_handle
