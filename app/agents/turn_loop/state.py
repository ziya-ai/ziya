"""What the phases of one turn share.

``run_turn`` (``loop.py``) makes one ``TurnState`` per turn and hands it to
every phase.  A value is here when it has to outlive the phase call that
sets it: the conversation being built, the tool set, the retry and stall
counters, and what one model call produced for the phases after it.  The
fields are declared below in four groups, by how long a value lives.  They
are declarations only: a field has no value until a phase sets it.

A phase cannot ``continue`` or ``break`` the loop it is called from, so it
sets ``flow`` and returns, and the caller does it.  The same holds one level
down: ``stream.consume_stream`` reads the provider's events in a loop of its
own, and the handlers it calls use ``flow`` for that loop.  ``flow`` means
something only straight after the call that set it; every caller clears it
before the call.
"""
from __future__ import annotations

import asyncio
import enum
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

if TYPE_CHECKING:
    from app.agents.turn_loop.feedback import FeedbackInbox
    from app.streaming_tool_executor import IterationUsage


class Flow(enum.Enum):
    CONTINUE = "continue"      # start the next iteration
    BREAK = "break"            # leave the iteration loop
    RETURN = "return"          # end the turn's generator here


CONTINUE, BREAK, RETURN = Flow.CONTINUE, Flow.BREAK, Flow.RETURN


class TurnArguments:
    """What the caller asked for: the arguments of ``run_turn``."""
    messages: List[Dict[str, Any]]
    tools: Optional[List]
    conversation_id: Optional[str]
    project_root: Optional[str]
    is_delegate: bool
    extra_tools: Optional[List]
    cancel_event: Optional[asyncio.Event]
    tool_allowlist: Optional[List[str]]
    interactive: bool
    tool_denylist: Optional[List[str]]
    unattended: bool
    feedback_key: Optional[str]
    hold_for_diff_apply: bool
    _monitor_holder: Optional[List[Optional[asyncio.Task]]]


class TurnSetup:
    """Set by ``begin_turn`` and not rebound afterwards.  The lists and dicts
    among them are filled as the turn goes (the conversation, usage records)."""
    _fb_key: Optional[str]  # names the feedback list this turn drains
    _inbox: FeedbackInbox
    _drain_pending_feedback: Any
    _poll_for_feedback: Any
    stream_metrics: dict
    track_yield: Callable[[dict], dict]  # counts an event in stream_metrics and returns it
    mcp_manager: Any
    conversation: List[Dict[str, Any]]  # what the next model call is sent
    recent_commands: list  # Track recent commands to prevent duplicates
    _serial_reads: Any
    _repeat_calls: Any  # RepeatedCallTracker (app/utils/repeated_calls.py)
    throttle_state: dict
    inter_tool_delay: dict
    cumulative_usage: IterationUsage
    iteration_usages: List[IterationUsage]
    max_iterations: int
    _pct_warnings_fired: set
    _grace_probe: Any
    _BLOCK_CONTINUE_BIG_OUTPUT: int  # chars; large round = progress hedge
    _research_gate_state: Any
    _pending_feedback: List[dict]
    calibrator: Any
    model_family: str


class TurnCarried:
    """Set by ``begin_turn`` and changed by later phases: carried from one
    iteration to the next (the tool set, retry and stall counters, the
    diff-apply hold)."""
    _mcp_loaded_this_turn: set
    all_tools: list
    bedrock_tools: list  # the tool definitions as sent to the provider
    internal_tool_names: Any
    optional_only_tools: Any
    system_content: Optional[str]
    consecutive_empty_tool_calls: int  # Track empty tool calls to break loops
    consecutive_blocked_calls: int
    _repeat_stop: Optional[Dict[str, Any]]  # set when repeated calls must end the turn
    should_establish_baseline: bool
    hallucination_retries: int
    textonly_grace_used: int
    empty_completion_retry_used: int
    oversized_output_used: int
    refusal_rungs_used: int
    refusal_retries_sent: int
    thinking_signature_retries: int
    _thinking_tools_fp: Optional[Any]
    block_continue_stalls: int
    prev_fence_transitions: int
    intent_stalls: int
    tools_since_intent_continue: bool
    _prestart: Optional[Any]
    _dw_since: Optional[int]  # apply-ledger sequence the diff-apply hold counts from; None = no hold
    _dw_conv_start: int
    _dw_bounds: list
    _dw_note: Optional[str]


class IterationState:
    """What one iteration works with.  Every field is set afresh,
    unconditionally, at the top of each iteration by ``iteration_head`` or
    ``prepare_stream``, so none holds the last iteration's value beyond that
    point.  Two exceptions: ``iteration`` is the loop variable, and
    ``_refused_mid_output`` is set by ``run_pending_tools`` before anything
    reads it.
    (tests/test_turn_loop_state.py checks all of this against the phases.)"""
    iteration: int  # 0-based; the loop variable of ``run_turn``
    hallucination_this_iteration: bool
    parrot_match_this_iteration: Optional[Dict[str, Any]]
    tools_executed_this_iteration: bool  # Track if tools were executed in this iteration
    blocked_tools_this_iteration: int  # Track blocked tools to prevent runaway loops
    last_stop_reason: Optional[Any]  # Track whether model was cut off (max_tokens) or finished (end_turn)
    last_stop_category: Optional[Any]
    last_stop_explanation: Optional[Any]
    _first_content_at: Optional[Any]  # When this iteration's first content event arrived
    non_retryable_error_surfaced: bool  # Provider yielded a fatal ErrorEvent (e.g. CONTEXT_LIMIT)
    thinking_signature_retry_pending: bool  # Signature 400: thinking stripped, re-send
    interrupted_resume_attempted: bool  # At most one mid-stream resume per iteration
    interrupted_stream_resumed: bool  # A mid-stream fault was resumed and produced content
    empty_tool_calls_this_iteration: int  # Track empty tool calls in this iteration
    reasoning_content_text: str  # Flat OpenAI-compatible reasoning for history replay (ds4/DeepSeek, GLM)
    thinking_tag_opened: bool  # Whether we've emitted the opening <thinking-data> tag
    completed_thinking_blocks: List[Dict[str, Any]]
    passback_blocks: List[Dict[str, Any]]
    first_text_block_index: Optional[Any]
    deferred_feedback_messages: List[str]
    deferred_feedback_items: List[dict]  # The same feedback as drained items; acked when injected
    continuation_happened: bool  # Track if code block continuation occurred
    provider_config: Any
    total_chars: Any
    iteration_start_time: float
    tool_results: list
    iteration_usage: IterationUsage
    _usage_record_id: Any
    assistant_text: str
    all_tool_calls: list  # Collect all tool calls from this response
    active_tools: dict
    completed_tools: set
    skipped_tools: set  # Track tools we're skipping due to limits
    executed_tool_signatures: set  # Track tool name + args to prevent duplicates
    pending_tool_ctxs: list
    content_buffer: str
    viz_buffer: str  # Track potential visualization blocks
    code_block_tracker: dict
    _td_state: Any
    event_count: int
    _last_feedback_check_time: float
    _provider_stream: Any
    _refused_mid_output: bool  # the provider refused after output had started


class TurnState(TurnArguments, TurnSetup, TurnCarried, IterationState):
    flow = None

    def __getattr__(self, name):
        # Reached only for a value no phase has set yet.  That was an unbound
        # local of the loop, and the code that expects it (``except
        # NameError``) still does.
        raise UnboundLocalError(f"the turn has no value for {name!r} yet")
