/**
 * Cross-tab shell-cache marks (utils/shellCacheChannel.ts, utils/db.ts).
 *
 * A 20-hour session died of V8 heap exhaustion (4322 of 4192 MB) after 776
 * full shell scans, one every ~93 s: the 30 s server sync met a 60 s TTL,
 * and with the localStorage snapshot disabled (too large) every expiry
 * deserialized every message body in IndexedDB.  The TTL existed only
 * because another tab's write was otherwise invisible.  These tests pin
 * the channel that carries those writes and, source-level as in
 * shellCacheDirtyAfterWrite.test.ts (no IndexedDB here), the seam in db.ts.
 *
 * DIRECTION: against the old tree shellCacheChannel.ts does not exist and
 * db.ts has neither shellChannel nor SHELL_CACHE_CHANNEL_TTL_MS.
 */
import * as fs from 'fs';
import * as path from 'path';
import { openShellChannel, ShellChange, ChannelCtor } from '../shellCacheChannel';

/** An in-memory BroadcastChannel: delivers to every OTHER object of the
 *  same name, as the real one does. */
function fakeBus(): ChannelCtor {
    const byName = new Map<string, Set<any>>();
    return class {
        onmessage: ((e: MessageEvent) => void) | null = null;
        private closed = false;
        constructor(private name: string) {
            if (!byName.has(name)) byName.set(name, new Set());
            byName.get(name)!.add(this);
        }
        postMessage(m: unknown) {
            if (this.closed) throw new Error('closed');
            for (const peer of byName.get(this.name)!) {
                if (peer !== this && !peer.closed) peer.onmessage?.({ data: m } as MessageEvent);
            }
        }
        close() { this.closed = true; byName.get(this.name)!.delete(this); }
    } as unknown as ChannelCtor;
}

describe('openShellChannel', () => {
    test('a mark posted in one tab reaches the other tabs and not the sender', () => {
        const Bus = fakeBus();
        const a: ShellChange[] = [], b: ShellChange[] = [], c: ShellChange[] = [];
        const ta = openShellChannel('ziya-db-shells', x => a.push(x), Bus)!;
        openShellChannel('ziya-db-shells', x => b.push(x), Bus);
        openShellChannel('ziya-db-shells', x => c.push(x), Bus);
        ta.post({ ids: ['c1', 'c2'] });
        ta.post({ all: true });
        expect(b).toEqual([{ ids: ['c1', 'c2'] }, { all: true }]);
        expect(c).toEqual(b);
        expect(a).toEqual([]);
    });

    test('another instance (another channel name) is not reached', () => {
        const Bus = fakeBus();
        const other: ShellChange[] = [], same: ShellChange[] = [];
        const t = openShellChannel('ziya-db-shells:i1', () => {}, Bus)!;
        openShellChannel('ziya-db-shells:i2', x => other.push(x), Bus);
        openShellChannel('ziya-db-shells:i1', x => same.push(x), Bus);
        t.post({ ids: ['c1'] });
        expect(other).toEqual([]);
        expect(same).toEqual([{ ids: ['c1'] }]);
    });

    test('malformed messages are dropped; well-formed ones are cleaned', () => {
        const Bus = fakeBus();
        const seen: ShellChange[] = [];
        openShellChannel('n', x => seen.push(x), Bus);
        const raw = new Bus('n');
        raw.postMessage(null);
        raw.postMessage('c1');
        raw.postMessage({ ids: 'c1' });
        raw.postMessage({ ids: [] });
        raw.postMessage({ all: 'yes' });
        raw.postMessage({ ids: ['c1', 7, '', null, 'c2'] });
        expect(seen).toEqual([{ ids: ['c1', 'c2'] }]);
    });

    test('posting after close does not throw', () => {
        const t = openShellChannel('n', () => {}, fakeBus())!;
        t.close();
        expect(() => t.post({ ids: ['c1'] })).not.toThrow();
    });

    test('with no BroadcastChannel it returns null, so db.ts keeps the short TTL', () => {
        const saved = (globalThis as any).BroadcastChannel;
        delete (globalThis as any).BroadcastChannel;
        try {
            expect(openShellChannel('n', () => {})).toBeNull();
        } finally {
            if (saved !== undefined) (globalThis as any).BroadcastChannel = saved;
        }
        // Positive control: the same call with a constructor opens one.
        expect(openShellChannel('n', () => {}, fakeBus())).not.toBeNull();
    });
});

describe('db.ts uses the channel (seam)', () => {
    const src = fs.readFileSync(path.join(__dirname, '..', 'db.ts'), 'utf8');
    const between = (a: string, b: string) => {
        const s = src.indexOf(a);
        expect(s).toBeGreaterThan(-1);
        const e = src.indexOf(b, s + a.length);
        expect(e).toBeGreaterThan(s);
        return src.slice(s, e);
    };

    test('every local mark is posted', () => {
        expect(between('private invalidateShellCache(): void {', '\n    }\n'))
            .toMatch(/this\.shellChannel\?\.post\(\{ all: true \}\)/);
        expect(between('private markShellDirty(id: string): void {', '\n    }\n'))
            .toMatch(/this\.shellChannel\?\.post\(\{ ids: \[id\] \}\)/);
        expect(between('private markShellsDirty(ids: string[]): void {', '\n    }\n'))
            .toMatch(/this\.shellChannel\?\.post\(\{ ids \}\)/);
    });

    test("another tab's mark is applied without being posted again", () => {
        const remote = between('private applyRemoteShellChange(change: ShellChange): void {', '\n    }\n');
        expect(remote).toMatch(/this\.dropShellCache\(\)/);
        expect(remote).toMatch(/this\.shellCacheDirtyIds\.add\(id\)/);
        expect(remote).not.toMatch(/post\(|invalidateShellCache|markShell/);
    });

    test('the channel is opened when the instance is bound and feeds applyRemoteShellChange', () => {
        const bind = between('private async _bindInstance(): Promise<void> {', '\n    }\n');
        expect(bind).toMatch(/openShellChannel\(scopedName\('ziya-db-shells', id\)/);
        expect(bind).toMatch(/this\.applyRemoteShellChange\(change\)/);
    });

    test('the full-scan TTL is long only while the channel is open', () => {
        const shells = between('async getConversationShells(): Promise<Conversation[]> {',
            'private async handleMissingStore(): Promise<boolean> {');
        expect(shells).toMatch(/this\.shellChannel\s*\?\s*ConversationDB\.SHELL_CACHE_CHANNEL_TTL_MS\s*:\s*ConversationDB\.SHELL_CACHE_TTL_MS/);
        expect(src).toMatch(/SHELL_CACHE_CHANNEL_TTL_MS = 30 \* 60_000/);
        expect(src).toMatch(/SHELL_CACHE_TTL_MS = 60_000/);
    });
});
