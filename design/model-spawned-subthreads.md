# Model-Spawned Child Conversations

Status: **design accepted 2026-11-18; build in progress** (see "Build order").
Replaces the 2026-09-24 "subthread" design (own lineage kind, hidden parent
prefix, proposal tile, report/read tools, `spawned` bead status), which was
rejected: see "Rejected".

Builds on `design/conversation-post.md` (`start_server_turn`),
`design/conversation-handoff.md` (handoff document, predecessor chain) and
`design/conversation-single-writer.md` ("Turn authorship").

## Requirement

A spawned child is exactly what the user gets by forking the parent, typing
an instruction and pressing Enter, done for N children at once and nested
under the parent.

The case: the model lists five directions; the user says "pursue all five";
five conversations appear under the parent, each already working.

**Indistinguishable while running and after.** From the moment it is created
a child shows in the sidebar under its parent with the running spinner.
Opened mid-turn it streams live with Stop, mid-turn feedback, consent prompts
and Apply. When it finishes it gets the unread check. Afterwards the user can
continue it, fork it, hand it off, or have it spawn children of its own. Any
difference from a browser-started turn is a bug, not an accepted gap.

**One deliberate difference: the row glyph.** A spawned child's row leads
with the spawn glyph (`SpawnGlyph`, a sprout) instead of the fork glyph or
the ⛓ of a handoff continuation. Its record kind is chosen by parent size,
so siblings of one call could otherwise carry different glyphs, and a
handoff-style child read as a continuation of a handed-off parent. It gets
no chain ordinal. The marker is driven by `spawnedBy` on the summary.

## The child record

Built from the two existing kinds, chosen by parent size. No new
`lineageKind`.

| Parent replay | Child | Record |
|---|---|---|
| ≤ 40% of the child model's context window | fork | as `chat_fork`: `lineageKind="fork"`, copied transcript, `branchedFrom`, `lineageRootId` |
| > 40% | handoff-style | as a handoff continuation: `lineageKind="handoff"`, empty transcript, `handoff` document (per-turn prelude), `branchedFrom`; the predecessor chain gives it `chat_read` / `recall_tributary` on the parent |

- Either way: plus one **human message** (the instruction), plus a turn.
- `context: "auto" | "full" | "handoff"` per item overrides the threshold.
- The parent of handoff-style children is **not** marked `handedOffTo`. It
  stays live and has N such children.
- **Handoff document:** one, shared by all handoff-style children of a call:
  the parent's `handoffDraft` when it has one, else `handoff_document` from
  the spawn call. Only the instruction differs per child. A call that needs
  one and has neither is refused with a message saying so.
- Folder, `contextIds`, `skillIds`, `additionalFiles`, `modelPreference` are
  copied from the parent, as a fork does. A per-item `model` overrides the
  pin. The spawning turn's file selection is added to `additionalFiles`
  (a server-started turn has no window to take it from).
- A fork copy leaves out messages muted in the parent? **No**: it copies what
  `chat_fork` copies. Parity with the hand-made fork is the rule.

## Tool

```
chat_spawn(
  items=[{title, instruction, context?, model?}],   # 1..16
  handoff_document?,
)
-> {children: [{conversationId, link, title, kind}]}
```

For each item: create the record, append the instruction, start the turn
(`start_server_turn`). All turns start together. The model lists the links
in its reply; nothing else is added to the parent.

**Children or a Task Card** (revised 2026-11-22). Children keep the
parent's context, so they are the general-purpose way to research several
avenues at once. The call does not wait, but a child can report: its
instruction tells it to `chat_post` (submit) into the parent when it
finishes and to keep a status file under `.ziya/`. The post is live
feedback if the parent's turn is running and starts a parent turn if not.
A Task Card is for fixed structure: one step repeated over many items, set
stages, structured parallelism or branching in small isolated contexts.
The description first said "nothing comes back to you" and sent any work
whose results the model needed to a Task Card; that was false and kept the
model from using children for research. Remaining gaps are listed in
`design/research-modes.md` ("Children already report back").

Declares a consent op key, as `chat_post` does, so a deployment can put it
behind the consent prompt in `permissions.json`. Ungated by default.

## Limits

- 16 items per call.
- Depth: a child may spawn. Cap 3 levels below the lineage root (a setting).
  It exists to stop a runaway loop.
- 32 server-started turns running at once per lineage root
  (`ZIYA_SPAWN_MAX_RUNNING`). A call that would exceed it is not refused:
  every child is created, and those over the cap are queued and started as
  running turns end (design/spawn-supervisor.md, "The running cap and the
  start queue").

## Server-started turns must behave like browser-started ones

This is most of the work, and it also closes the open items of
`conversation-post.md` (`chat_post` submit turns).

| Aspect | Before | Needed |
|---|---|---|
| Done marker | works (`ServerTurnWriter` sets `hasUnreadResponse`) | nothing |
| Running marker | sidebar spinner reads browser-local `streamingConversations` | feed the relay's active server-authored turns into it |
| Live text, Stop, feedback, consent on open | `decideReattach` refuses `server_authored` turns | normal reattach; see below |
| Apply mid-turn | `hold_for_diff_apply` fixed off at turn start | decided when a diff closes: on if a browser is subscribed |
| Files | `files: []` | spawn copies the selection to `additionalFiles` |
| Consent prompt nobody sees | waits silently | "needs you" marker on the row |

### Attaching to a server-started turn

The browser refuses these turns for one reason: a reattach runs the send
pipeline, which saves an assistant message at stream end, and
`ServerTurnWriter` has already saved one under its own id.

Fix: the relay's turn status carries the writer's `message_id`. A reattach
to a `server_authored` turn runs the unchanged send pipeline and stamps its
end-of-stream message with that id. bulk-sync merges by message id and keeps
the on-disk content, so the browser's save adds nothing and there is one
message. The writer keeps checkpointing whether or not anyone attaches.

## Build order

1. **Server-turn parity** (above): running marker; reattach with shared
   message id; per-diff apply hold; "needs you" marker. *In progress
   2026-11-18.* A browser polls `GET /api/chat/turns/active` and attaches to
   every running server-authored turn of a conversation it knows through
   the normal send pipeline, so the spinner, live text, Stop, feedback,
   consent prompts and the unread check are the pipeline's own. The apply
   hold ends when no browser is attached (`chat_turn_relay.has_viewer`).
   A hidden tab does not attach; with no browser attached a consent prompt
   still waits unseen until one is.
2. **`chat_spawn`:** records by the 40% rule, instruction, files, limits,
   `start_server_turn` per child; sidebar arrival without reload. *Built
   2026-11-18* (`app/utils/chat_spawn.py`, tool in
   `app/mcp/tools/chat_spawn_tool.py`), with these differences from the
   text above:
   - **The fork copy ends at the last answered point.** When the model
     calls the tool, the parent's record ends with the user's request to
     spawn (the reply is still streaming), so the copy drops trailing
     unanswered human messages and a running turn's partial save. The
     instruction takes their place.
   - **"Parent replay" is measured** as the size the parent's last turn
     was assembled at (system prompt, files and history), else an estimate
     from the record.
   - **Depth counts spawned levels only** (`spawnedBy` on the child). A
     hand-made fork or handoff in between does not count.
   - **Concurrency cap** counts turns started by `chat_spawn` under the
     lineage root, not every server-started turn.
   - **Sidebar arrival:** the tool's result raises
     `conversationOrganizedFromBackend` in the spawning browser, whose
     handler fetches the conversations the result names and adds them to
     the list (`pullBackendCreated` in `ChatContext.tsx`,
     `utils/backendCreatedConversations.ts`); the attach poll then picks
     the children up within 4 s. Another browser sees them at its next
     30 s sync. As first built (2026-11-18) the handler only called
     `syncWithServer`, which returns at once while any conversation in the
     tab is streaming; the spawning conversation is, so the children
     appeared when every stream in the tab had ended. Fixed 2026-11-20;
     `chat_fork` had the same delay and takes the same path.
   - **A child that ends before the tab attaches** (a turn shorter than
     the 4 s attach poll): the tab keeps the ids of children it added.
     The attach poll publishes each result as a window event
     (`ACTIVE_CHAT_TURNS_EVENT`), so no second poll is added; on each
     one the tab fetches a child whose turn is no longer running and
     that is not streaming in the tab (`settleCreated`). The fetched record replaces the local one only
     when it ends with a finished assistant message and the local copy is
     neither newer nor longer. Five fetches per child at most.
   - **Arrival does not depend on the tool-result pull** (2026-11-22).
     That pull is one attempt in the tab streaming the parent. Six
     children were reported on disk and running with none in the sidebar,
     and their links opened an empty conversation. Two additions in
     `ChatContext.tsx`: `pullUnknownServerTurns` runs on each
     `ACTIVE_CHAT_TURNS_EVENT` and fetches any conversation with a running
     server-started turn that the tab does not hold (this project's or a
     global one; a failed fetch is retried, an answered one is asked at
     most five times); `loadConversation` fetches a conversation that is
     not in the list.
   - **Not done: consent op key.** The tool declares none.
3. **Acceptance test.**

## Tests

- **Acceptance:** a spawned child and a hand-made fork-plus-send produce the
  same sidebar row states over time, the same transcript, and the same
  record on disk (ids and timestamps aside).
- A browser that reattaches to a server-started turn and saves at stream end
  leaves exactly one assistant message on the record, with the writer's id.
- Stop from an attached browser ends the turn; the record holds the partial
  answer with `turnStatus: stopped`.
- A spawned child never opened ends with its first assistant turn on its
  record and `hasUnreadResponse`.
- Over the threshold the child has `lineageKind="handoff"`, an empty
  transcript before the instruction, the shared document, and the parent has
  no `handedOffTo`.
- Depth and concurrency caps refuse; nothing is created on a refused call.

## Rejected

- A `subthread` lineage kind with the parent transcript sent to the model
  but not displayed: a child must be a regular fork or handoff-style
  conversation.
- A proposal tile / review step in the parent: the children are the only UI.
- A view-only attach for a running child.
- Read-only children.
- `subthread_report` / `subthread_read`, the `spawned` bead status, and a
  "compare results" step. Parent notification when children finish may be
  added later as a parameter on `chat_spawn`.

## Open

- Tab-only model pin is not seen by a server-started turn; a child uses the
  record's pin unless the item names a model.
- Sibling prompt-cache behaviour for N forks started at the same instant is
  unmeasured.
