/**
 * Which conversations keep their message bodies in memory.
 *
 * A tab's heap followed the text it held (412 MB + 2.8 MB per MB of text
 * over 450 samples of one tab) and that text only grew: 313 MB to 454 MB in
 * 16 hours in a hidden tab that opened nothing.  Every save in another tab
 * loaded one more body, and nothing let one go.
 */
import * as fs from 'fs';
import * as path from 'path';
import * as syncMerge from '../syncMerge';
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

// Death report of 2026-12-23: the sync returns early in a hidden tab, so one
// hidden for 3.4 days still held 716 bodies (347 MB of text).
describe('releaseIdleBodies (the release step outside the sync)', () => {
    const idle = (convs: any[], pinned: string[] = [], cap = 1) =>
        (syncMerge as any).idleBodyIds(convs, new Set(pinned), cap) as string[];
    const release = (convs: any[], stored: any[], pinned: string[] = [], cap = 1) =>
        (syncMerge as any).releaseIdleBodies(
            convs, new Map(stored.map(s => [s.id, s])), new Set(pinned), cap) as any[];

    const convs = () => [
        body('old', 40, { _version: 10, title: 'Old', folderId: 'f1', hasUnreadResponse: false }),
        body('viewed', 40, { _version: 5 }),
        body('streaming', 40, { _version: 6 }),
        body('recent', 40, { _version: 300 }),
        shell('never-loaded', 9),
    ];
    const allStored = () => [
        shell('old', 40, { _version: 10, title: 'Stored title', hasUnreadResponse: true }),
        shell('viewed', 40, { _version: 5 }), shell('streaming', 40, { _version: 6 }),
        shell('recent', 40, { _version: 300 }), shell('never-loaded', 9),
    ];

    it('idleBodyIds names only loaded bodies outside the pinned set and the cap', () => {
        expect(idle(convs(), ['viewed', 'streaming'])).toEqual(['old']);
        expect(idle(convs(), ['viewed', 'streaming'], 2)).toEqual([]);
        expect(idle([body('tiny', 2, { _version: 1 }), body('eph', 40, { _version: 1, isEphemeral: true }),
            body('keep', 40, { _version: 9 })], [])).toEqual([]);
    });

    it('releases the idle body and leaves pinned, recent and shell entries as they were', () => {
        const before = convs();
        const after = release(before, allStored(), ['viewed', 'streaming']);
        expect(after).not.toBe(before);
        const old = after.find(c => c.id === 'old');
        expect(old._isShell).toBe(true);
        expect(old._fullMessageCount).toBe(40);
        expect(old.messages.length).toBe(2);
        expect(old.messages.every((m: any) => m.content === '')).toBe(true);
        for (const id of ['viewed', 'streaming', 'recent', 'never-loaded']) {
            expect(after.find(c => c.id === id)).toBe(before.find(c => c.id === id));
        }
    });

    it('the shell keeps what this tab holds, not what was stored', () => {
        const old = release(convs(), allStored(), ['viewed', 'streaming']).find(c => c.id === 'old');
        expect(old).toMatchObject({ title: 'Old', folderId: 'f1', hasUnreadResponse: false, _version: 10 });
    });

    it('keeps a body the store does not provably hold', () => {
        const before = convs();
        const pinned = ['viewed', 'streaming'];
        // Not stored at all, an older record (save pending), a shorter one.
        expect(release(before, [], pinned)).toBe(before);
        expect(release(before, [shell('old', 40, { _version: 9 })], pinned)).toBe(before);
        expect(release(before, [shell('old', 39, { _version: 10 })], pinned)).toBe(before);
        // The path ran: the same input with a good record does release.
        expect(release(before, [shell('old', 40, { _version: 10 })], pinned)).not.toBe(before);
    });

    it('returns the same array when nothing is idle', () => {
        const before = convs();
        expect(release(before, allStored(), ['viewed', 'streaming'], 5)).toBe(before);
    });
});

describe('a hidden tab runs the release step', () => {
    const src = fs.readFileSync(
        path.resolve(__dirname, '..', '..', 'context', 'ChatContext.tsx'), 'utf8');
    const start = src.indexOf('const releaseHiddenBodies = async () => {');
    const end = src.indexOf('setInterval(releaseHiddenBodies', start);

    it('on a timer, only while hidden, and reads the store only when a body is idle', () => {
        expect(start).toBeGreaterThan(-1);
        expect(end).toBeGreaterThan(start);
        const fn = src.slice(start, end);
        const hidden = fn.indexOf('!document.hidden');
        const precheck = fn.indexOf('syncMerge.idleBodyIds(');
        const read = fn.indexOf('db.getConversationShells()');
        expect(hidden).toBeGreaterThan(-1);
        expect(precheck).toBeGreaterThan(hidden);
        expect(read).toBeGreaterThan(precheck);
    });

    it('commits through setConversations against the state at commit time', () => {
        const fn = src.slice(start, end);
        expect(fn).toMatch(/setConversations\(prev =>\s*syncMerge\.releaseIdleBodies\(prev, stored, pinnedBodies\(\)\)/);
    });

    it('pins the conversation on screen and every streaming one', () => {
        const pin = src.slice(src.lastIndexOf('const pinnedBodies = () => {', start), start);
        expect(pin).toContain('streamingConversationsRef.current');
        expect(pin).toContain('currentConversationRef.current');
    });
});
