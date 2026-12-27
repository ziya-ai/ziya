"""What a turn sets up before its first model call.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Each function here is one phase: it reads and writes the turn's ``TurnState``.
"""
import json
import time
from typing import List

from app.agents.turn_loop.feedback import FeedbackInbox
from app.agents.turn_loop.state import RETURN
from app.config.env_registry import ziya_env
from app.streaming_tool_executor import IterationUsage, logger
from app.utils.research_gate import GateState


def open_feedback_and_metrics(executor, turn):
    """The turn's feedback inbox on the shared pending list, whether this is a background turn, and the event counter every yielded event goes through (track_yield)."""
    turn._fb_key = turn.feedback_key or turn.conversation_id
    # A background turn (app/utils/background_turn.py) runs beside the
    # conversation's own turn and leaves the records that turn keeps by
    # conversation id alone.
    from app.utils import background_turn as _bg_turn
    executor._background_turn = _bg_turn.owns_key(turn.feedback_key, turn.conversation_id)
    if turn._fb_key:
        from app.server import pending_feedback_lists
        turn._pending_feedback: List[dict] = pending_feedback_lists.setdefault(
            turn._fb_key, [])
    else:
        turn._pending_feedback = []
    # The monitor task, drain and poll (app/agents/turn_loop/feedback.py).
    # The names below are the loop's long-standing handles on them.
    turn._inbox = FeedbackInbox(turn._fb_key, turn._pending_feedback)

    turn._drain_pending_feedback = turn._inbox.drain
    turn._poll_for_feedback = turn._inbox.poll

    # Initialize streaming metrics
    turn.stream_metrics = {
        'events_sent': 0,
        'bytes_sent': 0,
        'chunk_sizes': [],
        'start_time': time.time()
    }
        
    def track_yield(event_data):
        """Track metrics for yielded events"""
        # SDO-183: Strip hidden characters from model output before sending
        # to the user, preventing exfiltration via Unicode tag smuggling.
        if isinstance(event_data, dict):
            content = event_data.get('content')
            if isinstance(content, str):
                from app.mcp.response_validator import sanitize_text
                event_data['content'] = sanitize_text(content)

        chunk_size = len(json.dumps(event_data))
        turn.stream_metrics['events_sent'] += 1
        turn.stream_metrics['bytes_sent'] += chunk_size
        # Keep only the last 100 chunk sizes to avoid unbounded list growth
        chunk_sizes = turn.stream_metrics['chunk_sizes']
        chunk_sizes.append(chunk_size)
        if len(chunk_sizes) > 100:
            del chunk_sizes[:len(chunk_sizes) - 100]
            
        if turn.stream_metrics['events_sent'] % 100 == 0:
            logger.debug(f"📊 Stream metrics: {turn.stream_metrics['events_sent']} events, "
                       f"{turn.stream_metrics['bytes_sent']} bytes, "
                       f"avg={turn.stream_metrics['bytes_sent']/turn.stream_metrics['events_sent']:.2f}")
        return event_data
    turn.track_yield = track_yield


async def load_tools_and_conversation(executor, turn):
    """The tool set the model is offered, the MCP manager, the conversation and system prompt built from the request (off the event loop), and the note on diffs applied since the last turn."""
    if turn.conversation_id:
        try:
            from app.context import set_conversation_id
            set_conversation_id(turn.conversation_id)
        except ImportError:
            pass

    # Extended context handling for sonnet4.5
    if turn.conversation_id:
        logger.debug(f"🔍 EXTENDED_CONTEXT: Processing conversation_id = {turn.conversation_id}")
        # Set conversation_id in custom_bedrock module global so CustomBedrockClient can use it
        try:
            import app.utils.custom_bedrock as custom_bedrock_module
            custom_bedrock_module._current_conversation_id = turn.conversation_id
            logger.debug(f"🔍 EXTENDED_CONTEXT: Set module global conversation_id")
        except (ImportError, AttributeError) as e:
            logger.warning(f"🔍 EXTENDED_CONTEXT: Could not set conversation_id: {e}")
        
    # Load and prepare tools
    # MCP servers loaded by load_server_tools during this turn (the loader
    # writes the chat record; this only decides whether to rebuild).
    turn._mcp_loaded_this_turn: set = set()
    turn.all_tools, turn.bedrock_tools, builtin_tool_names, turn.internal_tool_names, turn.optional_only_tools = await executor._load_and_prepare_tools(
        turn.extra_tools, tool_allowlist=turn.tool_allowlist,
        messages=turn.messages, project_root=turn.project_root, conversation_id=turn.conversation_id,
        tool_denylist=turn.tool_denylist,
        unattended=turn.unattended,
    )
    from app.mcp.enhanced_tools import DirectMCPTool
    from app.mcp.manager import get_mcp_manager
    turn.mcp_manager = get_mcp_manager()

    # F-010: reset the per-turn tool-call ceiling at the start of every
    # turn so the circuit breaker bounds a single runaway burst rather
    # than lifetime usage (which would lock long conversations out).
    # A background turn is counted under its own key (app/tool_execution.py)
    # and resets that key; the conversation's own turn's count is left alone.
    if turn.conversation_id and hasattr(turn.mcp_manager, "reset_turn_tool_count"):
        turn.mcp_manager.reset_turn_tool_count(
            turn._fb_key if executor._background_turn else turn.conversation_id)

    # Build conversation from messages, on the turn pool: every message
    # goes through the garbled-text sanitizer, pure Python at about
    # 116 ms per MB of history, which on the event loop held every
    # other request at the start of each turn (stall report of 2026-12-06).
    from app.utils.turn_executor import run_on_turn_executor
    turn.conversation, turn.system_content = await run_on_turn_executor(
        executor._build_conversation_from_messages, turn.messages)
    logger.debug(f"🔍 STREAMING_TOOL_EXECUTOR: Built conversation with {len(turn.conversation)} messages")

    # Applies made since the model's last turn (app/utils/apply_ledger.py).
    # A diff applied after its turn ended reached nobody, so the model
    # could not tell "applied" from "still waiting".  Same opt-in as the
    # diff-apply hold below: only the web chat has Apply buttons.
    if turn.hold_for_diff_apply and turn.conversation_id and not turn.unattended and not turn.is_delegate:
        try:
            from app.utils import apply_ledger as _al_turn
            _apply_note = _al_turn.begin_turn(turn.conversation_id, turn.conversation)
            if _apply_note:
                logger.info("⧗ DIFF_APPLY_NOTE: told the model about applies since its last turn "
                            "(%d line(s))", _apply_note.count("\n"))
        except Exception as _al_err:  # noqa: BLE001 -- a status note must never break a turn
            logger.debug(f"apply status note skipped: {_al_err!r}")


def init_counters_and_baseline(executor, turn):
    """Per-turn trackers and counters (empty and blocked calls, serial reads, repeated calls), the throttle and inter-tool delay state, usage totals, and whether this turn measures a token baseline."""
    turn.recent_commands = []  # Track recent commands to prevent duplicates
    using_extended_context = False  # Track if we've enabled extended context
    turn.consecutive_empty_tool_calls = 0  # Track empty tool calls to break loops
    # Cross-iteration repeat-block tracking. The per-call repetitive guard
    # (_is_repetitive_call) refuses a call but cannot end the loop — the
    # model just retries the block next iteration. This counter persists
    # ACROSS iterations and drives a stop-and-summarize recovery injection.
    turn.consecutive_blocked_calls = 0
    # One-read-per-message tracker (app/utils/serial_reads_nudge.py).  The
    # batch runner overlaps reads issued in the same message; this notes,
    # in the tool-result turn, when the model keeps issuing them one per
    # message instead.  Per stream so the streak spans iterations.
    from app.utils.serial_reads_nudge import SerialReadTracker
    turn._serial_reads = SerialReadTracker()
    # Same call, same result, again (app/utils/repeated_calls.py): notes,
    # then the turn is ended.  ``_repeat_stop`` is set when it must end.
    from app.utils.repeated_calls import RepeatedCallTracker
    turn._repeat_calls = RepeatedCallTracker()
    turn._repeat_stop = None
        
    # Intelligent throttle backoff state
    turn.throttle_state = {
        'retry_count': 0,
        'max_retries': 5,
        # Credential waits in a row (_hold_for_credentials).
        'auth_waits': 0,
        # Separate budget for "Model produced invalid sequence" (see
        # _classify_and_handle_error): one re-sample covers a glitch.
        'model_output_retries': 0,
        'max_model_output_retries': 1,
        'base_delay': 2,
        'last_cache_efficiency': 0.0,
        'cache_working': None,  # None=unknown, True=working, False=broken
        'output_tokens_reduction_factor': 1.0,
        'max_output_tokens_override': None,
    }
        
    # Adaptive inter-tool delay — sliding window that collapses toward
    # 0.1s when things are smooth and grows when throttling is detected.
    turn.inter_tool_delay = {
        'current': 0.1,      # Starting delay (seconds) — minimal, grows on throttle
        'min': 0.1,          # Floor — never go below this
        'max': 3.0,          # Ceiling — cap even under heavy throttling
        'decay_factor': 0.6, # Multiply by this on each success (shrinks fast)
        'growth_factor': 2.5,# Multiply by this on each throttle (grows fast)
        'last_was_throttled': False,
    }

    # Track cumulative usage across all iterations
    turn.cumulative_usage = IterationUsage()
    turn.iteration_usages: List[IterationUsage] = []
        
    # Check if baseline needs to be established
    # Only run baseline if:
    # 1. We have calibration loaded
    # 2. The baseline for this model family is NOT already established
    # 3. This is the first iteration of the first request
    turn.should_establish_baseline = False
    if turn.conversation_id and turn.system_content:
        try:
            from app.utils.token_calibrator import get_token_calibrator
            turn.calibrator = get_token_calibrator()
                
            from app.agents.models import ModelManager
            endpoint = getattr(executor, 'endpoint', None) or ziya_env("ZIYA_ENDPOINT")
            model_name = ziya_env("ZIYA_MODEL")
            model_config = ModelManager.get_model_config(endpoint, model_name)
            turn.model_family = model_config.get('family', 'claude')
                
            # Probe only for a tool set that has not been measured.  One
            # measured before is restored from the calibrator: conversations
            # with different tool sets share the family's baseline, and
            # each used to invalidate the other's and probe again.
            from app.utils.mcp_ondemand import in_context_tools
            _in_context_tools = in_context_tools(turn.bedrock_tools)
            # The usage handler reads this stream's baseline by tool set:
            # the family's current figure may be another stream's.
            turn.throttle_state['baseline_tools'] = _in_context_tools
            turn.should_establish_baseline = not turn.calibrator.recall_baseline(
                turn.model_family, _in_context_tools)
        except (ImportError, KeyError, AttributeError) as e:
            logger.debug(f"Could not check baseline status: {e}")
        
    turn.hallucination_retries = 0


def init_budgets(executor, turn):
    """The iteration budget (tighter for an interactive turn) and the bounded budgets of every recovery: text-only grace, empty and oversized replies, refusals, thinking signatures, block and intent continues, research gate, diff-apply hold."""
    _budget_var = ("ZIYA_MAX_TOOL_ITERATIONS_INTERACTIVE" if turn.interactive
                   else "ZIYA_MAX_TOOL_ITERATIONS")
    turn.max_iterations = ziya_env(_budget_var)
    logger.debug(f"🔁 ITERATION_BUDGET: {_budget_var}={turn.max_iterations} (interactive={turn.interactive})")
    # Counts iterations that ended with text-only output (no tools, no
    # structured blocks) where the heuristic would otherwise have called
    # the response "complete". Biased toward granting an extra cycle so
    # announced-but-unexecuted intent ("Let me check X...") gets a chance
    # to actually run. Bounded to avoid infinite text-only loops when the
    # model legitimately has nothing more to do.  Reset whenever tools
    # execute (see the tools_executed_this_iteration branch): the budget
    # bounds CONSECUTIVE no-progress rounds, not the whole stream.  Without
    # the reset, one empty-after-tools nudge spent early in a long tool
    # loop left the recovery path closed for every later empty completion
    # in that stream (observed live at iteration 48 of a 48-round run).
    turn.textonly_grace_used = 0

    # Proportional budget notices already emitted this turn. Each tier
    # fires at most once; without this a single tier would re-fire on
    # every subsequent iteration once its threshold is crossed.
    turn._pct_warnings_fired = set()

    def _grace_probe(branch: str, *, says_continue: bool, decider: str = "phrase"):
        # Instrumentation only — does NOT influence the decision. Logs what
        # the active decider (English phrase heuristic for the text-grace
        # branches, structural _prev_is_tool_result for the empty branch)
        # decided vs. what the model's own stop_reason would say, so the
        # next occurrence can be graded by grepping 🔬 GRACE_PROBE.
        # stop_reason is NOT uniformly normalized
        # across providers (anthropic_direct/google_direct hardcode
        # 'end_turn'; openai_direct emits raw 'length'/'stop'/'tool_calls'),
        # so map both vocabularies to a single interpretation here.
        raw = turn.last_stop_reason
        _cut = {'max_tokens', 'length'}
        _act = {'tool_use', 'tool_calls'}
        if raw in _cut:
            sr_says = 'continue(cutoff)'
        elif raw in _act:
            sr_says = 'continue(tool)'
        else:
            sr_says = 'end'  # end_turn, stop, stop_sequence, None
        logger.info(
            "🔬 GRACE_PROBE[%s] decider=%s→%s stop_reason=%r→%s agree=%s",
            branch, decider, 'continue' if says_continue else 'end',
            raw, sr_says, (says_continue == sr_says.startswith('continue')),
        )
    turn._grace_probe = _grace_probe

    # Separate, tightly-bounded budget for the case where the model returns
    # a completely empty completion (no text, no tools, zero usage tokens)
    # on the first turn after a normal user message — a transient provider
    # hiccup that otherwise surfaces as an "errored" empty bubble in the UI.
    turn.empty_completion_retry_used = 0
    # Output-cap hits that delivered nothing (no text, no complete tool
    # call). Not transient, so not charged to the retry budget above: one
    # corrective note, then the turn ends visibly. Reset on clean tool
    # progress, so it bounds CONSECUTIVE oversize failures only.
    turn.oversized_output_used = 0
    # Refusal-recovery ladder state: 0 = untried, 1 = file context
    # dropped, 2 = older history compacted. Each rung retries once with a
    # smaller payload; see the refusal branch in the iteration loop.
    turn.refusal_rungs_used = 0
    # Reduced requests the ladder actually sent; the refusal record
    # reports it (a rung that found nothing to remove sends none).
    turn.refusal_retries_sent = 0
    # Retries for a request rejected with "Invalid signature in thinking
    # block": the echoed thinking is removed and the request re-sent
    # (app/utils/thinking_signature.py).  Each needs blocks to remove, so
    # a second rejection of the same request ends the turn; the cap only
    # bounds a turn that keeps producing and invalidating new blocks.
    turn.thinking_signature_retries = 0
    # Fingerprint of the tools array the previous request of this turn
    # was sent with: signed thinking is bound to it too.
    turn._thinking_tools_fp = None
    # Non-prefill incomplete-code-block continuation (step 2). The stall
    # counter bounds only *unproductive* rounds: it resets to 0 whenever a
    # round makes progress (new fence transitions vs. the prior round, OR a
    # large output), so a genuine multi-round diff is effectively unbounded
    # while a wedged-open fence with no output gives up after the cap.
    # prev_fence_transitions snapshots the tracker's monotonic counter at
    # the previous block_continue round to detect per-round progress.
    turn.block_continue_stalls = 0
    turn.prev_fence_transitions = 0
    turn._BLOCK_CONTINUE_BIG_OUTPUT = 8000  # chars; large round = progress hedge
    # Non-prefill intent continuation (reset-on-progress). intent_stalls
    # counts CONSECUTIVE intent-continues with no tool work between them;
    # tools_since_intent_continue is the progress signal that resets it.
    # This lets intent → work → intent → work continue unbounded while a
    # pure narration loop (intent → intent → intent) gives up at the cap.
    turn.intent_stalls = 0
    turn.tools_since_intent_continue = False
    # Research-rigor gate (app/utils/research_gate.py): rounds and stalls
    # for this turn.  Unused unless the turn has a non-default rigor.
    turn._research_gate_state = GateState()
    # Read-only calls started before message end (app/utils/tool_prestart.py);
    # one prestarter per iteration, reaped when the next attempt starts.
    turn._prestart = None
    # Diff-apply hold (design/await-diff-apply.md).  Only the web chat
    # opts in: it is the one surface with Apply buttons.  Apply results
    # count after ``_dw_since``; diffs count in the assistant turns
    # appended after ``_dw_conv_start`` plus the current response.
    # ``_dw_bounds``: conversation offsets where a user reply ended a
    # wait.  The reply does not drop the diffs before it; they stay
    # expected unless the same file is diffed again after it.
    turn._dw_since = None
    turn._dw_conv_start = 0
    turn._dw_bounds = []
    turn._dw_note = None
    if turn.hold_for_diff_apply and turn.conversation_id and not turn.unattended and not turn.is_delegate:
        from app.utils import apply_ledger as _apply_ledger
        turn._dw_since = _apply_ledger.current_seq()
        turn._dw_conv_start = len(turn.conversation)


async def begin_turn(executor, turn):
    """Before the first model call: the feedback inbox, the tool set, the conversation and
    system prompt, and the counters the iterations share."""
    # Re-assert the request-scoped project root into THIS task's context.
    #
    # An async generator borrows the caller's context on each __anext__ --
    # it has none of its own -- and server._keepalive_wrapper drives
    # stream_chunks via asyncio.ensure_future(_next()) once per step, which
    # copies the context. So set_project_root() in stream_chunks lands in
    # the copy owned by the task that ran up to the FIRST yield, and every
    # later step reads the unset default.
    #
    # That split is why the system prompt showed the correct project (built
    # before the first yield) while tool dispatch did not: workspace_path
    # resolved to None in MCPManager.call_tool, the workspace-routing gate
    # was skipped, and shell commands ran in the global client whose
    # subprocess cwd is the server's launch directory. Observed as `pwd`
    # reporting a different project than the one the tab had selected.
    if turn.project_root:
        from app.context import set_project_root
        set_project_root(turn.project_root)

    # --- Concurrent feedback monitor ---
    # Instead of relying solely on discrete polling points, run a
    # background task that continuously drains the feedback queue and
    # deposits messages into a thread-safe list.  The main loop picks
    # them up on every iteration / tool boundary without risk of
    # missing messages that arrive during long tool executions.
    # Shared per-conversation staging list (see pending_feedback_lists in
    # app.server): every concurrent generator for this conversation_id
    # binds the SAME list here, so whichever generator's monitor captures
    # an item, the generator currently delivering (its pre-end drain) sees
    # it — capture-closure and delivery-closure are decoupled.  Falls back
    # to a private list when there's no conversation_id (CLI one-shot,
    # delegate) where no cross-generator sharing is possible anyway.
    # ``_fb_key`` selects WHICH list (see stream_with_tools): the
    # conversation's by default, a per-block key for task runs.
    open_feedback_and_metrics(executor, turn)
        
    # Set the request-scoped conversation_id ContextVar.  The web path
    # sets this in server.stream_chunks, but other callers (CLI, delegate
    # agents) reach stream_with_tools directly — without this, code that
    # resolves the conversation via app.context (bead storage, memory
    # attribution) silently fails for those callers.
    await load_tools_and_conversation(executor, turn)

    # Iterative execution with proper tool result handling
    init_counters_and_baseline(executor, turn)

    # Start the concurrent feedback monitor
    if turn._fb_key:
        from app.server import (
            get_feedback_queue, feedback_queues, active_feedback_connections)
        _monitor_task = turn._inbox.start(
            get_feedback_queue, feedback_queues, active_feedback_connections)
        # Hand the task to stream_with_tools, whose finally is the only
        # exit path a stream_end-breaking consumer reaches (see there).
        if turn._monitor_holder is not None:
            turn._monitor_holder[0] = _monitor_task

    # Guard: provider must be available
    if executor.provider is None:
        yield {'type': 'error', 'content': 'LLM provider failed to initialize. Check endpoint configuration and credentials.'}
        yield {'type': 'stream_end'}
        turn._inbox.stop()
        turn.flow = RETURN
        return

    # Interactive prompts get a tighter budget than batch work: a human is
    # waiting on the result, so running hundreds of tool calls is a worse
    # outcome than stopping early with a summary. `ziya task`, Task Cards,
    # goals and delegates are unattended and keep the full batch budget.
    #
    # The two limits are independent: each mode reads only its own variable,
    # so raising one never moves the other.
    init_budgets(executor, turn)
