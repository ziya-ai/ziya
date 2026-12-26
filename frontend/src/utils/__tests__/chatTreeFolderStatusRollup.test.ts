/**
 * Folder badge bubbling (design/visual-refresh.md, stage 2 follow-up).
 *
 * A COLLAPSED folder used to show only its count: a conversation inside it
 * that finished while the user was away, is streaming, or has a task run in
 * flight was invisible until the folder was opened.  rollUpFolderStatus
 * aggregates the descendants' status so the folder row can carry the same
 * trailing-slot vocabulary the chat rows use.
 *
 * Rules pinned here:
 *  - unread / processing / run-status counts sum over every descendant
 *    conversation, through nested folders and conversation-anchored children
 *    (delegates, forks);
 *  - the open conversation never counts as unread (it is being read);
 *  - a folder with nothing to report yields null, so the row renders no
 *    empty cluster;
 *  - the component shows the rollup only on collapsed folders (an expanded
 *    folder shows it on the children; repeating it would double-count).
 *
 * The seam tests read MUIChatHistory.tsx as source, as chatTreeFolderBadge
 * .test.ts does, because rendering that component in jest is impractical.
 */
import * as fs from 'fs';
import * as path from 'path';
import { rollUpFolderStatus, FolderStatusContext } from '../chatTreeFolderBadge';

const conv = (id: string, extra: Record<string, unknown> = {}) => ({
  id: `conv-${id}`, conversation: { id, ...extra }, children: undefined as any,
});
const folder = (id: string, children: any[]) => ({ id, folder: { id }, children });

const ctx = (over: Partial<FolderStatusContext> = {}): FolderStatusContext => ({
  currentConversationId: null,
  streamingIds: new Set<string>(),
  runStatusCounts: {},
  ...over,
});

describe('rollUpFolderStatus', () => {
  it('returns null when no descendant has anything to report', () => {
    const f = folder('f', [conv('a'), folder('g', [conv('b')])]);
    expect(rollUpFolderStatus(f, ctx())).toBeNull();
  });

  it('counts unread descendants, excluding the open conversation', () => {
    const f = folder('f', [
      conv('a', { hasUnreadResponse: true }),
      conv('b', { hasUnreadResponse: true }),
      conv('c'),
    ]);
    expect(rollUpFolderStatus(f, ctx())!.unread).toBe(2);
    expect(rollUpFolderStatus(f, ctx({ currentConversationId: 'a' }))!.unread).toBe(1);
  });

  it('counts streaming descendants from the streaming set', () => {
    const f = folder('f', [conv('a'), conv('b')]);
    const r = rollUpFolderStatus(f, ctx({ streamingIds: new Set(['b']) }));
    expect(r).toEqual({ unread: 0, interrupted: 0, failed: 0, posted: 0, processing: 1, waiting: 0, waitingBy: { consent: 0, context: 0, apply: 0, question: 0 }, counts: {} });
  });

  it('sums run-status counts per status across descendants', () => {
    const f = folder('f', [conv('a'), conv('b'), conv('c')]);
    const r = rollUpFolderStatus(f, ctx({
      runStatusCounts: {
        a: { running: 1, done: 2 },
        b: { done: 1, failed: 1 },
        c: { awaiting_input: 1 },
        zzz: { running: 9 },   // not a descendant: must not leak in
      },
    }));
    expect(r!.counts).toEqual({ running: 1, done: 3, failed: 1, awaiting_input: 1 });
  });

  it('walks nested folders and conversation-anchored children', () => {
    const fork = conv('fork', { hasUnreadResponse: true });
    const parent = { ...conv('p'), children: [fork] };
    const f = folder('top', [folder('mid', [folder('deep', [conv('x', { hasUnreadResponse: true })])]), parent]);
    const r = rollUpFolderStatus(f, ctx({ runStatusCounts: { x: { held: 1 } } }));
    expect(r).toEqual({ unread: 2, interrupted: 0, failed: 0, posted: 0, processing: 0, waiting: 0,
      waitingBy: { consent: 0, context: 0, apply: 0, question: 0 }, counts: { held: 1 } });
  });

  it('ignores zero counts and does not mutate the index it reads', () => {
    const index = { a: { done: 0, running: 1 } };
    const frozen = JSON.stringify(index);
    const r = rollUpFolderStatus(folder('f', [conv('a')]), ctx({ runStatusCounts: index }));
    expect(r!.counts).toEqual({ running: 1 });
    expect(JSON.stringify(index)).toBe(frozen);
  });

  it('terminates on a cyclic tree', () => {
    const a: any = folder('a', []);
    const b: any = folder('b', [a]);
    a.children = [b];
    expect(() => rollUpFolderStatus(a, ctx())).not.toThrow();
  });
});

describe('MUIChatHistory consumes the rollup (seam)', () => {
  const src = fs.readFileSync(
    path.join(__dirname, '..', '..', 'components', 'MUIChatHistory.tsx'), 'utf8');

  it('imports rollUpFolderStatus from the badge helpers', () => {
    expect(src).toMatch(/import \{[^}]*rollUpFolderStatus[^}]*\} from '\.\.\/utils\/chatTreeFolderBadge'/);
  });

  it('computes the rollup only for collapsed, non-task-plan folders and passes it to the row', () => {
    const compute = src.match(/const folderRollup = ([^;]*);/);
    expect(compute).not.toBeNull();
    expect(compute![1]).toMatch(/isFolder/);
    expect(compute![1]).toMatch(/!flat\.isExpanded/);
    expect(compute![1]).toMatch(/!isTaskPlanFolder/);
    expect(compute![1]).toMatch(/rollUpFolderStatus\(/);
    expect(src).toMatch(/folderRollup=\{folderRollup\}/);
  });

  it('feeds the rollup the same inputs the chat rows use', () => {
    const compute = src.match(/const folderRollup = ([^;]*);/)![1];
    expect(compute).toMatch(/currentConversationId/);
    expect(compute).toMatch(/streamingIds:\s*streamingConversations/);
    expect(compute).toMatch(/runStatusCounts:\s*runStatusIndex\.conversations/);
  });

  it('renders the rollup gated on !isExpanded and reuses RunStatusGears for the counts', () => {
    // From the gate to the count badge that follows it in the row.  (A lazy
    // match to the first ")}" stopped at the first inner block, before the
    // unread check and the gears.)
    const start = src.indexOf('{isFolder && !isExpanded && folderRollup && (');
    expect(start).toBeGreaterThan(-1);
    const end = src.indexOf('folderBadge({', start);
    expect(end).toBeGreaterThan(start);
    const render = src.slice(start, end);
    expect(render).toMatch(/data-testid="folder-rollup"/);
    expect(render).toMatch(/<RunStatusGears counts=\{folderRollup\.counts\}/);
    expect(render).toMatch(/folderRollup\.unread/);
    expect(render).toMatch(/folderRollup\.processing/);
  });
});


// A collapsed folder showed a green check over a child whose row was amber
// (a diff wait was counted as finished), and one pause chip whatever the
// reason (2026-12-24).
describe('what a collapsed folder is waiting on', () => {
  it('counts each reason, a diff wait and a task question included, and none as finished or processing', () => {
    const f = folder('f', [conv('k'), conv('p'), conv('d'), conv('q'), conv('run')]);
    const r = rollUpFolderStatus(f, ctx({
      streamingIds: new Set(['k', 'p', 'd', 'run']),
      isWaitingOnUser: id => id === 'k' || id === 'p',
      isAwaitingConsent: id => id === 'k',
      isAwaitingApply: id => id === 'd',
      runStatusCounts: { q: { awaiting_input: 2 } },
    }))!;
    expect(r.waitingBy).toEqual({ consent: 1, context: 1, apply: 1, question: 2 });
    expect(r.waiting).toBe(5);
    expect([r.processing, r.unread]).toEqual([1, 0]);
    // Still in the counts: the caller decides what the gear cluster omits.
    expect(r.counts.awaiting_input).toBe(2);
  });

  it('a folder holding only a diff wait still reports, as waiting', () => {
    const r = rollUpFolderStatus(folder('f', [conv('d')]), ctx({
      streamingIds: new Set(['d']), isAwaitingApply: () => true,
    }));
    expect(r).not.toBeNull();
    expect([r!.waiting, r!.waitingBy.apply, r!.unread, r!.processing]).toEqual([1, 1, 0, 0]);
  });

  it('a hold with no reason given is the context card, and a stale entry is nothing', () => {
    const r = rollUpFolderStatus(folder('f', [conv('p'), conv('gone')]), ctx({
      streamingIds: new Set(['p']), isWaitingOnUser: () => true, isAwaitingApply: id => id === 'gone',
    }))!;
    expect(r.waitingBy).toEqual({ consent: 0, context: 1, apply: 0, question: 0 });
  });
});
