import { forkLineageFields, handoffSegmentOrdinals, isDirectSpawn } from '../lineage';
import type { HandoffOrdinalLike } from '../lineage';
import { handoffChainInfo } from '../handoffChains';

type Operation = 'child' | 'fork' | 'handoff';
const operations: Operation[] = ['child', 'fork', 'handoff'];

// A fork copies parentage today; supervised handoffs can regain it later.
// Neither is a direct spawn. Child context transport may be fork or handoff.
function create(source: HandoffOrdinalLike, op: Operation, transport: string): HandoffOrdinalLike {
    const id = source.id + '-' + op;
    if (op === 'fork') return { ...source, ...forkLineageFields(source), id };
    if (op === 'child') return {
        id, branchedFrom: source.id, spawnedBy: source.id, lineageKind: transport,
    };
    return {
        id, branchedFrom: source.id, spawnedBy: source.spawnedBy, lineageKind: 'handoff',
    };
}

describe.each(['fork', 'handoff'])('child context transport: %s', transport => {
    for (const first of operations) {
        for (const second of operations) {
            for (const third of operations) {
                test(`${first} → ${second} → ${third}`, () => {
                    let row: HandoffOrdinalLike = { id: 'root' };
                    for (const operation of [first, second, third]) {
                        const parent = row;
                        row = create(parent, operation, transport);
                        expect(row.branchedFrom).toBe(parent.id);
                        expect(isDirectSpawn(row)).toBe(operation === 'child');
                        if (operation !== 'child') expect(row.lineageKind).toBe(operation);
                    }
                });
            }
        }
    }
});

test('root, missing row and incomplete parentage are not direct spawns', () => {
    expect(isDirectSpawn({})).toBe(false);
    expect(isDirectSpawn(undefined)).toBe(false);
    expect(isDirectSpawn(null)).toBe(false);
    expect(isDirectSpawn({ spawnedBy: 'parent' })).toBe(false);
    expect(isDirectSpawn({ spawnedBy: 'parent', branchedFrom: 'parent' })).toBe(true);
});

test.each(['fork', 'handoff'])('supervised continuation of a %s-style child keeps its bracket', transport => {
    const child = create({ id: 'parent' }, 'child', transport);
    const next = create(child, 'handoff', transport);
    child.handedOffTo = next.id;
    const rows = [child, next];
    const ordinals = handoffSegmentOrdinals(rows);
    expect(ordinals.get(child.id)).toEqual({ index: 1, total: 2 });
    expect(ordinals.get(next.id)).toEqual({ index: 2, total: 2 });
    expect(handoffChainInfo(rows).get(next.id)).toEqual({
        rootId: child.id, index: 2, total: 2,
    });
    expect(isDirectSpawn(child)).toBe(true);
    expect(isDirectSpawn(next)).toBe(false);
    // Parent absent from the listing: still numbered, but no fabricated bracket.
    expect(handoffSegmentOrdinals([next]).get(next.id)).toEqual({ index: 2, total: 2 });
    expect(handoffChainInfo([next]).has(next.id)).toBe(false);
    expect(next.spawnedBy).toBe('parent');
});
