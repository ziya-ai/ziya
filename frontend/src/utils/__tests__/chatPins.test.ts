/**
 * stableIdSet keeps the sidebar's pinned-id sets referentially stable.
 * They are derived from `conversations` / `folders`, which change identity
 * on every streamed chunk; a new Set each time would invalidate the tree
 * memo and the recency filter on every chunk.
 */
import { stableIdSet } from '../chatPins';

describe('stableIdSet', () => {
  it('returns the previous set when membership is unchanged', () => {
    const prev = new Set(['a', 'b']);
    expect(stableIdSet(prev, ['b', 'a'])).toBe(prev);
    expect(stableIdSet(prev, new Set(['a', 'b']))).toBe(prev);
  });

  it('returns a new set when an id is added, removed or swapped', () => {
    const prev = new Set(['a', 'b']);
    const added = stableIdSet(prev, ['a', 'b', 'c']);
    expect(added).not.toBe(prev);
    expect([...added].sort()).toEqual(['a', 'b', 'c']);
    const removed = stableIdSet(prev, ['a']);
    expect(removed).not.toBe(prev);
    expect([...removed]).toEqual(['a']);
    // Same size, different members.
    const swapped = stableIdSet(prev, ['a', 'c']);
    expect(swapped).not.toBe(prev);
    expect([...swapped].sort()).toEqual(['a', 'c']);
  });

  it('ignores duplicates in the input and never mutates the previous set', () => {
    const prev = new Set(['a']);
    expect(stableIdSet(prev, ['a', 'a'])).toBe(prev);
    stableIdSet(prev, ['x', 'y']);
    expect([...prev]).toEqual(['a']);
  });

  it('empty stays the same empty set', () => {
    const prev = new Set<string>();
    expect(stableIdSet(prev, [])).toBe(prev);
  });
});
