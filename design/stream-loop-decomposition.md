# Decomposing `_stream_with_tools_impl`

Status: done (2026-12-25). `StreamingToolExecutor._stream_with_tools_impl`
hands over to `app/agents/turn_loop/loop.py::run_turn`, a loop of about 120
lines that calls 16 phase functions. What is left is listed under "Not done".

## Where the code is now

| Module (`app/agents/turn_loop/`) | Phases | Lines |
|---|---|---:|
| `loop.py` | `run_turn`: one call per phase, and the flow between them | 153 |
| `state.py` | `TurnState` (declared fields), `Flow` | 175 |
| `begin.py` | `begin_turn` and its four setup helpers | 419 |
| `iteration.py` | `iteration_head`, `prepare_stream` | 343 |
| `stream.py` | `consume_stream` (the event loop: one branch per kind of provider event), `handle_text_delta`, `append_tool_input`, `show_thinking_delta`, `collect_thinking_block`, `end_message` | 413 |
| `stream_tool_call.py` | `begin_tool_call`, `complete_tool_call` (find, parse, check, then `reject_tool_call` or `queue_tool_call`), `parse_tool_args`, `check_tool_args` | 386 |
| `stream_error.py` | `handle_stream_error` and four handlers (resume, context limit, lapsed credential, other errors) | 345 |
| `tools.py` | `run_pending_tools`, `reload_loaded_tools` | 138 |
| `accounting.py` | `record_usage`, `append_iteration_messages` and its four helpers | 567 |
| `outcome.py` | `retry_after_hallucination`, `after_tools`, `wait_for_diff_apply`, `deliver_pre_end_feedback`, `finish_with_text`, `finish_without_text` | 867 |
| `recovery.py` | `recover_from_error` | 178 |
| `end.py` | `end_turn` | 137 |
| `budget.py`, `baseline.py`, `feedback.py` | stand-alone pieces extracted first | 99 / 108 / 195 |

A phase is `async def phase(executor, turn)`: an async generator of the
events the consumer sees (two phases yield nothing and are plain coroutines).
`executor` is the `StreamingToolExecutor`; `turn` is the turn's `TurnState`.

## How it was done

1. **Characterisation harness.** `tests/test_stream_loop_characterization.py`
   runs the real loop against a scripted provider in 46 scenarios and
   compares what the consumer sees and what the model is sent with
   `tests/fixtures/stream_loop_golden.json`.
2. **Three stand-alone pieces by hand** (budget notices, baseline probe,
   feedback inbox), each verified against the harness and a wide test run.
3. **The whole body moved** to `turn_loop/loop.py`
   (`.ziya/ste_decomp/move_loop.py`): dedented four columns, `self` renamed
   `executor`, nothing else. The script proves the move by comparing syntax
   trees.
4. **The moved function split** (`.ziya/ste_decomp/split_phases.py`). Three
   mechanical edits, each made at an exact source position:
   - a run of sibling statements becomes a phase function;
   - a function-level name becomes `turn.<name>` when its value has to
     outlive one phase call. That is decided per name: it is read in a
     closure, or used both in the loop and in a phase, or a conservative
     definite-assignment check cannot show that every read in a phase
     follows an assignment in the same call. 123 names became fields; 273
     stayed locals;
   - inside a phase, `continue` / `break` of the iteration loop and `return`
     of the generator become `turn.flow = X` then `return`, and the loop
     performs the statement.

   `tests/turn_loop_source.py::run_turn_source` undoes the three edits. The
   split is accepted only when that inverse is, character for character, the
   function it started from (it is), and
   `.ziya/ste_decomp/check_split.py` finds no unbound name and no
   `turn.<x>` that is read and never set.

5. **`consume_stream` split by kind of event**
   (`.ziya/ste_decomp/split_stream.py`), with the same three edits one level
   down: the body of each branch of the event loop became a handler, and
   `continue` / `break` of that loop inside a handler became `turn.flow`.
   `stream_event` is passed as an argument; no field was added to
   `TurnState`. Twelve scenarios for kinds of event were generated from the
   unsplit code first. Accepted when the rebuilt single function was
   identical before and after (`.ziya/ste_decomp/check_inverse.py`) and all
   39 scenarios passed on both.

Each step was applied to a copy of the tree, and the executor-related test
files (257 files) were run there and compared test by test with the run
before the step.

## Which loop paths a test runs

`.ziya/ste_decomp/mutate_flow.py` disables each of the 20 flow checks in
`run_turn` (`if turn.flow is ...`) in a copy of the tree and runs the tests
that drive the loop. 18 are caught by a named test. The other two change
nothing a consumer or the model sees:

- no `continue` after `recover_from_error`: the handler is the last
  statement of the loop body, so the next iteration starts either way;
- no `continue` after `finish_without_text`: the only statement skipped is
  `executor._cleanup_iteration_resources()`.

The same run over the 7 flow checks in `consume_stream`: 4 are caught (two
needed the scenarios `events_after_the_message_end_are_not_read` and
`text_after_fabricated_output_is_not_read`). The other three are the
`continue` after `begin_tool_call`, `handle_content_delta` and
`complete_tool_call`: each call is the last statement of the event loop's
body, so the next event is read either way.

Eight scenarios were added for paths that had no behaviour test: a refusal
after text, a model call that raises (unrecoverable, and transient then
answered), fabricated tool output (corrected, and three times), cancel
before the next model call and before the next tool group, and a thinking
signature error that is re-sent. The prefill guard and the diff-apply hold
are caught by `tests/test_no_prefill_continue_conversation_shape.py` and
`tests/test_await_diff_apply.py`.

## Source-text tests converted

| Group | Behaviour tests | Source-text tests retired | Contracts broken once to check them |
|---|---|---|---|
| Error paths (`handle_stream_error`, `recover_from_error`) | `tests/test_turn_loop_error_paths.py`, 24 tests | 12, in 12 files; the parts that check the server or the classifier stay | 22 of 22 caught (`.ziya/ste_decomp/mutate_errors.py`) |
| Feedback delivery (the five ack points, staged feedback, teardown recovery) | `tests/test_turn_loop_feedback_delivery.py`, 6 tests | 4, in 3 files | 9 of 9 caught, 1 equivalent (`mutate_feedback_delivery.py`) |
| Tool calls (schema repair and validation, prestarter, batch events, argument logging, native-thinking flag, tool-set load) | `tests/test_turn_loop_tool_calls.py`, 9 tests | 7, in 7 files; `test_tool_arg_schema_coercion::test_coerced_args_are_what_execute`, red since before this work, is one of them | 10 of 10 caught (`mutate_tool_calls.py`) |
| Iteration head and turn end (handoff check, baseline decision, notes after tool results, offer judge, research gate, image compaction, passback, quiet thinking, diff hold without a viewer) | `tests/test_turn_loop_iteration_and_end.py`, 12 tests; `test_server_turn_parity::test_the_hold_needs_a_viewer` | 13, in 13 files | 18 of 18 caught (`mutate_iteration_and_end.py`, and the viewer check by hand) |

What still reads the loop's text, on purpose: lints over every site of a
kind, which a new site would escape if they ran only the sites known today
(every `feedback_delivered` ack names its ids; every append of the reply is
guarded; documented broad handlers in `test_exception_narrowing`; the
removed context-size notice stays removed; `test_turn_loop_*` check that no
inline copy of an extracted piece is left). Equivalent mutant: dropping
`deferred_feedback_items.clear()` after the acks, because `prepare_stream`
sets the list afresh each iteration and nothing reads it again in this one.

The tests drive the real loop through the characterisation harness, which
now takes `prepare(executor)`, extra patches, `tool_allowlist` and
`raw=True`, and whose provider records each call's system prompt and tools.
A collaborator (overflow recovery, the unattended ladder, the handoff path,
the recovery record, the hold, the credential wait) is replaced by a
recorder, and the test asserts who was asked, in what order, with what, and
what the loop did with the answer.

## What the split does not do

- **`TurnState` is declared** (`state.py`), in four groups by how long a
  value lives: `TurnArguments` (14), `TurnSetup` (22, bound once by
  `begin_turn`), `TurnCarried` (26, start in `begin_turn` and change later),
  `IterationState` (45, reset at the top of every iteration). Declarations
  only, so an unset field still raises `UnboundLocalError` as the local it
  replaced did. `tests/test_turn_loop_state.py` checks every group against
  the phases' syntax trees. Sixteen fields that were only imported names
  (the provider event classes, `StoppableStream`, `delivered_feedback_ids`,
  `apply_ledger`, `chat_turn_relay`) were removed; each module imports what
  it uses.
- **The three longest phases were shortened (2026-12-26)** with
  `.ziya/ste_decomp/extract_block.py`, which moves a statement or a run of
  sibling statements into a helper in the same module and puts a call in
  its place. It refuses a block that reads a local it does not assign,
  assigns a local read after it, or returns without setting `turn.flow`;
  a block that yields becomes an async generator and the call propagates
  its flow. `tests/turn_loop_source.py` inlines the helpers again, and every
  move was accepted only when the rebuilt single function was identical to
  the one before (`check_inverse.py`).
  - `append_iteration_messages` 415 → 75 lines: `append_assistant_turn`,
    `append_tool_results` (with `note_after_tool_results`),
    `log_orphaned_tool_uses`.
  - `begin_turn` 383 → 76: `open_feedback_and_metrics`,
    `load_tools_and_conversation`, `init_counters_and_baseline`,
    `init_budgets`.
  - `handle_stream_error` 298 → 73: `resume_interrupted_reply`,
    `recover_from_context_limit`, `wait_out_lapsed_credential`,
    `show_stream_error`.

  Then the next four (same method, same proof):
  - `finish_without_text` 240 → 133: `handle_refusal` (the refusal ladder).
  - `finish_with_text` 239 → 163: `continue_announced_intent`,
    `continue_open_block`, `end_with_text`. The `judge_intent` branch stays:
    it rebinds `_verdict` and `_reason`, which the code after it reads.
  - `recover_from_error` 166 → 98: `recover_raised_context_limit`,
    `retry_after_backoff`.
  - `iteration_head` 210 → 187: `deliver_iteration_feedback`.

  `extract_block.py --pass a,b` hands the phase's locals to a helper under
  the same names; `tests/turn_loop_source.py` inlines such plain helpers
  too, except `queue_tool_call` (`_KEPT_AS_CALLS`), which the source-text
  tests read as a call. With that exception the inliner's view of the
  package before the moves is unchanged.

  Still over 150 lines: `iteration_head` (187), `append_tool_results` (180;
  its image-compaction step shares an import with the loop after it) and
  `finish_with_text` (163).
- **The stream dispatches on the provider event** (step 3). `consume_stream`
  has one branch per event class and hands each to a handler; the
  `turn.chunk` dicts are gone. `complete_tool_call` was split by hand into
  find, parse (`parse_tool_args`), check (`check_tool_args`), then
  `reject_tool_call` (the five kinds of rejection, one path) or
  `queue_tool_call`. Both hand edits were checked with five scenarios
  generated from the code before them (`events_after_an_error_are_not_read`,
  `tool_call_with_unparsable_json`, `shell_call_without_a_command`,
  `tool_input_wrapper_is_unwrapped`, `duplicate_tool_call_is_not_run_twice`)
  and passed by the code before and after; `.ziya/ste_decomp/mutate_tool_call_split.py`
  breaks 13 contracts of the split and all 13 are caught.
- **The phases import four names from the executor module**
  (`IterationUsage`, `coerce_tool_args_to_schema`,
  `validate_tool_args_against_schema`, `logger`), which is why the executor
  imports the loop at call time.

## Not done

Nothing on the plan. What is left is ordinary refactoring of the long phases
named above, now possible one function at a time with the scenarios and the
behaviour suites as the check.

## Why (measured before the split)

`StreamingToolExecutor._stream_with_tools_impl`
(`app/streaming_tool_executor.py`) drives a whole turn in one function.
Measured on 2026-12-24 (working tree, AST):

| | |
|---|---|
| Length | 3,790 lines (3231–7020) |
| Local names assigned | 339 |
| Locals used in more than one segment | 100 |
| ...of which carried across iterations | 29 |
| ...of which live for one iteration | 52 |
| `yield` | 94 |
| `break` / `continue` / `return` inside the loop | 31 / 36 / 13 |

It is the most-changed file in the repository, and nobody can review a
change to it without holding the other 3,700 lines in mind.

## Shape of the function

| Segment | Lines | Size | Yields | What it does |
|---|---|---:|---:|---|
| pre | 3231–3716 | 486 | 2 | feedback monitor and drains (closures), tool loading, conversation build, turn counters |
| iteration head | 3717–4057 | 341 | 10 | cancel and priority gates, baseline probe, budget notice, auto-handoff, feedback drain, per-iteration resets, provider config |
| pre-stream | 4058–4171 | 114 | 0 | usage row, per-iteration collections, prestarter, thinking-signature check |
| stream | 4172–5277 | 1,106 | 35 | one `async for` over provider events: mid-stream feedback, event-to-chunk bridge, text deltas, tool_use assembly, message stop |
| post-stream | 5278–6735 | 1,458 | 39 | tool batch, usage, assistant and tool_result turns, hallucination retry, after-tools continue, diff-apply hold, pre-end feedback, the no-tool decision and its recoveries |
| except | 6736–6893 | 158 | 7 | context-limit recovery, timeout / throttle retry, credential wait |
| post | 6894–7020 | 127 | 1 | monitor stop, straggler feedback, crystal, usage totals |

Earlier extractions already follow one pattern: a module with a state
dataclass and a function or async generator the loop drives
(`text_delta_processor.TextDeltaState`, `tool_execution.ToolExecContext`,
`message_stop_handler.MessageStopState`, `tool_batch.BatchOutcome`). The
plan continues that pattern; it does not introduce a second one.

## Rules the steps followed

Rule 2 was followed for the three hand extractions. The move and the split
were proved by construction instead (see "How it was done"); the paths they
carried that no scenario reaches are item 1 under "Not done".

1. **The characterisation trace does not change.**
   `tests/test_stream_loop_characterization.py` runs the real loop against a
   scripted provider and compares what the consumer sees (yielded events)
   and what the model is sent (the conversation of each model call) with
   `tests/fixtures/stream_loop_golden.json`. A step that changes the golden
   file is a behaviour change and is reviewed as one.
2. **A scenario exists before the code it covers moves.** The harness covers
   what its scenarios reach. Before a phase is extracted, add scenarios that
   reach it, generate their golden traces from the unmoved code, and show
   that a deliberate mutation of that code fails them.
3. **Moved, not rewritten.** A step moves code and replaces locals with
   fields. Behaviour changes found on the way are recorded, not folded in.
4. **Source-text tests follow.** 57 test files read
   `streaming_tool_executor.py` as text. A test that pins a moved block is
   converted to call the extracted function (preferred) or re-anchored. It
   is never deleted to make a step pass.
5. **Verified on a copy.** Each step is applied to a copy of the tree and
   the STE-related test files are run in both trees; outcomes must match
   test for test.
6. **No upward imports.** Phase modules live in `app/agents/turn_loop/` and
   import neither the executor, nor `app.server`, nor a provider
   implementation.

## Harness limits

One scenario runs with a conversation id and reaches the baseline probe;
the other paths gated on an id are not asserted: cost ledger, auto-handoff,
apply ledger, crystal. The provider config, usage handler and content optimizer are
stubbed as in `test_stream_loop_recovery_seam.py`. The stubbed tool boundary
can stage feedback as `execute_single_tool` does (a tool id starting `fbk`),
which scenario `feedback_between_two_tool_calls` uses. Schema-validation
failures are run in `tests/test_turn_loop_tool_calls.py`, not in the harness.

## Fixed after the split (2026-12-25)

Three defects the scenarios exposed, each now pinned by a test that fails
without the fix:

- **No `stream_end` when the iteration budget ran out** on an iteration
  that asked for another (it ran tools, or was being retried). `run_turn`
  now sends `{'type': 'stream_end', 'reason': 'max_iterations'}` when its
  loop is exhausted, the same frame `finish_without_text` sends for a budget
  cut with no tools (scenario `budget_exhausted_cap_3`).
- **Rounds of tool calls with no arguments were never cut off.** That
  rejection did not count toward `empty_tool_calls_this_iteration`, so
  `after_tools` reset the consecutive counter each round and neither the
  five-round "answer without tools" guidance nor `suppress_tools` was
  reached. Every rejection now counts
  (`test_five_rejected_rounds_in_a_row_tell_the_model_to_answer_without_tools`).
- **A branch that could not run was removed**: `complete_tool_call` skipped
  calls when `_feedback_received` was set, but that flag was set only after
  the stream and cleared before the next. The field is gone; feedback during
  tools is handled by the batch (`app/tool_batch.py`).

- **The loop was loaded at the first turn, not with the executor.** The
  executor imported `turn_loop.loop` inside `_stream_with_tools_impl`, so a
  server whose installation was replaced before its first turn could not
  load the loop (the case `tests/test_install_removed_while_running.py`
  exists for; two of its tests failed when no earlier test had run a turn).
  The executor now imports the loop as its last statement
  (`test_the_turn_loop_is_loaded_with_the_executor`). Found by running the
  wide suite in a different random order.

## Recorded on the way (not changed)

- In the repetition stop, `consume_stream`'s `_repetition_suppressed` check
  is a backstop only: `StoppableStream` stops before the next upstream event
  is read, so removing the check changes nothing observable while the stop
  works. A break of the stop itself is caught (`repetition_stop`).
- Feedback staged at a tool boundary reaches the model as a second user turn
  straight after the `user[tool_result]` turn (`append_iteration_messages`;
  scenario `feedback_between_two_tool_calls`). The iteration-budget notice
  is placed inside that turn instead, because some models answer two user
  turns in a row with an empty completion (`budget.append_model_notice`).
  Not changed; parked for a decision.

- `app.tool_batch` binds `execute_single_tool` at import
  (`tool_batch.py:39`). A test that patches
  `app.tool_execution.execute_single_tool` replaces the tool boundary only
  if `app.tool_batch` is first imported inside the patch, and then leaves
  the stub bound for the rest of the process. The characterisation harness
  patches `app.tool_batch.execute_single_tool`.
- `tests/test_baseline_single_flight.py` left its claims in place, so in
  suite order every later turn in the process skipped its baseline probe.
  Fixed in the test (teardown releases them).
