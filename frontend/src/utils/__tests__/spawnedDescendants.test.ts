/**
 * What the sidebar removes with a deleted conversation
 * (utils/spawnedDescendants.ts; server side: delete_tree in
 * app/utils/spawn_supervisor.py, tests/test_delete_tree.py).
 *
 * Reported 2026-12-08: deleting a parent removed one row and its children
 * were redrawn at the top level.
 */
import { spawnedDescendantIds } from '../spawnedDescendants';

const tree = [
  { id: 'parent' },
  { id: 'a', spawnedBy: 'parent' },
  { id: 'b', spawnedBy: 'parent' },
  { id: 'a1', spawnedBy: 'a' },
  { id: 'a2', spawnedBy: 'a1' },
  { id: 'fork', branchedFrom: 'parent' },      // a fork: not spawned
  { id: 'stranger' },
];

test('every spawned descendant is listed, at any depth, parents first', () => {
  const ids = spawnedDescendantIds(tree, 'parent');
  expect(new Set(ids)).toEqual(new Set(['a', 'b', 'a1', 'a2']));
  expect(ids.indexOf('a')).toBeLessThan(ids.indexOf('a1'));
  expect(ids.indexOf('a1')).toBeLessThan(ids.indexOf('a2'));
});

test('a child takes only its own children', () => {
  expect(spawnedDescendantIds(tree, 'a')).toEqual(['a1', 'a2']);
  expect(spawnedDescendantIds(tree, 'b')).toEqual([]);
});

test('a fork and an unrelated conversation are never listed', () => {
  const ids = spawnedDescendantIds(tree, 'parent');
  expect(ids).toEqual(expect.arrayContaining(['a']));   // the walk ran
  expect(ids).not.toContain('fork');
  expect(ids).not.toContain('stranger');
});

test('a handed-off segment takes nothing: its children report to the continuation', () => {
  const handed = [
    { id: 'parent', handedOffTo: 'next' },
    { id: 'next' },
    { id: 'child', spawnedBy: 'parent' },
  ];
  expect(spawnedDescendantIds(handed, 'parent')).toEqual([]);
  // The continuation is gone: nothing else owns the children.
  expect(spawnedDescendantIds(handed.filter(c => c.id !== 'next'), 'parent')).toEqual(['child']);
});

test('an unknown id lists nothing, and a spawnedBy cycle ends', () => {
  expect(spawnedDescendantIds(tree, 'missing')).toEqual([]);
  const cycle = [{ id: 'x', spawnedBy: 'y' }, { id: 'y', spawnedBy: 'x' }];
  expect(spawnedDescendantIds(cycle, 'x')).toEqual(['y']);
});
