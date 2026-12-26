"""A tool call as it arrives in a model call's stream.

Part of the turn loop (``loop.run_turn``); see design/stream-loop-decomposition.md.
Called by ``stream.consume_stream``.  The calls queued here are run by
``tools.run_pending_tools`` after the stream.
"""
import json
import time

from app.streaming_tool_executor import coerce_tool_args_to_schema, logger, validate_tool_args_against_schema


async def begin_tool_call(executor, turn, event):
    """The model started a tool call: flush the text before it and open its record."""
    # FLUSH any buffered content before tool starts.  Feed
    # the tracker first, as every other optimizer drain
    # does, so it never holds a stale partial line.
    if hasattr(executor, '_content_optimizer'):
        remaining = executor._content_optimizer.flush_remaining()
        if remaining:
            executor._update_code_block_tracker(remaining, turn.code_block_tracker)
            yield turn.track_yield({
                'type': 'text',
                'content': remaining,
                'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms"
            })
    # Flush block-opening buffer too — text ending
    # with backticks can get stuck here indefinitely
    if hasattr(executor, '_block_opening_buffer') and executor._block_opening_buffer:
        turn.assistant_text += executor._block_opening_buffer
        executor._update_code_block_tracker(executor._block_opening_buffer, turn.code_block_tracker)
        yield turn.track_yield({
            'type': 'text',
            'content': executor._block_opening_buffer,
            'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms"
        })
        executor._block_opening_buffer = ""
    if turn.content_buffer.strip():
        yield turn.track_yield({
            'type': 'text',
            'content': turn.content_buffer,
            'timestamp': f"{int((time.time() - turn.iteration_start_time) * 1000)}ms"
        })
        turn.content_buffer = ""
                        
    tool_id = event.id
    tool_name = event.name
    if tool_id and tool_name:
        # Check for duplicates FIRST
        tool_signature = f"{tool_name}_{tool_id}"
        if tool_signature in turn.executed_tool_signatures:
            logger.debug(f"🔍 DUPLICATE_SKIP: Tool {tool_signature} already executed")
            turn.skipped_tools.add(event.index)
            return
                            
        # Send tool_start event to frontend only (not to model)
        # This prevents contamination of model training data
                            
        # Mark as executed to prevent duplicates
        turn.executed_tool_signatures.add(tool_signature)
                            
        # Collect tool call instead of executing immediately
        turn.all_tool_calls.append({
            'id': tool_id,
            'name': tool_name,
            'args': {},
            # Original content-block index — ordering
            # metadata for thinking passback.
            'index': event.index,
        })
        logger.debug(f"🔍 COLLECTED_TOOL: {tool_name} (id: {tool_id})")
                            
        turn.active_tools[tool_id] = {
            'name': tool_name,
            'partial_json': '',
            'index': event.index
        }


async def complete_tool_call(executor, turn, index):
    """A tool call's arguments are complete: parse and check them, and queue the call
    for the batch that runs after the stream, or tell the model what was wrong."""
    tool_id = next((tid for tid, tdata in turn.active_tools.items()
                    if tdata.get('index') == index), None)
    if not tool_id or tool_id in turn.completed_tools:
        return
    tool_name = turn.active_tools[tool_id]['name']

    # Feedback that arrives while tools run is handled by the batch
    # (app/tool_batch.py stubs the calls after it); calls are only queued here.
    args_json = turn.active_tools[tool_id]['partial_json']
    # Tools with no required parameters can have empty args.
    if not args_json or not args_json.strip():
        args_json = '{}'
        logger.debug(f"🔍 EMPTY_JSON: Tool {tool_name} has no argument JSON, using empty object")

    # Validate JSON is complete (starts with { and ends with })
    if not (args_json.strip().startswith('{') and args_json.strip().endswith('}')):
        logger.error(f"🔍 INCOMPLETE_JSON: Tool {tool_name} has incomplete JSON: {args_json}")
        async for _evt in reject_tool_call(executor, turn, tool_id, tool_name,
                                           {'_raw_partial_json': args_json},
                                           _incomplete_json_message(tool_name, args_json)):
            yield _evt
        return
    logger.debug(f"🔍 TOOL_ARGS: Tool '{tool_name}' (id: {tool_id}) has args_json: '{args_json}'")

    try:
        args = parse_tool_args(executor, turn, tool_name, args_json)
        actual_tool_name = executor._normalize_tool_name(tool_name)
        # Auto-fill sequentialthinking's bookkeeping
        # numbers when the model omits them, so the
        # call proceeds instead of being bounced back
        # through schema validation (wasting a turn to
        # restate the same thought).
        args = executor._normalize_sequential_thinking_args(actual_tool_name, args)
        args, problem = check_tool_args(turn, tool_name, actual_tool_name, args)
    except json.JSONDecodeError as e:
        logger.error(f"🔍 JSON_PARSE_ERROR: Failed to parse tool arguments for {tool_name}: {e}")
        async for _evt in reject_tool_call(executor, turn, tool_id, tool_name,
                                           {'_raw_partial_json': args_json},
                                           _parse_error_message(tool_name, args_json, e)):
            yield _evt
        return
    if problem is not None:
        message, shown_args = problem
        async for _evt in reject_tool_call(executor, turn, tool_id, tool_name, shown_args, message):
            yield _evt
        return
    queue_tool_call(executor, turn, tool_id, tool_name, args)


async def reject_tool_call(executor, turn, tool_id, tool_name, shown_args, message):
    """Answer a call that will not run: the model gets ``message`` as its result,
    and the user sees the attempt (tool start, display, result) with
    ``shown_args``.  Every rejection counts toward the empty-call limits
    (``outcome.after_tools``): a round with one keeps the consecutive count,
    and five such rounds in a row end with the model told to answer without
    tools.  Calls with no arguments used not to count for the round, so the
    count was reset each time and that limit was never reached for them."""
    turn.empty_tool_calls_this_iteration += 1
    turn.consecutive_empty_tool_calls += 1
    turn.tool_results.append({'tool_id': tool_id, 'tool_name': tool_name, 'result': message})
    for _evt in executor._build_early_rejection_events(
        tool_id=tool_id,
        tool_name=tool_name,
        args=shown_args,
        error_payload={'type': 'tool_result_for_model', 'tool_use_id': tool_id, 'content': message},
    ):
        yield _evt
    turn.completed_tools.add(tool_id)
    # The iteration continues so the model sees the error and can retry.
    turn.tools_executed_this_iteration = True


def parse_tool_args(executor, turn, tool_name, args_json):
    """The arguments as a dict: parsed, unwrapped from a ``tool_input``
    wrapper, and two parameters' common string forms converted.  Raises
    ``json.JSONDecodeError``."""
    args = json.loads(args_json) if args_json.strip() else {}

    # CRITICAL: Unwrap tool_input wrapper if present
    # Models may send {"tool_input": {"command": "..."}} instead of {"command": "..."}
    # This normalization must happen BEFORE schema validation
    if isinstance(args, dict) and 'tool_input' in args:
        tool_input = args['tool_input']
        # Handle nested JSON string
        if isinstance(tool_input, str):
            try:
                tool_input = json.loads(tool_input)
            except json.JSONDecodeError:
                pass  # Keep as string if not valid JSON
        if isinstance(tool_input, dict):
            logger.debug(f"🔍 UNWRAP_TOOL_INPUT: Unwrapping tool_input for {tool_name}")
            args = tool_input
        elif isinstance(tool_input, str):
            # Model sent bare string as tool_input.
            # Find the tool's single required string param and assign it.
            mapped = False
            actual = executor._normalize_tool_name(tool_name)
            for t in turn.all_tools:
                t_name = getattr(t, 'name', '')
                if t_name in (tool_name, actual):
                    schema = (t.metadata or {}).get('input_schema', {}) if hasattr(t, 'metadata') else {}
                    required = schema.get('required', [])
                    props = schema.get('properties', {})
                    if len(required) == 1 and props.get(required[0], {}).get('type') == 'string':
                        args = {required[0]: tool_input}
                        mapped = True
                    break
            if not mapped:
                # Fallback: most common single-param name
                args = {"command": tool_input}
            logger.debug(f"🔍 UNWRAP_TOOL_INPUT: Bare string → {list(args.keys())} for {tool_name}")

    # Fix parameter type conversion issues
    if 'raw' in args and isinstance(args['raw'], str):
        args['raw'] = args['raw'].lower() in ('true', '1', 'yes')
    if 'max_length' in args and isinstance(args['max_length'], str):
        try:
            args['max_length'] = int(args['max_length'])
        except ValueError:
            pass
    return args


def check_tool_args(turn, tool_name, actual_tool_name, args):
    """``(args, problem)``.  ``args`` repaired against the tool's schema;
    ``problem`` is None, or ``(message for the model, arguments to show)``."""
    # Generic schema-based validation
    tool_schema = None
    for t in turn.all_tools:
        t_name = getattr(t, 'name', '')
        if t_name == tool_name or t_name == actual_tool_name:
            if hasattr(t, 'metadata') and t.metadata:
                tool_schema = t.metadata.get('input_schema')
            break
    if tool_schema:
        # Repair quoted scalars / JSON-encoded objects
        # BEFORE validation so an integer enum accepts
        # "5" and builtin tools receive typed values.
        args = coerce_tool_args_to_schema(args, tool_schema)
        validation_error = validate_tool_args_against_schema(
            tool_name, args, tool_schema
        )
        if validation_error:
            # Log full validation error for debugging, but with line breaks for readability
            logger.error(f"🔍 SCHEMA_VALIDATION_FAILED: {tool_name}")
            for line in validation_error.split('\n')[:15]:  # Log first 15 lines
                if line.strip():
                    logger.error(f"   {line}")
            return args, (validation_error, args)

    # An empty args dict for a tool that needs arguments.
    if (not args or len(args) == 0) and actual_tool_name not in turn.optional_only_tools:
        logger.debug(f"🔍 EMPTY_ARGS: {tool_name} called with no arguments")
        if actual_tool_name == 'run_shell_command':
            return args, (_EMPTY_SHELL_MESSAGE, {})
        return args, (_empty_args_message(tool_name), {})
    if actual_tool_name == 'run_shell_command' and not args.get('command'):
        logger.error(f"🔍 MISSING_COMMAND: {tool_name} called without 'command' param, got: {args}")
        return args, (_missing_command_message(args), args)
    return args, None


def queue_tool_call(executor, turn, tool_id, tool_name, args):
    """Record the parsed arguments and queue the call for the batch."""
    for tool_call in turn.all_tool_calls:
        if tool_call['id'] == tool_id:
            tool_call['args'] = args
            break

    actual_tool_name = executor._normalize_tool_name(tool_name)
    # Handle both run_shell_command and mcp_run_shell_command
    if actual_tool_name in ['run_shell_command'] or tool_name in ['mcp_run_shell_command']:
        actual_tool_name = 'run_shell_command'

    from app.tool_execution import ToolExecContext, execute_single_tool
    _exec_ctx = ToolExecContext(
        tool_id=tool_id,
        tool_name=tool_name,
        actual_tool_name=actual_tool_name,
        args=args,
        all_tools=turn.all_tools,
        internal_tool_names=turn.internal_tool_names,
        mcp_manager=turn.mcp_manager,
        project_root=turn.project_root,
        conversation_id=turn.conversation_id,
        conversation=turn.conversation,
        recent_commands=turn.recent_commands,
        inter_tool_delay=turn.inter_tool_delay,
        iteration_start_time=turn.iteration_start_time,
        track_yield_fn=turn.track_yield,
        drain_feedback_fn=turn._drain_pending_feedback,
        # Non-destructive view so a stop sent while
        # this tool is running is acted on within
        # ~0.3s instead of after the tool finishes.
        peek_feedback_fn=lambda: list(turn._pending_feedback),
        executor=executor,
    )
    logger.debug(f"🔍 QUEUEING_TOOL: {actual_tool_name} with args {args}")
    # Defer execution: collect this call and run the whole
    # iteration's tools through run_tool_batch once the content
    # blocks close, so consecutive read-only calls overlap instead
    # of running strictly serially.  Non-read calls stay barriers
    # (see app/tool_batch.plan_groups).  should_stop / feedback /
    # cancel are all handled once, at the post-loop batch dispatch.
    turn.pending_tool_ctxs.append(_exec_ctx)
    turn._prestart.offer(_exec_ctx)
    turn.completed_tools.add(tool_id)


# -- what the model is told about a call that did not run -------------------------

def _incomplete_json_message(tool_name, args_json):
    return f"""TOOL CALL FAILED - INCOMPLETE JSON

You called: {tool_name}
You provided incomplete JSON: {args_json}

PROBLEM: The JSON arguments were truncated or malformed.

This usually means:
- The JSON string is incomplete (missing closing braces)
- The tool call was cut off during generation
- The output reached the max output token limit before the arguments were complete

If the arguments are large, do NOT resend the same call: it will be cut off
again at the same limit. Split the work into several smaller tool calls or
reduce the payload. Otherwise, retry with complete, valid JSON parameters."""


def _parse_error_message(tool_name, args_json, e):
    return f"""TOOL CALL FAILED - JSON PARSE ERROR

You called: {tool_name}
You provided malformed JSON: {args_json[:200]}

Parse error: {str(e)}

PROBLEM: The JSON is syntactically invalid and cannot be parsed.

Please retry the tool call with valid JSON. Ensure:
- All strings are properly quoted
- No trailing commas
- Braces and brackets are balanced"""


def _empty_args_message(tool_name):
    return f"""TOOL CALL FAILED - EMPTY ARGUMENTS

You called: {tool_name}
You provided: {{}} (empty)

This tool requires arguments but received none.
Check the tool schema for required parameters and retry."""


def _missing_command_message(args):
    return f"""TOOL CALL FAILED - MISSING 'command' PARAMETER

You called: run_shell_command
You provided: {json.dumps(args)}

PROBLEM: 'command' parameter is REQUIRED but missing.

CORRECT FORMAT:
{{
  "command": "your_shell_command_here"
}}

EXAMPLE:
{{
  "command": "find . -name '*.md' -type f"
}}
Retry with the 'command' parameter included."""


_EMPTY_SHELL_MESSAGE = """TOOL CALL FAILED - EMPTY ARGUMENTS

You called: run_shell_command
You provided: {} (empty)

REQUIRED: The 'command' parameter must be provided.

CORRECT FORMAT:
{
  "command": "your_shell_command_here"
}

EXAMPLE:
{
  "command": "ls -la"
}

Retry now with the command parameter."""
