/**
 * Seam guard for the sidebar pin / flag filter.  utils/chatTreeFlagFilter.ts
 * has its own unit test; this checks each hop in MUIChatHistory: state is
 * tab-scoped, the filter runs on the recency output and feeds the tree the
 * debounce consumes, the Pinned tick removes the recency exemption, the one
 * filter button is not hidden by search, search results are the filtered
 * list, and the strip and footer can clear what they report.  Static, like
 * the other wiring tests.
 */
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');
const code = SRC.split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

function slice(start: string, end: string): string {
  const s = code.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = code.indexOf(end, s);
  expect(e).toBeGreaterThan(s);
  return code.slice(s, e);
}

describe('sidebar pin / flag filter wiring', () => {
  it('state loads from and saves to the tab store', () => {
    expect(code).toMatch(/import \{[^}]*applyFlagFilter[^}]*loadFlagFilter[^}]*saveFlagFilter[^}]*\} from '..\/utils\/chatTreeFlagFilter'/);
    expect(code).toContain('useState<FlagFilter>(() => loadFlagFilter())');
    expect(code).toContain('useEffect(() => { saveFlagFilter(flagFilter); }, [flagFilter]);');
  });

  it('runs on the recency output and is what the tree shows', () => {
    const memo = slice('const flagFiltered = useMemo(', 'const treeDataVisible = flagFiltered.nodes;');
    expect(memo).toContain('applyFlagFilter(recencyFiltered.nodes, { filter: flagFilter, exempt: flagExempt })');
    expect(memo).toMatch(/\[recencyFiltered, flagFilter, flagExempt\]/);
    expect(code).not.toContain('const treeDataVisible = recencyFiltered.nodes;');
    const exempt = slice('const flagExempt = useMemo(', 'const flagFiltered = useMemo(');
    expect(exempt).toContain('currentConversationId ? [currentConversationId] : []');
  });

  it('ticking Pinned makes the time window apply to pinned rows', () => {
    const exempt = slice('const recencyExempt = useMemo(', 'const recencyFiltered = useMemo(');
    expect(exempt).toContain('if (!flagFilter.pinned) pinnedConversations.forEach(id => s.add(id));');
    expect(exempt).toContain('pinnedConversations, flagFilter.pinned]');
  });

  it('one filter button, present while searching, offering pin, colours and labels', () => {
    const header = slice('placeholder="Search conversations..."', '<Tooltip title="New folder">');
    expect(header).toContain('data-testid="chat-filter-button"');
    expect(header).toContain('aria-pressed={filterCount > 0}');
    expect(header).not.toContain('{!searchQuery && (');
    expect(header).not.toContain('{searchQuery && (');
    expect(header).toContain('data-testid="chat-filter-pinned"');
    expect(header).toContain('setFlagFilter(f => ({ ...f, pinned: !f.pinned }))');
    expect(header).toContain('CONVERSATION_FLAG_COLORS.map(c =>');
    expect(header).toContain('colors: toggleId(f.colors, c.id)');
    expect(header).toContain('labels: toggleId(f.labels, l.id)');
    expect(header).toContain('clearAllFilters(); setRecencyMenuAnchor(null);');
    expect(code).toContain('const filterCount = (recencyActive ? 1 : 0) + flagFilterKinds(flagFilter);');
  });

  it('clearing clears time and flags together', () => {
    const clear = slice('const clearAllFilters = useCallback(', '}, []);');
    expect(clear).toContain("setRecencyWindow('all');");
    expect(clear).toContain('setRecencyCustom(null);');
    expect(clear).toContain('setFlagFilter(EMPTY_FLAG_FILTER);');
  });

  it('search results are the filtered list, by the same time test and flag match', () => {
    const memo = slice('const visibleSearchResults = useMemo(', 'const hiddenSearchResults =');
    expect(memo).toContain('if (!recencyActive && !flagsActive) return searchResults;');
    expect(memo).toContain('recencyPredicate({ window: recencyWindow, custom: recencyCustom, now: Date.now() })');
    expect(memo).toContain('conversationMatchesFlagFilter(');
    // Reads the list through the ref (context/__tests__/renderScopeCapture.test.ts).
    expect(memo).toContain('conversationsRef.current.map(');
    const results = slice('{/* Search Results or Tree View */}', ') : searchQuery && !isSearching ? (');
    expect(results).toContain('{visibleSearchResults.map((result) => (');
    expect(results).not.toContain('{searchResults.map(');
    expect(results).toContain('data-testid="chat-search-hidden"');
    expect(results).toContain('onClick={clearAllFilters}');
  });

  it('the strip shows while filtering or searching, with scope, sort and one chip per kind', () => {
    const gateAt = code.lastIndexOf('{(filterCount > 0 || searchQuery) && (', code.indexOf('data-testid="chat-filter-strip"'));
    expect(gateAt).toBeGreaterThan(-1);
    const strip = slice('data-testid="chat-filter-strip"', '{/* Search Results or Tree View */}');
    expect(strip).toContain('onClick={() => setSearchAllProjects(prev => !prev)}');
    expect(strip).toContain('onClick={(e) => setSortMenuAnchor(e.currentTarget)}');
    for (const kind of ['time', 'pinned', 'colors', 'labels']) {
      expect(strip).toContain(`testId="chat-filter-chip-${kind}"`);
    }
    expect(strip).toContain('`${filterTotals.shown} of ${filterTotals.total}`');
    expect(strip).toContain('{filterCount > 1 && (');
  });
});
