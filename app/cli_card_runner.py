"""In-process task-card runner for the terminal (CLI/TUI).

This is the "library face" of the task-card runtime described in the
surface-unification design: a single engine (``execute_block``) driven by
three thin adapters — the web ``/launch`` endpoint, this terminal adapter,
and (eventually) the TUI ``/card`` slash command.

It deliberately does NOT depend on the FastAPI server.  ``execute_block``
is pure async that needs only a model (``ModelManager.get_state``), MCP
up (the CLI stands this up in ``_run_with_mcp``), and a project root.
``ExecutionContext.storage`` is left ``None`` — the executor tolerates
that (iteration recording early-returns, cancel checks return False).

Escalation authorization is NOT re-implemented here: ``execute_task_block``
gates each task block through ``authorize_scope(block.id, scope)`` against
the same signed ledger the GUI writes.  A card approved/edited/tested in
the GUI is therefore already authorized when run from the command line —
no second approval, no ``tasks.yaml`` round-trip.
"""
from __future__ import annotations

import re
import sys
import time
import uuid
from typing import Optional

from app.utils.logging_utils import logger


def _c(code: str, text: str) -> str:
    """Wrap text in an ANSI color when stdout is a TTY, else return plain."""
    if not sys.stdout.isatty():
        return text
    return f"\033[{code}m{text}\033[0m"


def resolve_card(root: str, card_ref: str):
    """Resolve a card by id (or, failing that, by name) for a project root.

    Returns ``(card, project_id)`` or ``(None, project_id_or_None)``.  The
    card store is keyed by ``project_id``, which the server derives from the
    filesystem path via ``ProjectStorage.get_by_path``.  If the root has
    never been opened in the GUI there is no project record and therefore
    no cards to run — that is reported distinctly from "card not found".
    """
    from app.storage.projects import ProjectStorage
    from app.storage.task_cards import TaskCardStorage
    from app.utils.paths import get_ziya_home, get_project_dir

    project = ProjectStorage(get_ziya_home()).get_by_path(root)
    if project is None:
        return None, None

    storage = TaskCardStorage(get_project_dir(project.id))
    card = storage.get(card_ref)
    if card is not None:
        return card, project.id

    # Fall back to a case-insensitive name match so `ziya task <name>` can
    # address a card the same way the deck labels it.
    for c in storage.list():
        if c.name.lower() == card_ref.lower():
            return c, project.id
    return None, project.id


def list_cards(root: str) -> int:
    """Print the cards available for ``root``.  Returns a process exit code."""
    from app.storage.projects import ProjectStorage
    from app.storage.task_cards import TaskCardStorage
    from app.utils.paths import get_ziya_home, get_project_dir

    project = ProjectStorage(get_ziya_home()).get_by_path(root)
    if project is None:
        print("No project registered for this directory — open it in the "
              "Ziya GUI once to create task cards.", file=sys.stderr)
        return 1

    cards = TaskCardStorage(get_project_dir(project.id)).list()
    if not cards:
        print("No task cards defined for this project.")
        return 0
    width = max(len(c.name) for c in cards)
    print(_c("1", "Available task cards:") + "\n")
    for c in sorted(cards, key=lambda x: x.name.lower()):
        tmpl = _c("90", " (template)") if c.is_template else ""
        print(f"  {_c('36', c.name.ljust(width))}  {c.description}{tmpl}")
        print(f"  {' ' * width}  {_c('90', 'id: ' + c.id)}")
    print("\nRun: " + _c("36", "ziya task --card <id>"))
    return 0


# Meta markers the executor emits for the GUI to render structurally:
#   <thinking-data>…</thinking-data>  collapsible reasoning panel
#   <self_assessment .../>            parsed into artifact.self_assessment
# In the terminal they are noise — the assessment is already surfaced by
# _render_artifact, and reasoning is not worth the clutter.  We strip both
# from complete strings (summary/outputs) and, statefully, from the live
# delta stream where a tag may straddle two deltas.
_THINK_BLOCK_RE = re.compile(r"<thinking-data>.*?</thinking-data>", re.DOTALL)


def _strip_meta_tags(text: str) -> str:
    """Remove thinking-data blocks and the self_assessment tag from a
    COMPLETE string (not a delta).  Idempotent; safe on tag-free text."""
    if not text:
        return text
    from app.utils.completion_check import strip_assessment_tag
    return strip_assessment_tag(_THINK_BLOCK_RE.sub("", text)).strip()


class _DeltaFilter:
    """Stateful filter that strips meta markers from a *streamed* sequence
    of text deltas, where an opening/closing tag may split across deltas.

    Holds back only the minimal tail that could be the start of a tag, so
    visible text streams with no perceptible delay.  Verified against
    split-tag, multi-block, trailing-whitespace, math-``<`` and
    unclosed-block cases.
    """

    _THINK_OPEN = "<thinking-data>"
    _THINK_CLOSE = "</thinking-data>"
    _SA = "<self_assessment"
    _PROG = "<progress"  # <progress note=.../> is a live UI note, not prose

    def __init__(self) -> None:
        self._buf = ""
        self._in_think = False
        self._gap = False   # a progress tag was just removed
        self._last = ""     # last character emitted

    def _put(self, out, s: str) -> None:
        """Append visible text.  Where a progress tag was removed between
        two non-space characters, insert one space so the sentences either
        side are not glued (mirrors completion_check.strip_progress_tags).
        """
        if not s:
            return
        if self._gap:
            if not s[0].isspace() and self._last and not self._last.isspace():
                s = " " + s
            self._gap = False
        out.append(s)
        self._last = s[-1]

    @staticmethod
    def _tail_prefix_len(buf: str, cands) -> int:
        maxlen = max(len(c) for c in cands)
        for L in range(min(len(buf), maxlen), 0, -1):
            if any(c.startswith(buf[-L:]) for c in cands):
                return L
        return 0

    def feed(self, text: str) -> str:
        self._buf += text
        out = []
        while self._buf:
            if self._in_think:
                idx = self._buf.find(self._THINK_CLOSE)
                if idx != -1:
                    self._buf = self._buf[idx + len(self._THINK_CLOSE):]
                    self._in_think = False
                    continue
                keep = self._tail_prefix_len(self._buf, [self._THINK_CLOSE])
                self._buf = self._buf[len(self._buf) - keep:] if keep else ""
                break
            lt = self._buf.find("<")
            if lt == -1:
                self._put(out, self._buf); self._buf = ""; break
            if lt > 0:
                self._put(out, self._buf[:lt]); self._buf = self._buf[lt:]
            if self._buf.startswith(self._THINK_OPEN):
                self._buf = self._buf[len(self._THINK_OPEN):]
                self._in_think = True
                continue
            if self._buf.startswith(self._SA):
                gt = self._buf.find(">")
                if gt != -1:
                    self._buf = self._buf[gt + 1:]
                    continue
                break  # incomplete self_assessment tag — wait for more
            if self._buf.startswith(self._PROG):
                gt = self._buf.find(">")
                if gt != -1:
                    self._buf = self._buf[gt + 1:]
                    self._gap = True
                    continue
                break  # incomplete progress tag — wait for more
            if any(c.startswith(self._buf) for c in (self._THINK_OPEN, self._SA, self._PROG)):
                break  # buffered '<' could still become a tag
            self._put(out, "<"); self._buf = self._buf[1:]  # a real '<' (math/code)
        return "".join(out)

    def flush(self) -> str:
        """Emit any safe remainder at stream end.  An unclosed thinking
        block is dropped (never completed → never shown), and so is an
        unterminated self_assessment tag."""
        if self._in_think:
            self._buf = ""
            return ""
        out = self._buf
        self._buf = ""
        if out.startswith((self._SA, self._PROG)):
            return ""
        res = []
        self._put(res, out)
        return "".join(res)


class _IterationTally:
    """Relay listener that counts loop iterations by outcome.

    Registered for every CLI run, TTY or not, independently of the
    stdout sink.  ``iteration_completed`` is emitted for every loop
    iteration at any depth, which is the one record of a nested loop's
    per-iteration outcomes the CLI has: the run keeps no block_states
    (``storage=None``), and a container artifact's ``stages`` shows a
    nested loop as a single entry.
    """

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    async def send_json(self, event: dict) -> None:
        if event.get("type") != "iteration_completed":
            return
        status = event.get("status")
        if status == "passed":
            self.passed += 1
        elif status == "failed":
            self.failed += 1


def _render_artifact(artifact, tally: Optional[_IterationTally] = None) -> None:
    """Render a completed Artifact to the terminal.

    The verdict line has three forms, matching the GUI's done / partial
    / failed: a failed artifact with both passed and unfinished work
    (stages, or iterations seen on the event stream) is ``partial`` --
    amber, not red -- so a 90-of-100 loop reads as what it is.
    """
    from app.utils.run_outcome import classify_artifact_outcome, stage_tally
    print()
    outcome = classify_artifact_outcome(
        artifact,
        passed_iterations=tally.passed if tally else 0,
        failed_iterations=tally.failed if tally else 0,
    )
    if outcome == "done":
        print(_c("32", "✓ Task card complete"))
    elif outcome == "partial":
        print(_c("33", "◐ Task card partially complete"))
        stages = stage_tally(artifact.stages)
        if stages["total"]:
            print(_c("33", f"  {stages['passed']} of {stages['total']} stages passed"))
        if tally and (tally.passed or tally.failed):
            print(_c("33", f"  {tally.passed} of {tally.passed + tally.failed} "
                           f"iterations passed"))
    else:
        print(_c("31", "✗ Task card failed"))

    if artifact.summary:
        summary = _strip_meta_tags(artifact.summary)
        if summary:
            print("\n" + _c("1", "Summary:"))
            print(summary)

    if artifact.decisions:
        print("\n" + _c("1", "Decisions:"))
        for d in artifact.decisions:
            print(f"  • {d}")

    text_parts = [p for p in artifact.outputs if p.part_type == "text" and p.text]
    if text_parts:
        cleaned = [t for t in (_strip_meta_tags(p.text) for p in text_parts) if t]
        if cleaned:
            print("\n" + _c("1", "Outputs:"))
            for t in cleaned:
                print(t)

    file_parts = [p for p in artifact.outputs if p.part_type == "file" and p.file_uri]
    if file_parts:
        print("\n" + _c("1", "Files:"))
        for p in file_parts:
            print(f"  • {p.file_uri}")

    sa = getattr(artifact, "self_assessment", None)
    if sa:
        verdict = sa.get("objective_met", "unknown")
        color = {"true": "32", "partial": "33", "false": "31"}.get(verdict, "90")
        print("\n" + _c("1", "Self-assessment: ") + _c(color, verdict))
        if sa.get("rationale"):
            print(f"  {sa['rationale']}")

    meta = (f"{artifact.tool_calls} tool calls · {artifact.tokens} tokens · "
            f"{artifact.duration_ms} ms")
    print("\n" + _c("90", meta))


class _StdoutSink:
    """Duck-typed relay client that renders live executor events to stdout.

    ``task_run_stream_relay`` fans every event out to any registered object
    exposing ``async send_json(event)`` — the same contract a GUI WebSocket
    satisfies.  Registering one turns the existing event stream into a live
    terminal view without the relay or executor knowing a web client isn't
    on the other end.  Only the events worth surfacing interactively are
    rendered; the end-of-run artifact remains the authoritative summary.

    Event shapes are emitted by app/agents/task_executor.py:
      task_started   → block_name / block_id
      task_text_delta→ content   (live push sends raw deltas, not collapsed)
      task_tool_call → tool_name
      task_finished  → ok / error
    and by block_executor.py: iteration_started → index.
    """

    def __init__(self) -> None:
        self._mid_text = False  # True while a delta stream is open on the line
        self._filter = None     # per-task _DeltaFilter, reset on task_started

    def _break_text(self, end_task: bool = False) -> None:
        """End the open text line.  The per-task delta filter is flushed
        and discarded only when the task ends (``end_task``): a tool call
        mid-task must keep it, or every delta after the first tool call —
        including the trailing self_assessment tag — prints unfiltered."""
        if end_task and self._filter is not None:
            tail = self._filter.flush()
            if tail:
                sys.stdout.write(tail)
                self._mid_text = True
            self._filter = None
        if self._mid_text:
            print()
            self._mid_text = False

    async def send_json(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "task_started":
            self._break_text(end_task=True)
            label = event.get("block_name") or event.get("block_id") or "task"
            print(_c("36", f"  ▸ {label}"))
            self._filter = _DeltaFilter()
        elif etype == "task_text_delta":
            raw = event.get("content", "")
            visible = self._filter.feed(raw) if self._filter is not None else raw
            if visible:
                sys.stdout.write(visible)
                sys.stdout.flush()
                self._mid_text = True
        elif etype == "task_tool_call":
            self._break_text()
            print(_c("90", f"    ⚙ {event.get('tool_name') or 'tool'}"))
        elif etype == "task_finished":
            self._break_text(end_task=True)
            if not event.get("ok", True):
                print(_c("31", f"    ✗ {event.get('error', '')}"))
        elif etype == "iteration_started":
            self._break_text()
            idx = event.get("index")
            if idx is not None:
                print(_c("90", f"  ↻ iteration {idx}"))
        elif etype == "task_hold":
            # A tool is parked on the consent ledger.  Say so, and where the
            # request lives, so a blocked run is never mistaken for a hang:
            # the sweep run cli-695c6e36c9f8 waited four hours on a
            # ``git commit`` approval with nothing on the terminal.
            self._break_text()
            what = f"{event.get('tool') or 'tool'} {event.get('op') or ''}".strip()
            if event.get("state") == "answered":
                ans = (event.get("answer") or {}).get("decision") or "answered"
                print(_c("33", f"    ⏵ approval for {what}: {ans}"))
            else:
                print(_c("33", f"    ⏸ waiting for approval: {what}"))
                print(_c("90", f"      request {event.get('request_id') or '?'} "
                               f"(ledger: ~/.ziya/consents). Answer it in the GUI "
                               f"or stop the run; nothing here can approve it."))
        elif etype in ("ask_opened", "ask_answered"):
            # The human-in-the-loop Ask block — the same situation, one layer
            # up: the run is held on a question only a person can answer.
            self._break_text()
            if etype == "ask_opened":
                print(_c("33", f"    ⏸ waiting for an answer: "
                               f"{(event.get('question') or '')[:120]}"))
            else:
                print(_c("33", "    ⏵ answer received"))


def _iter_task_blocks(block, ancestors=()):
    """Yield ``(task_block, ancestor_scopes)`` for every ``task`` block in
    the tree, depth-first.  ``ancestor_scopes`` is the root→parent tuple of
    scopes above the yielded block (its own scope is NOT included)."""
    if getattr(block, "block_type", None) == "task":
        yield block, ancestors
    for child in (getattr(block, "body", None) or []):
        yield from _iter_task_blocks(child, ancestors + (getattr(block, "scope", None),))


def _warn_unauthorized_scopes(root_block, deck_scope=None, card_scope=None,
                              card_id=None, project_id=None) -> None:
    """Notice (not enforcement) for task blocks whose escalating scope is
    not signed-authorized.  Those will run at the default floor — shell
    grants dropped, write flags stripped — exactly as the GUI does.

    Uses the SAME key (``block.id``) and the SAME effective-scope merge
    (deck + card + ancestors + own — see
    ``block_executor.ExecutionContext.effective_scope``) that the executor
    enforces with: task_executor calls ``authorize_scope(block.id, scope)``
    on the merged scope, which is ``scope if is_scope_authorized(block.id,
    scope) else floor``.  So a block flagged here is exactly one the
    executor will down-scope — the notice cannot disagree with what
    actually runs.
    """
    from app.utils.scope_approvals import is_scope_authorized
    unauth = []
    for blk, ancestor_scopes in _iter_task_blocks(root_block):
        scope_chain = (deck_scope, card_scope) + ancestor_scopes + (blk.scope,)
        if not any(s is not None for s in scope_chain):
            continue
        try:
            if not is_scope_authorized(blk.id, *scope_chain):
                unauth.append(blk)
        except Exception as e:  # noqa: BLE001 — a check failure must not block the run
            logger.debug("scope auth check failed for block %s: %s", blk.id, e)
    if not unauth:
        return
    print(_c("33", "⚠ Un-approved escalation — these task blocks will run at "
                   "the default floor (no extra shell/write grants):"))
    for blk in unauth:
        print(_c("33", f"    • {blk.name or blk.id}  (block {blk.id})"))
    # Print the exact command.  A bare `ziya-approve` signs the SHELL-CONFIG
    # escalation in mcp_config.json, which is a different thing entirely; an
    # operator who follows a generic hint runs that, is asked to sign nine
    # unrelated commands, and the card still runs at the floor (2026-10-11).
    from app.config.scope_canonical import approve_command
    if card_id and project_id:
        print(_c("90", "  To sign these blocks (one confirmation):"))
        print(_c("90", "    " + approve_command(
            "--task", card_id, "--project", project_id, "--all")))
        print(_c("90", "  or one block at a time with --block <id>, or Approve "
                       "in the GUI deck. Plain `ziya-approve` with no flags "
                       "signs the shell-config escalation, not this card."))
    else:
        print(_c("90", "  Approve the card in the GUI deck, or sign it with "
                       f"`{approve_command('--task')} <card id> --project "
                       "<project id> --all` (plain `ziya-approve` signs the "
                       "shell config, not a card)."))


async def run_card(root: str, card_ref: str, stream: bool = True,
                   strict: Optional[bool] = None) -> int:
    """Resolve and execute a task card in-process.  Returns an exit code.

    Must be awaited inside ``_run_with_mcp`` so MCP servers are live for the
    duration of the run.  Environment/auth setup is the caller's job.
    """
    from app.agents.block_executor import (
        execute_block, ExecutionContext, BlockExecutionCancelled,
    )

    card, project_id = resolve_card(root, card_ref)
    if card is None:
        if project_id is None:
            print("No project registered for this directory — open it in the "
                  "Ziya GUI once to create task cards.", file=sys.stderr)
        else:
            print(_c("31", f"No task card matches '{card_ref}'."), file=sys.stderr)
            print("Run " + _c("36", "ziya task --list-cards") +
                  " to see available cards.", file=sys.stderr)
        return 1

    from app.storage.projects import ProjectStorage
    from app.utils.paths import get_ziya_home
    proj = ProjectStorage(get_ziya_home()).get(project_id)
    deck_scope = getattr(proj.settings, "taskScope", None) if proj else None

    run_id = f"cli-{uuid.uuid4().hex[:12]}"
    ctx = ExecutionContext(
        run_id=run_id,
        project_root=root,
        project_id=project_id,
        storage=None,  # no run persistence for a one-shot CLI run (v1)
        deck_scope=deck_scope, card_scope=card.scope,
        # A terminal is not an approval panel: nothing here renders a
        # consent prompt or answers one, so ``ask``-mode builtins (the git
        # tool) are withheld from every task and the model uses shell git.
        # Run cli-695c6e36c9f8 sat 4 h on an unanswerable ``git commit``.
        headless=True,
    )

    print(_c("36", f"▶ Running card '{card.name}' ({card.root.block_type})") +
          _c("90", f"  [{run_id}]"))

    # Environment check BEFORE the first model call: every skill, tool and
    # MCP server the card names (requires block + every scope).  A batch
    # host missing one is told now, not an hour in.  ``strict`` (CLI
    # --strict, or requires.strict on the card) makes it a refusal.
    from app.utils.task_card_preflight import run_preflight
    pre = run_preflight(card, project_id=project_id, project_root=root, strict=strict)
    if not pre.ok:
        head = "✖ Missing requirements — refusing to run:" if pre.refuse else \
               "⚠ Missing requirements — the card will run without them:"
        print(_c("31" if pre.refuse else "33", head), file=sys.stderr)
        for m in pre.messages():
            print(_c("31" if pre.refuse else "33", f"    • {m}"), file=sys.stderr)
        if pre.refuse:
            print(_c("90", "  Configure the missing items on this host, or run "
                           "without --strict to proceed anyway."), file=sys.stderr)
            return 3

    # (B) Surface un-approved escalations BEFORE running, so the operator
    # knows the card is about to run at the floor rather than discovering it
    # afterward.  Reporting only — the executor independently enforces.
    _warn_unauthorized_scopes(card.root, deck_scope=deck_scope, card_scope=card.scope,
                              card_id=card.id, project_id=project_id)

    # Relay listeners.  task_executor already pushes events because
    # ctx.run_id is set; the relay simply had no listener until now.
    #   - the iteration tally is always on: it is what lets the verdict
    #     line say "partial" for a nested loop (see _IterationTally);
    #   - (A) the live stdout sink only on a TTY -- piped output reads
    #     better as the clean end-of-run artifact than interleaved deltas.
    from app.agents import task_run_stream_relay as relay
    tally = _IterationTally()
    await relay.connect(run_id, tally)
    sink = None
    if stream and sys.stdout.isatty():
        sink = _StdoutSink()
        await relay.connect(run_id, sink)

    started = time.time()
    try:
        artifact = await execute_block(card.root, ctx)
    except BlockExecutionCancelled:
        print("\n" + _c("33", "Cancelled."), file=sys.stderr)
        return 130
    except Exception as e:  # noqa: BLE001 — surface any executor failure
        logger.exception("CLI card run failed")
        print("\n" + _c("31", f"Card run error: {e}"), file=sys.stderr)
        return 1
    finally:
        await relay.disconnect(run_id, tally)
        if sink is not None:
            await relay.disconnect(run_id, sink)

    _render_artifact(artifact, tally)
    logger.debug("CLI card run %s finished in %.1fs", run_id, time.time() - started)
    # Feed what the run established into probationary memory.  Awaited
    # (bounded): a one-shot CLI process would kill a background task.
    try:
        import asyncio
        from app.agents.run_memory_harvest import harvest_run_memories
        await asyncio.wait_for(harvest_run_memories(
            run_id=run_id, card=card, artifact=artifact,
            status="failed" if artifact.failed else "done",
            project_path=root,
        ), timeout=90)
    except Exception as e:  # noqa: BLE001 — never fail the run over memory
        logger.debug("CLI run harvest skipped: %s", e)
    return 1 if artifact.failed else 0
