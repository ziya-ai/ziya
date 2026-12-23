/**
 * @jest-environment jsdom
 *
 * The localStorage copy of the sidebar list must not hold the origin's quota.
 *
 * Death reports of 2026-12-11 (about 4,400 conversations): every write of the
 * snapshot was refused, the previous snapshot stayed in place, and every
 * held-message write then failed with QuotaExceededError.
 */
import * as fs from 'fs';
import * as path from 'path';
import { SHELL_SNAPSHOT_MAX_CHARS, writeShellSnapshot } from '../shellCacheSnapshot';
import { loadHeldMessages, saveHeldMessages } from '../heldMessageStore';

const KEY = 'ZIYA_SHELL_CACHE_test';
const shells = (n: number, pad = 0) =>
    Array.from({ length: n }, (_, i) => ({ id: `c${i}`, title: 'x'.repeat(pad) }));

/** A Storage with a character quota, as browsers enforce it. */
function quotaStorage(quota: number) {
    const data = new Map<string, string>();
    const used = () => Array.from(data).reduce((n, [k, v]) => n + k.length + v.length, 0);
    return {
        data,
        getItem: (k: string) => data.get(k) ?? null,
        removeItem: (k: string) => { data.delete(k); },
        setItem: (k: string, v: string) => {
            const others = used() - (data.has(k) ? k.length + data.get(k)!.length : 0);
            if (others + k.length + v.length > quota) throw new DOMException('quota', 'QuotaExceededError');
            data.set(k, v);
        },
    };
}

describe('writeShellSnapshot', () => {
    beforeEach(() => window.localStorage.clear());

    it('stores a snapshot that fits', () => {
        expect(writeShellSnapshot(window.localStorage, KEY, { ts: 7, shells: shells(3) })).toBe('stored');
        expect(JSON.parse(window.localStorage.getItem(KEY)!)).toEqual({ ts: 7, shells: shells(3) });
    });

    it('a refused write removes the previous snapshot instead of leaving it', () => {
        const s = quotaStorage(1000);
        expect(writeShellSnapshot(s, KEY, { ts: 1, shells: shells(10, 50) })).toBe('stored');
        expect(s.getItem(KEY)).not.toBeNull();
        // The list grew past the quota.
        expect(writeShellSnapshot(s, KEY, { ts: 2, shells: shells(40, 50) })).toBe('failed');
        expect(s.getItem(KEY)).toBeNull();
        // What the stale snapshot was blocking can now be written.
        expect(() => s.setItem('ZIYA_HELD_MESSAGES:c1', 'y'.repeat(800))).not.toThrow();
    });

    it('the stale snapshot is what blocked the other write (the test above is not vacuous)', () => {
        const s = quotaStorage(1000);
        writeShellSnapshot(s, KEY, { ts: 1, shells: shells(10, 50) });
        expect(() => s.setItem('ZIYA_HELD_MESSAGES:c1', 'y'.repeat(800))).toThrow();
    });

    it('a snapshot over the cap is not written and an older one is removed', () => {
        window.localStorage.setItem(KEY, 'old');
        expect(writeShellSnapshot(window.localStorage, KEY, { ts: 1, shells: shells(5, 100) }, 200))
            .toBe('too_large');
        expect(window.localStorage.getItem(KEY)).toBeNull();
    });

    it('the cap leaves room for a full held-message set', () => {
        // heldMessageStore accepts up to 2 M characters; the quota is about 5 M.
        expect(SHELL_SNAPSHOT_MAX_CHARS).toBeLessThanOrEqual(3_000_000);
        const held = [{ id: 'a1', role: 'assistant', content: 'z'.repeat(1000) }];
        writeShellSnapshot(window.localStorage, KEY, { ts: 1, shells: shells(5) });
        expect(saveHeldMessages('conv-1', held)).toBe(true);
        expect(loadHeldMessages('conv-1')).toEqual(held);
    });
});

describe('db.ts writes the snapshot through the helper', () => {
    const src = fs.readFileSync(path.resolve(__dirname, '..', 'db.ts'), 'utf8');
    const start = src.indexOf('private _persistShellCacheToLS(): void {');
    const body = src.slice(start, src.indexOf('private _seedShellCacheFromLS()', start));

    it('the persist method exists and calls writeShellSnapshot', () => {
        expect(start).toBeGreaterThan(-1);
        expect(body).toContain('writeShellSnapshot(localStorage, this.shellCacheLSKey');
        // No direct write that could leave a stale value behind.
        expect(body).not.toContain('localStorage.setItem(');
    });

    it('a list that was too large is not serialised again, and both failures are counted', () => {
        expect(body).toContain('this.shellCache.size >= this.shellSnapshotSkipFrom');
        expect(body).toContain("'shellLsTooLarge'");
        expect(body).toContain("'shellLsWriteFail'");
    });
});
