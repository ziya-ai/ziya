/**
 * Seams between utils/handoffChains and the sidebar (MUIChatHistory).
 * The util's behaviour is covered in utils/__tests__/handoffChains.test.ts;
 * each hop here is a place where it would be correct and unused:
 *
 *   chain info -> hoist (full build) -> regroup after BOTH sorts
 *   node.handoffChain -> FlatNode.chain -> rails on every kind of row
 *   expandedChains state -> flatten -> fold line -> toggle
 *   bracketed row -> no ⛓ glyph, no ⛓ / ⇢ in the badge
 *
 * Static: the component needs the full context stack to render.
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.resolve(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8')
    .split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

const count = (needle: string) => src.split(needle).length - 1;

describe('handoff chains in the sidebar: wiring', () => {
    it('imports the util once', () => {
        expect(src).toMatch(/import \{[^}]*hoistHandoffChains[^}]*\} from '\.\.\/utils\/handoffChains';/);
        expect(count("from '../utils/handoffChains';")).toBe(2);   // values + types
    });

    it('the full build hoists chains after the branchedFrom nesting, from the same ordinals the badges use', () => {
        expect(src).toContain('const chainInfo = handoffChainInfo(activeConversations as any, segmentOrdinals);');
        const nesting = src.indexOf('const parentId = (conv as any).branchedFrom;');
        const hoist = src.indexOf('hoistHandoffChains(rootItems, convNodeMap, chainInfo);');
        expect(nesting).toBeGreaterThan(-1);
        expect(hoist).toBeGreaterThan(nesting);
    });

    it('a TaskPlan folder anchored to a segment is re-anchored after the whole chain, on both paths', () => {
        // Each re-anchor pass finds the source and then re-finds it after
        // the splice: two lookups per pass, both through the chain helper,
        // or a swarm folder anchored to segment 1 lands between 1 and 2.
        expect(src).toMatch(/import \{[^}]*chainAnchorIndex[^}]*\} from '\.\.\/utils\/handoffChains';/);
        expect(count('chainAnchorIndex(items, `conv-${srcId}`)')).toBe(4);
        expect(count('items.findIndex(n => n.id === `conv-${srcId}`)')).toBe(0);
    });

    it('chains are regrouped after the sort on the full build AND on the sort-only path', () => {
        const fast = src.indexOf('resortRecursive(tree);');
        const full = src.indexOf('let result = sortRecursive(rootItems);');
        expect(fast).toBeGreaterThan(-1);
        expect(full).toBeGreaterThan(fast);
        expect(src.slice(fast, fast + 120)).toContain('regroupHandoffChains(tree);');
        expect(src.slice(full, full + 120)).toContain('regroupHandoffChains(result);');
    });

    it('a visible row carries its chain, and the fold plan runs inside the flatten', () => {
        const fn = src.slice(src.indexOf('function flattenVisibleNodes('), src.indexOf('const VIRTUAL_ROW_HEIGHT'));
        expect(fn).toContain('chain: node.handoffChain,');
        expect(fn).toContain('planChainFolds(nodes, childFolding.expandedChains, childFolding.ctx)');
        expect(fn).toContain('chainFolds?.hidden.has(node.id)');
        expect(fn).toContain('isDivider: true, chainFold,');
        // The recursion passes the same object down, so nested chains fold too.
        expect(fn).toContain('flattenVisibleNodes(children, expandedSet, depth + 1, seen, childFolding)');
    });

    it('the expanded set reaches the flatten and re-runs it', () => {
        // The flatNodes memo: its call and its dependency list.  While a
        // filter is on it passes the filtered folds, so both spell more
        // than the expanded set.
        const start = src.indexOf('const flatNodes = useMemo(');
        expect(start).toBeGreaterThan(-1);
        const memo = src.slice(start, src.indexOf('const flatNodesRef', start));
        const call = memo.slice(memo.indexOf('flattenVisibleNodes('), memo.lastIndexOf('['));
        const deps = memo.slice(memo.lastIndexOf('['));
        expect(call).toMatch(/ctx: childFoldCtx, expandedChains\b/);
        expect(deps).toMatch(/\bexpandedChains\b/);
        expect(deps).toMatch(/\bchildFoldCtx\b/);
        expect(src).toContain('onClick={() => handleToggleChain(fold.rootId)}');
    });

    it('the rail is drawn on conversation rows, the fold line and the hidden-children line', () => {
        expect(src).toContain('const chainRailRows = useMemo(() => familyRails(flatNodesRef.current), [flatNodes]);');
        // Chain and child rails can share a depth on one row; keys must differ.
        expect(src).toContain("key={`rail-${rail.tone || 'chain'}-${rail.depth}`}");
        expect(count('{renderChainRails(index)}')).toBe(3);
        const fold = src.indexOf('data-testid="chain-fold"');
        const hidden = src.indexOf('data-testid="hidden-children-summary"');
        const divider = src.indexOf('data-testid="unfiled-divider"');
        expect(fold).toBeGreaterThan(hidden);
        // The fold line is also isDivider: it must be handled before the
        // unfiled divider's branch, or it would render as "0 unfiled".
        expect(fold).toBeLessThan(divider);
    });

    it('a bracket never suppresses DNA; the ordinal does not repeat the icon', () => {
        expect(src).toContain('const rowInBracket = !!flat.chain;');
        expect(src).toContain('isHandoffContinuation={rowIsContinuation}');
        expect(src).toContain('inHandoffBracket={rowInBracket}');
        expect(src).not.toContain("handoffOrdinal.index > 1 ? '⛓ '");
        expect(src).toMatch(/<span data-testid="handoff-glyph"[^]*?>🧬<\/span>/);
        expect(src).toContain("{!inHandoffBracket && handoffOrdinal.index < handoffOrdinal.total ? ' ⇢' : ''}");
        // Still there for a continuation whose source is not loaded.
        expect(src).toContain('data-testid="handoff-glyph"');
    });

    it('the ordinal badge comes BEFORE the title, so clipping cannot hide it', () => {
        // The title is ellipsis-clipped; a badge after it vanished on a long
        // title, a deep row, or a narrowed panel.
        const label = src.indexOf('{labelText}\n');
        const badge = src.indexOf('{handoffOrdinal && (');
        expect(badge).toBeGreaterThan(-1);
        expect(badge).toBeLessThan(label);
        // Badge, then title, inside the same clipped span.
        expect(src.slice(badge, label)).toContain('{handoffOrdinal.index}/{handoffOrdinal.total}');
        expect(src.slice(badge, label)).toContain('mr: 0.6');
    });
});
