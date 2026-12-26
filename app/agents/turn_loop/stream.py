"""Reading one model call's stream.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
``consume_stream`` is the phase; it reads the provider's events and hands each
kind to a handler here or in ``stream_error`` / ``stream_tool_call``.
"""
import asyncio
import time

from app.agents.turn_loop.state import BREAK, RETURN
from app.agents.turn_loop.stream_error import handle_stream_error
from app.agents.turn_loop.stream_tool_call import begin_tool_call, complete_tool_call
from app.providers.base import (
    ErrorEvent, PassbackBlock, ProcessingEvent, StreamEnd, TextDelta,
    ThinkingBlock, ThinkingDelta, ToolUseEnd, ToolUseInput, ToolUseStart,
    UsageEvent)
from app.streaming_tool_executor import logger


async def consume_stream(executor, turn):
    """Read the provider's events for one model call: text, thinking, tool calls as they
    complete, and the end of the message."""
    async for stream_event in turn._provider_stream:
        turn.event_count += 1

        # --- Periodic feedback check during streaming ---
        # Without this, an interrupt sent while the model is
        # streaming text wouldn't take effect until
        # message_stop, which can be minutes later.
        _now = time.time()
        if (turn.event_count % 50 == 0 or _now - turn._last_feedback_check_time > 2.0):
            turn._last_feedback_check_time = _now
            await asyncio.sleep(0)  # let monitor deposit
            # PEEK — do not drain.  Non-stop feedback must stay
            # in _pending_feedback for the iteration-boundary
            # drain points to inject with proper conversation
            # framing.  The old drain-and-re-append cycled every
            # pending item through the list every 2 seconds,
            # scrambling arrival order against newly arriving
            # items and racing the other drain points.
            _stop_text = turn._inbox.pending_stop_notice()
            if _stop_text:
                yield turn.track_yield({'type': 'text', 'content': _stop_text})
                yield turn.track_yield({'type': 'stream_end'})
                turn._inbox.stop()
                await turn._prestart.discard()
                turn.flow = RETURN
                return
            if turn._pending_feedback:
                logger.debug(f"🔄 MID_STREAM_FEEDBACK: {len(turn._pending_feedback)} message(s) pending, will inject at next drain point")

        # --- Usage tracking ---
        if isinstance(stream_event, UsageEvent):
            executor._handle_usage_event(
                stream_event, turn.iteration_usage, turn.iteration,
                turn.conversation_id, turn.conversation, turn.system_content,
                turn.throttle_state,
            )
            continue  # UsageEvent fully handled, next stream_event

        # --- Convert StreamEvent to legacy chunk dict ---
        # Processing heartbeat — forward to frontend so it can
        # show a 'thinking' spinner instead of a stall error.
        if isinstance(stream_event, ProcessingEvent):
            yield turn.track_yield({
                'type': 'processing',
                'phase': stream_event.phase,
                'elapsed_seconds': stream_event.elapsed_seconds,
                'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms"
            })
            continue

        # First event that is neither usage nor a heartbeat: the
        # response has begun.  A refusal reports how long it had
        # been streaming, not how long the first byte took.
        if turn._first_content_at is None:
            turn._first_content_at = time.time()

        # One handler per kind of provider event.
        if isinstance(stream_event, TextDelta):
            from app.mcp.response_validator import sanitize_text as _sanitize
            _clean = _sanitize(stream_event.content) if stream_event.content else ''
            if turn.first_text_block_index is None and stream_event.content:
                # Where the merged text belongs when the assistant
                # turn is rebuilt in original block order.
                turn.first_text_block_index = stream_event.index
            turn.flow = None
            async for _event in handle_text_delta(executor, turn, _clean, stream_event.index):
                yield _event
            if turn.flow is BREAK:
                break
        elif isinstance(stream_event, ToolUseStart):
            async for _event in begin_tool_call(executor, turn, stream_event):
                yield _event
        elif isinstance(stream_event, ToolUseInput):
            append_tool_input(turn, stream_event)
        elif isinstance(stream_event, ToolUseEnd):
            async for _event in complete_tool_call(executor, turn, stream_event.index):
                yield _event
        elif isinstance(stream_event, ThinkingDelta):
            # "quiet": backends with a server-side display knob
            # already send nothing; the OpenAI-compatible providers
            # stream raw chain of thought with no such knob, so
            # this drop is the only way to honour the tier there.
            # Billing is unaffected; passback (ThinkingBlock) is
            # untouched.
            from app.utils.thinking_options import suppress_thinking_deltas
            if (turn.provider_config.thinking is not None
                    and suppress_thinking_deltas(turn.provider_config.thinking.display)):
                continue
            async for _event in show_thinking_delta(turn, stream_event.content):
                yield _event
        elif isinstance(stream_event, PassbackBlock):
            turn.passback_blocks.append({**stream_event.block, '_index': stream_event.index})
        elif isinstance(stream_event, ThinkingBlock):
            collect_thinking_block(turn, stream_event)
        elif isinstance(stream_event, ErrorEvent):
            turn.flow = None
            async for _event in handle_stream_error(executor, turn, stream_event):
                yield _event
            if turn.flow is BREAK:
                break
        elif isinstance(stream_event, StreamEnd):
            # A completed call ends this fault episode. Unrelated
            # failures later in the turn get a fresh retry budget;
            # consecutive failures still exhaust the same limit.
            turn.throttle_state['retry_count'] = 0
            turn.throttle_state['auth_waits'] = 0
            async for _event in end_message(executor, turn, stream_event):
                yield _event
            break     # nothing after the end of the message is read
        else:
            logger.info(
                f"🔍 UNHANDLED_EVENT: {type(stream_event).__name__} "
                f"— {str(stream_event)[:150]}"
            )


def collect_thinking_block(turn, stream_event):
    """A finished reasoning block: kept to be echoed back on the assistant turn, never shown."""
    if stream_event.block_type == 'reasoning_content':
        # Flat OpenAI-compatible reasoning (ds4/DeepSeek,
        # z.ai GLM) — NOT a signed Anthropic block. Kept in
        # its own accumulator and echoed as a top-level
        # reasoning_content string on the assistant turn,
        # never mixed into the content-block array below.
        turn.reasoning_content_text += stream_event.content or ''
        return
    # Completed reasoning block — collected for passback,
    # never turned into a display chunk (ThinkingDelta
    # already streamed the visible text).  Kept in arrival
    # order so the echoed turn matches the block order the
    # model actually produced.
    # '_index' records the block's position in the original
    # response so the echoed turn can interleave thinking
    # with tool_use exactly as the model emitted it; the
    # provider strips it before the block goes to the API.
    turn.completed_thinking_blocks.append(
        {'type': 'redacted_thinking',
         'data': stream_event.data or '',
         '_index': stream_event.index}
        if stream_event.block_type == 'redacted_thinking'
        else {'type': 'thinking',
              'thinking': stream_event.content,
              'signature': stream_event.signature,
              '_index': stream_event.index}
    )
    return


async def handle_text_delta(executor, turn, text, index):
    """A piece of the answer's text (already sanitised), from content block ``index``."""
    # A piece of a tool call the batch will skip (a duplicate).
    if index in turn.skipped_tools:
        return
    # Process text delta via extracted helper
    from app.text_delta_processor import process_text_delta

    # Streaming repetition suppression: if we already
    # detected a degenerate loop, drop further text.
    # It is NOT appended to assistant_text: that is the
    # model's own record of this turn, and it must match
    # what the user was shown. Appending it made the
    # model believe its answer was complete while the
    # user's copy was truncated, so a later "you were
    # cut off" continuation contradicted what it saw.
    if executor._repetition_suppressed:
        return

    # Close the open thinking block when the model
    # transitions to answer text.  Explicit rather than
    # inferred by the frontend: a block must collapse
    # the moment ITS reasoning is done, not when the
    # whole turn ends.
    if turn.thinking_tag_opened:
        turn.thinking_tag_opened = False
        yield turn.track_yield({
            'type': 'thinking',
            'done': True,
            'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms",
        })
    turn._td_state.assistant_text = turn.assistant_text
    # Which content block this text belongs to —
    # recorded so per-block text segments can be
    # rebuilt for thinking passback (multi-text
    # adaptive-thinking turns).
    if index is not None:
        turn._td_state.current_block_index = index
    _td_events = process_text_delta(executor, text, turn._td_state)
    for _td_evt in _td_events:
        # Fake tool-call dispatch: the text-delta
        # processor detected a complete fake fence
        # block.  Execute it via the real tool
        # mechanism instead of letting the synthetic
        # display leak to the frontend.
        if _td_evt.get('type') == 'fake_tool_detected':
            _ft_name = _td_evt.get('tool_name')
            _ft_cmd = _td_evt.get('command', '')
            # Generate the fake_id ourselves so the
            # display, result, and all_tool_calls
            # entry all reference the same ID.
            _ft_id = f'fake_{len(turn.tool_results)}'
            logger.info(
                "🔧 FAKE_TOOL_DISPATCH: tool=%r "
                "normalized=%r cmd_len=%d id=%s",
                _ft_name,
                _td_evt.get('normalized_tool_name'),
                len(_ft_cmd), _ft_id,
            )
            try:
                _ft_display, _ft_result = await executor._execute_fake_tool(
                    _ft_name, _ft_cmd, turn.assistant_text,
                    turn.tool_results, turn.mcp_manager, tool_id=_ft_id,
                )
            except Exception as _ft_err:  # noqa: BLE001
                logger.error(
                    "🔧 FAKE_TOOL_EXEC_ERROR: %s",
                    _ft_err, exc_info=True,
                )
                _ft_display = None
                _ft_result = None
            if _ft_display:
                # Atomically append to BOTH lists.
                # An off-by-one mismatch (tool_results
                # has an entry but all_tool_calls
                # doesn't) silently corrupts the
                # assistant message — the orphan
                # filter strips the matched call from
                # all_tool_calls, the unmatched result
                # has no corresponding tool_use block,
                # and Bedrock receives a malformed
                # message that can hang the request.
                turn.tool_results.append({
                    'tool_id': _ft_id,
                    'tool_name': _ft_name,
                    'result': _ft_result,
                })
                turn.all_tool_calls.append({
                    'id': _ft_id,
                    'name': _ft_name,
                    'args': {'command': _ft_cmd},
                })
                turn.tools_executed_this_iteration = True
                # Emit synthetic tool_start so the
                # frontend gets a unique marker per
                # fake call — without this, multiple
                # fake_displays overwrite each other
                # in the rendered output (the
                # "rewinding" symptom).
                yield turn.track_yield({
                    'type': 'tool_start',
                    'tool_id': _ft_id,
                    'tool_name': _ft_name,
                    'tool_input': {'command': _ft_cmd},
                })
                yield turn.track_yield(_ft_display)
            continue
        yield turn.track_yield(_td_evt)
    # Sync mutable state back to local vars
    turn.assistant_text = turn._td_state.assistant_text
    turn.viz_buffer = turn._td_state.viz_buffer
    in_viz_block = turn._td_state.in_viz_block
    if turn._td_state.hallucination_detected:
        turn.hallucination_this_iteration = True
        turn.parrot_match_this_iteration = turn._td_state.parrot_match
        turn.flow = BREAK
        return

    # Check for autoregressive degeneration in real time.
    # The guard is fed the RAW delta and tracks fences
    # itself; text inside any fenced block is ignored.
    #
    # Gating on code_block_tracker was unreliable: the
    # tracker sees text only after the content optimizer
    # and viz buffering release it, which can be a whole
    # fence at once, so it reported in_block False for a
    # body that was streaming. The guard then read a
    # chart gallery's repeated JSON as prose and cut it
    # on the third copy (and earlier, a diff mid-line).
    #
    # On a loop, stop the provider stream rather than
    # draining it silently: the model stops generating
    # text nobody sees, and the turn ends with a notice.
    _rep_hit = executor._repetition_guard.feed(text)
    if _rep_hit:
        executor._repetition_suppressed = True
        turn._provider_stream.request_stop()
        logger.info(
            f"✂️ STREAM_REPETITION: loop detected, closing "
            f"provider stream: {_rep_hit[:80]}")


def append_tool_input(turn, event):
    """A piece of a tool call's arguments: added to that call's record."""
    if event.index in turn.skipped_tools:
        return
    # Find tool by index
    tool_id = None
    for tid, tdata in turn.active_tools.items():
        if tdata.get('index') == event.index:
            tool_id = tid
            break
    if tool_id:
        turn.active_tools[tool_id]['partial_json'] += event.partial_json or ''
        logger.debug(f"🔍 JSON_DELTA: Tool {tool_id} received delta: '{event.partial_json or ''}'")


async def show_thinking_delta(turn, content):
    """A piece of visible thinking."""
    # Native thinking events (Claude adaptive/extended
    # thinking, DeepSeek R1 reasoning).
    #
    # Emitted as its OWN chunk type, never mixed into
    # the text stream.  The previous form wrapped it in
    # tags and appended it to assistant_text -- the
    # variable the assistant turn is rebuilt from -- so
    # each later iteration re-read the model's own
    # chain-of-thought as ordinary prose, billed again
    # as input tokens every turn.
    #
    # No index in the payload: the frontend assigns one
    # by array position, so marker and content cannot
    # desync.
    if content:
        turn.thinking_tag_opened = True
        # Native channel confirmed for this iteration;
        # the inline tag scanner stands down (see
        # TextDeltaState.native_thinking_seen).
        turn._td_state.native_thinking_seen = True
        yield turn.track_yield({
            'type': 'thinking',
            'content': content,
            'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms",
        })


async def end_message(executor, turn, event):
    """The model call ended: flush what is buffered and record why it stopped."""
    # Drain the inline scanner's carry before the
    # handler runs: a stream ending mid-tag, or right
    # after a deferred opener, would otherwise lose it.
    from app.text_delta_processor import flush_inline_thinking
    _fl_events, _fl_text = flush_inline_thinking(
        turn._td_state.inline_thinking,
        f"{int((time.time() - turn.iteration_start_time) * 1000)}ms",
    )
    for _fl_evt in _fl_events:
        yield turn.track_yield(_fl_evt)
    if _fl_text:
        turn.assistant_text += _fl_text
        turn._td_state.assistant_text = turn.assistant_text
        yield turn.track_yield({'type': 'text', 'content': _fl_text})
    # Delegate to extracted handler (Phase 5d)
    from app.message_stop_handler import handle_message_stop, MessageStopState
    _ms_state = MessageStopState(
        assistant_text=turn.assistant_text,
        viz_buffer=turn.viz_buffer,
        content_buffer=turn.content_buffer,
        # OR in the inline scanner's flag so an
        # unclosed inline block is force-closed too.
        # Merged only HERE: the close-on-text check
        # earlier in this loop runs BEFORE
        # process_text_delta, so merging during the
        # stream would close the block on the next
        # delta of its own content.
        thinking_tag_opened=(
            turn.thinking_tag_opened
            or turn._td_state.inline_thinking.open),
    )
    async for _ms_evt in handle_message_stop(
        executor=executor,
        state=_ms_state,
        chunk={'type': 'message_stop', 'stop_reason': event.stop_reason,
               'stop_category': event.stop_category,
               'stop_explanation': event.stop_explanation},
        code_block_tracker=turn.code_block_tracker,
        conversation=turn.conversation,
        system_content=turn.system_content,
        mcp_manager=turn.mcp_manager,
        iteration_start_time=turn.iteration_start_time,
        conversation_id=turn.conversation_id,
        iteration_usage=turn.iteration_usage,
        iteration=turn.iteration,
        track_yield=turn.track_yield,
    ):
        yield _ms_evt
    # Sync mutable state back
    turn.assistant_text = _ms_state.assistant_text
    turn.last_stop_reason = _ms_state.last_stop_reason
    turn.last_stop_category = _ms_state.last_stop_category
    turn.last_stop_explanation = _ms_state.last_stop_explanation
    turn.continuation_happened = _ms_state.continuation_happened
    turn.thinking_tag_opened = _ms_state.thinking_tag_opened
