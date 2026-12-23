# Research Modes: Rigor and the other turn selectors

Status: **accepted 2026-11-22; server side of items 1-3 built, UI not built**
(see "Built so far") · Owner: maintainers

Builds on `design/model-spawned-subthreads.md` (`chat_spawn`),
`design/conversation-post.md` (server-started turns),
`design/bead-branching.md`, `design/evidence-ledger.md` and the model-pin
path (`app/utils/model_override.py`, `frontend/src/utils/modelPins.ts`).

## Problem

Answers come back saying what was inferred and which avenues were not
pursued that would have settled the question. The base prompt already
forbids this (`INVESTIGATIONS RUN TO COMPLETION` in `app/agents/prompts.py`)
and it still happens, so prompt text alone does not hold. The existing
turn-end backstop (`app/utils/research_offer.py`) catches only an ending
*offer* ("want me to…"); a statement of an unpursued avenue passes it, and
it runs only in the non-prefill branch of the turn-end decider.

Most queries do not need the full treatment, so the amount of rigor is a
selector, not a constant.

## Selectors

Four selectors, each with a default equal to today's behaviour. They are
set in the model dialog, under the model, with the dialog's existing scope
control (server / project / folder / conversation). A **preset** sets all
four plus the model; the individual selectors stay visible and editable
below it, and editing one shows the preset as "custom".

| Selector | Values (default in bold) | Controls |
|---|---|---|
| Rigor | quick · **standard** · deep (+ exhaustive, one question at a time) | how far an investigation goes before it may answer |
| Evidence | **off** · cited · strict | what a reported fact or number must be backed by |
| Action posture | educational · investigate · propose · **act** | what the turn may change |
| Output form | brief · **conversational** · report | shape of the answer |

### Evidence

- **off**: today.
- **cited**: every load-bearing claim names its source (file and line,
  command, query, URL).
- **strict**: every reported number is an evidence-ledger claim; literal
  numbers are refused (`validate_output(require_claims=true)`).

### Action posture

- **educational**: changes nothing. Explains how and why, shows the
  commands or diffs as worked examples for the user to carry out, and
  names the concept behind each step.
- **investigate**: changes nothing. Finds out and reports.
- **propose**: diffs for every change, including to writable paths.
- **act**: today. Direct writes inside the write policy, diffs outside it.

### Output form

- **brief**: the answer first, in a few sentences; a diagram only when it
  is the answer.
- **conversational**: today. Prose with inline diagrams, length scaled to
  the question.
- **report**: a document through document authoring, with citations; the
  chat reply is a summary and the document.

### Presets

Shipped presets are data (`app/config/research_presets.py`), so adding one
is a table entry. A user can save the current selection as a preset.

| Preset | Rigor | Evidence | Posture | Output |
|---|---|---|---|---|
| Default | standard | off | act | conversational |
| Quick take | quick | off | investigate | brief |
| Explain it to me | standard | cited | educational | conversational |
| Deep dive | deep | cited | investigate | conversational |
| RCA | deep | strict | investigate | report |

No preset selects Exhaustive (see below).

### Exhaustive is one question at a time

Exhaustive is never a saved setting and has no scope. It is armed for the
next question and the rigor returns to the saved level when that turn ends.
Two ways in:

- **Dialog:** one line, "Exhaustive, next question only", with a switch,
  committed by Apply like every other field. Off, the line carries no
  description. On, the line expands to state what the run does (child
  conversations several levels deep, every noted thread followed, skeptic
  rounds until nothing new, no time or compute limit) and Apply reads
  "Apply and arm Exhaustive".
- **Escalation:** a finished Deep answer ends with a harness-written
  summary line (children, skeptic rounds, blocked items) and an "Escalate
  to Exhaustive" action. It opens a confirmation carrying the same
  description as the dialog switch. The Exhaustive run starts from the
  Deep run's findings.

While armed, Send reads "Send exhaustive". It is disarmed by sending the
question, by picking another depth in the footer, or by the dialog switch.

## Where the controls are

| Place | Holds | Writes |
|---|---|---|
| Composer | The mode button beside Send, and one chip for a non-default mode (see "Composer mode control"). Deep: coloured border. Exhaustive armed: a strip above the input that states what the run does. Nothing at the defaults. | the button: next question, or kept on the conversation; the chip's ×: the mode off on every layer that sets it; the strip's × disarms Exhaustive |
| Settings dialog (the gear) | model, preset, the four selectors, the Verification row (Deep, or Exhaustive armed), scope, the Exhaustive switch | all of them, at the chosen scope |

The left-panel footer has a line under the model row with two labelled
pulldowns (`FooterModePulldowns.tsx`, decided 2026-11-23):

- **Effort:** the model's effort level, for models that have one. Each
  menu item carries a short hint; the full text of Anthropic's effort-level
  table is the item's tooltip. Server-wide, like the dialog's setting.
- **Depth:** Quick, Standard, Deep, Exhaustive, all for the next question
  ("×1" beside the depth). Nothing is saved; keeping a depth is done with
  the mode button beside Send (changed 2026-12-06: the first three were
  saved on the conversation). Exhaustive opens a confirmation that states
  what the run does, then is armed.

Each menu opens with a one-line heading naming the setting and its scope.
The first version was one bare word after the model name, which read as
the model's effort setting.

The dialog has one "Apply to" control covering the model and the research
selectors together. Saving a rigor for one conversation through the dialog
therefore also saves the model there. A separate research scope is not
built.

Mocks: conversation of 2026-11-22.

## Composer mode control (decided 2026-12-04, built 2026-12-06)

Built except the answer badge and the items under "Needed with it".
`ResearchModeButton.tsx`, `ResearchComposerReminder.tsx`,
`useResearchMode` (`choose`, `turnOff`, `setRigor`), and in
`utils/researchMode.ts` the one-question overlay (`armOverlay`,
`takeOverlay`) and `planChoice`. Replaces the footer pick saved on the
conversation and the per-selector composer tags. Reported problems: a Quick picked for one
question stayed on for the conversation, and was copied into forks and
children; a tag did not say where its value came from, how long it would
last, or what its × would change; the deeper modes were offered only before
asking, never from an answer. Mocks: conversation of 2026-12-04.

- **One mode button beside Send.** At the defaults it reads "Standard ▾"
  and nothing else is shown. The menu lists named modes first: Standard,
  Quick take, Explain it to me, Deep dive, Root cause (the PRESETS), and
  Exhaustive… (confirmed, one question only).
- **Customize ▸** opens the individual selectors inline in the same menu,
  three values each: Depth (Quick / Standard / Deep), Evidence (Off / Cite /
  Strict), Action (Look only / Propose / Act), Answer (Brief / Normal /
  Report). The button and chip name a preset, the one value that differs
  ("Look only"), or "Custom".
  "Educational" becomes the Explain-it-to-me mode, not an Action value.
- **Lifetime: the next question**, unless "Keep for this conversation" is
  checked; the box opens checked when the conversation keeps a mode. A
  choice is held in memory per conversation and spent by the next send, so
  it is never saved. When Action is not Act and the box is unchecked, a
  second box, "Keep Look only for this conversation", keeps that one
  selector. It opens unchecked for a fresh pick (changed 2026-12-07: checked,
  a one-question Quick take left Look only on the conversation). Folder and project defaults are set only in the settings dialog.
  Reopened, each box shows what is kept now: Keep is unchecked while any
  part of the mode is for the next question only, and the Action box is
  unchecked while Action is. The Action box is not shown for an Action that
  comes from a folder or project default. The menu repeats the chip's text,
  which the open menu can cover.
- **One chip at most**: the mode name and how long it lasts ("this
  question", "📌 this conversation", "folder default", "project default"),
  the longest-lived of its parts, so it never claims to lapse while part of
  it is kept. Its tooltip lists each selector and where it came from. ×
  turns the mode off without a prompt: the next question's choice is
  dropped and each non-default selector is taken off the conversation, its
  folder and the project, wherever it is set. Send names a non-default depth
  ("Send deep").
- **A change of mode is stated to the model** (built 2026-12-14). The turn
  after the mode changes gets a notice at the end of the user message
  (`transition_notice`): each changed selector with its old value's rule,
  "That has ENDED", and the new value's rule, followed by a line saying that
  earlier answers' refusals or deferrals under the old settings are not the
  rule now. It is shown only on the transition turn and compares against the
  last answer's `turnMode` stamp (browser `previousTurnMode`; record for a
  server-started turn). A child of an investigation gets no rigor line,
  because its own block governs rigor. Reason: at the defaults the prompt is
  silent, so a lifted Investigate posture left only the refusals in the
  history, and the model went on obeying them.
- **Action is a request about the project, not a write lock.** Look only
  leaves the project and the outside world as they were (no project edits,
  diffs, commits, posts or tickets) and allows working material: scratch
  files under .ziya/ or /tmp, datasets, queries, jobs, the ledger. It stays
  prompt text (`_POSTURE`); the tools do not enforce it.
- **Answers carry their mode** (display built 2026-12-07, `TurnModeMark.tsx`;
  the escalation actions are not built). Each answer saves the selectors its
  turn ran at as `turnMode` (defaults included; `oneShot` when part of it was
  for that question only; `childOf` on an avenue of an investigation).
  - **Pill** beside "AI" on the answer where the mode differs from the
    stamped answer before it ("Exhaustive · that question only", then
    "Quick"); settings on hover; also on the answer while it streams. An
    unchanged mode shows none, so a conversation that starts in Deep and
    stays there has one pill.
  - **Note above the composer**, only while the last answer (or the one
    streaming) ran at another mode than the next question will: "Last
    answer ran at Exhaustive (that question only). Next question: Quick."
    A one-question choice is spent at send, so the chip cannot say this.
  - Nothing in the transcript is restyled when the composer's mode
    changes. Rejected 2026-12-07: a coloured edge down Deep and Exhaustive
    answers (took gutter space in a steady Deep conversation), and the
    same edge shown only on answers that differ from the composer (the
    transcript shifted every time the composer changed).

  Answers saved before this carry no stamp and show nothing. Not built: the
  escalation beside the badge: Go deeper (arms Deep for one
  question), Escalate to Exhaustive on a Deep answer, Investigate at Deep
  when a turn ends with avenues it did not pursue, and a one-question step
  out of Look only ("Apply the fix").
- **Forks and children copy what is kept**, as now; a one-question choice
  is never saved, so it is never copied.

Needed with it:

- **The mode each turn ran at is stored on its answer** (built 2026-12-07).
  A turn this browser reattaches to after a reload is not stamped: the
  browser does not know what it was sent at.
- **`researchPreference` reaches other browsers.** It is not on
  `ChatSummary` and the sync merge for a newer server copy keeps the local
  value, so a browser holding an old copy writes it back on its next save.
- **A Deep child shows "Deep avenue"**, which needs `researchContext` on the
  summary. Today it shows the Deep it copied, while its server-started turns
  run at standard rigor as one avenue.
- **The footer Depth pulldown stays** as a shortcut for the next question.

## Rigor levels

Rigor acts at four points. The first two are prompt text; the last two are
harness code, and are what makes the level hold.

1. **Constitution block**: the first text of the system prompt.
2. **Post-instruction**: a per-turn reminder (`PostInstructionManager`).
3. **Turn-end gate**: see below.
4. **Verification pass**: skeptic children before the answer is final.

| | Quick | Standard | Deep | Exhaustive |
|---|---|---|---|---|
| Constitution block | quick block | none (today's prompt) | full | full + spawn mandate |
| Per-turn reminder | none | none | yes | yes |
| Gate closes | nothing | nothing (see below) | every closable item, 4 rounds | every closable item, until empty |
| Parked beads | ignored | ignored | all, once each | all, once each |
| Children | none | none | 1 level, ≤ 6 per round, 2 rounds | to the depth cap, inherit Exhaustive |
| Verification | none | none | 1 skeptic round | repeat until a round finds nothing new |
| Skeptic model | n/a | n/a | lighter model, else the parent's | peer from another family, else the parent's |
| Reasoning effort default | low | model default | high | max |
| Appended to the answer | "not deep-vetted" line | nothing | verification summary | verification + coverage summary |

The numbers for Deep are settings. The Quick line is appended by the
harness, not written by the model.

**Standard is today's behaviour, unchanged** (decided 2026-11-22): no
prompt text, no gate, no reasoning default. The base prompt's
`INVESTIGATIONS RUN TO COMPLETION` block and the research-offer backstop
stay as they are at every level. The "material items, 1 round" gate first
proposed for Standard exists as a policy shape (`GatePolicy('material', 1,
False)`) and is not enabled; turning it on, or changing the base prompt per
level, needs its own approval.

### Turn-end gate

Runs when a turn would end cleanly, in both the prefill and non-prefill
branches.

1. A judge model reads the draft answer and returns a list of **open
   items**: each claim marked as inferred, assumed, likely or unverified,
   and each avenue named but not pursued.
2. Each item is classed **closable** (the tools held can settle it) or
   **blocked** (needs access, a fact recorded nowhere readable, a user
   choice, or an action that changes something), with the reason.
3. Deep and Exhaustive keep all closable items. (A level using the
   `material` policy keeps only items the judge rates as likely to change
   the conclusion; no level does today.)
4. If any kept item remains, the turn continues with the list injected.
   Parked beads count as open items at the levels that follow them.
5. The answer may end with blocked items only. They are listed with their
   reasons.

On a judge error the judge is retried once; the turn then ends with a
visible notice that the completeness check did not run.

Bounds: Deep's round cap; at any level two consecutive returns with no
tool call in between end the turn (the draft was re-asserted, not
re-worked); the executor's iteration limit. Each ends with a visible list
of what is still open. A parked bead holds a turn open once, the first time
it is listed.

### Children under Deep

A Deep parent's child runs **Standard with a Deep context**:

- Inside the avenue it was assigned it uses the Deep gate: nothing closable
  is left inferred. A child report that carries inference would pass it to
  the parent unmarked.
- Outside that avenue it does not pursue; it lists what it saw as
  **recommended further avenues**, each with an expected-value note.
- It cannot spawn. The parent reads the recommendations and decides whether
  to spend its second round on them.

So recursion under Deep is recommended by children and decided by the
parent, never mandated.

### Child limits (built 2026-12-07)

Three limits on child conversations, set with steppers under Customize
beside Send when Depth is Deep, and in the confirmation that arms
Exhaustive. Each row reads "up to N". They are carried and kept with the
selectors (`levels`, `perRound`, `rounds` in the request and in
`researchPreference`); a limit at its default is not stored.

| Limit | Deep | Exhaustive | Enforced |
|---|---|---|---|
| Levels of children | up to 1 (1 to 3) | up to 5 (1 to 5) | yes: `chat_spawn` refuses a level past it |
| Children per round | up to 6 (1 to 16) | no limit (1 to 16) | no: prompt text |
| Rounds | up to 2 (1 to 8) | no limit (1 to 8) | no: prompt text |

- The count of levels is written on each child (`researchContext.levelsLeft`)
  and goes down by one per level. A child at 0 cannot spawn. A child started
  without `report` inside an investigation carries the count and nothing
  else, so the guard holds through it.
- At Deep with more than one level, a child is told it may hand parts of
  its avenue to reporting children of its own; it still pursues nothing
  outside its avenue.
- Exhaustive's limits are for its one question and are never kept. Arming
  writes all three out, so a limit kept for Deep is not used for the run.
- The settings dialog does not show them.

### Children under Exhaustive

Children inherit Exhaustive and may spawn, to the depth cap. Each parent in
the tree decides, from its children's reports, whether a further level has
real value, and records the decision and reason for each avenue it does not
descend into. Depth and running-turn caps (`MAX_DEPTH`, `MAX_RUNNING` in
`app/utils/chat_spawn.py`) become settings that Exhaustive raises.

```mermaid
flowchart LR
  A[Investigate] --> B[Gate: open items]
  B -->|closable, small| A
  B -->|closable, separable| C[Spawn children]
  C --> D[Reports return]
  D --> E{More value deeper?}
  E -->|yes| C
  E -->|no| F[Follow all beads]
  F --> G[Skeptic children]
  G -->|gaps or refuted claims| A
  G -->|nothing new| H[Answer]
```

### Skeptics

Two roles, both started handoff-style with the claims and evidence only, so
they do not inherit the parent's reasoning:

- **Claim verifier**: re-derives each load-bearing claim from the evidence.
- **Completeness auditor**: looks for avenues nobody named.

#### Skeptic model

Tier ladder: `xsmall < small < medium < large < frontier`
(`models_config.py`). The dialog's Verification row offers at most three
rules and a manual pick. A rule that cannot be resolved is not listed;
nothing is greyed and there is no "Auto" label. Each listed rule shows the
model it resolves to now, and is saved as a rule, so it follows a later
change of the parent model.

| Choice | Resolves to | Listed when |
|---|---|---|
| Lighter model | the next tier down in the parent's family, not below `small` | Rigor is Deep and such a model exists |
| Same model | the parent's model | always |
| Peer from another family | a model of another family at the parent's tier; when no other family has that tier, at the nearest tier (the higher one on a tie) | one exists that passes the model-pin checks (credentials, endpoint policy, personal allowlist) |
| Choose a model… | the model picked | always |

- Default: Deep preselects Lighter, Exhaustive preselects Peer; each falls
  back to Same model when its rule is not listed.
- The Peer row's label does not change when it resolved to a nearest tier;
  the resolved model is shown with its tier.
- A parent model with no `tier` tag gets Same model and Choose a model…
  only.
- **Choose a model…** adds a Backend row and a Model row under it. They are
  the dialog's existing Endpoint and Model selects (`/api/endpoints`): the
  Backend row is absent when the install permits one backend, starts on the
  parent's backend, and lists a backend without credentials greyed with the
  reason. The server default is not changed; the skeptic's backend is
  routed per request, as a cross-backend model pin is.
- Every model in `MODEL_CONFIGS` carries a `tier` tag. Today 4 of 64
  Bedrock models do, all Claude, so a Bedrock-only install would never be
  offered a Peer.

#### Other verification parameters (proposed, not confirmed)

Shown under the same Verification row, which is absent at Quick and
Standard and collapsed by default.

| Parameter | Deep default | Exhaustive |
|---|---|---|
| Skeptic reasoning | high | max |
| Skeptic rounds | 1 | fixed: until a round finds nothing new |
| Gate judge model | same as the skeptic | same as the skeptic |
| Children per round | 6 | fixed: system caps only |

The gate judge uses the same picker with one more rule, "Same as skeptic".
Standard's gate uses the service-tier judge and has no control.

### What Exhaustive guarantees

Every named avenue is closed, or marked blocked with a reason; an
independent auditor searched for unnamed ones. It does not prove that no
further avenue exists.

## Plumbing

- Request: `researchMode: {rigor, evidence, posture, output, skepticModel?}`
  beside `modelSelection`.
- Records: `researchPreference` on conversation, folder and project, beside
  `modelPreference`; resolved conversation → folder → project → server, per
  selector.
- Server-started turns read the record, as they do for the model pin. A
  tab-only selection is not seen by a spawned child (same gap as the
  tab-only model pin); `chat_spawn` therefore writes the child's level onto
  the child record.
- Exhaustive is not stored in `researchPreference`. Arming it is a
  one-turn flag on the conversation, cleared when that turn ends, however
  it ends.

## Built so far (2026-11-22)

Server side of items 1 to 3. Nothing in the UI sets a mode yet, so no
turn runs at a non-default level until item 1's frontend half lands.

- `app/utils/research_mode.py`: selectors, defaults, presets, per-selector
  resolution, the prompt text, record lookup for server-started turns.
- `app/utils/research_gate.py`: judge, open-item parsing, the decision,
  the injected note.
- `precision_prompt_system.build_messages(research_mode=)`: prefix first
  in the system message, reminder on the current user message.
- `server_turn.body_from_record` carries the mode resolved from the
  records; a handoff-style spawned child copies `researchPreference`.
- Wiring in `app/server.py`, `app/streaming_tool_executor.py`, the record
  models and `SERVICE_MODEL_TIERS` (`research_gate`: `medium`).

Added to the Deep and Exhaustive text on 2026-11-22:

- **Ownership is not a boundary** (clause 5, the reminder and the gate
  judge): an avenue is never left because it belongs to another team, a
  vendor or an upstream project, or is outside the user's role. The judge
  classes such an item as closable unless the draft shows an attempt to
  reach it failed. What may be changed is not widened.
- **How to do the work**: a block naming child conversations, Task Cards,
  background jobs and batched calls, and when each fits. Children are the
  general-purpose researchers (they keep the parent's context) and report
  through the join below; Task Cards
  are for fixed structure (repetition, stages, structured parallelism) in
  isolated contexts. The gate judge does not list "waiting for a child's
  report" as an open item.

### Join (built 2026-11-22)

`chat_spawn(report=true)` (`app/utils/spawn_join.py`). Decided: children
post in `context` mode, not `submit`; the parent is resumed by the server
when every child is settled. What decides that, and what happens to a child
that dies or goes quiet, is the supervisor (`design/spawn-supervisor.md`,
built 2026-11-27).

- Each child's instruction gets a fixed footer: post findings to
  `chat_post(chat_id="parent", mode="context")` at the end; keep a status
  file for long work. `"parent"` resolves to the child's `spawnedBy`.
- The server counts posts from a child to its waiting parent. A child is
  `running`, `waiting` (its turn ended and it has a pending join of its
  own), `reported`, `silent` (its turn ended without a post; the supervisor
  restarts or reminds it) or `failed` (the supervisor gave up, with a
  reason).
- When every child is `reported` or `failed`, a notice is appended to the
  parent's record (N of M reported, each failure's reason) and a turn is
  started there. The reports are already in the record as peer posts.
- There is no heartbeat turn in a waiting parent (removed 2026-11-27): the
  supervisor acts on the stuck child itself.
- A parent whose turn is running is not interrupted; the wake waits for
  that turn to end.
- Several levels: a child that spawned reporting children is `waiting`, is
  resumed by its own join, then reports. No `submit` post is involved, so
  the `chat_post` depth guard does not apply.
- The resumed turn runs at the research mode of the turn that spawned
  (kept in memory per conversation), so a tab-only Deep or an armed
  Exhaustive carries over.
- `report` defaults to false: without it `chat_spawn` behaves as before.

Not covered:

- **A parent held for diff apply** counts as running, so its wake waits
  until the hold ends.
- **The notice row** is shown with the peer-post component, labelled
  "From “Child conversations” (context)", linking to the conversation
  itself. No component of its own.
- **Children do not inherit the spawning turn's mode** unless it is saved
  on the parent record (a fork copies it).

The `chat_spawn` tool description said "Nothing comes back to you" and sent
such work to a Task Card; corrected 2026-11-22. That description is read at
every rigor, so it is the one research-mode change that reaches Standard.

### Children of a deep or exhaustive turn (built 2026-11-22)

`chat_spawn(report=true)` from a turn at deep or exhaustive rigor writes
`researchContext: {parentRigor}` on each child. A server-started turn reads
it (`research_mode.mode_for_record`):

| Parent turn | Child's mode | Prompt | Gate | May spawn |
|---|---|---|---|---|
| deep | standard, `child_of=deep` | "one avenue of a deep investigation" block in place of a rigor block | deep rules inside its avenue, 4 rounds, no bead items; recommended further avenues are not open items | no (refused) |
| exhaustive | exhaustive, `child_of=exhaustive` | the exhaustive block plus a report-shape note | exhaustive | yes |

- Exhaustive's prompt now sends every avenue not closed in the turn to a
  reporting child, and has the parent decide per avenue whether to descend.
- Depth and running-turn caps for a reporting spawn from an exhaustive
  turn: 5 levels and 64 turns (ordinary: 3 and 32).
- Children per round and rounds are prompt text; nothing counts them. Levels
  are enforced (see "Child limits").
- No context is written without `report=true`, or below deep.
- A turn the user types into such a child is browser-started and runs at
  the child's saved preference, not the child mode.

Neither is in the Standard or Quick prompt.

### Controls (diffs written 2026-11-22; see the conversation of that date)

- `frontend/src/utils/researchMode.ts`: vocabulary, resolution, what is
  written to a layer, the armed-Exhaustive store.
- `frontend/src/hooks/useResearchMode.ts`: resolves from the records;
  `setRigor` (conversation), `saveAt(scope)`, `arm`.
- `FooterModePulldowns` in the left-panel footer; `ResearchComposerReminder`
  in the composer; `ResearchSettingsSection` in the settings dialog.
- `useSendPayload` sends the resolved mode; `chatApi` puts it on the
  request as `researchMode`.

In the dialog the section is headed "Depth & style", is the last thing in
the form (below the model details), and is folded by default; the folded
header shows the preset or the non-default values. It opens by itself only
when Exhaustive is armed (changed 2026-11-23 from an open "Research"
section above the model fields).

How it differs from "Where the controls are":

- **The selectors are always saved on the record.** There is no tab-only
  layer for them (the model pin has one). A spawned child and a
  server-started turn therefore always see them.
- **Scope "Server default" saves the selectors on the conversation**
  (changed 2026-12-07 from the project, where a depth followed every new
  conversation). The dialog says where they will be saved.
- **Exhaustive is disarmed when the question is sent**, not when its turn
  ends. A retry of that turn after an error runs at the saved level.
- **Not in the dialog:** the Verification row (skeptics are not built),
  saving a custom preset, and the "Escalate to Exhaustive" action on a
  Deep answer.
- **A selector saved at an outer scope does not change a conversation**
  that sets the same selector itself.

Differences from the text above, until the later items are built:

- **No skeptic pass** at Deep or Exhaustive (item 7); Deep's clause 6 asks
  the model to re-derive its own claims.
- **Gate judge** is the `research_gate` service category at the `medium`
  tier, not the skeptic-model rule.
- **Reminder** is appended to the current user message with the other
  per-turn text, not registered with `PostInstructionManager` (which is
  keyed by model, family and endpoint).
- **Presets** are in `app/utils/research_mode.py`.
- **Posture and strict evidence are prompt text only.** Nothing refuses a
  write under Investigate or a literal number under Strict.
- **Reasoning effort** is not changed by rigor.
- **No server-default layer:** conversation, folder, project, then the
  built-in defaults.
- **Appended summary:** a line is shown only when the gate acted (items
  found, or the check could not run), not on every Deep answer.

## To build

| # | Piece | Needs |
|---|---|---|
| 1 | Selector plumbing, composer, dialog, presets (built) | nothing |
| 2 | Constitution blocks and reminders per level (built) | 1 |
| 3 | Turn-end gate (built) | 1 |
| 4 | Evidence, posture and output prompt blocks; strict check | 1 |
| 5 | Spawn with join: `report=true` on `chat_spawn` (built; see "Join") | nothing |
| 6 | Rigor inheritance and the Deep-context child (built) | 1, 5 |
| 7 | Skeptic pass and model selection | 5 |
| 8 | Exhaustive loop and raised limits (built, without the skeptic step) | 3, 6, 7 |
| 9 | `tier` tag on every model in `MODEL_CONFIGS`; a test that none is missing | nothing |

Item 3 addresses the reported failure on its own and is built first after
the plumbing.

Item 5 is built as the join above. The spawning turn still does not wait;
the parent is resumed in a new turn.

## Tests

- Each selector value reaches the prompt: request → resolved value →
  assembled system prompt, asserted on the assembled text.
- Precedence: conversation over folder over project over server, per
  selector; a preset edit reads back as "custom".
- Gate: a draft with a closable inferred claim continues the turn at
  Deep and Exhaustive; the same draft ends at Quick and Standard. A
  draft whose only open items are blocked ends at every level. Fails
  without the gate.
- Gate runs in the prefill branch as well as the non-prefill one.
- Quick answers carry the appended line; other levels do not.
- A Deep child's record carries Standard with the Deep-context flag and
  `chat_spawn` from it is refused; an Exhaustive child's record carries
  Exhaustive.
- Skeptic model rules, each asserted on the resolved model: Lighter under
  Deep; Peer under Exhaustive; Peer at the nearest tier for a frontier
  parent; fallback to Same model when the preselected rule is not listed;
  a picked model wins; an untagged parent gets Same model.
- The Peer rule is not offered when the only candidates lack credentials,
  are on a backend policy forbids, or are outside the personal allowlist,
  and is offered once one of them passes.
- A skeptic child whose model is on another backend runs on that backend
  (server-started turn, not only a browser-started one).
- Every model in `MODEL_CONFIGS` has a `tier` on the ladder.
- A spawned child with a tab-only parent selection still gets its level.
- Exhaustive: armed, one turn runs at Exhaustive and the next runs at the
  saved level, including when the armed turn is stopped or errors. No
  record carries `exhaustive` in `researchPreference`. No preset selects it.
- The footer shows Effort and Depth on their own line; Exhaustive is armed
  only after its confirmation; a depth pick changes the conversation record
  and no folder or project record.

## Open

- The verification parameters other than the skeptic model (reasoning,
  rounds, gate judge = skeptic, children per round) are proposed and not
  confirmed.
- Whether a server-started child honours a model on another backend has
  not been traced; the model-pin path does for browser-started turns.
- Parent context under Exhaustive: report size limit and what the parent
  keeps once a child's findings are merged.
- Cost display: Exhaustive has no compute limit by design; whether the run
  shows a running count of children and tokens.
