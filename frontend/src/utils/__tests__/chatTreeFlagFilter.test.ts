/**
 * @jest-environment jsdom
 *
 * Pin / flag filter for the conversation sidebar (utils/chatTreeFlagFilter.ts).
 * (jsdom: the persistence tests use sessionStorage.)
 *
 * Rules: ticks of one kind widen, different kinds narrow; a pinned folder's
 * contents count as pinned; folders stay only as paths to matches; the
 * exempt (open) conversation and anchors of visible children stay.
 */
import {
  applyFlagFilter, conversationMatchesFlagFilter, countConversationRows, countFlagUsage,
  effectivelyPinnedFolderIds, EMPTY_FLAG_FILTER, FLAG_FILTER_STORAGE_KEY, flagFilterActive,
  flagFilterKinds, loadFlagFilter, parseFlagFilter, saveFlagFilter, toggleId,
} from '../chatTreeFlagFilter';
import { applyRecencyFilter, recencyPredicate } from '../chatTreeRecency';

const conv = (id: string, extra: any = {}, children: any[] = []) => ({
  id: `conv-${id}`, conversation: { id, ...extra }, children,
});
const folder = (id: string, children: any[], extra: any = {}) => ({
  id, folder: { id, name: id }, children, conversationCount: 99, ...extra,
});
const convIds = (nodes: any[]): string[] =>
  nodes.flatMap(n => [...(n.conversation ? [n.conversation.id] : []), ...convIds(n.children || [])]);
const filter = (over: any) => ({ ...EMPTY_FLAG_FILTER, ...over });
const none = new Set<string>();

const TREE = [
  folder('work', [
    conv('red-star', { flagColor: 'red', flags: ['priority'] }),
    conv('blue', { flagColor: 'blue' }),
    conv('plain'),
  ]),
  folder('pinned-folder', [conv('in-pinned')], { isPinned: true }),
  folder('empty', []),
  conv('pinned-red', { pinned: true, flagColor: 'red' }),
  conv('blocked', { flags: ['blocked'] }),
];

describe('applyFlagFilter', () => {
  it('inactive: returns the very same array and hides nothing', () => {
    const r = applyFlagFilter(TREE, { filter: EMPTY_FLAG_FILTER, exempt: none });
    expect(r.nodes).toBe(TREE);
    expect(r.hiddenConversations).toBe(0);
  });

  it('pinned keeps pinned conversations and the contents of pinned folders', () => {
    const r = applyFlagFilter(TREE, { filter: filter({ pinned: true }), exempt: none });
    expect(convIds(r.nodes)).toEqual(['in-pinned', 'pinned-red']);
    expect(r.hiddenConversations).toBe(4);
  });

  it('two colours widen: either one matches', () => {
    const r = applyFlagFilter(TREE, { filter: filter({ colors: ['red', 'blue'] }), exempt: none });
    expect(convIds(r.nodes)).toEqual(['red-star', 'blue', 'pinned-red']);
  });

  it('different kinds narrow: pinned AND red, red AND priority', () => {
    const a = applyFlagFilter(TREE, { filter: filter({ pinned: true, colors: ['red'] }), exempt: none });
    expect(convIds(a.nodes)).toEqual(['pinned-red']);
    const b = applyFlagFilter(TREE, { filter: filter({ colors: ['red'], labels: ['priority', 'blocked'] }), exempt: none });
    expect(convIds(b.nodes)).toEqual(['red-star']);
  });

  it('labels widen among themselves', () => {
    const r = applyFlagFilter(TREE, { filter: filter({ labels: ['priority', 'blocked'] }), exempt: none });
    expect(convIds(r.nodes)).toEqual(['red-star', 'blocked']);
  });

  it('folders stay only as paths to matches, with a recomputed count', () => {
    const r = applyFlagFilter(TREE, { filter: filter({ colors: ['blue'] }), exempt: none });
    expect(r.nodes.map(n => n.id)).toEqual(['work']);
    expect(r.nodes[0].conversationCount).toBe(1);
    // Input untouched.
    expect(TREE[0].children).toHaveLength(3);
    expect(TREE[0].conversationCount).toBe(99);
  });

  it('the exempt conversation stays, and so does an anchor of a visible child', () => {
    const tree = [conv('parent', {}, [conv('child', { flagColor: 'green' })]), conv('open'), conv('other')];
    const r = applyFlagFilter(tree, { filter: filter({ colors: ['green'] }), exempt: new Set(['open']) });
    expect(convIds(r.nodes)).toEqual(['parent', 'child', 'open']);
    expect(r.hiddenConversations).toBe(1);
  });
});

describe('helpers', () => {
  it('conversationMatchesFlagFilter treats a missing record as no flags', () => {
    expect(conversationMatchesFlagFilter(null, EMPTY_FLAG_FILTER)).toBe(true);
    expect(conversationMatchesFlagFilter(null, filter({ pinned: true }))).toBe(false);
    expect(conversationMatchesFlagFilter({}, filter({ pinned: true }), true)).toBe(true);
  });

  it('effectivelyPinnedFolderIds follows parents and survives a cycle', () => {
    const folders: any[] = [
      { id: 'a', pinned: true }, { id: 'b', parentId: 'a' }, { id: 'c', parentId: 'b' },
      { id: 'd' }, { id: 'loop', parentId: 'loop' },
    ];
    expect([...effectivelyPinnedFolderIds(folders)].sort()).toEqual(['a', 'b', 'c']);
  });

  it('counts usage, rows, kinds', () => {
    const usage = countFlagUsage(convIds(TREE).length ? TREE.flatMap(n => n.conversation ? [n.conversation] : n.children.map((c: any) => c.conversation)) : []);
    expect(usage.pinned).toBe(1);
    expect(usage.colors).toEqual({ red: 2, blue: 1 });
    expect(usage.labels).toEqual({ priority: 1, blocked: 1 });
    expect(countConversationRows(TREE)).toBe(6);
    expect(flagFilterKinds(filter({ pinned: true, colors: ['red', 'blue'] }))).toBe(2);
    expect(flagFilterActive(EMPTY_FLAG_FILTER)).toBe(false);
    expect(toggleId(['a'], 'a')).toEqual([]);
    expect(toggleId(['a'], 'b')).toEqual(['a', 'b']);
  });
});

describe('persistence (per tab)', () => {
  beforeEach(() => { sessionStorage.clear(); localStorage.clear(); });

  it('round-trips through sessionStorage only, and removes the key when empty', () => {
    saveFlagFilter(filter({ pinned: true, colors: ['red'], labels: ['priority'] }));
    expect(localStorage.getItem(FLAG_FILTER_STORAGE_KEY)).toBeNull();
    expect(loadFlagFilter()).toEqual({ pinned: true, colors: ['red'], labels: ['priority'] });
    saveFlagFilter(EMPTY_FLAG_FILTER);
    expect(sessionStorage.getItem(FLAG_FILTER_STORAGE_KEY)).toBeNull();
    expect(loadFlagFilter()).toEqual(EMPTY_FLAG_FILTER);
  });

  it('drops ids the catalog does not know, and garbage', () => {
    expect(parseFlagFilter({ pinned: 'yes', colors: ['red', 'mauve'], labels: 'priority' }))
      .toEqual({ pinned: false, colors: ['red'], labels: [] });
    sessionStorage.setItem(FLAG_FILTER_STORAGE_KEY, '{not json');
    expect(loadFlagFilter()).toEqual(EMPTY_FLAG_FILTER);
  });
});

describe('recencyPredicate (shared with search results)', () => {
  const DAY = 24 * 60 * 60 * 1000;
  const NOW = 100 * DAY;
  it('is null with no window, and agrees with the tree filter otherwise', () => {
    expect(recencyPredicate({ window: 'all', now: NOW })).toBeNull();
    const test = recencyPredicate({ window: '7d', now: NOW })!;
    const fresh = { id: 'f', lastActiveAt: NOW - DAY };
    const stale = { id: 's', lastActiveAt: NOW - 30 * DAY };
    expect([test(fresh), test(stale)]).toEqual([true, false]);
    const tree = [{ id: 'conv-f', conversation: fresh, children: [] }, { id: 'conv-s', conversation: stale, children: [] }];
    const r = applyRecencyFilter(tree, { window: '7d', now: NOW, exempt: none });
    expect(r.nodes.map(n => n.conversation.id)).toEqual(['f']);
  });
});
