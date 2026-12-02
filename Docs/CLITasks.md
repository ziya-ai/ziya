# CLI Tasks

Tasks are named prompts you run from the command line with `ziya task <name>`. They're useful for repeatable workflows — release cycles, code audits, dependency updates — that you want to invoke with a single command.

## Quick Start

```bash
# List available tasks
ziya task --list

# Run a task
ziya task sweep

# Preview what a task will send to the model
ziya task --show release
```

### Recovering the saved release sweep

The project's saved `sweep` card preserves complete batch metadata (`id`,
`paths`, `open_entries`, and per-path `facts`) through its typed artifact
handoff. An empty `open_entries` list is valid: residual changes may need new
changelog groups even when earlier groups are committed. Missing metadata is
an error. Each triage iteration must emit its typed verdicts; incomplete
fan-out stops before commit planning.

The planner joins current changed paths to saved verdicts, records their
provenance and consumption, and rejects plans that ignore valid verdicts or
have actionable paths but no groups. Existing valid verdicts are reused;
obsolete, invalid and genuinely missing verdicts are distinguished. Untracked
tests are checked against actual pytest/Jest discovery and source relevance,
not excluded solely because nothing imports them. Comment mentions and
same-name scratch copies are not proof of runtime dependencies.

After a card-definition repair, start the current saved card from the correct
repository using the normal human-approved Run/CLI flow. This is a new run
reconciling the existing ledger, not a resume of missing CLI execution state.
Existing signatures and execution approvals still apply. A partial plan still
blocks changelog finalization, tagging, pushing and announcements.

## Defining Tasks

Tasks are defined in YAML or JSON files. Three sources are merged (last wins):

| Priority | Location | Scope |
|----------|----------|-------|
| 1 (lowest) | `app/config/builtin_tasks.py` | Ships with Ziya |
| 2 | `~/.ziya/tasks.yaml` | Personal, all projects |
| 3 (highest) | `.ziya/tasks.yaml` | Project-specific |

### Format

Each task needs a `description` (shown in `--list`) and a `prompt` (sent to the model):

```yaml
release:
  description: "Stage, group-commit, changelog, version bump, tag, and push"
  prompt: |
    Perform a full release cycle for this repository.
    
    ## Step 1 — Survey changes
    Run `git status` and `git diff`...
    
    ## Step 2 — Group into logical commits
    ...
```

JSON works too (`tasks.json`):

```json
{
  "release": {
    "description": "Stage, group-commit, changelog, version bump, tag, and push",
    "prompt": "Perform a full release cycle..."
  }
}
```

### Merge Behavior

If the same task name exists in multiple sources, the higher-priority source wins completely (no field-level merging). Project-local tasks override global tasks of the same name.

### Privilege Escalation (`allow`) and Approval

By default a task runs with the same restricted shell/write policy as
interactive `ziya chat` — the "default floor". A task that needs more (a
release task that must `git push`, write `CHANGELOG.md`, run `gh`) declares the
extra privilege in an `allow` block:


## How Tasks Execute

When you run `ziya task sweep`, Ziya:

1. Loads and merges task definitions from all three sources
2. Looks up the named task
3. Sends the task's `prompt` to the model via the same path as `ziya ask`
4. The model has full MCP tool access (shell commands, file operations, etc.)
5. Output streams to your terminal

Tasks run in the context of your current working directory with the same authentication and model configuration as interactive `ziya chat`.

### Calling a file task from a task card

A named task defined here can also be invoked from a Task Card, using a
`call` block with `call_target_kind: "file_task"`. The task's `prompt`
becomes a task block inside the card's run, and its artifact flows on to the
next block in the card — so a file task can serve as one stage of a larger
card without being duplicated there.

The `allow` block is honoured across that boundary, but it is checked
independently of the calling card: the same signed approval that governs
`ziya task <name>` is what authorizes the escalation when a card calls it.
An unapproved `allow` runs the callee at the default floor and records the
demotion in the run's decisions, matching what the CLI prints. Approve it
the same way either way:

```bash
sudo ziya-approve --cli-task <name> --root .
```

A card's own permissions are never lent to a called file task, and the file
task's are never lent back — each side runs under its own approval.

Whichever way the escalation resolves, it is recorded: the grants the called
task actually held are captured on the run when the call executes, so the
run's permissions snapshot covers them and the "this run may have changed
your workspace" banner accounts for a called task's writes. `write_patterns`
globs are recorded as patterns rather than as concrete paths, since a glob
states what *could* be written, not what was.

This direction is one-way: a file task can be *called*, but its own prompt
cannot call anything. `ziya task <name>` runs a single conversational turn
rather than a block tree, so there is no block for a call to sit in. Use a
card as the caller when you want composition.

## Writing Effective Task Prompts

Tasks run in **one-shot mode** (`ziya ask`), not interactive chat. The model executes the prompt, streams its response, and exits. There is no opportunity for back-and-forth dialogue.

This means:

- **Do NOT ask for confirmation.** The user can't respond. Phrases like "wait for approval" or "shall I proceed?" will cause the task to stall and exit without completing.
- **Be explicit about steps.** Number them. The model follows sequential instructions well.
- **Be autonomous.** Every step should execute to completion without human input.
- **Handle errors.** Tell the model to stop and report if something fails, rather than asking what to do.
- **Use Conventional Commits or other conventions** by naming them explicitly in the prompt.

If you need an interactive release workflow where you approve each step, use `ziya chat` and paste the prompt manually, or use the `/shell` commands to grant permissions for your session.

## Example: Release Tasks

Releasing is split across two tasks, because cutting a release and
publishing its artifacts fail in different ways and at different times.

| Task | Does | Announces to |
|---|---|---|
| `sweep` | commit, changelog, version bump, tag, push, GitHub Release | `#ziya-dev` |
| `release` | build + publish internal to Toolbox, public to PyPI | `#ziya-interest` |

`sweep` is safe to run repeatedly while iterating. `release` is what makes a
version installable, so it runs once a release is cut — and it verifies that
before doing anything, invoking `sweep` itself if the tag is missing.

### `sweep`

0. Resume an interrupted previous run, if one is detected
1. Survey all staged/unstaged changes
2. Group them into Conventional Commits — one per `## [Unreleased]` changelog
   entry, not one per subsystem
3. Commit each group
4. Verify & update CHANGELOG.md (cross-references git diff for completeness)
5. Version bump across all version files
6. Annotated git tag
7. Push commits and tags
8. Create the GitHub Release from the tag
9. Announce to `#ziya-dev` — one short title per change in the channel, with
   any overflow and the commit link in a thread

Steps 8 and 9 are best-effort: a failure there is logged and does not fail
the release.

Commit granularity is keyed on the changelog, not on the diff's shape. The
`## [Unreleased]` section is accumulated during development, so by step 2 it
already enumerates the release's logical changes — each entry becomes its own
commit. Two entries share a commit only when one indivisible edit satisfies
both; sharing a file or a subsystem does not qualify, since separate hunks in
one file stage independently. A sixty-entry release is therefore roughly sixty
commits, and step 2 reports the ratio it computed so a coarse grouping shows
up in the run output rather than in `git log` weeks later.

The announcement text is not improvised. Step 9 loads the
`release-announcement` skill, which turns the changelog into a **title
list** via four ordered passes — aggregate entries that are facets of one
change, drop anything unstatable without an internal symbol, label each
(New / Now works / Fixed / Security), then rank strictly by impact. The
label is a prefix rather than a sort key, so a high-impact fix is not
demoted below a minor feature by its category.

The cap is on **line length, not line count**: every significant item gets
one title of **≤70 characters** that stops at its claim, and there is no
limit on how many. A release carrying two hundred user-observable changes
announces two hundred titles. Nothing is selected away to shorten the
message, and aggregation may not be used to compress volume — only to
remove duplication. A title is **rewritten** rather than truncated from the
changelog's lead sentence, which is a declarative claim averaging well over
the cap.

When the list exceeds one Slack message (~45 titles) it continues in thread
replies in impact order, with the channel message stating how many more
there are. The thread otherwise carries only the commit-list link: it does
**not** carry the changelog in any form, because the channel title list is
already the complete inventory.

It does **not** ask for confirmation at any step. If something goes wrong, it stops and reports the error.

```bash
ziya task sweep
```

#### When `sweep` is too big for one prompt

`sweep` is a single linear prompt executed by one agent, which is the right
shape for an ordinary release and the wrong shape for a very large one. Past
roughly 40 changelog entries it runs out of context before it finishes
committing, and the symptoms are specific: the run surveys, reports the
grouping, and then either stalls or asks you to pick a strategy — which its own
rules forbid, because at that scale the instruction genuinely is
under-resourced rather than ambiguous.

Three signals that you have crossed that line:

- more `## [Unreleased]` entries than you would care to review in one sitting
- files named by **several** entries, whose hunks must be split between them
  before any commit can be staged
- many changed files named by **no** entry, each needing its own triage

For those releases use **`design/sweep-orchestrated.task-card.json`** instead:
the same nine steps as a Task Card block tree, where the read-only work
(per-file hunk attribution, per-batch triage) fans out in parallel to produce a
commit plan, and a **serial** loop then cuts one commit per entry with roster
completeness asserted rather than requested. It resumes from
`.ziya/sweep/ledger.json` rather than a markdown checklist, so an interrupted
run restarts at the lowest genuinely incomplete phase.

Two things the card does that the linear prompt cannot:

- **Contended files are split by a script, not by hand.** A file named by
  several changelog entries has its hunks listed by
  `scripts/release_hunks.py dump`; the agent records a `{hunk: entry}` mapping
  and `release_hunks.py split` writes the per-entry patches and validates each
  with `git apply --cached --check`. The entry/path index itself comes from
  `scripts/release_plan.py index`. Both scripts are release-agnostic — nothing
  in them names a version, a file or an entry — and neither touches the index
  or the working tree. The linear task cannot do this: its `allow` block never
  granted `git apply`, and `git add -p` is interactive, so for a shared file it
  had no legal non-interactive staging path at all.
- **Nothing is announced until the push is verified in git.** Each announce
  stage (GitHub Release, Slack) first checks that the tag exists, the branch is
  not ahead of its upstream and `HEAD` is the version-bump commit, and posts
  nothing if any check fails. This closes an observed defect where the linear
  task posted its Slack announcement for a release that had not finished
  committing.

It is a card, so it lives in the deck rather than in `tasks.yaml`: install it
(see `design/sweep-orchestrated.md` → *Using it*), sign the escalating blocks
(the analysis half needs no signature), then run it either from the deck tile or
from the command line:

```bash
ziya task "Sweep (orchestrated)"
```

`ziya task <name>` looks for a file task in `tasks.yaml` first and falls through
to a deck card of that name (case-insensitive, or by id) when none matches. If
you remove the linear `sweep` entry from your local `tasks.yaml` and name the
deck card `sweep`, `ziya task sweep` keeps working and now runs the card. See
`design/sweep-orchestrated.md` for the shape, the measured failure it responds
to, and its known limits.

The `release` task below is unchanged and still runs afterwards either way.

### `release`

1. Verify `sweep` ran for the version in `pyproject.toml` — tag on `HEAD`,
   nothing uncommitted, branch not ahead, no interrupted-run marker.
   If any check fails, run `ziya task sweep` and re-verify (once).
2. `./dev.sh publish` from ZiyaInternal — builds the internal wheel from the
   pushed tag and uploads to Builder Toolbox
3. `./dev.sh public`, then `twine upload` the named public wheel to PyPI
4. Print a table of what actually shipped, per channel
5. Announce availability to `#ziya-interest`

Step 5 is best-effort. Steps 1–4 stop on a real failure.

Two details worth knowing, since both are silent failures:

- **`dev.sh publish` does not build the public wheel** — only `dev.sh public`
  does. Without the separate build, `twine` uploads whatever is already in
  `dist/`, which is the *previous* release's wheel under a plausible name.
- **The Toolbox upload inside `dev.sh` is non-fatal** — it warns and the
  script still exits 0. So availability is claimed from the step-4 table, not
  from an exit code. If a channel failed, the announcement names only the
  channel that worked.

`release` holds no write permissions and no mutating git operations: it
cannot commit, tag, or edit the changelog. That is `sweep`'s job, and step 1
delegates rather than duplicating it.

```bash
ziya task release
```

### Announcement text

Neither task improvises its summary. Both load the `release-announcement`
skill, which turns the changelog into an abstract summary via four ordered
passes — aggregate entries that are facets of one change, drop anything
unstatable without an internal symbol, label each (New / Now works / Fixed /
Security), then rank strictly by impact rather than by label. It caps each
line at one title of ≤70 characters — stopping at the claim, so detail
cannot crowd out signal — and caps nothing else: every significant item gets
a line, however many that is. It also specifies each channel's voice:
labelled titles for `#ziya-dev`, lowercase prose for `#ziya-interest`.

### Arguments

Anything after the task name is handed to the prompt:

```bash
ziya task review-file src/app.py "focus on error handling"
```

| placeholder | renders as |
|---|---|
| `$ARGUMENTS` / `${ARGUMENTS}` | every argument, space-joined |
| `$1`, `$2`, … / `${1}` | one positional argument |
| `$ARGUMENTS[0]`, … | the same, zero-based |

A placeholder with no argument behind it renders empty; `$HOME` and `$5.00` are left alone. A prompt with no placeholders gets the arguments appended as a final `Arguments: …` line so they are never dropped. `ziya task`'s own options (`--strict`, `--no-stream`, `--output-format`) are recognised on either side of the task name; any other `--flag` after the name belongs to the task. Write `--` to end option recognition, so `ziya task t -- --strict` passes a literal `--strict` to the prompt. Arguments given to a *deck card* (which has no prompt) are reported on stderr and ignored.

### Machine-readable output

`ziya ask`, `ziya review`, `ziya explain` and `ziya task <file task>` take `--output-format json|stream-json`. `json` prints one document when the turn ends; `stream-json` prints one JSON object per line as it runs (`text`, `tool_start`, `tool_result`, then `result`). The `result` carries the answer, every tool call with its arguments and a result preview, the model, the conversation id, wall time, and `usage` — tokens per dimension plus list and effective cost in USD from the usage ledger (`null` when the model is unpriced). Only JSON goes to stdout; the exit code is 0 when an answer was produced and 1 otherwise.

```bash
ziya ask --output-format json "what does scripts/release.sh do" | jq -r .text
ziya task --output-format stream-json nightly-audit | jq -c 'select(.type=="tool_start")'
```

## CLI Reference

```
ziya task <name> [args…]  Run the named task ($ARGUMENTS / $1 … in its prompt)
ziya task --list          List all available tasks
ziya task --show <name>   Print the task's prompt without running it
ziya task --output-format json|stream-json <name>   Machine-readable result

ziya-approve --list              Audit every escalating task (signed/unsigned)
sudo ziya-approve --cli-task <name> [--root <dir>]   Approve a CLI task's escalation
```

## Scheduled task cards (`ziya schedule`)

A task card's Schedule block is a *request*; nothing fires until the card is
registered. The registration is what the in-process scheduler reads, and you
own it from then on (enable, disable, change the cadence, unregister) without
editing the card. These commands are the same registry the GUI's Tasks →
Schedules tab and the `/schedules` API use, so they cannot disagree.

```
ziya schedule list                       Registered cards (next/last fire, problems),
                                         cards requesting a cadence nobody registered,
                                         and which process holds the scheduler lock
ziya schedule register <card>            Register with the cadence from its Schedule block
ziya schedule register <card> --daily 03:15 | --every 2 hours | --cron "0 3 * * *" | --at 2026-11-01T09:00
ziya schedule enable|disable <card>      Pause or resume without unregistering
ziya schedule unregister <card>          Stop firing (the fire count resets)
ziya schedule fire <card>                Fire now through the scheduler path: headless,
                                         counted as a fire. Works before registering.
ziya schedule status                     Who holds ~/.ziya/scheduler.lock
```

`<card>` is a card id or its name. Only a running Ziya server fires; `list`
tells you whether one holds the lock. A cadence the scheduler cannot read
(a 4-field cron, `25:00`, an interval of 0) is refused at registration
with the reason, and `list` flags a registration that can never fire.

All standard Ziya flags work with tasks: `--profile`, `--model`, `--no-stream`, etc.
