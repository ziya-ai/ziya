"""Move MCP tools a conversation has never called "within reach" when its
prompt no longer fits (design/context-overflow-recovery.md, decision 3).

A tool's definition is sent with every request.  A server placed ``ondemand``
keeps only the tools the conversation has loaded in the prompt; the rest are
found with a search and loaded when needed, so nothing is disabled.

``plan`` decides, ``apply`` writes:

  * only the CONVERSATION layer is written (``placements["mcp:<server>"] =
    "ondemand"``).  ``chat_spawn.build_handoff_child`` copies placements and
    ``loadedMcp`` to children and continuations; the project and user layers
    are untouched, so other conversations keep their tools;
  * a tool that was called in this conversation stays loaded
    (``loadedMcp[server] = [tools called]``);
  * builtin tools have no server and are never moved;
  * on a provider with native tool search every tool of a within-reach
    server is sent deferred, called ones included, so there only a server
    with no called tool is moved.

Called from ``overflow_resend.recover``.  Skills are not moved here: a
skill's text is in the system prompt, which is built once per turn.
``ZIYA_OVERFLOW_TOOL_MOVE=0`` turns the move off.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from app.utils.logging_utils import logger

_ENVELOPE_TOOL_RE = re.compile(r'[‹\[]tool_result\b[^›\n]*?\btool="([^"]+)"')

NOTICE = (
    "Added by Ziya; the user did not type this. To make room in the context "
    "window, tools you have not called in this conversation were moved within "
    "reach: {servers}. Their definitions are no longer in your tool list. "
    "Nothing is disabled: {how} Tools you have already called are still loaded."
)
HOW_LOADER = ("find one with search_server_tools(query=..., server=...) and load it "
              "with load_server_tools(name=..., tools=[...]).")
HOW_NATIVE = "find one with the tool search and call it."


def enabled() -> bool:
    return os.environ.get("ZIYA_OVERFLOW_TOOL_MOVE", "").strip().lower() not in (
        "0", "false", "off", "no")


@dataclass(frozen=True)
class Move:
    server: str
    keep: Tuple[str, ...]          # normalised names of tools already called
    moved: Tuple[str, ...]         # normalised names leaving the prompt
    chars: int                     # size of the definitions that leave


def _norm(name: Any) -> str:
    from app.utils.mcp_ondemand import _norm as norm
    return norm(str(name or ""))


# ── which tools were called ───────────────────────────────────────────────

def live_tool_calls(conversation: Sequence[Any]) -> Set[str]:
    """Tools named in the executor's message list: this turn's tool_use
    blocks (three provider formats) and the re-encoded results of earlier
    turns.  A folded turn hides its calls here; ``used_tools`` adds the
    saved record for those."""
    names: Set[str] = set()
    for msg in conversation:
        if not isinstance(msg, dict):
            continue
        for call in msg.get("tool_calls") or []:                    # OpenAI
            fn = call.get("function") if isinstance(call, dict) else None
            if isinstance(fn, dict) and fn.get("name"):
                names.add(_norm(fn["name"]))
        content = msg.get("content")
        texts: List[str] = [content] if isinstance(content, str) else []
        if isinstance(content, list):
            for b in content:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "tool_use" and b.get("name"):   # Anthropic
                    names.add(_norm(b["name"]))
                elif isinstance(b.get("toolUse"), dict) and b["toolUse"].get("name"):
                    names.add(_norm(b["toolUse"]["name"]))          # Converse
                elif isinstance(b.get("text"), str):
                    texts.append(b["text"])
        for t in texts:
            if "tool_result" in t:
                names |= {_norm(n) for n in _ENVELOPE_TOOL_RE.findall(t)}
    names.discard("")
    return names


def recorded_tool_calls(project_id: Optional[str], conversation_id: Optional[str]) -> Optional[Set[str]]:
    """Tools called in the saved conversation, read as stored (muting and
    folding do not hide a call).  None when the record cannot be read."""
    if not project_id or not conversation_id:
        return None
    try:
        from app.utils.mcp_ondemand import _chat_storage
        from app.utils.overflow_recovery import used_tool_names
        chat = _chat_storage(project_id).get(conversation_id)
        if chat is None:
            return None
        texts = []
        for m in getattr(chat, "messages", None) or []:
            c = m.get("content") if isinstance(m, dict) else getattr(m, "content", None)
            if isinstance(c, str):
                texts.append(c)
        return {_norm(n) for n in used_tool_names(texts)}
    except Exception as e:  # noqa: BLE001
        logger.debug(f"overflow tool move: record unreadable: {e}")
        return None


# ── plan ──────────────────────────────────────────────────────────────────

def plan(tools: Iterable[Tuple[Optional[str], str, int]], used: Set[str],
         placements: Mapping[str, str], loaded: Mapping[str, Any],
         native: bool = False) -> List[Move]:
    """Servers to move, largest saving first.  Pure.

    ``tools`` are ``(server, name, definition chars)`` for every tool whose
    definition is in the prompt; a builtin has server None.  A server is
    moved only when it is on hand, at least one of its tools was never
    called, and no earlier whole-server load exists for it (a load cannot
    be narrowed)."""
    by_server: Dict[str, List[Tuple[str, int]]] = {}
    for server, name, chars in tools:
        if server:
            by_server.setdefault(server, []).append((_norm(name), int(chars)))
    used = {_norm(u) for u in used}
    out: List[Move] = []
    for server, entries in by_server.items():
        if placements.get(server) != "always" or server in loaded:
            continue
        keep = tuple(sorted({n for n, _c in entries if n in used}))
        gone = [(n, c) for n, c in entries if n not in used]
        if not gone or (native and keep):
            continue
        out.append(Move(server, keep, tuple(sorted(n for n, _c in gone)),
                        sum(c for _n, c in gone)))
    out.sort(key=lambda m: (-m.chars, m.server))
    return out


def describe_tools(all_tools: Sequence[Any], payload: Sequence[Mapping[str, Any]]
                   ) -> List[Tuple[Optional[str], str, int]]:
    """``(server, name, chars)`` for the tools of ``payload`` (the request's
    ``tools`` array) whose definitions are in the prompt."""
    from app.utils.bench_prompt import _tool_server
    from app.utils.mcp_ondemand import in_context_tools
    server_of = {_norm(getattr(t, "name", "")): _tool_server(t) for t in all_tools}
    out = []
    for d in in_context_tools(payload):
        name = _norm(d.get("name", ""))
        if name:
            out.append((server_of.get(name), name, len(json.dumps(d, default=str))))
    return out


def plan_for(project_root: Optional[str], conversation_id: Optional[str],
             conversation: Sequence[Any], all_tools: Sequence[Any],
             payload: Sequence[Mapping[str, Any]]) -> List[Move]:
    """``plan`` with its inputs read from the conversation.  ``[]`` when the
    move is off, the project is unknown or the record cannot be read (an
    unknown call history must not move a tool that was used)."""
    if not enabled() or not conversation_id or not all_tools:
        return []
    from app.utils import bench_prompt
    from app.utils.mcp_ondemand import is_native_search_request, loaded_map
    pid = bench_prompt.project_id_for_root(project_root)
    placements = bench_prompt.mcp_placements_for_root(project_root, conversation_id)
    if not pid or not placements:
        return []
    recorded = recorded_tool_calls(pid, conversation_id)
    if recorded is None:
        return []
    return plan(describe_tools(all_tools, payload), recorded | live_tool_calls(conversation),
                placements, loaded_map(pid, conversation_id),
                native=is_native_search_request(payload))


# ── apply ─────────────────────────────────────────────────────────────────

def apply(project_root: Optional[str], conversation_id: str, moves: Sequence[Move]) -> List[Move]:
    """Write the moves to the conversation layer.  Returns the ones that
    were written; a server whose placement is refused is left as it was."""
    from app.services import bench
    from app.utils import bench_prompt
    from app.utils.mcp_ondemand import remember_loaded, write_record
    pid = bench_prompt.project_id_for_root(project_root)
    if not pid:
        return []
    done: List[Move] = []
    items = None
    for m in moves:
        try:
            if items is None:
                items = bench.collect_items(pid)
            if m.keep:
                # Before the placement: a request built between the two
                # writes must not lose the tools already called.
                remember_loaded(conversation_id, m.server, m.keep)
                write_record(pid, conversation_id, m.server, m.keep)
            bench.place(pid, conversation_id, f"mcp:{m.server}", "conversation",
                        "ondemand", items=items, via="api")
            done.append(m)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"overflow tool move: {m.server} not moved: {e}")
    return done


def notice(moves: Sequence[Move], native: bool) -> str:
    servers = ", ".join(f"{m.server} ({len(m.moved)} tools)" for m in moves)
    return NOTICE.format(servers=servers, how=HOW_NATIVE if native else HOW_LOADER)
