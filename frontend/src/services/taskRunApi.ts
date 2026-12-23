/**
 * Task Run API client.
 * Paths match app/api/task_runs.py and the launch path in
 * app/api/task_cards.py.
 */

import type { Artifact } from '../types/task_card';
import type { TaskBinding } from '../types/task_binding';
import type {
  TaskRun, IterationsQuery, IterationsResponse, CalleeContext,
  BlockControlAction, BlockControls,
} from '../types/task_run';

/**
 * Per-request project-root header.  Mirrors the convention used by
 * chatApi / FolderContext / api/index.ts: every endpoint that may
 * spawn server-side work reading or writing files MUST send this so
 * ProjectContextMiddleware can set the request-scoped ContextVar.
 * Without it, server-side code falls through to ``os.getcwd()``.
 */
function projectHeaders(): Record<string, string> {
  const path = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
  return path ? { 'X-Project-Root': path } : {};
}

const runsBase = (projectId: string) =>
  `/api/v1/projects/${encodeURIComponent(projectId)}/task-runs`;

const cardsBase = (projectId: string) =>
  `/api/v1/projects/${encodeURIComponent(projectId)}/task-cards`;

export async function launchTaskCard(
  projectId: string, cardId: string,
  opts?: { source_conversation_id?: string },
): Promise<TaskRun> {
  const res = await fetch(
    `${cardsBase(projectId)}/${encodeURIComponent(cardId)}/launch`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...projectHeaders() },
      body: JSON.stringify({
        source_conversation_id: opts?.source_conversation_id ?? null,
        parameter_overrides: {},
      }),
    },
  );
  if (!res.ok) throw new Error(`launchTaskCard ${cardId} failed: ${res.status}`);
  return res.json();
}

/**
 * Runs of a project, newest first.
 *
 * summary asks for each run's top-level scalar fields only (id, card,
 * status, times, attempt): block_states, artifact and the snapshots come
 * back empty.  Use it for any listing.  Whole records were 55 MB of JSON
 * for one project's 178 runs; read a single run with getTaskRun.
 */
export async function listTaskRuns(
  projectId: string, opts?: { cardId?: string; summary?: boolean },
): Promise<TaskRun[]> {
  const url = new URL(runsBase(projectId), window.location.origin);
  if (opts?.cardId) url.searchParams.set('card_id', opts.cardId);
  if (opts?.summary) url.searchParams.set('summary', 'true');
  const res = await fetch(url.toString(), { headers: projectHeaders() });
  if (!res.ok) throw new Error(`listTaskRuns failed: ${res.status}`);
  return res.json();
}

/** One chat-started managed job as the status index reports it. */
export interface JobSummary {
  job_id: string;
  label?: string;
  state: 'running' | 'exited' | 'lost';
  exit_code?: number | null;
  /** Signal number that ended the job (the wrapper records -returncode). */
  signal?: number | null;
  reason?: string | null;
  /** Epoch seconds (server clock). */
  started_at?: number;
  ended_at?: number;
  runtime_s?: number;
  duration_s?: number;
}

/** Per-conversation run-status counts for the whole project. */
export interface RunStatusIndex {
  /** conversation id -> { status: lineage count } */
  conversations: Record<string, Record<string, number>>;
  /**
   * conversation id -> chat-started managed jobs (job_start), newest
   * first.  Jobs owned by a task run are omitted: that run's gear already
   * shows them.  Absent from a server that predates the field.
   */
  jobs?: Record<string, JobSummary[]>;
  /** True while something (a run or a job) can still change on its own. */
  live: boolean;
  /** When the server's memo was last rebuilt; for debugging staleness. */
  built_at: number;
}

/**
 * Project-wide run status, for conversations that are NOT open.
 *
 * Distinct from listTaskRuns: that returns whole run records (block
 * states, iteration summaries, artifacts) which are large and encrypted at
 * rest, so polling it to learn status strings costs work proportional to
 * total run history.  This returns only the counts the sidebar renders.
 *
 * Returns an empty index on 404 so a sidebar still renders against a
 * server that predates this route.
 */
export async function getRunStatusIndex(
  projectId: string,
): Promise<RunStatusIndex> {
  const res = await fetch(`${runsBase(projectId)}/status-index`, {
    headers: projectHeaders(),
  });
  if (res.status === 404) {
    return { conversations: {}, jobs: {}, live: false, built_at: 0 };
  }
  if (!res.ok) throw new Error(`getRunStatusIndex failed: ${res.status}`);
  return res.json();
}

/**
 * Runs that invoked this card as a Call target and are still live or held.
 *
 * Distinct from listTaskRuns({cardId}), which filters on the run's OWNER.
 * A Call runs inline in the caller's run, so a card used only as a callee
 * (CL1 inside CL0) owns no runs and looked idle even while it was the card
 * holding a study.  This asks the other question: who is running me?
 *
 * Callers MUST gate per-block markup on `held_in_callee`.  A hold in a
 * sibling callee is returned as context — this card did take part in a
 * held run — but drawing it on this card's blocks would point at a card
 * that is fine.
 */
export async function getCalleeContext(
  projectId: string, cardId: string,
): Promise<CalleeContext[]> {
  const res = await fetch(
    `${runsBase(projectId)}/callee-context/${encodeURIComponent(cardId)}`,
    { headers: projectHeaders() },
  );
  // A deck page must render with or without this: it is supplementary
  // context, not the card itself.  An older server has no such route.
  if (res.status === 404) return [];
  if (!res.ok) throw new Error(`getCalleeContext failed: ${res.status}`);
  return res.json();
}

/** The validator of the last body received for one run.  Pass the same
 *  object to each getTaskRun call for that run. */
export interface RunValidator { etag: string | null }

export async function getTaskRun(projectId: string, runId: string): Promise<TaskRun>;
/** With a validator: null when the record has not changed since the body
 *  the validator came with (the server answers 304 and sends no body). */
export async function getTaskRun(
  projectId: string, runId: string, validator: RunValidator,
): Promise<TaskRun | null>;
export async function getTaskRun(
  projectId: string, runId: string, validator?: RunValidator,
): Promise<TaskRun | null> {
  const headers: Record<string, string> = { ...projectHeaders() };
  if (validator?.etag) headers['If-None-Match'] = validator.etag;
  const res = await fetch(`${runsBase(projectId)}/${encodeURIComponent(runId)}`, { headers });
  if (validator && res.status === 304) return null;
  if (!res.ok) throw new Error(`getTaskRun ${runId} failed: ${res.status}`);
  if (validator) validator.etag = res.headers?.get?.('ETag') ?? null;
  return res.json();
}

export async function cancelTaskRun(
  projectId: string, runId: string, opts: { force?: boolean } = {},
): Promise<TaskRun> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/cancel`
      + (opts.force ? '?force=true' : ''),
    { method: 'POST', headers: projectHeaders() },
  );
  if (!res.ok) throw new Error(`cancelTaskRun ${runId} failed: ${res.status}`);
  return res.json();
}

export async function pauseTaskRun(
  projectId: string, runId: string,
): Promise<TaskRun> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/pause`,
    { method: 'POST', headers: projectHeaders() },
  );
  if (!res.ok) throw new Error(`pauseTaskRun ${runId} failed: ${res.status}`);
  return res.json();
}

export async function resumeTaskRun(
  projectId: string, runId: string,
): Promise<TaskRun> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/resume`,
    { method: 'POST', headers: projectHeaders() },
  );
  if (!res.ok) throw new Error(`resumeTaskRun ${runId} failed: ${res.status}`);
  return res.json();
}

/**
 * Answer the Ask checkpoint a run is holding at (status
 * 'awaiting_input').  Path matches app/api/task_runs.py
 * ::answer_task_run_ask.
 *
 * ``decision`` is the control-flow verdict — 'approve' continues,
 * 'reject' produces a failed artifact so the enclosing on_failure
 * governs.  ``answer`` is the free-text (or chosen) value bound to the
 * block's ask_variable and threaded into later blocks' context.  The
 * server refuses to pre-answer a checkpoint the run has not reached and
 * enforces first-answer-wins, so a double click cannot change a verdict
 * already acted on.
 */
export async function answerTaskRunAsk(
  projectId: string, runId: string, blockId: string,
  body: { decision: 'approve' | 'reject'; answer?: string; answered_by?: string },
): Promise<TaskRun> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}` +
    `/ask/${encodeURIComponent(blockId)}`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...projectHeaders() },
      body: JSON.stringify(body),
    },
  );
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`answerTaskRunAsk ${runId}/${blockId} failed: ${res.status} ${text}`);
  }
  return res.json();
}

/**
 * Advance a held run by ``count`` block boundaries, then hold again.
 *
 * Differs from resume in that ``pause_requested`` stays set, so the
 * run does not run to completion.  Credits accumulate, so calling this
 * repeatedly queues that many boundary crossings.  Granularity is a
 * block: stepping past a Task runs that entire Task including all its
 * LLM iterations and tool calls.
 *
 * A step on a run that is merely *running* (not yet paused) is
 * meaningful rather than a no-op — the server sets the pause flag too,
 * so the run advances to its next boundary and holds there.
 */
export async function stepTaskRun(
  projectId: string, runId: string, count = 1,
): Promise<TaskRun> {
  const url = new URL(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/step`,
    window.location.origin,
  );
  url.searchParams.set('count', String(count));
  const res = await fetch(url.toString(), {
    method: 'POST', headers: projectHeaders(),
  });
  if (!res.ok) throw new Error(`stepTaskRun ${runId} failed: ${res.status}`);
  return res.json();
}

/** Body for steerTaskRun.  ``index`` is required for a loop block and
 *  ignored for any other — the server resolves it against the card. */
export interface SteerRequest {
  block_id: string;
  index?: number | null;
  text: string;
  /** Also hold at the next block boundary (the Step semantics). */
  hold?: boolean;
}

/**
 * Send a note to a RUNNING block.  Delivered as a user turn before the
 * block's next model round; the run's ``steer_notes`` records whether it
 * was ``delivered`` or ``expired`` (the block finished first).
 *
 * 409 the run is terminal; 404 the block is not in the run's card; 422
 * empty text or a loop block without an index.
 */
export async function steerTaskRun(
  projectId: string, runId: string, body: SteerRequest,
): Promise<TaskRun> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/steer`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...projectHeaders() },
      body: JSON.stringify(body),
    },
  );
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`steerTaskRun ${runId}/${body.block_id} failed: ${res.status} ${text}`);
  }
  return res.json();
}

/**
 * Operator controls currently set on a run's blocks.  Empty against a
 * server that predates the route.
 */
export async function getBlockControls(
  projectId: string, runId: string,
): Promise<BlockControls> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/block-controls`,
    { headers: projectHeaders() },
  );
  if (res.status === 404) return {};
  if (!res.ok) throw new Error(`getBlockControls ${runId} failed: ${res.status}`);
  return (await res.json()).controls ?? {};
}

/**
 * Pause, skip or bypass one block of a live run and everything beneath
 * it; the rest of the run continues.  Returns the run's controls.
 *
 * 409 the run is terminal, has no live executor, or the block already
 * finished; 404 the block is not in the run; 422 an Ask block cannot be
 * skipped.
 */
export async function setBlockControl(
  projectId: string, runId: string, blockId: string,
  action: BlockControlAction,
): Promise<BlockControls> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}` +
    `/blocks/${encodeURIComponent(blockId)}/control`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...projectHeaders() },
      body: JSON.stringify({ action }),
    },
  );
  if (!res.ok) {
    const text = await res.text().catch(() => '');
    throw new Error(`${action} ${blockId} failed: ${res.status} ${text}`);
  }
  return (await res.json()).controls ?? {};
}

/** Remove a block's control: resume a pause, cancel a pending skip, end a bypass. */
export async function clearBlockControl(
  projectId: string, runId: string, blockId: string,
): Promise<BlockControls> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}` +
    `/blocks/${encodeURIComponent(blockId)}/control`,
    { method: 'DELETE', headers: projectHeaders() },
  );
  if (!res.ok) throw new Error(`clearBlockControl ${blockId} failed: ${res.status}`);
  return (await res.json()).controls ?? {};
}

/** Server response for a resume-from-block request. */
export interface ResumeFromResult {
  /** The NEW run.  The source run is left untouched as a record. */
  run: TaskRun;
  /**
   * Binding created for the new run, so a tile renders for it.  Null
   * when the source run had no chat to bind to — the run still executes,
   * it just has no anchor in any conversation.
   */
  binding: TaskBinding | null;
}

/**
 * ``retry`` re-executes the named block; ``continue`` accepts its
 * recorded outcome and starts at the block after it.  Both replay every
 * earlier block from record, so prior deck state is preserved either
 * way — the only difference is whether the named block runs again.
 */
 // ``rerun`` is ``retry`` without banking: a retried parallel replays the
 // branches that finished, a re-run executes every one (and a loop re-plans
 // from iteration 0).
 export type ResumeMode = 'retry' | 'continue' | 'rerun';

/**
 * Re-run a finished run from ``blockId`` onward, replaying the earlier
 * blocks' recorded artifacts instead of re-executing them.
 *
 * Creates a NEW run; the source run stays an immutable record.  The
 * server resolves the target — a block inside a loop body normalizes up
 * to the outermost enclosing loop, because only structural blocks have
 * persisted per-block state — so the resolved id may differ from
 * ``blockId``.  Compare ``result.run`` against what you asked for if
 * that matters to the caller.
 *
 * Errors: 404 unknown run or block not in the run's snapshot; 409 the
 * source run is still running/paused; 422 either the run predates
 * card_snapshot, or ``continue`` was asked for on the last block (there
 * is nothing to continue to, and launching anyway would execute
 * nothing).
 */
export async function resumeRunFromBlock(
  projectId: string, runId: string, blockId: string,
  mode: ResumeMode = 'retry',
): Promise<ResumeFromResult> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}` +
    `/resume-from/${encodeURIComponent(blockId)}` +
    `?mode=${encodeURIComponent(mode)}`,
    { method: 'POST', headers: projectHeaders() },
  );
  if (!res.ok) {
    // The status codes carry distinct, actionable meanings here, so
    // surface the server's own detail rather than a bare code.
    const detail = await res.json().then(b => b?.detail).catch(() => null);
    throw new Error(
      `resumeRunFromBlock ${runId} failed: ${res.status}` +
      (detail ? ` — ${detail}` : ''),
    );
  }
  return res.json();
}

/**
 * ``retry_iteration`` re-runs the named iteration; ``continue_iteration``
 * accepts its recorded result and runs the next one.  Iterations before
 * the resume point replay from record, so the first executed iteration
 * still receives its ``{{previous}}`` / ``{{all}}`` bindings.
 */
export type IterationResumeMode = 'retry_iteration' | 'continue_iteration';

/**
 * Resume a finished run from a point INSIDE a loop.
 *
 * Distinct endpoint rather than a mode on ``resumeRunFromBlock`` because
 * the resume point is an iteration INDEX, which has no block id to name:
 * a loop's iterations share one ``block_states`` entry and are recorded
 * only as ``iteration_summaries``.
 *
 * Errors worth surfacing verbatim — each names an actionable refusal:
 * 404 unknown run, or the block has no recorded state in this run; 409
 * the run is still live; 422 either the run predates ``card_snapshot``,
 * the block is not a loop, the loop is PARALLEL (its iterations do not
 * depend on each other, so there is no ordering to resume into), or the
 * predecessor's full artifact was dropped past the 50-pass retention cap
 * (so ``{{previous}}`` would replay empty).
 */
export async function resumeRunFromIteration(
  projectId: string, runId: string, blockId: string, index: number,
  mode: IterationResumeMode = 'retry_iteration',
): Promise<ResumeFromResult> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}` +
    `/resume-iteration/${encodeURIComponent(blockId)}/${index}` +
    `?mode=${encodeURIComponent(mode)}`,
    { method: 'POST', headers: projectHeaders() },
  );
  if (!res.ok) {
    const detail = await res.json().then(b => b?.detail).catch(() => null);
    throw new Error(
      `resumeRunFromIteration ${runId}#${index} failed: ${res.status}` +
      (detail ? ` — ${detail}` : ''),
    );
  }
  return res.json();
}

export async function deleteTaskRun(
  projectId: string, runId: string,
): Promise<void> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}`,
    { method: 'DELETE', headers: projectHeaders() },
  );
  if (!res.ok && res.status !== 404) {
    throw new Error(`deleteTaskRun ${runId} failed: ${res.status}`);
  }
}

/**
 * Every attempt in a run's lineage, oldest first.
 *
 * The tile collapses a lineage to one threaded tile showing the newest
 * attempt; this feeds the attempt rail that lists the rest.  Always
 * contains at least the requested run.
 *
 * light keeps block statuses and iteration summaries and leaves out
 * artifacts and snapshots, which is all the rail reads.  Whole records
 * were 9.4 MB for one two-attempt lineage.
 */
export async function getRunLineage(
  projectId: string, runId: string, opts?: { light?: boolean },
): Promise<TaskRun[]> {
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/lineage`
      + (opts?.light ? '?light=true' : ''),
    { headers: projectHeaders() },
  );
  if (!res.ok) {
    throw new Error(`getRunLineage ${runId} failed: ${res.status}`);
  }
  return res.json();
}

export async function listIterations(
  projectId: string, runId: string, q: IterationsQuery = {},
): Promise<IterationsResponse> {
  const url = new URL(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}/iterations`,
    window.location.origin,
  );
  if (q.block_id) url.searchParams.set('block_id', q.block_id);
  if (q.status) url.searchParams.set('status', q.status);
  if (q.signature) url.searchParams.set('signature', q.signature);
  if (q.limit != null) url.searchParams.set('limit', String(q.limit));
  if (q.offset != null) url.searchParams.set('offset', String(q.offset));
  if (q.include_artifact) url.searchParams.set('include', 'artifact');
  const res = await fetch(url.toString(), { headers: projectHeaders() });
  if (!res.ok) throw new Error(`listIterations ${runId} failed: ${res.status}`);
  return res.json();
}

export async function getIterationArtifact(
  projectId: string, runId: string, blockId: string, index: number,
  passKey?: string | null,
): Promise<Artifact> {
  const q = passKey ? `?pass_key=${encodeURIComponent(passKey)}` : '';
  const res = await fetch(
    `${runsBase(projectId)}/${encodeURIComponent(runId)}` +
    `/iterations/${encodeURIComponent(blockId)}/${index}${q}`,
    { headers: projectHeaders() },
  );
  if (!res.ok) throw new Error(`getIterationArtifact failed: ${res.status}`);
  return res.json();
}
