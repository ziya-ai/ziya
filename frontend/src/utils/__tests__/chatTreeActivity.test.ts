/**
 * Activity rising through conversation children (utils/chatTreeActivity).
 *
 * Reported 2026-12-06: a spawn tree whose only running conversation was
 * three levels down sorted as idle for days, inside a folder that did not
 * float either.
 */
import {
  childActivityTime, childIsActive, rollUpConversationChildren,
} from '../chatTreeActivity';
import { sortComparator } from '../chatTreeSort';

const conv = (id: string, t: number, children: any[] = []) =>
  ({ id: `conv-${id}`, conversation: { id, lastActiveAt: t }, children });

// folder F
//   root (t=1000)
//     a (t=2000)
//       g (t=9000, running)
const build = () => {
  const g = conv('g', 9000);
  const a = conv('a', 2000, [g]);
  const root = conv('root', 1000, [a]);
  const folder: any = { id: 'F', folder: { id: 'F' }, children: [root] };
  return { folder, root, a, g };
};

describe('conversation children roll up', () => {
  it('a grandchild\'s time and running state reach the root conversation', () => {
    const { folder, root, a } = build();
    // Control: before the roll-up the root offers only its own time.
    expect(childActivityTime(root)).toBe(1000);
    expect(childIsActive(root, new Set(['g']))).toBe(false);
    rollUpConversationChildren([folder], new Set(['g']));
    expect(a.descendantActivityTime).toBe(9000);
    expect(root.descendantActivityTime).toBe(9000);
    expect(root.hasActiveDescendant).toBe(true);
    // ... and from there to the folder's own roll-up, which reads these.
    expect(childActivityTime(root)).toBe(9000);
    expect(childIsActive(root, new Set(['g']))).toBe(true);
  });

  it('nothing running below leaves the flag off, and a leaf is only itself', () => {
    const { folder, root, g } = build();
    rollUpConversationChildren([folder], new Set());
    expect(root.hasActiveDescendant).toBe(false);
    expect(g.descendantActivityTime).toBeUndefined();
    expect(childIsActive(g, new Set(['g']))).toBe(true);
    expect(childIsActive(folder, new Set(['g']))).toBe(false);   // a folder only by its flag
  });
});

describe('the sort reads them', () => {
  const noBoost = new Map<string, number>();
  const order = (items: any[], active = new Set<string>()) =>
    [...items].sort((x, y) => sortComparator(x, y, noBoost, active)).map(n => n.id);

  it('a root with recent activity below it sorts by that activity', () => {
    const { folder, root } = build();
    const other = conv('other', 5000);
    expect(order([other, root])).toEqual(['conv-other', 'conv-root']);   // control
    rollUpConversationChildren([folder], new Set());
    expect(order([other, root])).toEqual(['conv-root', 'conv-other']);
  });

  it('a root with a running descendant joins the active tier', () => {
    const { folder, root } = build();
    const newer = conv('newer', 99999);
    rollUpConversationChildren([folder], new Set(['g']));
    expect(order([newer, root], new Set(['g']))).toEqual(['conv-root', 'conv-newer']);
  });
});
