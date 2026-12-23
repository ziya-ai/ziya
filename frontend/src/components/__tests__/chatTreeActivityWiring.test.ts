/**
 * Seams between utils/chatTreeActivity, chatTreeChildren.latestActivity and
 * the sidebar.  2026-12-06: a spawn tree whose only running conversation
 * was three levels down looked idle.  Static, like the other wiring tests:
 * MUIChatHistory needs the full context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.join(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');

function slice(start: string, end: string): string {
  const s = src.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = src.indexOf(end, s + start.length);
  expect(e).toBeGreaterThan(s);
  return src.slice(s, e);
}

describe('activity under a conversation reaches the sidebar', () => {
  it('the full build rolls conversation children up before the folder roll-ups', () => {
    const at = src.indexOf('rollUpConversationChildren(rootItems, activeConvIds);');
    expect(at).toBeGreaterThan(-1);
    expect(at).toBeLessThan(src.indexOf(
      'rootItems.forEach(item => { if (item.folder) { rollUpConversationCount(item);'));
    const time = slice('const rollUpLastActivityTime = (', 'const rollUpActiveDescendant = (');
    expect(time).toContain('childActivityTime(child)');
    expect(time).not.toContain('child.conversation.lastAccessedAt || 0');
    const active = slice('const rollUpActiveDescendant = (', '// Apply roll-up before sorting');
    expect(active).toContain('childIsActive(child, activeConvIds)');
  });

  it('the sort-only path recomputes the same fields on its clones', () => {
    const clone = slice('const cloneNode = (node: any', 'const tree = lastTreeDataRef.current.map((n: any) => cloneNode(n));');
    expect(clone).toContain('const t = childActivityTime(child);');
    expect(clone).toContain('childIsActive(c, activeConvIds)');
    expect(clone).toContain('conversationRollup(newChildren, activeConvIds).time');
    expect(clone).toContain('copy.descendantActivityTime = newDescendantTime;');
    expect(clone).toContain('!descendantTimeChanged');
  });

  it("a folded parent's hidden line says when something under it last happened", () => {
    const fn = slice('function flattenVisibleNodes(', '\nconst VIRTUAL_ROW_HEIGHT');
    expect(fn).toContain('hiddenLatest: latestActivity(split.hidden)');
    const row = slice('if (flat.hiddenChildren && flat.hiddenChildrenOf) {', 'if (flat.chainFold) {');
    expect(row).toContain('data-testid="hidden-children-latest"');
    expect(row).toContain('formatRelativeShort(flat.hiddenLatest.at)');
    // Once: 2026-12-11 the block was duplicated and the row read "↳ 2m ↳ 2m".
    expect(row.split('data-testid="hidden-children-latest"').length - 1).toBe(1);
  });
});
