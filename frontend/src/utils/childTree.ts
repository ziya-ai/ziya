/**
 * The tree status the composer's wait indicator shows: what each
 * conversation under the parent is doing and when it last did anything
 * (app/utils/spawn_digest.py, design/spawn-supervisor.md "Tree status").
 * Ephemeral: polled from /api/v1/chats/{id}/supervisor/wait and never
 * written to the transcript.
 */
import { formatRelativeShort } from './relativeTime';

export interface ChildTreeNode {
  id: string;
  parent: string;
  depth: number;
  title: string;
  state: string;
  activityAt: number | null;
  held: string[];
  waitingOn: string[];
  pokes: number;
  reason: string;
  /** Conversations under this one, at any depth, and how many of them are
   *  running or paused. */
  under: number;
  underRunning: number;
  underPaused: number;
}

export interface ChildTreeRecent {
  at: number;
  action: string;
  node: string | null;
  title: string;
  detail: string;
}

export interface ChildTree {
  nodes: ChildTreeNode[];
  latest: { id: string; title: string; at: number } | null;
  recent: ChildTreeRecent[];
}

export const STATE_LABEL: Record<string, string> = {
  running: 'running',
  waiting: 'waiting on its children',
  reported: 'reported',
  queued: 'queued for a free slot',
  silent: 'ended without reporting; being restarted or reminded',
  failed: 'did not deliver',
  paused: 'paused',
};

/** States in which a conversation still has work ahead of it. */
export const WORKING_STATES: ReadonlySet<string> = new Set(['running', 'waiting', 'queued', 'silent', 'paused']);

const ACTION_LABEL: Record<string, string> = {
  poked: 'restarted or reminded',
  poke_failed: 'could not restart',
  woken: 'resumed with its reports',
  addenda_woken: 'resumed with addenda',
  failed: 'gave up on',
  waiting_on_work: 'left to finish its background work',
  resumed_after_work: 'resumed after its background work',
  cancelled_hung: 'cancelled a hung turn in',
  after_report_ended: 'finished after its report',
  outage: 'model service unreachable',
  outage_resumed: 'resumed after the outage',
  wake_failed: 'could not resume',
  followed_handoff: 'followed a handoff of',
  closed: 'tree finished',
  children_paused: 'paused everything under',
  children_resumed: 'resumed everything under',
  children_stopped: 'stopped everything under',
  branch_paused: 'paused',
  branch_resumed: 'resumed',
  branch_stopped: 'stopped',
  branch_deleted: 'deleted',
};

/** "4m ago", "now", "Dec 3"; "no activity seen" when unknown. */
export function ago(ts: number | null | undefined, now: number = Date.now()): string {
  const short = formatRelativeShort(ts, now);
  if (!short) return 'no activity seen';
  return /^\d/.test(short) ? `${short} ago` : short;
}

/** The tree as sent, or null when it is missing or malformed: the count is
 *  shown either way. */
export function parseTree(raw: unknown): ChildTree | null {
  if (!raw || typeof raw !== 'object' || !Array.isArray((raw as any).nodes)) return null;
  const t = raw as any;
  const strings = (v: unknown) => (Array.isArray(v) ? v.map(String) : []);
  const count = (v: unknown) => (Number.isInteger(v) && (v as number) > 0 ? (v as number) : 0);
  const nodes: ChildTreeNode[] = t.nodes
    .filter((n: any) => n && typeof n.id === 'string' && Number.isInteger(n.depth))
    .map((n: any) => ({
      id: n.id, parent: String(n.parent ?? ''), depth: n.depth, title: String(n.title ?? ''),
      state: String(n.state ?? ''),
      activityAt: typeof n.activityAt === 'number' ? n.activityAt : null,
      held: strings(n.held), waitingOn: strings(n.waitingOn),
      pokes: Number.isInteger(n.pokes) ? n.pokes : 0, reason: String(n.reason ?? ''),
      under: count(n.under), underRunning: count(n.underRunning), underPaused: count(n.underPaused),
    }));
  const latest = t.latest && typeof t.latest.at === 'number'
    ? { id: String(t.latest.id ?? ''), title: String(t.latest.title ?? ''), at: t.latest.at } : null;
  const recent: ChildTreeRecent[] = (Array.isArray(t.recent) ? t.recent : [])
    .filter((r: any) => r && typeof r.at === 'number')
    .map((r: any) => ({
      at: r.at, action: String(r.action ?? ''), node: r.node ? String(r.node) : null,
      title: String(r.title ?? ''), detail: String(r.cause || r.reason || r.kind || r.how || ''),
    }));
  return { nodes, latest, recent };
}

/** What a node row adds after its state and time. */
export function nodeDetails(n: ChildTreeNode): string[] {
  const out: string[] = [];
  const tools = n.held.filter(h => h.startsWith('tool:')).map(h => h.slice(5));
  if (tools.length) out.push(`in a tool call (${tools.join(', ')})`);
  else if (n.held.length) out.push('waiting on a prompt');
  if (n.waitingOn.length) out.push(`waiting on ${n.waitingOn.join(', ')}`);
  if (n.pokes > 0) out.push(`restarted ${n.pokes}×`);
  if (n.state === 'failed' && n.reason) out.push(n.reason);
  return out;
}

/** "5 under it, 4 running, 1 paused"; '' for a conversation with none. */
export function underText(n: ChildTreeNode): string {
  if (!n.under) return '';
  return [`${n.under} under it`,
    n.underRunning ? `${n.underRunning} running` : '',
    n.underPaused ? `${n.underPaused} paused` : ''].filter(Boolean).join(', ');
}

export type RowAction = 'pause' | 'resume' | 'stop' | 'delete';

export const ROW_ACTION_LABEL: Record<RowAction, string> = {
  pause: 'Pause', resume: 'Resume', stop: 'Stop', delete: 'Delete',
};

/** What a row offers.  Each acts on that conversation and everything
 *  under it (app/utils/spawn_supervisor.py). */
export function rowActions(n: ChildTreeNode): RowAction[] {
  const out: RowAction[] = [];
  if (WORKING_STATES.has(n.state) && n.state !== 'paused') out.push('pause');
  if (n.state === 'paused' || n.underPaused > 0) out.push('resume');
  if (WORKING_STATES.has(n.state) || n.underRunning + n.underPaused > 0) out.push('stop');
  out.push('delete');
  return out;
}

/** One line of the supervisor's recent actions. */
export function recentText(r: ChildTreeRecent, conversationId: string, now: number = Date.now()): string {
  const label = ACTION_LABEL[r.action] ?? r.action.replace(/_/g, ' ');
  const who = r.node
    ? ` “${r.node === conversationId ? 'this conversation' : (r.title || 'untitled')}”` : '';
  return `${ago(r.at, now)} · ${label}${who}${r.detail ? ` (${r.detail})` : ''}`;
}
