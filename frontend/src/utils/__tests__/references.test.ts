/**
 * Pure helpers for conversation references (design/conversation-references.md,
 * slice 3): what a composer paste counts as a reference, which turn an
 * assistant message belongs to, and which references a turn touched.
 */
import { bareReferenceFromPaste, referencesForTurn, turnOfMessage } from '../references';

describe('bareReferenceFromPaste', () => {
    test.each([
        ['https://example.com/doc', 'https://example.com/doc'],
        ['  http://a.b/c?x=1#frag \n', 'http://a.b/c?x=1#frag'],
        ['ziya://chat/abc-123/12', 'ziya://chat/abc-123/12'],
    ])('a lone %s is a reference', (text, want) => {
        expect(bareReferenceFromPaste(text)).toBe(want);
    });

    test.each([
        'see https://example.com/doc for details',      // prose around the link
        'https://a.com https://b.com',                   // two links
        'ziya://project/p1',                             // a project, not a thread
        'ziya://chat/../x',
        'src/main.py',                                   // a path is ambiguous in a paste; not auto-recorded
        '', '   ', null, undefined,
    ])('%p is not', (text) => {
        expect(bareReferenceFromPaste(text as any)).toBeNull();
    });
});

describe('turnOfMessage', () => {
    const msgs = [
        { role: 'human' }, { role: 'assistant' },
        { role: 'human', muted: true }, { role: 'assistant', muted: true },
        { role: 'human' }, { role: 'assistant' }, { role: 'assistant' },
    ];
    test('counts unmuted human messages up to the index, as the server does over the sent history', () => {
        expect(turnOfMessage(msgs, 1)).toBe(1);
        expect(turnOfMessage(msgs, 3)).toBe(1);   // muted turn is not sent, so not counted
        expect(turnOfMessage(msgs, 5)).toBe(2);
        expect(turnOfMessage(msgs, 6)).toBe(2);   // a tool-split second assistant message is the same turn
    });
    test('never below 1', () => {
        expect(turnOfMessage([{ role: 'assistant' }], 0)).toBe(1);
    });
});

describe('referencesForTurn', () => {
    const r = (id: string, over: any = {}) => ({
        id, kind: 'url', locator: `https://x/${id}`, title: null, provenance: 'picked_up',
        added_turn: 1, uses: [], useful: false, faded: false, ...over,
    });
    test('splits a turn into read / cited / new', () => {
        const refs: any[] = [
            r('a', { added_turn: 3, uses: [{ kind: 'read', turn: 3 }] }),
            r('b', { added_turn: 1, uses: [{ kind: 'read', turn: 1 }, { kind: 'cited', turn: 3 }] }),
            r('c', { added_turn: 1, uses: [{ kind: 'read', turn: 2 }] }),
        ];
        const t = referencesForTurn(refs, 3);
        expect(t.read.map(x => x.id)).toEqual(['a']);
        expect(t.cited.map(x => x.id)).toEqual(['b']);
        expect(t.added.map(x => x.id)).toEqual(['a']);
        const none = referencesForTurn(refs, 9);
        expect([none.read, none.cited, none.added].every(l => l.length === 0)).toBe(true);
    });
});
