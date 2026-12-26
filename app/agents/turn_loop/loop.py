"""One turn of the model/tool loop.

``run_turn`` calls the model, runs the tools it asks for, and repeats until
the model is done.  It is an async generator of the events the consumer
sees (text, tool starts and results, processing states, ``stream_end``).

It was ``StreamingToolExecutor._stream_with_tools_impl``
(design/stream-loop-decomposition.md); ``executor`` is that
``StreamingToolExecutor``, which still owns the provider, the model
configuration and the helper methods the phases call.

The function below is the loop and nothing else: each step is a phase in a
sibling module, and the values the phases share are on one ``TurnState``
(``state.py``).  A phase that has to leave the loop sets ``turn.flow`` and
returns; the ``continue`` / ``break`` / ``return`` is done here.

This module is imported by the executor at call time, not at import time,
because its phases need names the executor module defines.
"""
import asyncio
from typing import Any, AsyncGenerator, Dict, List, Optional

from app.agents.turn_loop.accounting import record_usage, append_iteration_messages
from app.agents.turn_loop.begin import begin_turn
from app.agents.turn_loop.end import end_turn
from app.agents.turn_loop.iteration import iteration_head, prepare_stream
from app.agents.turn_loop.outcome import retry_after_hallucination, after_tools, wait_for_diff_apply, deliver_pre_end_feedback, finish_with_text, finish_without_text
from app.agents.turn_loop.recovery import recover_from_error
from app.agents.turn_loop.state import BREAK, CONTINUE, RETURN, TurnState
from app.agents.turn_loop.stream import consume_stream
from app.agents.turn_loop.tools import run_pending_tools, reload_loaded_tools
from app.streaming_tool_executor import logger


async def run_turn(executor, messages: List[Dict[str, Any]], tools: Optional[List] = None, conversation_id: Optional[str] = None, project_root: Optional[str] = None, is_delegate: bool = False, extra_tools: Optional[List] = None, cancel_event: Optional[asyncio.Event] = None, tool_allowlist: Optional[List[str]] = None, interactive: bool = False, tool_denylist: Optional[List[str]] = None, unattended: bool = False, feedback_key: Optional[str] = None, hold_for_diff_apply: bool = False, _monitor_holder: Optional[List[Optional[asyncio.Task]]] = None) -> AsyncGenerator[Dict[str, Any], None]:
    turn = TurnState()
    turn.messages = messages
    turn.tools = tools
    turn.conversation_id = conversation_id
    turn.project_root = project_root
    turn.is_delegate = is_delegate
    turn.extra_tools = extra_tools
    turn.cancel_event = cancel_event
    turn.tool_allowlist = tool_allowlist
    turn.interactive = interactive
    turn.tool_denylist = tool_denylist
    turn.unattended = unattended
    turn.feedback_key = feedback_key
    turn.hold_for_diff_apply = hold_for_diff_apply
    turn._monitor_holder = _monitor_holder
    turn.flow = None
    async for _event in begin_turn(executor, turn):
        yield _event
    if turn.flow is RETURN:
        return
    for turn.iteration in range(turn.max_iterations):
        turn.flow = None
        async for _event in iteration_head(executor, turn):
            yield _event
        if turn.flow is BREAK:
            break
        if turn.flow is RETURN:
            return

        try:
            await prepare_stream(executor, turn)
            turn.flow = None
            async for _event in consume_stream(executor, turn):
                yield _event
            if turn.flow is RETURN:
                return
            turn.flow = None
            async for _event in run_pending_tools(executor, turn):
                yield _event
            if turn.flow is CONTINUE:
                continue
            if turn.flow is BREAK:
                break
            if turn.flow is RETURN:
                return
            turn.flow = None
            async for _event in record_usage(executor, turn):
                yield _event
            if turn.flow is BREAK:
                break
            await reload_loaded_tools(executor, turn)
            async for _event in append_iteration_messages(executor, turn):
                yield _event
            turn.flow = None
            async for _event in retry_after_hallucination(executor, turn):
                yield _event
            if turn.flow is CONTINUE:
                continue
            if turn.flow is BREAK:
                break

            # Continue to next iteration if tools were executed
            if turn.tools_executed_this_iteration:
                turn.flow = None
                async for _event in after_tools(executor, turn):
                    yield _event
                if turn.flow is CONTINUE:
                    continue
                if turn.flow is BREAK:
                    break
                if turn.flow is RETURN:
                    return
            else:
                turn.flow = None
                async for _event in wait_for_diff_apply(executor, turn):
                    yield _event
                if turn.flow is CONTINUE:
                    continue
                turn.flow = None
                async for _event in deliver_pre_end_feedback(executor, turn):
                    yield _event
                if turn.flow is CONTINUE:
                    continue
                    
                # Check if too many tools were blocked (indicates runaway loop)
                if turn.blocked_tools_this_iteration >= 3:
                    logger.warning(f"🔍 RUNAWAY_LOOP_DETECTED: {turn.blocked_tools_this_iteration} tools blocked in iteration {turn.iteration}, ending stream")
                    yield {'type': 'stream_end'}
                    break
                # No tools executed - check if we should end the stream
                if turn.assistant_text.strip():
                    turn.flow = None
                    async for _event in finish_with_text(executor, turn):
                        yield _event
                    if turn.flow is CONTINUE:
                        continue
                    if turn.flow is BREAK:
                        break
                else:
                    turn.flow = None
                    async for _event in finish_without_text(executor, turn):
                        yield _event
                    if turn.flow is CONTINUE:
                        continue
                    if turn.flow is BREAK:
                        break
                
            # Clean up iteration resources to prevent memory leaks
            executor._cleanup_iteration_resources()

        except Exception as e:  # Intentionally broad: delegates to _classify_and_handle_error()
            turn.flow = None
            async for _event in recover_from_error(executor, turn, e):
                yield _event
            if turn.flow is CONTINUE:
                continue
            if turn.flow is RETURN:
                return
    else:
        # Every allowed model call was made and the last iteration asked for
        # another (it ran tools, or was being retried).  The phases that end
        # a turn send stream_end themselves; this exit sent none, so the
        # consumer could not tell a budget cut from a dropped stream.
        logger.warning(f"🔁 ITERATION_BUDGET: all {turn.max_iterations} iterations used; ending the turn")
        yield {'type': 'stream_end', 'reason': 'max_iterations'}
    async for _event in end_turn(executor, turn):
        yield _event
