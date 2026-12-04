/**
 * A tab that adopts another copy of a conversation it already holds must keep
 * its own message objects for every message that did not change.
 *
 * Measured 2026-12-03 (heap snapshots, two tabs viewing a conversation whose
 * turns were started by the server): each turn replaced the record with a
 * re-read copy, and every message string existed once more afterwards -- an
 * 81 KB message went from 2 live copies to 6 in four turns -- because old
 * message lists stay referenced by closures of mounted components.
 *
 * JavaScript cannot observe whether two equal strings are one heap object,
 * so these tests assert object identity (toBe) for whole messages and for
 * object-valued fields, and value equality for everything.  The byte effect
 * is measured in a browser (CHANGELOG, 2026-12-03).
 *
 * DIRECTION: against the unpatched code utils/messageReuse.ts does not
 * exist, applyHydratedChat returns the server's message objects, and
 * ChatContext's cross-tab merge spreads the IndexedDB record unchanged.
 */
import * as fs from 'fs';
import * as path from 'path';
import { reuseEqualMessages, sameValue } from '../messageReuse';
import { applyHydratedChat } from '../syncMerge';

const LONG = 'tool output line\n'.repeat(40);
const clone = <T,>(v: T): T => JSON.parse(JSON.stringify(v));
const freeze = <T,>(v: T): T => {
    if (v && typeof v === 'object') { Object.values(v as any).forEach(freeze); Object.freeze(v); }
    return v;
};

const H1 = { id: 'h1', role: 'human', content: 'first question' };
const A1 = { id: 'a1', role: 'assistant', content: LONG, images: [{ name: 'x.png', bytes: 3 }], turnStatus: 'complete' };
const H2 = { id: 'h2', role: 'human', content: 'second question' };
const A2 = { id: 'a2', role: 'assistant', content: 'second answer ' + LONG };

describe('reuseEqualMessages', () => {
    it('keeps the held object for every unchanged message and takes new ones as they arrive', () => {
        const held = [H1, A1];
        const incoming = clone([H1, A1, H2, A2]);
        const out = reuseEqualMessages(held, incoming);
        expect(out[0]).toBe(H1);
        expect(out[1]).toBe(A1);
        expect(out[2]).toBe(incoming[2]);
        expect(out[3]).toBe(incoming[3]);
        expect(out).toEqual(clone([H1, A1, H2, A2]));
        expect(out).not.toBe(held);
    });

    it('takes the incoming message when its text changed', () => {
        const incoming = clone([H1, { ...A1, content: LONG + 'more' }]);
        const out = reuseEqualMessages([H1, A1], incoming);
        expect(out[0]).toBe(H1);
        expect(out[1].content).toBe(LONG + 'more');
        expect(out[1]).not.toBe(A1);
        // The unchanged object-valued field still refers to the held one.
        expect(out[1].images).toBe(A1.images);
    });

    it('shares equal fields when only metadata changed', () => {
        const held = [{ ...A1, turnStatus: 'streaming' }];
        const incoming = clone([A1]);
        const out = reuseEqualMessages(held, incoming);
        expect(out[0]).not.toBe(held[0]);
        expect(out[0]).toEqual(A1);                       // the incoming values
        expect(out[0].turnStatus).toBe('complete');
        expect(out[0].images).toBe(held[0].images);       // the held object
    });

    it('pairs by id, not by position', () => {
        const incoming = clone([A2, H1, A1]);
        const out = reuseEqualMessages([H1, A1, H2, A2], incoming);
        expect(out[0]).toBe(A2);
        expect(out[1]).toBe(H1);
        expect(out[2]).toBe(A1);
    });

    it('pairs id-less messages by position, and never with a message that has an id', () => {
        const q = { role: 'human', content: 'q' };
        const a = { role: 'assistant', content: LONG };
        const out = reuseEqualMessages([q, a], clone([q, a]));
        expect(out[0]).toBe(q);
        expect(out[1]).toBe(a);
        const incoming = clone([{ role: 'human', content: 'first question' }]);
        expect(reuseEqualMessages([H1], incoming)).toBe(incoming);
    });

    it('returns the incoming list itself when nothing can be reused, and never the held list', () => {
        const incoming = clone([H2, A2]);
        expect(reuseEqualMessages([H1, A1], incoming)).toBe(incoming);
        const held = [H1, A1];
        const same = reuseEqualMessages(held, clone(held));
        expect(same).not.toBe(held);
        expect(same[0]).toBe(H1);
    });

    it('passes non-arrays and an empty held list through', () => {
        const incoming = clone([H1]);
        expect(reuseEqualMessages(undefined, incoming)).toBe(incoming);
        expect(reuseEqualMessages([], incoming)).toBe(incoming);
        expect(reuseEqualMessages([H1], undefined)).toBeUndefined();
        expect(reuseEqualMessages([H1], null)).toBeNull();
        const held = [H1];
        expect(reuseEqualMessages(held, held)).toBe(held);
    });

    it('modifies neither list', () => {
        const held = freeze([H1, { ...A1, turnStatus: 'streaming' }, H2]);
        const incoming = freeze(clone([H1, A1, H2, A2]));
        const out = reuseEqualMessages(held, incoming);     // would throw on a write
        expect(out).toHaveLength(4);
    });

    it('is value-equal to the incoming list in every case', () => {
        const held = [H1, { ...A1, turnStatus: 'streaming' }, H2, { role: 'assistant', content: LONG }];
        const cases = [
            [H1, A1, H2, A2],
            [A2, H2],
            [{ ...H1, muted: true }, { ...A1, images: [] }],
            [{ id: 'h1', role: 'human', content: '' }, { id: 'a2', role: 'assistant', content: '' }],   // a shell
            [{ role: 'human', content: 'q' }, null, 'not a message', { id: '', role: 'human', content: LONG }],
            [],
        ];
        for (const c of cases) {
            const incoming = clone(c);
            expect(JSON.stringify(reuseEqualMessages(held, incoming))).toBe(JSON.stringify(c));
        }
    });
});

describe('sameValue', () => {
    it('compares structure, not key order', () => {
        expect(sameValue({ a: 1, b: [1, { c: 'x' }] }, { b: [1, { c: 'x' }], a: 1 })).toBe(true);
        expect(sameValue({ a: 1 }, { a: 2 })).toBe(false);
        expect(sameValue([1, 2], [1, 2, 3])).toBe(false);
        expect(sameValue({ a: [1] }, { a: { 0: 1 } })).toBe(false);
        expect(sameValue(NaN, NaN)).toBe(true);
        expect(sameValue(null, {})).toBe(false);
    });

    it('is conservative: undefined is not absent, and other objects must be identical', () => {
        expect(sameValue({ a: undefined }, {})).toBe(false);
        expect(sameValue({}, { a: undefined })).toBe(false);
        const d = new Date(5);
        expect(sameValue(d, new Date(5))).toBe(false);
        expect(sameValue({ d }, { d })).toBe(true);
    });
});

describe('applyHydratedChat adopts the server copy onto the held messages', () => {
    const local = () => ({ id: 'c1', title: 'T', messages: [H1, A1], _version: 1000, folderId: null });

    it('keeps the held objects for unchanged messages when the server copy is adopted', () => {
        const loc = local();
        const srv = { id: 'c1', title: 'T', messages: clone([H1, A1, H2, A2]), _version: 2000 };
        const out = applyHydratedChat(loc, srv, 'p1');
        expect(out._version).toBe(2000);
        expect(out.messages.map((m: any) => m.id)).toEqual(['h1', 'a1', 'h2', 'a2']);
        expect(out.messages[0]).toBe(H1);
        expect(out.messages[1]).toBe(A1);
        expect(out.messages[2]).toBe(srv.messages[2]);
        expect(out.messages).toEqual(srv.messages);
        // ChatContext's SYNC_GUARD warning reads "kept the local list" as
        // `next.messages === local.messages`; an adopted list must not match.
        expect(out.messages).not.toBe(loc.messages);
    });

    it('still returns the local list itself when adopting would drop messages', () => {
        const loc = { ...local(), messages: [H1, A1, H2, A2] };
        const srv = { id: 'c1', title: 'T', messages: clone([H1, A1, H2]), _version: 2000 };
        expect(applyHydratedChat(loc, srv, 'p1').messages).toBe(loc.messages);
    });

    it('takes a hydrated shell as it arrives', () => {
        const shell = { id: 'c1', title: 'T', _isShell: true, _version: 1000,
            messages: [{ id: 'h1', role: 'human', content: '' }, { id: 'a2', role: 'assistant', content: '' }] };
        const srv = { id: 'c1', title: 'T', messages: clone([H1, A1, H2, A2]), _version: 2000 };
        const out = applyHydratedChat(shell, srv, 'p1');
        expect(out.messages).toBe(srv.messages);
    });
});

describe('seam: both adopt paths of a turn this tab did not send go through reuseEqualMessages', () => {
    const read = (rel: string) => fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');

    it('bulk hydration (syncMerge.applyHydratedChat)', () => {
        expect(read('utils/syncMerge.ts'))
            .toMatch(/reuseEqualMessages\(local\.messages,\s*full\.messages \?\? local\.messages\)/);
    });

    it('the cross-tab merge in ChatContext', () => {
        const src = read('context/ChatContext.tsx');
        expect(src).toMatch(/import \{ reuseEqualMessages \} from '\.\.\/utils\/messageReuse';/);
        const at = src.indexOf('const mergeConversations = useCallback(');
        expect(at).toBeGreaterThan(0);
        const body = src.slice(at, src.indexOf('// Cross-tab sync via BroadcastChannel', at));
        expect(body).toMatch(/messages: reuseEqualMessages\(localConv\?\.messages, remoteConv\.messages\)/);
    });
});
