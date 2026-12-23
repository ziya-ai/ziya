/**
 * Collapsing a conversation's children in the sidebar (utils/chatTreeChildren).
 *
 * 2026-11-22: a parent with 8 or 16 spawned children had no way to put them
 * away, and nothing said why rows came and went.
 *
 * 2026-12-11: collapsing a parent left the whole path to the open
 * conversation listed, so the result depended on what was selected, and
 * folds were opt-in.  The rules under test: every parent starts folded and
 * the default fold keeps the path to the conversation on screen; the user's
 * own collapse hides everything; a folded parent still reports running and
 * unread children; choices are held for the session and not stored.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  CHILD_FOLD_STORAGE_KEY, effectiveChildFold,
  expandAllDescendants, forgetStoredChildFolds, hiddenSummaryParts, latestActivity,
  splitChildren, summarizeChildren, summarizeNodes, withChildFold,
} from '../chatTreeChildren';

const conv = (id: string, children: any[] = [], extra: any = {}) =>
  ({ id: `conv-${id}`, conversation: { id, ...extra }, children });
const folder = (id: string, children: any[] = []) => ({ id, folder: { id }, children });

const ctx = (currentConversationId: string | null = null, active: string[] = []) =>
  ({ currentConversationId, activeIds: new Set(active) });

// parent
//   a (running)      b (unread)      c (idle)
//                                      c1 (idle)   c2 (running)
//   plan (task-plan folder)
const tree = () => conv('p', [
  conv('a'),
  conv('b', [], { hasUnreadResponse: true }),
  conv('c', [conv('c1'), conv('c2')]),
  folder('plan', [conv('d1')]),
]);
const ids = (nodes: any[]) => nodes.map(n => n.id);

describe('summaries', () => {
  it('counts every conversation under the parent once, by state', () => {
    const s = summarizeChildren(tree(), ctx(null, ['a', 'c2']))!;
    // a, b, c, c1, c2 and d1 (inside the folder); 3 direct conversation children.
    expect(s).toEqual({ total: 6, direct: 3, running: 2, unread: 1, idle: 3 });
    expect(s.running + s.unread + s.idle).toBe(s.total);
  });

  it('is null for a node with no conversation children', () => {
    expect(summarizeChildren(conv('x'), ctx())).toBeNull();
    expect(summarizeChildren(conv('x', [folder('f', [conv('y')])]), ctx())).toBeNull();
    expect(summarizeChildren(tree(), ctx())).not.toBeNull();          // control
  });

  it('running wins over unread, and the open conversation is not unread', () => {
    const node = conv('p', [conv('a', [], { hasUnreadResponse: true })]);
    expect(summarizeChildren(node, ctx(null, ['a']))).toMatchObject({ running: 1, unread: 0 });
    expect(summarizeChildren(node, ctx('a'))).toMatchObject({ unread: 0, idle: 1 });
    expect(summarizeChildren(node, ctx())).toMatchObject({ unread: 1, idle: 0 });
  });
});

describe('splitChildren', () => {
  it('with no fold every child is listed', () => {
    const t = tree();
    expect(splitChildren(t, undefined, ctx())).toEqual({ visible: t.children, hidden: [] });
  });

  it('collapsed hides every conversation child and keeps the folder', () => {
    const { visible, hidden } = splitChildren(tree(), 'collapsed', ctx(null, ['a']));
    expect(ids(visible)).toEqual(['plan']);
    expect(ids(hidden)).toEqual(['conv-a', 'conv-b', 'conv-c']);
  });

  it('the default fold hides every child except the path to the conversation on screen', () => {
    const none = splitChildren(tree(), 'default', ctx(null, ['a']));
    expect(ids(none.visible)).toEqual(['plan']);
    expect(ids(none.hidden)).toEqual(['conv-a', 'conv-b', 'conv-c']);
    expect(ids(splitChildren(tree(), 'default', ctx('b')).visible)).toEqual(['conv-b', 'plan']);
    // Held deeper: the child on the path to it stays.
    expect(ids(splitChildren(tree(), 'default', ctx('c1')).visible)).toEqual(['conv-c', 'plan']);
  });

  it("the user's collapse hides the child that holds the conversation on screen too", () => {
    // 2026-12-11: this child stayed, with its whole subtree under it.
    for (const current of ['b', 'c1']) {
      const { visible, hidden } = splitChildren(tree(), 'collapsed', ctx(current));
      expect(ids(visible)).toEqual(['plan']);
      expect(ids(hidden)).toEqual(['conv-a', 'conv-b', 'conv-c']);
    }
    // What is listed does not depend on which conversation is open.
    expect(splitChildren(tree(), 'collapsed', ctx('c1')))
      .toEqual(splitChildren(tree(), 'collapsed', ctx(null)));
  });

  it('finished still lists the child that holds the conversation on screen', () => {
    expect(ids(splitChildren(tree(), 'finished', ctx('c1')).visible)).toEqual(['conv-b', 'conv-c', 'plan']);
  });

  it('finished lists running and unread children, and parents of running ones', () => {
    const { visible, hidden } = splitChildren(tree(), 'finished', ctx(null, ['a', 'c2']));
    expect(ids(visible)).toEqual(['conv-a', 'conv-b', 'conv-c', 'plan']);
    expect(hidden).toEqual([]);
    const quiet = splitChildren(tree(), 'finished', ctx(null, []));
    expect(ids(quiet.visible)).toEqual(['conv-b', 'plan']);
    expect(ids(quiet.hidden)).toEqual(['conv-a', 'conv-c']);
  });

  it('what is hidden is still counted', () => {
    const { hidden } = splitChildren(tree(), 'collapsed', ctx(null, ['a', 'c2']));
    const s = summarizeNodes(hidden, ctx(null, ['a', 'c2']));
    expect(s).toEqual({ total: 5, direct: 3, running: 2, unread: 1, idle: 2 });
    expect(hiddenSummaryParts(s).map(p => p.text)).toEqual(['2 running', '1 unread', '2 idle']);
    expect(hiddenSummaryParts(summarizeNodes([], ctx()))).toEqual([]);
  });

  it('does not mutate the node', () => {
    const t = tree();
    const before = JSON.stringify(t);
    splitChildren(t, 'collapsed', ctx('c1', ['a']));
    summarizeChildren(t, ctx());
    expect(JSON.stringify(t)).toBe(before);
  });
});

describe('fold state', () => {
  it('a parent the user has not touched is in the default fold; open means no fold', () => {
    expect(effectiveChildFold({}, 'conv-p')).toBe('default');
    expect(effectiveChildFold({ 'conv-p': 'open' }, 'conv-p')).toBeUndefined();
    expect(effectiveChildFold({ 'conv-p': 'collapsed' }, 'conv-p')).toBe('collapsed');
    expect(effectiveChildFold({ 'conv-p': 'finished' }, 'conv-p')).toBe('finished');
    expect(effectiveChildFold({ 'conv-p': 'open' }, 'conv-other')).toBe('default');
  });

  it('set, change and clear; unchanged input is returned by identity', () => {
    const a = withChildFold({}, 'conv-p', 'collapsed');
    expect(a).toEqual({ 'conv-p': 'collapsed' });
    expect(withChildFold(a, 'conv-p', 'collapsed')).toBe(a);
    expect(withChildFold(a, 'conv-p', 'finished')).toEqual({ 'conv-p': 'finished' });
    expect(withChildFold(a, 'conv-p', 'open')).toEqual({ 'conv-p': 'open' });
    expect(withChildFold(a, 'conv-p', null)).toEqual({});
    expect(withChildFold(a, 'conv-other', null)).toBe(a);
  });

  it('expandAllDescendants opens the parent and every parent under it only', () => {
    const folds = { 'conv-p': 'collapsed', 'conv-c': 'finished', 'conv-elsewhere': 'collapsed' } as const;
    const next = expandAllDescendants(folds, [conv('root', [tree()]), conv('elsewhere')], 'conv-p');
    // p, c (two children) and the plan folder (one child) are parents;
    // leaves get no entry.
    expect(next).toEqual({
      'conv-elsewhere': 'collapsed', 'conv-p': 'open', 'conv-c': 'open', plan: 'open',
    });
    // Seam: with those choices nothing under p is hidden at any level.
    const t = tree();
    expect(splitChildren(t, effectiveChildFold(next, t.id), ctx()).hidden).toEqual([]);
    const c = t.children[2];
    expect(splitChildren(c, effectiveChildFold(next, c.id), ctx()).hidden).toEqual([]);
    // Control: untouched, the same nodes hide their children.
    expect(splitChildren(c, effectiveChildFold({}, c.id), ctx()).hidden.length).toBe(2);
    // A parent not in the tree: it is still opened.
    expect(expandAllDescendants(folds, [], 'conv-p'))
      .toEqual({ 'conv-c': 'finished', 'conv-elsewhere': 'collapsed', 'conv-p': 'open' });
  });

  it('nothing is stored, and what an earlier version stored is removed', () => {
    const src = fs.readFileSync(path.resolve(__dirname, '..', 'chatTreeChildren.ts'), 'utf8');
    expect(src).not.toContain('localStorage.setItem(');
    expect(src).not.toContain('localStorage.getItem(');
    // jsdom provides localStorage; the node environment has none.
    if (typeof localStorage === 'undefined') {
      const store = new Map<string, string>();
      (global as any).localStorage = {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => { store.set(k, v); },
        removeItem: (k: string) => { store.delete(k); },
      };
    }
    localStorage.setItem(CHILD_FOLD_STORAGE_KEY, '{"conv-p":"collapsed"}');
    forgetStoredChildFolds();
    expect(localStorage.getItem(CHILD_FOLD_STORAGE_KEY)).toBeNull();
  });
});

describe('the newest activity among hidden children (2026-12-06)', () => {
  it('is the newest lastActiveAt at any depth, not when a row was opened', () => {
    const hidden = [
      // Opened recently, but nothing happened in it since: does not count.
      conv('a', [], { lastActiveAt: 1_700_000_001_000, lastAccessedAt: 1_800_000_000_000 }),
      conv('c', [conv('c2', [], { lastActiveAt: 1_700_000_009_000, title: 'Deep' })],
        { lastActiveAt: 1_700_000_000_500 }),
    ];
    expect(latestActivity(hidden)).toEqual({ at: 1_700_000_009_000, id: 'c2', title: 'Deep' });
  });

  it('reads seconds as well as milliseconds, and is null with nothing to show', () => {
    expect(latestActivity([conv('s', [], { lastActiveAt: 1_700_000_009 })])?.at).toBe(1_700_000_009_000);
    expect(latestActivity([conv('none')])).toBeNull();
    expect(latestActivity([])).toBeNull();
  });
});
