"""Running the tool calls a model call asked for.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Each function here is one phase: it reads and writes the turn's ``TurnState``.
"""
from app.agents.turn_loop.state import BREAK, CONTINUE, RETURN
from app.streaming_tool_executor import logger


async def run_pending_tools(executor, turn):
    """After the stream: run the tool calls it queued as one batch, and stop here when
    the stream was refused, resumed or failed without retry."""

    # A refusal after output has started (answer text streamed, or
    # tool calls written).  What the provider sent before stopping
    # is incomplete: its tool calls are not run and its text is not
    # continued.  Before this check the text branch of the decider
    # never looked at the stop reason, so a response cut mid-answer
    # ended as if complete, with no error.  A refusal with nothing
    # streamed is handled further down, where the ladder may retry.
    turn._refused_mid_output = (turn.last_stop_reason == 'refusal' and bool(
        turn.assistant_text.strip() or turn.pending_tool_ctxs
        or turn.tools_executed_this_iteration))
    if turn._refused_mid_output and turn.pending_tool_ctxs:
        logger.warning(
            "🚫 REFUSAL: %d tool call(s) written before the provider "
            "stopped the response are not run (iteration=%s, category=%s).",
            len(turn.pending_tool_ctxs), turn.iteration, turn.last_stop_category,
        )
        await turn._prestart.discard()
        turn.pending_tool_ctxs = []

    # Execute this iteration's collected tool calls as a batch:
    # runs of consecutive read-only calls overlap; any other
    # call is a barrier.  handle_message_stop consumes only text
    # and continuation state, never tool_results, so dispatching
    # here — after the content blocks close, however the chunk
    # loop ended — preserves every downstream consumer and the
    # existing event order (preamble text flush, then tools).
    if turn.pending_tool_ctxs:
        from app.tool_batch import run_tool_batch, BatchOutcome
        _batch_outcome = BatchOutcome()
        # run_tool_batch orchestrates concurrency only; the
        # per-call adaptive delay still lives in
        # execute_single_tool, so hand the batch a no-op delay
        # rather than decay the real inter_tool_delay twice.
        async for _evt in run_tool_batch(
            turn.pending_tool_ctxs,
            inter_tool_delay={'current': 0.0, 'min': 0.0, 'decay_factor': 1.0},
            outcome=_batch_outcome,
            cancel_event=turn.cancel_event,
            prestarted=turn._prestart,
        ):
            if _evt.get('type') == '_tool_result':
                turn.tool_results.append({
                    'tool_id': _evt['tool_id'],
                    'tool_name': _evt['tool_name'],
                    'result': _evt['result'],
                })
            else:
                yield _evt
        await turn._prestart.discard()
        turn.deferred_feedback_messages.extend(_batch_outcome.deferred_feedback)
        turn.deferred_feedback_items.extend(_batch_outcome.deferred_feedback_items)
        if _batch_outcome.executed:
            turn.tools_executed_this_iteration = True
        turn.pending_tool_ctxs = []
        if _batch_outcome.stop_requested or _batch_outcome.cancelled:
            turn._inbox.stop()
            turn.flow = RETURN
            return

    # An interrupted stream was resumed above and the resume
    # produced content, so the turn's text is whole.  End here
    # rather than falling through to the no-activity decider,
    # whose empty-completion retry would re-send the request and
    # duplicate the response.
    if turn.interrupted_stream_resumed:
        logger.info(
            f"🩹 RESUME_END: interrupted stream resumed "
            f"(iteration={turn.iteration}, chars={len(turn.assistant_text)})"
        )
        yield {'type': 'stream_end'}
        turn.flow = BREAK
        return

    # Signature 400 with thinking now removed: re-send the same
    # request.  Nothing was streamed, so nothing is duplicated.
    if turn.thinking_signature_retry_pending:
        turn.flow = CONTINUE
        return

    # A non-retryable provider error (e.g. a CONTEXT_LIMIT 400) was
    # already surfaced to the user as an error chunk. Re-issuing
    # the identical request can only fail identically, so do NOT
    # fall through to the no-activity decider below — its
    # empty-completion retry would re-send the oversized prompt
    # two more times (observed live: two extra 400s per turn).
    if turn.non_retryable_error_surfaced:
        logger.info(
            f"🛑 NON_RETRYABLE_END: provider error already surfaced, "
            f"ending stream without decider (iteration={turn.iteration}, "
            f"stop_reason={turn.last_stop_reason!r})"
        )
        yield {'type': 'stream_end'}
        turn.flow = BREAK
        return


async def reload_loaded_tools(executor, turn):
    """Rebuild the tool list when a tool call loaded an MCP server's tools."""

    # MCP servers within reach (design/mcp-on-demand.md): a
    # successful load_server_tools in this iteration makes that
    # server's own tools callable from the next one.  Rebuilding
    # costs one cache miss (the tool list heads the prefix); a
    # refusal carries no marker and rebuilds nothing.
    from app.utils.mcp_ondemand import loaded_in_results
    # A second load of the same server (more tools) also rebuilds.
    # Never on the native path: the loader is not offered there
    # and the API, not a rebuild, expands found tools.
    _newly_loaded = (set() if executor.provider.supports_feature('tool_search')
                     else loaded_in_results(turn.tool_results))
    if _newly_loaded:
        turn._mcp_loaded_this_turn |= _newly_loaded
        # Re-reads the record the loader just wrote.
        (turn.all_tools, turn.bedrock_tools, builtin_tool_names,
         turn.internal_tool_names, turn.optional_only_tools) = await executor._load_and_prepare_tools(
            turn.extra_tools, tool_allowlist=turn.tool_allowlist,
            messages=turn.messages, project_root=turn.project_root, conversation_id=turn.conversation_id,
            tool_denylist=turn.tool_denylist,
            unattended=turn.unattended,
        )
        logger.info(
            f"🧰 MCP_LOADED: rebuilt tool list for {sorted(_newly_loaded)} "
            f"({len(turn.bedrock_tools)} tools)")
