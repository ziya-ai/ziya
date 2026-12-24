# Spawn-tree supervisor

Status: built 2026-11-27 (`app/utils/spawn_supervisor.py`,
`tests/test_spawn_supervisor.py`). Extends the join in
`design/research-modes.md` ("Join") and relies on the automatic handoff in
`design/conversation-handoff.md`.

## Problem

`chat_spawn(report=true)` builds a tree of conversations that is meant to
finish with nobody watching. The join (`app/utils/spawn_join.py`) resumed a
parent when its children's turns had ended. It did not look at how they
ended, did nothing to a child that was stuck, lost a join whose wake
failed, and was in memory only, so a server restart stranded every waiting
node.

## What a supervised tree is

A tree is supervised from the first `chat_spawn(report=true)` under a root
until its root is closed. The root is the top conversation: the parent of
the first join, found for any later join by following who waits on whom.

A tree lives in the server process that spawned it. Its turns, its joins
(`spawn_join._joins`) and the supervisor's root table are in that
process's memory, and every change is written to:

- `~/.ziya/supervisor/<root>.json`: the joins (children, who reported,
  restarts and reminders so far, failures and reasons), the root's state,
  and the owning process's pid. Encrypted like the turn records.
- `~/.ziya/supervisor/<root>.jsonl`: one line per action (ids and counts
  only). Kept 30 days after the tree closes.

The state file is removed when the tree closes.

## What fires a pass

One function, `run_pass()`, looks at every tree this process owns, deepest
waiting parent first. Four things call it. Nothing else does.

| Trigger | Fires when | Delay |
|---|---|---|
| **Turn end** | Any turn of a node in a supervised tree ends, however it ends (`chat_turn_relay._finish` → `note_turn_end`). | immediate |
| **Sweep** | Every 60 s in each server process: first it claims trees whose owner is gone, then runs a pass if it owns any. | up to 60 s |
| **Startup** | Server start (`start()`): claim, begin the sweep, run a pass. | once |
| **Adopt** | `adopt(conversation_id)`, or the `chat_supervise` tool: an existing tree with no state is put under supervision. | immediate |

Turn end is the normal path: a healthy tree is driven entirely by it and
the sweep finds nothing to do. The sweep exists for what produces no event:
a turn that is hung, a restart or wake that is waiting out a delay, and a
tree whose server died.

With no tree open, the sweep costs one directory listing a minute. A
conversation with no `report=true` children is never touched. Passes do
not overlap in a process; a request made during one makes it run once more.

### Several servers on one home

A tree is acted on only by the process that owns it. Another server claims
it when the owner's pid is no longer alive (a file lock makes the claim
atomic), restores the joins from the state file and carries on. A node's
turn that is running in another live server (a person typing into it
there) is seen through that turn's disk record and left alone.

## What a pass does

A node's outcome is read from its chat record: the last assistant
message's `turnStatus` and `turnError`, or "unanswered" when the last
human message has no answer after it.

| Node is | Action | Budget |
|---|---|---|
| Running, frames arriving, or held (tool call, consent, diff apply) | none | - |
| Waiting on its own children | none | - |
| Running a server-started turn in this process, no frame for 10 min, not held | cancel; it is then "died" | - |
| Ended in error, interrupted, cut off by a restart, or never started | restart: a notice saying how the last turn ended, then a turn | 3, after 1, 5, 15 min |
| Running a server-started turn when the server was stopped | resume at once after the restart: a notice saying the server was stopped, then a turn; no restart counted ("A server stop" below) | once |
| Ended because the model service was unreachable (credential, network, throttling) | probe: a notice, then a turn; no restart counted ("Outages" below) | unbounded, after 5, 10, 20, 40, 60 min |
| Ended complete, no report posted to its parent | remind: a notice saying how to report, then a turn | 3, at once, then 5, 15 min |
| Ended complete with a managed job or Task Card run of its own still going | none, and no budget spent; the work is noted on the node | - |
| Ended complete, and the work it was left alone for has ended | resume: a notice with each job's exit code or run's final status, then a turn | 10 per node |
| Stopped by a person | failed: "stopped by the user" | - |
| Out of context with no automatic continuation | failed | - |
| Over its budget | failed, with what happened | - |
| Parent, every child reported or failed, not running | resume: the join notice, then a turn | 5 attempts, 1, 5, 15, 15 min apart |
| Reported, turn still running | none; its parent does not wait ("After a report") | - |
| Reported, turn then cut off | restart, asking only for an addendum | 3, after 1, 5, 15 min; then dropped, not failed |
| Parent that could not be resumed in 5 attempts | failed in its own parent's join; a root is closed | - |
| Root, no open join, resumed turn died | restart, as a child | 3 |
| Root, no open join, resumed turn complete | completion check, then close | once |

### Background work

A node that calls `job_start` or launches a Task Card run and ends its turn
has not forgotten to report. Before a completed node is reminded (or a
root is checked and closed), the supervisor looks up the work that
conversation started: managed jobs in its project whose record names it
(`app/jobs/manager.py`), and the runs bound to it
(`chats/<id>.bindings.json`). A job counts while it is `running`; a run
while it is `queued` or `running`. A run that is `paused` or
`awaiting_input` waits on a person and does not count, so its node is
reminded and can report what is blocked.

There is no event when a job exits; the 60 s sweep sees it. A job is
bounded by its own `max_runtime_s` (6 h by default, 24 h at most), which
bounds how long a node is left alone. A wait inside a turn (`job_wait`,
`shadow_wait`, a long shell command) is a tool call, which holds the turn,
so it is never called hung; the report footer tells children to prefer it.

A restart and a reminder share one budget of three per node. A failed
child's reason is in its parent's join notice, which tells the parent to do
that part itself, start a replacement, or record the avenue as blocked.

A turn cancelled as hung is recorded `interrupted` (not `stopped`, which
means a person and is never restarted). A node that was handed off
automatically is not acted on: the handoff moved its place in the joins to
the continuation, and a root that is handed off takes its tree with it.

The per-parent heartbeat turns of the first join are gone.

## After a report

A child's report ends its parent's wait (`owes_nothing` in
`spawn_join.py`): the parent is resumed when every child has reported or
been given up on, whether or not a reported child's turn has ended. User
report, 2026-12-01: five children posted their reports and went on working
in the same turn (the completeness check sent them back for an open item).
Those turns then died, two of an unreachable endpoint and three cancelled
as hung. The parent was held for eighteen minutes after the last report,
then told "all 6 have finished", each "finished; reported". How a reported
child's turn ended was never read, so nothing was restarted and the outage
went unrecorded, while the sidebar, which reads how the last turn ended,
showed the five in red.

- A reported child whose turn has ended is looked at once (`_Child.after`).
  Complete: nothing more. Cut off (error, interrupted, an outage): it is
  restarted on the ordinary schedules with a notice asking only for an
  addendum, its budget starting again from the report. Out of budget,
  stopped by a person or out of context, it is dropped (logged
  `after_report_ended`), not failed: its report stands.
- When the parent is resumed, children that reported and are still running
  or being restarted move to the tree (`_Root.aftercare`, saved with it)
  and are followed there. The join notice names them ("still working …
  anything it adds will be posted here later") and says not to wait.
- A later post from such a child is an ordinary context post on the
  parent's record. It starts no immediate turn. After all children in that
  parent's follow-up batch have settled, the parent is resumed once more
  if at least one addendum arrived after the early wake. Multiple posts
  are combined into that one follow-up; no addendum means no extra turn.
  A running parent is left alone until it ends, and a user-stopped parent
  is not restarted. The batch, its post count and wake retry state survive
  a restart; a parent handoff moves the batch to the continuation.
- The tree stays open while any child is followed; a root whose run is
  complete closes when the last one ends and any addendum wake is handled.
- A hung turn of a followed child is cancelled as any node's is, and an
  outage death is recorded on the tree and released with the rest.
- Not taken up: a report found by `adopt`, and a reported child in a state
  file written before 2026-12-02.

## Root completion check

When the root has no open join and its resumed turn ended complete, one
judge call (the `research_gate` service tier) compares the root's last
answer with the last message the user typed there and the list of failed
branches. If something asked for is neither delivered nor accounted for,
the root is resumed once with that list. A judge that cannot be asked finds
nothing missing. The tree is then closed; if anything was restarted,
reminded or failed, a summary note is appended to the root.

## Adopt

`adopt()` climbs `spawnedBy` to the top, collects every conversation
spawned beneath it, and builds a join per parent. Every child is treated as
owing a report; one whose parent's record already holds a post from it
counts as reported. A conversation that was handed off, automatically or
by a person, is represented by its continuation (`_live_sync`: automatic
handoffs, replacements and `handedOffTo`, in any order); for a
person-committed handoff the continuation is given the source's parentage
and the source id is aliased, so a child's report to its recorded parent
counts for the tree. A tree that is already supervised is not refused:
children it does not hold are added to it (`merged: true`), and nothing it
holds is changed; `retry` is the action for a given-up node.

Before 2026-12-01 `adopt` followed automatic handoffs only, so on a tree
whose root a person had handed off it answered "no spawned children" from
the live root and, from the predecessor, built a second tree rooted at a
conversation that could no longer run, whose handoff the first pass then
failed to follow ("replacement_id must name a different conversation",
because the alias to the live root already existed).

## Retry and retire

`chat_supervise(action="retry", chat_id=<any node>, node_ids=[...])`
re-arms the failed nodes of a tree (all, or the named ones) in place:
`failed`, `reason`, `pokes` and `probes` are cleared, the node's
transcript is kept, and the next pass restarts it on the ordinary
schedule. A node whose parent's join has already closed (the parent was
resumed without it) gets a new join under that parent, so the parent is
woken once more when the node reports; the parent is recorded on each
`failed` entry for this. Given-up was terminal before: `replace` refuses a
node that is not waited on, and `adopt` leaves a held node alone.

`action="retire"` stops a child's turn (`cancel_turn` with
`supervisor_retired`, which the turn writer records as `stopped`) and
fails it with "retired by …", so its parent is resumed without it and it
is never restarted. For a duplicate, or work no longer wanted. A pending
join of its own is dropped; its children are no longer followed. The
caller must be in the tree.

The wake notice a parent reads when a child failed now says its own
report is incomplete, names the retry, and says that a closed connection
or expired credentials is an outage to retry rather than a fault of the
work.

## Pause, stop and delete

A person can hold, release, stop or delete parts of a running tree from the
composer's wait line (decided 2026-12-07). Before this the only control was
`retire`, one child at a time, which left that child's own children running
and unfollowed.

- **The wait line** has Pause all, Resume all and Stop all: every
  conversation under the current one, at any depth (`POST
  /api/v1/chats/{id}/supervisor/children/{pause|resume|stop}`). The
  conversation itself is not touched.
- **Each row of the tree** has Pause, Resume, Stop and Delete as text links:
  that conversation and everything under it (`POST
  /api/v1/chats/{row id}/supervisor/branch/{pause|resume|stop|delete}`).
  A row also says how many conversations are under it and how many of
  those are running or paused; the wait line gives the same totals.
- **The sidebar row menu** (⋮) of a conversation with children has Pause
  children, Resume children and Stop children: the same three operations
  for that conversation, without opening it. The answer, or the reason
  nothing was done, is shown as a toast. The menu has a status line
  ("Children: 9 running", "⏸ Children paused: 9"), puts the count on Pause
  and Resume, and disables the one that does not apply; the row shows a
  "⏸ N paused" chip (2026-12-20). The paused conversations come from `GET
  /api/v1/supervisor/paused` (`paused_ids`), read on load, every 20 s and
  after each action. Pause stays enabled when the browser knows of nothing
  running: the server knows of queued children the browser does not.
- A model has `chat_supervise` actions `pause_children`, `resume_children`
  and `stop_children` (children of a node only, when the user asks), and
  must be the node or in its tree. No tool deletes.
- Stop all, Stop on a row with conversations under it, and Delete ask
  first, with the count. Pause does not.

Code: `pause_children`, `resume_children`, `stop_children(include_self=)`
and `delete_branch` in `app/utils/spawn_supervisor.py`.

| | Pause | Stop |
|---|---|---|
| Running turn | cancelled (`supervisor_paused`), recorded `interrupted` | cancelled (`supervisor_stopped`), recorded `stopped` |
| Queued child | keeps its place, not started | removed from the queue, never started |
| Restarts, reminders, wakes | none while paused | none, ever |
| State | `paused`; its parent keeps waiting for it | `failed`, reason "stopped by …" |
| Its parent | not resumed | resumed, once nothing else is owed, with a notice |
| Children nobody waits on (`report=false`, or resumed outside a tree after a restart) | turn cancelled and held as a tree of one (`_Root.paused`, `lone`); found from the records as Stop finds them (2026-12-20; before, Pause answered "nothing to pause" while they ran) | stopped; one held by a pause is dropped |
| Undo | Resume, from that row or any level above | `retry` re-arms a stopped child |

- **Resume** clears the hold. A turn the pause cut off is carried on by the
  next pass at once (cause `paused`), from its record, with a notice saying
  so; no restart is counted (`_UNCOUNTED`). A child whose turn had already
  ended is handled as it would have been. A paused conversation that is
  waiting on children of its own is resumed by their reports, as any parent
  is, not restarted beside them.
- A paused child is not resumed by its own children's reports, and its
  addendum batch waits.
- The pause is saved with the tree (`paused`, `pauseCut`) and survives a
  restart.
- Pause is not the priority hold (*Hold other work*,
  `app/utils/priority_hold.py`, decided 2026-12-11). Pause acts on one tree
  and cancels its running turns. The priority hold acts on the whole server
  and cancels nothing: every turn outside the conversation that has
  priority, and outside the work that conversation started, waits before
  its next model call (the gate is at the top of the iteration loop in
  `stream_with_tools`). A turn waiting there holds its relay turn with
  reason `priority`, which `idle_info` reports as held; queued children of
  other conversations are not started while it lasts
  (`chat_spawn.drain_queue`). It is in memory and lapses when its
  conversation has been idle for 15 minutes. Other conversations can join
  it (`share`, decided 2026-12-23) and leave it (`leave`) without the held
  work being let go; they and the work they started pass the gate as the
  owner's do.
- **Stop** drops each stopped conversation's own join, after-report
  following and addendum batch. The parent's notice lists the stopped
  children apart from failed ones and says not to restart, retry or replace
  them. The same wording now covers a child a person stopped by hand.
- **Delete** stops the row and everything under it (reason "stopped by …
  and deleted"), waits up to 5 s for the cancelled turns to unwind, then
  deletes the records. A report already posted stays in the parent's
  transcript; its link no longer opens anything. A browser drops the
  deleted conversations on its next sync. The records deleted are the ones
  stopped plus every conversation whose record says it was spawned under
  the row (`spawnedBy`, any depth), so a child that finished and is in no
  tree here goes too (2026-12-08; before, it was left with a `branchedFrom`
  that pointed at nothing and drawn at the top of the sidebar).
- **Deleting a conversation from the sidebar** does the same for any
  conversation (`delete_tree`, behind `DELETE
  /api/v1/projects/{p}/chats/{id}`): it and everything spawned under it.
  A child of a tree is stopped as above and its parent resumed without it;
  a conversation nobody waits on is dropped from supervision so nothing
  resumes it. Forks and handoff continuations are not spawned by it and
  are kept. A conversation that was handed off to one that still exists is
  deleted alone: its children report to the continuation. Only the
  conversation's own project is searched.
- Not covered: background jobs and Task Card runs a child started are left
  running under pause, stop and delete (stop names them in `leftRunning`);
  only trees held by the server answering the request; children spawned
  without `report` are known only since that server started; a browser
  holding an unsynced copy of a deleted conversation can write it back, as
  with any delete made elsewhere.

## The running cap and the start queue

At most 32 spawned turns run at once under one lineage root (64 for a
reporting spawn from an exhaustive turn; `ZIYA_SPAWN_MAX_RUNNING` replaces
both). The cap limits what runs, not what exists. A `chat_spawn` call that
would pass it is not refused: every child is created, as many as fit are
started, and the rest are returned with `queued: true` and wait in
`chat_spawn._queue`.

- A queued child's state in its parent's join is `queued`. It is not
  settled, so the parent is not resumed, and it is not silent, so it is not
  restarted or reminded and no attempt is spent.
- `drain_queue` starts queued children oldest first per lineage. It runs
  when any turn ends (`note_turn_end`), at the end of every pass, and from
  the sweep. A lineage with children waiting starts none directly from a
  new call, so a later call does not overtake an earlier one.
- A turn counts against the cap whenever it runs in a spawned conversation:
  a first turn, a restart, a reminder, a resume after background work, a
  join's wake. Those wait for a slot too (`chat_spawn.has_slot`) without
  spending an attempt, and a pass makes them before it drains the queue, so
  work already begun finishes before more is started. A lineage root is
  never gated.
- A queued child holds no slot and a waiting parent's turn has ended, so
  every slot is held by a running turn and one always frees.
- The queue is in memory. After a restart a queued child comes back as
  never started and is restarted by the pass, under the cap
  (`chat_spawn.restore_tree`).
- A queued child whose start raises becomes `silent` with the error and is
  restarted like any child that never started.

## Replace

A handoff moves the responsibility. At the start of each pass, a node
that is not running and whose record carries `handedOffTo` is replaced by
that continuation (`_follow_handoffs` → `replace(old, new)`), whether the
harness made the handoff or a person committed it. The continuation gets a
notice saying what it has taken over. The handoff is the signal; nothing has to be
called. `chat_supervise(action="replace", chat_id=old, replacement_id=new)`
is the manual form, for a takeover that is not a handoff (a fork, a
conversation the node started); children are not told about it.

- `new` is what `old`'s parent waits on, what is restarted or reminded, and
  whose report counts; its restart budget starts again, and a "failed" mark
  on `old` is cleared if the parent's join is still open.
- `old`'s own children report to `new` (`chat_post(chat_id="parent")`
  follows the replacement), and `new` is resumed when they settle.
- `new` gets `old`'s `spawnedBy` and `researchContext` on its record, so
  `"parent"` from it reaches the waiting conversation. Replacing the root
  moves the tree to `new`.
- `new` may be one of `old`'s own children; it leaves that join and
  inherits the rest of it.
- `old` is no longer followed. Its turn is not stopped.

Refused, with nothing changed: `old` is not waited on in a tree this
process owns (it reported, was given up on with its join already resumed,
or the tree closed); `old` already reported; `new` already has a place in
a tree; `new` is in another project; the caller is neither `old`, `new`
nor a conversation in that tree.

Who replaced whom is kept in the tree's state file, so it survives a
restart. A handoff that cannot be followed is logged once and left. A
continuation nobody types into is restarted like any node whose turn did
not start, after a minute. A handoff committed from the drawer asks for a
pass at once (`on_handoff_committed`, called by the commit endpoint), so
the continuation takes the place without waiting for the sweep.

`adopt` climbs through a handoff continuation to its source as well as
through `spawnedBy`, so `chat_supervise(action="adopt")` from the
continuation of a parent whose tree has closed finds the tree; the joins
are rebuilt under the source and the first pass hands them to the
continuation. It also resolves the root through earlier replacements, so
adopting a tree that is already supervised under a replacement's id says
so instead of building a second set of joins.

## Outages

A turn that died because the model service was unreachable (an expired
credential, a dropped network, throttling: `infra_errors.infra_kind_text`
on the saved `turnError`) is classified `infra`, not `died`. The node is
probed, not restarted: a turn is started after `INFRA_PROBE_S` (5 min),
then 10, 20, 40, 60 min for as long as the outage lasts, with no attempt
counted against `MAX_POKES` and nothing added to the run's retried count.
A wake that raises an outage is deferred the same way with no wake
counted. Once a probe's turn runs, the service is back and the node
carries on; its restart budget is untouched if it later fails for a
reason of its own.

Two things the saved text alone cannot carry (user report, 2026-12-01: a
four-hour endpoint and credential fault, twenty children given up):

- **A tree in outage.** A connection the provider closes in mid-stream
  leaves `interrupted` and no error text, so nothing marks it as an
  outage. A tree in which any node died of an outage is "in outage" for
  `OUTAGE_WINDOW_S` (30 min) after the last such death (`_Root.outage_at`,
  saved with the tree); within it a turn that ran and was cut off with no
  error text (`interrupted`, `streaming`, or `error` with empty text) is
  read as the same outage and probed (`read_in_outage`). A turn that
  never started, or died with its own error text, is not. The root's
  record is told once per episode (`_tell_outage`, logged `outage`), with
  `mwinit` named when the kind is a credential failure, since no probe
  can succeed until a person renews them.
- **One probe per tree per pass.** The dead nodes were all probed at the
  same instant, and after a fault came back in batches issued within one
  second. Now one node per tree is probed in a pass, the least-probed
  first, so the service is tested by one turn and the nodes return one
  per pass (a pass runs at each turn end and every 60 s). Ordinary
  restarts are not gated beyond the running cap.

**Coming back after a credential lapse** (user report, 2026-12-01: the
credential was renewed at 22:57:11; one dead node happened to be due 36 s
later, the other waited out the rest of a ten-minute probe delay although
the first probe had shown the service was back, and nothing on screen said
either was happening). A tree in which a node died of an expired credential
(`_Root.auth_wait`) has the credential checked by the passes the server
runs, at most every `AUTH_CHECK_S` (60 s), with the auth provider's
`check_credentials` (`_default_verify`; a pass given no `verify` makes no
check). When it is valid the tree's outage waits are lifted (`_release`,
logged `outage_resumed`): every waiting node is due in that pass, the
one-probe-per-pass gate is open, a deferred wake is due, and for
`RELEASE_S` (10 min) a node of the tree seen dead of the same lapse is
restarted at once, one time (`_release_probed`): a node whose restart dies
of an outage again waits out its probe delay. Before that limit (audit,
2026-12-02) a still-failing node was restarted on every pass of the ten
minutes. A tree whose restarts died of the credential again while the
release lasted (`_release_refuted`) is not released again by the passes
until one of its turns has run to its end: the check passed and the turns
failed, so the check does not predict them (no auth provider active, or a
key the check does not look at). While the check finds the credential
invalid (`_auth_bad`), one node of the tree is probed per
`INFRA_PROBE_MAX_S` instead of each node on its own schedule. A token-rate
throttle is classified as a throttle, not as an expired credential
(`infra_errors._KIND_BY_PATTERN`), so it does not start a credential wait.
The running cap still applies. `resume_outage`
(`chat_supervise(action="resume")`, `POST
/api/v1/chats/{id}/supervisor/resume-outage`) is the same on request, for
any outage kind: it checks first, and when the credential is still invalid
it changes nothing and says so (logged `outage_resume_refused`). The outage
notice on the root carries `peerPost.action = {kind: "resume_outage"}`,
which the transcript shows as a "Check and resume" button
(`frontend/src/components/PeerPostNotice.tsx`). The probe schedule stays
underneath as the fallback for a provider whose check cannot answer.

`status(compact=True)` reports the outage per tree with the counts by
state and the failed nodes; the full form lists every child as before.

Before 2026-11-30 a lapse was three restarts per node and five wakes for
the root, about twenty minutes in all, after which every node was failed
and the tree closed. A parent waiting on children through an overnight
credential lapse was therefore gone by morning, and the handoff the person
then committed had no tree to be followed in
(`tests/test_spawn_supervisor_credential_lapse.py`).

## A server stop

Stopping the server (Ctrl-C, SIGTERM, a restart) let every running turn go
(user report, 2026-12-05). A node of a tree was restarted a minute after
the next start, at the cost of one of its three restarts. A server-started
turn in no tree (a `chat_post` submit, a `chat_spawn` child without
`report=true`) was only marked interrupted. A stop made with a second
Ctrl-C recorded each server-started turn as `stopped`, which reads as a
person's decision and is never restarted.

- **Handover.** `chat_turn_relay.halt_for_shutdown` marks every running
  turn as ended by the stop (`end_reason: server_shutdown`, so the turn
  writer records `interrupted`) and gives the server-started ones to
  `note_shutdown`. It runs from the lifespan shutdown, and again when
  uvicorn's `serve()` returns (`exit_deadline.arm_after_serve(on_return=)`
  in `app/main.py`): with a browser attached to a running turn, one Ctrl-C
  waits for that connection, and the second one that ends the wait makes
  uvicorn skip the lifespan shutdown.
- **What is recorded.** The turn's id on its node (`_Child.halted`,
  `_Root.halted`), written to the tree's state file before the process
  ends. A conversation in no tree becomes a tree of one (`_Root.lone`): no
  completion check, and no closing note unless a restart was needed later.
- **Resume.** The next start claims these trees like any other. A halted
  node whose record still ends with that turn (`interrupted`, a `streaming`
  checkpoint, or nothing written) is due at once, with cause `shutdown`: a
  notice saying the server was stopped, then a turn from the record. No
  restart is counted and the run's retried total does not move. The attempt
  spends the mark, so a resume that cannot be made is an ordinary restart
  from then on, and a later turn ending in the conversation clears it.
- **Last state.** A turn that unwinds writes its closing save as before. One
  that has not unwound when the exit deadline passes
  (`app/utils/exit_deadline.py`, 5 s after the server finishes) has its
  relay frames and its record message written from the deadline's thread
  (`chat_turn_relay.flush_unfinished_sync`,
  `server_turn.flush_writers_sync`).
- A held conversation that spawns reporting children is an ordinary tree
  from that call (`on_register`).

Not handed over:

- A turn a browser started. The browser saves that answer, so the record a
  resume would continue from is not the server's. An open tab can send the
  question again when it finds the turn was ended by a restart
  (`frontend/src/utils/turnAutoResume.ts`); that starts the turn from the
  question, not from where it stopped.
- A turn that only waits for its diffs to be applied: its response is saved
  and what it waits for is a person.
- A turn cut off by a crash or a kill: nothing ran to record it. A tree
  node is then restarted on the ordinary schedule; a turn in no tree is
  marked interrupted (`mark_interrupted_server_turns`).
- A tool call that was running at the stop. A tool block is written to the
  record when its result arrives, so the resumed turn does not see it; the
  notice says to check before repeating anything that changes something.

Another live server on the same home claims the stopped server's trees
within its 60 s sweep, as it does for any tree whose owner is gone, and the
held turns are then resumed there.

With `ZIYA_SPAWN_SUPERVISOR=0` nothing is held at a stop.

## Switch

`ZIYA_SPAWN_SUPERVISOR=0`: no restarts, reminders, hung cancels or
completion check. A child that ends without a report is failed at once
("finished without reporting"), which is the first join's behaviour. State
is still written and a failed wake is still retried.

## Tree status

Children can work for hours or days, and a parent hears nothing until a
join wake. The wait endpoint (`GET /api/v1/chats/{id}/supervisor/wait`)
returns, beside `remaining`, a `tree` built by `app/utils/spawn_digest.py`:
every conversation under `{id}` at any depth, depth first, with its join
state, its last activity, the hold reasons of its running turn, the work it
waits on, its restart count and failure reason, and the newest supervisor
actions on that subtree from `<root>.jsonl`. The composer's wait indicator
shows "latest activity 4m ago in “…”" on its line, and the tree on request.

The activity time is the newest of the running turn's last frame (relay
`frame_info`), what this process last saw of the node (a report, a turn
ending, a logged supervisor action) and, only when neither is known, the
record's `lastActiveAt`, read once per node. The record alone moves only
on a message, so a child inside a long `job_wait` would look idle.

Ephemeral (decided 2026-12-06): nothing is written to a transcript or a
record, and no model call is made. Only trees whose joins live in the
answering process are seen. After a restart a node known only from its
record keeps that time until this process sees something of it.

In the sidebar a conversation's children roll up into it
(`utils/chatTreeActivity.ts`): it sorts by the newest time under it and
joins the active tier while anything under it runs, and the folders above
read it the same way. A row keeps its own time; a folded parent's hidden
line ends with the newest activity among what it hides ("↳ 4m").

## Not covered

- Work the harness does not manage: a process a node started outside
  `job_start`, a build on another host, a `ziya shadow` session it is
  driving. Only a wait inside the turn covers those.
- A Task Card run left `running` on disk by a server that died is counted
  as work until a server start reconciles it to `held`.
- A hung turn in another live server: only the process running a turn can
  cancel it, and it does so from its own sweep only for trees it owns.
- A turn held on a consent prompt in a conversation nobody has open. It is
  held, so it is not called hung.
- A task that cannot be done. The node fails with a reason and the tree
  finishes without it.
- A sidebar mark for the tree as a whole beyond the roll-ups under "Tree
  status". Each server-started turn still marks its own conversation, and a
  folded parent shows the newest record activity under it, not the
  server's tree status.

## Tests

`tests/test_spawn_supervisor.py`; the join's own behaviour is in
`tests/test_spawn_join.py`.

- A child whose turn errored is restarted after its delay, not settled; its
  notice and the restarted turn are on its record.
- A child whose turn never started is restarted.
- An unreported child is reminded three times, then failed, and the
  parent's notice gives the reason.
- A child a person stopped, and one out of context, are failed without a
  restart.
- A quiet turn is cancelled; one held in a tool call, or below the
  threshold, is not. The real cancel leaves the record `interrupted`.
- A wake that raises is retried after its delay and the join stays open; a
  parent that can never be resumed fails upward and its parent is resumed.
- Restart: memory cleared, the tree is claimed from disk and finishes. A
  tree owned by a live server is left alone.
- Six levels: the dead leaf is the only node acted on; its report then
  climbs one level per pass to the root.
- Two passes at once start one turn.
- A server stop (`tests/test_shutdown_resume.py`): a turn in no tree and a
  tree child that were running are resumed in the first pass after the
  restart, from the record, with nothing counted; a child cut off for
  another reason waits its delay and is counted; a stop that skips the
  lifespan shutdown records `interrupted`, not `stopped`; a browser's turn
  and one waiting for Apply are not held; the deadline flush writes what an
  unfinished turn produced.
- The completion check resumes a root once and then closes; a complete
  root closes with no note; a root whose resumed turn died is restarted.
- A turn ending in a tree requests a pass; one outside does not.
- A root that is handed off keeps its tree.
- Adopt rebuilds the joins from the records and refuses a conversation
  with no children.
- A handed-off child, and a handed-off parent, are followed to the
  continuation on the next pass; one that cannot be followed is logged once.
- Replace: the replacement is the one reminded and its report completes
  the join; the replaced conversation's children report to it, also after
  a restart; a child can replace its parent; the root can be replaced;
  each refusal changes nothing.
- A child with a running job is not reminded over six hours, is resumed
  with the exit code when it ends, and its reminder budget is untouched;
  this survives a restart; a root with a running job is not checked or
  closed; resumes are bounded; a real job and a real Task Card run are
  read as work, and a run waiting on a person is not.
