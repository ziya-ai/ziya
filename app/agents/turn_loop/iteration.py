"""The start of each iteration of the turn loop, up to the open provider stream.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Each function here is one phase: it reads and writes the turn's ``TurnState``.
"""
import asyncio
import os
import time
from typing import Any, Dict, List, Optional

from app.agents.turn_loop.baseline import establish_baseline
from app.agents.turn_loop.budget import append_model_notice, iteration_budget_notice
from app.agents.turn_loop.feedback import stop_notice
from app.agents.turn_loop.state import BREAK, RETURN
from app.config.env_registry import ziya_env
from app.streaming_tool_executor import IterationUsage, logger
from app.utils.feedback_directives import delivered_feedback_ids
from app.utils.repetition_guard import StoppableStream


async def deliver_iteration_feedback(executor, turn):
    """Feedback that arrived since the last model call: a stop ends the turn; anything else is added to the conversation and acknowledged."""
    if turn._fb_key and turn.iteration > 0:  # Skip check on first iteration
        # Yield to event loop so the feedback monitor task can deposit
        # any items it picked up from the asyncio Queue.
        await asyncio.sleep(0)
        for fb in turn._drain_pending_feedback():
            _stop_text = stop_notice(fb)
            if _stop_text:
                yield turn.track_yield({'type': 'text', 'content': _stop_text})
                yield turn.track_yield({'type': 'stream_end'})
                turn._inbox.stop()
                turn.flow = RETURN
                return
            feedback_message = fb.get('message', '')
            logger.info(f"🔄 FEEDBACK_INTEGRATION: Iteration-level directive: {feedback_message}")
            turn.conversation.append({
                "role": "user",
                "content": f"[User feedback]: {feedback_message}"
            })
            yield turn.track_yield({
                'type': 'text',
                'content': f"\n\n**📝 Feedback received:** {feedback_message}\n**Adjusting approach...**\n\n"
            })
            # Send SSE ack so frontend can update status
            yield turn.track_yield({
                'type': 'feedback_delivered',
                'message': feedback_message[:80],
                'feedback_ids': delivered_feedback_ids(fb),
            })


async def iteration_head(executor, turn):
    """The start of an iteration: cancellation and priority gates, the baseline probe,
    budget and handoff notices, feedback that arrived since the last one, and the
    provider configuration for this model call."""
    logger.debug(f"🔍 ITERATION_START: Beginning iteration {turn.iteration}")
    # Check for user-requested cancellation before making a new LLM call.
    # Catches ^C that arrived during tool execution in the prior iteration.
    if turn.cancel_event is not None and turn.cancel_event.is_set():
        logger.debug("stream_with_tools: cancel_event set, stopping before LLM call")
        turn.flow = RETURN
        return
    # Priority gate (app/utils/priority_hold.py): while another
    # conversation has priority this turn makes no model call.  What
    # is already in flight was not cut off; the turn waits here and
    # carries on from this point on release.
    from app.utils import priority_hold as _priority_hold
    async for _held_chunk in _priority_hold.wait(
            turn.conversation_id, key=turn._fb_key,
            cancelled=lambda: turn.cancel_event is not None and turn.cancel_event.is_set()):
        yield _held_chunk
    if turn.cancel_event is not None and turn.cancel_event.is_set():
        turn.flow = RETURN
        return
    turn.hallucination_this_iteration = False
    turn.parrot_match_this_iteration: Optional[Dict[str, Any]] = None
            
    # Suppress verbose iteration logs in chat mode
    chat_mode = ziya_env("ZIYA_MODE") == 'chat'
    if chat_mode and turn.iteration > 0:
        # Only log errors in chat mode after first iteration
        pass

    # BASELINE ESTABLISHMENT: once per model family and tool set
    # (app/agents/turn_loop/baseline.py).  One turn per family holds
    # the probe; a turn that does not get the claim skips it and
    # uses the result the holder saves.
    if turn.should_establish_baseline:
        turn.should_establish_baseline = False  # Only run once
        await establish_baseline(
            executor.provider, turn.calibrator, turn.model_family, turn.system_content,
            turn.bedrock_tools, chat_mode=chat_mode)

    # WARNING: Approaching iteration limit - notify model to wrap up
    # (app/agents/turn_loop/budget.py: proportional tiers, then the
    # absolute 5/2/1 countdown).
    warning_message = iteration_budget_notice(
        turn.iteration, turn.max_iterations, turn._pct_warnings_fired)

    # The iteration warnings above are shown to the MODEL only.
    # Streamed as text they were persisted in the reply and replayed
    # in later turns with numbers that were no longer true.
    model_message = warning_message

    # Automatic handoff (app/utils/auto_handoff.py): a server-started
    # turn nearing its context limit is told to write its handoff
    # draft, then ended here and continued in a fresh conversation
    # that takes over its role.  A no-op for a turn a browser sent.
    from app.utils import auto_handoff
    _auto_step = await auto_handoff.at_iteration(
        turn.conversation_id, turn.iteration, background=executor._background_turn)
    if _auto_step.action == 'handoff':
        yield turn.track_yield({'type': 'text', 'content': _auto_step.text})
        yield turn.track_yield({'type': 'stream_end'})
        turn._inbox.stop()
        turn.flow = RETURN
        return
    if _auto_step.notice:
        model_message = (f"{model_message.strip()}\n\n{_auto_step.notice}"
                         if model_message else _auto_step.notice)

    # Inject warning message into conversation if needed
    if model_message:
        # Without placing the notice in the conversation the model
        # never sees it and cannot react to it.
        _notice = f"[System: {model_message.strip()}]"
        append_model_notice(turn.conversation, _notice)
        await asyncio.sleep(0.1)  # Ensure message is sent
            
    # Check for user feedback at the start of each iteration
    turn.flow = None
    async for _event in deliver_iteration_feedback(executor, turn):
        yield _event
    if turn.flow is RETURN:
        return
            
    # Log last 2 messages to debug conversation state
    if len(turn.conversation) >= 2:
        for i, msg in enumerate(turn.conversation[-2:]):
            role = msg.get('role', msg.get('type', 'unknown'))
            content = msg.get('content', '')
            content_preview = str(content)[:150] if content else 'empty'
            logger.debug(f"🔍 CONV_DEBUG: Message -{2-i}: role={role}, content_preview={content_preview}")
            
    turn.tools_executed_this_iteration = False  # Track if tools were executed in this iteration
    turn.blocked_tools_this_iteration = 0  # Track blocked tools to prevent runaway loops
    commands_this_iteration = []  # Track commands executed in this specific iteration
    turn.last_stop_reason = None  # Track whether model was cut off (max_tokens) or finished (end_turn)
    # Refusal detail for the recovery gate (app/utils/refusal_details.py).
    turn.last_stop_category = None
    turn.last_stop_explanation = None
    turn._first_content_at = None  # When this iteration's first content event arrived
    turn.non_retryable_error_surfaced = False  # Provider yielded a fatal ErrorEvent (e.g. CONTEXT_LIMIT)
    turn.thinking_signature_retry_pending = False  # Signature 400: thinking stripped, re-send
    turn.interrupted_resume_attempted = False  # At most one mid-stream resume per iteration
    turn.interrupted_stream_resumed = False  # A mid-stream fault was resumed and produced content
    turn.empty_tool_calls_this_iteration = 0  # Track empty tool calls in this iteration
    thinking_text = ""  # Track thinking/reasoning content (DeepSeek R1)
    turn.reasoning_content_text = ""  # Flat OpenAI-compatible reasoning for history replay (ds4/DeepSeek, GLM)
    turn.thinking_tag_opened = False  # Whether we've emitted the opening <thinking-data> tag
    # Completed signed thinking blocks from THIS iteration, echoed back
    # in the assistant turn so the model's reasoning survives the tool
    # round-trip instead of being re-derived from scratch each time.
    # Per-iteration by design: only the turn whose tool_use the pending
    # tool_result answers needs them, and nothing is persisted.
    turn.completed_thinking_blocks: List[Dict[str, Any]] = []
    # Tool-search blocks the API requires back verbatim (PassbackBlock);
    # echoed with the thinking blocks, never gated by the thinking switch.
    turn.passback_blocks: List[Dict[str, Any]] = []
    # Content-block index of the FIRST text block in this response —
    # ordering metadata for thinking passback.  The echoed assistant
    # turn must keep blocks in original order (interleaved thinking
    # sits BETWEEN tool_use blocks and may not be moved).
    turn.first_text_block_index = None
    turn.deferred_feedback_messages: List[str] = []  # Feedback caught during tool exec, injected after conversation is built
    turn.deferred_feedback_items: List[dict] = []  # The same feedback as drained items; acked when injected
    turn.continuation_happened = False  # Track if code block continuation occurred

    # Streaming repetition detection state (reset per iteration)
    from app.utils.repetition_guard import SentenceRepetitionGuard
    executor._repetition_guard = SentenceRepetitionGuard()
    executor._repetition_suppressed = False
            
    # Safety guard: prevent sending conversation ending with assistant message
    # to models that don't support assistant prefill (e.g. Opus 4 via Bedrock)
    if (turn.iteration > 0 and turn.conversation and
            turn.conversation[-1].get('role') == 'assistant' and
            not executor.model_config.get('supports_assistant_prefill', True)):
        logger.info(
            f"🛑 PREFILL_GUARD: Iteration {turn.iteration} would send conversation ending "
            f"with assistant message to non-prefill model. Ending stream."
        )
        yield {'type': 'stream_end'}
        turn.flow = BREAK
        return

    # Build provider-agnostic config for this iteration
    turn.provider_config = executor._build_provider_config(turn.iteration, turn.consecutive_empty_tool_calls)

    # Periodic tool-use reinforcement for long conversations.
    # After many iterations the model can drift into narrating tool
    # calls instead of invoking them.  A brief reminder every 15
    # iterations keeps it on track without cluttering short sessions.
    if turn.iteration > 0 and turn.iteration % 15 == 0 and turn.tools:
        # Only inject if the conversation doesn't already end with
        # a reinforcement message (avoid stacking them)
        last_content = turn.conversation[-1].get('content', '') if turn.conversation else ''
        if isinstance(last_content, str) and 'always use the provided tool calling API' not in last_content:
            turn.conversation.append(executor._build_tool_reminder_message())
            logger.info(
                f"🔄 REINFORCEMENT: Injected periodic tool-use reminder "
                f"at iteration {turn.iteration}"
            )

    # Apply throttle-driven token reduction if active
    if turn.throttle_state.get('max_output_tokens_override'):
        turn.provider_config.max_output_tokens = turn.throttle_state['max_output_tokens_override']
        executor._max_tokens_source = 'throttle'

    # Which setting chose this request's output limit: logged on the
    # first iteration and again whenever source or value changes.
    _mt_key = (getattr(executor, '_max_tokens_source', 'unknown'),
               turn.provider_config.max_output_tokens)
    if turn.iteration == 0 or _mt_key != getattr(executor, '_last_max_tokens_log', None):
        executor._last_max_tokens_log = _mt_key
        logger.info(
            "🎚️ MAX_TOKENS_SOURCE iteration=%s source=%s value=%s "
            "model_config_max=%s env=%s throttle_override=%s",
            turn.iteration, _mt_key[0], _mt_key[1],
            (executor.model_config or {}).get('max_output_tokens'),
            os.environ.get('ZIYA_MAX_OUTPUT_TOKENS'),
            turn.throttle_state.get('max_output_tokens_override'),
        )

    logger.debug(f"🔍 REQUEST_DEBUG: Iteration {turn.iteration}, provider={executor.provider.provider_name}")
    logger.debug(f"   Messages: {len(turn.conversation)}, max_tokens: {turn.provider_config.max_output_tokens}")
    turn.total_chars = executor._count_conversation_chars(turn.conversation)
    logger.debug(f"   Total conversation size: {turn.total_chars:,} chars across {len(turn.conversation)} messages")


async def prepare_stream(executor, turn):
    """Open the usage record and the per-iteration collections, then the provider stream."""
    turn.iteration_start_time = time.time()
                
    # Initialize tool_results early so it's available in exception handlers
    turn.tool_results = []
    tool_use_blocks = []
                
    # Track usage for this specific iteration
    turn.iteration_usage = IterationUsage()

    # Usage ledger: write the estimate row now so a call that
    # never returns usage (throttle, abort) still leaves an
    # italic trace.  Replaced with provider-reported counts
    # where iteration_usages is appended below.  chars/4 is a
    # deliberately cheap pre-flight figure; its status flag
    # says it is an estimate.
    from app.cost.meter import open_iteration as _usage_open
    # getattr: the executor is also built via __new__ in the
    # stream-loop harnesses and by callers that set model_id
    # directly, so endpoint/region may be absent.  The meter
    # already coerces a missing provider to "unknown".
    turn._usage_record_id = _usage_open(
        provider=getattr(executor, 'endpoint', None),
        model_id=getattr(executor, 'model_id', None),
        region=getattr(executor, 'region', None),
        conversation_id=turn.conversation_id, project_root=turn.project_root,
        iteration=turn.iteration, estimated_input_tokens=turn.total_chars // 4,
        is_delegate=turn.is_delegate)
                
    # Process this iteration's stream - collect ALL tool calls first
    turn.assistant_text = ""
    yielded_text_length = 0  # Track how much text we've yielded
    turn.all_tool_calls = []  # Collect all tool calls from this response
                
    turn.active_tools = {}
    expected_tools = set()
    turn.completed_tools = set()
    turn.skipped_tools = set()  # Track tools we're skipping due to limits
    turn.executed_tool_signatures = set()  # Track tool name + args to prevent duplicates
    # Tool calls whose execution is deferred to a single batch
    # dispatched after this iteration's content blocks close, so
    # consecutive read-only calls overlap (see app/tool_batch.py).
    turn.pending_tool_ctxs = []
    # The leading reads start as each tool_use block closes
    # (app/utils/tool_prestart.py).  A retried iteration lands here
    # again, so the previous attempt's calls are reaped first.
    from app.utils.tool_prestart import ToolPrestarter
    if turn._prestart is not None:
        await turn._prestart.discard()
    turn._prestart = ToolPrestarter()
                
    # Initialize content buffer and visualization detector
    turn.content_buffer = ""
    turn.viz_buffer = ""  # Track potential visualization blocks
    in_viz_block = False
                
    # Code block continuation tracking
    turn.code_block_tracker = {
        'in_block': False,
        'block_type': None,
        # Monotonic count of fence transitions (open / close /
        # implicit close+reopen). Used as a one-directional reset
        # signal for the non-prefill block-continuation stall cap.
        'fence_transitions': 0,
        'fence_indent': 0,
        'accumulated_content': ''
    }
                
    # Text delta processing state — shared across all text_delta
    # events within this iteration.
    from app.text_delta_processor import TextDeltaState
    turn._td_state = TextDeltaState(
        code_block_tracker=turn.code_block_tracker,
        iteration_start_time=turn.iteration_start_time,
        conversation_id=turn.conversation_id,
    )

    # Track event count for debugging
    turn.event_count = 0
                
    # Periodic feedback check state — check every 50 events
    # or every 2 seconds during text streaming
    turn._last_feedback_check_time = time.time()

    # Stream via provider — yields normalized StreamEvent objects
    # Stoppable so the repetition guard can close the upstream
    # stream (ending generation and its cost); the wrapper then
    # yields StreamEnd(stop_reason='repetition'), so the normal
    # message_stop handling below still runs.
    # Signed thinking is bound to the tools array as well as the
    # prefix ("The tools list differs from the one this block was
    # created with"): a load_server_tools rebuild or a retool
    # between requests invalidates every block echoed so far.
    from app.utils.thinking_signature import tools_fingerprint
    _tools_fp = tools_fingerprint(turn.bedrock_tools)
    if turn._thinking_tools_fp is not None and _tools_fp != turn._thinking_tools_fp:
        _n_tl = executor._strip_thinking_blocks(turn.conversation)
        if _n_tl:
            logger.info(
                "🧠 THINKING_TOOLS_CHANGED: tools array changed since the "
                "last request; removed %d echoed thinking block(s) "
                "(iteration=%s).", _n_tl, turn.iteration)
    turn._thinking_tools_fp = _tools_fp
    # A continuation re-sends these, so the blocks stay valid.
    executor._turn_request_tools = turn.bedrock_tools
    executor._turn_request_thinking = getattr(turn.provider_config, 'thinking', None)
    turn._provider_stream = StoppableStream(executor.provider.stream_response(
        turn.conversation, turn.system_content, turn.bedrock_tools, turn.provider_config
    ))
