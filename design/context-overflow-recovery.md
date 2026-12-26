# Context overflow recovery

Status: **design accepted 2026-11-30, unbuilt.** Companion to
`design/conversation-handoff.md` (automatic handoff), `design/tributary-fold.md`,
`design/mcp-on-demand.md`, `design/capabilities-hub.md` and
`design/context-scopes.md`.

## Problem

When a provider refuses a request as larger than the model's window, a turn a
person sent ends in `context_size_error` with one fixed sentence ("reduce the
number of files or use a model with a larger context window"). The executor
records the rejected size (`_record_overflow_pressure`) so that the *next* send
folds, but it does not retry: the person has to press send again, and inside a
tool cascade the turn's work so far is lost. Unattended turns have their own
path (`auto_handoff.on_rejection`): shed the newest tool results, ask for a
handoff draft, hand off. That path never tries to recover in place and carries
the source's whole file selection into the continuation.

## Decisions

| # | Decision |
|---|---|
| 1 | One **planner** produces a recovery record. A person-sent turn renders it as a card and waits; a server-started turn applies its recommendation. |
| 2 | Lossless steps run automatically first, in every mode, including mid-turn: fold older tool output, then move unused MCP tools and skills within reach, then re-send. |
| 3 | The automatic tool move is written at the **conversation** layer only. Children and continuations inherit it; the project and user layers are never touched. Builtin tools are not moved. A tool or skill that has been used in the conversation is never moved. The model is told what moved. |
| 4 | Automatic recovery that works leaves one expandable line in the transcript. |
| 5 | When it does not work on a person-sent turn, the card **replaces the error**. |
| 6 | Muting is a first-class option in both modes. |
| 7 | Every option, handoff included, carries a projected size from the same estimator. Nothing is recommended, and no unattended step is taken as final, unless its projection fits. |
| 8 | The card separates *what to keep* (one shared section; each group labelled with where it applies) from *where to continue* (resume here / new conversation, each with its own projection). |
| 9 | Who gets the card is decided by who started the turn: a turn a person sent gets the card. Everything the server starts decides for itself: spawned children at any depth, turns started by a post, batch and headless roots, and the person's own conversation when its children's join resumes it. |
| 10 | The diagnostic (attempt strip, breakdown, largest items) is a shared component rendered from the record, so a new automatic step is one more node. |

Rejected: a "comfortable" target below the limit (65% was proposed and built,
then removed 2026-11-30: most useful work happens at 85-95% of the window, so
recovery makes only as much room as it takes to fit);
a "larger model" option on the card (kept to two destinations);
handles for person-selected files as a dependable fallback (the bookshelf is
not mature enough to lean on).

## The recovery record

Emitted by the server per refusal, saved on the conversation, rendered by both
views.

```
recovery: {
  turnStartedBy: "person" | "server",
  limit: int,
  attempts: [{ iteration, tokens, outcome: "refused" | "accepted", error? }],
  steps:    [{ kind, summary, items: [...], savedTokens, undoable }],
            # kind: fold | tools_within_reach | files_to_handles | mute
            #       | shed_results | handoff
  breakdown: { filesSelected, filesAuto, toolOutputEarlier, toolOutputThisTurn,
               chat, toolsAndSkills, ast, largest: [{ kind, ref, tokens }] },
  options:  [{ id, appliesTo: "either" | "resume" | "handoff",
               savedTokens, preselected, items: [...] }],
  destinations: { resume:  { projectedTokens, fits },
                  handoff: { projectedTokens, fits, hasDraft } },
  recommendation: { destination, optionIds, because },
  notNeeded: [kind, ...]          # rungs the plan did not use
}
```

As built (`app/utils/overflow_recovery.plan`), the record also carries
`decidedBy` ("person" | "server"; differs from `turnStartedBy` when the
"wait for a person" setting is on), `outcome` (`recovered` | `card` |
`applied` | `handoff` | `stopped`), `projectedTokens`, `breakdown.dominant`,
and the step kind `drop_selected_files`. A projection fits under 95% of the
limit (`Settings.fit_margin`); that is the only ratio. Room is made only until
the prompt fits: muting pre-selects the fewest turns that get there, and
resuming is recommended whenever it fits, however full that leaves the window.
Handoff is recommended only when resuming cannot fit and files are not the
dominant spender. A continuation is enabled whenever its start fits
(unattended: it carries the most recently used files that fit, and stops only
when a continuation with no files would not).

## Recovery ladder

```mermaid
flowchart LR
  R[provider refuses] --> A[fold older tool output]
  A --> B[move unused tools and skills within reach]
  B --> S{fits?}
  S -->|yes| G[re-send, turn continues]
  S -->|no, person-sent| CARD[card: person chooses]
  S -->|no, server-started| C[auto and inherited files to handles]
  C --> D[mute largest finished turns]
  D --> E[shed this turn's newest tool results]
  E --> P[drop person-selected files, largest unreferenced first]
  P --> F{fits?}
  F -->|yes| G
  F -->|no| H[hand off with a trimmed file set]
  H --> I{continuation start fits?}
  I -->|yes| J[continuation takes over the role]
  I -->|no| K[stop, report the record to the parent]
```

The server-started rungs stop at the first one after which the projection
fits. Unattended muting never mutes the turn that carries the assignment or a
report the conversation's model has not read (`auto_handoff._turn_start` already
makes that distinction). Handoff is the last rung because what a turn read and
reasoned over does not survive it.

### Recommendation by dominant spender

| Dominant spender | Does not help | Recommend |
|---|---|---|
| This turn's tool output | folding (still in use) | hand off |
| Older tool output and chat | removing files | mute until it fits and resume; hand off only if it cannot fit |
| Auto-added files | handoff with all files, muting | remove auto-added files, resume |
| Files the person selected | handoff with all files, muting, folding | choose files to remove; handoff only with a smaller set |
| One enormous message | everything but editing it | say so; offer to edit it or attach it as a file |
| Tool and skill definitions | muting, files | move within reach; then a larger model |

A continuation's projected start is the files it carries, the tool and skill
definitions, the system prompt and the handoff document. Options that cannot
fit are shown disabled with their figure and the reason. If nothing fits, the
card says what remains and why.

## Surfaces

Inline line (automatic recovery worked, or an unattended plan was applied):

```html-mockup figure
<div style="font:13px/1.45 -apple-system,Segoe UI,sans-serif;max-width:740px;border:1px dashed var(--mockup-border);border-radius:8px;padding:8px 12px">
  <div style="display:flex;gap:10px;align-items:center"><span>▾</span><span style="flex:1">The prompt reached the model's limit at tool call 22. Ziya made room and the turn continued. <span style="color:var(--mockup-muted)">Now 71%.</span></span><a style="text-decoration:underline">Hand off…</a><a style="text-decoration:underline">Mute turns…</a></div>
  <div style="display:flex;align-items:stretch;gap:6px;margin:8px 0 2px 22px;font-size:12px;flex-wrap:wrap">
    <div style="border:1px solid var(--mockup-border);border-radius:6px;padding:5px 8px"><b>Sent</b> 1,090k<br><span style="color:#fff;background:#b3443c;border-radius:4px;padding:0 5px">refused</span></div>
    <div style="align-self:center">→</div>
    <div style="border:1px solid var(--mockup-border);border-radius:6px;padding:5px 8px"><b>Folded</b> 9 results<br>−50k</div>
    <div style="align-self:center">→</div>
    <div style="border:1px solid var(--mockup-border);border-radius:6px;padding:5px 8px"><b>Within reach</b> 79 tools<br>−20k · undo</div>
    <div style="align-self:center">→</div>
    <div style="border:1px solid var(--mockup-border);border-radius:6px;padding:5px 8px"><b>Re-sent</b> 1,020k<br><span style="color:#fff;background:#2f6f4f;border-radius:4px;padding:0 5px">accepted</span></div>
  </div>
  <div style="margin:6px 0 0 22px;font-size:12px;color:var(--mockup-muted)">Unattended only: "Not needed: muting, shedding results, handoff. Chosen because files were 78% of the prompt."</div>
</div>
```

Card (person-sent turn, automatic recovery was not enough), top to bottom:

1. Title and what is kept ("your message and the N tool calls made this turn").
2. **What Ziya already tried**: the arrowed strip above, ending in "refused".
3. **Where the N k is**: the stacked bar by spender, the largest single items
   as links, and one sentence naming the dominant spender and its consequence.
4. **1 · Choose what to keep**, one shared section:
   - *Files* (tag: "applies either way"): remove auto-added files; remove some
     selected files (picker, with last-referenced turn); with two or more
     never-referenced selected files, one button "Remove the N unreferenced
     files" checks them all and then reads "Keep the N unreferenced files"
     (client only: it fills `removeFiles`). Never pre-checks a
     person-selected file.
   - *Earlier turns* (tag: "only needed if you resume here"): mute N turns
     (picker sorted by size). Note: "A new conversation doesn't send earlier
     turns with every message, so there is nothing to mute there. It gets the
     handoff document and can search and read any turn of this one whenever it
     needs to."
5. **2 · Continue with these choices**, two boxes of equal weight, the
   recommended one first with the filled button: *Resume here* ("Apply and
   resume", projected %) and *Continue in a new conversation* ("Hand off with
   these N files", projected % at start, draft state). Changing a file box
   moves both projections; changing the mute box moves only the first. The
   source keeps all its files when a handoff carries fewer.

## What exists (checked 2026-11-30)

| Need | Finding |
|---|---|
| Rejected size and limit | `handoff_prelude.record_context_overflow` parses the provider message; `context_debug.record_failure` logs the attempt. |
| Automatic retry on a person-sent turn | **None.** `streaming_tool_executor` `CONTEXT_LIMIT` branch records pressure, surfaces the error and ends the stream; only `auto_handoff.on_rejection` (server-started turns) re-sends. |
| Fold dry run | **No function, but the parts are pure.** `plan_folds(history, settings, pressure)` takes an explicit `FoldPressure` and returns spans; `fold_saving_chars` and `_saved_tokens` price them. A dry run is a wrapper. Two limits: spans within the last `grace_turns` (2) human messages never fold, and the gate folds only down to `pressure_ratio − 0.07` (92% -> 85% by default since 2026-11-30; it was 80% -> 65%); recovery wants "everything eligible" (`pressure_ratio=0`). |
| Fold mid-turn | **Not possible today.** `rewrite_tool_history` runs once in `server.py` `build_messages_for_streaming`, before the executor starts. The executor's live `conversation` has to be re-derived or its history prefix spliced. |
| Tools within reach, conversation-scoped | **Exists.** Placements have a `conversation` layer (`models/activation.WRITABLE_LAYERS`, `services/bench.py`), state `ondemand`. `chat_spawn.build_handoff_child` copies `placements` and `loadedMcp` to children and continuations. |
| Keep the used tools of a server loaded | **Exists.** `Chat.loadedMcp[server]` may be a list of tool names; `mcp_ondemand.mcp_filter` withholds the rest (`partial`). Moving a server = placement `ondemand` + `loadedMcp[server] = <tools called>`. |
| Tool list rebuilt mid-turn | **Exists** for loads (`_load_and_prepare_tools` after `loaded_in_results`); the same call serves a move. Costs one cache miss. |
| Which tools were called | Not recorded as such. Derivable from the saved transcript (`tool_history_rewrite.find_tool_blocks`, which muting and folding do not alter on disk) plus the calls of the turn in progress. |
| Skills within reach | Placement state `ondemand` exists for skills. **Not checked:** rebuilding the system prompt mid-turn after a skill is demoted. |
| Tool and skill size in the breakdown | Counted: the bar's `tools` segment is `serverEstimate.overhead_tokens` (`services/context_estimate.estimate_overhead`: tool schemas + fixed system text). It is one figure; the card needs it split per server and per skill. |
| Auto-added vs. selected files | **Exists**: `context_budget.system_owner` (model / auto / inherited / user). |
| Files to handles | **Exists** for system-owned files (`context_budget.apply_for_turn` demotes all of them when the prompt is estimated over the window). User files are never demoted there. |
| Last-referenced turn per file | **Exists**: `_fileTouches[path]` (`context_budget.touch`, `touch_from_turn`) covers every file in `additionalFiles`, user-selected included. |
| Per-turn sizes | Computable, **no per-message figure found**: `/api/token-count` takes a message list and returns one sum (after `rewrite_tool_history`). Needs a per-message return or a server-side call by the planner. |
| This turn's tool output vs. earlier | Not split anywhere; the planner has the live `conversation` and can measure it (`auto_handoff.shed_latest_tool_results` already walks it). |
| Handoff draft when over the limit | `HandoffDrawer.askModelToDraft` falls back to a drafter conversation (`utils/handoff_drafter.py`) **only when `runBackgroundTurn` rejects with text matching `OVERFLOW_RE`**. Traced 2026-12-01: a background turn's refusal is relayed untagged (`build_provider_error_chunk` → `error_type: unknown`), so the text is the only signal, and `OVERFLOW_RE` accepted two of the nine phrasings `is_context_overflow_error` does; neither accepted `custom_bedrock.py`'s "too large even for extended context" or the Anthropic pre-flight "exceeds the model's effective limit". Both lists now agree (`tests/test_handoff_drafter_fallback_gaps.py`, `frontend/src/utils/__tests__/handoffDrafterOverflowShapes.test.ts`). Still open: a non-overflow failure of the drafting turn (memory ceiling, 5xx, a turn that saved no draft) never falls back; the drafter conversation's own turn can overflow and is recovered as any person's turn (shed, then the card). |
| Trimmed file set on automatic handoff | **Missing.** `auto_handoff._prepare` carries `get_selection(src)` whole. |

## Recorded refusals (checked 2026-11-30)

Source: `~/.ziya/debug/context_snapshots/*.json` (`context_debug.record_failure`),
1,481 conversations, 96,265 provider calls, 2026-09-07 to 2026-11-30.

**Scope: one machine, the Ziya development machine.** The users who report
trouble run other instances, and nothing here was measured on them. The
figures below show what refusals look like on this machine; they are not
evidence about how often power users hit the limit, where in a turn, or
which spender dominates for them.

- 39 refused calls in 35 conversations, all "prompt is too long", last on
  2026-11-22. 36 carry the provider's own count; 37 against a 1M window, 2
  against 200k.
- Position (an accepted call in the same conversation within 10 minutes
  before = mid-turn): 17 mid-turn, 19 at a turn's start, 3 immediate retries
  of a refusal. Every entry has `iteration: 0` and origin `custom_bedrock`:
  the wrapper does not know the executor's iteration, so that field cannot
  be used to tell the two apart.
- Overshoot: median 37k tokens over; 16 of 39 were 20k or less over. Mid-turn
  refusals are the small ones (median 10k over, 11 of 17 at 20k or less);
  turn-start refusals are large (median 110k over).
- Spender by characters: conversation at least twice system in 26, system
  (files and prompt) at least twice conversation in 11, mixed in 2.
- Afterwards: 19 were followed by an accepted call in the same conversation,
  17 by nothing at all.
- Accepted calls: 167 at 95-100% of the limit (21 conversations), 288 at
  90-95%, 676 at 85-90%. None at 85% or more after 2026-11-22. That is low
  volume, not a gate: the week of 11-23 has 2,746 calls against about 9,000
  in a typical week, only 8 conversations passed 60% and 2 passed 80%, and
  no call at 80% or more was followed by a forced drop. Days with no call
  at 85% also occur earlier (11-14, 11-19 to 11-21).
- The tributary fold (committed 2026-10-31, gate fixed 11-02) did lower how
  far conversations fill. Of accepted 1M-window calls at 65% or more, the
  share at 85% or more, mid-turn: 15% (09-07..10-04), 20% (10-05..10-18),
  16% (10-19..10-30), then 5% (11-03 on; 53 of 1,041). At a turn's start:
  18%, 25%, 22%, then 17%. The share of all calls reaching 65% did not
  change across the fold (4.3% before, 4.6% after, mid-turn), so
  conversations grow as large as before and are then held lower. Not
  separated from other changes after 10-31 (system-file budget, automatic
  handoff from 11-27).
- To measure another machine: `scripts/context_pressure_report.py`
  (standard library only, counts only) produces the weekly bands, the
  between-turn trim and the refusal rows from that machine's snapshots.
- Full request payloads exist for four conversations
  (`debug/context_payloads/<id>/legacy/iter_0000.json`), two of them refused
  at 1.09M with system text five times the conversation
  (`b9466cd4`, `cc26fcbc`; see build step 1 for what they contain). These are the inputs for the collector's tests.

## Gotchas

- **Signed thinking.** Folding, muting, removing files or shedding results
  mid-turn changes content that this turn's earlier assistant messages reasoned
  over. Their signed thinking blocks then fail validation
  (`image_result_compaction.strip_signed_thinking_after` exists for the same
  reason). Every mid-turn rewrite must strip them from the affected point on.
- **Cache.** Each rung rewrites the prefix. Apply the whole plan in one
  re-send, not one rung per attempt.
- **Pressure units.** The fold gate, the handoff nudge and the token bar read
  one cache in different units (`tests/test_handoff_nudge_sees_unfolded_pressure.py`).
  The planner's projections must be in billed tokens of the prompt as sent.
- **Background turns** (`background_turn.owns_key`) never record overflow
  pressure and must not receive a card or run the ladder.
- **Undo** of the tool move clears the conversation-layer placement; it must
  not delete `loadedMcp` entries the model created itself.

## Configuration handles (defaults are the behaviour above)

- Who decides for server-started turns: itself, or wait for a person.
- Which rungs an unattended turn may use (dropping person-selected files,
  handing off).
- Automatic tool move: on or off, per project.
- The fit margin (95% of the limit).

## Build order

1. Planner and record, read-only. **Built 2026-11-30**:
   `app/utils/overflow_recovery.py` (`plan`, plus `fold_dry_run`,
   `used_tool_names`, `tool_result_chars`), `tests/test_overflow_recovery_planner.py`.
   Collector: **built 2026-11-30**, `app/utils/overflow_collect.py`
   (`collect`, `record_for`), `tests/test_overflow_collect.py`. It measures
   turns, this turn's and earlier tool output, foldable spans and sheddable
   results from the live message list, and files (owner, size, last touch),
   the draft and the assignment from the chat record. The AST index is not
   separated from overhead, and file sizes are the fast estimate. Nothing
   calls `record_for` yet (step 3 does).
   Run on the two captured payloads (`b9466cd4`, `cc26fcbc`): each is a
   three-message conversation with 88-89 files (about 910k tokens of the
   1.09M sent), one earlier turn of about 170k (150k of it tool output) and
   a 3k question. Both were refused at a turn's start, not mid-turn as the
   timing rule above labelled them. The earlier turn is inside the fold's
   grace period, so the automatic fold has nothing to take; the plan is to
   mute that turn (92-93% left) on a card, or automatically when
   server-started. File owners were not available for these two.
2. Mid-turn rewrite in the executor. **Partly built 2026-11-30**:
   `app/utils/overflow_resend.py` (`recover`), called from the executor's
   `CONTEXT_LIMIT` branch ahead of `auto_handoff.on_rejection`;
   `fold_alternates` in `tool_history_rewrite.py`; `tests/test_overflow_resend.py`.
   - Each turn, `rewrite_tool_history` stashes the spans it left unfolded.
     On a refusal they are folded in the live message list, oldest first,
     until the prompt is projected under 95%, signed thinking after the
     first changed message is stripped, and the request is sent again. Up to
     three times a turn. Done for server-started turns too.
   - A span holding a body that an elided earlier result points at is not
     folded mid-turn.
   - **Built 2026-12-13**: this turn's own results. The live list holds them
     as provider tool-result blocks, not as rendered spans, so the fold had
     nothing to take and the only move was shedding the newest ones. The
     results the model has already replied after (those before the last
     assistant message) are now kept whole in the retained-result store and
     replaced by a stub naming a `tr-` handle (`_turn_results`, step kind
     `fold_turn_results`), oldest first, after the fold and the tool move
     and before any shed. Text results from 2,000 characters; needs
     `tool_result_read` in the request. `tests/test_overflow_turn_results.py`.
     **Not built**: the planner does not price it (`Inputs` has no figure for
     it), so the card's projections omit it, and neither the held turn's
     resume (`overflow_hold`) nor the unattended ladder applies it.
   - When folding is not enough on a person's turn, the results the refused
     request added are replaced by a stub and the model is told to fetch
     smaller pieces. **Interim**: the design gives a person the card at this
     point; this stands in until the card exists (step 3).
   - The user sees one line (`⚠️ **Context Recovery:** …`), stripped from
     replay with the other notices. The expandable strip is step 3.
   - A refusal that names no token count is recovered against the limit
     the executor recorded it at. A provider that raises the refusal is
     recovered in the loop's exception handler.
   - Run end to end against a scripted provider:
     `tests/test_overflow_resend_e2e.py`. Not yet run that way: the shed
     path (needs a tool call executed inside the harness).
   - Tool move: **built 2026-11-30**, `app/utils/overflow_tool_move.py`,
     `tests/test_overflow_tool_move.py`. When folding is not enough, on-hand
     MCP servers with tools the conversation never called are placed
     `ondemand` at the conversation layer, largest first, only as many as
     needed; called tools stay loaded through `loadedMcp`. The model is told
     which servers moved and how to reach them, and the executor rebuilds
     its tool list before it sends again. "Called" is read from the saved
     record plus the live message list; an unreadable record moves nothing.
     Differences from the design: it runs after the fold, not alongside it
     (a tool-list change misses the whole prompt cache); on a provider with
     native tool search a server with a called tool is not moved (a
     within-reach server is deferred whole there); skills are not moved
     (their text is in the system prompt, built once per turn); a Task Card
     block with a tool scope is not touched. Off with
     `ZIYA_OVERFLOW_TOOL_MOVE=0`; no per-project setting or undo control yet
     (undo today is moving the server back in the Bench).
   - Not built: saving the record on the conversation.
3. Inline line and card, rendered from the record; `context_size_error`
   carries the record. **Card built 2026-11-30, not yet run in a browser.**
   - Server: `overflow_collect.error_chunk` builds the record when a
     person's refused turn was not recovered; the executor yields it in
     place of the plain error (both refusal paths) and `server.py` relays
     `recovery` in the error frame. A server-started turn keeps the plain
     error until step 5.
   - Client: `utils/contextRecovery.ts` (projections, turn-to-message
     mapping, the stash between the error frame and the transcript),
     `components/ContextRecoveryCard.tsx`, `Message.contextRecovery`. The
     message text carries the retry marker, so "Apply and resume" reuses
     the existing `retryContextError` path, which resends the question.
   - Differences from the design: resuming resends the turn from its start
     (a turn refused mid-cascade is still shed-and-continued by step 2, so
     the card appears when that could not make room); "hand off" applies
     the file choices to this conversation and opens the drawer, so the
     source does not keep the files it drops; the inline strip for a
     recovery that worked is still the one-line notice.
   - Hand off carries the question (2026-12-02). The card records the
     source's last question (`utils/handoffResubmit.ts`: newest unmuted
     human message that is not tool feedback) and the drawer's commit
     sends it as the continuation's first message, unless the drawer's
     box is unchecked. Kept in memory by source conversation, so it
     survives the drawer being closed and reopened from the token bar
     (the usual path when a drafter conversation writes the draft); the
     card's button records it again after a reload. Dropped on
     `retryContextError`, on a held turn's resume, and on a newer question.
   - A turn number is mapped to messages only when the client counts the
     same number of turns as the record (`turnCount`), else by the turn's
     opening text; a turn that cannot be placed is shown disabled.
4. Apply-and-resume: mute, file removal, then continue the held turn.
   **Built 2026-11-30, not yet run in a browser.**
   `app/utils/overflow_hold.py`, `app/api/context_recovery.py`,
   `frontend/src/utils/contextRecoveryHold.ts`; tests
   `tests/test_overflow_hold.py`.
   - A request refused after the turn's first (iteration > 0), on a turn a
     person sent, that step 2 could not recover: the executor yields
     `context_recovery` (`opened`, with the record) and waits. The card is
     shown under the live response.
   - `POST /api/context-recovery/{hold_id}` with `action` `resume`
     (`muteTurns`, `removeFiles`, `removeAutoFiles`), `handoff` or
     `dismiss`. The answer is cut down to what the record offered.
   - Resume: the chosen turns are removed from the live message list, the
     chosen files' `File:` sections are cut from the system text, signed
     thinking is stripped, and the request is sent again. The client mutes
     and unchecks the same things in its own state.
   - Hand off ends the turn without an error. Dismiss, Stop, a typed
     message, nobody attached and 30 minutes end it in the error that
     carries the record (the card then resends from the turn's start).
   - Not covered: a refusal at a turn's first request (resending is the
     same thing there); a provider that raises the refusal; a reload during
     a hold (the card returns when the hold ends).
   - Step 2's shedding still runs first on a person's turn, so the hold is
     reached only when shedding could not make room either.
   - Chat list (2026-12-24, supersedes the chip and folder behaviour
     described next; `components/WaitingOnYou.tsx`): a waiting row has one
     amber mark in the left column, where the checks are: a pause glyph
     (context hold), a key (tool approval), a check (diff wait) or speech
     bubbles (a task's question). The words "Waiting on you" follow the
     title only when the whole title and the chip fit on the line. A
     collapsed folder shows the same marks between its icon and its name,
     one per reason with a count,
     and counts a diff wait as waiting, not as a finished response.
   - Chat list (2026-12-01): a held conversation's row shows the static
     amber "Waiting on you" chip (pause glyph; "Waiting" at compact
     density) in place of "Processing…", and a collapsed folder counts it
     as waiting, not processing (`useRecoveryHoldLookup`, `awaitingRecovery`
     on the row, `FolderStatusRollup.waiting`). The stream stays open for
     the whole hold, so the row used to spin for up to 30 minutes. A turn
     waiting on a tool approval gets the same chip with a key glyph
     (`utils/consentWaitStore.ts`). A turn waiting for its diffs keeps its
     green check, and a collapsed folder now counts it as a finished
     response instead of processing. Only the tab that is streaming the
     turn knows of a hold; a tab that has not attached keeps its previous
     row state. Tests:
     `frontend/src/components/__tests__/chatRowWaitingOnYou.test.ts`.
5. Server-started ladder. **Built 2026-11-30**: `app/utils/overflow_unattended.py`
   (`recover`), called from the executor's `CONTEXT_LIMIT` branch after
   `overflow_resend.recover` has declined and before `auto_handoff.on_rejection`;
   tests `tests/test_overflow_unattended.py`.
   - The planner's plan (`overflow_recovery._unattended`) is applied to the
     live request: fold everything eligible, move unused tools, set
     system-added files aside as handles (`context_budget.set_aside`), mute
     the largest finished turns, shed, drop the user's files
     (`context_budget.exclude`). Each is also written to the chat record so
     the next turn does not undo it; muted turns are found on the record by
     the exact text of their opening message and left alone when that is
     not unique. The model is told what left; the user's line names the
     rungs not needed and why this path was chosen.
   - `handoff` outcome: the file set whose start fits is left for the
     automatic handoff (`auto_handoff.set_handoff_files`, read once by
     `_prepare`), and the turn goes on to `on_rejection` as before (shed,
     ask for the draft, hand off). The in-place rungs are not applied.
   - `stopped` outcome: the record is posted to the conversation that
     started this one (`chat_post`, mode `context`) with what to do about
     the assignment; `auto_handoff.mark_stopped` keeps `after_turn` from
     continuing it; the turn ends in the error, which now carries the record
     for a server-started turn too. A root with no parent stops without a
     report.
   - Collector change: a turn holding a foldable hunt is priced for muting
     at its size after the fold, not before, so it is not folded and then
     muted as well.
   - Not built: the "wait for a person" setting (`Settings.server_decides`
     exists, nothing reads it); undo of what an unattended turn applied.
6. Handoff drafting when over the limit: break it, then fix it (below).

## Closing the gaps (2026-11-30)

Found after step 4 by reading the built pieces against the design. The
first three are built; the rest are decisions and unbuilt work.

1. **The model is told what a resume removed.** Shedding and the tool move
   each appended a notice; the hold's resume did not, so the model went on
   citing muted turns and removed files. `overflow_hold.apply` now appends
   `RESUME_NOTICE` naming the turns and files (built).
2. **A reload during a hold.** The `context_recovery` frame is gone with the
   page. The client calls `GET /api/context-recovery/open` when a
   conversation is streaming and no hold is known
   (`contextRecoveryHold.refreshRecoveryHold`), the way ConsentPanel
   re-fetches open requests, and the card is rendered whether or not any
   response text has arrived yet (built; client diffs).
3. **A second refusal after a resume.** `overflow_resend` keeps the turn's
   refused requests and what recovered each (`record_attempt`,
   `attempt_history`; reset by `stash` at the next turn). The hold records
   its resume as `hold:<what>`. The collector fills `prior_attempts` from
   it, so the record's `attempts` is the whole history and the card's strip
   shows every request, each followed by what was done. A resume refused
   again is held again; `MAX_HOLDS_PER_TURN` (3) then ends the turn in the
   error. Folds and sheds are capped separately (`overflow_resend.MAX_PER_TURN`).
   (built)
4. **Persist the record; make the strip structured.** A recovery that worked
   yields one text line, so the expandable strip has nothing to render and
   nothing is kept for "why did this happen". Decision: a successful
   recovery should yield a `context_recovery` frame with
   `state: "recovered"` and the record, and the record should be saved on
   the conversation as a server-owned field (like `handoffDraft`). Unbuilt.
5. **The CLI.** `ziya chat` and `ziya ask` are person-driven but have no
   card; they still get the error. Decision needed: numbered text choices,
   or apply the recommendation.
6. **Settings.** Only `ZIYA_OVERFLOW_RECOVERY` and `ZIYA_OVERFLOW_TOOL_MOVE`
   exist. The handles listed under "Configuration handles" should become
   `ContextManagementSettings` fields: `overflow_server_decides`,
   `overflow_allow_drop_selected_files`, `overflow_allow_handoff`,
   `overflow_auto_tool_move`, `overflow_fit_margin`. Unbuilt.
7. **Stop-and-report for unattended turns.** When nothing fits, the parent
   receives a peer post carrying the record, so its model can act on it.
   Built with step 5 (`overflow_unattended.report_to_parent`).
8. **Skills within reach.** Decided: moved at the next turn, never mid-turn
   (the system prompt is built once per turn). Unbuilt.
9. **Measurement.** `context_debug` snapshots record a refusal and then an
   accepted call; nothing says the second was a recovery. One field on the
   iteration record (`recovered: "fold+shed"`) would let
   `scripts/context_pressure_report.py` count recovered against fatal
   refusals on another machine, which is the figure that says whether this
   worked. Unbuilt.
10. "One enormous message": the card names the case; "attach it as a file"
    is not an action yet.
11. Turn-to-message mapping uses the turn's opening text; message ids in
    the record would be exact.
12. The hold covers only the yielded-error path, not a provider that raises.

## Tests that matter

- Seam: a real executor turn whose provider stub refuses at iteration N
  continues after fold + tool move, and the model's next request contains
  neither the folded bodies nor the moved tool definitions, and does contain
  the tools already called.
- A refused person-sent turn that cannot recover yields a record, not a bare
  error string; the same refusal on a server-started turn yields an applied
  plan and no card. Join-resumed turn of a person's conversation: no card.
- The tool move writes the conversation layer only: a second conversation in
  the project still sees the tools; a spawned child does not.
- A tool called earlier in the conversation, and a skill that was used, stay
  loaded after the move.
- 800k of selected files: handoff is not recommended (its start is shown at
  its real figure), and an unattended handoff carries a trimmed set whose
  projected start fits.
- A prompt that fits at 90% after the smallest muting is resumed, not handed
  off, and no more is muted than that.
- Unattended muting never mutes the assignment or an unread report (positive
  control: it does mute a large read one).
- Nothing fits: the card says so; the unattended turn reports to its parent.
- Signed thinking after a mid-turn rewrite: the re-sent request is accepted
  by a stub that validates prefix equality.
- Drafting over the limit, each expected to end with a draft or a stated
  reason, never "the model wrote nothing":
  - overflow delivered as an error frame vs. an HTTP error vs. mid-stream
    after tool calls;
  - error text that `is_context_overflow_error` (server) accepts and
    `OVERFLOW_RE` (client) does not, and the reverse;
  - draft tier model with a smaller window than the conversation's model;
  - a non-active conversation loaded from disk;
  - the drafter conversation itself running out of window;
  - a draft that exists but predates the newest work.
