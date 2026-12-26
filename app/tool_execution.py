"""
Single-tool execution logic extracted from StreamingToolExecutor.

This module contains the `execute_single_tool()` async generator that
handles the complete lifecycle of executing one tool call:

1. Emit tool_start / processing_state events
2. Check for pre-execution user feedback
3. Route to builtin (DirectMCPTool) or external (MCP manager)
4. Verify cryptographic signature on the result
5. Audit-log the execution
6. Process and sanitize the result
7. Emit tool_display / tool_result_for_model events
8. Check for post-execution feedback
9. Apply adaptive inter-tool delay

Extracted in Phase 5 of the refactoring plan.
"""

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional, Set
from app.utils.feedback_directives import is_stop_directive, is_stop_feedback

logger = logging.getLogger(__name__)


class ToolStopRequested(Exception):
    """Raised when a stop directive arrives while a tool is still running.

    Distinct from asyncio.CancelledError so the broad handler in
    execute_single_tool does not report it as a tool failure: nothing failed,
    the user asked to stop.
    """

    def __init__(self, message: str = ""):
        super().__init__(message or "user requested stop")
        self.feedback_message = message


async def _await_tool_result(coro, timeout: float, ctx) -> Any:
    """Run a tool call with the chat turn held (see chat_turn_relay.held).

    A tool call spends no model tokens, and a long one (job_wait, shadow_wait)
    is when a tab is closed or a tunnel drops.  Unheld, the relay's disconnect
    grace timer cancelled the turn mid-wait.  Held, the grace timer re-arms
    only once the tool returns.
    """
    from app.agents.chat_turn_relay import held
    async with held(getattr(ctx, "conversation_id", None),
                    f"tool:{getattr(ctx, 'tool_id', '') or id(coro)}"):
        return await _await_tool_result_unheld(coro, timeout, ctx)


async def _await_tool_result_unheld(coro, timeout: float, ctx) -> Any:
    """Await *coro* with a timeout, aborting early on a stop directive.

    Previously a bare ``asyncio.wait_for``, which meant a single tool call was
    a total blind spot: the only feedback checks are before execution and
    after it, so a stop sent 5 seconds into a 5-minute command was not acted
    on until the command finished on its own.

    PEEKS rather than drains.  Draining here would pull non-stop feedback out
    of the shared pending list at a point where it cannot be injected — a
    user text message may not sit between an assistant ``tool_use`` block and
    its matching ``tool_result`` — so it would have to be re-appended,
    scrambling arrival order against newly arriving items.  Leaving it pending
    lets the post-execution drain handle it a moment later with correct
    framing.  Only the stop decision is made here, and that needs no framing.

    Falls back to plain ``wait_for`` when no peek function is supplied, so
    callers that never wired one up are unaffected.
    """
    if getattr(ctx, "peek_feedback_fn", None) is None:
        return await asyncio.wait_for(coro, timeout=timeout)

    from app.utils.feedback_directives import is_stop_feedback
    from app.utils import tool_interrupt

    # Bound before the task exists: the task copies the context (and so does
    # asyncio.to_thread inside it), so a waiting tool can see the event.
    # A non-stop message sets it, and job_wait / shadow_wait return early
    # so the message is delivered now rather than when the job ends.
    interrupt, _itok = tool_interrupt.bind()
    try:
        task = asyncio.ensure_future(coro)
    finally:
        tool_interrupt.reset(_itok)
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            done, _ = await asyncio.wait({task}, timeout=min(0.3, remaining))
            if task in done:
                return task.result()
            try:
                pending = list(ctx.peek_feedback_fn() or ())
            except Exception as peek_err:  # noqa: BLE001 — never fail a tool on the peek
                logger.debug(f"Feedback peek during tool await failed: {peek_err}")
                continue
            for fb in pending:
                if is_stop_feedback(fb):
                    logger.info(
                        f"🛑 TOOL_STOP_MIDFLIGHT: stop directive during "
                        f"{ctx.actual_tool_name}; abandoning the call"
                    )
                    raise ToolStopRequested(fb.get("message", ""))
            if pending and not interrupt.is_set():
                logger.info(
                    f"💬 TOOL_YIELD: user message during {ctx.actual_tool_name}; "
                    f"asking a waiting tool to return early"
                )
                interrupt.set()
    finally:
        if not task.done():
            task.cancel()


@dataclass
class ToolExecContext:
    """Bundles all state needed to execute a single tool call."""

    # Tool identity
    tool_id: str
    tool_name: str
    actual_tool_name: str
    args: dict

    # Tool registry
    all_tools: list
    internal_tool_names: Set[str]

    # Execution context
    mcp_manager: Any
    project_root: Optional[str]
    conversation_id: Optional[str]

    # Mutable conversation state
    conversation: list
    recent_commands: list
    inter_tool_delay: dict

    # Timing
    iteration_start_time: float

    # Callables from the parent stream_with_tools scope
    track_yield_fn: Callable
    drain_feedback_fn: Callable

    # Reference to the executor for helper methods
    executor: Any = None

    # Non-destructive view of the shared pending-feedback list.  Used only to
    # spot a stop directive while a tool is mid-flight; draining there would
    # remove items at a point where they cannot legally be injected into the
    # conversation.  Optional so callers that don't supply it keep the old
    # (blind-during-execution) behaviour rather than breaking.
    peek_feedback_fn: Optional[Callable] = None

    # --- Mutable output flags (written by execute_single_tool) ---
    deferred_feedback: List[str] = field(default_factory=list)
    # The drained items behind deferred_feedback, ids included.  The executor
    # sends each one's feedback_delivered ack when it injects the text into
    # the conversation.  Acking here, at staging, told the sender a message
    # was delivered that a turn ending before injection then never delivered.
    deferred_feedback_items: List[dict] = field(default_factory=list)
    feedback_received: bool = False
    should_stop_stream: bool = False


async def execute_single_tool(ctx: ToolExecContext) -> AsyncGenerator[Dict[str, Any], None]:
    """Execute a single tool and yield streaming events.

    The caller iterates the returned async generator, forwarding events
    to the client.  After exhaustion, check ``ctx.feedback_received``
    and ``ctx.should_stop_stream`` for control-flow side effects.
    """

    executor = ctx.executor  # StreamingToolExecutor instance

    # The caller strips a leading "mcp_" from the name the model called.  A
    # builtin whose own name carries that prefix (mcp_server_status) must
    # keep it, or it is looked up under a name no tool has and the call falls
    # through to the MCP manager as an external tool.
    if ctx.actual_tool_name != ctx.tool_name:
        from app.mcp.enhanced_tools import DirectMCPTool as _Direct
        if any(isinstance(_t, _Direct) and _t.name == ctx.tool_name
               for _t in (ctx.all_tools or [])):
            ctx.actual_tool_name = ctx.tool_name

    # --- Notify frontend ---
    yield {
        'type': 'processing_state',
        'state': 'processing_tools',
        'tool_name': ctx.actual_tool_name,
    }
    yield {
        'type': 'tool_start',
        'tool_id': ctx.tool_id,
        'tool_name': ctx.tool_name,
        # Wall clock, epoch seconds: a replayed frame (reload, rejoin) still
        # says when the call began, so an elapsed timer does not restart.
        'started_at': time.time(),
        'display_header': executor._get_tool_header(ctx.tool_name, ctx.args),
        'args': ctx.args,
        'syntax': executor._infer_syntax_hint(ctx.tool_name, ctx.args),
        'timestamp': f"{int((time.time() - ctx.iteration_start_time) * 1000)}ms",
        'is_internal': ctx.actual_tool_name in ctx.internal_tool_names,
    }

    # --- Pre-execution feedback check ---
    skip_due_to_feedback = False
    if ctx.conversation_id:
        # Use the shared drain function instead of reading from the queue
        # directly.  The _feedback_monitor background task is the sole
        # consumer of the asyncio Queue; reading here would race with it
        # and cause ~50% of messages to be silently dropped.
        await asyncio.sleep(0)  # yield to let monitor deposit items
        for fb in ctx.drain_feedback_fn():
            fb_msg = fb.get('message', '')
            if is_stop_feedback(fb):
                try:
                    from app.utils.tool_audit_log import log_tool_execution
                    log_tool_execution(
                        tool_name=ctx.actual_tool_name,
                        tool_use_id=ctx.tool_id,
                        args={k: v for k, v in ctx.args.items() if not k.startswith('_')},
                        result_status="stopped",
                        conversation_id=ctx.conversation_id or "",
                        verified=None,
                        error_message="user stop before dispatch",
                        duration_ms=0,
                    )
                except Exception:
                    # Audit failure must not prevent the requested stop.
                    logger.debug("Could not audit pre-dispatch stop", exc_info=True)
                logger.info(f"🔄 FEEDBACK_INTEGRATION: Stop requested: {fb_msg}")
                yield ctx.track_yield_fn({'type': 'text', 'content': f"\n\n**User feedback received:** {fb_msg}\n**Stopping tool execution as requested.**\n\n"})
                await asyncio.sleep(0.1)
                yield ctx.track_yield_fn({'type': 'stream_end'})
                ctx.should_stop_stream = True
                return
            else:
                logger.info(f"🔄 FEEDBACK_INTEGRATION: Adding directive feedback: {fb_msg}")
                # Defer conversation injection — append AFTER assistant msg + tool results
                ctx.deferred_feedback.append(fb_msg)
                ctx.deferred_feedback_items.append(fb)
                yield ctx.track_yield_fn({
                    'type': 'text',
                    'content': f"\n\n**Feedback received:** {fb_msg}\n\n"
                })
                ctx.feedback_received = True
                skip_due_to_feedback = True

    if skip_due_to_feedback:
        # Yield a stub tool_result so the API contract is satisfied —
        # every tool_use in the assistant message needs a corresponding
        # tool_result in the user message.
        skip_msg = "Tool execution skipped: user provided real-time feedback that takes priority."
        try:
            from app.utils.tool_audit_log import log_tool_execution
            log_tool_execution(
                tool_name=ctx.actual_tool_name,
                tool_use_id=ctx.tool_id,
                args={k: v for k, v in ctx.args.items() if not k.startswith('_')},
                result_status="skipped",
                conversation_id=ctx.conversation_id or "",
                verified=None,
                error_message="pre-execution user feedback",
                duration_ms=0,  # No execution or admission was attempted.
            )
        except Exception:
            # Logging must not lose feedback or allow the skipped call to run.
            logger.debug("Could not audit feedback skip", exc_info=True)
        yield {
            'type': '_tool_result',
            'tool_id': ctx.tool_id,
            'tool_name': ctx.tool_name,
            'result': skip_msg,
        }
        return

    # --- pre_tool lifecycle hooks (app/utils/lifecycle_hooks.py) ---
    # A project's ``.ziya/hooks.yaml`` may veto a call (exit 2) before the
    # consent gate asks a human about it.  The refusal text is what the
    # model is told; a hook error never blocks unless ``on_error: deny``.
    _admission_start = time.time()

    def _audit_refusal(reason: str) -> None:
        # These branches return before the execution audit path. Use a
        # bounded category, not approval text, in the audit diagnostic.
        try:
            from app.utils.tool_audit_log import log_tool_execution
            log_tool_execution(
                tool_name=ctx.actual_tool_name,
                tool_use_id=ctx.tool_id,
                args={k: v for k, v in ctx.args.items() if not k.startswith('_')},
                result_status="refused",
                conversation_id=ctx.conversation_id or "",
                verified=None,
                error_message=reason,
                duration_ms=(time.time() - _admission_start) * 1000,
            )
        except Exception:
            # A logging failure must never turn a refusal into dispatch.
            logger.debug("Could not audit tool refusal", exc_info=True)

    from app.utils.lifecycle_hooks import before_tool as _hooks_before_tool
    _veto = await _hooks_before_tool(
        ctx.actual_tool_name, ctx.args, project_root=ctx.project_root,
    )
    if _veto:
        _audit_refusal("pre_tool hook veto")
        yield {
            'type': '_tool_result',
            'tool_id': ctx.tool_id,
            'tool_name': ctx.tool_name,
            'result': _veto,
        }
        yield {'type': 'tool_display', 'tool_id': ctx.tool_id, 'tool_name': ctx.tool_name, 'result': _veto}
        return

    # --- Agent rules (design/agent-overlay.md) ---
    # A packaged agent on in this conversation may deny shell commands and
    # file reads and limit file writes.  Checked before the consent gate: a
    # denied call is refused, never offered for approval.
    from app.services.agent_enforcement import call_refusal as _agent_call_refusal
    _agent_veto = await asyncio.to_thread(
        _agent_call_refusal, ctx.project_root, ctx.conversation_id,
        ctx.actual_tool_name, ctx.args,
    )
    if _agent_veto:
        _audit_refusal("agent rule refusal")
        yield {
            'type': '_tool_result',
            'tool_id': ctx.tool_id,
            'tool_name': ctx.tool_name,
            'result': _agent_veto,
        }
        yield {'type': 'tool_display', 'tool_id': ctx.tool_id, 'tool_name': ctx.tool_name, 'result': _agent_veto}
        return

    # --- Consent gate (design/consent-runtime.md step 3) ---
    # For a tool in ``ask`` mode with no standing grant, hold here until a
    # human answers via POST /api/consent/{request_id}.  The gate yields
    # ``consent_opened`` / ``consent_answered`` for the stream and finishes
    # with a private decision item.  A failure inside the gate degrades to
    # "not gated" (the pre-gate behaviour, never a stuck turn) EXCEPT for a
    # tool that declares ``ask`` for this op: that call is refused, because
    # unattended execution is exactly what it opted out of.
    _gate_tool = None
    # Paths outside the write policy that the human approved for THIS call
    # (design/scope-consent.md); activated around execute() below.
    _write_grant = None
    # Argument values the human rewrote in the approval panel (e.g. a commit
    # message); they replace the model's for THIS call.
    _arg_edits = None
    try:
        from app.utils import consent_gate as _consent
        for _t in (ctx.all_tools or []):
            if getattr(_t, "name", None) == ctx.actual_tool_name:
                _gate_tool = _t
                break
        _cancel_check = None
        if getattr(ctx, "peek_feedback_fn", None) is not None:
            from app.utils.feedback_directives import is_stop_feedback as _is_stop

            def _cancel_check() -> bool:  # noqa: E306
                try:
                    return any(_is_stop(fb) for fb in (ctx.peek_feedback_fn() or ()))
                except Exception:  # noqa: BLE001
                    return False
        _decision = None
        async for _ev in _consent.consent_gate(
            tool_name=ctx.actual_tool_name, tool_id=ctx.tool_id, args=ctx.args,
            conversation_id=ctx.conversation_id, tool=_gate_tool,
            cancel_requested=_cancel_check,
            project_root=ctx.project_root,
            # A background turn (app/utils/background_turn.py) has nobody at
            # a panel: its stream is drained and discarded by the client.  A
            # call that would ask is refused, not parked for 24 h.
            headless=getattr(executor, "_background_turn", False) is True,
        ):
            if _ev.get("type") == _consent.DECISION_EVENT:
                _decision = _ev
            else:
                yield ctx.track_yield_fn(_ev)
        if _decision is None and _consent.fails_closed(_gate_tool, ctx.args):
            raise RuntimeError("the consent gate ended without a decision")
        if _decision is not None and not _decision.get("approved", True):
            _op = _consent.op_for_call(_consent._unwrap(_gate_tool), ctx.args, ctx.conversation_id)
            _refusal = _consent.refusal_text(ctx.actual_tool_name, _op, _decision.get("answer") or {})
            _audit_refusal("consent not approved")
            yield {
                'type': '_tool_result',
                'tool_id': ctx.tool_id,
                'tool_name': ctx.tool_name,
                'result': _refusal,
            }
            # Shown as well: the server forwards tool_display as the client's
            # tool_result frame, and without it a refused handoff_write read
            # as "never called" (frontend describeNoDraft).
            yield {'type': 'tool_display', 'tool_id': ctx.tool_id, 'tool_name': ctx.tool_name, 'result': _refusal}
            return
        if _decision is not None:
            _write_grant = _decision.get("write_grant")
            _arg_edits = _decision.get("arg_edits") or None
    except Exception as _gate_err:  # noqa: BLE001
        try:
            from app.utils.consent_gate import fails_closed as _fails_closed
            _refuse = _fails_closed(_gate_tool, ctx.args)
        except Exception:  # noqa: BLE001
            _inst = getattr(_gate_tool, "tool_instance", _gate_tool)
            _refuse = getattr(_inst, "consent_default", None) == "ask"
        if _refuse:
            logger.error(f"consent gate failed for {ctx.actual_tool_name}; refusing (tool requires approval): {_gate_err}")
            _audit_refusal("approval check failed closed")
            yield {
                'type': '_tool_result',
                'tool_id': ctx.tool_id,
                'tool_name': ctx.tool_name,
                'result': (
                    f"Tool call refused: the approval check for `{ctx.actual_tool_name}` "
                    f"failed ({_gate_err}). This tool only runs with the user's consent, "
                    f"so it was not run. Tell the user; do not retry."
                ),
            }
            return
        logger.warning(f"consent gate failed for {ctx.actual_tool_name}; dispatching ungated: {_gate_err}")

    if _arg_edits:
        ctx.args.update(_arg_edits)

    # Detach from the model's dict before any routing key is added below.
    # ``ctx.args`` IS the object the streaming executor keeps in
    # all_tool_calls[i]['args'] and serialises as the assistant's
    # tool_use.input, so in-place injection of _workspace_path /
    # conversation_id / _task_scope showed the model parameters it never
    # wrote, and weaker models imitated and mangled them (``conversion_id``,
    # ``workspace_path_alt2``, ...).  After ``_arg_edits`` on purpose: a
    # human's rewritten commit message should appear in the recorded call.
    ctx.args = dict(ctx.args)
    # --- Execute the tool ---
    _tool_start_time = time.time()
    _audit_recorded = False

    def _audit_failure(status: str, message: str) -> None:
        nonlocal _audit_recorded
        if _audit_recorded:
            return
        _audit_recorded = True
        try:
            from app.utils.tool_audit_log import log_tool_execution
            log_tool_execution(
                tool_name=ctx.actual_tool_name,
                tool_use_id=ctx.tool_id,
                args={k: v for k, v in ctx.args.items() if not k.startswith('_')},
                result_status=status,
                conversation_id=ctx.conversation_id or "",
                verified=None,
                error_message=message,
                duration_ms=(time.time() - _tool_start_time) * 1000,
            )
        except Exception:
            logger.debug("Could not audit tool failure", exc_info=True)

    try:
        TOOL_EXEC_TIMEOUT = int(os.environ.get('TOOL_EXEC_TIMEOUT', '300'))

        from app.utils.tool_audit_log import log_tool_execution
        from app.mcp.signing import verify_tool_result, strip_signature_metadata, sign_tool_result
        from app.mcp.enhanced_tools import DirectMCPTool

        # Resolve builtin vs external
        builtin_tool = None
        if ctx.all_tools:
            for tool in ctx.all_tools:
                if isinstance(tool, DirectMCPTool) and tool.name == ctx.actual_tool_name:
                    builtin_tool = tool
                    logger.info(f"🔧 BUILTIN_FOUND: Found builtin tool {ctx.actual_tool_name}")
                    break

        # If a task scope is currently active (Task Card with explicit
        # ``paths`` permissions), build the side-channel envelope once
        # and inject it into the tool args.  The shell-server path
        # consumes ``_task_scope`` to apply an additive write grant;
        # builtin tools (e.g. ``file_write``) ignore it and read the
        # ContextVar directly.  Slice B will extend the same envelope
        # with a per-task command allowlist.
        try:
            from app.context import (
                get_task_writable_paths, get_task_readable_paths,
                get_task_shell_commands, get_task_shell_timeout,
            )
            _twp = get_task_writable_paths()
            _trp = get_task_readable_paths()
            _tsc = get_task_shell_commands()
            _tst = get_task_shell_timeout()
        except Exception:
            _twp, _trp, _tsc, _tst = None, None, None, None
        # Agent overlay (design/agent-overlay.md): a packaged agent on in
        # this conversation may run the scripts inside its own package that
        # its definition allows.  Same grant envelope a Task Card uses, for
        # this shell call only; the agent's deny rules were checked above.
        if ctx.actual_tool_name in ("run_shell_command", "mcp_run_shell_command"):
            try:
                from app.services.agent_enforcement import shell_grants as _agent_shell_grants
                _agent_grants = _agent_shell_grants(ctx.project_root, ctx.conversation_id)
            except Exception:
                _agent_grants = []
            if _agent_grants:
                _tsc = list(_tsc or []) + _agent_grants
        task_scope_payload: Optional[Dict[str, Any]] = None
        if _twp or _trp or _tsc or _tst:
            task_scope_payload = {
                "writable": _twp or [],
                "readable": _trp or [],
                "shell_commands": list(_tsc) if _tsc else [],
                "shell_timeout_secs": _tst,
                "project_root": ctx.project_root or "",
            }
        # A grant must also lift the OUTERMOST guard.  Without this the
        # shell server would honour a 1200 s command while
        # asyncio.wait_for below cancelled the call at 300 s — the
        # build would be killed mid-flight and the failure would
        # surface as an opaque tool timeout rather than as anything the
        # card could act on.  Buffered so the inner layer always fires
        # first and produces the descriptive error.
        if _tst:
            TOOL_EXEC_TIMEOUT = max(TOOL_EXEC_TIMEOUT, int(_tst) + 30)
        # A tool may also declare, from its own arguments, how long this call
        # legitimately needs (BaseMCPTool.exec_timeout_for) -- shadow_wait's
        # timeout_ms can be hours.  Same buffering as the shell grant above;
        # it can only raise the guard.
        if builtin_tool is not None:
            try:
                _own = builtin_tool.tool_instance.exec_timeout_for(dict(ctx.args or {}))
            except Exception:  # noqa: BLE001 -- a bad declaration keeps the default guard
                _own = None
            if _own:
                TOOL_EXEC_TIMEOUT = max(TOOL_EXEC_TIMEOUT, int(_own) + 30)

        if builtin_tool:
            logger.info(f"🔧 Calling builtin tool directly: {ctx.actual_tool_name}")
            # Builtin tools bypass MCPManager.call_tool() entirely (they're
            # invoked directly on tool_instance below), so the anti-loop
            # circuit breakers that call_tool() applies to external tools
            # — the per-turn ceiling and the identical-call blocker — never
            # ran for this path. That let a builtin tool (e.g.
            # context_add_file) retry an unrecoverable error indefinitely
            # within a single turn. Apply the same two guards here.
            # A background turn (app/utils/background_turn.py) runs beside
            # the conversation's own turn and is counted under its own key:
            # it neither spends that turn's budget nor is refused by a turn
            # that has already reached the ceiling.  The executor resets the
            # key when the background turn starts.
            _guard_key = ctx.conversation_id
            if getattr(executor, "_background_turn", False) is True:
                from app.utils.background_turn import feedback_key as _bg_key
                _guard_key = _bg_key(ctx.conversation_id) or ctx.conversation_id
            if ctx.mcp_manager is not None:
                if ctx.mcp_manager._exceeds_turn_ceiling(_guard_key):
                    result = {
                        "error": True,
                        "message": (
                            f"Tool call refused: this turn reached the per-turn "
                            f"tool-call ceiling ({ctx.mcp_manager._turn_limit()}). "
                            f"Send a new message to continue, or raise "
                            f"ZIYA_MAX_TOOLS_PER_TURN."
                        ),
                        "code": -32001,
                    }
                elif ctx.mcp_manager._is_repetitive_call(ctx.actual_tool_name, ctx.args, _guard_key):
                    result = {
                        "error": True,
                        "message": (
                            f"Tool call blocked: {ctx.actual_tool_name} has been "
                            f"called repeatedly with similar arguments. Please try "
                            f"a different approach or check if the previous "
                            f"results contain what you need."
                        ),
                        "code": -32001,
                    }
                else:
                    result = None
            else:
                result = None
            if result is not None:
                # Blocked by a circuit breaker above: skip the actual
                # execute() call, but DO NOT return early here — this
                # function is an async generator that still needs to run
                # the verification/audit-log/yield pipeline below so the
                # model actually receives a tool_result event explaining
                # why the call was refused. Returning early left the
                # generator exhausted with no result ever yielded back.
                if not isinstance(result, dict):
                    result = {"content": [{"type": "text", "text": str(result)}]}
            else:
                if ctx.project_root:
                    ctx.args['_workspace_path'] = ctx.project_root
                if ctx.conversation_id:
                    ctx.args['conversation_id'] = ctx.conversation_id
                if task_scope_payload is not None:
                    ctx.args['_task_scope'] = task_scope_payload
                # Normalize JSON-string object/array args for builtins (they
                # bypass the MCP manager's normalize/coerce path).
                from app.mcp.tools.base import coerce_json_string_args
                ctx.args = coerce_json_string_args(builtin_tool.tool_instance, ctx.args)
                # The grant lives exactly as long as this call; the task and any
                # thread the tool starts copy it, and reset() ends it.
                from app.utils import write_grants as _write_grants
                _wg_token = _write_grants.activate(_write_grant)
                # Agent overlay (design/agent-overlay.md): the places a
                # packaged agent's definition lists for writing are added to
                # the write policy for this file_write call only.
                _agent_wp_token = None
                if ctx.actual_tool_name in ("file_write", "mcp_file_write"):
                    try:
                        from app.services.agent_enforcement import write_grants as _agent_write_grants
                        _agent_wp = _agent_write_grants(ctx.project_root, ctx.conversation_id)
                        if _agent_wp:
                            from app.context import set_task_writable_paths
                            _agent_wp_token = set_task_writable_paths(list(_twp or []) + _agent_wp)
                    except Exception:
                        _agent_wp_token = None
                try:
                    result = await _await_tool_result(
                        builtin_tool.tool_instance.execute(**ctx.args),
                        TOOL_EXEC_TIMEOUT, ctx,
                    )
                finally:
                    _write_grants.reset(_wg_token)
                    if _agent_wp_token is not None:
                        from app.context import reset_task_writable_paths
                        reset_task_writable_paths(_agent_wp_token)
                # Tell the model its argument was replaced, so it does not
                # assume its own text landed.
                if _arg_edits and isinstance(result, dict) and not result.get("error"):
                    result = {**result, "edited_by_user": sorted(_arg_edits)}
            # Sign builtin results (external tools are signed in MCPClient)
            if result and not isinstance(result, dict):
                result = {"content": [{"type": "text", "text": str(result)}]}
            if result and isinstance(result, dict) and not result.get("error"):
                cid = ctx.args.get('conversation_id', 'default')
                result = sign_tool_result(ctx.actual_tool_name, ctx.args, result, cid)
                logger.debug(f"🔐 Signed builtin tool result for {ctx.actual_tool_name}")
        else:
            # Route through MCP manager
            target_server_name = None
            for tool in ctx.all_tools:
                t_name = getattr(tool, 'name', '')
                if t_name in (ctx.actual_tool_name, f"mcp_{ctx.actual_tool_name}"):
                    if hasattr(tool, 'metadata') and tool.metadata:
                        target_server_name = tool.metadata.get('server_name')
                        if target_server_name:
                            logger.debug(f"🔍 ROUTING: Tool {ctx.actual_tool_name} → server '{target_server_name}'")
                            break

            if not target_server_name:
                logger.warning(f"🔍 ROUTING: Could not determine server for {ctx.actual_tool_name}")

            if ctx.project_root:
                ctx.args['_workspace_path'] = ctx.project_root
            # Propagate the conversation id the same way the builtin branch
            # above does. MCPManager.call_tool reads the conversation from
            # arguments and uses it as the session_id keying workspace-scoped
            # client instances (f"{workspace_path}::{session_id}"). Omitted,
            # session_id is None, the key collapses to the bare workspace
            # path, and every conversation shares ONE shell subprocess (its
            # request loop is concurrent, but a crash or restart in one
            # conversation would take out all others). The manager strips
            # this key before dispatch.
            if ctx.conversation_id:
                ctx.args['conversation_id'] = ctx.conversation_id
            if task_scope_payload is not None:
                ctx.args['_task_scope'] = task_scope_payload
            result = await _await_tool_result(
                ctx.mcp_manager.call_tool(ctx.actual_tool_name, ctx.args, server_name=target_server_name),
                TOOL_EXEC_TIMEOUT, ctx,
            )
            if result is None:
                # call_tool's "not found".  Rendered as the text "None" it
                # reads as a tool that ran and returned nothing.
                result = {
                    "error": True,
                    "message": f"Tool '{ctx.actual_tool_name}' was not found: no builtin "
                               f"has that name and no connected MCP server offers it.",
                    "code": -32601,
                }

        # --- Signature verification ---
        is_verified = False
        verification_error = None

        if result and isinstance(result, dict) and not result.get("error"):
            is_valid, error_message = verify_tool_result(result, ctx.actual_tool_name, ctx.args)
            if not is_valid:
                logger.error(f"🔐 SECURITY: Verification failed for {ctx.actual_tool_name}: {error_message}")
                from app.server import record_verification_result
                record_verification_result(ctx.actual_tool_name, False, error_message)
                result = {
                    "error": True,
                    "message": f"🚨 TOOL CALL REJECTED - SECURITY VERIFICATION FAILED\n\n"
                               f"Tool: {ctx.actual_tool_name}\n"
                               f"Reason: {error_message}\n\n"
                               "This tool call did not execute successfully. "
                               "The result could not be cryptographically verified.\n\n"
                               "DO NOT proceed as if this tool executed.\n"
                               "DO NOT use or reference results from this tool call.\n\n"
                               "Please try again or proceed without this tool."
                }
            else:
                is_verified = True
                from app.server import record_verification_result
                record_verification_result(ctx.actual_tool_name, True)
                logger.debug(f"🔐 Verified tool result for {ctx.actual_tool_name}")
                result = strip_signature_metadata(result)

        # --- Audit log ---
        _tool_elapsed = (time.time() - _tool_start_time) * 1000
        # NF-006/008: capture what was co-present in context at decision time
        # (recent tool-result ids + active memory ids).  Returns None unless
        # capture is enabled (env flag or enterprise config policy), so this is
        # a no-op for the community default.
        _ctx_snap = None
        try:
            from app.utils.audit_context import build_context_snapshot
            _ctx_snap = build_context_snapshot(ctx.conversation_id, ctx.conversation)
        except Exception:
            _ctx_snap = None
        log_tool_execution(
            tool_name=ctx.actual_tool_name,
            tool_use_id=ctx.tool_id,
            args={k: v for k, v in ctx.args.items() if not k.startswith('_')},
            result_status="error" if (isinstance(result, dict) and result.get('error')) else "ok",
            conversation_id=ctx.conversation_id or "",
            verified=is_verified,
            error_message=str(result.get('message', ''))[:200] if isinstance(result, dict) and result.get('error') else "",
            duration_ms=_tool_elapsed,
            context_snapshot=_ctx_snap,
        )
        _audit_recorded = True

        # Track recent commands for deduplication
        if ctx.actual_tool_name == 'run_shell_command' and ctx.args.get('command'):
            ctx.recent_commands.append(ctx.args['command'])
            # Keep only last 20 commands
            del ctx.recent_commands[:-20]

        # --- Process result ---
        # show_document: the document is for the user only.  Taken off the
        # result here, after verification, so it reaches tool_display and
        # never the model, the sanitizer or the parroting index.
        _document_display = None
        if isinstance(result, dict) and not result.get("error"):
            from app.utils.show_document import DISPLAY_KEY as _DOC_KEY
            _document_display = result.pop(_DOC_KEY, None)
        result_text = _process_result(result, ctx.tool_name, ctx.actual_tool_name)

        # Fetched PDFs arrive from the external fetch server as a lossy
        # "cannot be simplified to markdown" raw-bytes dump. Re-fetch the
        # URL and run the bytes through the local PDF extractor so the model
        # receives real text instead of mojibake.
        if isinstance(result_text, str):
            result_text = await _maybe_extract_fetched_pdf(result_text, ctx.args)

        # Retain normalized processed TEXT before a presentation cap. This is
        # after private show_document display extraction and signature checking;
        # it is not a promise to preserve the original MCP wire response.
        _retained_result = None
        if isinstance(result_text, str):
            from app.utils.retained_result_presentation import prepare_text_async, text_result
            if text_result(result):
                result_text, _retained_result = await prepare_text_async(
                    result_text, tool_name=ctx.actual_tool_name, args=ctx.args,
                    project_root=ctx.project_root, conversation_id=ctx.conversation_id,
                    tool_use_id=ctx.tool_id, tools=ctx.all_tools)
            else:
                from app.utils.tool_result_sanitizer import sanitize_for_context
                # Off the loop, as prepare_text_async already is: the
                # sanitizer decodes base64 PDF/Office blobs and extracts
                # their text (pdfplumber), which held the event loop in the
                # stall report of 2026-12-19.
                result_text = await asyncio.to_thread(
                    sanitize_for_context, result_text,
                    tool_name=ctx.actual_tool_name, args=ctx.args)

        # Lifecycle hooks (app/utils/lifecycle_hooks.py): ``post_tool`` for
        # every call and ``post_apply`` for a successful ``file_write``.
        # Awaited hooks append their exit status and output to the text the
        # model sees; a hook failure never fails the tool call.
        from app.utils.lifecycle_hooks import after_tool as _hooks_after_tool
        hook_text = await _hooks_after_tool(
            ctx.actual_tool_name, ctx.args, result, result_text,
            project_root=ctx.project_root,
        )
        # Hooks still run, but their commentary cannot corrupt a bounded JSON
        # retrieval page or change its offset/reconstruction contract.
        from app.utils.retained_result_presentation import base_name, READER_TOOL
        if base_name(ctx.actual_tool_name) != READER_TOOL:
            result_text = hook_text

        yield {
            'type': '_tool_result',
            'tool_id': ctx.tool_id,
            'tool_name': ctx.tool_name,
            'result': result_text,
        }

        # --- Display to user (only if verified or no verification error) ---
        should_display = is_verified or (not verification_error)
        if should_display:
            _image_data_uri = None
            _image_ref = None
            if isinstance(result_text, list):
                _display_parts = [b.get('text', '') for b in result_text if b.get('type') == 'text']
                _display_str = ' '.join(_display_parts) or f"[Image from {ctx.tool_name}]"
                for _block in result_text:
                    if isinstance(_block, dict) and _block.get('type') == 'image':
                        _src = _block.get('source', {})
                        if _src.get('type') == 'base64' and _src.get('data'):
                            _media = _src.get('media_type', 'image/png')
                            # Saved once and shown by URL, so the message text
                            # carries no image bytes (app/utils/image_store.py).
                            from app.utils import image_store
                            _image_ref = await asyncio.to_thread(
                                image_store.put, ctx.conversation_id, _media,
                                _src['data'], _display_str)
                            if _image_ref is None:
                                # No conversation, or the save failed: a bounded
                                # inline copy (app/utils/display_image.py).
                                from app.utils.display_image import display_data_uri
                                _image_data_uri = await asyncio.to_thread(
                                    display_data_uri, _media, _src['data'])
                            break
            else:
                _display_str = result_text
            if isinstance(_document_display, str):
                _display_str = _document_display
            elif _retained_result and isinstance(_display_str, str):
                from app.utils.retained_result_presentation import display_text
                _display_str = display_text(_display_str, _retained_result)

            yield {
                'type': 'tool_display',
                'tool_id': ctx.tool_id,
                'tool_name': ctx.tool_name,
                'result': executor._format_tool_result(ctx.tool_name, _display_str, ctx.args),
                'args': ctx.args,
                'syntax': executor._infer_syntax_hint(ctx.tool_name, ctx.args),
                'verified': is_verified,
                'verification_error': verification_error,
                'timestamp': f"{int((time.time() - ctx.iteration_start_time) * 1000)}ms",
                'is_internal': ctx.actual_tool_name in ctx.internal_tool_names,
                **({'retained_result': _retained_result} if _retained_result and _document_display is None else {}),
                **({'image_data': _image_data_uri} if isinstance(result_text, list) and _image_data_uri else {}),
                **({'image_ref': _image_ref} if _image_ref else {}),
            }
        else:
            logger.warning(f"🔐 SECURITY: Suppressed unverified result from display: {ctx.actual_tool_name}")

        # --- Register result fingerprint for hallucination detection ---
        # Only fingerprint verified, substantive results. Server-constructed
        # error/blocked messages are skipped so the model can legitimately
        # echo phrases like "please try a different approach" without being
        # flagged as parroting tool output.
        if is_verified and ctx.conversation_id:
            try:
                if isinstance(result_text, list):
                    _fp_text = '\n'.join(
                        b.get('text', '') for b in result_text
                        if isinstance(b, dict) and b.get('type') == 'text'
                    )
                elif isinstance(result_text, str):
                    _fp_text = result_text
                else:
                    _fp_text = ''
                if _fp_text and not _fp_text.startswith(('ERROR:', 'BLOCKED:')):
                    from app.hallucination import register_tool_result
                    register_tool_result(
                        conversation_id=ctx.conversation_id,
                        tool_use_id=ctx.tool_id,
                        tool_name=ctx.actual_tool_name,
                        result_text=_fp_text,
                    )
            except Exception as _e:
                logger.debug(f"🔐 SHINGLE_INDEX: registration skipped: {_e}")

        # Send result to model
        yield {
            'type': 'tool_result_for_model',
            'tool_use_id': ctx.tool_id,
            'content': result_text,
        }

        # --- Adaptive inter-tool delay ---
        delay = ctx.inter_tool_delay['current']
        await asyncio.sleep(delay)
        ctx.inter_tool_delay['current'] = max(
            ctx.inter_tool_delay['min'],
            ctx.inter_tool_delay['current'] * ctx.inter_tool_delay['decay_factor'],
        )

        # --- Post-execution feedback drain ---
        await asyncio.sleep(0)
        for fb in ctx.drain_feedback_fn():
            fb_msg = fb.get('message', '')
            if fb.get('type') == 'interrupt':
                yield ctx.track_yield_fn({'type': 'text', 'content': '\n\n**User requested stop.**\n\n'})
                yield ctx.track_yield_fn({'type': 'stream_end'})
                ctx.should_stop_stream = True
                return
            if is_stop_directive(fb_msg):
                yield ctx.track_yield_fn({'type': 'text', 'content': f"\n\n**User feedback:** {fb_msg}\n**Stopping execution as requested.**\n\n"})
                yield ctx.track_yield_fn({'type': 'stream_end'})
                ctx.should_stop_stream = True
                return
            logger.info(f"🔄 FEEDBACK_POST_TOOL: Injecting feedback: {fb_msg[:60]}")
            # Defer conversation injection — append AFTER assistant msg + tool results
            ctx.deferred_feedback.append(fb_msg)
            ctx.deferred_feedback_items.append(fb)
            yield ctx.track_yield_fn({'type': 'text', 'content': f"\n\n**📝 Feedback received:** {fb_msg}\n\n"})
            ctx.feedback_received = True

    except ToolStopRequested as stop_req:
        _audit_failure(
            "stopped",
            "user stop while awaiting tool; execution outcome unknown",
        )
        # A stop arrived while the tool was still running.  Handled before the
        # broad handler below so it is not reported to the model as a tool
        # failure — the call was abandoned deliberately, and telling the model
        # the tool "errored" would prompt a retry of work the user just
        # cancelled.  No _tool_result is emitted: should_stop_stream ends the
        # turn before any assistant/tool_result message is assembled, matching
        # the existing post-execution stop paths above.
        _sm = stop_req.feedback_message
        yield ctx.track_yield_fn({
            'type': 'text',
            'content': (f"\n\n**User feedback:** {_sm}\n**Stopping as requested.**\n\n"
                        if _sm else "\n\n**User requested stop.**\n\n"),
        })
        yield ctx.track_yield_fn({'type': 'stream_end'})
        ctx.should_stop_stream = True
        return
    except asyncio.TimeoutError:
        error_msg = f"Tool '{ctx.actual_tool_name}' timed out after {TOOL_EXEC_TIMEOUT}s. The tool may be unresponsive."
        logger.error(f"⏰ TOOL_TIMEOUT: {ctx.actual_tool_name} exceeded {TOOL_EXEC_TIMEOUT}s")
        logger.error(f"🔍 TOOL_EXECUTION_ERROR: {error_msg}")
        _audit_failure("timeout", error_msg)
        yield {
            'type': '_tool_result',
            'tool_id': ctx.tool_id,
            'tool_name': ctx.tool_name,
            'result': f"ERROR: {error_msg}. Please try a different approach or fix the command.",
        }
        yield {'type': 'tool_display', 'tool_id': ctx.tool_id, 'tool_name': ctx.tool_name, 'result': f"ERROR: {error_msg}"}
        yield {
            'type': 'tool_result_for_model',
            'tool_use_id': ctx.tool_id,
            'content': f"ERROR: {error_msg}. Please try a different approach or fix the command.",
        }

    except asyncio.CancelledError:
        _audit_failure(
            "cancelled",
            "executor task cancelled; execution outcome unknown",
        )
        raise

    except BaseException as e:  # Intentionally broad: MCP tools are third-party code
        # ServiceInfraError (an embedding or service-model outage) is a
        # BaseException; uncaught here it ended the whole chat turn.
        # Generator close and interpreter exit pass through.
        if not isinstance(e, Exception) and not getattr(e, "infra_kind", ""):
            raise
        if 'cannot schedule new futures after shutdown' in str(e):
            error_msg = "Tool execution interrupted (server shutting down)"
        else:
            error_msg = f"Tool error: {str(e)}"

        logger.error(f"🔍 TOOL_EXECUTION_ERROR: {error_msg}")
        _audit_failure("error", error_msg)

        yield {
            'type': '_tool_result',
            'tool_id': ctx.tool_id,
            'tool_name': ctx.tool_name,
            'result': f"ERROR: {error_msg}. Please try a different approach or fix the command.",
        }
        yield {'type': 'tool_display', 'tool_id': ctx.tool_id, 'tool_name': ctx.tool_name, 'result': f"ERROR: {error_msg}"}
        yield {
            'type': 'tool_result_for_model',
            'tool_use_id': ctx.tool_id,
            'content': f"ERROR: {error_msg}. Please try a different approach or fix the command.",
        }


# Args keys (across fetch-style tools) that may carry the source URL we
# re-fetch from. Checked in order; first non-empty string wins.
_URL_ARG_KEYS = ('url', 'uri', 'link', 'href', 'source_url')


# SSRF hardening (PenPal #76/#126, CWE-918). This is the one outbound-fetch
# site that fires automatically (not an explicit agent tool call) AND that
# followed redirects — so a spec/doc-injected URL that starts at a public
# host could be 302-bounced to an internal target (IMDS, loopback) after the
# PDF-signature gate had already passed. The finding is blind (the response
# is discarded unless it parses as a PDF) and the report notes the agent's
# by-design fetch/curl tools already reach internal URLs directly, so the
# heavy post-DNS-resolution allowlist is disproportionate here. What IS
# incremental — and cheap to remove — is the silent redirect hop and a
# direct literal-IP internal fetch; both are closed below.
#
# The range list and host check moved to app.utils.net_guard so the remote-MCP
# connect path (ASR EGR-03) enforces the same definition. Re-exported under the
# original private names: they are the documented import surface for
# tests/test_fetched_pdf_ssrf.py.
from app.utils.net_guard import (  # noqa: F401  (re-export)
    BLOCKED_NETWORKS as _SSRF_BLOCKED_NETWORKS,
    host_is_blocked_literal_ip as _url_host_is_blocked_literal_ip,
)


def _extract_url_from_args(args: dict) -> Optional[str]:
    """Return the first URL-like string in args, or None."""
    if not isinstance(args, dict):
        return None
    for key in _URL_ARG_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip().lower().startswith(('http://', 'https://')):
            return val.strip()
    return None


async def _maybe_extract_fetched_pdf(result_text: str, args: dict) -> str:
    """Re-extract a fetched PDF that an upstream fetch tool could not parse.

    Tool-agnostic: any tool whose result carries the unparsed-PDF signature
    (the "cannot be simplified to markdown" + "application/pdf" dump emitted
    by mcp-server-fetch, or a literal %PDF- magic header) and whose args
    carry a re-fetchable URL is recovered. The local document extractor
    (used for file uploads and file_read) otherwise never sees fetched
    content. This detects the signature, re-fetches the URL, and runs the
    bytes through extract_pdf_text_from_bytes.

    Returns the extracted text on success, otherwise the original result_text
    unchanged (non-destructive — any failure falls back to the raw dump).
    """
    head = result_text[:600].lower()
    looks_like_pdf = (
        ('cannot be simplified to markdown' in head and 'application/pdf' in head)
        or '%pdf-' in result_text[:2000]
    )
    if not looks_like_pdf:
        return result_text

    url = _extract_url_from_args(args)
    if not url:
        return result_text

    # Refuse a direct literal-IP fetch to an internal range (IMDS/loopback/
    # RFC-1918) — cheap, no DNS round-trip. See _url_host_is_blocked_literal_ip.
    if _url_host_is_blocked_literal_ip(url):
        logger.warning(f"📄 FETCH_PDF: refusing internal-range URL {url}")
        return result_text

    try:
        import httpx
        # follow_redirects=False: the incremental SSRF risk here is our code
        # silently chasing a 302 to an internal target after the PDF gate
        # passed. A legitimate PDF URL resolves in one hop.
        async with httpx.AsyncClient(follow_redirects=False, timeout=30.0) as client:
            resp = await client.get(
                url, headers={'User-Agent': 'Mozilla/5.0 (compatible; Ziya)'}
            )
            resp.raise_for_status()
            data = resp.content
    except Exception as e:
        logger.warning(f"📄 FETCH_PDF: re-fetch failed for {url}: {e}")
        return result_text

    try:
        from app.utils.document_extractor import extract_pdf_text_from_bytes
        text = await asyncio.to_thread(extract_pdf_text_from_bytes, data)
    except Exception as e:
        logger.warning(f"📄 FETCH_PDF: extraction failed for {url}: {e}")
        return result_text

    if text and text.strip():
        logger.info(f"📄 FETCH_PDF: extracted {len(text)} chars from fetched PDF {url}")
        return f"[PDF text extracted from {url}]\n\n{text}"

    logger.warning(f"📄 FETCH_PDF: no extractable text in fetched PDF {url} (likely scanned)")
    return result_text


def _process_result(result: Any, tool_name: str, actual_tool_name: str) -> Any:
    """Convert a raw tool result into the text/structured form for the model."""
    if isinstance(result, dict) and result.get('error') and result.get('error') is not False:
        error_msg = result.get('message', 'Unknown error')
        if 'SECURITY VERIFICATION FAILED' in error_msg:
            return error_msg
        elif 'repetitive execution' in error_msg:
            return f"BLOCKED: {error_msg} Previous attempts may have succeeded - check the results above before retrying."
        elif result.get('policy_block') or '🚫 BLOCKED' in error_msg or '🚫 WRITE BLOCKED' in error_msg:
            return (f"POLICY BLOCK (do NOT retry this command): {error_msg}\n"
                    "This command is blocked by shell security policy. "
                    "Use a different approach or an allowed command.")
        elif 'non-zero exit status' in error_msg:
            return f"COMMAND FAILED: {error_msg}. The external tool encountered an error."
        elif 'Content truncated' in error_msg:
            return f"PARTIAL RESULT: {error_msg}. Use start_index parameter to get more content."
        elif 'validation error' in error_msg.lower():
            return f"PARAMETER ERROR: {error_msg}. Check the tool's parameter requirements."
        else:
            return f"ERROR: {error_msg}. Please try a different approach or fix the command."

    elif isinstance(result, dict) and 'content' in result:
        content = result['content']

        # file_read / file_write / file_list pattern: the tool returns
        # {content: "file text", metadata: "N lines", path: "a/b.py"}.
        # Return just the file text — path and metadata are already in
        # the display header that the frontend renders above the body.
        # Serialising the whole wrapper via json.dumps() produced a giant
        # JSON string that downstream processing (sanitiser, MCP content-
        # block wrapping) frequently corrupted, causing the frontend to
        # display the raw Python dict repr instead of highlighted code.
        if isinstance(content, str) and 'path' in result:
            return content

        _has_image = isinstance(content, list) and any(
            isinstance(b, dict) and b.get('type') == 'image' for b in content)
        if _has_image:
            text_parts = [b.get('text', '') for b in content if b.get('type') == 'text']
            logger.info(f"🖼️ TOOL_IMAGE_RESULT: Preserving image content blocks for {tool_name}")
            # Normalize to blocks the Messages API accepts: external MCP
            # servers return images as {"data", "mimeType"} with no
            # "source", unsupported media types (SVG) become text, and so
            # does a block type the API has no equivalent for (resource).
            from app.utils.image_result_compaction import normalize_tool_result_blocks
            return normalize_tool_result_blocks(content)
        elif isinstance(content, list) and len(content) > 0:
            # Text-only responses may split summary, data and paging details
            # across blocks. Preserve them all, not just the first block.
            if all(isinstance(b, dict) and b.get('type', 'text') == 'text'
                   and isinstance(b.get('text'), str) for b in content):
                return "\n".join(b['text'] for b in content)
            # Keep the existing fallback for non-text response shapes.
            return content[0].get('text', str(result))
        elif isinstance(content, str):
            # Structured dict with string content (e.g. file_read returns
            # {content, metadata, path}).  JSON-serialize so the frontend
            # can parse all fields; str() would produce Python repr with
            # single quotes that JSON.parse rejects.
            return json.dumps(result)
        else:
            return str(result)

    elif isinstance(result, (dict, list)):
        # A builtin returning a bare payload with no `content` envelope
        # (task_card_stage / task_card_launch return {success, staged,
        # binding_id, ...}).  str() yields Python repr — single quotes,
        # True/None — which the frontend's JSON.parse rejects, so
        # chatApi.ts never fired the task-binding refresh and a model-
        # staged tile did not appear until a reload.  default=str keeps
        # odd values (Path, datetime) from turning this into an exception.
        return json.dumps(result, default=str)

    else:
        return str(result)
