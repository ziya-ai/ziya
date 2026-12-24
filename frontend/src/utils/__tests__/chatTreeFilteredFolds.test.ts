/**
 * A filter and the child folds, composed as the sidebar composes them:
 * filter the tree, then list each parent's children through its fold.
 *
 * 2026-12-23: with a filter on, a match deep in a spawn tree was kept by
 * the filter and then hidden again by the default fold, which lists only
 * the child holding the OPEN conversation.  The list showed the top-level
 * row and nothing under it.  While a filter is on, a parent the user has
 * not touched is open: the filter has already removed what does not match.
 */
import { applyFlagFilter, EMPTY_FLAG_FILTER } from '../chatTreeFlagFilter';
import { effectiveChildFold, splitChildren } from '../chatTreeChildren';
import type { ChildFolds } from '../chatTreeChildren';

const conv = (id: string, children: any[] = [], extra: any = {}) =>
  ({ id: `conv-${id}`, conversation: { id, ...extra }, children });

// root
//   a
//     x (red)     y            z
//                                deep (red)
const tree = () => [conv('root', [conv('a', [
  conv('x', [], { flagColor: 'red' }),
  conv('y'),
  conv('z', [conv('deep', [], { flagColor: 'red' })]),
])])];

const red = { ...EMPTY_FLAG_FILTER, colors: ['red'] };

/** Conversation ids listed, in order: what flattenVisibleNodes does with a fold. */
function listed(nodes: any[], folds: ChildFolds, unfolded: boolean, current: string | null = null): string[] {
  const ctx = { currentConversationId: current, activeIds: new Set<string>() };
  const out: string[] = [];
  const walk = (list: any[]) => {
    for (const n of list) {
      out.push(n.conversation.id);
      if (!n.children?.length) continue;
      walk(splitChildren(n, effectiveChildFold(folds, n.id, unfolded), ctx).visible);
    }
  };
  walk(nodes);
  return out;
}

describe('a filtered tree is listed unfolded', () => {
  const filtered = () => applyFlagFilter(tree(), { filter: red, exempt: new Set<string>() }).nodes;

  it('the filter keeps the path to each match and drops the peer that does not match', () => {
    // Control for the tests below: the rows are there to be listed.
    expect(listed(filtered(), {}, true)).toEqual(['root', 'a', 'x', 'z', 'deep']);
    expect(listed(tree(), {}, true)).toContain('y');
  });

  it('the default fold alone lists only the top level (the defect)', () => {
    expect(listed(filtered(), {}, false)).toEqual(['root']);
  });

  it('unfolded by default: every match and its path, with no open conversation needed', () => {
    const rows = listed(filtered(), {}, true);
    expect(rows).toEqual(['root', 'a', 'x', 'z', 'deep']);
    expect(rows).not.toContain('y');
  });

  it('the open conversation is kept by the filter and listed with its path, without its peers', () => {
    const nodes = applyFlagFilter(tree(), { filter: { ...EMPTY_FLAG_FILTER, colors: ['blue'] }, exempt: new Set(['y']) }).nodes;
    expect(listed(nodes, {}, true, 'y')).toEqual(['root', 'a', 'y']);
  });

  it('a collapse made in the filtered view still holds', () => {
    expect(listed(filtered(), { 'conv-z': 'collapsed' }, true)).toEqual(['root', 'a', 'x', 'z']);
    expect(listed(filtered(), { 'conv-a': 'finished' }, true)).toEqual(['root', 'a']);
  });
});

describe('effectiveChildFold with unfoldedByDefault', () => {
  it('only changes the fold of a parent the user has not touched', () => {
    expect(effectiveChildFold({}, 'conv-p', true)).toBeUndefined();
    expect(effectiveChildFold({}, 'conv-p', false)).toBe('default');
    expect(effectiveChildFold({}, 'conv-p')).toBe('default');
    expect(effectiveChildFold({ 'conv-p': 'collapsed' }, 'conv-p', true)).toBe('collapsed');
    expect(effectiveChildFold({ 'conv-p': 'finished' }, 'conv-p', true)).toBe('finished');
    expect(effectiveChildFold({ 'conv-p': 'open' }, 'conv-p', true)).toBeUndefined();
  });
});
