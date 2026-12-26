"""What a turn does after its last iteration.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Each function here is one phase: it reads and writes the turn's ``TurnState``.
"""
from app.streaming_tool_executor import logger


async def end_turn(executor, turn):
    """After the last iteration: stop the inbox, keep feedback that was never delivered,
    and close the turn's records."""
    # Stop the feedback monitor
    turn._inbox.stop()

    # Final straggler drain: feedback can land in _pending_feedback during
    # turn teardown — after the last in-loop drain/pre-end poll returned but
    # before the loop broke — where no remaining code path delivers it. The
    # monitor still acks it as 'queued' (giving the user a false "awaiting
    # model" signal), then this generator's finally reclaims the shared list
    # (refcount → 0) and the item vanishes with no trace (see ASR: feedback
    # loss investigation). Cancel the monitor FIRST (no await between cancel
    # and drain, so it cannot re-populate the list), then re-enqueue any
    # straggler onto the conversation's surviving feedback queue so the next
    # turn's monitor re-captures and delivers it rather than losing it.
    if turn.conversation_id:
        _leftover = turn._drain_pending_feedback()
        # Recover feedback that was STAGED but never injected.  A tool
        # boundary drain POPS an item out of the shared pending list into
        # deferred_feedback_messages, and the sole injection point is the
        # end-of-iteration append.  A turn that ends between those two
        # points discarded it silently — the drain above cannot see it,
        # because it is no longer in the shared list.  Three real paths do
        # exactly that: the mid-stream-continuation break, the
        # non-retryable-provider-error break, and any exception unwinding
        # the iteration.  The user had already been shown a
        # 'feedback_delivered' ack by then, so the loss was silent AND
        # actively misreported.
        try:
            _staged = list(turn.deferred_feedback_messages)
        except NameError:
            _staged = []  # loop body never ran; nothing could be staged
        if _staged:
            turn.deferred_feedback_messages.clear()
            turn.deferred_feedback_items.clear()
            logger.warning(
                f"🔄 FEEDBACK_STAGED_RECOVERY: {len(_staged)} feedback "
                f"item(s) were staged at a tool boundary but the turn ended "
                f"before injection for {turn.conversation_id}; recovering."
            )
            _leftover.extend(
                {'type': 'feedback', 'message': _m} for _m in _staged
            )
        if _leftover:
            # An 'interrupt' straggler is moot here: the turn it would have
            # interrupted is already over.
            _msgs = [
                _m for _m in (
                    _i.get('message', '') for _i in _leftover
                    if _i.get('type') == 'feedback'
                ) if _m.strip()
            ]
            if _msgs:
                logger.warning(
                    f"🔄 FEEDBACK_STRAGGLER: {len(_msgs)} feedback item(s) "
                    f"captured during turn teardown for {turn.conversation_id}; "
                    f"the browser's FeedbackRecoveryWatcher resubmits its "
                    f"retained copy as a new turn."
                )
            # These used to be re-enqueued onto the conversation's feedback
            # queue "for the next turn".  Nothing drains that queue until a
            # new turn starts, so the text sat there indefinitely while the
            # user was shown a "deferred to next turn" chip for feedback
            # that was never going to arrive.  Emitting a chunk here does
            # not help either: the SSE relay has already broken on
            # stream_end.  The browser owns the recovery (FeedbackRecoveryWatcher,
            # from the feedbackRetention store), and a re-enqueued
            # copy would now be injected a SECOND time if another turn did
            # start, so the item is deliberately dropped here.
        
    # ------------------------------------------------------------------
    # Autocompaction hook: if this conversation is a delegate, compress
    # the full conversation into a MemoryCrystal.  The crystal is yielded
    # as a 'crystal_ready' event so the caller (DelegateManager / server)
    # can store it and unblock downstream delegates.
    #
    # Only runs for delegate conversations (is_delegate=True).  Runs AFTER the stream is complete but BEFORE the usage report,
    # so the crystal tokens are included in the final accounting.
    # ------------------------------------------------------------------
    if turn.is_delegate and turn.conversation_id and turn.conversation:
        try:
            from app.agents.compaction_engine import get_compaction_engine, MIN_COMPACTION_TOKENS
            engine = get_compaction_engine()
            # Convert conversation to simple dicts for the engine
            msgs_for_compaction = [
                m if isinstance(m, dict) else {"role": getattr(m, "role", ""), "content": getattr(m, "content", "")}
                for m in turn.conversation
            ]
            crystal = await engine.compact(msgs_for_compaction, turn.conversation_id, turn.conversation_id)
            if crystal:
                yield {'type': 'crystal_ready', 'crystal': crystal.model_dump(mode='json')}
                logger.info(f"💎 Autocompaction complete for {turn.conversation_id}")
        except (ImportError, RuntimeError, ValueError, OSError) as exc:
            logger.warning(f"💎 Autocompaction failed (non-fatal): {exc}")

    # FINAL REPORT: Log comprehensive usage summary
    if turn.iteration_usages and turn.conversation_id:
        logger.info("\n" + "=" * 80)
        logger.info(f"📊 FINAL USAGE REPORT - Conversation {turn.conversation_id}")
        logger.info("=" * 80)
        logger.info(f"Total Iterations:        {len(turn.iteration_usages)}")
        logger.info(f"Total Fresh Input:       {turn.cumulative_usage.input_tokens:>12,} tokens")
        logger.info(f"Total Cached Input:      {turn.cumulative_usage.cache_read_tokens:>12,} tokens (FREE)")
        logger.info(f"Total Cache Written:     {turn.cumulative_usage.cache_write_tokens:>12,} tokens")
        logger.info(f"Total Output:            {turn.cumulative_usage.output_tokens:>12,} tokens")
            
        total_billable = turn.cumulative_usage.input_tokens + turn.cumulative_usage.output_tokens
        total_potential = total_billable + turn.cumulative_usage.cache_read_tokens
            
        if total_potential > 0:
            overall_savings = (turn.cumulative_usage.cache_read_tokens / total_potential) * 100
            logger.info(f"Overall Cache Efficiency: {overall_savings:>11.1f}%")
            logger.info(f"Total Billable Tokens:   {total_billable:>12,}")
            logger.info(f"Tokens Saved by Cache:   {turn.cumulative_usage.cache_read_tokens:>12,}")
            
        # Check if cache ever worked
        cache_ever_worked = any(u.cache_read_tokens > 0 for u in turn.iteration_usages)
        if not cache_ever_worked and len(turn.iteration_usages) > 1:
            logger.error("🚨 CACHE NEVER ACTIVATED ACROSS ALL ITERATIONS!")
            logger.error("   This conversation used ZERO cached tokens")
            logger.error("   Caching may be disabled or broken")
            
        # Check for throttling events
        throttle_events = [u for u in turn.iteration_usages if getattr(u, 'was_throttled', False)]
        if throttle_events:
            logger.warning(f"⚠️  Throttled {len(throttle_events)} times during this conversation")
            
        logger.info("=" * 80 + "\n")
