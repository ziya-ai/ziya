/**
 * Which conversations keep their message bodies in memory.
 *
 * A tab's heap followed the text it held (412 MB + 2.8 MB per MB of text
 * over 450 samples of one tab) and that text only grew: 313 MB to 454 MB in
 * 16 hours in a hidden tab that opened nothing.  Every save in another tab
 * loaded one more body, and nothing let one go.
 */
import {
    LOADED_BODY_KEEP, adoptCrossTabAsShell, bodiesToKeep, canReleaseBody,
} from '../syncMerge';

const body = (id: string, n: number, over: Record<string, unknown> = {}) => ({
    id, _version: 100, messages: Array.from({ length: n }, (_, i) => ({ id: `${id}-${i}`, content: `m${i}` })),
    ...over,
});
const shell = (id: string, fullCount: number, over: Record<string, unknown> = {}) => ({
    id, _version: 100, _isShell: true, _fullMessageCount: fullCount,
    messages: [{ id: `${id}-0`, content: '' }, { id: `${id}-z`, content: '' }],
    ...over,
});

describe('bodiesToKeep', () => {
    it('keeps the pinned ones and the most recently touched of the rest', () => {
        const convs = [
            body('old', 5, { _version: 10 }),
            body('viewed', 5, { _version: 5 }),
            body('recent', 5, { _version: 300 }),
            body('opened', 5, { _version: 20, lastAccessedAt: 400 }),
            shell('never-loaded', 9, { _version: 999 }),
        ];
        const keep = bodiesToKeep(convs, new Set(['viewed']), 2);
        expect(Array.from(keep).sort()).toEqual(['opened', 'recent', 'viewed']);
        expect(keep.has('old')).toBe(false);
        // A shell holds no body: it takes no place in the cap.
        expect(keep.has('never-loaded')).toBe(false);
    });

    it('with fewer loaded bodies than the cap, keeps them all', () => {
        const convs = [body('a', 5), body('b', 5), body('c', 5)];
        expect(bodiesToKeep(convs, new Set()).size).toBe(3);
        expect(LOADED_BODY_KEEP).toBeGreaterThanOrEqual(8);
    });
});

describe('canReleaseBody', () => {
    it('releases a body IndexedDB holds in full at the same version', () => {
        expect(canReleaseBody(shell('c', 40), body('c', 40))).toBe(true);
        expect(canReleaseBody(shell('c', 41), body('c', 40))).toBe(true);
    });

    it('keeps a body newer than the stored record (a save still pending)', () => {
        expect(canReleaseBody(shell('c', 40, { _version: 100 }), body('c', 40, { _version: 101 }))).toBe(false);
    });

    it('keeps a body longer than the stored record', () => {
        expect(canReleaseBody(shell('c', 39), body('c', 40))).toBe(false);
    });

    it('keeps one whose stored count is unknown', () => {
        const unknown = shell('c', 0);
        delete (unknown as any)._fullMessageCount;
        expect(canReleaseBody(unknown, body('c', 40))).toBe(false);
    });

    it('never applies to a record that is not a shell, a shell in memory, or an ephemeral', () => {
        expect(canReleaseBody(body('c', 40), body('c', 40))).toBe(false);          // stored copy is whole
        expect(canReleaseBody(shell('c', 40), shell('c', 40))).toBe(false);        // nothing loaded
        expect(canReleaseBody(shell('c', 40), body('c', 40, { isEphemeral: true }))).toBe(false);
        expect(canReleaseBody(shell('c', 2), body('c', 2))).toBe(false);           // nothing to gain
        expect(canReleaseBody(undefined, body('c', 40))).toBe(false);
    });
});

describe('adoptCrossTabAsShell', () => {
    it('a conversation this tab has never loaded stays a shell', () => {
        expect(adoptCrossTabAsShell(shell('c', 40), 'c', 'other')).toBe(true);
        expect(adoptCrossTabAsShell(undefined, 'c', 'other')).toBe(true);
    });

    it('the conversation on screen takes the body', () => {
        expect(adoptCrossTabAsShell(shell('c', 40), 'c', 'c')).toBe(false);
        expect(adoptCrossTabAsShell(undefined, 'c', 'c')).toBe(false);
    });

    it('a conversation this tab holds in full keeps following the other tab', () => {
        expect(adoptCrossTabAsShell(body('c', 40), 'c', 'other')).toBe(false);
    });
});
