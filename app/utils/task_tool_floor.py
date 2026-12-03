"""
Task-scope tool allowlist: the always-available floor and the matcher.

A Task block's ``scope.tools`` is a strict allowlist — anything not
named is filtered out of the run.  Two facts make a bare
``name in scope.tools`` test the wrong primitive:

1. **Naming asymmetry.**  ``create_secure_mcp_tools`` prefixes tools
   coming from external MCP servers with ``mcp_`` but leaves builtin
   ("[DIRECT]") tools unprefixed.  A card author writes what they see
   in the tool catalog — usually the unprefixed name — so a scope
   listing ``run_shell_command`` must still match the registered
   ``mcp_run_shell_command``.  Matching on the normalized (prefix-
   stripped) name in both directions removes a whole class of
   "scope silently amputated the tool I asked for" failures.

2. **Executor-owned plumbing.**  A few tools are not the task's
   business to grant — the harness itself depends on them.
   ``emit_artifact`` is how any output survives the task sandbox at
   all (``Artifact.outputs`` is drained from its collector), and
   ``render_diagram`` is the only way a task can see what it
   produced.  A scope that omits them doesn't restrict the task, it
   breaks it: the executor still injects the "declare your artifacts"
   instruction, so the model is told to emit and given nothing to
   emit with.  These are unioned in unconditionally.

Both the enforcement site (``app/agents/task_executor.py``) and the
prompt that *describes* the allowlist to the model
(``app/utils/session_context_prompt.py``) resolve through here, so
the two can never disagree — the mismatch that produced models
reporting "no render_diagram tooling was available in this task
scope" while holding a working ``render_diagram`` in their tool
payload.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Optional, Set

# Tools always exposed to a Task block regardless of its scope.
#
# Deliberately tiny and read-only/inert with respect to the project:
# none of these can write a file, run a command, or reach the network.
# Granting them unconditionally widens no meaningful attack surface,
# while omitting them breaks the run.
ALWAYS_AVAILABLE_TOOLS: frozenset = frozenset({
    # Output pipeline — without this a task's work cannot leave its
    # sandbox, yet the executor unconditionally instructs it to emit.
    "emit_artifact",
    # Visual verification — the counterpart to emit_artifact for any
    # task whose product is a rendered diagram.
    "render_diagram",
    # Paging an elided render back into view.  Must be unconditional:
    # compaction hands the model a recall handle whether or not its scope
    # listed this tool, and a handle it cannot redeem is worse than no
    # handle at all — it reads as the observation having been unreliable.
    "recall_image",
    # Silent task-tree bookkeeping. Internal tools the harness treats
    # as always-on in every other surface.
    "bead_create",
    "bead_complete",
    "bead_status",
    # Paging retained tool text back (app/utils/tool_result_store.py).  An
    # oversized result is retained only when this reader is offered, so a
    # scope that left it out turned retention off for the whole task.
    # Read-only, and limited to results the task's own run produced.
    "tool_result_read",
})


def always_available_tools() -> Set[str]:
    """The floor as it exists on THIS install.

    render_diagram / recall_image / view_image are registered only when
    Playwright's Chromium is present (builtin_tools.get_diagram_render_tools).
    Listing them in the floor on a host that never registered them is the
    exact prompt-contradicts-payload failure this module exists to prevent,
    in the other direction: the model is told it holds a tool it does not,
    and calls it.  Same source of truth as the registration gate and the
    startup banner.  Falls back to the full floor if the probe is missing.
    """
    floor = set(ALWAYS_AVAILABLE_TOOLS)
    try:
        from app.utils import optional_features
        if optional_features.playwright_status() is not None:
            floor -= set(optional_features.RENDER_TOOLS)
    except ImportError:
        pass
    # The reader is registered only while the chat_history category is on;
    # naming it in the floor when it is off is the same failure as above.
    try:
        from app.mcp.builtin_tools import is_builtin_category_enabled
        if not is_builtin_category_enabled("chat_history"):
            floor.discard("tool_result_read")
    except Exception:  # noqa: BLE001 -- the floor must stay computable
        floor.discard("tool_result_read")
    return floor


def normalize_tool_name(name: str) -> str:
    """Strip ``mcp_`` prefixes so scope entries match registered names.

    Mirrors ``StreamingToolExecutor._normalize_tool_name`` (repeated
    prefixes, stray ``$``/``_`` separators) without importing it — this
    module must stay importable from the prompt layer, which has no
    business pulling in the streaming executor.
    """
    normalized = name or ""
    while normalized.startswith("mcp_") or "_mcp_" in normalized:
        normalized = normalized.replace("mcp_", "", 1)
        normalized = normalized.lstrip("$_")
    return normalized


def effective_tool_names(scope_tools: Optional[Iterable[str]]) -> Set[str]:
    """Return the set of tool names a task may call, floor included.

    An empty/None ``scope_tools`` means "no restriction"; the caller
    must not filter at all in that case, so this returns an empty set
    to signal it (rather than returning just the floor, which would
    wrongly narrow an unrestricted task down to five tools).
    """
    requested = {t for t in (scope_tools or []) if t}
    if not requested:
        return set()
    return requested | always_available_tools()


def tool_is_allowed(tool_name: str, allowed: Set[str]) -> bool:
    """True if ``tool_name`` is permitted by the ``allowed`` name set.

    Matching is normalized on both sides, so ``run_shell_command`` in a
    scope matches a registered ``mcp_run_shell_command`` and vice
    versa.  An empty ``allowed`` set means unrestricted.
    """
    if not allowed:
        return True
    if tool_name in allowed:
        return True
    norm = normalize_tool_name(tool_name)
    return norm in allowed or norm in {normalize_tool_name(a) for a in allowed}


def filter_tools_by_scope(
    tools: List[Any], scope_tools: Optional[Iterable[str]],
) -> List[Any]:
    """Filter a list of tool objects down to a scope's allowlist.

    ``tools`` items need only expose a ``name``.  Returns ``tools``
    unchanged when the scope imposes no restriction.
    """
    allowed = effective_tool_names(scope_tools)
    if not allowed:
        return tools
    return [t for t in tools if tool_is_allowed(getattr(t, "name", ""), allowed)]


def unattended_denied_tools(
    tools: List[Any], project_root: Optional[str] = None,
) -> List[str]:
    """Names of tools that cannot be offered to a run with no human on it.

    A builtin that declares ``consent_default = "ask"`` (the ``git`` tool,
    ``memory_delete``) parks every mutating call in the consent ledger until
    someone answers, with a 24 h TTL.  A headless run — ``ziya task`` in a
    terminal, or a scheduler fire — has nobody to answer: the sweep run
    cli-695c6e36c9f8 (2026-10-12) sat four hours on a ``git commit`` prompt
    that no surface rendered.  Rather than teach the gate to refuse, the
    tool is withheld from the payload, so the model never sees a ``git``
    builtin and uses the shell ``git`` the task instructions prescribe.

    A project that set the tool ``autonomous`` (app/utils/project_tool_modes)
    has opted into unattended use and keeps it.  Never raises; a tool whose
    declaration cannot be read is treated as not asking.
    """
    denied: List[str] = []
    for t in tools:
        inst = getattr(t, "tool_instance", t)
        try:
            if getattr(inst, "consent_default", None) != "ask":
                continue
        except Exception:  # noqa: BLE001
            continue
        name = getattr(t, "name", "") or ""
        try:
            from app.utils.project_tool_modes import mode_for
            if mode_for(name, project_root) == "autonomous":
                continue
        except Exception:  # noqa: BLE001
            pass
        if name:
            denied.append(name)
    return denied


def unmatched_scope_tools(
    tools: List[Any], scope_tools: Optional[Iterable[str]],
) -> List[str]:
    """Names the scope asked for that no registered tool provides.

    Reported into ``Artifact.decisions`` so a typo'd or retired tool
    name surfaces to the user instead of vanishing.  Floor tools are
    excluded — they were not requested by the author, so their absence
    (e.g. the diagram category disabled) is not the author's error.
    """
    requested = [t for t in (scope_tools or []) if t]
    if not requested:
        return []
    present = {getattr(t, "name", "") for t in tools}
    present |= {normalize_tool_name(n) for n in present}
    return sorted(
        n for n in requested
        if n not in present and normalize_tool_name(n) not in present
    )
