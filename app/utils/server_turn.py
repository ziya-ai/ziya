"""Server-started chat turns: a turn that begins, runs and is saved with no
browser involved (design/conversation-post.md, slice 2; the first piece of
"Turn authorship" in design/conversation-single-writer.md).

A browser-started turn gets its history, files and model from the request
body, and the browser saves the assistant message.  Here:

* the request body is built from the conversation's RECORD
  (``body_from_record``): non-muted history with scope notes and peer posts
  folded exactly as ``/api/chat`` folds them, the owning project's root, the
  record's model pin (conversation, then folder, then project);
* the turn runs through ``chat_turn_relay.start_turn`` like any other, marked
  ``server_authored`` so it is never cancelled for lack of a viewer and so a
  browser does not reattach and save a second copy of the answer;
* ``ServerTurnWriter`` wraps the frame stream, assembles the assistant
  message (``TurnAssembler``) and writes it to the record: a checkpoint at
  most every few seconds and after each tool result (``turnStatus:
  streaming``), then the final message with how the turn ended.

The assembler is deliberately small.  It reproduces the parts of the
browser's handling that decide what the message SAYS (text, tool blocks in
the four-backtick ``tool:NAME|HEADER|SYNTAX`` fence that MarkdownRenderer
and tool_history_rewrite both read, the two rewind forms).  It does not
reproduce display-only formatting (hierarchical search results, inline
rendered images, parallel-group containers, hallucination tail-stripping).

The turn runs in an empty ``contextvars`` context: it is started from inside
another conversation's tool call, and that turn's project root, conversation
id and task grants must not leak into this one.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import os
import re
import threading
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Tuple

from app.utils.logging_utils import logger

# Record saves of server-started turns run here, never on the default
# executor every asyncio.to_thread shares.  Each save waits for its
# project's one chat-record lock (a file lock other Ziya processes take
# too); queued on the default executor, seven turns of one project held 7
# of its 22 workers and the server stopped serving (stall report of
# 2026-12-06).  The lock admits one writer at a time, so more threads
# would only add waiters.
SAVE_POOL_WORKERS = 4
_save_executor = ThreadPoolExecutor(max_workers=SAVE_POOL_WORKERS,
                                    thread_name_prefix="ziya-turn-save")


def _on_save_pool(fn, /, *args):
    """``asyncio.to_thread`` on the save pool (the caller's context is copied)."""
    call = functools.partial(contextvars.copy_context().run, fn, *args)
    return asyncio.get_running_loop().run_in_executor(_save_executor, call)


SERVER_MESSAGE_ID_HEADER = "X-Ziya-Server-Message-Id"
# Names the id the saved message's thinking markers carry.  A browser that
# attaches keys its reasoning blocks by it, so they still resolve once the
# saved text replaces what it streamed (frontend chatApi.ts).
THINKING_TURN_ID_HEADER = "X-Ziya-Thinking-Turn-Id"
CHECKPOINT_SECONDS = 5.0
TOOL_BODY_MAX_CHARS = 10_000          # what the browser's formatter keeps

_HUMAN = ("human", "user")
_ASSISTANT = ("assistant", "ai")
_REWIND_COMMENT_RE = re.compile(r"<!-- REWIND_MARKER:[\s\S]*?-->\n*")
_BACKTICK_RUN_RE = re.compile(r"^(`{4,})", re.MULTILINE)


# The marker the browser writes where a reasoning block opened
# (frontend/src/utils/thinkingBlocks.ts: thinkingMarker), and the blank lines
# it puts around it.  The reasoning itself is never saved, by either side.
_MARKER_NEWLINES = 4


def unread_outcome(turn_status: str) -> str:
    """The sidebar mark for a turn that ended with ``turn_status``:
    ``complete`` (check), ``error`` (red), anything else ``interrupted``
    (warning).  Mirrors frontend/src/utils/unreadOutcome.ts."""
    if turn_status in ("complete", "error"):
        return turn_status
    return "interrupted"


def _pid_alive(pid: Any) -> bool:
    """Whether another live process has ``pid``.  This process's own pid in
    a record from an earlier boot is a reused pid, so not alive."""
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    try:
        import psutil
        return bool(psutil.pid_exists(pid))
    except ImportError:
        pass
    if os.name == "nt":
        return False               # os.kill would terminate it there
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _mark_record_interrupted(conversation_id: str, turn_id: Optional[str]) -> bool:
    from app.mcp.tools.chat_history_tools import _load_chat
    from app.storage.chats import ChatStorage
    from app.utils.chat_message_ops import chat_record_lock
    from app.utils.paths import get_project_dir, get_ziya_home
    loaded = _load_chat(get_ziya_home(), conversation_id)
    if loaded is None:
        return False
    storage = ChatStorage(get_project_dir(loaded[0]))
    with chat_record_lock(storage):
        path = storage._chat_file(conversation_id)
        raw = storage._read_json(path)
        if not raw:
            return False
        for m in reversed(raw.get("messages") or []):
            if (isinstance(m, dict) and m.get("role") == "assistant"
                    and m.get("turnStatus") == "streaming"
                    and isinstance(m.get("serverTurn"), dict)
                    and m["serverTurn"].get("turnId") in (turn_id, None)):
                m["turnStatus"] = "interrupted"
                break
        now = int(time.time() * 1000)
        raw["hasUnreadResponse"] = True
        raw["unreadOutcome"] = "interrupted"
        raw["_version"] = max(now, int(raw.get("_version") or 0) + 1)
        storage._write_json(path, raw)
    return True


def mark_interrupted_server_turns() -> List[str]:
    """Boot sweep: close the server-started turns a previous server process
    left running (a crash, a kill, the machine losing power).

    Such a turn's record ends with the writer's last ``streaming``
    checkpoint, or with the unanswered question, and nothing ever marks
    the conversation: no tab sent the turn, so none replays it.  Each one
    found is marked unread with outcome ``interrupted`` and its checkpoint
    becomes an ``interrupted`` message.  The turn's relay record is closed
    too, so the sweep acts once per turn.  Sync; run off the loop.  Returns
    the conversations marked.  Never raises.
    """
    marked: List[str] = []
    try:
        from app.agents import chat_turn_relay, chat_turn_store
        records = chat_turn_store.list_statuses()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"server turn: boot sweep could not list turns: {exc!r}")
        return marked
    for rec in records:
        if not rec.get("active") or not rec.get("server_authored"):
            continue
        if rec.get("boot_id") == chat_turn_relay._BOOT_ID or _pid_alive(rec.get("pid")):
            continue                   # running here, or in another live server
        cid, turn_id = rec.get("conversation_id"), rec.get("turn_id")
        if not cid or not turn_id:
            continue
        try:
            if _mark_record_interrupted(cid, turn_id):
                marked.append(cid)
            chat_turn_store.mark_interrupted(cid, turn_id)
        except Exception as exc:  # noqa: BLE001 -- one record must not stop the rest
            logger.warning(f"server turn: boot sweep failed for {str(cid)[:8]}: {exc!r}")
    if marked:
        logger.info(f"🛰️ SERVER_TURN: marked {len(marked)} turn(s) interrupted by a restart")
    return marked


def new_thinking_turn_id() -> str:
    """An id the marker pattern accepts ([a-z0-9]+)."""
    return "s" + uuid.uuid4().hex[:11]


def _thinking_marker(turn_id: str, index: int) -> str:
    return f"\n\n\u27e8THINKING:{turn_id}:{index}\u27e9\n\n"


def _without_markers(content: str) -> str:
    from app.utils.sanitizer_util import _THINKING_MARKER_RE
    return _THINKING_MARKER_RE.sub("", content)


class ServerTurnError(RuntimeError):
    """A server-started turn could not be started."""


# ── assembling the assistant message ──────────────────────────────────────

def _parse(frame: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(frame, str) or not frame.startswith("data: "):
        return None
    try:
        obj = json.loads(frame[6:])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def render_tool_block(start: Dict[str, Any], result: Dict[str, Any], content_so_far: str) -> str:
    """One tool call as the fence the transcript and the history rewrite read.

    The server twin of the default branch of renderToolPart
    (frontend/src/utils/renderToolPart.ts): same name normalisation, header
    fallback chain, shell header and ``$ command`` first line, lock mark.
    """
    name = str(result.get("tool_name") or start.get("tool_name") or "tool")
    if not name.startswith("mcp_"):
        name = f"mcp_{name}"
    name = re.sub(r"^mcp_mcp_", "mcp_", name)
    bare = name[len("mcp_"):]
    args = start.get("args") if isinstance(start.get("args"), dict) else {}

    header = start.get("display_header") or result.get("display_header") \
        or bare.replace("_", " ").title()
    body = result.get("result")
    if not isinstance(body, str):
        try:
            body = json.dumps(body, ensure_ascii=False, indent=2)
        except (TypeError, ValueError):
            body = str(body)
    retained = result.get("retained_result")
    if isinstance(retained, dict):
        from app.utils.retained_result_presentation import receipt_line
        notice = receipt_line(retained)
        body = notice + (body[len(notice):] if body.startswith(notice) else body)
    if bare == "run_shell_command" and args.get("command") and not retained:
        cmd = str(args["command"])
        header = f"Shell: {cmd[:47] + '...' if len(cmd) > 50 else cmd}"
        if not body.startswith("$ "):
            body = f"$ {cmd}\n{body}"
    header = re.sub(r"\s+", " ", str(header)).replace("`", "'").strip()
    if result.get("verified") is True:
        header = f"🔐 {header}"
    if len(body) > TOOL_BODY_MAX_CHARS:
        body = (body[:TOOL_BODY_MAX_CHARS]
                + f"\n… ({len(body) - TOOL_BODY_MAX_CHARS} more characters not saved)")
    syntax = str(result.get("syntax") or start.get("syntax") or "text").split("|")[0] or "text"
    # A body line that opens with four or more backticks would close a
    # four-backtick fence; use one longer than the longest such run.
    longest = max((len(m.group(1)) for m in _BACKTICK_RUN_RE.finditer(body)), default=3)
    fence = "`" * max(4, longest + 1)
    lead = "\n" if content_so_far.endswith("\n\n") else "\n\n"
    return f"{lead}{fence}tool:{name}|{header}|{syntax}\n{body}\n{fence}\n\n"


class TurnAssembler:
    """Feed it the turn's SSE frames; ``content`` is the assistant message."""

    def __init__(self, thinking_turn_id: Optional[str] = None) -> None:
        self.content = ""
        self.error: Optional[str] = None
        # The record of a provider refusal, when the error frame carried one.
        self.refusal: Optional[Dict[str, Any]] = None
        # Reason of a stream_end frame: the turn ended without a closing
        # answer (max_iterations, no_activity).
        self.end_reason: Optional[str] = None
        self._starts: Dict[str, Dict[str, Any]] = {}
        # With an id, a marker is written where each reasoning block opens;
        # without one, thinking frames are ignored.
        self._thinking_turn_id = thinking_turn_id
        self._thinking_open = False
        self._thinking_count = 0

    def _feed_thinking(self, ev: Dict[str, Any]) -> None:
        """The server twin of applyThinkingEvent plus the marker append in
        chatApi.ts: a block opens on the first content chunk after a close,
        and its index is the number of blocks opened before it."""
        if ev.get("done"):
            self._thinking_open = False
            return
        if not ev.get("content") or self._thinking_open:
            return
        self._thinking_open = True
        self.content += _thinking_marker(self._thinking_turn_id, self._thinking_count)
        self._thinking_count += 1

    def _append_text(self, text: Any) -> bool:
        if not isinstance(text, str) or not text:
            return False
        text = _REWIND_COMMENT_RE.sub("", text)
        self.content += text
        return bool(text)

    def feed(self, frame: Any) -> Optional[str]:
        """Apply one frame.  Returns 'text', 'tool' or 'rewind' when the
        content changed, else None."""
        ev = _parse(frame)
        if ev is None:
            return None
        kind = ev.get("type")
        if kind == "stream_end":
            if isinstance(ev.get("reason"), str) and ev["reason"]:
                self.end_reason = ev["reason"]
            return None
        if kind == "thinking":
            if self._thinking_turn_id:
                self._feed_thinking(ev)
            return None                # a marker alone is not worth a save
        if kind == "rewind" and ev.get("to_marker"):
            marker = f"<!-- REWIND_MARKER: {ev['to_marker']}"
            lines = self.content.split("\n")
            at = next((i for i, ln in enumerate(lines) if marker in ln), None)
            if at is None:
                return None            # as the browser: marker gone, frame dropped
            self.content = "\n".join(lines[:at])
            self._append_text(ev.get("content"))
            return "rewind"
        if kind == "continuation_rewind":
            # drop_tail removes the cut-off line from the end, wherever this
            # iteration's text starts (app/utils/continuation_rewind.py).  An
            # event without it is cut by line; the markers written here are
            # lines the executor's count does not include.
            from app.utils.continuation_rewind import apply_rewind
            from app.utils.sanitizer_util import _THINKING_MARKER_RE
            offset = _MARKER_NEWLINES * len(_THINKING_MARKER_RE.findall(self.content))
            self.content, applied = apply_rewind(self.content, ev, line_offset=offset)
            return "rewind" if applied else None
        if isinstance(ev.get("tool_start"), dict):
            st = ev["tool_start"]
            if st.get("tool_id"):
                self._starts[str(st["tool_id"])] = st
            return None
        if isinstance(ev.get("tool_result"), dict):
            res = ev["tool_result"]
            start = self._starts.get(str(res.get("tool_id") or ""), {})
            if start.get("is_internal"):
                return None
            self.content += render_tool_block(start, res, self.content)
            return "tool"
        if "error" in ev and ev.get("error"):
            self.error = str(ev["error"])[:500]
            # A provider refusal carries its record (app/utils/refusal_details.py).
            if isinstance(ev.get("refusal"), dict):
                self.refusal = ev["refusal"]
            return None
        if kind == "validation_retry":
            return "text" if self._append_text(ev.get("content")) else None
        if kind is None and "content" in ev:
            return "text" if self._append_text(ev.get("content")) else None
        return None


# ── the request body, from the record ─────────────────────────────────────

def history_from_record(raw: Dict[str, Any]) -> Tuple[str, List[Dict[str, Any]]]:
    """``(question, chat_history)`` in the shape ``stream_chunks`` takes.

    Muted messages are left out.  Scope notes and peer posts are folded the
    way ``/api/chat`` folds them.  The last surviving entry must be
    human-role: it is what the turn answers.
    """
    from app.utils.chat_post import fold_peer_posts
    from app.utils.project_change_note import fold_project_change_notes
    entries = [
        {"role": m.get("role"), "content": m.get("content") if isinstance(m.get("content"), str) else "",
         "images": m.get("images"), "timestamp": m.get("timestamp") or m.get("_timestamp")}
        for m in (raw.get("messages") or [])
        if isinstance(m, dict) and not m.get("muted")
    ]
    entries = fold_peer_posts(fold_project_change_notes(entries))
    turns: List[Dict[str, Any]] = []
    for e in entries:
        role = e.get("role")
        if role not in _HUMAN and role not in _ASSISTANT:
            continue
        if not e.get("content") and not e.get("images"):
            continue
        turns.append({"type": "human" if role in _HUMAN else "ai", "content": e.get("content") or "",
                      "images": e.get("images"), "_timestamp": e.get("timestamp")})
    if not turns or turns[-1]["type"] != "human" or not turns[-1]["content"].strip():
        raise ServerTurnError("The conversation has nothing waiting for an answer.")
    return turns[-1]["content"], turns[:-1]


def body_from_record(raw: Dict[str, Any], project_root: Optional[str],
                     model_pin: Optional[str] = None,
                     research_mode: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """The ``stream_chunks`` body for a turn nobody's browser is sending.

    ``files`` is empty: the window's file selection is browser state.  Files
    the model pinned (``additionalFiles``) are merged by the prompt builder
    from the record, as on any turn.  ``hold_for_diff_apply`` is off: with
    nobody at the Apply buttons a diff-apply hold would never end.
    """
    cid = raw.get("id")
    question, history = history_from_record(raw)
    return {
        "question": question,
        "conversation_id": cid,
        "chat_history": history,
        "files": [],
        "config": {
            "conversation_id": cid,
            "files": [],
            "systemPromptAddition": raw.get("additionalPrompt") or "",
            "project_root": project_root,
            "modelOverrides": {},
            "preferredToolIds": [],
            "modelSelection": {"model": model_pin} if model_pin else {},
            # Resolved from the records, as the model pin is: no browser
            # is sending this turn (design/research-modes.md).
            "researchMode": research_mode or {},
            # The last answer's turnMode stamp, as a browser sends it, so a
            # change of mode is stated (research_mode.transition_notice).
            "previousTurnMode": _previous_stamp(raw.get("messages")),
            "hold_for_diff_apply": viewer_gated_hold(),
            "server_started": True,
        },
    }


def _previous_stamp(messages: Any) -> Optional[Dict[str, Any]]:
    from app.utils.research_mode import previous_stamp
    return previous_stamp(messages)


def viewer_gated_hold() -> bool:
    """Whether a server-started turn may ask for the diff-apply hold.

    Only when the executor ends that hold for a turn nobody is attached to
    (``StreamingToolExecutor.DIFF_HOLD_NEEDS_VIEWER``).  Without that, a
    hold in an unwatched turn would never end.
    """
    try:
        from app.streaming_tool_executor import StreamingToolExecutor
        return bool(getattr(StreamingToolExecutor, "DIFF_HOLD_NEEDS_VIEWER", False))
    except Exception:  # noqa: BLE001 -- unknown executor: keep the hold off
        return False


def model_pin_for(raw: Dict[str, Any], project: Any, project_id: str) -> Optional[str]:
    """Conversation pin, else its folder's, else the project's."""
    pin = raw.get("modelPreference")
    if not pin and raw.get("groupId"):
        try:
            from app.storage.groups import ChatGroupStorage
            from app.utils.paths import get_project_dir
            group = ChatGroupStorage(get_project_dir(project_id)).get(raw["groupId"])
            pin = getattr(group, "modelPreference", None)
        except Exception as e:  # noqa: BLE001 -- a pin lookup must not stop the turn
            logger.debug(f"server turn: folder pin lookup failed: {e}")
    if not pin:
        pin = getattr(getattr(project, "settings", None), "modelPreference", None)
    return pin or None


def _resolve_model(pin: Optional[str]) -> Tuple[Optional[str], Dict[str, str]]:
    """Validate the pin and confirm the model can stream.  Mirrors the
    checks at the top of ``/api/chat``."""
    from app.agents.models import ModelManager
    from app.config.env_registry import ziya_env
    endpoint = ziya_env("ZIYA_ENDPOINT")
    route = endpoint
    if pin:
        from app.utils.model_override import resolve_override_endpoint, validate_model_override
        err = validate_model_override(pin, endpoint)
        if err:
            logger.warning(f"server turn: dropping model pin {pin!r}: {err}")
            pin = None
        else:
            route = resolve_override_endpoint(pin) or endpoint
    model = pin or ModelManager.get_model_alias()
    cfg = ModelManager.get_model_config(route, model) if model else {}
    from app.providers.factory import is_endpoint_supported
    if not is_endpoint_supported(route, cfg):
        raise ServerTurnError(f"No streaming handler for model {model!r}.")
    return pin, {"X-Ziya-Model": str(model or ""),
                 "X-Ziya-Model-Source": "pin" if pin else "global"}


# ── writing the assistant message ─────────────────────────────────────────

def _hold_segment(frame: Any) -> Optional[str]:
    """The segment id of a ``diff_wait`` frame that says a hold is waiting."""
    if not isinstance(frame, str) or '"diff_wait"' not in frame:
        return None
    ev = _parse(frame)
    if not ev or ev.get("type") != "diff_wait" or ev.get("state") != "waiting":
        return None
    segment = ev.get("segment_id")
    return segment if isinstance(segment, str) and segment else None


# The writers of turns still running (flush_writers_sync).
_live_writers: "weakref.WeakSet[ServerTurnWriter]" = weakref.WeakSet()


def flush_writers_sync() -> List[str]:
    """Save what every running server-started turn has said so far, as a
    ``streaming`` checkpoint.  Callable from any thread; never raises.

    For a process about to be exited with a turn that never unwound
    (app/utils/exit_deadline.py): its closing save will not run, and the
    last checkpoint can be CHECKPOINT_SECONDS behind.  The record is what a
    resumed turn continues from.  Returns the conversations written."""
    written: List[str] = []
    for writer in list(_live_writers):
        if writer._closing:                # its closing save is being written
            continue
        try:
            writer._seq += 1
            writer._persist(writer._seq, writer.asm.content, "streaming", writer.asm.error)
            written.append(writer.conversation_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"server turn: flush failed for "
                           f"{writer.conversation_id[:8]}: {exc!r}")
    return written


class ServerTurnWriter:
    """Tees a turn's frames into the conversation record."""

    def __init__(self, project_id: str, conversation_id: str,
                 trigger: Optional[Dict[str, Any]] = None,
                 turn_mode: Optional[Dict[str, str]] = None) -> None:
        self.project_id = project_id
        self.conversation_id = conversation_id
        self.trigger = dict(trigger or {})
        # The research mode the turn runs at, saved on each message of it.
        self.turn_mode = dict(turn_mode) if turn_mode else None
        self.message_id = str(uuid.uuid4())
        self.turn_id: Optional[str] = None
        self.thinking_turn_id = new_thinking_turn_id()
        self.asm = TurnAssembler(self.thinking_turn_id)
        self._written = False
        self._seq = 0
        self._saved_seq = 0
        self._mutex = threading.Lock()
        self._inflight: Optional[asyncio.Task] = None
        self._last_checkpoint = 0.0
        self._force_pending = False
        self._closing = False
        self._held_segments: set = set()

    # -- disk (sync; runs in a worker thread) ------------------------------

    def _persist(self, seq: int, content: str, status: str, error: Optional[str],
                 held: bool = False) -> None:
        from app.storage.chats import ChatStorage
        from app.utils.chat_message_ops import SERVER_AUTHORED_FIELD, chat_record_lock
        from app.utils.paths import get_project_dir
        final = status != "streaming"
        try:
            with self._mutex:
                if seq <= self._saved_seq:
                    return                      # an older snapshot finishing late
                self._saved_seq = seq
                only_error = False
                if not _without_markers(content).strip():   # markers alone say nothing
                    if not (final and error):
                        return
                    content = f"⚠️ This turn ended with an error: {error}"
                    only_error = True
                storage = ChatStorage(get_project_dir(self.project_id))
                with chat_record_lock(storage):
                    path = storage._chat_file(self.conversation_id)
                    raw = storage._read_json(path)
                    if not raw:
                        return
                    msgs = raw.setdefault("messages", [])
                    at = next((i for i, m in enumerate(msgs)
                               if isinstance(m, dict) and m.get("id") == self.message_id), None)
                    now = int(time.time() * 1000)
                    if at is None:
                        if self._written:
                            return              # removed since (delete / rewind): stay removed
                        msgs.append({
                            "id": self.message_id, "role": "assistant", "content": content,
                            "timestamp": now, SERVER_AUTHORED_FIELD: True, "turnStatus": status,
                            "serverTurn": {"turnId": self.turn_id, **self.trigger},
                            **({"turnMode": dict(self.turn_mode)} if self.turn_mode else {}),
                            **({"heldForApply": True} if held else {}),
                        })
                    else:
                        msgs[at] = {**msgs[at], "content": content, "turnStatus": status}
                        msgs[at].setdefault("serverTurn", {})["turnId"] = self.turn_id
                        if held:
                            msgs[at]["heldForApply"] = True
                    if final and error:
                        msgs[at if at is not None else -1]["turnError"] = error
                        # A refusal that produced nothing else is shown as the
                        # refusal card (frontend RefusalCard), from its record.
                        if only_error and self.asm.refusal:
                            msgs[at if at is not None else -1]["refusal"] = self.asm.refusal
                    raw["lastActiveAt"] = now
                    raw["_version"] = max(now, int(raw.get("_version") or 0) + 1)
                    if final:
                        raw["hasUnreadResponse"] = True
                        # How the turn ended decides the sidebar mark: a
                        # check only for a turn that completed.
                        raw["unreadOutcome"] = unread_outcome(status)
                    storage._write_json(path, raw)
                self._written = True
        except Exception as exc:  # noqa: BLE001 -- persistence must never break the turn
            logger.warning(f"server turn: could not save message for "
                           f"{self.conversation_id[:8]}: {exc!r}")

    # -- loop side ---------------------------------------------------------

    def _snapshot(self, status: str) -> Tuple[int, str, str, Optional[str]]:
        self._seq += 1
        return self._seq, self.asm.content, status, self.asm.error

    def _checkpoint(self, force: bool = False) -> None:
        if self._closing:
            return
        if self._inflight is not None and not self._inflight.done():
            # One write at a time.  A forced request (a tool result, after
            # which the turn may sit silent for the length of the next tool
            # call) is remembered and runs when this write ends.
            self._force_pending = self._force_pending or force
            return
        now = time.monotonic()
        if not force and now - self._last_checkpoint < CHECKPOINT_SECONDS:
            return
        self._last_checkpoint = now
        self._force_pending = False
        self._inflight = asyncio.ensure_future(
            _on_save_pool(self._persist, *self._snapshot("streaming")))
        self._inflight.add_done_callback(self._after_checkpoint)

    def _after_checkpoint(self, _task: "asyncio.Task") -> None:
        if self._force_pending and not self._closing:
            self._checkpoint(force=True)

    def _end_status(self, how: str) -> str:
        if how == "complete":
            if self.asm.error:
                return "error"
            # Ended by the iteration cap or with nothing delivered: the
            # stream closed normally, the turn did not finish.
            return "interrupted" if self.asm.end_reason else "complete"
        if how == "error":
            return "error"
        try:
            from app.agents import chat_turn_relay
            st = chat_turn_relay.status(self.conversation_id) or {}
        except Exception:  # noqa: BLE001
            st = {}
        if self.turn_id and st.get("turn_id") and st["turn_id"] != self.turn_id:
            return "superseded"
        if st.get("end_reason") == "superseded":
            return "superseded"
        # Cancelled by the server, not by a person: the turn did not finish,
        # and the spawn supervisor restarts an interrupted node.
        if st.get("end_reason") in ("server_shutdown", "supervisor_hung",
                                    "supervisor_paused"):
            return "interrupted"
        return "stopped"

    async def _hold_boundary(self, segment: str) -> None:
        """A diff-apply hold is starting (design/await-diff-apply.md, "The
        hold is a message boundary").  What the turn has said so far is saved
        now as a finished message (``heldForApply``), and the rest of the
        turn becomes a second message whose id is the hold's segment id.  A
        browser attached to the turn makes the same split from the same
        frame (frontend holdBoundary.ts), so the two agree on both ids.

        Without this the record held a ``streaming`` checkpoint up to five
        seconds behind for as long as the hold lasted, and the response was
        visible only in the live buffer of the tab attached to the turn.
        """
        if not _without_markers(self.asm.content).strip():
            return                              # nothing said: no boundary
        self._force_pending = False
        inflight = self._inflight
        if inflight is not None and not inflight.done():
            try:
                await asyncio.shield(inflight)
            except Exception:  # noqa: BLE001 -- _persist logs its own failures
                pass
        try:
            await asyncio.shield(_on_save_pool(
                self._persist, *self._snapshot("complete"), True))
        finally:
            # Also when the turn is stopped while the save runs: the save is
            # shielded and finishes, so the response is a finished message.
            # Left on the first message, the closing save rewrote it as
            # "stopped" whenever Stop arrived before this coroutine resumed.
            self.message_id = segment
            self._written = False
            self.asm.content = ""
            self._last_checkpoint = 0.0

    async def _finish(self, how: str) -> None:
        self._closing = True
        snap = self._snapshot(self._end_status(how))
        try:
            await asyncio.shield(_on_save_pool(self._persist, *snap))
        except asyncio.CancelledError:
            # Cancelled a second time while saving.  The shielded write is
            # still running; do not start another.
            pass
        if how != "cancelled":
            # A prompt the provider rejected as too long: continue the
            # conversation's role in a fresh one (app/utils/auto_handoff.py).
            # Here, before the relay marks this turn ended, so a join
            # watching this conversation sees the continuation running.
            from app.utils import auto_handoff
            await auto_handoff.after_turn(
                self.conversation_id, self.asm.error,
                progressed=bool(_without_markers(self.asm.content).strip()))

    async def wrap(self, source: AsyncIterator[str]) -> AsyncIterator[str]:
        """Yield ``source``'s frames unchanged, saving as they pass."""
        how = "complete"
        _live_writers.add(self)
        try:
            async for frame in source:
                segment = _hold_segment(frame)
                if segment and segment not in self._held_segments:
                    self._held_segments.add(segment)
                    await self._hold_boundary(segment)
                changed = self.asm.feed(frame)
                if changed:
                    self._checkpoint(force=changed == "tool")
                yield frame
        except (asyncio.CancelledError, GeneratorExit):
            how = "cancelled"
            raise
        except Exception as exc:
            how = "error"
            self.asm.error = self.asm.error or f"{type(exc).__name__}: {exc}"[:500]
            raise
        finally:
            if hasattr(source, "aclose"):
                try:
                    await source.aclose()  # type: ignore[union-attr]
                except Exception:  # noqa: BLE001
                    pass
            try:
                await self._finish(how)
            finally:
                _live_writers.discard(self)


# ── starting one ──────────────────────────────────────────────────────────

def _load_record(conversation_id: str) -> Tuple[str, Dict[str, Any], Any]:
    from app.mcp.tools.chat_history_tools import _load_chat
    from app.storage.projects import ProjectStorage
    from app.utils.paths import get_ziya_home
    home = get_ziya_home()
    loaded = _load_chat(home, conversation_id)
    if loaded is None:
        raise ServerTurnError(f"No conversation found with id {conversation_id!r}.")
    project_id, raw = loaded
    return project_id, raw, ProjectStorage(home).get(project_id)


def _default_stream(body: Dict[str, Any]) -> AsyncIterator[str]:
    from app.server import stream_chunks      # lazy: app.server imports widely
    return stream_chunks(body)


async def start_server_turn(
    conversation_id: str,
    trigger: Optional[Dict[str, Any]] = None,
    *,
    stream_factory: Callable[[Dict[str, Any]], AsyncIterator[str]] = _default_stream,
    resolve_model: Callable[[Optional[str]], Tuple[Optional[str], Dict[str, str]]] = _resolve_model,
    research_mode: Optional[Dict[str, str]] = None,
) -> str:
    """Run a turn for ``conversation_id`` from its record and save the
    answer to it.  Returns the relay turn id once the turn is running.

    ``trigger`` is recorded on the saved message (``serverTurn``), e.g.
    ``{"kind": "peer_post", "messageId": ...}``.  Raises ``ServerTurnError``
    when there is nothing to answer or no model can stream.
    """
    project_id, raw, project = await asyncio.to_thread(_load_record, conversation_id)
    pin, headers = resolve_model(model_pin_for(raw, project, project_id))
    # ``research_mode``: the mode of the turn this one continues (a parent
    # resumed by spawn_join); it wins per selector over the saved layers.
    from app.utils.research_mode import mode_for_record, turn_stamp
    mode = mode_for_record(raw, project, project_id, research_mode)
    body = body_from_record(raw, getattr(project, "path", None), pin, mode.to_dict())
    writer = ServerTurnWriter(project_id, conversation_id, trigger,
                              turn_mode=turn_stamp(mode))
    # A browser that attaches to this turn saves its end-of-stream message
    # under this id, so the id-merge leaves one message on the record.
    headers = {**headers, SERVER_MESSAGE_ID_HEADER: writer.message_id,
               THINKING_TURN_ID_HEADER: writer.thinking_turn_id}

    async def _launch() -> str:
        from app.agents import chat_turn_relay
        return await chat_turn_relay.start_turn(
            conversation_id, writer.wrap(stream_factory(body)),
            headers=headers, server_authored=True)

    # An empty context: the pump task copies the context it is created in,
    # and the caller's is another conversation's turn.
    turn_id = await asyncio.get_running_loop().create_task(
        _launch(), context=contextvars.Context())
    writer.turn_id = turn_id
    logger.info(f"🛰️ SERVER_TURN: started {turn_id[:8]} for {conversation_id[:8]} "
                f"({len(body['chat_history'])} history entries, model {headers.get('X-Ziya-Model')})")
    return turn_id
