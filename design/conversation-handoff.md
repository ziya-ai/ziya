# Conversation Handoff — deliberate continuation across context limits

Status: **design accepted, unbuilt**. Supersedes the fork/branch parts of
`design/bead-branching.md` where they conflict (one lineage edge model, below).
Companion to `design/conversation-graph-tracker.md`.

## What this is, and what it is not

A handoff is a **conscious, user-initiated** move from one conversation
("segment") to a fresh one when the first has accumulated more context than is
useful. It is not auto-compaction and is never triggered automatically in a
conversation a person is driving (the one exception, a turn nobody is
watching, is "Automatic handoff for unattended turns" below):

- Nothing is summarized *away*. The source segment stays whole, searchable and
  fully usable.
- The new segment starts **empty of transcript** and carries a **handoff
  document** — a short, user-editable prelude with backreferences into the
  source — and relies on the **existing** `chat_search` / `chat_read` tools
  (with a general conversation filter added to `chat_search`) so the model can
  pull any prior turn at full fidelity when it needs it. No handoff-specific
  retrieval tool is introduced.
- The two segments are visibly **chained** in the chat list and inside both
  conversations.

Compaction replaces history with a summary. Handoff keeps history and adds an
*index* into it.

## One lineage edge model (fork / branch / handoff)

Today plain fork stamps only `lineageRootId` (no visible chaining), while
branch-from-bead stamps `branchedFrom` + seam fields (nested, LineageBar). This
design unifies them. Every derived conversation carries:

| field | fork | branch | handoff |
|---|---|---|---|
| `branchedFrom` (parent id) | ✓ *(new)* | ✓ | ✓ |
| `lineageKind` *(new)* | `fork` | `branch` | `handoff` |
| `branchedAtMessageIndex` / `branchedFromLabel` | — | ✓ | — |
| `lineageRootId` (shared bead tree, b2) | ✓ | — | ✓ |
| `handoff` *(new)* | — | — | ✓ |
| transcript copied | all | up to seam | **none** |

The source of a handoff additionally gets `handedOffTo: <child id>`.

Applies to **newly created** forks only; existing forks are not migrated
(migration would move rows in every user's sidebar).

### Beads: shared, not copied

Fork and handoff are *continuation*, so both share the lineage's single bead
tree via `lineageRootId` (the existing b2 resolution in `app/storage/beads.py`).
Completing a bead in any segment completes it for the lineage. No `origin_*`
copies for handoff — those remain a branch (divergence) construct.

Consequence for the handoff document: its **Open threads** section is not
stored text. It is rendered from the shared tree when the prelude is built, so
it is always current in every segment.

The parked "self-root / detach lineage" action is the one place a bead
*snapshot* is acceptable: the user is explicitly severing, the child takes a
copy, the parent keeps its own. Out of scope here.

## The handoff document

Stored on the **child** conversation record, not as a message:

```
handoff: {
  sourceId: string            # == branchedFrom
  sourceMessageCount: int     # turns in source at handoff time
  sourceTitle: string
  document: string            # markdown, model-drafted, user-edited
  generatedAt: int
  editedAt: int | null        # set when the user has changed it
  coverageChecked: bool       # a "Check coverage" pass was accepted/dismissed
}
```

Injected every turn as a context prelude (same channel as `additionalPrompt`),
so an edit at any point takes effect on the next turn without re-running a
turn. Editing message #1 would have required edit-and-resubmit, which becomes
unworkable once the child has history.

### Delivery is split for prompt caching

Providers put the cache marker on the system block (and on the last history
message). Anything that changes turn-to-turn inside the system prompt re-bills
the whole cached prefix — all files, all history — and the run-up to a handoff
is exactly when that prefix is largest. So `split_handoff_prelude` produces
two parts (`app/utils/handoff_prelude.py`):

| part | contents | changes when | delivered to |
|---|---|---|---|
| system | inherited document + predecessor ids + retrieval instructions | user edits the document | `system_prompt_addition` |
| turn | live open threads (bead state), the living draft + merge instruction | every bead change; every draft merge | appended to the **final user message** after a `[Ziya — handoff status for this turn]` marker |

The final user message is never inside a cache boundary on any provider. A
mid-history `system`-role message is **not** a safe alternative: the Anthropic
wrapper overwrites `system_content` with every `SystemMessage` it meets, and
the Bedrock wrapper merges all system messages into the leading block. The
draft prelude carries no percentage for the same reason — it must be
byte-identical across turns. Pinned by
`tests/test_handoff_draft_prelude.py::TestCacheStability`.

### Ownership on the sync path

`handoffDraft`, `handoff` and `handedOffTo` are **server-owned**, like
`_beads`: written by `handoff_write` and the handoff endpoints, only mirrored
on the client. The mirror goes stale the moment the model merges a draft
mid-turn, so the end-of-turn bulk-sync must never be allowed to push it back.
`conversationToServerChat` strips the three; the bulk-sync guard in
`app/api/chats.py` carries the on-disk value forward unconditionally. User
edits and clears go through the PATCH endpoints. `lineageKind` is the
exception — the client authors it on a plain fork — so it keeps the
omitted-vs-cleared (`model_fields_set`) rule.

Drafted sections (model-authored, stored): **Objective · Current state ·
Decisions (with turn backreferences) · Gotchas / dead ends · Suggested next
step.** Derived sections (rendered live, not stored): **Open threads** (shared
bead tree) · **Working set** (file context carried over) · **Predecessor
segments** (ids + titles back to the lineage root).

Backreferences are written as `↗ turn N` / `↗ turns N–M` of a named
conversation id; the prelude tells the model these resolve via `chat_read`.

### Who drafts

**Drawer → "Ask the model to draft it"** runs a **background, non-persisted
turn** with the conversation's full live context: the same history / checked
files / skills a normal send carries, through the same `/api/chat` path, but
the stream is drained and discarded by the client. The **model** is the one
thing it does not inherit: the turn is pinned (per-request `modelSelection`)
to the portable **`medium` tier — the standard model — by default**, resolved
through `/api/model-tiers` for the active endpoint, because drafting is a
summary task and a frontier-pinned conversation would spend ~20x on a
document the user then edits. A selector beside the button offers the other
rungs and "this conversation's model" (its pin); the choice is remembered per
browser (`ZIYA_HANDOFF_DRAFT_TIER`), and an unreadable tier table falls back
to the pin rather than failing the request
(`frontend/src/utils/handoffDraftModel.ts`). The automatic draft written
under context pressure is different: it is part of the model's own turn, so
it runs on whatever model answered that turn. Nothing goes into the composer and nothing streams into the
transcript. The turn's only durable effect is the `handoff_write` the model
performs server-side. The drawer shows a spinner and the draft appears in
place when it lands; the transcript gets a **local notice** (role `system`,
`muted: true` — excluded from every send path, never seen by the model) with
a "Review handoff" link back to the drawer. Disabled while the conversation's
model is responding (the draft would be written from history that lacks the
response in progress), but not while its turn is held waiting for diffs to
be applied (`design/await-diff-apply.md`): that wait has no timer and no
model call is running. The request carries `background: true`
(`app/utils/background_turn.py`), on which the server streams it outside
`chat_turn_relay` (which allows one turn per conversation and would cancel
the held one), turns the diff-apply hold and note off, skips diff validation
and gives the executor a feedback key of its own, so a reply typed for the
held turn is not taken by the draft. A background turn also leaves alone
every record the conversation's own turn keeps by conversation id: the
per-turn tool-call count, the context-pressure, overflow and fold-savings
records, the automatic-handoff turn state, the turn's file selection and its
server-started mark (`background_turn.owns_key`; `background` on
`build_messages_for_streaming`). The client appends the held turn's
finished response to the history it sends, since that text is not a stored
message until the turn ends. Added 2026-11-18; before it the button read
"Wait for the current response to finish" for as long as diffs were unapplied.
Three server-side faults of this turn were found 2026-12-01
(`tests/test_background_turn_tool_access.py`): the body stream's
`_keepalive_wrapper` ran each frame in a new task, so the ContextVars
`stream_chunks` sets never reached `handoff_write` (it failed with "no
conversation_id is set" on every background turn; relayed turns, driven by
one task, were unaffected); an `ask`-mode tool call parked for 24 h with no
surface to answer it (the drawer ignores `consent_opened`); and the per-turn
tool-call ceiling was shared with the conversation's own turn. The wrapper
now drives the generator from one task, the consent gate refuses under a
background turn (`headless`), and the guards use the background key.

**The drafting request on the client (2026-12-01).** Three failure shapes
were reported on other installs: a spinner that never returned; "the model
finished without saving a draft" with no reason (every committed build's only
text; the reason-reporting below was in the working tree); and a request
that came back with no text and no error (the same 3-second toast, missed).
Five avenues were traced; what was found and what is now built:

| Cause | Where | Now |
|---|---|---|
| The browser never sent the POST: six connections per origin, and a full mux (64 attaches) gave each further running child a dedicated stream (`attachViaMux` 429 → `dedicated()`); one Exhaustive root (64 running) plus a viewed stream and a mux exhausted the budget, and Chrome queues with no timeout; the server log shows nothing | `chatTurnMux.ts` | A full mux opens a second mux; dedicated only when that is refused too |
| `handoff_write` could not find the conversation: `_keepalive_wrapper` ran each frame in a new task, losing the ContextVars | `server.py` | one pump task (above) |
| A gated tool parked the turn for 24 h with no panel to answer | `consent_gate.py` | refused under `headless` (above); a refused call now also yields a `tool_display`, so the client sees "called and refused", not "not called" |
| A refused prompt reached the client untagged, and the client's regex accepted 2 of 9 provider phrasings | executor, `handoffDrafter.ts` | `build_context_limit_chunk` tags it `context_size_error`; `runBackgroundTurn` puts `error_type` on the thrown error's `code`; `isContextOverflowError` checks the code first and the widened regex second |
| No timeout, cancel or progress; a 3 s toast was the only record of the outcome | `useHandoffDraftRequest`, `HandoffDrawer` | `handoffDraftStore.ts`: per-conversation phase (sending / waiting for the model / reading, with time since the last frame / calling `handoff_write` / verifying), Cancel (aborts the fetch, which ends the non-relayed turn), a watchdog (120 s without a frame → stall; 15 min in all → timeout; no response headers in 15 s names the connection queue), the draft re-read after any error or abort, and a persistent outcome Alert with "Try again" and "Draft from a separate conversation" |
| The drawer is mounted once and switched by prop; `busy` and `reload` were unkeyed, so A's in-flight draft showed B as drafting and A's document landed in B's editor under B's id | `HandoffDrawer.tsx` | the drawer renders its own conversation's store entry; a reload result is applied only when the drawer still shows that conversation |

Not done: a cap on how many background turns one tab attaches (with the
second mux the connection budget no longer depends on it; the server-side
cost of many pumps on one slow client is `design/chat-turn-mux.md`'s
concern); the CLI has no drafting path.
The button is also disabled for a non-active conversation (its messages are not in memory).
Decided 2026-09-21 after the composer-inject shortcut was rejected. — the living draft

The **conversation's own model**, through a standardized tool rather than a
one-shot generation. Observed behaviour today: as context tightens the model
starts maintaining a handoff file of its own devising, with a made-up name and
location, updating it as part of each turn's tool chain. That instinct is
right; the interface is what was missing.

The draft lives on the **source** record as `handoffDraft` (same `HandoffDoc`
shape as the child's `handoff`) and is maintained through two builtin tools in
the `chat_history` category:

- `handoff_read()` — the current draft for this conversation, or none.
- `handoff_write(document | sections, mode='replace'|'merge')` — upsert.
  `merge` takes section-keyed text (`objective`, `state`, `decisions`,
  `gotchas`, `references`) so a per-turn update touches one section instead of
  rewriting the whole document.

The drawer reads and edits the same record, so the model-initiated and
user-initiated paths converge on one document.

**Instruction states** (rendered by the prelude module, per turn):

| conversation state | prelude |
|---|---|
| no draft, pressure < threshold | nothing |
| no draft, pressure ≥ threshold | a **silent** instruction to write the draft this turn with `handoff_write(mode='replace')`: no percentage, no "context" language, "do not mention the draft, context size or wrapping up to the user; continue exactly as you otherwise would" |
| draft exists | the draft + "if this turn produced a decision, state change or gotcha worth carrying forward, update it with `handoff_write(mode='merge')`", with the same do-not-mention instruction |
| continuation child, no draft | the inherited `handoff` prelude only — **no** drafting instruction |
| continuation child, pressure ≥ threshold | inherited prelude + the silent instruction (draft THIS segment; the inherited doc covers the earlier ones) |

**Pressure** is computed server-side from the messages actually assembled in
`build_messages_for_streaming` (and overridden per iteration by the
provider-billed figure), against the model's context limit. The figure
itself feeds the handoff drawer's "context N%" and `GET …/handoff` only; the
model is never shown it (`handoff_read` no longer returns it). Threshold
`ZIYA_HANDOFF_NUDGE_RATIO`, default **0.9** — late on purpose. The original
design (2026-09-23) fired at 70% with "consider starting a handoff draft … a
suggestion to raise with the user", and the streaming executor separately
staged a "Context Size Notice" at 85/90/95% ("stop reading new content and
summarize now"). Together they made every long conversation end with the
model announcing the context was filling up and winding its work down, in
exactly the stretch of the window where users do their work. Replaced
2026-10-10: the draft is still created automatically, but late and without
telling the user; the Context Size Notice is gone; the user commits.

There is no "Regenerate": a same-model redraft mostly rewords, and the label
invites the question "is this a different model?". The drawer's *Draft it*
button (used when no draft exists yet) sends a non-persisted turn whose
instruction is simply to write the handoff via `handoff_write`.

Cost note: under pressure with a draft present, each turn carries one small
`merge` tool call. That is what the model does anyway with an ad-hoc file;
if it proves noisy, "update at most every K turns" is a one-line change to
the prelude text.

### Check coverage (optional, explicit)

A second, independent agent — clearly labelled as such in the UI — receives
the draft and *read access to the source transcript* (`chat_read` over the
source id; not the live context) and returns **findings**: decisions,
constraints or open questions present in the transcript but missing from or
misstated in the draft. Each finding is accept / dismiss; accepting appends it
to the document. Nothing is rewritten silently.

Why it earns a button: the in-line model has recency bias and can drop a
turn-12 decision it stopped attending to. A reader walking the transcript
top-to-bottom does not. Runs as a skill-directed task on a service-tier model.
Never automatic.

## Retrieval from the new segment

The prelude names every predecessor segment id. Retrieval uses the general
tools, not a handoff-specific one:

- `chat_search` gains a general `conversation_ids: [...]` filter — restrict to
  listed conversations. Today there is **no** per-conversation filter at all;
  this is a gap in the tool regardless of handoff (e.g. "find where we decided
  X in *this* thread"), and handoff is simply its first hard requirement.
  Without it a "search the prior thread" nudge returns hits from every
  conversation in the project.
- `chat_read` already takes a single id and needs no change.
- The prelude tells the model which ids to pass. Nothing in the tool layer
  knows about handoffs or lineage; the knowledge lives in the prelude text.

This ships **with** the first pass, not as later polish — it is what makes the
backreferences followable.

## Source segment after handoff

Banner at the foot of the source: *"Continued in → ‹child title›"* (click to
navigate). Row and body **dimmed**, not locked — enough to signal "this is not
the most recent part of the conversation", nothing more. Sending in the source
still works; the first time someone needs one more question in the old thread,
a lock would be wrong.

## UX surfaces

1. **Trigger.** Row action menu: Fork / Branch / **Hand off…**; slash command
   `/handoff`; and a quiet offer beside `TokenCountDisplay` once context passes
   a threshold (default 70% of the model window). An offer, never a nag, never
   automatic; dismissible per conversation.

2. **Handoff drawer.** Header: source title, turn count, token estimate
   before → after. Editable sections as above (derived sections shown read-only
   with their provenance: "from beads", "from file context"). Working-set chips
   removable. Footer: *Check coverage* (labelled "runs a separate agent") ·
   Cancel · **Create continuation ⇢**. Commit creates the child, navigates to
   it, and pre-fills (not sends) the composer with "Pick up from the handoff."

3. **In the child.** A collapsible **Handoff card** in the LineageBar slot
   (LineageBar already renders there for branches; the card is its
   handoff-flavoured sibling) with *Edit* — reopens the drawer against the
   stored document. Predecessor breadcrumb for hop-by-hop navigation.

4. **Chat list.** A handoff chain is a sequence, so its segments are
   listed **at one depth**, in order, in the list that holds the chain's
   first segment, joined by a bracket down the left edge
   (`frontend/src/utils/handoffChains.ts`, changed 2026-11-30). Forks,
   branches and spawned children still nest, so an indent always means
   "child" and the bracket always means "continued"; but a child of any
   segment is listed under the chain's **last** segment (a continuation
   takes over its source's role, and its children with it), so the
   segments stack with nothing between them and the children follow. A
   TaskPlan folder anchored to a segment is placed after the chain for the
   same reason (`chainAnchorIndex`). Any conversation with children, in a
   chain or not, gets a lighter rail one indent in that hangs from it to its
   last child, or to the line counting hidden children (`familyRails`). Earlier
   segments are dimmed (never hidden, never locked). Every segment carries
   an **ordinal badge** (`1/4` … `4/4`) from `handoffSegmentOrdinals`
   (`frontend/src/utils/lineage.ts`): a link needs
   `B.lineageKind='handoff'`, `B.branchedFrom=A` and `A.handedOffTo=B` to
   agree, so a superseded second continuation is unnumbered, outside the
   bracket, and nests under its source with ⛓. A continuation whose source
   is not loaded keeps `⛓ 2/2` and no bracket.

   - The chain sorts as one unit, in the place of whichever segment sorts
     first (pinned, running, most recently used).
   - The chain also moves as one unit. Its place in the list is the first
     segment's `folderId`, so moving any segment to a folder sets `folderId`
     on every segment (`handoffChainSegmentIds`). Setting it on a later
     segment alone changes nothing on screen.
   - A chain of six or more folds its middle behind one line
     ("▸ 13 segments (2–14)"). The first segment and the last two are
     always listed, as is any segment whose subtree holds the open
     conversation or is running or unread. Clicking the line lists them
     all and leaves a "▾" line that folds them again. The open state is
     per browser session.
   - Under a recency filter an old segment with no visible children is
     hidden like any other old conversation; the badges of the ones that
     remain still give their true positions.

   *Replaced 2026-11-30:* nesting a continuation under its source, one
   level per hop (A ▸ B ▸ C, badges `1/3 ⇢`, `⛓ 2/3`, `⛓ 3/3`). Titles were
   clipped by the fourth segment and automatic chains run to ten.

   *Rejected (built as step 5, reverted in use):* collapsing a chain into
   **one row** owned by the newest segment with a "N segments" pill for the
   predecessors. The theory was that a long linear track would indent off
   the right edge; in practice the source appeared to vanish from the list
   entirely, which is the opposite of the visible trail the feature exists
   to provide. The fold described above differs in the two ways that
   mattered: the first segment stays in the list, and the line that stands
   for the middle sits where the segments were and opens in place.

## API

```
tools (model-facing, chat_history category):
  handoff_read()                                 → { draft | null, inherited_handoff | null }
  handoff_write(document|sections, mode)         → { draft }   upserts source.handoffDraft

GET   /api/chats/{id}/handoff/draft     → { draft | null }      the drawer reads this
PUT   /api/chats/{id}/handoff/draft     { document } → 200      user edit (sets editedAt)
POST  /api/chats/{id}/handoff/draft     → 202                   "Draft it": non-persisted turn
       on the conversation's model, instruction = write it via handoff_write;
       used only when no draft exists yet
POST  /api/chats/{id}/handoff/check     { document } → { findings: [{kind, text, turns}] }
       skill-directed service-tier agent with chat_read over {id}
POST  /api/chats/{id}/handoff/commit    { document, workingSet } → ChatSummary (child)
       copies the (possibly edited) draft to child.handoff; creates child with
       branchedFrom, lineageKind=handoff, lineageRootId, additionalFiles=workingSet;
       sets source.handedOffTo.  source.handoffDraft is LEFT IN PLACE — it keeps
       living if the user continues in the source.
PATCH /api/chats/{childId}/handoff      { document } → 200      edit the inherited doc
```

`ChatSummary` gains `lineageKind`, `handedOffTo`, and a boolean `hasHandoff`
so the sidebar can render the chain and dimming from the listing alone (same
reason `flags` is declared on the summary — the sidebar never has the full
record).

## Build order

1. **Done.** Storage + models: `lineageKind`, `handoff`, `handedOffTo`; plain
   fork sets `branchedFrom` + `lineageKind='fork'` (`forkLineageFields` in
   `frontend/src/utils/lineage.ts`); `ChatSummary` fields. Tests:
   `tests/test_handoff_lineage_fields.py`, `frontend/.../forkLineage.test.ts`.
2. **Done.** `chat_search(conversation_ids)` — a general filter on the
   existing tool, not a handoff-specific one; the tool layer knows nothing
   about handoffs. Prelude: `app/utils/handoff_prelude.py`, appended to
   `system_prompt_addition` in `build_messages_for_streaming` (the one choke
   point web/CLI/delegates share). The prelude walks `branchedFrom` back
   through *handoff* hops only (a fork/branch ancestor copied its transcript
   into the source, so it is not a separate segment). Tests:
   `tests/test_handoff_prelude.py` (seam: document + predecessor ids + open
   beads from the shared root tree; closing a bead via the child removes it
   from the next prelude), `tests/test_chat_search_conversation_ids.py`.
3. Living draft: `Chat.handoffDraft`; `handoff_read` / `handoff_write` tools;
   prelude instruction states (draft-present → per-turn merge instruction;
   pressure ≥ threshold → nudge; continuation child → no drafting
   instruction). Server-side pressure computed from the assembled messages.
   Seam tests: a `handoff_write` call changes the next turn's prelude; a
   child with an inherited doc and low pressure gets **no** drafting
   instruction; the nudge appears exactly at the threshold.
4. **Done.** `app/api/handoff.py`: GET state, PATCH draft (source; empty
   clears), PATCH inherited doc (child), POST commit (child record with
   `lineageKind=handoff`, shared `lineageRootId`, source `handedOffTo`;
   title auto-increments "(N)"). Frontend: `HandoffDrawer` (row menu "Hand
   off…"; edit / save / commit; "Ask the model to draft it" places a
   `handoff_write` request in the composer — a *persisted* turn, not the
   non-persisted turn first proposed: honest, visible, and the source is
   about to be left anyway), `HandoffBanner` (source notice + continuation
   card with inline edit) in the LineageBar slot, sidebar row dimmed with ⇢
   when handed off and ⛓ on a continuation. Tests:
   `tests/test_handoff_api.py` (seam: commit → child prelude carries
   document + predecessor + shared open beads; closing via the child drops
   the source's openBeadCount), `frontend/.../HandoffBanner.test.tsx`.
   A continuation nests under its source like a fork.

6. **Fork forward link.** `forkConversation` (ChatContext) leaves the same
   local notice on the SOURCE that a handoff commit does — system + muted,
   `handoffNotice: { kind: 'forked', targetId: <fork id> }` — appended at
   the moment of forking, so it marks the fork point and anything the
   source says afterwards follows it. The fork's copy is taken before the
   append, so a fork never carries its own back-reference. `HandoffNotice`
   renders it with the fork glyph and an "Open “…”" link; a fork notice
   never borrows the record's `handedOffTo` and offers no "Review handoff".
   In the sidebar a fork child carries the fork glyph in the leading slot
   (replacing the chat bubble), as a continuation carries ⛓. Tests:
   `frontend/src/components/__tests__/HandoffNotice.test.tsx` (forked kind),
   `frontend/src/context/__tests__/forkForwardNotice.test.ts`,
   `frontend/src/components/__tests__/forkGlyph.test.tsx`.
5. **Reverted.** Chat-list chain row (`buildHandoffChains`, `handoffSegment`
   children, "N segments" pill). Shipped, then removed after use: the source
   disappeared from the list. See "Chat list" under UX surfaces. The ⛓ / ⇢
   row marks from step 4 are the whole chat-list treatment.
6. Check-coverage agent.

## Automatic handoff for unattended turns (built 2026-11-27)

`app/utils/auto_handoff.py`. A server-started turn (a `chat_spawn` child, a
parent resumed by its children's join, a turn started by a post) has nobody
to commit a handoff, and a research child's whole assignment is one turn of
many tool iterations. The tributary fold acts between turns only, so such a
turn grew until the provider rejected the prompt, and the child's role ended
with it: no report to its parent, and its own children reporting to a
conversation that would never run again.

Applies only to a turn `stream_chunks` was told is `server_started`. A turn
a browser sent is never touched, at any rigor.

```mermaid
flowchart LR
  T[before the turn's first model call] --> B{reading 80% or more?}
  B -->|no| RUN[turn runs, no reading ends it]
  B -->|yes| C[notice: write the draft now]
  C --> R{next reading under 75%?}
  R -->|yes| W[withdrawn: carry on]
  W --> RUN
  R -->|no| D
  RUN --> X{provider refuses a request}
  X --> S[remove the tool results that request added]
  S --> N[notice: write the draft now, request sent once more]
  N --> D{draft saved, or 3 more calls}
  D --> H[hand off]
  X -->|refused again, or nothing to remove| E[turn ends in the error]
  E --> H
  H --> I[continuation running, source turn ends]
```

- **Notice** (once per turn, at its start or after a refusal): unlike the silent 90% draft instruction, the
  model is told the conversation is being continued and to call
  `handoff_write(mode='replace')` as its only call, for a successor with
  none of the transcript; not to report, spawn or start new work.
- **Cut**: the executor asks `at_iteration` before each model call. On
  `handoff` it writes one line into the source's transcript (a link to the
  continuation) and ends the turn. The research gate does not run.
- **No draft**: the document is written by the harness: the assignment and
  an instruction to read the source's last turn with `chat_read`.
- **Rejected prompt**: `ServerTurnWriter._finish` calls `after_turn`, which
  hands off when `record_context_overflow` fired during the turn.
- **Continuation**: the record a commit writes (`build_handoff_child`), title
  "(N)", `handoff.auto = {sourceId, reason, generation, assignment}`, and a
  first message that says whose role it has taken, the assignment, who waits
  for its report and which children report to it. Its turn is started before
  the source's turn ends.
- **Role**: `spawnedBy` and `researchContext` are the source's, so the depth
  and the rigor are unchanged and `chat_post(chat_id="parent")` reaches the
  conversation that is waiting. `spawn_join.transfer` replaces the source
  with the continuation in its parent's pending join and re-keys the
  source's own pending join; a report addressed to the old id is counted for
  the new one. `chat_post` resolves `"parent"` through an automatic handoff
  (not through one the user committed).
- **Refused** (nothing created): a handoff drafter; a continuation that has
  produced nothing (it would hand off to another that is over the limit
  too); generation 10 of a chain; a continuation whose turn cannot start.
- Settings: `ZIYA_AUTO_HANDOFF=0` turns it off;
  `ZIYA_AUTO_HANDOFF_TURN_START_RATIO` (0.80) is the only ratio.
  `ZIYA_AUTO_HANDOFF_RATIO` and `ZIYA_AUTO_HANDOFF_HARD_RATIO` are no
  longer read.

- A running turn is never cut on a context reading (changed 2026-11-29;
  it was asked for a draft at 80% and cut at 92%). What a turn read and
  reasoned over since it began does not survive a handoff: the
  continuation gets the draft and a pointer to the transcript. A reading
  is also an indirect measure; a handoff was reported at 43% that the
  code could not account for. The trigger for a running turn is the
  provider refusing a request as larger than the window
  (`on_rejection`, called from the executor's `CONTEXT_LIMIT` branch).
  The refused request is the previous one, which was accepted, plus the
  model's reply and the tool results that followed. Results of 2,000
  characters or more among those are replaced by a stub, the model is
  told to write the draft (`REJECTED_NOTICE`) and the request is sent
  again, once per turn. The cut then follows the draft, or three more
  model calls, and is not withdrawn on a reading (it fell because results
  were removed). When there is nothing to remove, or the request is
  refused again, the turn ends in the error and `after_turn` continues
  it with a harness-written document.

- Before a turn's first model call the prompt is the replayed record, the
  previous turn has ended and printed its result, and nothing in-turn
  exists to lose; that is the one place a reading (80%) asks for a draft.
  After the notice, every later check re-reads the pressure first; under
  the ratio less `CLEAR_MARGIN` (five points) the request is withdrawn,
  the model is told to carry on (`WITHDRAWN`) and the turn is no longer
  armed.

- Every automatic handoff records why on the continuation,
  `handoff.auto.trigger`: `by` (`turn_start` or `rejection`), the
  iteration, the reading and ratio or the provider's message and what was
  removed, tokens and limit as recorded, and the iteration, reading and
  reason at the cut. The same dict is logged (`⛓ AUTO_HANDOFF: … cut:`).

Not covered:

- Pressure is the last provider-billed input, one model call behind. Tool
  results that overflow the window are removed by `on_rejection`; the
  model's own reply to the refused request is not, so a reply that alone
  overflows goes to the harness-written path.
- Reports that reached the source before the handoff stay in its record; the
  continuation is told to read them there.
- The first, browser-sent turn of an exhaustive question is interactive and
  is not handed off; its join-resumed turns are.
- State is in memory, like the join's.

## Tests that matter

- Handoff child shares the bead tree: complete a bead in the child, the
  source's open-bead count drops (asserted on the summary listing).
- Editing the document in the child changes the next turn's prelude without
  creating a message.
- `chat_search(conversation_ids=[source])` returns only source hits.
- New plain fork nests under its parent; an old fork's placement is unchanged.
- Source after handoff still accepts a send (not locked).

## Decisions log

- Handoff shares beads via `lineageRootId` (no copies) — user, 2026-09-20.
- New forks only get `branchedFrom`; no migration.
- Source: banner + dimmed, never locked.
- No "Regenerate". Optional, clearly-labelled second-agent coverage check.
- Lineage-scoped `chat_search` ships in the first pass.
- The draft is a living document on the SOURCE, maintained by the model via
  `handoff_write` each turn once it exists; a continuation child does not
  start its own draft until asked or nudged by context pressure — user,
  2026-09-20. Replaces the one-shot "draft endpoint" design.
- A server-started turn is handed off automatically near its context limit
  and the continuation takes over its role; interactive conversations keep
  "the user commits" — user, 2026-11-27.
- Review findings, 2026-09-20: volatile prelude parts moved out of the system
  prompt onto the final user message (cache busting on every turn once a
  draft existed); `handoffDraft`/`handoff`/`handedOffTo` made server-owned on
  bulk-sync (a stale client mirror reverted model draft merges). Both were
  green under the original tests, which exercised only the omitted-field
  case and never asserted on placement.
