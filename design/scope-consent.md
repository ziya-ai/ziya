# Out-of-policy writes behind human approval

Status: implemented 2026-10-02. Relates to `design/git-tool.md` and
`design/consent-runtime.md`.

## Problem

The consent panel asked a human to approve a `git` op whose own plan already
knew it would fail on the write policy. On approval the op recomputed its
plan and refused again. `file_write` outside the policy had no approval at
all: it just failed. Two gates, consent and scope, and only scope could say
no.

## Decisions (2026-10-02)

**A. Index and ref ops don't consult the write policy.** `add`, `unstage`,
`commit`, `stash_push`, `fetch` and `push` record or move content that is
already on disk. The approval lists every file they touch. Still refused:
paths outside the project root, `.git`, unresolved conflict markers.

**B. A preflight refusal never opens a panel.** If a tool's preflight returns
`error: True`, the gate returns its message to the model as
"`<tool op>` was not run: …". It doesn't say "the user declined" or "do not
retry", because most of these refusals are fixable. A preflight that raised
is advisory, as before, and the call still asks.

**C1. Approval can widen the write policy for one call.** A preflight lists
the targets outside the policy as `outside_policy: [{path, reason}]`. Then:

- the gate asks unless every outside path was already approved for this
  tool with a standing scope (see "Remembered paths" below); no consent mode,
  standing (tool, op) grant or autonomous project skips it;
- the panel marks those paths and says what the chosen scope remembers;
- an approval puts `write_grant = {root, paths}` on the decision. The executor
  activates it (a ContextVar) around `execute()` and resets it afterwards;
- `write_grants.check(path)` is the base policy, then the grant. Matching is
  exact on the realpath, so a plan that grows between approval and execution
  meets the policy again for the new paths, and a git op refuses as a whole
  (`_require_granted`);
- the chosen scope applies to the (tool, op) and, for `conversation`,
  `session` or `always`, to the exact paths shown (Remembered paths);
- with no conversation to ask in, the write is refused and the reason names
  the paths.

**C2. Remembered paths.** Previously paths were never remembered, so a
`file_write` approved "for this conversation" asked again on the next write
to the same file: `file_write` has consent mode `off`, so the (tool, op)
grant the scope recorded was never consulted. Now an approval with scope
`conversation` / `session` / `always` also records each shown path in
`GrantCache`, keyed `(tool, real_root, realpath)` (plus the conversation id
for `conversation`; `always` is held as `session`, as for tools). A later
call by the same tool whose outside paths are ALL remembered is decided
without a panel and still receives a per-call `write_grant` for exactly those
paths. In detail:

- exact realpath matching, never a directory or glob; a new path asks;
- per tool: approving `file_write` of a file does not approve `git checkout`
  of it;
- `once` and rejections remember nothing; memory is in process and cleared
  on restart, and `forget_conversation` drops a conversation's paths;
- the floor is re-checked at lookup (`write_grants.grant_key`), so a
  remembered file later turned into a symlink out of the project is not
  covered;
- an `ask`-mode tool still needs its (tool, op) consent: remembered paths
  answer the policy question only;
- cost: later writes to a remembered path no longer show a diff first.

**The floor, never grantable** (`write_grants.floor_reason`): the install
extension directory, anything that resolves outside the project root
(symlinks included), and `.git`.

## Where it lives

| Piece | File |
|---|---|
| Grant, floor, check, diff preview | `app/utils/write_grants.py` |
| Ask/refuse decision, payload, refusal text | `app/utils/consent_gate.py` |
| Grant activation around execution | `app/tool_execution.py` |
| `file_write` preflight (`scope_preflight = True`) + grant-aware check | `app/mcp/tools/fileio.py` |
| git plans report `outside_policy`; ops refuse without a grant | `app/utils/git_ops.py`, `app/mcp/tools/git_tool.py` |
| Panel: policy warning + diff | `frontend/src/components/ConsentPanel.tsx`, `frontend/src/utils/consentStore.ts` |

A tool opts in by declaring `scope_preflight = True` and returning
`outside_policy` from `preflight()`. The gate then runs that preflight even
when the tool's consent mode is `off`.

## Security

Consent can be answered over loopback (Docs/ThreatModel.md §6 item 7), so
this makes the write policy, for builtin writes inside the project, as strong
as consent rather than as strong as a signature. That trade was accepted for
the experience. What still holds: the floor, one call per grant, and shell
writes (still signed escalation only).

## Implemented (2026-10-16): path-scope ladder, durable grants

Observed: the panel's scope choice felt like it learned nothing. Three
causes, all by construction above: C2 remembers the *exact* path only (every
new file asks again); `GrantCache` is process memory (a restart drops every
grant, "always" included); and the dropdown asks *how long* while the fine
print silently fixes *what*. Nothing on screen states the rule being stored.

**D1. Two small controls, one rule sentence.** `Approve · for [scope ▾]
[duration ▾]`. The scope dropdown lists the ancestors of the path being
written, from the file itself up to the project root (each rung with its
file count); walking up the tree is walking down the list. Duration is
`this call only` · `this conversation` · `this project`. Defaults: the file,
this call. Whenever the choice would remember anything, one line under the
buttons states the resulting rule verbatim ("`file_write` may write
`frontend/src/components/` for the rest of this conversation without
asking"), coloured by width (file → teal, directory/subtree → amber, whole
project → red). The sentence is produced server-side and carried on
`consent_opened`/`consent_answered`, so what is shown is what is stored.

**D2. Grants match by prefix and persist.** A grant is
`(tool, root, level, [conversation_id], op | path+kind ∈ {file, dir,
project}, rule, used)` (`app/utils/consent_grants.py`). Every directory rung
is recursive, so there is no separate "subtree" kind. `covers_paths` matches
by prefix; the floor is still re-checked per path at lookup. Both levels
live in `<root>/.ziya/consent-grants.json`, keyed by conversation id for
conversation grants (a fork has a new id and starts cold; `forget_conversation`
drops them) — not on the chat record as first proposed, which would have
threaded consent through chat storage for no gain. Grants made without a
project root stay in memory. `session` and `always` leave `SCOPES` (the
API 422s them): "session" meant "until the process dies", and "always" was
held as a session grant and never staged anywhere.

**D3. The panel remembers your rung.** Within a conversation the scope
dropdown opens preselected at the widest rung you last chose that contains
the new path. A standing grant at that rung means the panel never opens.

The whole project is never preselected (2026-12-05). It contains every
later path, so after one whole-project approval, even for one call, every
following panel in the conversation opened at "whole project", and one
change of duration made a project-wide grant. `note_rung` forgets the
remembered rung when the project is chosen, `suggested_rung` never returns
it, and the panel ignores it if sent (`suggestedRungIndex`).

**D4. Grants are visible and revocable.** A chip in the input-box row
("3 write grants · `frontend/src/**` +2") opens a table: tool, paths, scope,
granted when / used N×, Revoke. A project grant can be promoted to the
write policy from there.

The chip is raised only by a grant wider than what the panel opens on: a
`dir` or `project` rung, or `project` duration (`isWideGrant`). A
conversation grant at the file, or for one tool op, raises no chip; it is
listed in the table, after the wide grants, when one of those raises it.
Changed 2026-12-05: a chip for every narrow approval was noise, and an
exact-files approval stores one grant per file, so one nine-file `git`
approval added nine to the count. Cost: with no wide grant standing, a
narrow conversation grant has no UI to revoke it from.

Each row says what the grant is and where it came from (2026-12-05: a
whole-project, all-chats `file_write` grant, used 469 times, whose row
said neither). Under the row: the stored rule sentence, and the
conversation whose approval made it, as a `ziya://chat` link. The store
keeps the origin on every grant (`granted_in`, `tool_call_id`,
`answered_by`, `asked_for`), because a project grant has no
`conversation_id` and the consent record is pruned a day after it closes;
the gate also logs one line per grant stored. A grant stored earlier has
no origin and the row says so. `answered_by` is what the answer reported
(`terminal` from `ziya chat`, empty over the API): the server cannot tell
the browser panel from another local HTTP client, so the row does not
claim a browser.

Decided: `this project` is unsigned. It is equivalent to editing the write
policy, but inside the project root with the floor intact and surfaced in
the grants chip. The `path_scope` a client sends is accepted only if it is a
rung of the ladder the gate offered on `consent_opened`; anything else falls
back to the exact files. Promote-to-write-policy from the chip is not built.

Tests: `tests/test_consent_grants.py` (store, ladder, rules, gate seam),
`tests/test_consent_grants_api.py`, `ConsentPanel.test.tsx`,
`WriteGrantsChip.test.tsx` (which grants raise the chip, rule and origin
in the table).

## Implemented (2026-12-10): a verb on the grant (D5)

Observed: a `file_write` that created a file opened the panel, and the
widest thing that could be kept was "`file_write` may write anywhere in
this project". The intent was "may create new files anywhere in this
project". The preflight knew the call was a create (`mode: "create"`), but
a grant was `(tool, rung, duration)` with no room for what the tool does.

**D5. A wide rung carries a verb when the call creates files.** A tool's
preflight may tag each `outside_policy` row with an `action` (`file_write`:
`create` when the target does not exist, else `modify`). When every row of
the call is a `create`, each directory and project rung of the ladder
carries `verbs`, narrowest first:

| verb id | label | stored `Grant.action` | covers |
|---|---|---|---|
| `create` (default) | creating new files | `create` | a later call whose preflight says it creates the path |
| `write` | any write (create or change) | none | any write, as before |

The panel reads `Approve [creating new files ▾] for [rung ▾] [duration ▾]`;
the verb dropdown is shown only at a rung that offers one. Details:

- the exact-file rung never offers a verb and always stores a plain write:
  once the file exists, a create-only rule on it would cover nothing, and
  "edit the file I just let you create" is the existing behaviour;
- a call that changes an existing file (or mixes creates and changes, or a
  tool that reports no `action`, such as `git`) is offered no verb, and a
  `verb` sent for it is ignored;
- the answer's `verb` is accepted only if that rung offered it, otherwise the
  rung's first verb is used (same rule as `path_scope`). An answer with no
  verb (the terminal prompt, an older client) therefore stores the narrow
  rule, and the rung's `rules` are the first verb's, so such a client shows
  the sentence that is stored;
- `covers_paths` takes the call's actions. A create-only grant does not
  cover a path with no reported action;
- a grants file row without `action` reads as any write.

Only `create` exists. `file_write` cannot delete, move or rename, and no
builtin tool reports those actions; a tool that gains one adds a verb id
and a sentence in `consent_grants.py`.

Tests: `tests/test_consent_grant_verbs.py`, `consentVerbs.test.ts`,
`ConsentPanel.test.tsx` (D5 block).

## Implemented (2026-12-10): a grant releases what it covers (D6)

Observed: with several calls parked (other tool calls of the turn, child
conversations), approving one "for the whole project" stored a grant that
covered the rest, and each of them still waited for a human to find its
panel. A grant was consulted when a call arrived at the gate, never while
one waited.

**D6. A parked request re-checks the grants on every ledger poll.** The
gate passes `await_answer` a stop function that is true when the turn was
cancelled or when standing grants now cover everything the request asked
for: every outside path (with its action, D5) and, for an `ask`-mode op,
the (tool, op). On release the gate settles the record as an approval for
this call only, answered by `standing grant`, and continues exactly as
after a human approval: `consent_answered` on that conversation's stream,
a per-call `write_grant` for its own paths, nothing further stored.

- The grant's own visibility decides what is released: a conversation grant
  releases requests of that conversation, a project grant requests of every
  conversation of the project. A human-only op is never released.
- First answer wins. A human answer that lands in the same poll is kept.
- The re-check uses `count=False`; the release itself counts one use.
  Without that, a request whose paths were covered but whose op was not
  added a use to the path grant twice a second while it waited.
- Each waiting gate checks for itself, so nothing has to know which
  requests are open or which project root each belongs to. Latency is one
  poll (0.5 s).
- Grants are read from the store's memory, so only a grant made by this
  server process releases a parked request.

Tests: `tests/test_consent_release_by_grant.py`.

## Not done

- A create-only grant is matched on the preflight's view of the file. The
  per-call `write_grant` handed to the executor is still by path, so a file
  that appears between preflight and execution would be overwritten.

- The shell server's writes don't go through this. They run in another
  process, and the shell's policy is the signed channel.
- No TOCTOU fingerprint between the approved plan and the executed one.
  Exact-path matching bounds what an approval can cover, and the git ops
  re-plan at execution.
