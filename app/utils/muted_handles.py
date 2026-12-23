"""
Handles for muted messages in replayed history.

A muted message is not sent to the model (every send path filters on
``muted``), but it stays on the chat record, and ``chat_read`` and
``recall_tributary`` both read the record.  Without a pointer the model
cannot know a muted stretch exists, so those tools are of no use for it.

This module puts one short note in the replayed history where each run of
muted messages was: the record indices to pass to ``chat_read``, how the run
opens, and the ``tb-…`` handles of the tool hunts inside it
(``tributary_recall.iter_tributaries``), so the model can read the run or
its folded extracts on demand.

The note is appended to the END of the replayed message before the run (or,
for a run at the very start, to the end of the first replayed message after
it).  It never becomes a message of its own, so turn counting and the
alternation of roles are unchanged, and it never prefixes a human message,
so turn previews (overflow_collect, contextRecovery.ts) still start with
what the person typed.  Its bytes depend only on the record (indices,
counts, handles), so a note, once present, does not change from turn to
turn and does not break the prompt-cache prefix again.

Alignment: the request history carries no message ids, so record messages
are matched to history entries in order, by timestamp or by an opening
probe contained in the entry.  A muted record message found in the history
is treated as sent (the browser unmuted it before the record caught up).
When nothing matches, the history is not this record and no note is placed.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

_CONVERSATIONAL = frozenset({"human", "user", "assistant", "ai", "peer"})
_HUMAN = frozenset({"human", "user", "peer"})
PROBE_CHARS = 80
#: A muted message is matched by content only on a probe at least this long;
#: a short muted "continue" must not claim the unmuted one after it.
MUTED_PROBE_MIN = 40
LOOKAHEAD = 4
MAX_HANDLES = 8
PREVIEW_CHARS = 80
NOTE_PREFIX = "[Ziya: muted"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def _probe(text: str) -> str:
    """The opening of a record message, past leading markup."""
    t = re.sub(r"^(\s*<[^>]*>\s*)+", "", text or "")
    return t.strip()[:PROBE_CHARS]


def _ts(m: Dict[str, Any]) -> Optional[int]:
    for k in ("_timestamp", "timestamp"):
        v = m.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    return None


def _matches(r: Dict[str, Any], h: Any, muted: bool) -> bool:
    if not isinstance(h, dict):
        return False
    rt, ht = _ts(r), h.get("_timestamp")
    if rt is not None and isinstance(ht, (int, float)) and int(ht) == rt:
        return True
    probe = _probe(_text(r.get("content")))
    if len(probe) < (MUTED_PROBE_MIN if muted else 1):
        return False
    return probe in _text(h.get("content"))


def _align(record_msgs: Sequence[Dict[str, Any]], history: Sequence[Any]) -> Dict[int, int]:
    """record index -> history index, for the record messages found."""
    out: Dict[int, int] = {}
    j = 0
    for ri, r in enumerate(record_msgs):
        if j >= len(history):
            break
        muted = bool(r.get("muted"))
        for k in range(j, min(len(history), j + LOOKAHEAD)):
            if _matches(r, history[k], muted):
                out[ri] = k
                j = k + 1
                break
    return out


def _eligible(m: Any) -> bool:
    return (isinstance(m, dict) and (m.get("role") or m.get("type")) in _CONVERSATIONAL
            and bool(_text(m.get("content")).strip() or m.get("images")))


def muted_runs(record_msgs: Sequence[Dict[str, Any]], sent: Dict[int, int]) -> List[List[int]]:
    """Runs of muted, unsent record messages.  Ineligible messages (muted
    local notices, empty entries) neither join nor break a run."""
    runs: List[List[int]] = []
    cur: List[int] = []
    for i, m in enumerate(record_msgs):
        if not _eligible(m):
            continue
        if m.get("muted") and i not in sent:
            cur.append(i)
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    return runs


def _clean(s: str) -> str:
    s = " ".join(_probe(s).split()) if s else ""
    return s[:PREVIEW_CHARS].replace("`", "'").replace("\u27e8", "<").replace("\u27e9", ">")


def note_for_run(conversation_id: str, record_msgs: Sequence[Dict[str, Any]], run: Sequence[int],
                 handles: Sequence[Tuple[str, int]]) -> str:
    """The note for one run.  ``handles`` are ``(tb-…, n_calls)`` in record order."""
    a, b = run[0], run[-1]
    n_h = sum(1 for i in run if (record_msgs[i].get("role") or "") in _HUMAN)
    chars = sum(len(_text(record_msgs[i].get("content"))) for i in run)
    where = f"message {a}" if a == b else f"messages {a}-{b}"
    first = next((i for i in run if (record_msgs[i].get("role") or "") in _HUMAN), run[0])
    opening = _clean(_text(record_msgs[first].get("content")))
    parts = [f"{NOTE_PREFIX}: {where} of this conversation's record "
             f"({n_h} from the user, {len(run) - n_h} replies; ~{chars / 4:,.0f} tokens) "
             f"were muted by the user and are not sent."]
    if opening:
        parts.append(f' It opens "{opening}".')
    parts.append(f' Read them if needed: chat_read(chat_id="{conversation_id}", '
                 f"message_start={a}, message_end={b}).")
    if handles:
        shown = ", ".join(f"{h} ({n} calls)" for h, n in handles[:MAX_HANDLES])
        more = f", and {len(handles) - MAX_HANDLES} more" if len(handles) > MAX_HANDLES else ""
        parts.append(f" Tool hunts in them, each readable with recall_tributary(handle=...): "
                     f"{shown}{more}.")
    parts.append("]")
    return "".join(parts)


def plan_notes(conversation_id: str, record_msgs: Sequence[Dict[str, Any]],
               history: Sequence[Any]) -> Dict[int, List[str]]:
    """history index -> notes to append there."""
    if not conversation_id or not any(isinstance(m, dict) and m.get("muted") for m in record_msgs):
        return {}
    sent = _align(record_msgs, history)
    if not sent:
        return {}
    runs = muted_runs(record_msgs, sent)
    if not runs:
        return {}
    from app.utils.tributary_recall import iter_tributaries
    by_msg: Dict[int, List[Tuple[str, int]]] = {}
    wanted = {i for r in runs for i in r}
    for t in iter_tributaries({"messages": list(record_msgs)}):
        if t.message_index in wanted:
            by_msg.setdefault(t.message_index, []).append((t.handle, len(t.blocks)))
    sent_idx = sorted(sent)
    out: Dict[int, List[str]] = {}
    for run in runs:
        before = [ri for ri in sent_idx if ri < run[0]]
        after = [ri for ri in sent_idx if ri > run[-1]]
        if before:
            at = sent[before[-1]]
        elif after:
            at = sent[after[0]]
        else:
            continue
        handles = [h for i in run for h in by_msg.get(i, [])]
        out.setdefault(at, []).append(note_for_run(conversation_id, record_msgs, run, handles))
    return out


def apply_notes(history: List[Any], notes: Dict[int, List[str]]) -> List[Any]:
    """A new list with each note appended to its entry; input not mutated."""
    if not notes:
        return history
    out = list(history)
    for i, texts in notes.items():
        if not 0 <= i < len(out) or not isinstance(out[i], dict):
            continue
        note = "\n\n".join(texts)
        msg = out[i]
        content = msg.get("content")
        if isinstance(content, list):
            content = list(content) + [{"type": "text", "text": note}]
        else:
            content = (content or "") + "\n\n" + note
        out[i] = {**msg, "content": content}
    return out


def load_record_messages(conversation_id: Optional[str]) -> List[Dict[str, Any]]:
    """The record's messages as dicts, or [] when there is no record."""
    if not conversation_id:
        return []
    try:
        from app.config.env_registry import ziya_env
        from app.context import get_project_root_or_none
        from app.storage.chats import ChatStorage
        from app.storage.projects import ProjectStorage
        from app.utils.paths import get_project_dir, get_ziya_home
        root = get_project_root_or_none() or ziya_env("ZIYA_USER_CODEBASE_DIR")
        if not root:
            return []
        project = ProjectStorage(get_ziya_home()).get_by_path(root)
        if not project:
            return []
        chat = ChatStorage(get_project_dir(project.id)).get(conversation_id)
        if not chat or not any(getattr(m, "muted", False) for m in chat.messages or []):
            return []
        return [m.model_dump() if hasattr(m, "model_dump") else dict(m) for m in chat.messages]
    except Exception as e:  # noqa: BLE001 -- never fail a turn on this
        logger.debug(f"muted handles: record not read: {e}")
        return []


def annotate(history: List[Any], conversation_id: Optional[str],
             record_msgs: Optional[Sequence[Dict[str, Any]]] = None) -> List[Any]:
    """``history`` with a note where each muted run of the record was."""
    msgs = list(record_msgs) if record_msgs is not None else load_record_messages(conversation_id)
    if not msgs:
        return history
    return apply_notes(history, plan_notes(conversation_id or "", msgs, history))


__all__ = ["NOTE_PREFIX", "annotate", "apply_notes", "load_record_messages",
           "muted_runs", "note_for_run", "plan_notes"]
