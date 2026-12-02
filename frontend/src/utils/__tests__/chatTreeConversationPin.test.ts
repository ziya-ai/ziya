/**
 * Pinned conversations in the sidebar tree.
 *
 * Two pure pieces carry the behaviour: sortComparator (a pinned
 * conversation leads its siblings but never crosses the folder partition)
 * and applyRecencyFilter (pinned rows survive the age window).  The
 * component hops between them are checked in
 * components/__tests__/chatHistoryConversationPinWiring.test.ts.
 */
import { sortComparator } from '../chatTreeSort';
import { applyRecencyFilter } from '../chatTreeRecency';

const DAY = 24 * 60 * 60 * 1000;
const NOW = 100 * DAY;

const conv = (id: string, at: number, extra: any = {}) => ({
  id: `conv-${id}`,
  conversation: { id, lastAccessedAt: at, lastActiveAt: at, ...extra },
  children: [] as any[],
});
const folder = (id: string, children: any[] = [], extra: any = {}) => ({
  id,
  folder: { id, name: id, createdAt: NOW - 50 * DAY, updatedAt: NOW - 50 * DAY },
  lastActivityTime: 10,
  createdAt: 10,
  children,
  ...extra,
});
const ids = (nodes: any[]) => nodes.map(n => n.id);
const noBoost = new Map<string, number>();
const sortAll = (items: any[], pinned?: Set<string>, active?: Set<string>) =>
  [...items].sort((a, b) => sortComparator(a, b, noBoost, active, pinned)).map(n => n.id);

describe('sortComparator: pinned conversations', () => {
  const items = () => [conv('new', 9000), conv('mid', 5000), conv('old', 100)];

  it('without a pinned set the order is by activity (baseline)', () => {
    expect(sortAll(items())).toEqual(['conv-new', 'conv-mid', 'conv-old']);
  });

  it('a pinned conversation leads its siblings regardless of activity', () => {
    expect(sortAll(items(), new Set(['old']))).toEqual(['conv-old', 'conv-new', 'conv-mid']);
  });

  it('a pinned conversation outranks an actively streaming one', () => {
    expect(sortAll(items(), new Set(['old']), new Set(['mid'])))
      .toEqual(['conv-old', 'conv-mid', 'conv-new']);
  });

  it('two pinned conversations keep activity order between themselves', () => {
    expect(sortAll(items(), new Set(['old', 'mid']))).toEqual(['conv-mid', 'conv-old', 'conv-new']);
  });

  it('a pinned conversation never crosses the folder partition', () => {
    // The "N unfiled" divider needs every root folder ahead of every chat.
    const order = sortAll([conv('pinned', 100), folder('f'), folder('pf', [], { isPinned: true })], new Set(['pinned']));
    expect(order).toEqual(['pf', 'f', 'conv-pinned']);
  });

  it('a pinned id that matches a folder id does not pin the folder', () => {
    const a = folder('a', [], { lastActivityTime: 10 });
    const b = folder('b', [], { lastActivityTime: 9000 });
    expect(sortAll([a, b], new Set(['a']))).toEqual(['b', 'a']);
  });
});

describe('applyRecencyFilter: pinned rows survive the window', () => {
  it('a stale conversation is hidden unless its id is exempt (what the sidebar passes for pins)', () => {
    const tree = [conv('pinned', NOW - 90 * DAY), conv('stale', NOW - 90 * DAY), conv('fresh', NOW - DAY)];
    const bare = applyRecencyFilter(tree, { window: '7d', now: NOW, exempt: new Set() });
    expect(ids(bare.nodes)).toEqual(['conv-fresh']);
    const out = applyRecencyFilter(tree, { window: '7d', now: NOW, exempt: new Set(['pinned']) });
    expect(ids(out.nodes)).toEqual(['conv-pinned', 'conv-fresh']);
    expect(out.hiddenConversations).toBe(1);
  });

  it('a pinned stale conversation keeps its otherwise-empty folder visible', () => {
    const tree = [folder('f', [conv('pinned', NOW - 90 * DAY), conv('stale', NOW - 90 * DAY)])];
    const out = applyRecencyFilter(tree, { window: '7d', now: NOW, exempt: new Set(['pinned']) });
    expect(ids(out.nodes)).toEqual(['f']);
    expect(ids(out.nodes[0].children)).toEqual(['conv-pinned']);
    expect(out.nodes[0].conversationCount).toBe(1);
  });

  it('a pinned folder stays even when every conversation in it is hidden; an unpinned one goes', () => {
    const tree = [
      folder('pinned', [conv('a', NOW - 90 * DAY)], { isPinned: true }),
      folder('plain', [conv('b', NOW - 90 * DAY)]),
    ];
    const out = applyRecencyFilter(tree, { window: '7d', now: NOW, exempt: new Set() });
    expect(ids(out.nodes)).toEqual(['pinned']);
    // The folder is kept as a row; its stale contents are still filtered.
    expect(out.nodes[0].children).toEqual([]);
    expect(out.nodes[0].conversationCount).toBe(0);
    expect(out.hiddenConversations).toBe(2);
  });
});
