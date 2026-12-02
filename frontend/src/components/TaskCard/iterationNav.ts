/**
 * iterationNav — the list behind the run pane's iteration stepper.
 *
 * One entry per iteration of a loop: those recorded, those running, and,
 * only when the loop's count is known (a for_each roster persists
 * ``planned_iterations``), those not started.  How many iterations a loop
 * will run is not always knowable (an until loop, a count resolved late),
 * so nothing is invented without a planned count.
 *
 * An entry is ``openable`` when selecting it shows something: it is
 * running, its artifact was kept, or its output streamed this session.
 * The stepper's arrows move between openable entries only.
 */
import type { IterationSummary } from '../../types/task_run';

export type NavStatus = 'passed' | 'failed' | 'cancelled' | 'running' | 'pending';

export interface NavEntry {
  index: number;
  /** Enclosing-loop pass (IterationSummary.pass_key); null at top level. */
  passKey: string | null;
  status: NavStatus;
  /** The body task's name resolved for this iteration, when recorded. */
  label?: string;
  durationMs?: number;
  openable: boolean;
  replayed?: boolean;
}

export interface IterationNav {
  entries: NavEntry[];
  /** Iterations planned for a pass, or null when not known. */
  planned: number | null;
  /** Iterations of the current (last) pass that have finished. */
  done: number;
  counts: Record<NavStatus, number>;
  multiPass: boolean;
}

export interface NavPosition {
  index: number | null;
  passKey?: string | null;
}

export interface NavOptions {
  /** Indices in flight; they belong to the last pass. */
  runningIndices?: ReadonlyArray<number>;
  /** Indices of the last pass with output streamed this session. */
  liveIndices?: ReadonlyArray<number>;
  planned?: number | null;
}

export function buildIterationNav(
  summaries: ReadonlyArray<IterationSummary> | undefined,
  opts: NavOptions = {},
): IterationNav {
  const order: Array<string | null> = [];
  const groups = new Map<string | null, Map<number, IterationSummary>>();
  for (const s of summaries ?? []) {
    const k = s.pass_key ?? null;
    if (!groups.has(k)) { groups.set(k, new Map()); order.push(k); }
    // A re-run of an iteration is appended; the later record stands.
    groups.get(k)!.set(s.index, s);
  }
  if (order.length === 0) { order.push(null); groups.set(null, new Map()); }
  const last = order[order.length - 1];
  const running = new Set(opts.runningIndices ?? []);
  const liveIdx = new Set(opts.liveIndices ?? []);
  const planned = opts.planned != null && opts.planned > 0 ? opts.planned : null;

  const entries: NavEntry[] = [];
  const counts: Record<NavStatus, number> = {
    passed: 0, failed: 0, cancelled: 0, running: 0, pending: 0,
  };
  let done = 0;
  for (const k of order) {
    const recorded = groups.get(k)!;
    const isLast = k === last;
    const indices = new Set<number>(recorded.keys());
    if (isLast) {
      running.forEach(i => indices.add(i));
      if (planned != null) for (let i = 0; i < planned; i++) indices.add(i);
    }
    for (const i of [...indices].sort((a, b) => a - b)) {
      const s = recorded.get(i);
      let entry: NavEntry;
      if (isLast && running.has(i)) {
        entry = { index: i, passKey: k, status: 'running', openable: true };
      } else if (s) {
        entry = {
          index: i, passKey: k, status: s.status,
          openable: !!s.has_artifact || (isLast && liveIdx.has(i)),
          durationMs: s.duration_ms,
          ...(s.replayed ? { replayed: true } : {}),
        };
        if (isLast) done++;
      } else {
        entry = { index: i, passKey: k, status: 'pending', openable: false };
      }
      if (s?.resolved_name) entry.label = s.resolved_name;
      counts[entry.status]++;
      entries.push(entry);
    }
  }
  return { entries, planned, done, counts, multiPass: order.length > 1 };
}

/** Position of ``at`` in ``nav.entries``, or -1. */
export function entryPosition(nav: IterationNav, at: NavPosition): number {
  if (at.index == null) return -1;
  return nav.entries.findIndex(e =>
    e.index === at.index && e.passKey === (at.passKey ?? null));
}

/**
 * The nearest openable entry before (-1) or after (+1) ``from``; null at
 * the end.  With nothing selected: the first openable going forward, the
 * last going back.
 */
export function stepIteration(
  nav: IterationNav, from: NavPosition, dir: 1 | -1,
): NavEntry | null {
  const at = entryPosition(nav, from);
  const start = at >= 0 ? at + dir : (dir > 0 ? 0 : nav.entries.length - 1);
  for (let i = start; i >= 0 && i < nav.entries.length; i += dir) {
    if (nav.entries[i].openable) return nav.entries[i];
  }
  return null;
}

/** The slice of a long list drawn around position ``at``. */
export function windowEntries(
  entries: ReadonlyArray<NavEntry>, at: number, radius = 100,
): { before: number; shown: NavEntry[]; after: number } {
  const centre = at >= 0 ? at : entries.length - 1;
  const lo = Math.max(0, centre - radius);
  const hi = Math.min(entries.length, centre + radius + 1);
  return { before: lo, shown: entries.slice(lo, hi), after: entries.length - hi };
}
