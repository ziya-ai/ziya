/**
 * Seams between utils/chatTreeChildren (unit-tested on its own) and the
 * sidebar.  Each hop is a place where a correct helper could be left
 * uncalled: the flatten pass, the row, the row's menu, and persistence.
 * Static, like the other wiring tests: MUIChatHistory needs the full
 * context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = path.resolve(__dirname, '..', '..');
const src = fs.readFileSync(path.join(SRC, 'components', 'MUIChatHistory.tsx'), 'utf8');

function slice(start: string, end: string): string {
  const s = src.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = src.indexOf(end, s + start.length);
  expect(e).toBeGreaterThan(s);
  return src.slice(s, e);
}

describe('child conversations can be folded from the sidebar', () => {
  it('the flatten pass applies the fold and reports what it hid', () => {
    const fn = slice('function flattenVisibleNodes(', '\nconst VIRTUAL_ROW_HEIGHT');
    expect(fn).toContain('summarizeChildren(node, childFolding.ctx)');
    // Every parent is folded unless the session's choices say otherwise.
    // ... and, while a filter is on, open unless the user folded it.
    expect(fn).toContain('effectiveChildFold(childFolding.folds, node.id, childFolding.unfolded)');
    expect(fn).not.toContain('childFolding.folds[node.id]');
    expect(fn).toContain('splitChildren(node, childFold, childFolding.ctx)');
    expect(fn).toContain('hiddenChildren: summarizeNodes(split.hidden, childFolding.ctx)');
    // The summary line is not a conversation row.
    expect(fn).toMatch(/node: null, isDivider: true,\s*hiddenChildren:/);
    // The fold is carried into nested levels.
    expect(fn).toContain('flattenVisibleNodes(children, expandedSet, depth + 1, seen, childFolding)');
  });

  it('the list is flattened with the saved folds and the live state', () => {
    // The options object also carries the handoff-chain state (expandedChains);
    // what matters here is that the saved folds and the live context are in it
    // and in the memo's dependencies.
    const flat = slice('const flatNodes = useMemo', ');');
    expect(flat).toContain('flattenVisibleNodes(treeDataRef.current, expandedSet, 0, undefined,');
    // A filtered list has its own folds and is unfolded by default.
    expect(flat).toMatch(/\{\s*folds: filtersOn \? filteredChildFolds : childFolds, ctx: childFoldCtx\b[^}]*\bunfolded: filtersOn\s*\}/);
    const deps = slice('const flatNodes = useMemo', ']);');
    expect(deps).toMatch(/\[treeData, expandedSet, childFolds, filteredChildFolds, filtersOn, childFoldCtx\b[^\]]*$/);
    expect(src).toContain('const filtersOn = recencyActive || flagsActive;');
    const ctx = slice('const childFoldCtx = useMemo', 'const flatNodes = useMemo');
    expect(ctx).toContain('streamingConversations.forEach');
    expect(ctx).toContain('runningTaskConversations.forEach');
    expect(ctx).toContain('currentConversationId');
  });

  it('choices start empty each session and are not stored', () => {
    expect(src).toContain('useState<ChildFolds>(() => { forgetStoredChildFolds(); return {}; })');
    expect(src).not.toContain('loadChildFolds');
    expect(src).not.toContain('saveChildFolds');
  });

  it('nothing sets a fold except the user-facing handlers', () => {
    // Both handlers write to the folds of the view on screen: the filtered
    // view's while a filter is on, the plain ones otherwise.
    const pick = 'const setFolds = filtersOnRef.current ? setFilteredChildFolds : setChildFolds;';
    expect(src.split(pick).length - 1).toBe(2);
    expect(src).toContain('setFolds(prev => withChildFold(prev, nodeId, fold))');
    expect(src).toContain('setFolds(prev => expandAllDescendants(prev, treeDataRef.current, nodeId))');
    expect(src.match(/setChildFolds\(/g)).toBeNull();
    // The only direct write to the filtered folds drops them when the last
    // filter is cleared.
    expect(src.match(/setFilteredChildFolds\(/g)?.length).toBe(1);
    expect(src).toContain('if (!filtersOn) setFilteredChildFolds(prev => (Object.keys(prev).length ? {} : prev));');
  });

  it('the row gets its summary, fold and handlers', () => {
    const row = slice('<ChatTreeItem\n', '/>');
    expect(row).toContain('childSummary={flat.childSummary} childFold={flat.childFold}');
    expect(row).toContain('onSetChildFold={handleSetChildFold} onExpandDescendants={handleExpandDescendants}');
  });

  it('the count on the row is a button that toggles the fold', () => {
    const toggle = slice('data-testid="child-fold-toggle"', '</button>');
    expect(src).toMatch(/<button\s+type="button" data-testid="child-fold-toggle"/);
    expect(toggle).toContain("onSetChildFold?.(nodeId, childFold ? 'open' : 'collapsed')");
    expect(toggle).toContain('e.stopPropagation()');
    expect(toggle).toContain('{childSummary.direct}');
  });

  it('the summary line under a folded parent expands it', () => {
    const line = slice('if (flat.hiddenChildren && flat.hiddenChildrenOf) {', 'if (flat.isDivider) {');
    expect(line).toContain('data-testid="hidden-children-summary"');
    expect(line).toContain("handleSetChildFold(foldedParentId, 'open')");
    expect(line).toContain('hiddenSummaryParts(flat.hiddenChildren)');
  });

  it('the row menu offers the folds, on conversation rows', () => {
    const menu = slice('const AntActionMenu = ', 'return <AntMenu items={items}');
    const conv = menu.slice(0, menu.indexOf("key: 'fork'"));
    for (const [key, call] of [
      ['children-expand', "setFold(e, 'open')"],
      ['children-collapse', "setFold(e, 'collapsed')"],
      ['children-finished', "setFold(e, 'finished')"],
      ['children-expand-all', 'onExpandDescendants(nodeId)'],
    ]) {
      const at = conv.indexOf(`key: '${key}'`);
      expect(at).toBeGreaterThan(-1);
      expect(conv.slice(at, at + 260)).toContain(call);
    }
    // And the menu is handed what it needs.
    const pass = slice('dropdownRender={() => <AntActionMenu', '/>}');
    expect(pass).toContain('childSummary={childSummary} childFold={childFold}');
    expect(pass).toContain('onSetChildFold={onSetChildFold} onExpandDescendants={onExpandDescendants}');
  });
});
