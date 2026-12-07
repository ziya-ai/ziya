/**
 * Collapsing a conversation's children in the sidebar (utils/chatTreeChildren).
 *
 * 2026-11-22: a parent with 8 or 16 spawned children had no way to put them
 * away, and nothing said why rows came and went.  The rules under test:
 * nothing folds unless the user folds it; a folded parent still reports
 * running and unread children; the conversation on screen is never hidden.
 */
import {
  CHILD_FOLD_MAX_ENTRIES, CHILD_FOLD_STORAGE_KEY,
  expandAllDescendants, hiddenSummaryParts, latestActivity, loadChildFolds, parseChildFolds,
  saveChildFolds, splitChildren, summarizeChildren, summarizeNodes, withChildFold,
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

  it('collapsed still lists the child that holds the conversation on screen', () => {
    expect(ids(splitChildren(tree(), 'collapsed', ctx('b')).visible)).toEqual(['conv-b', 'plan']);
    // Held deeper: the child on the path to it stays.
    expect(ids(splitChildren(tree(), 'collapsed', ctx('c1')).visible)).toEqual(['conv-c', 'plan']);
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
  it('set, change and clear; unchanged input is returned by identity', () => {
    const a = withChildFold({}, 'conv-p', 'collapsed');
    expect(a).toEqual({ 'conv-p': 'collapsed' });
    expect(withChildFold(a, 'conv-p', 'collapsed')).toBe(a);
    expect(withChildFold(a, 'conv-p', 'finished')).toEqual({ 'conv-p': 'finished' });
    expect(withChildFold(a, 'conv-p', null)).toEqual({});
    expect(withChildFold(a, 'conv-other', null)).toBe(a);
  });

  it('expandAllDescendants clears the parent and everything under it only', () => {
    const folds = { 'conv-p': 'collapsed', 'conv-c': 'finished', 'conv-elsewhere': 'collapsed' } as const;
    expect(expandAllDescendants(folds, [conv('root', [tree()]), conv('elsewhere')], 'conv-p'))
      .toEqual({ 'conv-elsewhere': 'collapsed' });
    // A parent not in the tree: its own fold is still cleared.
    expect(expandAllDescendants(folds, [], 'conv-p'))
      .toEqual({ 'conv-c': 'finished', 'conv-elsewhere': 'collapsed' });
  });

  it('only known fold values are read back', () => {
    expect(parseChildFolds('{"a":"collapsed","b":"finished","c":"open","d":1}'))
      .toEqual({ a: 'collapsed', b: 'finished' });
    for (const bad of ['not json', '[1]', 'null', null, undefined, 7]) {
      expect(parseChildFolds(bad)).toEqual({});
    }
  });

  it('survives a reload, and keeps the newest entries when over the cap', () => {
    // jsdom provides localStorage and does not let it be replaced; the
    // node environment has none.
    if (typeof localStorage === 'undefined') {
      const store = new Map<string, string>();
      (global as any).localStorage = {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => { store.set(k, v); },
        removeItem: (k: string) => { store.delete(k); },
      };
    }
    localStorage.removeItem(CHILD_FOLD_STORAGE_KEY);
    expect(loadChildFolds()).toEqual({});
    saveChildFolds({ 'conv-p': 'finished' });
    expect(localStorage.getItem(CHILD_FOLD_STORAGE_KEY)).toBeTruthy();
    expect(loadChildFolds()).toEqual({ 'conv-p': 'finished' });

    let folds: any = {};
    for (let i = 0; i < CHILD_FOLD_MAX_ENTRIES + 5; i++) folds = withChildFold(folds, `n${i}`, 'collapsed');
    folds = withChildFold(folds, 'n0', 'finished');          // touched again: newest
    saveChildFolds(folds);
    const back = loadChildFolds();
    expect(Object.keys(back).length).toBe(CHILD_FOLD_MAX_ENTRIES);
    expect(back.n0).toBe('finished');
    expect(back.n1).toBeUndefined();
    expect(back[`n${CHILD_FOLD_MAX_ENTRIES + 4}`]).toBe('collapsed');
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
