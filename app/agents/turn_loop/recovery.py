"""A model call that raised.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Each function here is one phase: it reads and writes the turn's ``TurnState``.
"""
import asyncio
import time

from app.agents.turn_loop.state import CONTINUE, RETURN
from app.streaming_tool_executor import logger


async def recover_raised_context_limit(executor, turn, error_str):
    """A raised "prompt is too long": record the failure for the debug panel and the pressure, then try the in-place recovery (fold or shed, maybe move tools) and send again if it made room."""
    if turn.conversation_id and (
        "prompt is too long" in error_str
        or "Input is too long" in error_str
        or "exceed context limit" in error_str
    ):
        try:
            from app.utils.context_debug import record_failure
            _base_limit = executor.model_config.get('token_limit', 200000) if executor.model_config else 200000
            _eff_limit = (
                executor.model_config.get('extended_context_limit', _base_limit)
                if executor.model_config and executor.model_config.get('supports_extended_context')
                else _base_limit
            )
            record_failure(
                turn.conversation_id, turn.iteration,
                error_message=error_str,
                system_content=turn.system_content,
                conversation=turn.conversation,
                effective_limit=_eff_limit,
            )
        except Exception as _dbg_e:  # noqa: BLE001 - diagnostics must never break error handling
            logger.debug(f"context_debug.record_failure call failed (non-fatal): {_dbg_e}")
        # Providers that raise instead of yielding an ErrorEvent
        # land here; same record as the ErrorEvent branch.
        executor._record_overflow_pressure(turn.conversation_id, error_str)
        # And the same in-place recovery: fold (or, on a
        # person's turn, shed), then send again.
        from app.utils import overflow_resend
        _recovered = await overflow_resend.recover_async(
            turn.conversation_id, turn.conversation, turn.iteration, error_str,
            system_content=turn.system_content,
            background=executor._background_turn,
            all_tools=turn.all_tools, tools=turn.bedrock_tools,
            project_root=turn.project_root,
            allow_tool_move=not turn.tool_allowlist)
        if _recovered:
            if _recovered.get('retool'):
                # Unused tools were moved within reach.
                (turn.all_tools, turn.bedrock_tools, builtin_tool_names,
                 turn.internal_tool_names, turn.optional_only_tools) = await executor._load_and_prepare_tools(
                    turn.extra_tools, tool_allowlist=turn.tool_allowlist,
                    messages=turn.messages, project_root=turn.project_root,
                    conversation_id=turn.conversation_id,
                    tool_denylist=turn.tool_denylist,
                    unattended=turn.unattended,
                )
            yield turn.track_yield({'type': 'text', 'content': _recovered['line']})
            executor._cleanup_iteration_resources()
            turn.flow = CONTINUE
            return


async def retry_after_backoff(executor, turn, error_info):
    """A transient, throttled or timed-out call: tell the user once it is being retried, wait out the backoff, and repeat the iteration."""
    if (error_info['type'] in ('read_timeout', 'transient', 'throttling')
            and error_info['should_retry']):
        logger.warning(f"🔄 {error_info['type'].upper()}_RETRY: "
                      f"Attempt {turn.throttle_state['retry_count']}/{turn.throttle_state['max_retries']}, "
                      f"waiting {error_info['delay']}s before retry")
                    
        yield {
            'type': 'heartbeat', 'heartbeat': True,
            'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms"
        }
                    
        # Said for the first attempts only: a connection episode
        # can run to dozens, and each line stays in the answer.
        if (turn.assistant_text.strip()
                and turn.throttle_state['retry_count'] <= turn.throttle_state['max_retries']):
            label = {'transient': 'Service temporarily unavailable',
                     'throttling': 'Rate limited'}.get(
                         error_info['type'], 'Connection timed out')
            yield {
                'type': 'text',
                'content': f'\n\n⏳ *{label}, retrying...*\n\n',
                'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms"
            }
                    
        await asyncio.sleep(error_info['delay'])
        executor._cleanup_iteration_resources()
        turn.flow = CONTINUE  # Retry same iteration
        return


async def recover_from_error(executor, turn, e):
    """A model call raised: recover from a context overflow, retry what is transient,
    wait out a lapsed credential, or report the error and end the turn."""
    # which triages throttling, auth, transient, read-timeout, and generic errors
    error_str = str(e)
    # One line per failure.  The traceback goes to debug here and
    # to error below, once the failure is known not to be retried:
    # a read timeout retried five times printed five full urllib3
    # stacks and nothing that said what was wrong.
    logger.warning(f"Error in stream_with_tools iteration {turn.iteration}: {error_str}")
    logger.debug(f"stream_with_tools iteration {turn.iteration} traceback", exc_info=e)
                
    # A "prompt is too long" / context-limit rejection is raised
    # synchronously by the provider client BEFORE any streaming
    # begins, so no UsageEvent ever reaches _handle_usage_event
    # and record_iteration() never fires for this attempt — the
    # exact gap that left the debug panel empty for a retry that
    # failed on token count while working fine for an ordinary
    # successful turn. record_failure() is the dedicated,
    # always-persisting fallback for precisely this case.
    turn.flow = None
    async for _event in recover_raised_context_limit(executor, turn, error_str):
        yield _event
    if turn.flow is CONTINUE:
        return

    # Classify error and determine handling strategy
    error_info = executor._classify_and_handle_error(
        e, error_str, turn.iteration, turn.tool_results,
        turn.throttle_state, turn.inter_tool_delay,
        turn.iteration_usages, turn.provider_config
    )
    # A Bedrock read timeout while the credential has expired
    # looks exactly like a slow endpoint.  Ask before retrying.
    if error_info['type'] == 'read_timeout':
        _auth_help = await executor._credential_failure_behind_timeout(turn.iteration)
        if _auth_help:
            from app.utils.infra_errors import authorization_denial
            _probe_denial = authorization_denial(_auth_help)
            error_info = (
                executor._authz_error_info(_probe_denial, error_str, message=_auth_help)
                if _probe_denial else executor._auth_error_info(_auth_help, error_str))
    if error_info['type'] == 'generic':
        logger.error(f"Unrecoverable error in stream_with_tools iteration "
                     f"{turn.iteration}: {error_str}", exc_info=e)
    elif not error_info['should_retry']:
        logger.error(f"{error_info['type']} error in stream_with_tools iteration "
                     f"{turn.iteration}, not retried: {error_str}")
                
    # 'throttling' is retried only for the conversation that has
    # priority (see _classify_and_handle_error).
    turn.flow = None
    async for _event in retry_after_backoff(executor, turn, error_info):
        yield _event
    if turn.flow is CONTINUE:
        return
                
    # Non-retryable: yield error chunk and return
    from app.utils.context_debug import is_context_overflow_error
    # A person's turn that lost its credential after doing work
    # waits for it and repeats this model call.
    if error_info['type'] == 'auth' and executor._auth_wait_applies(
            turn.conversation_id, turn.iteration, unattended=turn.unattended,
            is_delegate=turn.is_delegate, throttle_state=turn.throttle_state):
        _auth_resumed = False
        async for _aev in executor._hold_for_credentials(
                turn.iteration, turn.throttle_state,
                lambda: bool(turn._pending_feedback) or (
                    turn.cancel_event is not None and turn.cancel_event.is_set())):
            if _aev.get('type') == executor._AUTH_WAIT_DECISION:
                _auth_resumed = _aev['resume']
            else:
                yield _aev
        if _auth_resumed:
            executor._cleanup_iteration_resources()
            turn.flow = CONTINUE  # Repeat the same iteration
            return
    if is_context_overflow_error(error_str) and executor._background_turn:
        # Tagged for the client (see the ErrorEvent branch above).
        from app.utils.provider_error_chunks import build_context_limit_chunk
        yield build_context_limit_chunk(error_str)
        turn.flow = RETURN
        return
    if is_context_overflow_error(error_str):
        from app.utils import overflow_collect
        _ov_chunk = overflow_collect.error_chunk(
            turn.conversation_id, turn.conversation, turn.system_content,
            turn.iteration, error_str, project_root=turn.project_root,
            all_tools=turn.all_tools, tools=turn.bedrock_tools)
        if _ov_chunk:
            yield _ov_chunk
            turn.flow = RETURN
            return
    yield error_info['error_chunk']
    if error_info['type'] == 'auth':
        logger.info(f"🔐 AUTH_ERROR: Yielded authentication error chunk")
    turn.flow = RETURN
    return
