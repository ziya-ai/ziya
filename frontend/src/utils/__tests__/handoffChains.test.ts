/**
 * Handoff chains are listed at one depth and joined by a bracket
 * (design/conversation-handoff.md, "Chat list").  Nesting one level per hop
 * clipped titles by the fourth segment.
 *
 * The tree here is built the way MUIChatHistory builds it: every node at
 * root, the generic branchedFrom nesting, then hoistHandoffChains, a sort,
 * then regroupHandoffChains.
 */
import {
    CHAIN_FOLD_MIN, chainAnchorIndex, chainFoldLabel, chainRails, chainRailStyle, familyRails, handoffChainInfo,
    hoistHandoffChains, planChainFolds, regroupHandoffChains,
} from '../handoffChains';

type Conv = { id: string; branchedFrom?: string; lineageKind?: string; handedOffTo?: string;
    spawnedBy?: string; hasUnreadResponse?: boolean; t?: number };

/** a -> a2 -> ... -> aN, linked on all three fields. */
function chain(prefix: string, n: number): Conv[] {
    const ids = Array.from({ length: n }, (_, i) => (i === 0 ? prefix : `${prefix}${i + 1}`));
    return ids.map((id, i) => ({
        id,
        ...(i > 0 ? { lineageKind: 'handoff', branchedFrom: ids[i - 1] } : {}),
        ...(i < n - 1 ? { handedOffTo: ids[i + 1] } : {}),
    }));
}

function build(convs: Conv[]) {
    const nodes = new Map<string, any>();
    const root: any[] = [];
    for (const c of convs) {
        const node = { id: `conv-${c.id}`, conversation: c, children: [] as any[] };
        nodes.set(c.id, node);
        root.push(node);
    }
    // The generic nesting pass: every branchedFrom child under its source.
    for (const c of convs) {
        const child = nodes.get(c.id);
        const parent = c.branchedFrom ? nodes.get(c.branchedFrom) : undefined;
        if (!parent || parent === child) continue;
        const i = root.indexOf(child);
        if (i !== -1) { root.splice(i, 1); parent.children.push(child); }
    }
    const chains = handoffChainInfo(convs);
    const moved = hoistHandoffChains(root, nodes, chains);
    return { root, nodes, chains, moved };
}

const ids = (items: any[]) => items.map(n => n.conversation.id);

describe('handoffChainInfo', () => {
    it('gives every segment its chain root and position', () => {
        const info = handoffChainInfo(chain('a', 3));
        expect(info.get('a')).toEqual({ rootId: 'a', index: 1, total: 3 });
        expect(info.get('a3')).toEqual({ rootId: 'a', index: 3, total: 3 });
    });

    it('has no entry for a continuation whose source is not loaded, a fork, or a spawned child', () => {
        const info = handoffChainInfo([
            { id: 'orphan', lineageKind: 'handoff', branchedFrom: 'missing' },
            { id: 't' },
            { id: 'f', lineageKind: 'fork', branchedFrom: 't' },
            { id: 's', lineageKind: 'handoff', branchedFrom: 't', spawnedBy: 't' },
        ]);
        expect(info.size).toBe(0);
    });
});

describe('hoistHandoffChains', () => {
    it('puts a four-segment chain at one depth, where nesting had it four deep', () => {
        // Control: the nesting pass alone leaves one root holding everything.
        const nestedOnly = (() => {
            const convs = chain('a', 4);
            const nodes = new Map<string, any>();
            const root: any[] = [];
            convs.forEach(c => { const n = { id: c.id, conversation: c, children: [] as any[] }; nodes.set(c.id, n); root.push(n); });
            convs.forEach(c => {
                const p = c.branchedFrom ? nodes.get(c.branchedFrom) : undefined;
                if (p) { root.splice(root.indexOf(nodes.get(c.id)), 1); p.children.push(nodes.get(c.id)); }
            });
            return root;
        })();
        expect(nestedOnly).toHaveLength(1);
        expect(nestedOnly[0].children[0].children[0].children).toHaveLength(1);

        const { root, moved } = build(chain('a', 4));
        expect(ids(root)).toEqual(['a', 'a2', 'a3', 'a4']);
        expect(moved).toBe(3);
        for (const n of root) expect(n.children).toEqual([]);
        expect(root[2].handoffChain).toEqual({ rootId: 'a', index: 3, total: 4 });
    });

    it('children of every segment move under the last one, so the segments stack with nothing between', () => {
        // A continuation takes over its source's role; a fork of segment 1
        // listed between segments 1 and 2 split the chain.
        const convs = [...chain('a', 3),
            { id: 'f', lineageKind: 'fork', branchedFrom: 'a' },
            { id: 's', lineageKind: 'fork', branchedFrom: 'a2' }];
        const { root, nodes } = build(convs);
        expect(ids(root)).toEqual(['a', 'a2', 'a3']);
        expect(ids(nodes.get('a').children)).toEqual([]);
        expect(ids(nodes.get('a2').children)).toEqual([]);
        expect(ids(nodes.get('a3').children)).toEqual(['f', 's']);
        expect(nodes.get('f').handoffChain).toBeUndefined();
    });

    it('a row anchored to a segment goes after the whole chain', () => {
        const convs = [...chain('a', 3), { id: 'x' }];
        const { root } = build(convs);
        regroupHandoffChains(root);                       // as after the sidebar's sort
        expect(ids(root)).toEqual(['a', 'a2', 'a3', 'x']);
        // Anchored to segment 1: after segment 3.
        expect(chainAnchorIndex(root, 'conv-a')).toBe(2);
        expect(chainAnchorIndex(root, 'conv-a2')).toBe(2);
        // Not in a chain: after itself.  Absent: -1.
        expect(chainAnchorIndex(root, 'conv-x')).toBe(3);
        expect(chainAnchorIndex(root, 'conv-nope')).toBe(-1);
    });

    it('a chain that starts from a fork stays under the fork\'s source, at one depth there', () => {
        const convs = [
            { id: 't' },
            { id: 'f', lineageKind: 'fork', branchedFrom: 't', handedOffTo: 'g' },
            { id: 'g', lineageKind: 'handoff', branchedFrom: 'f', handedOffTo: 'h' },
            { id: 'h', lineageKind: 'handoff', branchedFrom: 'g' },
        ];
        const { root, nodes } = build(convs);
        expect(ids(root)).toEqual(['t']);
        expect(ids(nodes.get('t').children)).toEqual(['f', 'g', 'h']);
    });

    it('a superseded continuation is not in the chain and stays nested, under the last segment', () => {
        const convs = [
            { id: 'a', handedOffTo: 'b2' },
            { id: 'b1', lineageKind: 'handoff', branchedFrom: 'a' },
            { id: 'b2', lineageKind: 'handoff', branchedFrom: 'a' },
        ];
        const { root, nodes } = build(convs);
        expect(ids(root)).toEqual(['a', 'b2']);
        expect(ids(nodes.get('a').children)).toEqual([]);
        expect(ids(nodes.get('b2').children)).toEqual(['b1']);
        expect(nodes.get('b1').handoffChain).toBeUndefined();
    });

    it('a segment with no node in the tree does not strand the rest', () => {
        const convs = chain('a', 3);
        const nodes = new Map<string, any>();
        const root: any[] = [];
        for (const c of convs.filter(c => c.id !== 'a2')) {
            const n = { id: c.id, conversation: c, children: [] as any[] };
            nodes.set(c.id, n); root.push(n);
        }
        hoistHandoffChains(root, nodes, handoffChainInfo(convs));
        expect(ids(root)).toEqual(['a', 'a3']);
    });
});

describe('regroupHandoffChains', () => {
    const byRecency = (a: any, b: any) => (b.conversation.t ?? 0) - (a.conversation.t ?? 0);

    it('a sort that scatters a chain is undone, and the chain ranks by its newest segment', () => {
        const convs: Conv[] = [...chain('a', 3), { id: 'x' }, { id: 'y' }];
        const t: Record<string, number> = { a: 10, a2: 20, a3: 90, x: 50, y: 5 };
        convs.forEach(c => { c.t = t[c.id]; });
        const { root } = build(convs);
        root.sort(byRecency);
        expect(ids(root)).toEqual(['a3', 'x', 'a2', 'a', 'y']);      // scattered
        regroupHandoffChains(root);
        expect(ids(root)).toEqual(['a', 'a2', 'a3', 'x', 'y']);
    });

    it('a chain whose newest segment is older than a neighbour sorts below it', () => {
        const convs: Conv[] = [...chain('a', 2), { id: 'x' }];
        const t: Record<string, number> = { a: 10, a2: 20, x: 50 };
        convs.forEach(c => { c.t = t[c.id]; });
        const { root } = build(convs);
        regroupHandoffChains(root.sort(byRecency));
        expect(ids(root)).toEqual(['x', 'a', 'a2']);
    });

    it('regroups inside children and leaves lists without chains alone', () => {
        const convs = [
            { id: 't' },
            { id: 'f', lineageKind: 'fork', branchedFrom: 't', handedOffTo: 'g' },
            { id: 'g', lineageKind: 'handoff', branchedFrom: 'f' },
            { id: 'z', lineageKind: 'fork', branchedFrom: 't' },
        ];
        const { root, nodes } = build(convs);
        const kids = nodes.get('t').children;
        kids.splice(0, kids.length, nodes.get('g'), nodes.get('z'), nodes.get('f'));
        regroupHandoffChains(root);
        expect(ids(kids)).toEqual(['f', 'g', 'z']);
        const plain = [{ id: '1' }, { id: '2' }];
        expect(regroupHandoffChains(plain as any)).toBe(plain);
        expect(plain.map(p => p.id)).toEqual(['1', '2']);
    });
});

describe('planChainFolds', () => {
    const none = new Set<string>();
    const ctx = (current: string | null, active: string[] = []) =>
        ({ currentConversationId: current, activeIds: new Set(active) });

    it('a chain under the threshold is listed whole', () => {
        const { root } = build(chain('a', CHAIN_FOLD_MIN - 1));
        const plan = planChainFolds(root, none);
        expect(plan.hidden.size).toBe(0);
        expect(plan.markers.size).toBe(0);
    });

    it('a long chain keeps its first segment and last two, behind one line', () => {
        const { root } = build(chain('a', 16));
        const plan = planChainFolds(root, none);
        expect(Array.from(plan.hidden)).toEqual(
            Array.from({ length: 13 }, (_, i) => `conv-a${i + 2}`));
        expect(plan.markers.size).toBe(1);
        const m = plan.markers.get('conv-a2')!;
        expect(m).toMatchObject({ rootId: 'a', from: 2, to: 14, count: 13, expanded: false });
        expect(chainFoldLabel(m)).toBe('13 segments (2\u201314)');
    });

    it('the open conversation and a running or unread segment are never hidden', () => {
        const convs = chain('a', 10);
        convs[6].hasUnreadResponse = true;                    // a7
        const { root } = build(convs);
        const plan = planChainFolds(root, none, ctx('a4', ['a5']));
        for (const id of ['conv-a4', 'conv-a5', 'conv-a7']) expect(plan.hidden.has(id)).toBe(false);
        expect(Array.from(plan.hidden)).toEqual(['conv-a2', 'conv-a3', 'conv-a6', 'conv-a8']);
        expect(Array.from(plan.markers.keys())).toEqual(['conv-a2', 'conv-a6', 'conv-a8']);
        expect(chainFoldLabel(plan.markers.get('conv-a2')!)).toBe('2 segments (2\u20133)');
        expect(chainFoldLabel(plan.markers.get('conv-a6')!)).toBe('segment 6');
    });

    it('a child of a middle segment lives under the last one, so it never holds the middle open', () => {
        const convs = [...chain('a', 8), { id: 'f', lineageKind: 'fork', branchedFrom: 'a3' }];
        const { root, nodes } = build(convs);
        expect(ids(nodes.get('a8').children)).toEqual(['f']);
        expect(planChainFolds(root, none, ctx('f')).hidden.has('conv-a3')).toBe(true);
        // Control: the segment itself being open keeps it listed.
        expect(planChainFolds(root, none, ctx('a3')).hidden.has('conv-a3')).toBe(false);
        expect(chainFoldLabel(planChainFolds(root, none).markers.get('conv-a2')!)).toBe('5 segments (2\u20136)');
    });

    it('an expanded chain hides nothing and keeps one line to fold it again', () => {
        const { root } = build(chain('a', 8));
        const plan = planChainFolds(root, new Set(['a']));
        expect(plan.hidden.size).toBe(0);
        expect(plan.markers.size).toBe(1);
        expect(plan.markers.get('conv-a2')).toMatchObject({ from: 2, to: 6, count: 5, expanded: true });
    });

    it('two long chains side by side fold separately', () => {
        const { root } = build([...chain('a', 6), ...chain('b', 6)]);
        // Hoisting alone interleaves the two (a, b, a2, b2, ...); the list
        // the planner sees has been sorted and regrouped.
        expect(ids(root).slice(0, 4)).toEqual(['a', 'b', 'a2', 'b2']);
        regroupHandoffChains(root);
        const plan = planChainFolds(root, new Set(['b']));
        expect(Array.from(plan.markers.keys())).toEqual(['conv-a2', 'conv-b2']);
        expect(plan.hidden.has('conv-a3')).toBe(true);
        expect(plan.hidden.has('conv-b3')).toBe(false);
    });
});

describe('chainRails', () => {
    const seg = (rootId: string, index: number, depth = 0) =>
        ({ depth, chain: { rootId, index, total: 9 } });
    const kinds = (rails: ReturnType<typeof chainRails>) => rails.map(r => r.map(x => `${x.kind}@${x.depth}`).join('+'));

    it('runs from the first listed segment to the last, through the rows between', () => {
        const rows = [{ depth: 0 }, seg('a', 1), seg('a', 2), { depth: 1 }, { depth: 0 }, seg('a', 9), { depth: 0 }];
        expect(kinds(chainRails(rows))).toEqual(['', 'start@0', 'mid@0', 'mid@0', 'mid@0', 'end@0', '']);
    });

    it('a chain with one listed segment has no rail', () => {
        expect(kinds(chainRails([seg('a', 3), { depth: 0 }]))).toEqual(['', '']);
    });

    it('a chain nested inside another chain carries both rails', () => {
        const rows = [seg('a', 1), seg('b', 1, 1), seg('b', 2, 1), seg('a', 2)];
        expect(kinds(chainRails(rows))).toEqual(['start@0', 'mid@0+start@1', 'mid@0+end@1', 'end@0']);
    });

    it('the rail sits left of the row icon at its depth and has a cap at each end', () => {
        const start = chainRailStyle({ kind: 'start', depth: 2 });
        expect(start.left).toBe(46);
        expect(start.top).toBe('50%');
        expect(start.borderTop).toBeDefined();
        const end = chainRailStyle({ kind: 'end', depth: 0 });
        expect(end.bottom).toBe('50%');
        expect(end.borderBottom).toBeDefined();
        const mid = chainRailStyle({ kind: 'mid', depth: 0 });
        expect([mid.top, mid.bottom, mid.borderTop, mid.borderBottom]).toEqual([0, 0, undefined, undefined]);
    });
});

describe('familyRails', () => {
    // Rows shaped like the sidebar's FlatNode.
    const c = (id: string, depth: number, extra: any = {}) => ({ depth, node: { conversation: { id } }, ...extra });
    const show = (rails: ReturnType<typeof familyRails>) =>
        rails.map(r => r.map(x => `${x.tone || 'chain'}:${x.kind}@${x.depth}`).join('+'));

    it('hangs a child rail from a parent down its children, ending on the last', () => {
        const rows = [c('p', 0), c('c1', 1), c('c2', 1), c('q', 0)];
        expect(show(familyRails(rows))).toEqual(['', 'child:mid@0', 'child:end@0', '']);
    });

    it('the chain rail closes at the last segment; the children get their own rail below it', () => {
        const chain = (i: number) => ({ rootId: 'a', index: i, total: 2 });
        const rows = [c('a', 0, { chain: chain(1) }), c('a2', 0, { chain: chain(2) }), c('k', 1), c('z', 0)];
        expect(show(familyRails(rows))).toEqual(['chain:start@0', 'chain:end@0', 'child:end@0', '']);
    });

    it('each parent gets a rail at its own depth', () => {
        const rows = [c('p', 0), c('c', 1), c('g', 2), c('h', 1)];
        expect(show(familyRails(rows))).toEqual(['', 'child:mid@0', 'child:mid@0+child:end@1', 'child:end@0']);
    });

    it('runs to the hidden-children line; folders and dividers start none', () => {
        const rows = [c('p', 0), { depth: 1, isDivider: true, node: null },
            { depth: 0, isFolder: true, node: {} }, c('in-folder', 1), { depth: 0, isDivider: true, node: null }];
        expect(show(familyRails(rows))).toEqual(['', 'child:end@0', '', '', '']);
    });

    it('a child rail sits on the parent\'s indent guide, fainter than the chain rail, with no top cap', () => {
        const mid = chainRailStyle({ kind: 'mid', depth: 1, tone: 'child' });
        expect(mid.left).toBe(42);
        expect([mid.top, mid.bottom, mid.borderTop]).toEqual([0, 0, undefined]);
        const end = chainRailStyle({ kind: 'end', depth: 0, tone: 'child' });
        expect([end.bottom, end.borderBottomLeftRadius]).toEqual(['50%', 5]);
        expect(Number(mid.opacity)).toBeLessThan(Number(chainRailStyle({ kind: 'mid', depth: 1 }).opacity));
    });
});
