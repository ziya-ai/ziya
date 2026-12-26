"""
Task executor — run a single Task block in an isolated sandbox.

Design invariant (see design/task-cards.md):
  A task's conversation never leaves its task.  The block's
  instructions become a fresh conversation with no parent
  history.  When the block completes, only an Artifact flows
  back — not the conversation transcript.

Scope handling:
  - tools: strict allowlist — non-listed MCP tools are not exposed
    to the model for this task.  Empty/None scope means "no
    restriction" (all available tools are exposed).
  - skills: loaded from SkillStorage and prepended to the system
    prompt in the same format delegate_manager uses.  Missing
    skills are recorded in the artifact's decisions but do not
    abort the run.
  - files: text contents are preloaded into the system prompt as
    fenced blocks.  This is advisory rather than strict — the
    model can still use file_read to reach other files.  Each
    file is capped at ~128 KB and total preloaded bytes at ~512
    KB to keep the context bounded.
"""

import asyncio
import logging
import os
import time
from contextlib import aclosing
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..models.task_card import Block, Artifact
from ..utils.run_time import now_ms

logger = logging.getLogger(__name__)


# Caps on preloaded file content.  Intentionally conservative —
# the goal is to seed the task with relevant code, not to ship
# the entire project into the prompt.
_MAX_FILE_BYTES = 128 * 1024
_MAX_TOTAL_FILE_BYTES = 512 * 1024


class TaskExecutorError(Exception):
    """Raised when a Task block cannot be executed."""


class TaskInfraError(TaskExecutorError):
    """A Task stopped because of an infrastructure fault.

    Subclasses TaskExecutorError so existing ``except`` clauses keep
    catching it unchanged.  Callers that want to treat an infra stop
    differently detect it via ``getattr(exc, "infra_kind", "")``
    rather than importing this class, so modules with no other reason
    to depend on this one do not acquire an import for it.
    """

    def __init__(self, message: str, infra_kind: str = "",
                 block_id: str = ""):
        super().__init__(message)
        # The task system's name for the fault, whichever vocabulary the
        # caller had it in (app/utils/fault_kinds.py).
        from ..utils.fault_kinds import canonical_kind
        self.infra_kind = canonical_kind(infra_kind)
        self.block_id = block_id


# Per-block wall-clock budget (``scope.time_budget_secs``).  At the deadline
# the model stream is cut off and ONE closing turn runs with every tool
# but ``emit_artifact`` withheld, so the task writes what it has instead of
# pulling more.  The closing turn gets a grace of 10% of the budget,
# clamped to [60 s, 300 s]; a block still streaming past that is recorded
# failed with signature ``time_budget_exceeded``.  Motivating run: a lane
# spent 2 h 20 min on one hypothesis query and ended "cause not
# identified" -- within its iteration budget the whole time, because the
# only ceiling was a count (chat 3f831376).
TIME_BUDGET_GRACE_FRACTION = 0.10
TIME_BUDGET_GRACE_MIN_S = 60
TIME_BUDGET_GRACE_MAX_S = 300
TIME_BUDGET_FAILURE_SIGNATURE = "time_budget_exceeded"
from app.utils.repeated_calls import (  # noqa: E402 -- next to the sibling signature
    FAILURE_SIGNATURE as _REPEAT_FAILURE_SIGNATURE, STOP_REASON as _REPEAT_STOP_REASON,
)
TIME_BUDGET_CLOSING_MESSAGE = (
    "[System: this task's time budget is exhausted. Stop querying. Tools "
    "other than emit_artifact are withheld for this final turn. Write your "
    "findings from what you already have: what was established, with its "
    "evidence; what was not; and what the next step would be. Then emit "
    "the required <self_assessment .../> tag, stating objective_met "
    "honestly.]"
)


# How long the budget machinery waits for a cancelled stream to unwind
# before abandoning it.  Run 5f83000a (2026-11-05): lanes under a 1,500 s
# budget ran 2–3.5 h because ``asyncio.wait_for`` cancels the in-flight
# ``__anext__`` and then WAITS for the cancellation to complete, and the
# provider's retry ladder on expired credentials swallowed it.  A deadline
# the bounded thing can extend is not a deadline; past this grace the task
# is left to finish on its own and the block proceeds without it.
TIME_BUDGET_ABANDON_SECS = 5.0


_HEARTBEAT_WRITER = None


def _heartbeat_writer():
    """The one thread that writes task heartbeats (see ``_heartbeat``)."""
    global _HEARTBEAT_WRITER
    if _HEARTBEAT_WRITER is None:
        from concurrent.futures import ThreadPoolExecutor
        _HEARTBEAT_WRITER = ThreadPoolExecutor(max_workers=1,
                                               thread_name_prefix="ziya-heartbeat")
    return _HEARTBEAT_WRITER


def time_budget_grace_secs(budget_secs: int) -> int:
    """Grace for the closing turn: 10% of the budget, clamped to [60, 300]."""
    return int(min(TIME_BUDGET_GRACE_MAX_S,
                   max(TIME_BUDGET_GRACE_MIN_S,
                       budget_secs * TIME_BUDGET_GRACE_FRACTION)))


class _aclosing_bounded:
    """``contextlib.aclosing`` whose ``aclose()`` cannot hang the deadline.

    After ``_pull_until`` abandons an in-flight ``__anext__``, the generator
    is still running: ``aclose()`` on it raises RuntimeError, and on a
    generator that did stop it may await a slow teardown.  Both are bounded
    here; whatever is left is logged and left behind.
    """

    def __init__(self, agen):
        self._agen = agen

    async def __aenter__(self):
        return self._agen

    async def __aexit__(self, *exc):
        try:
            await asyncio.wait_for(self._agen.aclose(), timeout=TIME_BUDGET_ABANDON_SECS)
        except (asyncio.TimeoutError, RuntimeError) as e:
            logger.warning(f"📋 TASK_EXEC: stream did not close within "
                           f"{TIME_BUDGET_ABANDON_SECS:.0f}s; abandoned ({type(e).__name__})")
        except Exception as e:  # noqa: BLE001 -- closing must not mask the block's result
            logger.debug(f"stream aclose raised: {e}")
        return False


def _read_launch_context(storage: Any, run_id: Optional[str]) -> str:
    """Best-effort read of a run's ``launch_context``; defaults interactive.

    A missing storage/run_id (unit tests, direct calls outside a run) or any
    read failure yields ``"interactive"`` — the safe default that preserves
    the long-standing clamp-and-continue behaviour and grants no escalation
    either way.  A read failure must never escalate a headless hold onto an
    interactive run or vice versa; when in doubt, behave as interactive.
    """
    if storage is None or not run_id:
        return "interactive"
    try:
        run = storage.get(run_id)
        return getattr(run, "launch_context", "interactive") or "interactive"
    except Exception as e:  # noqa: BLE001
        logger.debug("launch_context read failed: %s", e)
        return "interactive"


def enforce_unsigned_escalation_policy(
    launch_context: str, block_name: str, block_id: str,
) -> None:
    """Decide whether a run may CONTINUE after an unsigned escalation.

    Called only once ``authorize_scope`` has already floored the scope (an
    escalation was requested but no signed approval matched).  The floor is
    applied by the caller regardless; this decides continuation:

      * interactive — return (clamp-and-continue).  A user launched the run
        and the frontend launch gate surfaces the signing need; running at
        the floor is the acceptable, long-standing behaviour.
      * headless (scheduler cron/trigger) — raise ``TaskInfraError`` with
        ``infra_kind="scope_unsigned"``.  No one is watching to sign
        mid-run, so shipping a silently-neutered run nobody asked for is
        worse than stopping.  The kind is truthy but deliberately NOT in
        ``INFRA_ERROR_KINDS``, so the run is HELD (resumable once the card
        is signed out of band) but never auto-retried — a retry without a
        signature would only re-clamp and hold again.
    """
    if launch_context == "headless":
        raise TaskInfraError(
            f"Task {block_name!r} requests a scope escalation that is not "
            f"signed, and this run is headless (no interactive channel to "
            f"approve it mid-run). Sign the card with ziya-approve, then "
            f"resume the run.",
            infra_kind="scope_unsigned",
            block_id=block_id or "",
        )


def _validate_task_block(block: Block) -> None:
    """Structural validation for a Task block dispatch."""
    if block.block_type != "task":
        raise TaskExecutorError(
            f"execute_task_block requires block_type='task'; got '{block.block_type}'"
        )
    if not block.instructions or not block.instructions.strip():
        raise TaskExecutorError("Task block requires non-empty instructions.")


# Backwards-compat alias — call sites still referencing the Slice C
# name will keep working.
validate_root_for_slice_c = _validate_task_block


def _find_skill_by_name(storage, wanted: str):
    """Find a skill by any of its spellings (app.utils.skill_match).

    ``code_review`` (the catalog id the model is shown), ``Code Review``
    (the display name) and ``builtin-code-review`` (the storage id) are
    one skill; a discovered ``log-sweep`` answers to ``Log Sweep`` too.
    ``list()`` returns body-less records for discovered skills, so the
    match is re-fetched by its real id to load the prompt body.
    """
    from app.utils.skill_match import find_skill
    if not (wanted or "").strip():
        return None
    try:
        s = find_skill(wanted, storage.list())
        if s is None:
            return None
        # list() omits the body for discovered skills.
        return storage.get(s.id) if not getattr(s, "prompt", "") else s
    except Exception:  # noqa: BLE001 — a bad storage root must not abort
        return None


def _load_skill_prompts(
    project_id: Optional[str], skill_ids: List[str],
    project_root: Optional[str] = None,
) -> tuple[List[str], List[str]]:
    """Resolve a list of skill ids to their prompt bodies.

    Returns (prompts, warnings).  Warnings capture missing skills
    so the caller can surface them in the artifact's decisions.

    Resolution accepts EITHER a stored/discovered skill id OR the
    skill's human-readable ``name``.  File-discovered skills get a
    derived id (``{prefix}-{name}-{sha256[:12]}`` — see
    skill_discovery._stable_id) that a card author cannot know, so
    requiring the id would make ``.agents/skills`` skills effectively
    unreferenceable from a card.  Name matching is case-insensitive.

    ``project_root`` is the CODE workspace root.  It must be passed for
    file-discovered skills to resolve at all.  ``SkillStorage`` takes the
    project metadata dir and the code workspace root as SEPARATE
    arguments; project discovery of ``.agents/skills`` / ``.ziya/skills``
    / ``.claude/skills`` only runs when ``workspace_path`` is supplied.
    Omitting it (as this function originally did) made every
    file-discovered skill invisible to Task Card runs while remaining
    visible in the chat skills dialog, which passes it — see
    app/api/skills.py::get_skill_storage.
    """
    prompts: List[str] = []
    warnings: List[str] = []
    if not skill_ids or not project_id:
        if skill_ids and not project_id:
            warnings.append(
                "skills in scope but no project_id on ExecutionContext; skipped"
            )
        return prompts, warnings
    try:
        from app.storage.skills import SkillStorage
        from app.services.token_service import TokenService
        from app.utils.paths import get_project_dir
        # Stored skills live under the project metadata dir; file-discovered
        # skills are found by scanning ``workspace_path``.  One storage
        # handles both when given both roots.
        storage = SkillStorage(
            get_project_dir(project_id), TokenService(),
            workspace_path=project_root or None,
        )
        for sid in skill_ids:
            try:
                skill = storage.get(sid)
                if not skill:
                    skill = _find_skill_by_name(storage, sid)
            except (OSError, ValueError) as e:
                warnings.append(f"skill {sid!r} load error: {e}")
                continue
            if not skill:
                warnings.append(
                    f"skill {sid!r} not found in project (searched stored "
                    f"skills and discovery roots by id and by name)"
                )
                continue
            from app.utils.skill_resources import skill_activation_body
            prompts.append(
                f"[Active Skill: {skill.name}]\n{skill_activation_body(skill)}")
    except (ImportError, OSError, AttributeError) as e:
        warnings.append(f"SkillStorage unavailable: {e}")
    return prompts, warnings


def _preload_files(
    project_root: Optional[str], file_paths: List[str],
) -> tuple[str, List[str]]:
    """Read text contents of the named files and build a system-prompt
    block containing them.

    Returns (block_text, warnings).  An empty block_text means nothing
    was preloaded.  Warnings record missing/oversized/unreadable files.
    """
    warnings: List[str] = []
    if not file_paths:
        return "", warnings
    if not project_root:
        warnings.append(
            "files in scope but no project_root on ExecutionContext; skipped"
        )
        return "", warnings
    root = Path(project_root).resolve()
    parts: List[str] = ["The following files are available for this task:", ""]
    total_bytes = 0
    for rel in file_paths:
        target = (root / rel).resolve()
        # Reject paths that escape the project root via .. or symlinks.
        try:
            target.relative_to(root)
        except ValueError:
            warnings.append(f"file {rel!r} escapes project root; skipped")
            continue
        if not target.exists() or not target.is_file():
            warnings.append(f"file {rel!r} not found; skipped")
            continue
        try:
            raw = target.read_bytes()
        except OSError as e:
            warnings.append(f"file {rel!r} read error: {e}")
            continue
        if len(raw) > _MAX_FILE_BYTES:
            warnings.append(
                f"file {rel!r} exceeds {_MAX_FILE_BYTES}-byte cap; truncated"
            )
            raw = raw[:_MAX_FILE_BYTES]
        if total_bytes + len(raw) > _MAX_TOTAL_FILE_BYTES:
            warnings.append(
                f"file {rel!r} skipped; total preload cap "
                f"{_MAX_TOTAL_FILE_BYTES} bytes reached"
            )
            continue
        total_bytes += len(raw)
        try:
            text = raw.decode("utf-8", errors="replace")
        except UnicodeDecodeError:
            warnings.append(f"file {rel!r} not decodable as UTF-8; skipped")
            continue
        parts.append(f"### {rel}")
        parts.append("```")
        parts.append(text)
        parts.append("```")
        parts.append("")
    if total_bytes == 0:
        return "", warnings
    return "\n".join(parts), warnings


# Model-facing failure markers emitted by _process_result / the tool
# layer.  Kept module-level (not inlined in the loop) so the classifier
# can be unit-tested against the real strings observed in production
# logs without standing up the full streaming harness.  Extend this
# tuple when a new terminal failure prefix is introduced.
FAILURE_RESULT_MARKERS = (
    "POLICY BLOCK",
    "🚫 BLOCKED",
    "🚫 WRITE BLOCKED",
    "COMMAND FAILED",
    "Tool call refused",
    "Tool call blocked",
    "SECURITY VERIFICATION FAILED",
    "non-zero exit status",
)

# Fault kinds that mean "the infrastructure broke", not "the work failed".
# Module-level because they are matched against TWO different fields: a
# chunk whose ``type`` is one of these, and — the case that actually
# occurs — a chunk whose ``type`` is the flat string ``"error"`` with the
# kind carried in ``error_type``/``error`` instead (see
# _classify_and_handle_error and the StreamError branch in
# app/streaming_tool_executor.py, both of which emit that shape for an
# expired-credentials failure).
#
# Matching only on ``type`` left this set with no producer at all, so the
# infra-hold path was unreachable and every expired-credential stop was
# recorded as a failure of the card.  Reclassification then turned it
# into ``partial``, which reports the work as half-done rather than the
# environment as broken — and loses the resume position a hold keeps.
INFRA_ERROR_KINDS = (
    "transient_service_error",
    "throttling_error",
    "connection_error",
    "authentication_error",
)


def is_failure_result(result: object) -> bool:
    """Return True if a tool result's model-facing text denotes failure.

    Used by the run-level consecutive-failure breaker.  Non-string
    results (dicts, None) are treated as non-failures — a structured
    result that reached the model without a failure prefix is, by this
    heuristic, progress.  Matching is substring-based against
    ``FAILURE_RESULT_MARKERS`` because the underlying tools do not
    carry a machine-readable status field on the text channel.
    """
    if not isinstance(result, str):
        return False
    return any(marker in result for marker in FAILURE_RESULT_MARKERS)


def resolve_model_used(executor: Any) -> Dict[str, Any]:
    """Model facts a task block actually ran on.

    Emitted on ``task_started`` and recorded on the Artifact and each
    IterationSummary: a tier resolves per endpoint, and an inheriting
    block's model is only known here.  ``context_limit`` mirrors the
    effective_limit computation in StreamingToolExecutor._handle_usage_event
    so the recorded ceiling is the one context notices were measured against.

    Purely diagnostic: an executor missing any attribute yields None for
    that field rather than failing the run.
    """
    mc = getattr(executor, "model_config", None) or {}
    base_limit = mc.get("token_limit")
    model_id = getattr(executor, "model_id", None)
    return {
        "model": mc.get("name"),
        "model_id": str(model_id) if model_id else None,
        "endpoint": getattr(executor, "endpoint", None),
        "context_limit": (
            mc.get("extended_context_limit", base_limit)
            if mc.get("supports_extended_context") else base_limit
        ),
    }


async def execute_task_block(
    block: Block,
    project_root: Optional[str] = None,
    project_id: Optional[str] = None,
    run_id: Optional[str] = None,
    *,
    pre_authorized_shell_commands: Optional[List[str]] = None,
    pre_authorized_writable: Optional[List[dict]] = None,
    headless: bool = False,
) -> Artifact:
    """Execute a single Task block in a sandboxed model invocation.

    Returns an Artifact summarizing the run.

    When ``run_id`` is provided, live-observation events
    (``task_started``, ``task_text_delta``, ``task_tool_call``,
    ``task_finished``) are pushed to the task-run relay's replay buffer.

    The two ``pre_authorized_*`` arguments carry grants that a CALLER has
    already authorized against the signed ledger under a key this function
    cannot check — today, a file task's ``allow`` block, keyed
    ``cli:<realpath>#<name>`` (see ``app/agents/task_call.py``).  They are
    unioned into the grants below and deliberately bypass
    ``authorize_scope``, which hashes a scope against the BLOCK's id: a
    synthetic block created for a call has no approval record and never
    could, so routing an approved file task through that gate would floor
    it.  Passing these is a privileged act; the only caller is
    ``block_executor._run_callee``, immediately after the CLI-ledger check.
    """
    logger.info(f"📋 TASK_EXEC: entering execute_task_block for {block.name!r}")
    _validate_task_block(block)

    # Lazy import — these modules have heavy deps
    from ..streaming_tool_executor import StreamingToolExecutor
    from ..agents.models import ModelManager
    from langchain_core.messages import SystemMessage, HumanMessage, AIMessage

    # Best-effort relay emitter.  No-op when run_id is unset (e.g. in
    # unit tests or direct calls outside a run).
    async def _emit(evt: Dict) -> None:
        if not run_id:
            return
        try:
            from . import task_run_stream_relay as _relay
            await _relay.safe_push(run_id, evt)
        except Exception as e:  # noqa: BLE001
            logger.debug("Stream relay push failed: %s", e)

    # Heartbeat sink — persists "alive right now" plus a short
    # progress note onto the run file so REST pollers (the inline
    # tile between WS events, agents inspecting the run) can
    # distinguish "slow but alive" from "hung" and see what the
    # task is currently doing.  Throttling lives inside
    # record_activity so per-token deltas don't become disk writes.
    _hb_storage = None
    if run_id and project_id:
        try:
            from ..storage.task_runs import TaskRunStorage
            from ..utils.paths import get_project_dir
            _hb_storage = TaskRunStorage(get_project_dir(project_id))
        except Exception as e:  # noqa: BLE001
            logger.debug("Heartbeat storage unavailable: %s", e)

    def _heartbeat(
        note: Optional[str] = None, source: Optional[str] = None,
    ) -> None:
        if _hb_storage is None or not run_id:
            return
        # The throttle record_activity applies first, without a thread hop:
        # a note-less beat inside the interval writes nothing.
        import time as _time
        _last = getattr(_hb_storage, "_last_activity_write", {}).get(run_id, 0.0)
        if note is None and _time.time() - _last < 5.0:
            return

        def _write() -> None:
            try:
                # ``source`` reaches the durable progress trail so the UI can
                # tell a model-authored phase note from a tool-derived line
                # after the fact, not only live on the WS stream.
                _hb_storage.record_activity(run_id, note=note, source=source)
            except Exception as e:  # noqa: BLE001
                logger.debug("Heartbeat write failed: %s", e)

        # Off the loop: the write reads, validates and rewrites the whole
        # run record (stall reports of December 2026 had the loop here).
        # One writer thread per process keeps the beats in order.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            _write()
            return
        _heartbeat_writer().submit(_write)

    # Model-authored progress notes: incremental scanner for
    # <progress note="..."/> tags in the streamed text.  Feeds the
    # same task_progress / record_activity channel as the
    # tool-derived notes; model notes are semantically richer so a
    # later note simply overwrites an earlier one (last-write-wins).
    try:
        from app.utils.completion_check import ProgressTagScanner
        _progress_scanner = ProgressTagScanner()
    except Exception as e:  # noqa: BLE001
        logger.debug("Progress scanner unavailable: %s", e)
        _progress_scanner = None

    scope = block.scope or None
    # ── Task-scope authorization gate (ASR F-001, design doc §4.2) ──────────
    # Before any privilege-bearing grant (shell_commands / writable paths) is
    # activated below, route the scope through the signed approval chokepoint.
    # An escalating scope with no matching signed approval is replaced by a
    # floor-only view (shell_commands dropped, write flags stripped) so the task
    # still runs, just un-escalated. A non-escalating scope passes through
    # unchanged. This is surface-agnostic: the CLI path (apply_task_permissions)
    # consults the same store. The agent cannot mint an approval (root key).
    if scope is not None:
        from app.utils.scope_approvals import authorize_scope
        _authz = authorize_scope(block.id, scope)
        if _authz is not scope:
            # authorize_scope returns the SAME object when the scope is
            # authorized or carries no escalation, and a NEW floored view
            # only for an unsigned escalation — so identity-difference here
            # means "a real escalation was requested and is unsigned".
            # Whether the run may then RUN clamped depends on how it was
            # launched: an interactive run clamps-and-continues (the gate
            # surfaces signing), a headless run holds rather than shipping
            # a neutered run silently.  See enforce_unsigned_escalation_policy.
            enforce_unsigned_escalation_policy(
                _read_launch_context(_hb_storage, run_id),
                block.name or "", block.id or "",
            )
            logger.warning(
                f"🔒 TASK_EXEC: scope escalation for block {block.id!r} "
                f"({block.name!r}) is not authorized — running at default floor"
            )
        scope = _authz
    scope_paths = (scope.paths if scope else []) or []
    scope_tools = set((scope.tools if scope else []) or [])
    scope_skills = (scope.skills if scope else []) or []
    scope_cwd = (scope.cwd if scope else None)
    scope_model_tier = (getattr(scope, "model_tier", None) if scope else None)
    scope_model_name = (getattr(scope, "model_name", None) if scope else None)
    scope_model_id_override = (getattr(scope, "model_id_override", None) if scope else None)
    scope_model_endpoint = (getattr(scope, "model_endpoint", None) if scope else None)
    scope_service_tier = (getattr(scope, "service_tier", None) if scope else None)

    # Resolve an effective project root for this task.  ``scope.cwd``
    # is interpreted relative to the caller's project_root and must
    # stay inside it; on violation we fall back and record a warning.
    effective_root = project_root
    cwd_warning: Optional[str] = None
    if scope_cwd and project_root:
        try:
            base = Path(project_root).resolve()
            cand = (base / scope_cwd).resolve()
            cand.relative_to(base)
            if not cand.exists() or not cand.is_dir():
                cwd_warning = (
                    f"cwd {scope_cwd!r} not found or not a directory; "
                    f"falling back to project root"
                )
            else:
                effective_root = str(cand)
        except ValueError:
            cwd_warning = (
                f"cwd {scope_cwd!r} escapes project root; "
                f"falling back to project root"
            )

    # Files to preload: any path entry with ``context=True``.  File
    # entries are added directly.  Directory entries are expanded to
    # every regular file under the subtree at task-launch time so the
    # saved scope can stay compact (one entry per granted dir) while
    # the executor still preloads each file.  We skip hidden / ignored
    # paths (``.git``, ``__pycache__``, ``node_modules``) and bound
    # the expansion at 200 files per directory grant to keep runaway
    # subtrees from blowing the prompt budget — anything beyond that
    # logs a warning and is truncated.
    _DIR_CONTEXT_FILE_LIMIT = 200
    _DIR_CONTEXT_SKIP = {
        '.git', '.hg', '.svn', '__pycache__', 'node_modules',
        '.venv', 'venv', '.tox', '.pytest_cache', '.mypy_cache',
        '.ziya',
    }
    preload_files: List[str] = []
    for entry in scope_paths:
        if not getattr(entry, "context", False):
            continue
        p = getattr(entry, "path", None)
        if not p:
            continue
        if not getattr(entry, "is_dir", False):
            if p not in preload_files:
                preload_files.append(p)
            continue
        # Directory: expand to every regular file underneath.
        abs_dir = os.path.join(project_root, p) if not os.path.isabs(p) else p
        if not os.path.isdir(abs_dir):
            logger.warning(f"📋 TASK_EXEC: dir-context entry {p!r} not a directory, skipping")
            continue
        added = 0
        truncated = False
        for root, dirs, files in os.walk(abs_dir):
            dirs[:] = [d for d in dirs if d not in _DIR_CONTEXT_SKIP and not d.startswith('.')]
            for fname in files:
                if fname.startswith('.'):
                    continue
                if added >= _DIR_CONTEXT_FILE_LIMIT:
                    truncated = True
                    break
                full = os.path.join(root, fname)
                rel = os.path.relpath(full, project_root)
                if rel not in preload_files:
                    preload_files.append(rel)
                    added += 1
            if truncated:
                break
        logger.info(
            f"📋 TASK_EXEC: dir-context {p!r} expanded to {added} files"
            + (" (truncated)" if truncated else "")
        )

    start_time = time.time()
    # Resource accounting (app/utils/run_resources.py): tool-side CPU is
    # the children's rusage delta over the task body; files the model
    # names to the write tool are sized when the task ends.
    from app.utils.run_resources import cpu_children_ms, WriteTracker
    _cpu_start_ms = cpu_children_ms()
    _write_tracker = WriteTracker()
    tokens_used = 0
    # Baseline for token accounting.  GlobalUsageTracker is keyed by
    # conversation_id, and every task in a run shares one
    # (conversation_id=run_id below), so the tracker's list for this key
    # ALREADY holds the earlier tasks' records.  Summing it outright
    # would attribute the whole run's spend to each task and grow
    # quadratically across a loop; we therefore record the current
    # length and count only records appended past it.
    #
    # Length, not a timestamp: record_usage stamps its own time, so a
    # length watermark is the only index that cannot be perturbed by
    # clock skew or two tasks landing in the same millisecond.
    _usage_baseline = 0
    try:
        if run_id:
            from app.streaming_tool_executor import get_global_usage_tracker
            _usage_baseline = len(
                get_global_usage_tracker().get_conversation_usages(run_id)
            )
    except Exception as e:  # noqa: BLE001 — metrics must never break a run
        logger.debug("Usage baseline unavailable: %s", e)
    tool_call_count = 0
    # tool_id -> server time the call started, from the executor's
    # ``tool_start`` chunk.  Lets ``task_tool_call`` report a duration.
    _tool_started_at: dict = {}
    collected_text: List[str] = []
    # Tracks whether any text has arrived since the most recent tool call.
    # False at end of stream means the response stopped at a tool boundary
    # — see the truncated_summary guard below.
    _text_since_last_tool = False
    # Set when the turn loop ended the stream because one call kept
    # returning results it had already returned (app/utils/repeated_calls.py).
    # Filled in place (it is written from the nested stream wrappers too).
    _repeat_stop: Dict[str, Any] = {}
    decisions: List[str] = []
    # Run-level consecutive-failure breaker.  The per-call breakers in
    # MCPManager.call_tool (turn ceiling, repetitive-call) do NOT protect
    # the shell path: the shell server is workspace-scoped and returns
    # before those guards run, and the model can evade repetition
    # detection by varying arguments (e.g. `git add`, `git apply`,
    # `git commit …`).  Without a backstop the run loops until the model
    # happens to stop, leaving the card stuck "running" indefinitely.
    # Count consecutive failing tool results; reset on any success; abort
    # the run once the streak crosses the threshold.
    try:
        _consecutive_fail_limit = int(os.environ.get("ZIYA_TASK_MAX_CONSECUTIVE_TOOL_FAILURES", "12"))
    except (TypeError, ValueError):
        _consecutive_fail_limit = 12
    _consecutive_tool_failures = 0

    # Build the sandboxed conversation.
    # Only the task's instructions; no parent transcript, no prior chat.
    system_parts: List[str] = [
        "You are executing an isolated task. Your conversation is a "
        "sandbox: it will not be shown to the caller. Only the final "
        "artifact you return flows back. Focus on producing a clean, "
        "concise result."
    ]

    # Inject the unified Session Context + effective-permissions block.
    # Without this the agent has no way to know what its cwd is or
    # which paths it's allowed to write; without it agents fall back
    # to workaround paths instead of using their writable grant.
    try:
        from app.utils.session_context_prompt import build_session_context_section
        ctx_block = build_session_context_section(
            project_root=effective_root,
            task_scope=scope,
            cwd=effective_root,
        )
        if ctx_block:
            system_parts.append(ctx_block)
    except Exception as e:
        logger.warning(f"📋 TASK_EXEC: session_context_prompt failed (non-fatal): {e}")

    # Require a structured self-assessment at the end of the
    # response.  Cheap, conscious-evaluation step that catches
    # tasks which streamed cleanly but abandoned their stated goal
    # mid-run.
    try:
        from app.utils.completion_check import (
            SELF_ASSESSMENT_INSTRUCTION, PROGRESS_INSTRUCTION,
        )
        system_parts.append(SELF_ASSESSMENT_INSTRUCTION)
        system_parts.append(PROGRESS_INSTRUCTION)
    except Exception as e:
        logger.warning(f"📋 TASK_EXEC: self_assessment instruction inject failed (non-fatal): {e}")

    # Teach the agent about artifact emission.  Phrased conditionally
    # ("if an emit_artifact tool is available") because tool exposure
    # is still subject to the scope's tools allowlist.
    try:
        from app.utils.task_artifacts import EMIT_ARTIFACT_INSTRUCTION
        system_parts.append(EMIT_ARTIFACT_INSTRUCTION)
    except Exception as e:
        logger.warning(f"📋 TASK_EXEC: emit_artifact instruction inject failed (non-fatal): {e}")

    if cwd_warning:
        decisions.append(f"scope: {cwd_warning}")
        logger.warning(f"📋 TASK_EXEC: {block.name!r}: {cwd_warning}")

    # Skills: resolve ids to prompt bodies and prepend to system.
    # ``effective_root`` is the code workspace root — required for
    # file-discovered skills (.agents/skills, .ziya/skills, …) to resolve.
    # Off the event loop: constructing SkillStorage scans every skill root
    # and tokenizes every SKILL.md body, which held the loop for seconds.
    skill_prompts, skill_warnings = await asyncio.to_thread(
        _load_skill_prompts,
        project_id, scope_skills, project_root=effective_root,
    )
    for p in skill_prompts:
        system_parts.append(p)
    for w in skill_warnings:
        decisions.append(f"scope: {w}")
        logger.warning(f"📋 TASK_EXEC: {block.name!r}: {w}")

    # Files: preload contents into the system prompt (advisory —
    # file_read remains available for anything not in the list).
    file_block, file_warnings = _preload_files(effective_root, preload_files)
    if file_block:
        system_parts.append(file_block)
    for w in file_warnings:
        decisions.append(f"scope: {w}")
        logger.warning(f"📋 TASK_EXEC: {block.name!r}: {w}")

    # Advertise the run-scoped blackboard (granted further below, where
    # the path grants are assembled).  Announced here because
    # ``system_parts`` is sealed into the SystemMessage a few lines down.
    if run_id and project_root:
        _bb = os.path.join(project_root, ".ziya", "task-runs", run_id)
        system_parts.append(
            "SHARED RUN SCRATCHPAD\n"
            f"You may read and write files under: {_bb}\n\n"
            "Every task in this run shares this directory and it "
            "persists for the whole run.  It is the ONLY way to hand "
            "STRUCTURED state to a later task: your conversation is "
            "discarded when you finish, and your summary is prose a "
            "later task cannot verify.\n\n"
            "Record facts a later task would otherwise re-derive — a "
            "mutable backlog with per-item status, a verified build "
            "hash, what you have already confirmed and how.  BEFORE "
            "re-deriving anything expensive, read here first: an "
            "earlier task may have already established it."
        )

    # Parallel fan-out ownership.  Read from the iteration context the
    # block executor stamps, so it reaches every Task inside a parallel
    # loop body, however deeply nested, without any card having to ask.
    try:
        from app.context import get_task_iteration_context as _gtic
        from app.utils.fanout_notice import fanout_ownership_notice
        _notice = fanout_ownership_notice((_gtic() or {}).get("fanout"))
        if _notice:
            system_parts.append(_notice)
    except Exception as e:
        logger.warning(f"📋 TASK_EXEC: fan-out ownership notice failed (non-fatal): {e}")

    # Output contract (design/typed-findings.md): bind the task's declared
    # outputs to the run's pinned schemas and tell the model what they
    # are.  The section is generated from the schema, so the instruction
    # and the emit-time check cannot disagree.
    from app.utils.output_contracts import (
        ContractError, contracts_for_block, correction_message,
        ledger_claim_lookup, missing_required, required_outputs_section,
    )
    try:
        contracts = contracts_for_block(block, project_root=project_root)
    except ContractError as e:
        raise TaskExecutorError(f"Task {block.name!r} output contract: {e}") from None
    if contracts:
        system_parts.append(required_outputs_section(contracts))

    messages = [
        SystemMessage(content="\n\n".join(system_parts)),
        HumanMessage(content=block.instructions),
    ]

    # Resolve AWS profile/region from ModelManager state
    state = ModelManager.get_state()
    region = state.get("aws_region", "us-east-1")
    profile = state.get("aws_profile", "default")

    # Per-task model override: a Task block's scope can name a portable
    # tier (preferred) or a specific model/endpoint to run on, letting a
    # decomposed task run cheaper/faster than the top-level conversation
    # (or, for scoped power users, on a specific model). model_id_override
    # wins over model_name if both are set; either wins over model_tier.
    # A scheduled run routed to the cheapest live provider
    # (app/utils/schedule_routing.py): a task that names no provider or
    # exact model of its own runs there, on its tier or that provider's
    # default model.
    if not (scope_model_endpoint or scope_model_name or scope_model_id_override):
        from app.utils.schedule_routing import default_model, routed_endpoint
        _routed = routed_endpoint()
        if _routed:
            scope_model_endpoint = _routed
            if not scope_model_tier:
                scope_model_name = default_model(_routed)
            decisions.append(f"schedule routing: endpoint = {_routed!r}")
    _model_override = scope_model_id_override or scope_model_name or scope_model_tier
    if _model_override:
        decisions.append(f"scope: model override = {_model_override!r}")
    # Off the event loop: the first executor for a model builds its Bedrock
    # client (boto3 session, STS identity call with sleeping retries).
    executor = await asyncio.to_thread(
        StreamingToolExecutor,
        profile_name=profile, region=region,
        model_id=scope_model_id_override,
        model_override=(scope_model_name or scope_model_tier) if not scope_model_id_override else None,
        endpoint_override=scope_model_endpoint,
    )
    # Resolved model facts for this task (see resolve_model_used).
    model_used = resolve_model_used(executor)

    # Resolve which tools this task may call.  We do NOT filter here and
    # hand the result to the executor: ``stream_with_tools`` re-derives its
    # tool list from ``create_secure_mcp_tools()`` internally and ignores the
    # ``tools`` argument entirely, so a caller-side filter was dead code —
    # every task ran with the full tool set while ``_format_tools_section``
    # told the model "all other tools are filtered out of this run".  Pass
    # the NAMES via ``tool_allowlist`` so enforcement happens where the list
    # is actually built.  The always-available floor (emit_artifact,
    # render_diagram, beads) is unioned in by the shared resolver.
    #
    # A run with no human on it (``headless`` from the CLI runner, or a
    # scheduler fire recorded as ``launch_context="headless"``) also
    # WITHHOLDS every builtin that would park a call in the consent ledger
    # waiting for an answer nobody can give — see
    # task_tool_floor.unattended_denied_tools.  Applied to ``tools`` here
    # (so the prompt's tool list agrees) and sent as ``tool_denylist`` to
    # the executor (where the payload is built).  An explicit scope grant
    # does not override it: the grant names a tool, not an approver.
    tools: List = []
    tool_denylist: List[str] = []
    _unattended = headless or (
        _read_launch_context(_hb_storage, run_id) == "headless"
    )
    try:
        from ..mcp.enhanced_tools import create_secure_mcp_tools
        from app.utils.task_tool_floor import (
            filter_tools_by_scope, unmatched_scope_tools,
            unattended_denied_tools,
        )
        all_tools = create_secure_mcp_tools()
        # Project tool modes add enableable tools the registry omits: this
        # project's ``toolModes: {git: gated}`` is how the git builtin exists
        # at all.  The executor applies the same step before its own filter,
        # so computing the denial from the bare registry missed git entirely
        # (run cli-3e094857dc39 parked on ``git commit`` with an empty
        # denylist).  The executor recomputes under ``unattended`` too; this
        # keeps the decisions note and the prompt's tool list accurate.
        try:
            from app.utils.project_tool_modes import apply_to_tools as _apply_modes
            from ..mcp.enhanced_tools import DirectMCPTool as _Direct
            all_tools, _, _ = _apply_modes(all_tools, effective_root, wrap=_Direct)
        except Exception as e:  # noqa: BLE001
            logger.debug("project tool modes not applied in task executor: %s", e)
        if _unattended:
            tool_denylist = unattended_denied_tools(all_tools, effective_root)
            if tool_denylist:
                all_tools = [t for t in all_tools
                             if getattr(t, "name", "") not in tool_denylist]
                decisions.append(
                    f"headless run: tools needing approval withheld: "
                    f"{sorted(tool_denylist)}"
                )
                logger.info(
                    f"📋 TASK_EXEC: {block.name!r} headless — withheld "
                    f"{sorted(tool_denylist)} (consent would never be answered)"
                )
        tools = filter_tools_by_scope(all_tools, scope_tools)
        if scope_tools:
            missing = unmatched_scope_tools(all_tools, scope_tools)
            if missing:
                decisions.append(
                    f"scope: tools requested but unavailable: {missing}"
                )
    except (ImportError, OSError, RuntimeError) as e:
        logger.warning(f"Task executor: MCP tool load failed, proceeding without: {e}")
    logger.info(
        f"📋 TASK_EXEC: {block.name!r} tools_ready ({len(tools)} tools) — "
        f"starting stream via model={model_used['model']!r} "
        f"({model_used['endpoint']}, limit={model_used['context_limit']})"
    )

    # Activate the task-scoped writable allowlist for the duration of
    # the stream.  Tools (notably file_write) consult
    # ``get_task_writable_paths`` to decide whether to allow writes
    # that would otherwise be denied by the base WritePolicy.  The
    # list is built from any ``paths`` entry with ``write=True`` —
    # both files and directories.
    from app.context import (
        set_task_writable_paths, reset_task_writable_paths,
        set_task_readable_paths, reset_task_readable_paths,
        set_task_shell_commands, reset_task_shell_commands,
        get_task_iteration_context,
        set_usage_attribution, reset_usage_attribution,
    )
    writable_grant: List[dict] = []
    readable_grant: List[dict] = []
    for entry in scope_paths:
        path = getattr(entry, "path", None)
        if not path:
            continue
        is_dir = bool(getattr(entry, "is_dir", False))
        if getattr(entry, "write", False):
            writable_grant.append({"path": path, "is_dir": is_dir})
        # ``write`` implies ``read``: a task that can overwrite a file
        # ought to be able to read it back.  We OR the two flags here.
        if getattr(entry, "read", False) or getattr(entry, "write", False):
            readable_grant.append({"path": path, "is_dir": is_dir})
    # Caller-authorized writable grants.  Appended, not merged by path:
    # these are fnmatch ``{"pattern": …}`` entries (a file task's
    # ``write_patterns``), a shape ``ScopeEntry`` cannot express, which
    # ``_task_scope_grants_write`` matches against the project-relative
    # path and its basename.
    for entry in (pre_authorized_writable or []):
        if entry:
            writable_grant.append(dict(entry))
    # Run-scoped blackboard.  Appended BEFORE the set_task_*_paths calls
    # below, since those snapshot the lists into ContextVars.
    #
    # Exists because a task's only inbound channel is its predecessor's
    # summary string, which is lossy and unverifiable.  Observed
    # consequence: in a four-iteration fix loop, iterations 2 and 3 each
    # opened by re-deriving deployment state from scratch — re-reading
    # the bundle hash, re-comparing mtimes — because the upstream report
    # carried no facts they could check.  A durable place to write
    # "deployed hash = X, backlog item 3 VERIFIED" makes that a read.
    #
    # A granted PATH rather than a new tool: file_read / file_write /
    # the shell already work, and file_write creates missing parents.
    # Nothing is automatic — a card must instruct its tasks to use it,
    # so state crosses task boundaries only when the card says so.
    blackboard_dir = None
    if run_id and project_root:
        blackboard_dir = os.path.join(
            project_root, ".ziya", "task-runs", run_id,
        )
        writable_grant.append({"path": blackboard_dir, "is_dir": True})
        readable_grant.append({"path": blackboard_dir, "is_dir": True})
        # The run's cache (``$ZIYA_CACHE_DIR``) is under the CARD root, as
        # the ledger and datasets are (evidence.scope.cache_envelope).  With
        # a scope ``cwd`` that is outside the tools' workspace, where the
        # base write policy does not reach, so it is granted like the
        # scratchpad.  Same owner path cache_envelope computes for the run.
        from app.utils.evidence.scope import cache_owner as _cache_owner
        _run_cache = os.path.join(
            os.path.realpath(project_root), ".ziya", "cache",
            *_cache_owner({"run_id": run_id})[1].split("/"),
        )
        writable_grant.append({"path": _run_cache, "is_dir": True})
        readable_grant.append({"path": _run_cache, "is_dir": True})
    scope_token = set_task_writable_paths(writable_grant or None)
    read_token = set_task_readable_paths(readable_grant or None)
    # Cost-ledger attribution: rows written during this task body carry
    # source=task plus run/block ids (app/cost/meter.py), and the id of the
    # conversation the run was launched from.  The stream below uses run_id
    # as its conversation_id (a stand-in the context tools need), so
    # without this the ledger filed every run under an id no chat has and
    # the Info tab of a conversation whose only spend was a run read "no
    # usage recorded".  See app/utils/conversation_cost.py.
    _source_conversation_id = None
    if _hb_storage is not None and run_id:
        try:
            _source_conversation_id = getattr(
                _hb_storage.get(run_id), "source_conversation_id", None,
            )
        except Exception as e:  # noqa: BLE001 - attribution is best effort
            logger.debug("source_conversation_id read failed: %s", e)
    usage_attr_token = set_usage_attribution(
        {"source": "task", "run_id": run_id, "block_id": block.id,
         "conversation_id": _source_conversation_id}
    )
    # Evidence ledger (design/evidence-ledger.md, Task Card integration):
    # claims recorded by this task go to the CARD's project ledger even
    # when scope.cwd made a subdirectory the tools' workspace, and the
    # artifact lists them below.  The same usage attribution above
    # stamps run/block ids on their provenance.
    from app.context import set_ledger_root, reset_ledger_root
    ledger_root_token = set_ledger_root(project_root)
    ledger_since = time.time()
    # Per-task shell command grants (Slice B).  Stored on the scope as
    # a list of strings; bare strings are literal first-token grants,
    # ``re:`` prefix turns the rest into a regex against the full
    # command line.  Consulted by ShellWriteChecker only when the base
    # policy would otherwise block — see app/mcp_servers/write_policy.py.
    shell_commands_grant = list(getattr(scope, "shell_commands", []) or [])
    for cmd in (pre_authorized_shell_commands or []):
        if cmd and cmd not in shell_commands_grant:
            shell_commands_grant.append(cmd)
    shell_token = set_task_shell_commands(shell_commands_grant or None)
    # Shell timeout grant.  Set unconditionally (None when unspecified)
    # so the reset in the finally below always has a valid token — the
    # same discipline the path and command grants follow.
    from ..context import (
        set_task_shell_timeout, reset_task_shell_timeout,
    )
    shell_timeout_token = set_task_shell_timeout(
        getattr(scope, "shell_timeout_secs", None)
    )
    # Per-task Bedrock service tier.  The run root sets the default for
    # every call in the run (block_executor.execute_block); a task's
    # scope may pin this one task differently.  "default" means the
    # standard tier, which providers express by sending no tier at all
    # — so it becomes None here, not the string.  Only set when the
    # scope asks, so an unscoped task inherits the run-level value.
    from ..context import set_task_service_tier, reset_task_service_tier
    service_tier_token = None
    if scope_service_tier:
        _tier_value = None if scope_service_tier == "default" else scope_service_tier
        service_tier_token = set_task_service_tier(_tier_value)
        decisions.append(f"scope: service tier = {scope_service_tier!r}")
        logger.info(
            f"📋 TASK_EXEC: {block.name!r} service tier pinned to "
            f"{scope_service_tier!r} (run default overridden)"
        )
    # Open the output-artifact collector for this task, alongside the
    # permission grants and reset in the same ``finally``.  The
    # emit_artifact builtin appends ArtifactPart-shaped dicts here;
    # they are drained into ``Artifact.outputs`` below.  Rendered
    # blobs persist under the run's artifacts dir when the run is
    # known (encryption-aware — see app/utils/task_artifacts.py).
    from app.utils.task_artifacts import (
        start_artifact_collection, finish_artifact_collection, collected_parts,
    )
    _artifacts_dir = None
    if project_id and run_id:
        try:
            from app.utils.paths import get_project_dir
            _artifacts_dir = str(
                get_project_dir(project_id) / "task_runs" / run_id / "artifacts"
            )
        except Exception as e:  # noqa: BLE001 — blob persistence is optional
            logger.warning(f"📋 TASK_EXEC: artifacts dir resolution failed: {e}")
    from app.context import get_evidence_namespace
    artifact_token = start_artifact_collection(
        block_id=block.id, artifacts_dir=_artifacts_dir, run_id=run_id,
        # A contracted part is validated before it is recorded; claim
        # references in it resolve against the card's project ledger.
        contracts=contracts,
        claim_lookup=(ledger_claim_lookup(project_root, get_evidence_namespace())
                      if contracts else None),
    )
    emitted_outputs: List[dict] = []
    if writable_grant:
        logger.info(
            f"📋 TASK_EXEC: {block.name!r} writable_grant={writable_grant!r}"
        )
    if readable_grant:
        logger.info(
            f"📋 TASK_EXEC: {block.name!r} readable_grant={readable_grant!r}"
        )
    if shell_commands_grant:
        logger.info(
            f"📋 TASK_EXEC: {block.name!r} shell_commands_grant={shell_commands_grant!r}"
        )

    # When this task is the body of a Repeat/Until iteration, the
    # parent block_executor stamps an iteration context so streaming
    # deltas can be attributed to the iteration owner's block_id.
    # The frontend reducer routes events to iteration buckets by
    # block_id; emitting the inner task's own id would land every
    # iteration's output in a phantom bucket and collapse them into
    # a single "Iteration 0".  ``task_started`` / ``task_finished``
    # keep the inner block id (they describe the task itself); only
    # the per-iteration deltas are re-tagged.
    iter_ctx = get_task_iteration_context()
    delta_block_id = (
        iter_ctx["block_id"] if iter_ctx and iter_ctx.get("block_id") else block.id
    )
    # Iteration ordinal for those same deltas.  A parallel Repeat runs N
    # iterations concurrently under ONE loop block_id, so block_id alone
    # cannot say which iteration produced a delta — every consumer that
    # keys on it (the relay's adjacent-delta folding, the frontend's
    # per-iteration buckets) attributed all N iterations' output to
    # whichever bucket it matched last, which is why a parallel fan-out
    # rendered as one active block.  The pair (block_id, index) is the
    # identity.  None outside a loop iteration.
    delta_index = (
        iter_ctx.get("index") if iter_ctx and iter_ctx.get("block_id") else None
    )

    await _emit({
        "type": "task_started",
        "run_id": run_id,
        "block_id": block.id,
        "block_name": block.name,
        "tools_count": len(tools),
        **model_used,
        "cwd": effective_root,
        "ts": time.time(),
    })

    # Stream the task — accumulate the response text and metrics
    # ``try/finally`` guarantees the task-scoped ContextVars are reset
    # even when ``stream_with_tools`` raises an unstructured exception
    # (network error, cancellation, etc.) — without it the writable /
    # readable grants would leak past task boundaries on any
    # non-``error``-chunk failure path.
    # Wall-clock budget for this block (scope.time_budget_secs, merged as a
    # MIN so an inner layer can only tighten it).  ``_budget`` is the
    # record the verdict and the artifact read after the stream ends.
    _budget_secs: Optional[int] = None
    try:
        _raw_budget = getattr(scope, "time_budget_secs", None)
        if _raw_budget is not None and int(_raw_budget) > 0:
            _budget_secs = int(_raw_budget)
    except (TypeError, ValueError):
        _budget_secs = None
    _budget: Dict[str, Any] = {"exhausted": False, "hard_stopped": False}
    # The closing turn withholds every tool but emit_artifact: the point of
    # the turn is to write down what was found, and emitting it is writing.
    _closing_deny = sorted(
        ({getattr(t, "name", "") for t in tools} | set(tool_denylist))
        - {"emit_artifact", ""}
    )

    def _stream(msgs, closing: bool = False):
        from ..utils.task_steer import steer_key
        return executor.stream_with_tools(
            msgs, tools=tools, project_root=effective_root,
            # The list actually enforced.  ``tools`` above is retained only
            # for the tests/callers that inspect what was resolved; the
            # executor narrows its own tool set from these names.
            tool_allowlist=(sorted(scope_tools) if scope_tools else None),
            tool_denylist=(_closing_deny or None) if closing else (tool_denylist or None),
            # The executor re-derives the denial after ITS project-mode step,
            # so an enableable ``ask`` tool cannot be added back after the
            # names above were computed.
            unattended=_unattended,
            # Without a conversation_id, app.context.set_conversation_id()
            # is never called for Task Card runs, so model-driven context
            # tools (context_add_file/context_remove_file/context_list_files)
            # fail with "no conversation_id is set in the current request
            # context". run_id is unique per run and stable for its duration.
            conversation_id=run_id,
            # Operator steer notes arrive on the feedback channel under
            # THIS block/iteration's key, not the run id: every task in a
            # run shares conversation_id=run_id, so a note keyed on it
            # would reach whichever parallel iteration drained first.
            feedback_key=(
                steer_key(run_id, delta_block_id or "", delta_index)
                if run_id else None
            ),
        )

    async def _stream_with_contract_correction():
        """The model stream, plus at most ONE correction turn.

        When the first stream ends normally with a required contracted
        output never recorded, the model's response and a user turn
        naming what is missing (generated from the schema) are appended
        and the stream runs once more under the same scope.  Exactly one:
        the measured omissions are one-off, and a model that omits the
        same output twice will not comply on a third try.  An error chunk
        on the first stream raises in the consumer, so no correction
        follows a failed stream.
        """
        # aclosing: this loop BREAKS on stream_end, abandoning the executor's
        # generator at a yield.  Its finally (which cancels the feedback
        # monitor) would otherwise run only when the asyncgen GC hook got to
        # it -- the 46 leaked monitors in run cli-695c6e36c9f8.
        async with aclosing(_stream(messages)) as _first:
            async for c in _first:
                if c.get("type") == "stream_end":
                    if c.get("reason") == _REPEAT_STOP_REASON:
                        _repeat_stop.update(c.get("detail") or {}, stopped=True)
                    break
                yield c
        missing = missing_required(contracts, collected_parts()) if contracts else []
        # A turn ended for repeating itself gets no correction turn: that
        # would be another full turn of the same model on the same blocker.
        if not missing or _repeat_stop:
            return
        names = ", ".join(c.name for c in missing)
        decisions.append(f"output_contract: correction turn requested for {names}")
        logger.info(f"📋 TASK_EXEC: {block.name!r} correction turn for {names}")
        await _emit({
            "type": "task_progress", "run_id": run_id, "block_id": delta_block_id,
            "index": delta_index, "note": f"required output missing: {names}; asking once",
            "ts": time.time(),
        })
        # An empty assistant turn is dropped by the provider sanitizer,
        # which would leave two user turns in a row.
        messages.append(AIMessage(content="".join(collected_text).strip()
                                  or "[no text response]"))
        messages.append(HumanMessage(content=correction_message(missing)))
        if collected_text and not collected_text[-1].endswith("\n"):
            collected_text.append("\n\n")
            # Mirror the seam on the live stream.  No tool call separates
            # these turns, so without this delta the CLI sink and the live
            # inspector weld the correction turn onto the previous line.
            await _emit({
                "type": "task_text_delta", "run_id": run_id,
                "block_id": delta_block_id, "index": delta_index,
                "content": "\n\n", "ts": time.time(),
            })
        async for c in _stream(messages):
            yield c

    async def _pull_until(agen, deadline: float, hit: List[bool]):
        """Yield ``agen``'s chunks until it ends or ``deadline`` passes.

        ``hit[0]`` is set when the deadline cut the stream off.  The
        in-flight ``__anext__`` is cancelled and given
        ``TIME_BUDGET_ABANDON_SECS`` to unwind; a stream that swallows or
        delays the cancellation (a retry ladder under ``except Exception``,
        a slow ``finally``) is then ABANDONED, not waited for.  Before this
        the wait was unbounded and the deadline was only as hard as the
        stream chose to let it be (run 5f83000a: 8,200 s on a 1,500 s budget).
        """
        # Time the stream spends waiting at the priority gate (another
        # conversation has priority: app/utils/priority_hold.py) is not
        # charged to the budget: the deadline moves out by it.
        from ..utils import priority_hold
        from ..utils.task_steer import steer_key
        gate_key = steer_key(run_id, delta_block_id or "", delta_index) if run_id else None
        gate_base = priority_hold.waited_seconds(gate_key)

        def _left() -> float:
            return (deadline + priority_hold.waited_seconds(gate_key) - gate_base
                    - time.time())

        nxt = None
        while True:
            remaining = _left()
            if nxt is None:
                if remaining <= 0:
                    hit[0] = True
                    return
                nxt = asyncio.ensure_future(agen.__anext__())
            # While it waits at the gate the deadline recedes as fast as
            # the clock: look again every half second instead of spinning.
            timeout = (max(remaining, 0.5) if priority_hold.is_waiting(gate_key)
                       else max(remaining, 0.0))
            done, _ = await asyncio.wait({nxt}, timeout=timeout)
            if not done:
                if _left() > 0:
                    continue               # it was waiting at the gate
                hit[0] = True
                nxt.cancel()
                await asyncio.wait({nxt}, timeout=TIME_BUDGET_ABANDON_SECS)
                if not nxt.done():
                    logger.warning(
                        f"📋 TASK_EXEC: {block.name!r} stream ignored cancellation for "
                        f"{TIME_BUDGET_ABANDON_SECS:.0f}s after its time budget; abandoned"
                    )
                    # Retrieve the eventual outcome so asyncio does not log
                    # "exception was never retrieved" when it finally ends.
                    nxt.add_done_callback(
                        lambda f: (f.exception() if not f.cancelled() else None))
                elif not nxt.cancelled() and nxt.exception() is None:
                    # It produced one more chunk on the way out; drop it --
                    # the deadline has passed and nothing downstream expects it.
                    pass
                return
            if nxt.cancelled():
                # Our own task was cancelled (user stop / client gone), not
                # the budget: propagate as before.
                raise asyncio.CancelledError()
            exc = nxt.exception()
            if isinstance(exc, StopAsyncIteration):
                return
            if exc is not None:
                raise exc
            chunk = nxt.result()
            nxt = None
            yield chunk

    async def _stream_within_budget():
        """The model stream under the block's time budget (option B).

        Under budget this is byte-identical to consuming
        ``_stream_with_contract_correction`` directly.  At the deadline the
        stream is cut off and ONE closing turn runs with tools withheld
        (``_closing_deny``) so the task writes what it has; the closing
        turn itself is bounded by ``time_budget_grace_secs``.
        """
        if not _budget_secs:
            async with aclosing(_stream_with_contract_correction()) as g:
                async for c in g:
                    yield c
            return
        deadline = start_time + _budget_secs
        hit = [False]
        async with _aclosing_bounded(_stream_with_contract_correction()) as g:
            async for c in _pull_until(g, deadline, hit):
                yield c
        if not hit[0]:
            return
        _budget["exhausted"] = True
        _budget["exhausted_after_ms"] = int((time.time() - start_time) * 1000)
        grace = time_budget_grace_secs(_budget_secs)
        decisions.append(
            f"time_budget: {_budget_secs}s exhausted; the stream was cut off "
            f"and one closing turn ran with tools withheld ({grace}s grace)"
        )
        logger.info(
            f"📋 TASK_EXEC: {block.name!r} time budget of {_budget_secs}s "
            f"exhausted; running closing turn ({grace}s grace)"
        )
        await _emit({
            "type": "task_progress", "run_id": run_id, "block_id": delta_block_id,
            "index": delta_index,
            "note": f"time budget ({_budget_secs}s) exhausted; writing findings",
            "ts": time.time(),
        })
        _heartbeat("time budget exhausted; writing findings")
        # Same shape as the contract-correction turn: close the model's
        # turn so far (never empty -- the provider sanitizer drops an empty
        # assistant turn, leaving two user turns in a row), then ask.
        messages.append(AIMessage(content="".join(collected_text).strip()
                                  or "[no text response]"))
        messages.append(HumanMessage(content=TIME_BUDGET_CLOSING_MESSAGE))
        if collected_text and not collected_text[-1].endswith("\n"):
            collected_text.append("\n\n")
            # Same live-stream seam as the contract-correction turn.
            await _emit({
                "type": "task_text_delta", "run_id": run_id,
                "block_id": delta_block_id, "index": delta_index,
                "content": "\n\n", "ts": time.time(),
            })
        hit2 = [False]
        async with _aclosing_bounded(_stream(messages, closing=True)) as g:
            async for c in _pull_until(g, time.time() + grace, hit2):
                yield c
        if hit2[0]:
            _budget["hard_stopped"] = True

    try:
        # Same reason as the inner aclosing: the loop below breaks on
        # stream_end, so close the generator chain on the way out.
        async with aclosing(_stream_within_budget()) as _chunks:
            async for chunk in _chunks:
                ctype = chunk.get("type")
                if ctype == "text":
                    content = chunk.get("content", "")
                    if content:
                        collected_text.append(content)
                        _text_since_last_tool = True
                        await _emit({
                            "type": "task_text_delta",
                            "run_id": run_id,
                            "block_id": delta_block_id,
                            "index": delta_index,
                            "content": content,
                            # Server clock, matching every other timestamped
                            # event (task_tool_call, task_progress, run
                            # last_activity_at).  Without this the client fell
                            # back to its own clock, and any skew between the
                            # two machines corrupted the "Ns ago" age label
                            # and the note-source preference that compares
                            # against run.last_activity_at.
                            "ts": time.time(),
                        })
                        _heartbeat()
                        if _progress_scanner is not None:
                            for _pnote in _progress_scanner.feed(content):
                                await _emit({
                                    "type": "task_progress",
                                    "run_id": run_id,
                                    "block_id": delta_block_id,
                                    "index": delta_index,
                                    "note": _pnote,
                                    "source": "model",
                                    "ts": time.time(),
                                })
                                _heartbeat(_pnote, source="model")
                elif ctype == "tool_start":
                    # The call has been dispatched and has not returned.
                    # ``task_tool_call`` below is emitted only after the
                    # result, so without this a run view cannot show a call
                    # in flight or what it was called with.
                    _ts_id = chunk.get("tool_id")
                    _ts_args = chunk.get("args")
                    if not isinstance(_ts_args, dict):
                        _ts_args = chunk.get("tool_input")
                    _ts_header = chunk.get("display_header") or ""
                    if not _ts_header and isinstance(_ts_args, dict):
                        _ts_header = str(
                            _ts_args.get("command") or _ts_args.get("path")
                            or _ts_args.get("query") or ""
                        )
                    _ts_now = time.time()
                    if _ts_id:
                        _tool_started_at[_ts_id] = _ts_now
                    await _emit({
                        "type": "task_tool_start",
                        "run_id": run_id,
                        "block_id": delta_block_id,
                        "index": delta_index,
                        "tool_name": chunk.get("tool_name"),
                        "tool_id": _ts_id,
                        "header": str(_ts_header)[:200],
                        "ts": _ts_now,
                    })
                    _heartbeat()
                elif ctype == "tool_display":
                    tool_call_count += 1
                    # Close the open text run at the tool boundary.
                    #
                    # Text is only appended for ``ctype == "text"`` chunks, so a
                    # tool call leaves a GAP in ``collected_text``: the prose
                    # before the call and the prose after it become adjacent list
                    # entries and ``"".join`` welds them into one line --
                    # "...in parallel.The broken render confirms...".  The tell
                    # that this is a seam and not a lost newline is that a
                    # following "## Heading" renders as literal text: a heading
                    # only parses at line start, so no newline was ever present.
                    #
                    # Fixing it here rather than in the frontend repairs BOTH
                    # consumers -- the live inspector and ``full_text``, which
                    # feeds the persisted ``Artifact.summary`` below.
                    #
                    # Deliberately NOT emitted as a ``task_text_delta``: the CLI
                    # sink already calls ``_break_text()`` on ``task_tool_call``,
                    # so a whitespace delta would add two blank lines there.  The
                    # frontend reconstructs the same seam from ``task_tool_call``,
                    # which the relay's delta-collapsing already breaks on.
                    if collected_text and not collected_text[-1].endswith("\n"):
                        collected_text.append("\n\n")
                    # Same boundary, second purpose: a tool call re-opens the
                    # question of whether the model ever closed its response.
                    # Reset AFTER the seam append so the gap logic is unchanged.
                    _text_since_last_tool = False
                    _result = chunk.get("result", "")
                    _tool_name = chunk.get("tool_name") or "tool"
                    _args = chunk.get("args")
                    _write_tracker.note(_tool_name, _args)
                    _arg_hint = ""
                    if isinstance(_args, dict):
                        _arg_hint = str(
                            _args.get("command") or _args.get("path")
                            or _args.get("query") or ""
                        )[:120]
                    _note = (f"ran {_tool_name}: {_arg_hint}" if _arg_hint
                             else f"ran {_tool_name}")
                    await _emit({
                        "type": "task_tool_call",
                        "run_id": run_id,
                        "block_id": delta_block_id,
                        "index": delta_index,
                        "tool_name": chunk.get("tool_name"),
                        "tool_id": chunk.get("tool_id"),
                        "result_preview": (_result or "")[:500] if isinstance(_result, str) else "",
                        # What it was called with, and how it went, so the
                        # run view's tool chip matches the chat's.
                        "header": _arg_hint,
                        "is_error": bool(chunk.get("is_error")),
                        "duration_ms": (
                            int((time.time() - _tool_started_at.pop(
                                chunk.get("tool_id"))) * 1000)
                            if chunk.get("tool_id") in _tool_started_at else None
                        ),
                        "ts": time.time(),
                    })
                    await _emit({
                        "type": "task_progress",
                        "run_id": run_id,
                        "block_id": delta_block_id,
                        "index": delta_index,
                        "note": _note,
                        "ts": time.time(),
                    })
                    _heartbeat(_note)
                    # Consecutive-failure detection.  ``_result`` is the
                    # model-facing text produced by _process_result, so failed
                    # calls carry a recognizable prefix regardless of the
                    # underlying tool (policy block, non-zero exit, refusal,
                    # verification failure, generic error).
                    _is_failure = is_failure_result(_result)
                    if _is_failure and _consecutive_fail_limit > 0:
                        _consecutive_tool_failures += 1
                        if _consecutive_tool_failures >= _consecutive_fail_limit:
                            _abort_note = (
                                f"aborting: {_consecutive_tool_failures} consecutive "
                                f"tool failures (last: {_tool_name}). The task is not "
                                f"making progress — likely a blocked command or a "
                                f"missing permission grant."
                            )
                            await _emit({
                                "type": "task_progress",
                                "run_id": run_id,
                                "block_id": delta_block_id,
                                "index": delta_index,
                                "note": _abort_note,
                                "level": "error",
                                "ts": time.time(),
                            })
                            logger.warning(
                                f"📋 TASK_EXEC: {block.name!r} aborting after "
                                f"{_consecutive_tool_failures} consecutive tool failures"
                            )
                            raise TaskExecutorError(
                                f"Task aborted after {_consecutive_tool_failures} "
                                f"consecutive tool failures without progress. "
                                f"Last tool: {_tool_name}."
                            )
                    else:
                        _consecutive_tool_failures = 0
                elif ctype == "feedback_delivered":
                    # The executor injected a pending note as a user turn
                    # before this model round.  Settle the oldest queued
                    # note for this target so the tile's "queued" chip
                    # clears and the record says the block saw it.
                    _delivered = None
                    if _hb_storage is not None and run_id:
                        try:
                            _delivered = _hb_storage.mark_steer_delivered(
                                run_id, delta_block_id or "", delta_index)
                        except Exception as e:  # noqa: BLE001
                            logger.debug("mark_steer_delivered failed: %s", e)
                    if _delivered:
                        await _emit({
                            "type": "task_steer_delivered",
                            "run_id": run_id,
                            "block_id": delta_block_id,
                            "index": delta_index,
                            "note_id": _delivered.get("id"),
                            "ts": time.time(),
                        })
                elif ctype in ("consent_opened", "consent_answered"):
                    # A tool parked on the consent ledger waiting for a human.
                    # Forwarded as a task event so every sink can SAY the run is
                    # waiting and on what: the CLI sink used to drop this chunk,
                    # so a headless run blocked on ``git commit`` read as a freeze
                    # (cli-695c6e36c9f8, four hours).  A headless run should no
                    # longer reach here (ask-mode builtins are withheld above);
                    # if it does, this line is the diagnostic.
                    _payload = chunk.get("payload") or {}
                    _hold_evt = {
                        "type": "task_hold",
                        "run_id": run_id,
                        "block_id": delta_block_id,
                        "index": delta_index,
                        "state": "opened" if ctype == "consent_opened" else "answered",
                        "request_id": chunk.get("request_id"),
                        "tool": _payload.get("tool") or chunk.get("tool"),
                        "op": _payload.get("op") or chunk.get("op"),
                        "answer": chunk.get("answer"),
                        "ts": time.time(),
                    }
                    await _emit(_hold_evt)
                    if ctype == "consent_opened":
                        _note = (f"waiting for approval: {_hold_evt['tool']} "
                                 f"{_hold_evt['op'] or ''}").strip()
                        await _emit({
                            "type": "task_progress", "run_id": run_id,
                            "block_id": delta_block_id, "index": delta_index,
                            "note": _note, "ts": time.time(),
                        })
                        _heartbeat(_note)
                elif ctype == "stream_end":
                    if chunk.get("reason") == _REPEAT_STOP_REASON:
                        _repeat_stop.update(chunk.get("detail") or {}, stopped=True)
                    break
                elif ctype == "error":
                    # The kind lives in ``error_type``/``error``; ``type`` is
                    # a flat "error".  Reading it here is what makes an
                    # infrastructure fault distinguishable from a failure of
                    # the work — see INFRA_ERROR_KINDS.
                    _err_kind = str(
                        chunk.get("error_type") or chunk.get("error") or ""
                    )
                    # ``or``-chained, NOT ``.get(key, default)``: the default
                    # only fires when the key is ABSENT, so a chunk carrying
                    # ``content: ""`` (present but empty) passed straight
                    # through and produced the observed
                    # ``"Task execution failed: "`` — a colon with nothing
                    # after it, recorded as a run's entire error field.  A user
                    # arriving at that run learns only that something failed.
                    #
                    # The fallbacks mirror the infra branch below, because a
                    # chunk's message is not reliably in one field: the
                    # streaming layer uses ``content``, while
                    # _classify_and_handle_error's paths carry it in ``detail``
                    # or ``retry_message``.  Reading only ``content`` discards
                    # the message whenever a producer chose a different key.
                    _err_msg = (
                        chunk.get("content") or chunk.get("detail")
                        or chunk.get("retry_message") or chunk.get("error")
                        or "unknown"
                    )
                    logger.warning(
                        f"📋 TASK_EXEC: {block.name!r} received error chunk: "
                        f"{_err_msg} (kind={_err_kind or 'unclassified'})"
                    )
                    await _emit({
                        "type": "task_finished",
                        "run_id": run_id,
                        "block_id": block.id,
                        "ok": False,
                        "error": _err_msg,
                        "ts": time.time(),
                    })
                    if _err_kind in INFRA_ERROR_KINDS:
                        raise TaskInfraError(
                            f"Task execution failed ({_err_kind}): {_err_msg}",
                            infra_kind=_err_kind,
                            block_id=block.id or "",
                        )
                    raise TaskExecutorError(
                        f"Task execution failed: {_err_msg}"
                    )
                elif ctype in INFRA_ERROR_KINDS:
                    # Terminal error chunks from _classify_and_handle_error's
                    # non-retryable path (retries exhausted, or a non-retryable
                    # class such as auth). These do not use ctype 'error', so
                    # without this branch they matched nothing, the loop exited
                    # normally, and the block was recorded as succeeding with
                    # silently truncated output. Their message lives in
                    # 'detail'/'retry_message' rather than 'content'.
                    _detail = (
                        chunk.get("detail")
                        or chunk.get("retry_message")
                        or chunk.get("error")
                        or ctype
                    )
                    logger.warning(
                        f"📋 TASK_EXEC: {block.name!r} terminal {ctype}: {_detail}"
                    )
                    await _emit({
                        "type": "task_finished",
                        "run_id": run_id,
                        "block_id": block.id,
                        "ok": False,
                        "error": _detail,
                        "ts": time.time(),
                    })
                    raise TaskInfraError(
                        f"Task execution failed ({ctype}): {_detail}",
                        infra_kind=ctype,
                        block_id=block.id or "",
                    )
    finally:
        # Managed jobs this block started (design/job-runner.md, Ownership):
        # killed when the block finishes, unless started with detach="run"
        # (those carry no block_id and are killed at run end).  A held run
        # (TaskInfraError in flight) keeps them: the resumed task can wait on
        # them.  The ledger root is still set here, so the exit observation
        # lands in the card's project ledger.
        import asyncio as _asyncio
        import sys as _sys
        if not isinstance(_sys.exc_info()[1], TaskInfraError):
            try:
                from app.jobs.manager import get_job_manager
                await _asyncio.to_thread(
                    get_job_manager().kill_owned,
                    {"run_id": run_id, "block_id": block.id}, "block_end",
                )
            except Exception as _je:  # noqa: BLE001 -- cleanup must not mask the block's result
                logger.warning(f"job cleanup at block end failed: {_je}")
        reset_usage_attribution(usage_attr_token)
        reset_ledger_root(ledger_root_token)
        reset_task_writable_paths(scope_token)
        reset_task_readable_paths(read_token)
        reset_task_shell_commands(shell_token)
        reset_task_shell_timeout(shell_timeout_token)
        if service_tier_token is not None:
            reset_task_service_tier(service_tier_token)
        # Drain declared outputs in the same finally that resets the
        # grants, so the collector can never leak across task
        # boundaries even on error paths.
        emitted_outputs = finish_artifact_collection(artifact_token)
        # A note still queued for this block can no longer be delivered:
        # the stream is over, so there is no next model round.  Settled
        # here (sync, no await) so the record is right on the error path
        # too; the events below are best-effort and skipped if we unwind.
        _expired_steers: List[Dict[str, Any]] = []
        if _hb_storage is not None and run_id:
            try:
                _expired_steers = _hb_storage.expire_steers(
                    run_id, delta_block_id or "", delta_index)
            except Exception as e:  # noqa: BLE001
                logger.debug("expire_steers failed: %s", e)

    for _n in _expired_steers:
        await _emit({
            "type": "task_steer_expired",
            "run_id": run_id,
            "block_id": delta_block_id,
            "index": delta_index,
            "note_id": _n.get("id"),
            "ts": time.time(),
        })

    elapsed_ms = int((time.time() - start_time) * 1000)
    _cpu_ms = max(0, cpu_children_ms() - _cpu_start_ms)
    _files_written = _write_tracker.snapshot(effective_root)
    full_text = "".join(collected_text)

    # Token accounting.  ``tokens_used`` was initialised to 0 and never
    # incremented, so every artifact — and every iteration summary built
    # from one — reported tokens=0, leaving no way to see what a long
    # campaign actually cost or whether a model_tier grant had any
    # effect.  There is no usage-bearing stream chunk to count, so the
    # figure is read from GlobalUsageTracker, which
    # message_stop_handler populates per streaming iteration.
    #
    # Counts only records appended past ``_usage_baseline`` (see above).
    # cache_read is included: it is real input the model processed and
    # was billed for, if discounted, so excluding it would understate a
    # cache-heavy loop precisely where the cost question is sharpest.
    try:
        if run_id:
            from app.streaming_tool_executor import get_global_usage_tracker
            _records = get_global_usage_tracker().get_conversation_usages(run_id)
            for _u in _records[_usage_baseline:]:
                tokens_used += (
                    getattr(_u, "input_tokens", 0)
                    + getattr(_u, "output_tokens", 0)
                    + getattr(_u, "cache_read_tokens", 0)
                    + getattr(_u, "cache_write_tokens", 0)
                )
    except Exception as e:  # noqa: BLE001 — metrics must never break a run
        logger.debug("Usage read failed: %s", e)

    # Parse the model's structured self-assessment, attach it to
    # the artifact, and use it to decide ``ok``.  Falls back to the
    # old "stream cleanness" answer when the model omitted the tag —
    # better to ship missing-but-clean than to mark every legacy
    # task as failed.
    self_assessment = None
    assessment_failed = False
    assessment_signature = None
    # Set by the empty_summary / truncated_summary guards below.  Lets the
    # contract-satisfied override further down tell "failed only because
    # the model said partial" from "failed because the response never
    # reached its end" — the latter must stand even with outputs present.
    _executor_imposed_failure = False
    try:
        from app.utils.completion_check import (
            parse_self_assessment, is_failure, signature_for,
            strip_assessment_tag, strip_progress_tags,
        )
        # Progress tags are live-UI metadata — never part of the
        # artifact summary, whether or not a self-assessment exists.
        full_text = strip_progress_tags(full_text)
        self_assessment = parse_self_assessment(full_text)
        if self_assessment is None:
            decisions.append(
                "self_assessment: missing — model did not emit the "
                "required <self_assessment .../> tag at end of response"
            )
        else:
            assessment_failed = is_failure(self_assessment)
            assessment_signature = signature_for(self_assessment)
            # Don't show the meta tag in the artifact summary.
            full_text = strip_assessment_tag(full_text)
    except Exception as e:
        logger.warning(f"📋 TASK_EXEC: self_assessment parse failed (non-fatal): {e}")

    # Artifact summary is the final model response; decisions capture
    # any scope warnings recorded earlier (missing skills, truncated
    # files, etc.).  Later slices may add LLM-driven compaction.
    # Cap with a soft-boundary truncation that adds an explicit
    # marker — the previous hard ``[:2000]`` slice cut mid-sentence
    # silently, leaving users unable to tell whether the model or
    # the system had stopped.
    # A task whose entire visible output was thinking and/or tool
    # traffic leaves an empty summary.  Passing that downstream as a
    # SUCCESS is what lets a silent step masquerade as a completed one:
    # the next block receives "" as its {{previous}} and cannot tell
    # "nothing to report" from "never ran", so it re-derives the whole
    # world defensively.  Fail explicitly instead, and say why.
    if not full_text.strip():
        decisions.append(
            "empty_summary: the task produced no prose output — only "
            "thinking and/or tool calls.  A downstream block would have "
            "received an empty result indistinguishable from silence, "
            "so this task is recorded as failed rather than passing an "
            "unverifiable success forward."
        )
        assessment_failed = True
        assessment_signature = assessment_signature or "empty_summary"
        _executor_imposed_failure = True
    # Narrower sibling of the empty_summary guard above, covering the case
    # that guard cannot see: a NON-empty transcript that stops at a tool
    # boundary because the stream ended before the model delivered a closing
    # turn (streaming_tool_executor's 'no_activity' / 'max_iterations' exits,
    # typically an empty completion returned after a tool result).  What
    # survives is the interstitial narration between tool calls — prose that
    # reads like a summary and is not one.
    #
    # Measured cost of not checking: a roster task wrote its output file and
    # emitted both artifact parts, then went silent on the turn that would
    # have carried its machine-parsed result.  It was recorded "done", and
    # the 26-way fan-out reading its summary dispatched 0 iterations.
    #
    # Both conditions are required, because either alone has a plausible
    # innocent explanation: no-text-after-the-last-tool would misfire on a
    # model that legitimately closes on a tool call, and a missing
    # self_assessment tag would misfire on a model that ignores the tag
    # instruction.  Together they mean the response did not reach its end.
    elif (tool_call_count > 0 and not _text_since_last_tool
            and self_assessment is None):
        decisions.append(
            "truncated_summary: the stream ended immediately after a tool "
            "call, with no closing response and no self_assessment tag. "
            "The summary holds only the narration between tool calls, so it "
            "is not a result — recorded as failed rather than passing a "
            "partial transcript forward as a success."
        )
        assessment_failed = True
        assessment_signature = assessment_signature or "truncated_summary"
        _executor_imposed_failure = True

    # The closing turn did not finish inside its grace: the block kept
    # streaming (or a tool call kept running) past budget + grace, so there
    # is no deliberate "what I have" to pass forward.  Executor-imposed, so
    # a satisfied contract does not rescue it below.  A block whose closing
    # turn DID finish is judged normally; its ``time_budget`` record on the
    # artifact and event says the result was written under the deadline.
    if _budget["hard_stopped"]:
        decisions.append(
            f"{TIME_BUDGET_FAILURE_SIGNATURE}: the closing turn did not finish "
            f"within its grace after the {_budget_secs}s budget; recorded as "
            f"failed"
        )
        assessment_failed = True
        assessment_signature = TIME_BUDGET_FAILURE_SIGNATURE
        _executor_imposed_failure = True

    # The turn was ended for repeating one call that kept returning results
    # it had already returned.  Whatever prose came before the stop is not
    # a deliberate result, so the task fails; a satisfied contract does not
    # rescue it.
    if _repeat_stop:
        decisions.append(
            f"{_REPEAT_FAILURE_SIGNATURE}: stopped after "
            f"{_repeat_stop.get('calls')} runs of `{_repeat_stop.get('label')}`, "
            f"{_repeat_stop.get('stale')} of them repeating an earlier result; "
            "recorded as failed"
        )
        assessment_failed = True
        assessment_signature = _REPEAT_FAILURE_SIGNATURE
        _executor_imposed_failure = True

    # Required contracted outputs still missing after the correction turn.
    # Checked against the recorded parts, which hold only parts that passed
    # emit-time validation.  The block's on_failure then governs, unchanged.
    _missing_outputs = missing_required(contracts, emitted_outputs) if contracts else []
    if _missing_outputs:
        _names = [c.name for c in _missing_outputs]
        decisions.append(
            "output_contract: required output(s) not produced after one "
            f"correction turn: {', '.join(_names)}"
        )
        assessment_failed = True
        assessment_signature = "output_contract:" + ",".join(_names)
    elif (
        assessment_failed and not _executor_imposed_failure
        and (self_assessment or {}).get("objective_met") == "partial"
        and any(c.required for c in contracts.values())
    ):
        # Contract-satisfied overrides ``partial``.  The verdict exists to
        # catch a task that abandoned its goal mid-run; a required output
        # contract tests exactly that, directly — a task that abandoned
        # mid-run does not have every required output present and
        # validating.  When it does, the self-report is the weaker of the
        # two pieces of evidence, so the task is recorded ok and the
        # verdict is kept as a visible warning (decisions, and
        # ``self_assessment`` on the artifact and task_finished event).
        # Only ``partial``: a model that says ``false`` with every output
        # present is contradicting itself, and that stays a failure.
        # No-contract tasks are unchanged — there the verdict is the only
        # evidence.
        _rationale = (self_assessment.get("rationale") or "").strip()
        decisions.append(
            "self_assessment: objective_met=partial, but every required "
            "contracted output is present and valid — recorded as ok; the "
            "verdict is kept as a warning"
            + (f" ({_rationale})" if _rationale else "")
        )
        logger.info(
            f"📋 TASK_EXEC: {block.name!r} partial verdict overridden by "
            f"satisfied output contract"
        )
        assessment_failed = False
        assessment_signature = None

    # Claims this block recorded (tool or shell), as one data part the run
    # inspector shows alongside emitted outputs.  ``since`` keeps a block
    # re-run inside a loop from listing an earlier pass's claims.
    try:
        from app.utils.evidence.service import claims_recorded
        # Off the loop.  The first listing after a restart reads the
        # project's whole claims ledger and verifies each record's
        # signature (19 us of CPU per claim), and every later one walks all
        # of them.  The loop was caught here at startup, beside four busy
        # background threads, having run no callback for 3 s (stall report
        # of 2026-12-21); 29,000 claims take 0.55 s alone and 2.9 s there.
        _claims = await asyncio.to_thread(
            claims_recorded, project_root or "", run_id=run_id or "",
            block_id=block.id or "", since=ledger_since)
        if _claims:
            emitted_outputs = list(emitted_outputs) + [{
                "part_type": "data", "label": "Evidence ledger claims",
                "data": {"ledger_claims": _claims},
            }]
    except Exception as e:  # noqa: BLE001 -- listing claims must never fail a task
        logger.debug("ledger_claims listing failed: %s", e)

    # Only present when the budget fired, so an under-budget artifact and
    # event are byte-identical to before the budget existed.
    _budget_extra: Dict[str, Any] = {}
    if _budget["exhausted"]:
        _budget_extra["time_budget"] = {
            "budget_secs": _budget_secs,
            "exhausted_after_ms": _budget.get("exhausted_after_ms"),
            "closing_turn": "cut_off" if _budget["hard_stopped"] else "completed",
        }

    from app.utils.artifact_summary import truncate_summary
    artifact = Artifact(
        summary=truncate_summary(full_text.strip()),
        decisions=decisions,
        # Model-declared outputs collected via the emit_artifact tool.
        # Dicts coerce into ArtifactPart; extra="allow" preserves
        # group/label/seq and render metadata for the artifact viewer.
        outputs=emitted_outputs,
        tokens=tokens_used,
        tool_calls=tool_call_count,
        duration_ms=elapsed_ms,
        created_at=now_ms(),
        self_assessment=self_assessment,
        failed=assessment_failed,
        signature=assessment_signature,
        cpu_ms=_cpu_ms,
        files_written=_files_written,
        **model_used,
        **_budget_extra,
    )
    await _emit({
        "type": "task_finished",
        "run_id": run_id,
        "block_id": block.id,
        "ok": not assessment_failed,
        "duration_ms": elapsed_ms,
        "tool_calls": tool_call_count,
        "ts": time.time(),
        **_budget_extra,
        # Structured verdict.  The run record is encrypted at rest and
        # ``ok`` alone does not say WHY a task failed, so an operator
        # reading events.jsonl after the fact had to reconstruct the
        # self-assessment from text deltas.  Carry it, and the specific
        # reason the executor flipped ok to false, on the event itself.
        "self_assessment": self_assessment,
        "failure_signature": assessment_signature if assessment_failed else None,
        "failure_reason": _failure_reason(
            assessment_failed, self_assessment, assessment_signature, decisions,
        ),
    })
    return artifact


def _failure_reason(
    failed: bool,
    self_assessment: Optional[Dict[str, str]],
    signature: Optional[str],
    decisions: List[str],
) -> Optional[str]:
    """One human-readable sentence for why a task was recorded failed.

    The executor fails a task for one of four reasons — the model's own
    ``false``/``partial`` verdict, an empty summary, a stream truncated at a
    tool boundary, or a missing contracted output — and each leaves a
    differently-shaped trace (a rationale attribute, a decisions entry).
    Normalise to a single string so the event consumer does not re-derive
    the executor's rules.  ``None`` when the task passed.
    """
    if not failed:
        return None
    sig = signature or ""
    if sig.startswith("self_assessment_") and self_assessment:
        verdict = self_assessment.get("objective_met", "unknown")
        rationale = (self_assessment.get("rationale") or "").strip()
        return (f"self_assessment objective_met={verdict}"
                + (f": {rationale}" if rationale else ""))
    # Non-verdict failures record their explanation as a decision whose
    # prefix is the signature kind ("empty_summary:", "output_contract:").
    kind = sig.split(":", 1)[0]
    for d in decisions:
        if kind and d.startswith(kind):
            return d
    return sig or "failed"
