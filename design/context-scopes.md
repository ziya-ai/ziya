# Context scopes: conversation-owned context, peer files, scoped context items

Status: **proposed 2026-11-22, not built** · Owner: maintainers

Builds on `design/auto-context-tiers.md` (owners, tiers, handles),
`design/conversation-references.md` (references), 
`design/model-spawned-subthreads.md` (`chat_spawn`) and
`design/research-modes.md` (children under Deep / Exhaustive).

## Vocabulary

| | Bench (`design/capabilities-hub.md`) | Context (this document) |
|---|---|---|
| Holds | what the model can do: skills, MCP servers | what the model is looking at: files, saved contexts, URLs, PDFs, conversation links |
| States | on hand / within reach / off | the same three, same meaning |
| Layers | conversation → project → user | conversation → folder → project |

"Shelf" is not used here: the Bench's *shelved* lane means off. Files
written elsewhere in a conversation tree are **peer files**, and they are
within reach. "Source" is not used either: in the Bench a skill source is a
catalog that skills are installed from.

## Problem

1. Multi-level spawned children run out of context window on files, most
   often on a second submission to a child.
2. Which files a turn gets depends on which browser window sent it, in a way
   that cannot be explained in one sentence.
3. Files, URLs and skills become relevant per research branch, but the only
   persistent scopes are the project (saved contexts, default skills) and
   the single conversation (references, `additionalFiles`).

## How it works today (traced 2026-11-22)

A turn's files are

    (window selection − record._modelRemovedFiles) ∪ record.additionalFiles

(`chat_context_files.files_for_turn`, applied in
`server.build_messages_for_streaming`).

| Piece | Where it lives | Scope |
|---|---|---|
| Window selection | `sessionStorage` `ZIYA_CHECKED_FOLDERS` (`FolderContext.tsx`) | one list per browser tab; not keyed by conversation; unchanged by switching conversation |
| `additionalFiles` (+ `_modelAddedFiles`, `_autoAddedFiles`) | chat record | conversation |
| `_autoTrackedFiles` | chat record | conversation; a one-line notice, no content |
| Saved contexts, "lens" | `localStorage` `ZIYA_LENS_<project>` | browser profile, per project |
| References | chat record `_references` | conversation; link-only |
| Default skills / contexts | project settings, folder record | read once, by `create_chat` |

Consequences:

- **The window selection is sent with every conversation that window
  submits.** A file checked while looking at conversation A is in B's next
  turn. A write by the conversation on screen is mirrored into the
  selection, so viewing child A while it works and then typing into child B
  gives B A's output files. This is the peer sharing, and it is a side
  effect, not a rule.
- **Spawn freezes the selection into the record.** `chat_spawn._common`
  sets `child.additionalFiles = parent.additionalFiles ∪ turn_files(parent)`.
  The copied selection has no owner, so it reads as user-pinned: outside
  `auto_add_aggregate_budget`, and never a candidate for demotion.
- **A second submission adds a second copy of the scope.** The child's
  first turn is server-started (`files: []`, record only). The next turn,
  typed in a window, is record ∪ that window's *current* selection.
- **The set only grows down the tree.** A grandchild gets the child's
  record, which holds the parent's record, the frozen selection, and the
  child's own writes.
- **Nothing recovers.** The aggregate budget is checked when a file is
  written, not when a prompt is assembled. Over the window, the turn fails.
- **A new window differs from a duplicated one.** Duplicate-tab copies
  `sessionStorage`, so the selection comes along. A fresh window starts
  empty (plus the doc seed). Both show the record's files, which is why a
  new window has "the same set without some of the files".
- **What a child inherits depends on who sent the parent's last turn.**
  `turn_files` is an in-process map holding the selection of the last turn
  sent for a conversation, overwritten by every sender
  (`note_turn_files`, `server.py`). So the children get:
  - the selection of whichever browser or tab sent the spawning turn (two
    browsers on one conversation spawn different children);
  - nothing, when the spawning turn was server-started: a parent resumed
    by the `report=true` join or by a `submit` post, and every spawned
    child spawning in its first turn. Those turns record `[]`;
  - nothing, after a server restart, until a window sends a turn;
  - whatever the CLI passed, for a CLI turn.
  `context_list_files` and `context_remove_file` read the same map, so the
  model's view of "the window's selection" has the same dependence.
- The lens restore marks saved contexts active in a new window without
  checking their files; only `checkedKeys` is sent.

Not measured: how large the inherited sets are by depth. Chat records on
this install are encrypted at rest and the key is not available to a shell.

## Shape

Three rules.

### 1. Context belongs to the conversation

The file tree's checkboxes edit the conversation on screen. The selection
is stored on the chat record with owner `user`. Every window shows the same
set for the same conversation, and a turn's files no longer depend on who
sent it: a server-started turn, a second window and a reload all assemble
the same prompt.

A window may hold an **overlay**: a list of additions and removals that
exists in that tab only. It is off by default, is turned on from the
context bar ("Use different files in this window"), is always shown as a chip
(`This window only: +2 −1 · Save to conversation · Undo`), and applies only to the
conversation it was made on. That is the tab-differentiable use, named and
switchable.

A new conversation starts with its scope's context items (rule 3) plus a one-time
copy of the user-owned files of the conversation the window was showing.
The copy is what keeps "check files once, keep working" behaving as it does
now. A conversation created in a folder (from the folder's menu, or with a
folder selected) gets no copy: it starts from the folder's and project's
context items only (decided 2026-11-22).

### 2. A child inherits handles; content is budgeted

At spawn a child receives:

| Source | Enters the child as |
|---|---|
| Project and folder context items | by reference, resolved each turn (rule 3) |
| **Brief**: files named for that child (`files` on the `chat_spawn` item) | included |
| The parent's user-owned files | included while they fit the inherited budget, in the parent's order; the rest as handles. Owner `inherited` |
| The parent's `model`, `auto` and `inherited` files | handles |

`inherited` is a fourth owner. It counts against the budget and is
demotable, like `model` and `auto`.

**Peer files.** One index per lineage root of every file written by any
conversation in the tree: path, size, hash, writing conversation and its
title, time. Each conversation in the tree gets the list as handle lines
in the volatile tail (never the cached prefix), newest first, capped, with
its own and its siblings' entries ahead of cousins'. Reading a peer file
is `file_read`; keeping it is `context_add_file` (owner `model`). This is
the peer sharing made deliberate: every child can see what its peers
produced, and pays for a file only when it opens it.

**Budget and recovery.** `contextManagement.system_context_ratio` (0.5 to
start, decided 2026-11-22; 1.0 is today's behaviour): the share of the
model's window that `inherited` + `auto` + `model` files may fill. It is
enforced when the prompt is assembled:

1. Over the ratio: demote system-owned files to handles, stalest first
   (see "Staleness"). Batched as in auto-context-tiers (cache stability).
2. The assembled prompt still exceeds the window: demote all system-owned
   files, then report which `user` files are the remainder. `user` files
   are never demoted.
3. Each demotion is a line in the context bar and in the turn's volatile
   tail ("demoted to handle: … ; read it to bring it back").

This is phase 2 of auto-context-tiers with one more owner and an
assembly-time trigger.

At 0.5 the ratio alone does not guarantee a fit: history plus `user` files
can exceed the other half. Step 2 is what recovers then.

**Staleness.** Nothing records it for an included file today. A file in
context is never read by a tool, so the references store (`_references`,
`last_used_turn`) has no `read` use for it, and its `cited` check runs only
over locators that are already references.

Each system-owned file gets `last_touch_turn` on the chat record, counted
in that conversation's turns. A touch is any of:

| Touch | Source |
|---|---|
| this conversation wrote it | `auto_context.record_conversation_write` |
| a diff in the reply targets it | `apply_ledger` fence paths |
| a tool read or searched it | `pickup_from_tool_display` (already parsed per turn) |
| its path or basename is in the user's message or the reply | `_cited_in`, run over context files as well as references |
| the model added it | `context_add_file` |

An inherited file starts with no touch in the child. The parent's order is
copied once at spawn as `inherited_rank` (0 = the parent's most recently
touched file), and is used only to order the child's untouched files
(decided 2026-11-22). There is no live link to the parent: a missing rank
sorts last, and the first touch in the child replaces it.

Demotion order, until the set is under the ratio:

1. never touched in this conversation: highest `inherited_rank` (stalest
   in the parent) first, then largest first;
2. then by `last_touch_turn`, oldest first; ties, largest first.

Owner is not part of the order. A file the conversation wrote keeps its
change tracking as a handle, as in auto-context-tiers. A file touched in
the current or previous turn is not demoted in step 1, only in step 2.

Being present in the prompt is not a touch. A file the model reasons from
without naming it will look stale; the basename match is the only signal
for that case.

```mermaid
flowchart LR
  P[Project context items] --> R[Resolve per turn]
  F[Folder context items] --> R
  C[Conversation: user, model, auto, inherited] --> R
  S[Peer files] --> H[Handles]
  O[Window overlay] -.this tab only.-> R
  R --> B{Within budget?}
  B -->|yes| I[Included]
  B -->|no, system-owned| H
  I --> T[Prompt]
  H --> T
```

### 3. Context items have a scope and a state

A **context item** is a file, a saved context (a named file group), a URL, a PDF,
or a `ziya://` conversation link. It is attached to a project, a
folder or a conversation, with a state:

- **on hand**: content in the prompt (files, saved contexts);
- **within reach**: one handle line; the model opens it with the tools it has;
- **off**: excluded here ("not here").

These are the Bench's three states (`always | ondemand | off`), with the
same meaning.

A conversation's context items are its own, plus those of each folder up its
path, plus the project's, resolved when the turn is assembled. Nothing is
copied down, so changing a folder's context items changes every conversation in
it at its next turn.

Rules that keep it from growing:

- A folder or project context item is **within reach** unless marked on hand.
  On-hand items at project and folder scope each have a budget, shown
  where they are edited.
- A conversation can exclude an inherited context item ("not here"), which is the
  existing `_modelRemovedFiles` mechanism applied to any context item.
- Nothing moves up a scope on its own. A picked-up reference stays on its
  conversation until someone pins it to the folder or project.
- A spawned child is in its parent's folder, so it resolves the same
  folder and project context items as the parent, by reference.

One project, many research lines on the same code: the code is project context (common
skills are placed at the project layer in the Bench); each line is a folder holding its URLs, papers
and subject files; a line's children inherit both and add nothing to the
other lines.

## Interface

- **Context bar** (`ActiveContextBar`): one line,
  `Project 12 · Folder 4 · Here 6 · Peers 23`, each with its token weight;
  the overlay chip when one exists. Click opens a popover grouped by scope.
  Each row: on hand / within reach toggle, "not here", and for conversation rows
  "pin to folder / project".
- **Paperclip**: "Attach to this message" (unchanged) and **"Add to context"**,
  which replaces "Add reference": locator, scope (this conversation /
  folder / project) and state. A file picked there is the same record as a
  file checked in the tree.
- **Folder menu** in the sidebar: "Context…" opens the same popover at
  folder scope.
- **File tree**: a checked box means "in this conversation". A badge marks
  files that come from the folder or project, and files held as handles.

## Build order

| # | Piece | Fixes |
|---|---|---|
| 1 | `inherited` owner for spawn-copied files; parent's `model`/`auto` files pass as handles; `files` on the `chat_spawn` item; a server-started turn no longer overwrites the noted selection with `[]` | growth down the tree; second-round spawns after a join inheriting nothing |
| 2 | `last_touch_turn`; assembly-time budget and demotion, with the notice | the wall, and recovery from it |
| 3 | Peer files | peer sharing without content |
| 4 | Selection stored on the conversation; window overlay; `turn_files` removed | window-dependent prompts, second-submission growth |
| 5 | Folder and project context items, resolved per turn; "Add to context"; context bar line | scope |
| 6 | References and saved contexts read through the same resolver | one model |

1 and 2 need no interface change.

## Built so far (2026-11-22)

Steps 1 and 2, server side (`app/utils/context_budget.py`,
`tests/test_context_budget.py`). The calls from `app/server.py`, the
project setting, the `files` field on the spawn tool, the handle list in
`context_list_files` and the bulk-sync guard are diffs in the conversation
of that date; four tests stay red until they are applied.

How it differs from the text above:

- **No separate inherited budget at spawn.** A child gets the brief and
  all of the parent's user files as `inherited` content; the assembly-time
  budget demotes what does not fit, on the child's first turn as on any
  other.
- **The parent's large written files** (`_autoTrackedFiles`) reach the
  child as handles, not as "files this conversation wrote".
- **Demotion stops 15% under the ratio** (`HYSTERESIS`), so files are not
  demoted one per turn.
- **A handle is not promoted by a read.** `context_add_file` puts it back;
  so does a write to it.
- **Record owner over window selection.** A system-owned file on the record
  is demotable even when the sending window has it checked, and is then
  recorded in `_modelRemovedFiles` so the selection does not put it back
  next turn. Without this, a second submission from the window whose
  selection the child inherited could not recover. The file tree still
  shows the box checked; unchecking and re-checking it brings the file back
  as the user's.
- **Files only the window selects** (not on the record) are user files and
  are never demoted. A window that carries a large selection into a child
  it did not spawn still adds all of it, until step 4.
- **The size of the rest of the prompt** is estimated from the history and
  question text with the calibrated ratio and baseline
  (`estimate_payload_tokens`); file sizes are the fast estimate.
- **The notice is model-facing only.** The user sees a demotion in
  `context_list_files` output and the server log; the context bar line is
  step 5.
- **Touches are kept for every file on the record**, not only system-owned
  ones, because a child's rank for a user file comes from them.
- **`_autoAddedFiles` budget on write** (`auto_add_aggregate_budget`) is
  unchanged and still applies first.

### Step 3: peer files (2026-11-22)

`app/utils/peer_files.py`, `tests/test_peer_files.py`. No diffs outside the
writable paths: the notice rides on `context_budget.apply_for_turn`, which
`server.py` already calls.

- **Index**: `<project>/lineage/<rootId>.json`, written through the chat
  storage (encrypted when the records are). One entry per path; the latest
  writer wins. Kept to 2,000 entries.
- **Only trees have one.** It is created when a conversation spawns, or on
  the first write by a conversation with a `lineageRootId` (a fork or a
  handoff continuation counts). A conversation with neither records nothing.
- **Recorded on every attributed write** (`record_conversation_write`),
  whichever tier the file lands in for the writer.
- **Shown** to every other member: parent, children and siblings first,
  then the rest of the tree, newest first; 50 lines, then a count. Left out:
  the conversation's own writes, files it has in context or as a handle,
  and files that no longer exist.
- **`context_list_files`** returns them in `handles` with
  `reason: "peer"` and `written_by`.
- Not built: the count in the context bar (step 5); a "changed since you
  read it" mark on a peer line.

### Step 4: the selection belongs to the conversation (2026-11-22)

Server side built and tested (`app/utils/conversation_selection.py`,
`tests/test_conversation_selection.py`). The calls from `app/server.py`,
the two routes and the bulk-sync guard in `app/api/chats.py`, and all of
the frontend are diffs in the conversation of that date; nothing in the
browser has been run.

- **`_selectedFiles`** on the chat record. Absent: never stored. `[]`: the
  user chose nothing.
- **A turn's selection** (`resolve_turn_files`, called first thing in
  `stream_chunks`):
  - the window showing the conversation sends `selection: {conversation_id,
    files, removed}`; both are stored;
  - a window turn without it is built from the stored selection, not from
    that window's checked files; with nothing stored, its files are adopted
    (decided 2026-11-22: existing conversations take the window's files on
    first send);
  - a server-started or background turn is built from the stored selection
    and stores nothing. With none stored it falls back to `turn_files`.
- **Checked means in context.** The tree shows the selection plus the
  record's files (`GET …/chats/{id}/selection` → `shown`). System-owned
  record files and handles are kept out of the stored selection, so they
  stay budgeted. Unchecking a file sends it in `removed`, which takes it off
  the record whoever owned it; checking it again makes it the user's.
- **Switching conversation** in a window loads that conversation's files.
  One with no stored selection keeps the window's files, without the
  previous conversation's system-owned ones, plus its own record's files.
  Nothing is stored until the user changes a box or sends.
- **Window overlay.** "Use different files in this window" snapshots the
  selection as the base. While it is on, the send carries the base as the
  selection and `overlay: {add, remove}`; the removals apply to that turn
  only, the record's files included (`turn_overlay_removed`, in memory).
  "Save to conversation" stores the window's files; "Undo" restores the base. Kept per
  conversation in the tab's session storage.
- **A spawned child** takes the parent's stored selection (falling back to
  `turn_files`) and starts with `_selectedFiles: []`.
- `turn_files` is kept as the fallback for conversations with no stored
  selection and for the context tools; it is no longer what decides a
  turn's files once a selection is stored.
- Not built: "a conversation created in a folder starts from the folder's
  items only" (needs step 5's folder items; it copies the window's files
  like any other until then); a badge for handles and inherited files in
  the tree; unchecking a file the budget set aside while the window is
  open (it stays visibly checked until the conversation is reopened).

### Step 5: scopes in the file tree (2026-12-25)

Replaces the "Interface" section above and the context-bar link of step 4.
Server side built and tested (`app/utils/context_scopes.py`,
`tests/test_context_scopes.py`); the route, the bulk-sync guard and the
frontend are diffs in the conversation of that date and have not been run
in a browser.

- **One button in the Files tab's row: "Files for: Conversation ▾".** Four
  scopes, named by noun (decided 2026-12-25, after "Try files in this
  window only", "Use different files in this window", "This window's own
  files" and an always-visible four-way selector were each rejected):
  **Tab** (this browser tab only, not saved; step 4's overlay),
  **Conversation** (default), **Folder**, **Project**. Each has one line of
  explanation in the open menu.
- **Folder and Project** edit a list: while one is selected the tree shows
  that list and a check adds to it. Lists live in
  `<project>/context_scopes.json`. A conversation gets the project's list
  and those of its folder and every folder above it, resolved in
  `resolve_turn_files` on every turn, whoever sends it. Folder editing
  changes the nearest folder's list.
- **At Conversation**, a checked folder or project file carries a badge
  (`folder`, `project`; `tab` for a Tab-scope addition). Unchecking it
  records it in `_scopeExcludedFiles` on that conversation; checking it
  again clears that. Folder and project files are never stored in
  `_selectedFiles`.
- **A turn sent while a folder or project list is in the tree** carries the
  conversation's own files, not the list.
- **A conversation with no stored selection in a folder that has files**
  starts from the folder's and project's files and does not take the
  tab's. (The rule decided earlier was "created in a folder's context";
  this is the form that can be detected.)
- **Leaving Tab with changes** is by "Save tab files to conversation" or
  "Discard tab changes" in the menu; the other scopes are disabled until
  one is chosen.
- Folder and project files are user files to the budget: never set aside.
  There is no size limit on a list beyond 2,000 paths.
- Not built: URLs and other non-file items at folder or project scope;
  the peer and set-aside counts in the UI; removing a deleted folder's
  list; a file the conversation writes while a folder list is in the tree
  is checked by the backend sync and so joins that list.

## Tests

- A child's record holds no file with owner `user` that the user did not
  add in that child; inherited files carry `inherited`.
- Spawn from a parent with N auto files: the child's first assembled
  prompt includes none of them and lists N handles.
- A prompt assembled over the ratio demotes in the stated order and names
  each demoted file; a `user` file is never demoted. Fails without item 2.
- The same conversation assembles the same file list from a browser turn,
  a second window, and a server-started turn. Fails before item 4.
- A file checked while conversation A is on screen is absent from B's next
  turn. Fails before item 4.
- An overlay changes the prompt of the conversation it was made on, in
  that tab only, and of no other.
- A file written by one sibling appears as a peer-file handle in another
  sibling's next turn and is not included.
- A folder context item added after a conversation was created is in that
  conversation's next turn; removed, it is gone; a "not here" exclusion
  survives both.
- Project on-hand items over their budget are refused at edit time.
- After a server restart a spawn gives children the same files as before
  it.

## Open

- None. The peer-file cap is 50 lines to the model (decided 2026-11-22).

## Decided 2026-11-22

- **What the peer-file list shows.** To the model: a file list, one handle line per
  file (path, size, writer, age), capped at 50, then "and N more";
  `context_list_files` returns the whole list. To the user: a count in
  the context bar; the list is in its popover.
- **Peer files are files only.** Tool results are left to the tributary
  fold (`design/tributary-fold.md`), which runs in
  `build_messages_for_streaming` and so covers server-started turns and
  children. What the fold does not cover, unchanged by this design:
  results inside the turn in progress; a past turn with one tool call, or
  one that ends on a tool call with no closing prose; the last
  `fold_grace_turns` (2) turns; anything while the conversation is under
  `fold_pressure_ratio` (0.92). A single result is cut at 100,000
  characters when it is produced (`tool_result_sanitizer`).
- **Skills and MCP servers are not context items.** They stay in the Bench
  (`design/capabilities-hub.md`), placed per layer as today.
