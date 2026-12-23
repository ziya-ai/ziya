/**
 * Moving a handoff-chain segment to a folder.
 *
 * The sidebar places each conversation by folderId, then nests it under its
 * branchedFrom source, then hoistHandoffChains lists every chain segment in
 * the list that holds the chain's FIRST segment.  A folderId set on a later
 * segment alone therefore changes nothing on screen ("moved", but the row
 * stays put).  The move has to cover the whole chain
 * (handoffChainSegmentIds), which is what MUIChatHistory.handleMoveConversation
 * does.
 */
import { handoffChainInfo, handoffChainSegmentIds, hoistHandoffChains } from '../handoffChains';

type Conv = { id: string; folderId?: string | null; branchedFrom?: string; lineageKind?: string;
    handedOffTo?: string; spawnedBy?: string };

const a: Conv = { id: 'a', handedOffTo: 'a2' };
const a2: Conv = { id: 'a2', lineageKind: 'handoff', branchedFrom: 'a', handedOffTo: 'a3' };
const a3: Conv = { id: 'a3', lineageKind: 'handoff', branchedFrom: 'a2' };
const kid: Conv = { id: 'kid', lineageKind: 'handoff', branchedFrom: 'a3', spawnedBy: 'a3' };
const loose: Conv = { id: 'loose' };

/** Placement the way MUIChatHistory's full rebuild does it. */
function place(convs: Conv[], folderIds: string[]) {
    const folders = new Map<string, any>(folderIds.map(id => [id, { id, folder: { id }, children: [] as any[] }]));
    const root: any[] = Array.from(folders.values());
    const nodes = new Map<string, any>();
    for (const c of convs) {
        const node = { id: `conv-${c.id}`, conversation: c, children: [] as any[] };
        nodes.set(c.id, node);
        const f = c.folderId ? folders.get(c.folderId) : undefined;
        (f ? f.children : root).push(node);
    }
    const remove = (items: any[], n: any): boolean => {
        const i = items.indexOf(n);
        if (i !== -1) { items.splice(i, 1); return true; }
        return items.some(it => it.children && remove(it.children, n));
    };
    for (const c of convs) {
        const child = nodes.get(c.id);
        const parent = c.branchedFrom ? nodes.get(c.branchedFrom) : undefined;
        if (!parent || parent === child) continue;
        if (remove(root, child)) parent.children.push(child);
    }
    hoistHandoffChains(root, nodes, handoffChainInfo(convs));
    return { root, folder: (id: string) => folders.get(id) };
}

const ids = (items: any[]) => items.map(n => n.id);

describe('handoffChainSegmentIds', () => {
    const all = [a, a2, a3, kid, loose];

    it('returns the whole chain, in order, from any segment', () => {
        expect(handoffChainSegmentIds(all, 'a')).toEqual(['a', 'a2', 'a3']);
        expect(handoffChainSegmentIds(all, 'a2')).toEqual(['a', 'a2', 'a3']);
        expect(handoffChainSegmentIds(all, 'a3')).toEqual(['a', 'a2', 'a3']);
    });

    it('returns only the conversation itself when it is not a chain segment', () => {
        expect(handoffChainSegmentIds(all, 'loose')).toEqual(['loose']);
        // A spawned child carries lineageKind=handoff but is not a segment.
        expect(handoffChainSegmentIds(all, 'kid')).toEqual(['kid']);
        expect(handoffChainSegmentIds(all, 'not-loaded')).toEqual(['not-loaded']);
    });

    it('covers the loaded part of a chain whose first segment is not loaded', () => {
        // a is absent: a2 heads what is loaded, and a3 is drawn beside it.
        expect(handoffChainSegmentIds([a2, a3], 'a3')).toEqual(['a2', 'a3']);
        // Source absent entirely: badged, but there is nothing to move with it.
        expect(handoffChainSegmentIds([a3], 'a3')).toEqual(['a3']);
    });
});

describe('folder placement of a moved chain', () => {
    it('a folderId on one later segment alone leaves the row where it was', () => {
        const { root, folder } = place([a, a2, { ...a3, folderId: 'F' }, kid], ['F']);
        // The defect being guarded: the move "worked" in state, the row did not move.
        expect(ids(folder('F').children)).toEqual([]);
        expect(ids(root)).toEqual(['F', 'conv-a', 'conv-a2', 'conv-a3']);
    });

    it('moving every id handoffChainSegmentIds returns puts the chain and its tree in the folder', () => {
        const convs = [a, a2, a3, kid];
        const moved = new Set(handoffChainSegmentIds(convs, 'a3'));
        const after = convs.map(c => (moved.has(c.id) ? { ...c, folderId: 'F' } : c));
        const { root, folder } = place(after, ['F']);
        expect(ids(root)).toEqual(['F']);
        expect(ids(folder('F').children)).toEqual(['conv-a', 'conv-a2', 'conv-a3']);
        // The spawned child follows its parent without a folderId of its own.
        expect(ids(folder('F').children[2].children)).toEqual(['conv-kid']);
    });
});
