/**
 * Regression: renaming a conversation in a project with NO folders did not
 * change the sidebar label.
 *
 * The tree memo in MUIChatHistory has a zero-folder branch that compares the
 * cached tree's conversation ids with the current ones.  When they matched
 * it returned the cached tree outright, so reuse was judged on membership
 * alone and never reached the two-level hash (whose structural half includes
 * `title`).  A rename changes no ids: React state held the new title (which
 * is why re-opening the editor showed it) while the row kept rendering the
 * cached node.name.  Every conversation in a folder-less project was
 * affected; conversations in projects with folders took the hash path and
 * renamed fine.
 *
 * Static, like the other tree-cache tests here: rendering the virtualized
 * tree needs the full context stack.  The hash's title sensitivity itself is
 * covered by utils/__tests__/chatTreeHash.test.ts; this pins the seam — that
 * the zero-folder branch hands the decision to that hash instead of
 * short-circuiting it.
 */
import * as fs from 'fs';
import * as path from 'path';

import { computeStructuralHash } from '../../utils/chatTreeHash';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');
const code = SRC.split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

function slice(start: string, end: string): string {
  const s = code.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = code.indexOf(end, s);
  expect(e).toBeGreaterThan(s);
  return code.slice(s, e);
}

describe('folder-less project: rename reaches the tree', () => {
  const branch = () => slice(
    'if (safeFolders.length === 0 && safeConversations.length > 0) {',
    'const structuralHash = computeStructuralHash(safeFolders, safeConversations);',
  );

  it('the zero-folder branch never returns the cached tree on id membership alone', () => {
    const b = branch();
    // The old short-circuit.  Any early return inside this branch would
    // bypass the structural hash, so none is allowed.
    expect(b).not.toContain('return lastTreeDataRef.current;');
    // A bare `return;` cannot hand back a tree: the branch has one, the
    // depth guard inside its `collect` helper.  Any return with a value is
    // an early exit from the memo.
    expect(b).not.toMatch(/\breturn\b(?!;)/);
    expect(b).not.toMatch(/\breturn\s+\S/);
  });

  it('still invalidates when the cache belongs to another set, and only then', () => {
    const b = branch();
    // Positive control: the branch is still live and still clears the cache
    // when the ids differ (cross-project switch, membership change).
    expect(b).toContain('lastTreeDataRef.current = [];');
    expect(b).toContain('lastTreeDataInputsRef.current = 0;');
    // ...and that clearing is gated on the cache NOT being for this set.
    expect(b).toMatch(/if \(!cacheIsForThisSet\) \{/);
    expect(b).toMatch(/cachedFolderCount === 0;/);
  });

  it('the hash fast-exit is what decides reuse after the branch', () => {
    // The fall-through lands on the two-level hash, whose fast exit is the
    // only remaining place the cached tree is returned unchanged.
    const after = slice(
      'const structuralHash = computeStructuralHash(safeFolders, safeConversations);',
      'lastSortHashRef.current = sortHash;',
    );
    expect(after).toContain('if (structuralHash === lastTreeDataInputsRef.current');
    expect(after).toContain('return lastTreeDataRef.current;');
  });

  it('a rename with no folders changes the structural hash the fall-through consults', () => {
    // Behavioural half of the seam: with zero folders and the same id set,
    // the only thing distinguishing the cached build from the current one
    // is the hash, so it must move on a title change.
    const convs = (title: string) => [
      { id: 'c1', title, folderId: null, isActive: true },
      { id: 'c2', title: 'Other', folderId: null, isActive: true },
    ];
    const before = computeStructuralHash([], convs('Old name'));
    const after = computeStructuralHash([], convs('New name'));
    expect(after).not.toBe(before);
    // And with nothing changed the fast exit is reachable (same hash).
    expect(computeStructuralHash([], convs('Old name'))).toBe(before);
  });
});
