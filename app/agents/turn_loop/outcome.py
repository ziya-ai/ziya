"""What happens after a model call: go round again, wait, recover, or end the turn.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Each function here is one phase: it reads and writes the turn's ``TurnState``.
"""
import asyncio
import time

from app.agents.turn_loop.feedback import stop_notice
from app.agents.turn_loop.state import BREAK, CONTINUE, RETURN
from app.streaming_tool_executor import logger
from app.utils import apply_ledger as _apply_ledger
from app.utils.feedback_directives import delivered_feedback_ids
from app.utils.research_gate import at_turn_end as research_gate_at_turn_end
from app.utils.research_offer import RESEARCH_OFFER_CONTINUE_NOTE, judge_research_offer


async def retry_after_hallucination(executor, turn):
    """The model wrote tool output it did not get from a tool: correct it and retry,
    up to three times."""

    # Handle hallucination recovery — retry with corrective feedback
    if turn.hallucination_this_iteration:
        turn.hallucination_retries += 1
        if turn.hallucination_retries >= 3:
            logger.error("🚨 HALLUCINATION: Max retries reached, ending stream")
            # Before giving up on this turn, check for feedback that
            # arrived while retries were exhausting — this break was
            # previously the only turn-ending path with no feedback
            # check at all (see ASR: feedback loss investigation).
            await asyncio.sleep(0)
            _halluc_items = [
                fb for fb in turn._drain_pending_feedback()
                if fb['type'] == 'feedback'
            ]
            if not _halluc_items:
                _halluc_items = [
                    fb for fb in await turn._poll_for_feedback(executor._FEEDBACK_GRACE_SECONDS)
                    if fb['type'] == 'feedback'
                ]
            _halluc_fb = [fb.get('message', '') for fb in _halluc_items]
            if _halluc_fb:
                _combined_halluc_fb = ' '.join(_halluc_fb)
                logger.info(f"🔄 PRE-END FEEDBACK (hallucination path): Processing {len(_halluc_fb)} feedback message(s) before stream end")
                # Already appended when the iteration ended; a
                # second copy replays the response twice.
                if turn.assistant_text.strip() and not executor._assistant_text_in_conversation(
                        turn.assistant_text, turn.conversation):
                    turn.conversation.append({"role": "assistant", "content": turn.assistant_text})
                turn.conversation.append({"role": "user", "content": f"[User feedback]: {_combined_halluc_fb}"})
                yield turn.track_yield({
                    'type': 'text',
                    'content': f"\n\n**📝 Feedback received:** {_combined_halluc_fb}\n\n"
                })
                yield turn.track_yield({'type': 'feedback_delivered', 'message': _combined_halluc_fb[:80], 'feedback_ids': delivered_feedback_ids(_halluc_items)})
                turn.hallucination_retries = 0
                turn.flow = CONTINUE
                return
            yield turn.track_yield({
                'type': 'text',
                'content': '\n\n⚠️ Model repeatedly fabricated tool output after 3 attempts. Ending response.\n\n'
            })
            yield {'type': 'stream_end'}
            turn.flow = BREAK
            return
        if turn.parrot_match_this_iteration:
            turn.conversation.append(
                executor._build_parrot_corrective_message(
                    turn.parrot_match_this_iteration
                )
            )
            logger.info(
                f"🔄 HALLUCINATION_RETRY: Attempt {turn.hallucination_retries}/3, "
                f"parrot-specific corrective (tool={turn.parrot_match_this_iteration.get('tool_name')}, "
                f"shingle_overlap={turn.parrot_match_this_iteration.get('shingle_overlap')}, "
                f"line_matches={turn.parrot_match_this_iteration.get('line_matches')})"
            )
        else:
            turn.conversation.append({
                "role": "user",
                "content": "STOP. You just tried to fabricate tool output in your text instead of using the tool calling API. "
                           "Do NOT generate fake tool results, shell prompts, or simulated command output. "
                           "If you need to run a command, use the run_shell_command tool properly. "
                           "Continue your response normally without fabricating any tool output."
            })
            turn.conversation.append(
                executor._build_tool_reinforcement_message()
            )
            logger.info(
                f"🔄 HALLUCINATION_RETRY: Attempt {turn.hallucination_retries}/3, "
                "generic fabrication corrective (no parrot_match)"
            )
        turn.flow = CONTINUE
        return


async def after_tools(executor, turn):
    """Tools ran: reset the stall counters, deliver feedback, and go round again."""
    # The same call kept returning results it had already returned
    # (app/utils/repeated_calls.py): end the turn before the next model call.
    if turn._repeat_stop:
        from app.utils.repeated_calls import STOP_REASON, stop_text
        _rs = turn._repeat_stop
        yield turn.track_yield({'type': 'text',
                                'content': stop_text(_rs['label'], _rs['calls'], _rs['stale'])})
        yield {'type': 'stream_end', 'reason': STOP_REASON, 'detail': dict(_rs)}
        turn.flow = BREAK
        return
    # Tools ran this iteration → progress signal for the
    # intent-stall counter. The next intent-continue (if any)
    # resets intent_stalls instead of counting toward the
    # narration-loop cap, so genuine intent→work→intent→work
    # is unbounded while intent→intent→intent gives up.
    turn.tools_since_intent_continue = True
    # Same reset-on-progress for the text-only / empty-after-
    # tools grace budget.  A nudge that led to real tool work
    # was a successful recovery, not a strike against the
    # stream; the next empty completion gets a fresh cap.
    turn.textonly_grace_used = 0
    # Same for the oversized-output correction, but only when
    # the tools ran cleanly: an INCOMPLETE_JSON round also sets
    # tools_executed, and counting a truncated call as progress
    # would let cap-hit → truncated call → cap-hit loop.
    if turn.empty_tool_calls_this_iteration == 0:
        turn.oversized_output_used = 0
    # Warn about consecutive empty tool calls but don't break
    if turn.consecutive_empty_tool_calls >= 5:
        logger.warning(f"🔍 EMPTY_TOOL_WARNING: {turn.consecutive_empty_tool_calls} consecutive empty tool calls detected")
        # Add a message to guide the model to respond without tools
        turn.conversation.append({
            "role": "user",
            "content": "Please provide your response based on the information available. Do not attempt to use tools."
        })
    elif turn.consecutive_empty_tool_calls >= 3:
        logger.warning(f"🔍 EMPTY_TOOL_WARNING: {turn.consecutive_empty_tool_calls} consecutive empty tool calls detected, adding delay")
        # Add a small delay to slow down the loop
        await asyncio.sleep(0.5)
                    
    # Reset consecutive counter if we had successful tool calls
    if turn.empty_tool_calls_this_iteration == 0:
        turn.consecutive_empty_tool_calls = 0
                    
    # Drain any feedback that arrived during model streaming or
    # tool execution in this iteration.  Without this, feedback
    # sits in _pending_feedback until the next iteration's drain,
    # and the event-loop starvation bug at iteration boundaries
    # can cause it to be missed entirely.
    await asyncio.sleep(0)
    for fb in turn._drain_pending_feedback():
        _stop_text = stop_notice(fb)
        if _stop_text:
            yield turn.track_yield({'type': 'text', 'content': _stop_text})
            yield turn.track_yield({'type': 'stream_end'})
            turn._inbox.stop()
            turn.flow = RETURN
            return
        fb_msg = fb.get('message', '')
        # Ensure assistant's response is in conversation before
        # injecting the feedback user message.  The tool-results
        # path above already appended tool_result messages, but
        # assistant_text (the model's prose) may not be there yet.
        if turn.assistant_text.strip() and not executor._assistant_text_in_conversation(
                turn.assistant_text, turn.conversation):
            turn.conversation.append({"role": "assistant", "content": turn.assistant_text})
        logger.info(f"🔄 FEEDBACK_PRE_CONTINUE: Injecting feedback before next iteration: {fb_msg[:60]}")
        turn.conversation.append({"role": "user", "content": f"[User feedback]: {fb_msg}"})
        yield turn.track_yield({'type': 'text', 'content': f"\n\n**📝 Feedback received:** {fb_msg}\n\n"})
        yield turn.track_yield({'type': 'feedback_delivered', 'message': fb_msg[:80], 'feedback_ids': delivered_feedback_ids(fb)})

    logger.debug(f"🔍 CONTINUING_ROUND: Tool results added, model will continue in same stream (round {turn.iteration + 1})")
    # Yield heartbeat to flush stream before next iteration
    # Notify frontend that we're waiting for the next model response
    yield {
        'type': 'processing_state',
        'state': 'awaiting_model_response',
        'iteration': turn.iteration + 1,
    }
    yield {'type': 'iteration_continue', 'iteration': turn.iteration + 1}
    turn.flow = CONTINUE  # Immediately start next iteration
    return


async def wait_for_diff_apply(executor, turn):
    """A reply that ends with diffs waits for them to be applied before the turn ends."""
    # Diff-apply hold: a clean end with closed diff fences does
    # not end the turn.  Wait (no model call, no timer) until
    # every diffed file has an apply result, any apply comes back
    # partial/failed, or the user sends a message; then resume
    # the same chain with the per-file outcome.
    if (turn._dw_since is not None and turn.assistant_text.strip()
            and turn.last_stop_reason in ('end_turn', 'stop', 'stop_sequence')
            and not turn.code_block_tracker.get('in_block')):
        _dw_segs = []
        _dw_prev = turn._dw_conv_start
        for _dw_b in turn._dw_bounds:
            _dw_segs.append(_apply_ledger.turn_text(turn.conversation[_dw_prev:_dw_b]))
            _dw_prev = _dw_b
        _dw_segs.append(_apply_ledger.turn_text(turn.conversation[_dw_prev:], turn.assistant_text))
        _dw_turn = _apply_ledger.expected_for_turn(_dw_segs)
        _dw_expected = _dw_turn["expected"]
        # Diffs written before this turn (or before the last
        # completed wait), and diffs this turn has since
        # revised: applying one of those is not an apply of
        # the diff being waited on, even for the same file.
        _dw_foreign = (_apply_ledger.keys_in(turn.conversation[:turn._dw_conv_start])
                       | _dw_turn["superseded"])
        # An answer to a reply that adds no diffs, with
        # nothing left unapplied, ends the turn.
        if (_dw_expected and turn._dw_bounds
                and not _apply_ledger.expected_from_text(_dw_segs[-1])["expected"]
                and _apply_ledger.wait_state(
                    turn.conversation_id, _dw_expected, turn._dw_since, _dw_foreign)["complete"]):
            _dw_expected = []
        # A conversation that has been handed off does not
        # wait either: its applies are reported to the
        # continuation (apply_ledger.hand_off).
        if _dw_expected and _apply_ledger.handed_off_to(turn.conversation_id):
            _dw_expected = []
        # A server-started turn with no browser attached does
        # not wait: the diffs stay for whoever opens it.
        if _dw_expected:
            from app.agents import chat_turn_relay as _dw_relay
            if not _dw_relay.has_viewer(turn.conversation_id):
                _dw_expected = []
        if _dw_expected:
            _dw_outcome = None
            _dw_end = 'cancelled'
            _dw_last = None
            _dw_chip = {}
            _dw_state = {}
            _dw_beat = time.time()
            # One id per hold.  The browser saves the response
            # so far as a message under it when the hold starts.
            import uuid as _dw_uuid
            _dw_segment = str(_dw_uuid.uuid4())
            logger.info(
                "⧗ DIFF_WAIT: holding turn for %d file(s): %s",
                len(_dw_expected), [e['path'] for e in _dw_expected])
            while True:
                _dw_state = _apply_ledger.wait_state(
                    turn.conversation_id, _dw_expected, turn._dw_since, _dw_foreign)
                _dw_chip = _apply_ledger.chip_view(_dw_state)
                if _dw_chip != _dw_last:
                    _dw_last = _dw_chip
                    yield {'type': 'diff_wait', 'state': 'waiting',
                           'segment_id': _dw_segment, **_dw_chip}
                if _dw_state['failed']:
                    _dw_outcome = 'failed'
                    break
                if _dw_state['complete']:
                    _dw_outcome = 'complete'
                    break
                if turn._pending_feedback:
                    _dw_outcome = 'feedback'
                    break
                if turn.cancel_event is not None and turn.cancel_event.is_set():
                    break
                if not _dw_relay.has_viewer(turn.conversation_id):
                    break
                # Handed off while waiting: the turn ends here
                # and the model is not resumed in a conversation
                # the user has left.  What is applied from now
                # on is reported to the continuation.
                if _apply_ledger.handed_off_to(turn.conversation_id):
                    _dw_end = 'handed_off'
                    break
                # Keeps the SSE connection observably alive so a
                # closed browser tab tears the generator down.
                if time.time() - _dw_beat > 15:
                    _dw_beat = time.time()
                    yield {'type': 'heartbeat', 'heartbeat': True}
                await asyncio.sleep(0.5)
            logger.info("⧗ DIFF_WAIT: ended (%s)", _dw_outcome or _dw_end)
            yield {'type': 'diff_wait', 'state': 'done',
                   'outcome': _dw_outcome or _dw_end,
                   'segment_id': _dw_segment, **_dw_chip}
            if _dw_outcome:
                # Handed to the model below (or with the feedback that
                # ended the wait); the next turn must not repeat them.
                _apply_ledger.mark_state_reported(turn.conversation_id, _dw_state)
            if _dw_outcome in ('complete', 'failed'):
                # The response is usually already the last
                # message (appended on the way here); a second
                # copy would replay it twice.
                if turn.assistant_text.strip() and not (
                        turn.conversation and turn.conversation[-1].get('role') == 'assistant'):
                    turn.conversation.append({"role": "assistant", "content": turn.assistant_text})
                turn.conversation.append({
                    "role": "user",
                    "content": _apply_ledger.format_report(_dw_state, _dw_outcome),
                })
                turn._dw_conv_start = len(turn.conversation)
                turn._dw_since = _apply_ledger.current_seq()
                turn._dw_bounds = []
                yield turn.track_yield({
                    'type': 'text',
                    'content': ("\n\n**✅ All diffs applied — continuing.**\n\n"
                                if _dw_outcome == 'complete' else
                                "\n\n**⚠️ An apply did not succeed cleanly — reporting it.**\n\n"),
                })
                # The notice is text, which the client takes as
                # the model streaming (state -> idle); restore
                # the waiting-for-model spinner for the resume.
                yield {
                    'type': 'processing_state',
                    'state': 'awaiting_model_response',
                    'iteration': turn.iteration + 1,
                }
                turn.flow = CONTINUE
                return
            if _dw_outcome == 'feedback':
                turn._dw_note = _apply_ledger.format_report(_dw_state, 'feedback')


async def deliver_pre_end_feedback(executor, turn):
    """Feedback that arrived while the model was finishing is delivered instead of lost."""
    # Check for pending feedback without blocking.
    # The feedback monitor runs continuously so any messages
    # already received are in _pending_feedback right now.
    # Yield to event loop first so the monitor can deposit
    # items that are in the asyncio Queue but haven't been
    # transferred to _pending_feedback yet.
    await asyncio.sleep(0)
    _pre_end_items = [
        fb for fb in turn._drain_pending_feedback()
        if fb['type'] == 'feedback'
    ]

    # Second-chance drain: if feedback was in-flight (e.g. the
    # monitor was mid-await when we yielded above, or the
    # WebSocket→queue→monitor round trip is delayed by event-
    # loop contention or memory pressure), poll for up to the
    # configured grace window before committing to a break
    # decision — a single fixed short sleep silently stranded
    # feedback that arrived a beat late (see ASR: feedback
    # loss investigation).
    if not _pre_end_items:
        _pre_end_items = [
            fb for fb in await turn._poll_for_feedback(executor._FEEDBACK_GRACE_SECONDS)
            if fb['type'] == 'feedback'
        ]
    pending_feedback_before_end = [fb.get('message', '') for fb in _pre_end_items]
                    
    # If we found pending feedback, deliver it before ending
    if pending_feedback_before_end:
        combined_feedback = ' '.join(pending_feedback_before_end)
        logger.info(f"🔄 PRE-END FEEDBACK: Processing {len(pending_feedback_before_end)} feedback message(s) before stream end")
                        
        # The model just produced assistant_text in this iteration.
        # We must add it to the conversation BEFORE the feedback
        # so the model knows what it said and can respond to the
        # feedback in context.  Without this, two consecutive user
        # messages appear and the model loses its own output.
        # It is usually already the last message (appended when
        # the iteration ended); a second copy replays the
        # response twice and doubles the diff-apply hold's count.
        if turn.assistant_text.strip() and not (
                turn.conversation and turn.conversation[-1].get('role') == 'assistant'):
            turn.conversation.append({"role": "assistant", "content": turn.assistant_text})

        # Add feedback to conversation
        turn.conversation.append({
            "role": "user",
            # A diff-apply wait ended by this message hands the
            # model what was applied before the user replied.
            "content": ((turn._dw_note + "\n\n") if turn._dw_note else "")
                       + f"[User feedback]: {combined_feedback}"
        })
        turn._dw_note = None
        turn._dw_bounds.append(len(turn.conversation))
                        
        # Notify user
        yield turn.track_yield({
            'type': 'text',
            'content': f"\n\n**📝 Feedback received:** {combined_feedback}\n\n",
            'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms"
        })
        yield turn.track_yield({
            'type': 'feedback_delivered',
            'message': combined_feedback[:80],
            'feedback_ids': delivered_feedback_ids(_pre_end_items),
        })
        # Same as the diff-wait resume: the feedback notice
        # cleared the spinner; the model call is next.
        yield {
            'type': 'processing_state',
            'state': 'awaiting_model_response',
            'iteration': turn.iteration + 1,
        }
                        
        # Continue to next iteration so model can respond
        logger.debug(f"🔄 PRE-END FEEDBACK: Continuing to next iteration to process feedback")
        turn.flow = CONTINUE
        return


def continue_announced_intent(executor, turn, _verdict, _reason, _probe, _assistant_turn_pending):
    """Send the model a continue for the work it announced, bounded by the intent-stall budget."""
    if _verdict == 'inject_intent_continue':
        # Reset-on-progress: if tools ran since the last
        # intent-continue, this is genuine intent→work→intent
        # (reset the stall counter); otherwise it's a
        # consecutive no-progress intent (count it toward the
        # cap). Clear the progress flag for the next round.
        if turn.tools_since_intent_continue:
            turn.intent_stalls = 0
        else:
            turn.intent_stalls += 1
        turn.tools_since_intent_continue = False
        logger.info(
            f"🔄 NO_PREFILL_INTENT_CONTINUE: non-prefill model announced "
            f"intent on clean stop; injecting follow-through prompt "
            f"(iteration={turn.iteration}, intent_stalls={turn.intent_stalls}/"
            f"{executor._INTENT_CONTINUE_STALL_CAP})"
        )
        if _assistant_turn_pending:
            turn.conversation.append({"role": "assistant", "content": turn.assistant_text})
        turn.conversation.append({
            "role": "user",
            "content": (
                RESEARCH_OFFER_CONTINUE_NOTE
                if _reason == 'no_prefill_offer_continue' else
                "[System: You described an action you intend to take but have not taken it yet. Proceed now — either call the tool you described, or if no action is actually needed, give your final answer.]"
            ),
        })
        turn.flow = CONTINUE
        return


def continue_open_block(executor, turn, _verdict, _reason, _probe, _assistant_turn_pending):
    """The reply ended inside an open fence: continue it, unless the same open block has stalled too often."""
    if _verdict == 'block_continue':
        # Non-prefill model cut off mid-code-block on a clean
        # stop. Reset the stall counter on PROGRESS (new fence
        # transitions since the last block_continue round, OR
        # a large round) so genuine multi-round completion is
        # unbounded; otherwise count it as a stall. The decider
        # already enforced the cap, so reaching here means we
        # continue this round.
        _now_transitions = turn.code_block_tracker.get('fence_transitions', 0)
        _made_progress = (
            _now_transitions > turn.prev_fence_transitions
            or len(turn.assistant_text) >= turn._BLOCK_CONTINUE_BIG_OUTPUT
        )
        if _made_progress:
            turn.block_continue_stalls = 0
        else:
            turn.block_continue_stalls += 1
        turn.prev_fence_transitions = _now_transitions
        logger.info(
            f"🔄 NO_PREFILL_BLOCK_CONTINUE: open fence on clean stop; "
            f"injecting block-completion prompt (iteration={turn.iteration}, "
            f"progress={_made_progress}, stalls={turn.block_continue_stalls}/"
            f"{executor._BLOCK_CONTINUE_STALL_CAP}, transitions={_now_transitions})"
        )
        if _assistant_turn_pending:
            turn.conversation.append({"role": "assistant", "content": turn.assistant_text})
        turn.conversation.append({
            "role": "user",
            "content": "[System: Your previous response was cut off in the middle of a code block. Continue exactly where you left off and finish the code block — do not restart it.]"
        })
        turn.flow = CONTINUE
        return


async def end_with_text(executor, turn, _verdict, _reason, _probe, _assistant_turn_pending):
    """The turn ends with text: the closing notice for its reason (repetition stop, no prefill, plain end) and stream_end."""
    if _reason == 'repetition_stopped':
        from app.utils.repetition_guard import REPETITION_NOTICE
        logger.info(
            f"✂️ STREAM_REPETITION: turn ended after loop "
            f"(iteration={turn.iteration}, stop_reason={turn.last_stop_reason})"
        )
        yield turn.track_yield({'type': 'text', 'content': REPETITION_NOTICE})
    elif _reason == 'no_prefill_end':
        logger.info(
            f"🛑 NO_PREFILL_END: Model doesn't support prefill, ending stream "
            f"after text-only response (continuation={turn.continuation_happened}, "
            f"stop_reason={turn.last_stop_reason})"
        )
    elif _reason == 'stream_end':
        logger.info(
            f"\n📊 Final stream metrics: "
            f"events={turn.stream_metrics['events_sent']}, "
            f"bytes={turn.stream_metrics['bytes_sent']}, "
            f"avg_size={turn.stream_metrics['bytes_sent']/max(turn.stream_metrics['events_sent'],1):.2f}, "
            f"min={min(turn.stream_metrics['chunk_sizes']) if turn.stream_metrics['chunk_sizes'] else 0}, "
            f"max={max(turn.stream_metrics['chunk_sizes']) if turn.stream_metrics['chunk_sizes'] else 0}, "
            f"duration={time.time()-turn.stream_metrics['start_time']:.2f}s\n"
        )
    else:
        logger.debug(f"🔍 STREAM_END ({_reason}): ending stream (iteration={turn.iteration})")


async def finish_with_text(executor, turn):
    """No tools, and the model wrote text: end the turn, or continue it when the text
    was cut off, announced work it did not do, or left a block open."""
    # Delegate the text-present continue-vs-end decision to
    # the pure _decide_no_tool_outcome decider (characterized
    # by tests/test_decide_no_tool_outcome.py). The caller
    # owns all side effects below based on the verdict.
    supports_prefill = executor.model_config.get('supports_assistant_prefill', True)
    # The incremental tracker's in_block is built from
    # chunk boundaries, out-of-band flushes and a
    # partial-line rewind, and has reported an open
    # fence on complete responses more than once
    # (2026-10-17 viz-flush seam; 2026-10-19 a closed
    # mermaid block reported open with transitions=1 on
    # claude).  The decision below is about the COMPLETE
    # text, so take the verdict from a single pass over
    # it and log the divergence with the incremental
    # state so the next case is attributable.
    _incr_open = bool(turn.code_block_tracker.get('in_block'))
    _full_open = executor._fence_open_in_full_text(turn.assistant_text)
    if _incr_open != _full_open:
        _fence_lines = [
            (_ln, _l.rstrip()[:40])
            for _ln, _l in enumerate(turn.assistant_text.split('\n'), 1)
            if _l.lstrip(' \t').startswith('`' * 3)
        ]
        logger.warning(
            "🔍 FENCE_STATE_DIVERGENCE: incremental tracker in_block=%s "
            "but a single pass over the complete text says %s; using "
            "the full-text verdict. tracker=%r fence_lines=%r",
            _incr_open, _full_open,
            {k: v for k, v in turn.code_block_tracker.items()
             if k != 'accumulated_content'},
            _fence_lines,
        )
    _verdict, _reason, _probe = executor._decide_no_tool_outcome(
        assistant_text=turn.assistant_text,
        supports_prefill=supports_prefill,
        tools_executed=turn.tools_executed_this_iteration,
        last_stop_reason=turn.last_stop_reason,
        iteration=turn.iteration,
        max_iterations=turn.max_iterations,
        continuation_happened=turn.continuation_happened,
        code_block_open=_full_open,
        blocked_tools=turn.blocked_tools_this_iteration,
        prev_is_tool_result=False,
        textonly_grace_used=turn.textonly_grace_used,
        empty_completion_retry_used=turn.empty_completion_retry_used,
        block_continue_stalls=turn.block_continue_stalls,
        intent_stalls=turn.intent_stalls,
        repetition_stopped=executor._repetition_suppressed,
    )
    if _probe:
        turn._grace_probe(_probe[0], says_continue=_probe[1], decider=_probe[2])

    if _verdict == 'judge_intent':
        # The decider's phrase prefilter matched on a clean,
        # tool-free, non-question turn end. Substring matching
        # cannot distinguish a genuine dangling announcement
        # from an intent phrase inside quoted/drafted content,
        # a conditional-on-the-user future, negation, or past
        # tense — so resolve with a cheap-tier judge call on
        # the response tail. Fail-closed: judge error or "no"
        # ends the turn (a wrong "end" costs one lost
        # auto-continue; a wrong "continue" costs a
        # full-context primary-model round trip).
        from app.services.intent_judge import judge_dangling_intent
        _judge_yes = await judge_dangling_intent(turn.assistant_text)
        turn._grace_probe('NO_PREFILL_INTENT',
                     says_continue=_judge_yes, decider='judge')
        logger.info(
            f"⚖️ INTENT_JUDGE: prefilter matched, judge says "
            f"{'continue' if _judge_yes else 'end'} (iteration={turn.iteration})"
        )
        if _judge_yes:
            _verdict, _reason = 'inject_intent_continue', 'no_prefill_intent_continue'
        else:
            _verdict, _reason = 'end', 'no_prefill_end'

    if _verdict == 'judge_offer':
        # Fail-closed like the intent judge: error or "no"
        # ends the turn, so an offer to post, commit or
        # apply something is never acted on unapproved.
        _offer_yes = await judge_research_offer(turn.assistant_text)
        logger.info(
            f"⚖️ RESEARCH_OFFER_JUDGE: prefilter matched, judge says "
            f"{'continue' if _offer_yes else 'end'} (iteration={turn.iteration})"
        )
        if _offer_yes:
            _verdict, _reason = 'inject_intent_continue', 'no_prefill_offer_continue'
        else:
            _verdict, _reason = 'end', 'no_prefill_end'

    # The iteration-end block above ("Add assistant response
    # to conversation") has already appended this turn's
    # text whenever assistant_text is non-empty, which is
    # a precondition of every inject branch below.  A second
    # append was being merged by the pre-send coalesce into
    # one assistant turn holding the text twice.
    _assistant_turn_pending = (
        not turn.conversation or turn.conversation[-1].get('role') != 'assistant')
    if _verdict == 'inject_max_tokens':
        logger.info(
            f"🔄 MAX_TOKENS_CONTINUE: Model hit max_tokens on non-prefill model, "
            f"injecting continuation prompt (iteration {turn.iteration})"
        )
        if _assistant_turn_pending:
            turn.conversation.append({"role": "assistant", "content": turn.assistant_text})
        turn.conversation.append({
            "role": "user",
            "content": "[System: Your previous response was cut off due to length limits. Continue exactly where you left off.]"
        })
        turn.flow = CONTINUE
        return
    turn.flow = None
    continue_announced_intent(executor, turn, _verdict, _reason, _probe, _assistant_turn_pending)
    if turn.flow is CONTINUE:
        return
    turn.flow = None
    continue_open_block(executor, turn, _verdict, _reason, _probe, _assistant_turn_pending)
    if turn.flow is CONTINUE:
        return
    if _verdict == 'spend_textonly_continue':
        turn.textonly_grace_used += 1
        logger.info(
            f"🔄 {_reason.upper()}: granting continuation "
            f"(iteration={turn.iteration}, grace={turn.textonly_grace_used})"
        )
        turn.flow = CONTINUE
        return
    if _verdict == 'continue':
        logger.debug(f"🔍 CONTINUE: {_reason} (iteration={turn.iteration})")
        turn.flow = CONTINUE
        return
    # _verdict == 'end'
    # Research rigor (design/research-modes.md): at deep and
    # exhaustive a judge lists the answer's open items, and
    # the turn continues while one the tools could settle
    # remains.  Returns 'end' at once, with no model call,
    # when the turn has no research mode.
    _gate = await research_gate_at_turn_end(
        getattr(executor, 'research_mode', None), turn._research_gate_state,
        reason=_reason, answer=turn.assistant_text, messages=turn.messages,
        conversation_id=turn.conversation_id, iteration=turn.iteration,
        max_iterations=turn.max_iterations)
    if _gate.notice:
        yield turn.track_yield({'type': 'text', 'content': _gate.notice})
    if _gate.action == 'continue':
        if _assistant_turn_pending:
            turn.conversation.append({"role": "assistant", "content": turn.assistant_text})
        turn.conversation.append({"role": "user", "content": _gate.note})
        yield {
            'type': 'processing_state',
            'state': 'awaiting_model_response',
            'iteration': turn.iteration + 1,
        }
        turn.flow = CONTINUE
        return
    async for _event in end_with_text(executor, turn, _verdict, _reason, _probe, _assistant_turn_pending):
        yield _event
    yield {'type': 'stream_end'}
    turn.flow = BREAK
    return


async def handle_refusal(executor, turn, _reason):
    """The model call ended in a refusal: climb the recovery ladder (rungs that trim or reframe the request and send it again) while rungs remain, else show the refusal card and end the turn."""
    if _reason == 'refusal':
        # Refusal recovery ladder. A refusal is
        # deterministic for a given payload, so a bare
        # retry is useless — but the verdict is measured
        # to be strongly payload-SIZE dependent: the same
        # conversation that refuses with ~77k chars of
        # injected file context passes without it, and a
        # benign system prompt of equal size refuses
        # identically. Each rung retries ONCE with a
        # legitimately reduced payload. Content is never
        # perturbed or obfuscated to evade the
        # classifier: we only send less.
        #
        # Only for refusals that size can change: no
        # category (the original case) or
        # reasoning_extraction.  Any other category
        # (cyber, ...) is not retried at all.
        from app.utils.refusal_details import refusal_is_recoverable
        _recoverable = refusal_is_recoverable(turn.last_stop_category)
        # What the user is shown if this pass ends the turn:
        # where the refusal landed, what was sent, what it
        # costs and what can be done (the request is still
        # as sent here; a rung below changes it and retries).
        _refusal_err = executor._refusal_chunk(
            category=turn.last_stop_category,
            explanation=turn.last_stop_explanation,
            iteration=turn.iteration, started_at=turn.iteration_start_time,
            first_content_at=turn._first_content_at,
            thinking_seen=bool(turn._td_state.native_thinking_seen
                               or turn.completed_thinking_blocks),
            text_chars=0, tool_calls=len(turn.active_tools),
            usage=turn.iteration_usage, system_content=turn.system_content,
            conversation=turn.conversation,
            tool_count=len(turn.bedrock_tools or []),
            retries=turn.refusal_retries_sent,
        )
        if not _recoverable:
            logger.warning(
                "🚫 REFUSAL: provider declined this request "
                "(model=%s, iteration=%s, category=%s). Not "
                "retrying: category is not size-dependent.",
                executor.model_id, turn.iteration, turn.last_stop_category,
            )
            yield _refusal_err
            yield {'type': 'stream_end'}
            turn.flow = BREAK
            return
        _cb_marker = 'Below is the current codebase of the user:'
        if (turn.refusal_rungs_used == 0
                and isinstance(turn.system_content, str)
                and _cb_marker in turn.system_content):
            turn.refusal_rungs_used = 1
            _head, _tail = turn.system_content.split(_cb_marker, 1)
            turn.system_content = (
                _head + _cb_marker +
                "\n\n(File context omitted for this request: "
                "the model declined the full-size payload. "
                "Do NOT guess at file contents — ask the "
                "user to re-attach specific files if "
                "needed.)"
            )
            # The echoed thinking blocks are signed against
            # the system prompt just replaced; left in, the
            # retry 400s on signature before the smaller
            # payload is evaluated.
            _nt = executor._strip_thinking_blocks(turn.conversation)
            logger.warning(
                "🪜 REFUSAL_RECOVERY rung 1: dropped %d chars "
                "of injected file context and %d echoed "
                "thinking block(s), retrying (category=%s).",
                len(_tail), _nt, turn.last_stop_category,
            )
            yield {'type': 'refusal_recovery', 'rung': 1,
                   'message': (
                       'The model declined this request; '
                       'retrying without injected file '
                       'context.')}
            turn.refusal_retries_sent += 1
            turn.flow = CONTINUE
            return
        if turn.refusal_rungs_used <= 1:
            turn.refusal_rungs_used = 2
            # Compaction edits the message prefix the blocks
            # are bound to: the same failure as rung 1.
            _nt = executor._strip_thinking_blocks(turn.conversation)
            _n = executor._compact_older_assistant_turns(turn.conversation)
            if _n:
                logger.warning(
                    "🪜 REFUSAL_RECOVERY rung 2: compacted "
                    "%d older assistant turns and dropped %d "
                    "echoed thinking block(s), retrying "
                    "(category=%s).", _n, _nt, turn.last_stop_category,
                )
                yield {'type': 'refusal_recovery', 'rung': 2,
                       'message': (
                           'The model declined again; '
                           'retrying with older history '
                           'compacted.')}
                turn.refusal_retries_sent += 1
                turn.flow = CONTINUE
                return
        # Ladder exhausted (or nothing left to reduce).
        logger.warning(
            "🚫 REFUSAL: provider declined this request "
            "(model=%s, iteration=%s, category=%s, input_tokens=%s, "
            "recovery_rungs_tried=%s). Ending turn.",
            executor.model_id, turn.iteration, turn.last_stop_category,
            getattr(turn.iteration_usage, 'input_tokens', '?'),
            turn.refusal_rungs_used,
        )
        yield _refusal_err
        yield {'type': 'stream_end'}
        turn.flow = BREAK
        return


async def finish_without_text(executor, turn):
    """No tools and no text: nudge, retry, climb the refusal ladder, or end."""
    # No text, no tools. Route through the SAME pure decider
    # used by the text branch above — it owns the iteration
    # safety cap, the Option A empty-after-tools nudge, and
    # the empty-completion retry. The caller performs the
    # side effects per returned verdict. (iteration>=100 is
    # folded in: the decider returns ('end','max_iterations').)
    _prev_is_tool_result = (
        len(turn.conversation) >= 1 and
        isinstance(turn.conversation[-1].get('content'), list) and
        any(
            b.get('type') == 'tool_result'
            for b in turn.conversation[-1]['content']
            if isinstance(b, dict)
        )
    )
    _verdict, _reason, _probe = executor._decide_no_tool_outcome(
        assistant_text=turn.assistant_text,
        supports_prefill=executor.model_config.get('supports_assistant_prefill', True),
        tools_executed=turn.tools_executed_this_iteration,
        last_stop_reason=turn.last_stop_reason,
        iteration=turn.iteration,
        max_iterations=turn.max_iterations,
        continuation_happened=turn.continuation_happened,
        code_block_open=bool(turn.code_block_tracker.get('in_block')),
        blocked_tools=turn.blocked_tools_this_iteration,
        prev_is_tool_result=_prev_is_tool_result,
        textonly_grace_used=turn.textonly_grace_used,
        empty_completion_retry_used=turn.empty_completion_retry_used,
        output_tokens=turn.iteration_usage.output_tokens or 0,
        max_output_tokens=int(turn.provider_config.max_output_tokens or 0),
        oversized_output_used=turn.oversized_output_used,
    )
    if _probe:
        turn._grace_probe(_probe[0], says_continue=_probe[1], decider=_probe[2])

    if _verdict == 'nudge':
        turn.textonly_grace_used += 1
        _empty_cap = 3 if turn.last_stop_reason in ('max_tokens', 'length') else 1
        logger.info(
            f"🔄 EMPTY_AFTER_TOOLS_RETRY: Model returned nothing after tool results "
            f"(iteration={turn.iteration}, grace={turn.textonly_grace_used}/{_empty_cap}, "
            f"stop_reason={turn.last_stop_reason!r}). Nudging."
        )
        # Append the nudge as a text block INSIDE the existing
        # tool_result user turn, not as a new user message.
        # A separate user turn after user[tool_result] yields
        # two consecutive same-role messages (see the
        # MSG_STRUCT same_role_adjacent_idx diagnostic), which
        # opus4.8 answers with another empty completion —
        # turning this recovery nudge into the cause of the
        # empty-response loop it is trying to break.
        turn.conversation[-1]["content"].append({
            "type": "text",
            "text": (
                "[System: You did not provide an answer after a series of tool "
                "calls, which usually indicates you did not synthesize an answer "
                "from the tool results above. Would you like to continue with "
                "additional tool calls, or present a summary of your findings to "
                "the user?]"
            ),
        })
        turn.flow = CONTINUE
        return
    if _verdict == 'spend_empty_retry':
        # Transient empty completion after a normal user
        # message — a bare retry re-issues the identical
        # request without creating two consecutive user turns.
        turn.empty_completion_retry_used += 1
        _what = ("Stream closed with no terminal event"
                 if _reason == 'dropped_stream_retry'
                 else "Model returned nothing after a normal user message")
        logger.info(
            f"🔄 EMPTY_COMPLETION_RETRY ({_reason}): {_what} "
            f"(iteration={turn.iteration}, "
            f"retry={turn.empty_completion_retry_used}/2, "
            f"stop_reason={turn.last_stop_reason!r}). Re-issuing request."
        )
        turn.flow = CONTINUE
        return
    if _verdict == 'correct_oversized_output':
        turn.oversized_output_used += 1
        logger.warning(
            f"✂️ OVERSIZED_OUTPUT: output cap hit with nothing delivered "
            f"(iteration={turn.iteration}, out_tok={turn.iteration_usage.output_tokens}, "
            f"max_tokens={turn.provider_config.max_output_tokens}, "
            f"stop_reason={turn.last_stop_reason!r}). Asking the model to split the work."
        )
        executor._append_to_last_user_turn(
            turn.conversation,
            executor._oversized_output_note(turn.provider_config.max_output_tokens),
        )
        turn.flow = CONTINUE
        return
    turn.flow = None
    async for _event in handle_refusal(executor, turn, _reason):
        yield _event
    if turn.flow is CONTINUE:
        return
    if turn.flow is BREAK:
        return
    # _verdict == 'end' (no_activity or max_iterations)
    if _reason == 'oversized_output':
        logger.warning(
            f"✂️ OVERSIZED_OUTPUT: cap hit again with nothing delivered "
            f"(iteration={turn.iteration}, max_tokens={turn.provider_config.max_output_tokens}). "
            f"Ending turn."
        )
        yield {'type': 'error', 'content': (
            f'The model reached its output limit '
            f'({turn.provider_config.max_output_tokens} tokens) twice in a '
            f'row without delivering any text or a complete tool '
            f'call, so this turn was stopped. '
            + executor._max_tokens_source_hint(
                getattr(executor, '_max_tokens_source', None))
        )}
    if _reason == 'max_iterations':
        logger.debug(f"🔍 MAX_ITERATIONS: Reached maximum iterations ({turn.iteration}), ending stream")
    else:
        logger.debug(f"🔍 NO_ACTIVITY: No tools or text in iteration {turn.iteration}, ending stream")
    # Carry the exit reason.  Both verdicts here mean the
    # model stopped WITHOUT delivering a closing turn:
    # 'no_activity' is an empty completion that outlived the
    # nudge/retry budget, 'max_iterations' is a budget cut.
    # A bare stream_end is indistinguishable from a normal
    # completion, which is how a Task Card block recorded a
    # transcript stopping at a tool call as a SUCCESS and
    # fed it downstream.  Additive key only; consumers that
    # ignore it are unaffected.
    yield {'type': 'stream_end', 'reason': _reason}
    turn.flow = BREAK
    return
