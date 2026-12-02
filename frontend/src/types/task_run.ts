/**
 * Task Run types — mirrors app/models/task_run.py.
 *
 * A TaskRun is one execution of a TaskCard's block tree.  Its
 * iteration_summaries carry lightweight per-iteration records; full
 * artifacts are loaded on demand via the /iterations/{block_id}/{index}
 * endpoint (see design/task-cards.md §Queryable runs).
 */

import type { Artifact, Block } from './task_card';

/**
 * ``partial`` = stopped after real progress (≥1 block done AND work
 * left unfinished).  Derived server-side at the terminal write, so the
 * executor still only ever reports failed/cancelled.  Rendered amber
 * with an explicit "N of M stages" figure and a side-effect warning,
 * because a partial run may have changed the workspace.
 */
export type RunStatus =
  | 'queued' | 'running' | 'paused'
  // 'held' — stopped by an infrastructure fault (expired credentials,
  // lost endpoint, exhausted throttling retries) rather than by the
  // card's own work.  Terminal for the run object (the executor has
  // unwound) but continuable: the run records held_at_block_id, and
  // resume-from-block replays completed blocks rather than re-running
  // them.  Kept distinct from 'failed' because the two ask for
  // different responses — fix the infrastructure, not the card.
  // 'awaiting_input' — holding at an Ask block for a human answer.  Live,
  // not terminal: the executor frame is alive and the socket must stay
  // open, which is why it joins neither TERMINAL nor EXECUTOR_STOPPED in
  // useTaskRunStream.  Distinct from 'paused' because a pause is expected
  // to end within a session while an ask may sit open for days, which is
  // what earns it separate restart handling on the server.
  | 'done' | 'partial' | 'failed' | 'cancelled' | 'held'
  | 'awaiting_input';

/** How a run came to exist; drives the attempt-rail badges. */
export type ResumeKind = 'initial' | 'retry_from' | 'continue_from' | 'rerun';

/**
 * Per-block lifecycle status — RunStatus plus 'skipped' (a sibling
 * that never ran because of on_failure="stop").  Drives the run map.
 */
/**
 * Per-block lifecycle status.  'held' marks the block an infrastructure
 * fault was raised at — distinct from 'failed' because a hold means the
 * environment needs fixing and the run can resume, whereas a failure
 * means the card or the code does.  Mirrors app/models/task_run.py.
 */
export type BlockStatus = RunStatus | 'skipped';
export type IterationStatus = 'passed' | 'failed' | 'cancelled';

/**
 * The two keys of a permissions-snapshot block scope the UI actually
 * reads, for answering "could this block have changed my workspace?".
 *
 * Deliberately NOT a full mirror of app/utils/permissions_snapshot.py:
 * that schema is documented as opaque and free to evolve without a
 * migration, so typing all of it here would create a second definition
 * to keep in sync for no benefit.  Unknown keys stay unmodelled.
 */
export interface PermissionScopeSummary {
  block_name?: string;
  block_type?: string;
  shell_commands?: string[];
  paths?: Array<{ path?: string; write?: boolean }>;
  /** fnmatch globs granted to a file-task callee, which has no `paths`
   * at all — an independent write signal, not a kind of path. */
  write_patterns?: string[];
  /** Set when this block entered the run through a Call block. */
  via_call?: { call_block_id?: string; target?: string; kind?: string };
}

/** A Call block's target as resolved at run time. */
export interface CallSnapshot {
  target?: string;
  kind?: string;
  key?: string;
  /** The callee's block tree — the run map splices this in beneath the
   * call row, since it is in neither the card nor `card_snapshot`. */
  root?: Block;
}

/**
 * A card's position inside somebody else's run, from
 * GET /task-runs/callee-context/{card_id}.
 *
 * Exists because a Call executes inline in the caller's run: CL0 calling
 * CL1..CL6 produces ONE run record owned by CL0, so CL1 has no runs of its
 * own and its deck page could not show that it was the card holding the
 * study.  Mirrors app/utils/callee_hold_lookup.find_callee_holds.
 */
export interface CalleeContext {
  /** The CALLER's run. */
  run_id: string;
  run_status: RunStatus;
  /** Card that owns the run — not this card. */
  caller_card_id: string;
  /**
   * Conversation the caller's run is anchored in, or null for a launch
   * made without one.  What lets a callee's deck page navigate to the
   * run's tile, where the resume controls live.
   */
  source_conversation_id?: string | null;
  /** The Call block inside the caller that invoked this card. */
  call_block_id: string;
  callee_target?: string | null;
  /**
   * This card's block tree as recorded at resolution time.  Carries this
   * card's OWN block ids, which is what makes held_at_block_id meaningful
   * here rather than only in the caller's frame.
   */
  callee_root?: Block | null;
  held_at_block_id?: string | null;
  /**
   * True when the held block is inside THIS card's subtree.  Gate all
   * per-block markup on this: false means the hold belongs to a sibling
   * callee and is context only.
   */
  held_in_callee: boolean;
  held_reason?: string | null;
  held_faults?: HeldFaults | null;
  held_gate_reason?: string | null;
  updated_at: number;
}

export interface PermissionsSnapshot {
  schema_version?: number;
  project_root?: string | null;
  block_scopes?: Record<string, PermissionScopeSummary>;
}

export interface IterationSummary {
  index: number;
  status: IterationStatus;
  signature?: string | null;
  duration_ms: number;
  tokens: number;
  has_artifact: boolean;
  /**
   * Enclosing-loop pass this iteration ran under ("1", or "1.3" two
   * levels deep); absent for a top-level loop.  A nested loop's
   * ``index`` repeats once per outer pass, so it identifies an
   * iteration only together with this key.  See runMapModel.buildDotPasses.
   */
  pass_key?: string | null;
  /**
   * Carried from an earlier attempt rather than executed by this run —
   * a mid-loop resume's replayed prefix.  Rendered as a dimmed dot so
   * the preserved work is visible, and excluded from every progress
   * aggregate.  Absent on runs written before the field existed.
   */
  replayed?: boolean;
  /**
   * Compact per-stage digest of the loop body for this iteration, from
   * app.utils.self_improve.stage_digest.  ``index`` is the block's
   * POSITION in the loop body.  Body blocks have no block_states entry
   * of their own, so runMapModel.resolveBlockStatus reads the latest
   * iteration's digest to show what happened to them after a reload.
   * Absent (undefined/null) on a leaf body and on records written before
   * the field existed -- treat as unknown, never as queued.
   */
  stages?: StageDigestEntry[] | null;
  /**
   * The body task's name with its template rendered for this iteration
   * ("Wave 3 (graphviz)").  Always retained, unlike the artifact's
   * template_resolutions, so an iteration past the pass-retention cap
   * still has a name.  Absent when nothing templated the name.
   */
  resolved_name?: string | null;
}

export interface StageDigestEntry {
  index: number | null;
  label: string;
  status: string;
  tool_calls?: number;
}

/**
 * One entry in a run's progress trail — mirrors app/models/task_run.py.
 *
 * ``source === 'model'`` marks a model-authored ``<progress note=.../>``
 * tag, which is semantically richer than a tool-derived line and is
 * therefore shown with emphasis rather than being averaged in.
 */
export interface ProgressNote {
  note: string;
  at: number;
  source?: string | null;
}

export interface TaskRunBlockState {
  block_id: string;
  block_type: string;
  status: BlockStatus;
  started_at?: number | null;
  completed_at?: number | null;
  artifact?: Artifact | null;
  error?: string | null;
  iteration_summaries: IterationSummary[];
  /**
   * For Repeat(for_each) blocks: the resolved roster size, recorded at
   * plan time.  Drives the "n/m" figure after the run map's iteration
   * dot strip.  Absent for other block shapes and for older runs.
   */
  planned_iterations?: number | null;
}

/**
 * Breadth of an infrastructure collapse, mirroring the dict written by
 * app/utils/infra_gate.summarize.
 */
export interface HeldFaults {
  /** How many iterations/subagents faulted. */
  fault_count: number;
  /** Width of the widest fan-out entered, i.e. the denominator. */
  fanout_width: number;
  /** Most frequent kind, session-level kinds winning ties. */
  primary_kind?: string | null;
  /** Histogram of kind -> count. */
  kinds: Record<string, number>;
  /** Outermost card -> faulting subagent, the breadcrumb. */
  call_path: string[];
  /** True for a session-level kind or a majority of the fan-out. */
  fleet_wide: boolean;
  /** Distinct block ids that faulted. */
  block_ids: string[];
}

/**
 * The open Ask checkpoint a run is holding at.  Set by the executor
 * (app/storage/task_runs.py::open_ask) only while status is
 * 'awaiting_input'; cleared on answer or cancel.  Mirrors the dict
 * shape written there.
 */
export interface PendingAsk {
  block_id: string;
  question: string;
  /** Fixed answer options; empty means free text. */
  choices: string[];
  opened_at: number;
}

export type SteerNoteStatus = 'queued' | 'delivered' | 'expired';

/**
 * One operator note sent to a running block (app/utils/task_steer.py).
 * ``queued`` = enqueued, not yet injected; ``delivered`` = injected as a
 * user turn before a model round; ``expired`` = the block's stream ended
 * before another round.  ``index`` is the loop iteration, null for a task
 * outside a loop.
 */
export interface SteerNote {
  id: string;
  block_id: string;
  index: number | null;
  text: string;
  hold: boolean;
  status: SteerNoteStatus;
  created_at: number;
  delivered_at: number | null;
}

/**
 * Operator control on one block of a live run (app/utils/block_controls.py).
 * Covers the block and everything beneath it.  ``pause`` holds it,
 * ``skip`` abandons its current (or next) execution once, ``bypass``
 * skips every execution until cleared.
 */
export type BlockControlAction = 'pause' | 'skip' | 'bypass';

export interface BlockControl {
  action: BlockControlAction;
  /** Epoch ms the control was set. */
  requested_at: number;
  /** pause only: the executor is actually stopped at it. */
  holding?: boolean;
}

/** Controls on a run, keyed by block id. */
export type BlockControls = Record<string, BlockControl>;

export interface TaskRun {
  id: string;
  card_id: string;
  source_conversation_id?: string | null;
  status: RunStatus;
  /** Fault kind, e.g. 'authentication_error'.  Set only when status==='held'. */
  held_reason?: string | null;
  /** Block the run stopped at; the natural resume target for a held run. */
  held_at_block_id?: string | null;
  /**
   * Aggregate fault record (app/utils/infra_gate.summarize).  Exists
   * because held_reason/held_at_block_id describe ONE fault, whereas a
   * hold inside a fan-out is a progressive collapse: without the breadth
   * the UI reports the first subagent's fault as though it were the whole
   * event, leaving "which card / which subagent / how widespread"
   * unanswered unless the user expands every child.
   */
  held_faults?: HeldFaults | null;
  /**
   * Why the fleet gate fired, in prose.  Null when a single task held
   * without gating a fan-out, so its PRESENCE means "this stopped the
   * fleet, not just me".
   */
  held_gate_reason?: string | null;
  started_at?: number | null;
  completed_at?: number | null;
  error?: string | null;
  cancel_requested: boolean;
  /** Soft-pause flag; executor holds at the next boundary when set. */
  pause_requested: boolean;
  /**
   * Unspent step-debug credits.  The step endpoint grants these and
   * leaves ``pause_requested`` set, so the executor crosses exactly
   * this many boundaries and then holds again.
   *
   * Optional only so callers constructing partial TaskRun fixtures
   * don't have to name it; the server always sends it (the Pydantic
   * field defaults to 0, so even a run record written before the field
   * existed materializes it on load).
   */
  step_budget?: number;
  /**
   * Launch-time variable overrides, persisted so the run is
   * reproducible from its own record and so a resume can carry them
   * forward instead of falling back to authored baselines.
   */
  parameter_overrides?: Record<string, unknown>;
  artifact?: Artifact | null;
  block_states: Record<string, TaskRunBlockState>;
  /**
   * Set only while status === 'awaiting_input': the Ask block the run
   * is holding at.  The inline tile renders an answer panel from it.
   */
  pending_ask?: PendingAsk | null;
  /**
   * Answers recorded per Ask block id (app/storage/task_runs.py::
   * record_ask_answer).  Not cleared with ``pending_ask``: on a held run
   * the answer lands here and the question stays until the resumed run
   * reaches the block, so "is this Ask still open" is
   * ``pending_ask && !ask_answers[pending_ask.block_id]``.
   */
  ask_answers?: Record<string, { decision: string; answer: string }>;
  /** Operator steer notes, oldest first.  See SteerNote. */
  steer_notes?: SteerNote[];
  total_tokens: number;
  total_tool_calls: number;
  /** Heartbeat: epoch ms of most recent executor activity (schema 2). */
  last_activity_at?: number | null;
  /** Short server-derived line describing the latest activity. */
  progress_note?: string | null;
  /**
   * Bounded trail of progress notes, oldest first.  ``progress_note``
   * above is a single slot destroyed on every update, so a finished run
   * could report what it was doing LAST but never what it had been
   * doing — the whole-run view carried no progress narrative at all.
   * Absent on runs written before the field existed.
   */
  progress_notes?: ProgressNote[] | null;
  /**
   * Effective permissions captured at launch.  The tile intersects this
   * with which blocks actually ran to warn that a partial run may have
   * changed the workspace — the first question a user asks about one.
   * Absent on runs whose capture failed (it is non-fatal at launch).
   */
  permissions_snapshot?: PermissionsSnapshot | null;
  /**
   * Snapshot of the card definition (name/description/root) captured at
   * launch, so later edits to the card don't retroactively rewrite what
   * this run is shown to have executed.  Absent on runs created before
   * snapshotting was added — fall back to the live card in that case.
   */
  card_snapshot?: { name: string; description: string; root: Block } | null;
  /**
   * Resolved Call targets, keyed by the CALL block's id.  A call names
   * its target and resolves it server-side at run time, so without this
   * the map can only draw the call row and the callee's blocks — which
   * do stream status and persist in block_states — have no tree to sit in.
   */
  call_snapshots?: Record<string, CallSnapshot>;
  /**
   * Attempt lineage.  ``root_run_id`` is the lineage key shared by every
   * attempt, so a chain is one filter rather than a pointer walk.  The
   * tile collapses a lineage to a single threaded tile showing the
   * newest attempt, with the rest on an attempt rail — which is what
   * makes "was prior state preserved?" answerable by looking.
   *
   * All optional: runs written before lineage tracking have none, and
   * are treated as ``attempt: 1, resume_kind: 'initial'``.
   */
  root_run_id?: string | null;
  parent_run_id?: string | null;
  attempt?: number;
  resume_kind?: ResumeKind | null;
  resumed_from_block_id?: string | null;
  created_at: number;
  updated_at: number;
}

export interface IterationsQuery {
  block_id?: string;
  status?: IterationStatus;
  signature?: string;
  limit?: number;
  offset?: number;
  include_artifact?: boolean;
}

export interface IterationsResponse {
  total: number;
  limit: number;
  offset: number;
  items: Array<{
    block_id: string;
    summary: IterationSummary;
    artifact?: Artifact | null;
  }>;
}
