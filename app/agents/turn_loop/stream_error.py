"""An error event in a model call's stream.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Called by ``stream.consume_stream``.
"""
import time

from app.agents.turn_loop.state import BREAK
from app.providers.base import ErrorType, ProviderStreamError
from app.streaming_tool_executor import logger
from app.utils.install_integrity import missing_install_message
from app.utils.provider_error_chunks import build_provider_error_chunk


async def resume_interrupted_reply(executor, turn, stream_event):
    """A transient fault cut the stream after text was shown: rewind to the last complete line and resume with that text as the prefill, once per iteration; if the resume adds nothing, show the original error."""
    turn.interrupted_resume_attempted = True
    logger.warning(
        f"🩹 RESUME_INTERRUPTED: "
        f"{stream_event.error_type.name} mid-stream after "
        f"{len(turn.assistant_text)} chars — resuming from the "
        f"last complete line instead of ending the turn"
    )
    # Send what the display buffers still hold, so
    # the consumer has all of assistant_text before
    # it is told what to drop.  Unsent, that text
    # never reached the consumer at all.
    if hasattr(executor, '_content_optimizer'):
        _r_held = executor._content_optimizer.flush_remaining()
        if _r_held:
            executor._update_code_block_tracker(_r_held, turn.code_block_tracker)
            yield turn.track_yield({
                'type': 'text',
                'content': _r_held,
                'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms",
            })
    _r_before = turn.assistant_text
    _r_lines = turn.assistant_text.split('\n')
    if _r_lines and _r_lines[-1].strip():
        _r_lines = _r_lines[:-1]
    turn.assistant_text = '\n'.join(_r_lines)
    yield turn.track_yield({
        'type': 'continuation_rewind',
        'rewind_line': len(_r_lines),
        # See app/utils/continuation_rewind.py.
        'drop_tail': _r_before[len(turn.assistant_text):],
        'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms",
    })
    _resume_had_content = False
    async for _r_chunk in executor._continue_incomplete_code_block(
        turn.conversation, turn.code_block_tracker, turn.system_content,
        turn.mcp_manager, turn.iteration_start_time, turn.assistant_text,
        resume_prompt=(
            "Your previous response was cut off mid-stream "
            "by a transient network or server fault — not "
            "because you had finished. Continue from exactly"
            " where the text above stops. Do not repeat, "
            "restate, or summarize what is already there, "
            "and do not start over; if it stopped "
            "mid-sentence or mid-structure, pick up at that"
            " exact point."
        ),
        strip_leading_fence=False,
    ):
        if _r_chunk.get('content'):
            _resume_had_content = True
            executor._update_code_block_tracker(
                _r_chunk['content'], turn.code_block_tracker)
            turn.assistant_text += _r_chunk['content']
        yield _r_chunk
    if _resume_had_content:
        turn.interrupted_stream_resumed = True
    else:
        # The resume bought nothing — surface the
        # original fault instead of silently
        # truncating the turn.
        logger.warning(
            "🩹 RESUME_INTERRUPTED: resume produced no "
            "content — surfacing original error"
        )
        turn.non_retryable_error_surfaced = True
        yield build_provider_error_chunk(
            stream_event.message,
            error_type=stream_event.error_type)
    turn.flow = BREAK
    return


async def recover_from_context_limit(executor, turn, stream_event):
    """The provider refused the request as too long: record the pressure, then try in order the in-place recovery (fold or shed, maybe move tools out of reach), the unattended ladder, and the handoff path; any of them that succeeds sends the request again."""
    if stream_event.error_type == ErrorType.CONTEXT_LIMIT:
        executor._record_overflow_pressure(turn.conversation_id, stream_event.message)
        # Make room in place first: fold older tool
        # output, then (a person's turn) drop the
        # results this request added; send once more.
        from app.utils import overflow_resend
        _recovered = await overflow_resend.recover_async(
            turn.conversation_id, turn.conversation, turn.iteration,
            stream_event.message, system_content=turn.system_content,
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
            turn.thinking_signature_retry_pending = True
            turn.flow = BREAK
            return
        # An unattended turn decides for itself: the
        # planner's plan is applied (files to handles,
        # mute, shed, drop files) and the request sent
        # again; or a trimmed file set is left for the
        # handoff below; or, when nothing fits, the
        # parent is told and the turn ends.
        from app.utils import overflow_unattended
        _un = await overflow_unattended.recover(
            turn.conversation_id, turn.conversation, turn.iteration,
            stream_event.message, system_content=turn.system_content,
            project_root=turn.project_root,
            all_tools=turn.all_tools, tools=turn.bedrock_tools,
            background=executor._background_turn)
        if _un and _un['action'] == 'resume':
            turn.system_content = _un['system_content']
            if _un.get('retool'):
                (turn.all_tools, turn.bedrock_tools, builtin_tool_names,
                 turn.internal_tool_names, turn.optional_only_tools) = await executor._load_and_prepare_tools(
                    turn.extra_tools, tool_allowlist=turn.tool_allowlist,
                    messages=turn.messages, project_root=turn.project_root,
                    conversation_id=turn.conversation_id,
                    tool_denylist=turn.tool_denylist,
                    unattended=turn.unattended,
                )
            yield turn.track_yield({'type': 'text', 'content': _un['line']})
            turn.thinking_signature_retry_pending = True
            turn.flow = BREAK
            return
        # An unattended turn the provider refuses cannot go
        # on.  The tool results this request added are
        # removed and the model is asked for its handoff
        # draft; the smaller request is sent once more.
        from app.utils import auto_handoff
        if (not (_un and _un['action'] == 'stop')
                and await auto_handoff.on_rejection(
                turn.conversation_id, turn.conversation, turn.iteration,
                stream_event.message,
                background=executor._background_turn)):
            turn.thinking_signature_retry_pending = True
            turn.flow = BREAK
            return


async def show_stream_error(executor, turn, stream_event):
    """Any other provider error: a pruned installation is named as such; a refused prompt on a background turn is tagged for its client; a person's refused prompt mid-turn is held for their choice (and sent again if they choose to resume); otherwise the error is shown."""
    _install_msg = missing_install_message(stream_event.message)
    if _install_msg:
        # Install removed under the running server
        # (upgrade pruned the old venv): say so.
        yield {
            'type': 'error', 'error_type': 'installation_changed',
            'content': _install_msg, 'detail': stream_event.message,
            'can_retry': False,
        }
    else:
        # Tags recognisable provider messages (e.g. a
        # local server's memory ceiling) so the
        # frontend can show a specific banner instead
        # of the generic collapsed error block.
        # A refused prompt that could not be
        # recovered: the error carries the recovery
        # record, which the client shows as a card.
        _ov_chunk = None
        if (stream_event.error_type == ErrorType.CONTEXT_LIMIT
                and not executor._background_turn):
            from app.utils import overflow_collect
            _ov_chunk = overflow_collect.error_chunk(
                turn.conversation_id, turn.conversation, turn.system_content,
                turn.iteration, stream_event.message,
                project_root=turn.project_root,
                all_tools=turn.all_tools, tools=turn.bedrock_tools)
        elif stream_event.error_type == ErrorType.CONTEXT_LIMIT:
            # A background turn (the handoff draft) is not
            # recovered or held; the client falls back to a
            # drafter conversation.  Tagged so it classifies
            # on error_type, not on the provider's text.
            from app.utils.provider_error_chunks import build_context_limit_chunk
            _ov_chunk = build_context_limit_chunk(stream_event.message)
        # Mid-turn, on a turn a person sent: keep
        # the turn open while they choose on the
        # card, then apply the choice and re-send.
        _ov_resume = _ov_quiet = _ov_retool = False
        if (_ov_chunk and turn.iteration > 0 and not turn.unattended
                and not turn.is_delegate and not executor._background_turn):
            from app.utils import overflow_hold
            async for _hev in overflow_hold.hold_turn(
                    turn.conversation_id, turn.conversation, turn.system_content, _ov_chunk,
                    cancel_requested=lambda: bool(turn._pending_feedback) or (
                        turn.cancel_event is not None and turn.cancel_event.is_set()),
                    project_root=turn.project_root,
                    all_tools=turn.all_tools, tools=turn.bedrock_tools):
                if _hev.get('type') == overflow_hold.DECISION:
                    _ov_resume = _hev['resume']
                    _ov_quiet = _hev['quiet']
                    if _ov_resume:
                        turn.system_content = _hev['system_content']
                        _ov_retool = bool(_hev.get('retool'))
                        yield turn.track_yield({'type': 'text', 'content': _hev['line']})
                else:
                    yield _hev
        if _ov_resume:
            turn.non_retryable_error_surfaced = False
            turn.thinking_signature_retry_pending = True
            if _ov_retool:
                # The resume moved unused tools within reach.
                (turn.all_tools, turn.bedrock_tools, builtin_tool_names,
                 turn.internal_tool_names, turn.optional_only_tools) = await executor._load_and_prepare_tools(
                    turn.extra_tools, tool_allowlist=turn.tool_allowlist,
                    messages=turn.messages, project_root=turn.project_root,
                    conversation_id=turn.conversation_id,
                    tool_denylist=turn.tool_denylist,
                    unattended=turn.unattended,
                )
        elif not _ov_quiet:
            yield _ov_chunk or build_provider_error_chunk(
                stream_event.message,
                error_type=stream_event.error_type)


async def wait_out_lapsed_credential(executor, turn, stream_event):
    """The credential lapsed: a person's turn that already did work waits for it to be renewed and sends the request again; otherwise the credential help is shown."""
    _auth_resumed = False
    if executor._auth_wait_applies(
            turn.conversation_id, turn.iteration, unattended=turn.unattended,
            is_delegate=turn.is_delegate, throttle_state=turn.throttle_state):
        async for _aev in executor._hold_for_credentials(
                turn.iteration, turn.throttle_state,
                lambda: bool(turn._pending_feedback) or (
                    turn.cancel_event is not None and turn.cancel_event.is_set())):
            if _aev.get('type') == executor._AUTH_WAIT_DECISION:
                _auth_resumed = _aev['resume']
            else:
                yield _aev
    if _auth_resumed:
        # The re-send path the signature retry uses.
        turn.non_retryable_error_surfaced = False
        turn.thinking_signature_retry_pending = True
        turn.flow = BREAK
        return
    # Route through the same credential-help
    # template every other auth-error surface
    # uses, instead of showing raw provider text.
    from app.plugins import get_active_auth_provider
    _auth_provider = get_active_auth_provider()
    _help = (_auth_provider.get_credential_help_message()
              if _auth_provider else stream_event.message)
    yield {
        'type': 'error', 'error': 'authentication_error',
        'error_type': 'authentication_error',
        'content': _help, 'detail': stream_event.message,
        'can_retry': True, 'retry_message': _help,
    }


async def handle_stream_error(executor, turn, stream_event):
    """The provider reported an error in the stream: raise what the loop retries, resume
    an interrupted reply, recover from a context overflow or a lapsed credential, or
    show the error and stop reading."""
    if stream_event.retryable:
        # Raise so the outer except handler applies
        # intelligent throttle backoff and retry logic
        raise ProviderStreamError(stream_event)
    elif (stream_event.resumable
          and turn.assistant_text.strip()
          and not turn.interrupted_resume_attempted):
        # A transient fault cut the stream short AFTER
        # partial text was emitted.  The provider cannot
        # retry — a from-scratch retry would append a
        # second full response to the text the consumer
        # already accumulated — but WE own that text, so
        # rewind to the last complete line and resume via
        # the same prefill machinery the unclosed-fence
        # continuation path uses.
        turn.flow = None
        async for _event in resume_interrupted_reply(executor, turn, stream_event):
            yield _event
        if turn.flow is BREAK:
            return
    else:
        # A signed thinking block whose prefix was
        # rewritten after it was produced fails the whole
        # request.  Without the echoed thinking the same
        # request is valid, so strip it and re-send once
        # instead of ending the turn.
        from app.utils.thinking_signature import is_thinking_signature_error
        if (turn.thinking_signature_retries < 3
                and not turn.assistant_text
                and is_thinking_signature_error(stream_event.message)):
            turn.thinking_signature_retries += 1
            _n_sig = executor._strip_thinking_blocks(turn.conversation)
            if _n_sig:
                turn.thinking_signature_retry_pending = True
                logger.warning(
                    "🧠 THINKING_SIGNATURE_RETRY: request rejected "
                    "(%s); removed %d echoed thinking block(s), "
                    "retrying once (iteration=%s).",
                    stream_event.message[:200], _n_sig, turn.iteration,
                )
                turn.flow = BREAK
                return
        turn.flow = None
        async for _event in recover_from_context_limit(executor, turn, stream_event):
            yield _event
        if turn.flow is BREAK:
            return
        # Non-retryable (e.g. CONTEXT_LIMIT) — surface to user
        turn.non_retryable_error_surfaced = True
        from app.utils.infra_errors import authorization_denial
        _authz = authorization_denial(stream_event.message or "")
        if _authz:
            from app.plugins import get_active_auth_provider as _authz_provider
            yield executor._authz_error_info(
                _authz, stream_event.message,
                _authz_provider())['error_chunk']
        elif stream_event.error_type == ErrorType.AUTH:
            # A person's turn that has done work waits
            # for the credential and repeats this call.
            turn.flow = None
            async for _event in wait_out_lapsed_credential(executor, turn, stream_event):
                yield _event
            if turn.flow is BREAK:
                return
        else:
            async for _event in show_stream_error(executor, turn, stream_event):
                yield _event
        turn.flow = BREAK
        return
