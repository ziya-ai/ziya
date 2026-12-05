/**
 * "Recent only" filter for the conversation sidebar.
 *
 * Runs on the OUTPUT of MUIChatHistory's cached tree memo, never inside it:
 * the memo's structural hash, sort-only fast path and folder-count cache
 * guard all assume the cached tree holds every folder, so pruning there
 * would force a full rebuild every render.  Here the full tree stays cached
 * and only the view is narrowed.  Input nodes are never mutated; a node
 * whose children change is shallow-copied.
 */
import type { ConversationFolder } from './types';

export type RecencyWindow = 'all' | '1d' | '7d';

export const RECENCY_WINDOWS: RecencyWindow[] = ['all', '1d', '7d'];

export const RECENCY_WINDOW_MS: Record<RecencyWindow, number> = {
  all: Infinity,
  '1d': 24 * 60 * 60 * 1000,
  '7d': 7 * 24 * 60 * 60 * 1000,
};

export const RECENCY_WINDOW_LABELS: Record<RecencyWindow, string> = {
  all: 'Show all',
  '1d': 'Active in last 24 hours',
  '7d': 'Active in last 7 days',
};

// Global preference, like ZIYA_PINNED_FOLDERS; not keyed by project.
export const RECENCY_STORAGE_KEY = 'ZIYA_CHAT_RECENCY_WINDOW';

export function parseRecencyWindow(value: unknown): RecencyWindow {
  return value === '1d' || value === '7d' ? value : 'all';
}

export function loadRecencyWindow(): RecencyWindow {
  try {
    return parseRecencyWindow(localStorage.getItem(RECENCY_STORAGE_KEY));
  } catch {
    return 'all';
  }
}

/**
 * When the conversation was last written to.  lastActiveAt is the server
 * summary field; a locally hydrated record may only carry lastAccessedAt
 * (syncMerge maps one onto the other), so fall back the same way the row's
 * time label does.
 */
export function conversationActivityAt(conv: { lastActiveAt?: number; lastAccessedAt?: number | null } | null | undefined): number {
  return conv?.lastActiveAt || conv?.lastAccessedAt || 0;
}

/**
 * When the conversation was started.  createdAt is the server summary
 * field (syncMerge carries it onto the local record).  A record that has
 * not synced yet falls back to its first loaded message, except on a shell,
 * which holds only recent messages; and then to its activity time, so an
 * unknown start never hides a row its last write would show.
 */
export function conversationStartedAt(conv: {
  createdAt?: number; lastActiveAt?: number; lastAccessedAt?: number | null;
  _isShell?: boolean; messages?: Array<{ _timestamp?: number }>;
} | null | undefined): number {
  if (conv?.createdAt) return conv.createdAt;
  const first = conv?._isShell ? undefined : conv?.messages?.[0]?._timestamp;
  return (typeof first === 'number' && first > 0 ? first : 0) || conversationActivityAt(conv);
}

// ── Custom range ────────────────────────────────────────────────────────
// Two choices on top of the presets: which time is tested (basis) and
// what it is tested against (the last N units, or two calendar dates).

export type RecencyBasis = 'last' | 'during' | 'first';
export const RECENCY_BASES: RecencyBasis[] = ['last', 'during', 'first'];
export const RECENCY_BASIS_LABELS: Record<RecencyBasis, string> = {
  last: 'Last activity',
  during: 'Lifetime',
  first: 'First activity',
};

export type RecencyUnit = 'hours' | 'days' | 'weeks' | 'months';
export const RECENCY_UNITS: RecencyUnit[] = ['hours', 'days', 'weeks', 'months'];

export interface CustomRecency {
  basis: RecencyBasis;
  mode: 'relative' | 'absolute';
  /** relative: whole number of units back from now. */
  amount: number;
  unit: RecencyUnit;
  /** absolute: local calendar days as YYYY-MM-DD; an empty `to` means "since". */
  from: string;
  to: string;
}

export const DEFAULT_CUSTOM_RECENCY: CustomRecency = {
  basis: 'last', mode: 'relative', amount: 3, unit: 'days', from: '', to: '',
};

// sessionStorage, not localStorage: a custom range lasts for the tab's
// session and the next session returns to the saved preset.
export const RECENCY_CUSTOM_STORAGE_KEY = 'ZIYA_CHAT_RECENCY_CUSTOM';

export interface RecencyRange { start: number; end: number }

const HOUR_MS = 60 * 60 * 1000;
const FIXED_UNIT_MS: Record<Exclude<RecencyUnit, 'months'>, number> = {
  hours: HOUR_MS,
  days: 24 * HOUR_MS,
  weeks: 7 * 24 * HOUR_MS,
};

/** Local midnight of a YYYY-MM-DD day, or null for anything else (including 02-31). */
function parseLocalDay(value: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || '');
  if (!m) return null;
  const [y, mo, d] = [Number(m[1]), Number(m[2]), Number(m[3])];
  const date = new Date(y, mo - 1, d);
  return date.getFullYear() === y && date.getMonth() === mo - 1 && date.getDate() === d ? date : null;
}

/**
 * Bounds of a custom range, or null when it cannot be resolved (the editor
 * disables Apply on null; the filter falls back to the preset).  A relative
 * range has no upper bound, like the presets, so a server stamp slightly
 * ahead of the browser clock is not excluded.
 */
export function resolveCustomRange(c: CustomRecency, now: number): RecencyRange | null {
  if (c.mode === 'relative') {
    if (!Number.isInteger(c.amount) || c.amount <= 0) return null;
    if (c.unit === 'months') {
      const d = new Date(now);
      const day = d.getDate();
      d.setMonth(d.getMonth() - c.amount);
      // 31 March minus one month overflows into March; clamp to month end.
      if (d.getDate() !== day) d.setDate(0);
      return { start: d.getTime(), end: Infinity };
    }
    return { start: now - c.amount * FIXED_UNIT_MS[c.unit], end: Infinity };
  }
  const from = parseLocalDay(c.from);
  if (!from) return null;
  if (!c.to) return { start: from.getTime(), end: Infinity };
  const to = parseLocalDay(c.to);
  if (!to || to.getTime() < from.getTime()) return null;
  // Through the last millisecond of the To day.
  const end = new Date(to.getFullYear(), to.getMonth(), to.getDate() + 1).getTime() - 1;
  return { start: from.getTime(), end };
}

/**
 * 'during' is an overlap test on [start, last write].  It does not show
 * that anything was written inside the range: per-message times are not
 * loaded for sidebar rows.
 */
export function conversationInRange(
  conv: Parameters<typeof conversationStartedAt>[0], basis: RecencyBasis, range: RecencyRange,
): boolean {
  const last = conversationActivityAt(conv);
  if (basis === 'last') return last >= range.start && last <= range.end;
  const first = conversationStartedAt(conv);
  if (basis === 'first') return first >= range.start && first <= range.end;
  return first <= range.end && last >= range.start;
}

const RELATIVE_PREFIX: Record<RecencyBasis, string> = {
  last: 'Active in last', during: 'Open in last', first: 'Started in last',
};
const BETWEEN_PREFIX: Record<RecencyBasis, string> = {
  last: 'Last active', during: 'Open during', first: 'Started',
};
const SINCE_PREFIX: Record<RecencyBasis, string> = {
  last: 'Active since', during: 'Open since', first: 'Started since',
};

function formatDay(value: string, now: number, locale?: string): string {
  const d = parseLocalDay(value);
  if (!d) return value;
  const sameYear = d.getFullYear() === new Date(now).getFullYear();
  return d.toLocaleDateString(locale, sameYear
    ? { month: 'short', day: 'numeric' }
    : { month: 'short', day: 'numeric', year: 'numeric' });
}

/** Caption / tooltip text for an applied custom range. */
export function customRecencyLabel(c: CustomRecency, now: number, locale?: string): string {
  if (c.mode === 'relative') {
    const unit = c.amount === 1 ? c.unit.slice(0, -1) : c.unit;
    return `${RELATIVE_PREFIX[c.basis]} ${c.amount} ${unit}`;
  }
  if (!c.to) return `${SINCE_PREFIX[c.basis]} ${formatDay(c.from, now, locale)}`;
  return `${BETWEEN_PREFIX[c.basis]} ${formatDay(c.from, now, locale)} \u2013 ${formatDay(c.to, now, locale)}`;
}

export function parseCustomRecency(value: unknown): CustomRecency | null {
  if (!value || typeof value !== 'object') return null;
  const v = value as Record<string, unknown>;
  if (!RECENCY_BASES.includes(v.basis as RecencyBasis)) return null;
  if (v.mode !== 'relative' && v.mode !== 'absolute') return null;
  if (!RECENCY_UNITS.includes(v.unit as RecencyUnit)) return null;
  if (typeof v.amount !== 'number' || typeof v.from !== 'string' || typeof v.to !== 'string') return null;
  const c: CustomRecency = {
    basis: v.basis as RecencyBasis, mode: v.mode, amount: v.amount,
    unit: v.unit as RecencyUnit, from: v.from, to: v.to,
  };
  return resolveCustomRange(c, Date.now()) ? c : null;
}

export function loadCustomRecency(): CustomRecency | null {
  try {
    const raw = sessionStorage.getItem(RECENCY_CUSTOM_STORAGE_KEY);
    return raw ? parseCustomRecency(JSON.parse(raw)) : null;
  } catch {
    return null;
  }
}

export function saveCustomRecency(c: CustomRecency | null): void {
  try {
    if (c) sessionStorage.setItem(RECENCY_CUSTOM_STORAGE_KEY, JSON.stringify(c));
    else sessionStorage.removeItem(RECENCY_CUSTOM_STORAGE_KEY);
  } catch { /* storage unavailable */ }
}

export interface RecencyFilterOptions {
  window: RecencyWindow;
  /**
   * Custom range; replaces `window` while set.  One that does not resolve
   * is ignored and `window` applies.
   */
  custom?: CustomRecency | null;
  now: number;
  /** Conversation ids shown regardless of age: current, streaming, running tasks, pinned. */
  exempt: ReadonlySet<string>;
}

export interface RecencyFilterResult {
  nodes: any[];
  /** Conversation rows removed from the view. */
  hiddenConversations: number;
}

function countConversations(nodes: any[], depth = 0): number {
  if (depth > 30) return 0;
  let n = 0;
  for (const node of nodes) {
    if (node.conversation) n++;
    if (node.children?.length) n += countConversations(node.children, depth + 1);
  }
  return n;
}

/**
 * The time test for one conversation, or null when no window is set.
 * Shared by the tree filter below and the sidebar's search results.
 */
export function recencyPredicate(
  opts: Pick<RecencyFilterOptions, 'window' | 'custom' | 'now'>,
): ((conv: any) => boolean) | null {
  const range = opts.custom ? resolveCustomRange(opts.custom, opts.now) : null;
  if (!range && opts.window === 'all') return null;
  const maxAge = RECENCY_WINDOW_MS[opts.window];
  const basis: RecencyBasis = opts.custom?.basis ?? 'last';
  return (conv: any) => range
    ? conversationInRange(conv, basis, range)
    : opts.now - conversationActivityAt(conv) <= maxAge;
}

export function applyRecencyFilter(nodes: any[], opts: RecencyFilterOptions): RecencyFilterResult {
  const range = opts.custom ? resolveCustomRange(opts.custom, opts.now) : null;
  if (!range && opts.window === 'all') return { nodes, hiddenConversations: 0 };
  const maxAge = RECENCY_WINDOW_MS[opts.window];
  const convShown = recencyPredicate(opts)!;
  // Folders use the range's lower bound only: a folder made after a past
  // range ended must still appear, or "New folder" would create a folder
  // the user cannot see.
  const folderShown = (f: ConversationFolder): boolean => {
    const touched = f.updatedAt || f.createdAt || 0;
    return range ? touched >= range.start : opts.now - touched <= maxAge;
  };
  let hidden = 0;

  const walk = (list: any[], depth: number): any[] => {
    if (depth > 30) return list;
    const out: any[] = [];
    for (const node of list) {
      const children: any[] = node.children?.length ? walk(node.children, depth + 1) : [];
      if (node.conversation) {
        const conv = node.conversation;
        const recent = opts.exempt.has(conv.id) || convShown(conv);
        // A stale conversation with visible descendants (forks, TaskPlan
        // folders) stays as their anchor rather than orphaning them.
        if (!recent && children.length === 0) { hidden++; continue; }
        out.push({ ...node, children });
      } else if (node.folder) {
        const f: ConversationFolder = node.folder;
        // A folder created or edited inside the window is shown even when
        // empty, so "New folder" does not vanish the moment it is made.
        const ownRecent = folderShown(f);
        // A pinned folder keeps its row; its stale contents stay filtered.
        if (children.length === 0 && !ownRecent && !node.isPinned) continue;
        out.push({ ...node, children, conversationCount: countConversations(children) });
      } else {
        out.push(node);
      }
    }
    return out;
  };

  return { nodes: walk(nodes, 0), hiddenConversations: hidden };
}
