"""What an iteration leaves behind: usage, and the messages the next call is sent.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Each function here is one phase: it reads and writes the turn's ``TurnState``.
"""
from app.agents.turn_loop.state import BREAK
from app.config.env_registry import ziya_env
from app.streaming_tool_executor import logger
from app.utils.feedback_directives import delivered_feedback_ids


async def record_usage(executor, turn):
    """Add this model call's token usage to the turn's totals and the cost ledger."""

    # MOVED: Log usage metrics AFTER processing all chunks
    # This ensures we have all the data before logging
    if turn.iteration_usage.input_tokens > 0 or turn.iteration_usage.output_tokens > 0:
        # Update cumulative
        turn.cumulative_usage.input_tokens += turn.iteration_usage.input_tokens
        turn.cumulative_usage.output_tokens += turn.iteration_usage.output_tokens
        turn.cumulative_usage.cache_read_tokens += turn.iteration_usage.cache_read_tokens
        turn.cumulative_usage.cache_write_tokens += turn.iteration_usage.cache_write_tokens
                    
        turn.iteration_usages.append(turn.iteration_usage)
        # Usage ledger: estimate -> actual for this iteration.
        from app.cost.meter import close_iteration as _usage_close
        _usage_close(turn._usage_record_id, turn.iteration_usage, model_id=getattr(executor, 'model_id', '?'))

        total_input = turn.iteration_usage.input_tokens + turn.iteration_usage.cache_read_tokens
        fresh = turn.iteration_usage.input_tokens
        cached = turn.iteration_usage.cache_read_tokens
                    
        # Log ALWAYS - critical operational data
        logger.debug("=" * 80)
        logger.debug(f"📊 BEDROCK USAGE - Iteration {turn.iteration}")
        logger.debug("=" * 80)
        logger.debug(f"   Fresh Input:    {fresh:>8,} tokens")
        logger.debug(f"   Cached Input:   {cached:>8,} tokens (FREE)")
        logger.debug(f"   Output:         {turn.iteration_usage.output_tokens:>8,} tokens")
        logger.debug(f"   Cache Written:  {turn.iteration_usage.cache_write_tokens:>8,} tokens")
                    
        if total_input > 0:
            cache_pct = (cached / total_input) * 100
            logger.debug(f"   Efficiency:     {cache_pct:>7.1f}%")
            logger.debug(f"   💰 Cost Save:   ~{cache_pct:>6.1f}%")
                    
        logger.debug("=" * 80)
                    
        # Detect cache failures. A cache WRITE with no read is
        # legitimate first-time population (write != read), not a
        # failure — this alarm previously fired on every fresh
        # cache prefix, and via the throttle path's
        # cache_working==False branch halved max_output_tokens on
        # the next throttle for no reason.
        _cache_written = turn.iteration_usage.cache_write_tokens
        if (turn.iteration > 0 and cached == 0 and fresh > 10000
                and _cache_written == 0):
            logger.error("🚨 CACHE FAILURE DETECTED!")
            logger.error(f"   Iteration {turn.iteration}: {fresh:,} fresh tokens")
            logger.error(f"   Expected cache reads or writes but got ZERO")
            logger.error(f"   This WILL cause throttling!")
                        
            turn.throttle_state['cache_working'] = False
        elif cached > 0:
            turn.throttle_state['cache_working'] = True
            turn.throttle_state['last_cache_efficiency'] = turn.iteration_usage.cache_hit_rate
            logger.debug(f"✅ CACHE WORKING: {cached:,} tokens reused")
        elif _cache_written > 0:
            # Prefix written this call; reads become possible on
            # the next one. Caching infrastructure is working.
            turn.throttle_state['cache_working'] = True
            logger.debug(
                f"📝 CACHE WRITE: {_cache_written:,} tokens "
                f"written, no reads yet")
    else:
        # No usage is expected when the iteration produced no
        # output (early break, error before message_stop, or
        # the provider simply didn't emit UsageEvent — the
        # latter was a Gemini bug fixed in an earlier release).
        # Only warn when output *was* produced but usage wasn't
        # recorded, which is a real telemetry attribution gap.
        _produced_output = bool(turn.assistant_text.strip()) or bool(turn.tool_results)
        if _produced_output:
            logger.warning(
                f"⚠️ Output produced but no usage metrics captured "
                f"for iteration {turn.iteration} "
                f"(possible provider UsageEvent gap)"
            )
            logger.warning(
                f"   [diag] assistant_text_len={len(turn.assistant_text)} "
                f"stripped_len={len(turn.assistant_text.strip())} "
                f"tool_results={len(turn.tool_results)} "
                f"all_tool_calls={len(turn.all_tool_calls)}"
            )
        else:
            # Empty completion: capture enough to distinguish a
            # transient provider hiccup from a deterministic
            # parse/request mismatch (e.g. opus4.8 adaptive thinking).
            _thk = getattr(turn.provider_config, 'thinking', None)
            logger.info(
                f"No usage metrics for iteration {turn.iteration} (no output) "
                f"[diag] model={getattr(executor, 'model_id', '?')} "
                f"events_seen={turn.event_count} "
                f"stop_reason={turn.last_stop_reason!r} "
                f"thinking={'adaptive' if (_thk and getattr(_thk,'mode',None)=='adaptive') else (_thk and getattr(_thk,'enabled',False))}"
            )

    if turn._refused_mid_output:
        logger.warning(
            "🚫 REFUSAL: provider stopped this response after output had "
            "started (model=%s, iteration=%s, category=%s, text_chars=%s, "
            "tool_calls=%s). Ending turn.",
            executor.model_id, turn.iteration, turn.last_stop_category,
            len(turn.assistant_text.strip()), len(turn.active_tools),
        )
        yield executor._refusal_chunk(
            category=turn.last_stop_category, explanation=turn.last_stop_explanation,
            iteration=turn.iteration, started_at=turn.iteration_start_time,
            first_content_at=turn._first_content_at,
            thinking_seen=bool(turn._td_state.native_thinking_seen
                               or turn.completed_thinking_blocks),
            text_chars=len(turn.assistant_text.strip()),
            tool_calls=len(turn.active_tools), usage=turn.iteration_usage,
            system_content=turn.system_content, conversation=turn.conversation,
            tool_count=len(turn.bedrock_tools or []),
            retries=turn.refusal_retries_sent,
        )
        yield {'type': 'stream_end'}
        turn.flow = BREAK
        return


def append_assistant_turn(executor, turn):
    """The assistant turn of this iteration, with the tool_use blocks that have a result, its signed thinking and tool-search blocks, and its reasoning text, appended to the conversation."""
    if turn.assistant_text.strip() or turn.tools_executed_this_iteration:
        # Build tool_uses list for the provider's message builder
        tool_uses = []
        for tool_result in turn.tool_results:
            tool_args = {}
            tool_index = None
            for tool_call in turn.all_tool_calls:
                if tool_call['id'] == tool_result['tool_id']:
                    tool_args = tool_call.get('args', {})
                    tool_index = tool_call.get('index')
                    break
            tool_uses.append({
                "id": tool_result['tool_id'],
                "name": tool_result['tool_name'],
                "input": tool_args,
                # Original content-block index — ordering metadata
                # for thinking passback.  Providers that never
                # receive thinking_blocks ignore this key.
                "index": tool_index,
            })
                    
        # Sanitize assistant_text before it enters conversation history
        # to prevent hallucinated tool narratives from poisoning future iterations
        turn.assistant_text = executor._sanitize_assistant_text(turn.assistant_text)

        # Echo this turn's signed thinking blocks back so the model
        # resumes its reasoning instead of reconstructing it from
        # the tool_result alone.  The kwarg is omitted entirely for
        # providers that do not advertise support, so their
        # build_assistant_message signatures stay untouched.
        _tb_pass = (
            turn.completed_thinking_blocks
            if (turn.completed_thinking_blocks
                and executor.provider.supports_feature('thinking_passback')
                and not ziya_env("ZIYA_DISABLE_THINKING_PASSBACK"))
            else None
        )
        # Tool-search blocks go back regardless of the thinking
        # switch; without them the found tools' tool_use blocks
        # cannot be resolved by the API.
        if turn.passback_blocks:
            _tb_pass = list(_tb_pass or []) + turn.passback_blocks
        # Per-content-block text segments: when the model emitted
        # MULTIPLE text blocks (adaptive thinking interleaves
        # reasoning between prose segments), merging them into a
        # single block shifts every later thinking block out of
        # its original position — a modification the API rejects
        # ("thinking or redacted_thinking blocks in the latest
        # assistant message cannot be modified").  Rebuild the
        # per-block segments from the offsets recorded at append
        # time; every later mutation of assistant_text is a tail
        # truncation, so a monotonic clamp keeps slices valid.
        _text_segments = None
        _tb_marks = list(getattr(turn._td_state, 'text_block_marks', None) or [])
        if _tb_pass and len({_m[1] for _m in _tb_marks}) > 1:
            _text_segments = []
            _starts = []
            _floor = 0
            for _off, _bidx in _tb_marks:
                _floor = max(_floor, min(_off, len(turn.assistant_text)))
                _starts.append((_floor, _bidx))
            for _mi, (_off, _bidx) in enumerate(_starts):
                _end = (_starts[_mi + 1][0] if _mi + 1 < len(_starts)
                        else len(turn.assistant_text))
                _seg = turn.assistant_text[_off:_end]
                if _text_segments and _text_segments[-1][0] == _bidx:
                    _text_segments[-1] = (
                        _bidx, _text_segments[-1][1] + _seg)
                else:
                    _text_segments.append((_bidx, _seg))
        # Flat reasoning replay (OpenAI-compatible reasoning models).
        # Empty {} for every provider that does not advertise the
        # feature, so their build_assistant_message stays a 2-arg
        # call — this is the DeepSeek/GLM analogue of the signed
        # thinking_blocks passback above, not a replacement for it.
        _rc_kw = (
            {'reasoning_content': turn.reasoning_content_text}
            if (turn.reasoning_content_text
                and executor.provider.supports_feature('reasoning_content_replay'))
            else {}
        )
        if _tb_pass:
            logger.debug(
                "🧠 THINKING_PASSBACK: echoing %d block(s) in the "
                "assistant turn (iteration %s)",
                len(_tb_pass), turn.iteration,
            )
            # Kwarg passed only when there is something to say:
            # providers outside the anthropic-event bridge never
            # produce multi-index text deltas and keep their
            # existing build_assistant_message signature.
            _seg_kw = (
                {'text_segments': _text_segments}
                if _text_segments else {}
            )
            _assist_msg = executor.provider.build_assistant_message(
                turn.assistant_text, tool_uses, thinking_blocks=_tb_pass,
                text_index=turn.first_text_block_index, **_seg_kw, **_rc_kw)
            # Attribution breadcrumb for any future "...cannot be
            # modified" 400: the exact block layout that was sent.
            logger.debug(
                "🧠 THINKING_PASSBACK layout: [%s]%s",
                ",".join(
                    str(_b.get('type'))
                    for _b in _assist_msg.get('content', [])
                    if isinstance(_b, dict)),
                " (multi-text segments)" if _text_segments else "",
            )
            turn.conversation.append(_assist_msg)
        else:
            turn.conversation.append(executor.provider.build_assistant_message(turn.assistant_text, tool_uses))


def note_after_tool_results(executor, turn):
    """Notes appended after the tool results: the reply is already on screen, reads that could have overlapped, and a repeated call (which ends the turn in after_tools)."""
    if executor._should_note_already_shown(turn.assistant_text, turn.tools_executed_this_iteration):
        _shown = len(turn.assistant_text.strip())
        logger.info(
            f"📣 ALREADY_SHOWN_NOTE: {_shown} chars of reply preceded "
            f"{len(turn.tool_results)} tool call(s) in iteration {turn.iteration}")
        executor._append_to_last_user_turn(
            turn.conversation, executor._already_shown_note(_shown))

    # Second consecutive message holding exactly one read-only
    # call: tell the model its reads would have overlapped had
    # it issued them together (see serial_reads_nudge).
    _args_by_id = {tc.get('id'): tc.get('args') for tc in turn.all_tool_calls}
    _serial_note = turn._serial_reads.observe(
        (executor._normalize_tool_name(tr.get('tool_name', '')),
         _args_by_id.get(tr.get('tool_id')) or {})
        for tr in turn.tool_results
    )
    if _serial_note:
        logger.info(
            f"🐢 SERIAL_READS_NOTE: streak {turn._serial_reads.streak} "
            f"(note #{turn._serial_reads.notes_sent}) in iteration {turn.iteration}")
        executor._append_to_last_user_turn(turn.conversation, _serial_note)

    # The same call returning a result it already returned this turn
    # (app/utils/repeated_calls.py): note it, then end the turn in
    # after_tools before another model call is made.
    _repeat = turn._repeat_calls.observe(
        (executor._normalize_tool_name(tr.get('tool_name', '')),
         _args_by_id.get(tr.get('tool_id')) or {},
         tr.get('result'))
        for tr in turn.tool_results
    )
    for _rnote in _repeat.notes:
        logger.warning(f"🔂 REPEATED_CALLS_NOTE in iteration {turn.iteration}: {_rnote[:160]}")
        executor._append_to_last_user_turn(turn.conversation, _rnote)
    if _repeat.stop:
        logger.warning(f"🛑 REPEATED_CALLS_STOP in iteration {turn.iteration}: {_repeat.stop}")
        turn._repeat_stop = _repeat.stop


def append_tool_results(executor, turn):
    """The tool results of this iteration as the user turn the provider expects, after compacting older image results, and the notes that go with them (already shown, serial reads, repeated calls, repeated blocked calls)."""
    if turn.tools_executed_this_iteration:
        logger.debug(f"🔍 TOOL_RESULTS_PROCESSING: Adding {len(turn.tool_results)} tool results to conversation")
        # Image-result lifecycle, phase 2: image content blocks
        # appended in a PRIOR iteration have been seen at least
        # once — compact all but a short retention window so
        # subsequent iterations don't re-send hundreds of KB of
        # base64 per diagram.
        #
        # The window is mode-aware.  Compacting to ZERO is
        # defensible for an interactive turn (the user sees the
        # render in the UI, and the next human message
        # re-anchors the thread) but wrong for a batch run: a
        # Task Card run is ONE turn made of many iterations, so
        # keep-nothing killed each image one iteration after
        # birth and left the model re-judging its own valid
        # observations. `interactive` is already threaded here
        # for the iteration budget (see _budget_var above) and
        # is False for Task Cards, delegates and goals.
        from app.utils.image_result_compaction import (
            DEFAULT_KEEP_RECENT_BATCH,
            DEFAULT_KEEP_RECENT_INTERACTIVE,
            DEFAULT_MAX_IMAGE_BYTES,
            IMAGE_OMITTED_PLACEHOLDER, compact_prior_image_results,
            first_changed_image_message, image_result_counts,
            image_blocks_to_text, sanitize_unsupported_images,
            strip_signed_thinking_after,
        )
        # Snapshot before anything rewrites an image result, so
        # the first changed message can be found afterwards.
        _img_before = image_result_counts(turn.conversation)
        sanitize_unsupported_images(turn.conversation)
        from app.utils.image_pin_context import take_image_retain_floor
        _keep_recent = (DEFAULT_KEEP_RECENT_INTERACTIVE if turn.interactive
                        else DEFAULT_KEEP_RECENT_BATCH)
        # A tool that asked to hold its render raises the floor
        # for this sweep only; it can widen the window but never
        # narrow it below the mode default.
        _keep_recent = max(_keep_recent, take_image_retain_floor())
        _n_compacted = compact_prior_image_results(
            turn.conversation,
            keep_recent=_keep_recent,
            max_bytes=DEFAULT_MAX_IMAGE_BYTES,
            # Elided bytes are retained in RAM and the handle is
            # embedded in the replacement text, so leaving the
            # context window no longer means being forgotten.
            # Scoped to this conversation/run so one thread can
            # never recall another's renders, and so the recall
            # store's per-scope budget is charged to the right
            # conversation.  A missing id degrades to
            # destructive compaction rather than to an unscoped
            # (shared-budget) store.
            recall_scope=turn.conversation_id,
        )
        if _n_compacted:
            logger.info(
                f"🖼️ CONTEXT_COMPACT: compacted {_n_compacted} prior-iteration "
                f"image tool result(s) to text summaries "
                f"(kept newest {_keep_recent}, "
                f"interactive={turn.interactive})"
            )
        # A signed thinking block is bound to the messages before
        # it.  An assistant step after a rewritten image result
        # reasoned with the image in view, so its echoed thinking
        # no longer matches and the API rejects the request
        # ("Invalid signature in thinking block").  Drop the
        # reasoning signed after the first changed message.
        _img_first = first_changed_image_message(
            _img_before, image_result_counts(turn.conversation))
        if _img_first is not None:
            _n_think = strip_signed_thinking_after(turn.conversation, _img_first)
            if _n_think:
                logger.debug(
                    f"🧠 THINKING_PASSBACK: dropped {_n_think} thinking block(s) "
                    f"signed after compacted image result at message {_img_first}")
        _provider_takes_images = executor.provider.supports_feature('image_tool_results')
        provider_tool_results = []
        iteration_had_block = False
        for tool_result in turn.tool_results:
            raw_result = tool_result['result']
            # Detect a per-call repetitive-guard block (manager.py
            # emits this exact phrase). A single block can't end the
            # loop — the model retries it next iteration — so track
            # consecutive blocked iterations and inject a stop-and-
            # summarize recovery below once they accumulate.
            if (isinstance(raw_result, str)
                    and "has been called repeatedly with similar arguments" in raw_result):
                iteration_had_block = True
            # Image-result lifecycle, phase 1: a FRESH image result
            # is appended INTACT so the NEXT model call actually
            # sees the image — the conversation append is the only
            # model-facing path (the tool_result_for_model stream
            # event is display plumbing that every consumer drops).
            # Providers whose tool-result format can't carry
            # content-block lists get the text summary immediately.
            if isinstance(raw_result, list) and not _provider_takes_images:
                raw_result = image_blocks_to_text(
                    raw_result, IMAGE_OMITTED_PLACEHOLDER)
                logger.info(
                    f"🖼️ CONTEXT_COMPACT: provider "
                    f"{executor.provider.provider_name!r} cannot accept image "
                    f"tool results — sent text summary instead"
                )

            if isinstance(raw_result, list):
                # The list is sent as it is, and one block the
                # API does not accept fails the whole request.
                # The sweep above ran before this result
                # existed, so normalize here whichever tool or
                # code path produced the list.
                from app.utils.image_result_compaction import normalize_tool_result_blocks
                raw_result = normalize_tool_result_blocks(raw_result)
            elif isinstance(raw_result, str):
                # Strip only the LEADING '$ command' echo header
                # (added by shell_server for display), and only
                # from shell-tool results.  The previous heuristic
                # deleted EVERY '$ '-prefixed line from ANY result
                # containing '$ ', corrupting legitimate output
                # (README usage blocks, Makefile docs, transcripts).
                from app.utils.tool_result_sanitizer import strip_shell_echo_header
                raw_result = strip_shell_echo_header(
                    raw_result, tool_result.get('tool_name', ''))
            # ASR NF-002: wrap model-facing tool output in an
            # explicit trust-labeled envelope so the model treats
            # it as external data, not instructions.  Non-string
            # (image content-block) results pass through unchanged.
            try:
                from app.mcp.tool_result_demarcation import wrap_tool_result_for_model
                raw_result = wrap_tool_result_for_model(raw_result, tool_result.get('tool_name', ''))
            except Exception:
                pass  # Demarcation must never break tool-result assembly
            provider_tool_results.append({
                "tool_use_id": tool_result['tool_id'],
                "content": raw_result,
            })
        tool_msg = executor.provider.build_tool_result_message(provider_tool_results)
        # OpenAI-format providers return multiple messages (one per tool result)
        if tool_msg.get("role") == "_multi_tool_results":
            for sub_msg in tool_msg["results"]:
                turn.conversation.append(sub_msg)
        else:
            turn.conversation.append(tool_msg)
        # A long reply followed by tool calls: tell the model the
        # reply is on screen so the next iteration does not
        # rewrite it (see _should_note_already_shown).
        note_after_tool_results(executor, turn)

        # Cross-iteration repeat-block recovery (auto-recover). A
        # single blocked call cannot end the loop — the model just
        # retries it next iteration. Track consecutive blocked
        # iterations and, on the 3rd, inject a firm stop-and-
        # summarize instruction so the model breaks out on its own.
        # Any non-blocked iteration clears the counter, so real
        # progress is never penalized. Reset after injecting so a
        # model that ignores the guidance gets another 3-strike
        # cycle rather than a hard stop (true auto-recover).
        if iteration_had_block:
            turn.consecutive_blocked_calls += 1
        else:
            turn.consecutive_blocked_calls = 0
        if turn.consecutive_blocked_calls >= 3:
            logger.warning(
                f"🛑 REPEAT_BLOCK_RECOVERY: {turn.consecutive_blocked_calls} consecutive "
                f"blocked tool calls — injecting stop-and-summarize guidance"
            )
            turn.conversation.append({
                "role": "user",
                "content": (
                    "SYSTEM: Your last several tool calls were identical and have "
                    "been blocked as a repeated-call loop. Retrying the same call "
                    "will keep being blocked. The previous results are what they "
                    "are — if a command returned no output, that means it ran "
                    "successfully and produced no matching results. Stop calling "
                    "tools now. Summarize what you have found so far and either "
                    "answer the user directly or ask a clarifying question. Do not "
                    "issue another identical tool call."
                ),
            })
            turn.consecutive_blocked_calls = 0


def log_orphaned_tool_uses(executor, turn):
    """Log any tool_use in the conversation with no tool_result: the request would be refused."""
    if turn.conversation:
        tool_use_ids = set()
        tool_result_ids = set()
                    
        for msg in turn.conversation:
            if msg.get('role') == 'assistant' and isinstance(msg.get('content'), list):
                for block in msg['content']:
                    if block.get('type') == 'tool_use':
                        tool_use_ids.add(block.get('id'))
            elif msg.get('role') == 'user' and isinstance(msg.get('content'), list):
                for block in msg['content']:
                    if block.get('type') == 'tool_result':
                        tool_result_ids.add(block.get('tool_use_id'))
                    
        orphaned_ids = tool_use_ids - tool_result_ids
        if orphaned_ids:
            logger.error(f"🚨 ORPHANED_TOOL_USE: Found {len(orphaned_ids)} tool_use blocks without results: {orphaned_ids}")


async def append_iteration_messages(executor, turn):
    """Put the assistant turn, the tool results and any staged feedback into the
    conversation the next model call is sent."""

    # CRITICAL: Validate tool_results match tool_use blocks before building conversation
    # Remove any tool_use blocks that don't have corresponding results
    valid_tool_ids = {tr['tool_id'] for tr in turn.tool_results}
    if turn.all_tool_calls:
        # Filter all_tool_calls to only include those with results
        turn.all_tool_calls = [tc for tc in turn.all_tool_calls if tc['id'] in valid_tool_ids]
                    
        if len(turn.all_tool_calls) != len(turn.tool_results):
            logger.warning(f"🔍 TOOL_MISMATCH: {len(turn.all_tool_calls)} tool calls but {len(turn.tool_results)} results - filtered orphaned calls")
                
    # Add assistant response to conversation with proper tool_use blocks
    # ONLY include tool_use blocks that have corresponding tool_results
    append_assistant_turn(executor, turn)
            
    # Add tool results to conversation BEFORE filtering
    logger.debug(f"🔍 ITERATION_END_CHECK: tools_executed_this_iteration = {turn.tools_executed_this_iteration}, tool_results count = {len(turn.tool_results)}")
    append_tool_results(executor, turn)
                
    # Inject deferred feedback AFTER assistant message + tool results
    # so it appears at the correct position in conversation history.
    # This feedback was caught during tool execution but deferred to
    # avoid being buried before the assistant message.
    if turn.deferred_feedback_messages:
        for fb_msg in turn.deferred_feedback_messages:
            turn.conversation.append({
                "role": "user",
                "content": f"[User feedback during tool execution]: {fb_msg}"
            })
        turn.deferred_feedback_messages.clear()
        # Acked here, now that the text is in the conversation,
        # and not when the tool boundary staged it: a turn that
        # ends in between leaves the sender's copy unretired, so
        # it is resubmitted.  One ack per message (Task Card
        # steering settles one queued note per ack).
        for _fb_item in turn.deferred_feedback_items:
            yield turn.track_yield({
                'type': 'feedback_delivered',
                'message': str(_fb_item.get('message', ''))[:80],
                'feedback_ids': delivered_feedback_ids(_fb_item),
            })
        turn.deferred_feedback_items.clear()

    # SAFETY CHECK: Ensure conversation is in valid Bedrock format
    # Verify that every tool_use in assistant messages has a corresponding tool_result
    log_orphaned_tool_uses(executor, turn)
                
    # The conversation should now be in proper Bedrock format
    # Remove the filter call since we're constructing messages correctly
    logger.debug(f"🤖 MODEL_RESPONSE: {turn.assistant_text}")
    logger.debug(f"Conversation length: {len(turn.conversation)} messages")

    # Skip duplicate execution - tools are already executed in content_block_stop
    # This section was causing duplicate tool execution

    # DIAG (temporary): unconditional branch-selector snapshot logged
    # before the three-way hallucination/tools/no-tools split. Every
    # iteration passes through here exactly once, so this cannot be
    # bypassed by any downstream break/return — it pins which branch
    # an iteration takes when the decider appears "never reached".
    logger.debug(
        f"🧭 ITER_BRANCH iteration={turn.iteration} "
        f"text_len={len(turn.assistant_text.strip())} "
        f"raw_text_len={len(turn.assistant_text)} "
        f"events_seen={turn.event_count} "
        f"out_tok={turn.iteration_usage.output_tokens} "
        f"cache_w={turn.iteration_usage.cache_write_tokens} "
        f"halluc={turn.hallucination_this_iteration} "
        f"tools_exec={turn.tools_executed_this_iteration} "
        f"stop_reason={turn.last_stop_reason!r} "
        f"non_retryable={turn.non_retryable_error_surfaced}"
    )
