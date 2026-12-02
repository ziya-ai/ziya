/**
 * deckRunPaneModel — pure helpers behind the Task Cards dialog's run pane.
 *
 * Two jobs:
 *
 *  1. Which runs a card has.  A Call executes its target inline in the
 *     caller's run, so a card that only runs as a callee owns no run
 *     records; its entries come from the callers' runs (CalleeContext).
 *
 *  2. The run as a thread: one section per block, and which section is
 *     open.  The pane shows one block's output at a time, so its length
 *     follows what is being read, not how long the run has been going.
 */

import type { Block } from '../../types/task_card';
import type {
  BlockStatus, CalleeContext, IterationSummary, TaskRun,
} from '../../types/task_run';
import { isLiveRun, needsAttention } from './deckRunIndex';
import {
  flattenBlocks, isLoopBlock, resolveBlockStatus, type LoopPosition,
} from './runMapModel';
import { recoveryTarget } from './recoveryTarget';
import { holdLabel, positionOf, type HoldChain } from './holdChain';

// ── Run entries ───────────────────────────────────────────────

export interface DeckRunEntry {
  runId: string;
  status: string;
  /** Epoch ms used for ordering and the age label. */
  at: number;
  attempt?: number | null;
  /** Card that owns the run, when it is not this card. */
  callerCardId?: string;
  /** This card's tree as the caller's run recorded it. */
  calleeRoot?: Block | null;
  conversationId?: string | null;
}

/**
 * A card's runs: its own, then the runs it is being called inside.
 * Deduplicated by run id (own record wins), newest first within each
 * group.
 */
export function buildRunEntries(
  ownRuns: ReadonlyArray<TaskRun>,
  callee: ReadonlyArray<CalleeContext>,
): DeckRunEntry[] {
  const out: DeckRunEntry[] = [];
  const seen = new Set<string>();
  for (const r of ownRuns) {
    if (!r?.id || seen.has(r.id)) continue;
    seen.add(r.id);
    out.push({
      runId: r.id, status: r.status, at: r.created_at,
      attempt: r.attempt ?? null,
      conversationId: r.source_conversation_id ?? null,
    });
  }
  const called = [...callee].sort((a, b) => (b.updated_at ?? 0) - (a.updated_at ?? 0));
  for (const c of called) {
    if (!c?.run_id || seen.has(c.run_id)) continue;
    seen.add(c.run_id);
    out.push({
      runId: c.run_id, status: c.run_status, at: c.updated_at ?? 0,
      callerCardId: c.caller_card_id,
      calleeRoot: c.callee_root ?? null,
      conversationId: c.source_conversation_id ?? null,
    });
  }
  return out;
}

/** True when any entry is held, failed, partial or still executing. */
export function entriesWantEyes(entries: ReadonlyArray<DeckRunEntry>): boolean {
  return entries.some(e => needsAttention(e.status) || isLiveRun(e.status));
}

/**
 * The run shown when a card is opened: a live one, else one that needs
 * attention, else the first listed.  Live outranks attention because a
 * retry in flight supersedes the failed attempt it came from.
 */
export function defaultEntryId(
  entries: ReadonlyArray<DeckRunEntry>,
): string | null {
  const live = entries.find(e => isLiveRun(e.status));
  if (live) return live.runId;
  const attn = entries.find(e => needsAttention(e.status));
  if (attn) return attn.runId;
  return entries[0]?.runId ?? null;
}

// ── Thread ────────────────────────────────────────────────────

export interface ThreadSection {
  block: Block;
  depth: number;
  status: BlockStatus;
  isLoop: boolean;
  /** Enclosing loop, for a direct child of a loop body. */
  loop?: LoopPosition;
  /**
   * Innermost loop this block sits anywhere beneath (through a Parallel,
   * or a Call's target).  The executor tags everything produced under a
   * loop with that loop's id and iteration index, so this is where the
   * block's output is recorded.
   */
  ownerLoopId?: string;
  /** Set when the row belongs to a card reached through a Call. */
  viaCall?: string;
  durationMs: number | null;
}

export interface ThreadFocus {
  blockId: string;
  /** Loop iteration; null for a block that is not a loop. */
  index: number | null;
  passKey: string | null;
}

/** One section per visible block of ``root``, in execution order. */
export function buildThread(
  root: Block | null | undefined,
  run: TaskRun | null,
  liveStatuses: Record<string, string> = {},
): ThreadSection[] {
  const loops: Array<{ depth: number; id: string }> = [];
  return flattenBlocks(root, 0, run?.call_snapshots).map(row => {
    while (loops.length && loops[loops.length - 1].depth >= row.depth) loops.pop();
    const ownerLoopId = loops.length ? loops[loops.length - 1].id : undefined;
    const isLoop = isLoopBlock(row.block);
    if (isLoop) loops.push({ depth: row.depth, id: row.block.id });
    const st = run?.block_states?.[row.block.id];
    const dur = st?.artifact?.duration_ms
      ?? (st?.started_at != null && st?.completed_at != null
        ? st.completed_at - st.started_at : null);
    return {
      block: row.block,
      depth: row.depth,
      status: resolveBlockStatus(row.block.id, liveStatuses, run, row.loop),
      isLoop,
      ...(row.loop ? { loop: row.loop } : {}),
      ...(ownerLoopId ? { ownerLoopId } : {}),
      ...(row.viaCall ? { viaCall: row.viaCall } : {}),
      durationMs: typeof dur === 'number' && dur >= 0 ? dur : null,
    };
  });
}

/**
 * The iteration of a loop worth opening: one in flight, else the last
 * that failed, else the last recorded.  "Last" is array order, which is
 * the order iterations sealed in.
 */
export function pickIteration(
  summaries: ReadonlyArray<IterationSummary> | undefined,
  runningIndices: ReadonlyArray<number> = [],
): { index: number; passKey: string | null } | null {
  const all = summaries ?? [];
  if (runningIndices.length > 0) {
    const last = all[all.length - 1];
    return {
      index: Math.max(...runningIndices),
      passKey: last?.pass_key ?? null,
    };
  }
  for (let i = all.length - 1; i >= 0; i--) {
    if (all[i].status === 'failed') {
      return { index: all[i].index, passKey: all[i].pass_key ?? null };
    }
  }
  const last = all[all.length - 1];
  return last ? { index: last.index, passKey: last.pass_key ?? null } : null;
}

/**
 * The section a block's output is shown under.  A loop body's output is
 * recorded against the loop and an iteration index, never against the
 * body block, so any block beneath a loop resolves to the innermost one.
 */
export function focusFor(
  section: ThreadSection,
  run: TaskRun | null,
  runningIndices: ReadonlyArray<number> = [],
): ThreadFocus {
  const loopId = section.isLoop
    ? section.block.id
    : (section.ownerLoopId ?? section.loop?.id);
  if (!loopId) return { blockId: section.block.id, index: null, passKey: null };
  const blockId = loopId;
  const it = pickIteration(
    run?.block_states?.[blockId]?.iteration_summaries, runningIndices);
  return { blockId, index: it?.index ?? null, passKey: it?.passKey ?? null };
}

/** Blocks that run other blocks and record no output of their own. */
const NO_OWN_OUTPUT: ReadonlySet<string> = new Set([
  'group', 'parallel', 'call', 'schedule',
]);

/** Which running block following should open. */
export interface FollowHint {
  /** Time of the newest event per output-owning block id (liveActivity). */
  activity?: Record<string, number>;
  /** Block already being followed; kept for as long as it is running. */
  keep?: string | null;
}

/**
 * Time of the newest event of each block's running iterations, keyed by
 * the id output is recorded under.  Server clock, seconds; only compared.
 */
export function liveActivity(
  iterations: ReadonlyArray<{
    blockId?: string; status: string;
    events: ReadonlyArray<{ ts?: number }>;
  }>,
): Record<string, number> {
  const out: Record<string, number> = {};
  for (const it of iterations) {
    if (it.status !== 'running' || !it.blockId) continue;
    const ts = it.events[it.events.length - 1]?.ts;
    const at = typeof ts === 'number' ? ts : 0;
    if (!(it.blockId in out) || at > out[it.blockId]) out[it.blockId] = at;
  }
  return out;
}

/**
 * The section open by default: what is running, else where a stopped run
 * stopped, else the last block that finished.  Null when the run has not
 * reached any block of this tree — including a hold that belongs to a
 * different card of the same study.
 *
 * Among running blocks that produce output: the one already being
 * followed (``hint.keep``), else the one with the newest output
 * (``hint.activity``), else the first that has any.  A container is
 * opened only when nothing beneath it is running.
 * Running comes first because a block that failed earlier in a run that
 * is still going is not where the run is.
 */
export function defaultFocus(
  sections: ReadonlyArray<ThreadSection>,
  run: TaskRun | null,
  runningByBlock: Record<string, number[]> = {},
  hint: FollowHint = {},
): ThreadFocus | null {
  if (!run || sections.length === 0) return null;
  const pick = (s: ThreadSection | undefined) => {
    if (!s) return null;
    const f = focusFor(s, run);
    return focusFor(s, run, runningByBlock[f.blockId] ?? []);
  };
  const live = sections.filter(s => s.status === 'running');
  const owning = live.filter(s => !NO_OWN_OUTPUT.has(s.block.block_type));
  const ownerOf = (s: ThreadSection) => focusFor(s, run).blockId;
  const kept = hint.keep
    ? owning.find(s => ownerOf(s) === hint.keep) : undefined;
  let recent: ThreadSection | undefined;
  let newest = -Infinity;
  for (const s of owning) {
    const at = hint.activity?.[ownerOf(s)];
    if (at != null && at > newest) { newest = at; recent = s; }
  }
  const streaming = owning.find(
    s => (runningByBlock[ownerOf(s)]?.length ?? 0) > 0);
  const running = pick(kept ?? recent ?? streaming ?? owning[0] ?? live[0]);
  if (running) return running;
  const target = recoveryTarget(run);
  if (target) {
    const hit = pick(sections.find(s => s.block.id === target.blockId));
    if (hit) return hit;
  }
  for (let i = sections.length - 1; i >= 0; i--) {
    if (['done', 'failed', 'held', 'partial'].includes(sections[i].status)) {
      return pick(sections[i]);
    }
  }
  return null;
}

export function sameFocus(
  a: ThreadFocus | null, b: ThreadFocus | null,
): boolean {
  return !!a && !!b && a.blockId === b.blockId && a.index === b.index
    && (a.passKey ?? null) === (b.passKey ?? null);
}

/** "14s", "1m 48s", "1h 48m". */
export function formatElapsed(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return '';
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  return `${Math.floor(m / 60)}h ${m % 60}m`;
}

// ── Outline markers ───────────────────────────────────────────

/** What the definition outline shows for one block of the shown run. */
export interface OutlineMarker {
  /** Block status, as a STATUS_GLYPHS key. */
  status: string;
  /** Position relative to a hold, when the run is held in this tree. */
  badge?: 'held' | 'holding' | 'blocked';
  title?: string;
}

const NOT_RUN: ReadonlySet<string> = new Set(['queued', 'cancelled', 'skipped']);

/**
 * Per-block markers for the definition outline, from the run the run
 * pane is showing.  A hold is marked only when the held block is in this
 * tree: a hold in another card of the same study is that card's to show.
 */
export function outlineMarkers(
  sections: ReadonlyArray<ThreadSection>,
  chain: HoldChain,
): Record<string, OutlineMarker> {
  const out: Record<string, OutlineMarker> = {};
  const holdHere = chain.isHeld && !!chain.heldBlockId
    && sections.some(s => s.block.id === chain.heldBlockId);
  for (const s of sections) {
    const id = s.block.id;
    if (!id) continue;
    const pos = holdHere ? positionOf(chain, id) : 'none';
    const title = pos === 'none' ? undefined : (holdLabel(chain, pos) ?? undefined);
    if (pos === 'local') out[id] = { status: 'held', badge: 'held', title };
    else if (pos === 'descendant') out[id] = { status: 'held', badge: 'holding', title };
    // The derivation calls every block off the hold path an ancestor,
    // including ones that finished before the hold; only a block that
    // never ran was stopped by it.
    else if (pos === 'ancestor' && NOT_RUN.has(s.status)) {
      out[id] = { status: s.status, badge: 'blocked', title };
    }
    else out[id] = { status: s.status };
  }
  return out;
}
