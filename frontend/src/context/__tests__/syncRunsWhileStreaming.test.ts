/**
 * The server sync runs while this tab streams, and leaves the streaming
 * conversations alone at every step.
 *
 * Before: `syncWithServer` returned as soon as this tab owned any stream.
 * A tab that always owned one (spawned children it attached to, several
 * turns in flight) never synced; one had not read the conversation list for
 * 23 hours (2026-12-05).
 *
 * The behaviour of the substitution is tested in
 * utils/__tests__/syncMergeKeepLive.test.ts.  This file asserts the seams:
 * each step of the cycle that reads or writes a conversation record
 * consults the protected ids, and the commit uses live state.  Static, for
 * the reason given in remoteStreamingSyncGate.test.ts.
 */
import * as fs from 'fs';
import * as path from 'path';

const CTX = fs.readFileSync(path.resolve(__dirname, '..', 'ChatContext.tsx'), 'utf8');
const code = CTX.split('\n').filter(l => !l.trim().startsWith('//')).join('\n');

function between(start: string, end: string, from = 0): string {
    const s = code.indexOf(start, from);
    const e = code.indexOf(end, s + start.length);
    expect(s).toBeGreaterThan(-1);
    expect(e).toBeGreaterThan(s);
    return code.slice(s, e);
}

describe('syncWithServer while this tab streams', () => {
    it('does not return for a locally owned stream', () => {
        const guard = between('const localStreaming =', 'if (document.hidden)');
        expect(guard).toContain('const syncProtectedIds = new Set<string>(localStreaming);');
        expect(guard).not.toContain('return;');
    });

    it('still returns for a hidden tab and an unreachable server (control)', () => {
        const head = between('const syncWithServer = async () => {', 'await syncApi.listChats(projectId, false)');
        expect(head).toMatch(/if \(document\.hidden\) \{\s*return;/);
        expect(head).toMatch(/if \(!isServerReachable\) \{\s*return;/);
    });

    it.each([
        ['full fetch', 'for (const sc of serverChats) {', 'needFullFetch.push(sc.id);',
            'if (syncProtectedIds.has(sc.id)) continue;'],
        ['merge of the server summary', 'serverChats.forEach((sc: any) => {', 'syncMerge.mergeServerChat(',
            'if (syncProtectedIds.has(sc.id)) return;'],
        ['removed-on-server pass', 'const deletedIds: string[] = [];', 'deletedIds.push(conv.id);',
            'if (syncProtectedIds.has(conv.id)) {'],
        ['push to the server', 'const pushCandidateIds = mergedProjectConvs', 'const ownerPid',
            'if (syncProtectedIds.has(c.id)) return false;'],
        ['IndexedDB write', 'const changedConvs = mergedProjectConvs.filter(mc => {', 'const conversationsChanged',
            'if (syncProtectedIds.has(mc.id)) return false;'],
        ['in-memory message restore', 'for (const mc of safeConvs) {', 'const mcMsgCount',
            'if (syncProtectedIds.has(mc.id)) continue;'],
    ])('the %s step skips protected conversations', (_step, start, end, check) => {
        expect(between(start, end)).toContain(check);
    });

    it('the merged list takes the streaming conversations from state', () => {
        const step = between('let safeConvs: any[] = mergedProjectConvs.filter(', 'for (const mc of safeConvs) {');
        expect(step).toMatch(/safeConvs = syncMerge\.keepLiveConversations\(\s*safeConvs, prev as any\[\], syncProtectedIds,/);
    });

    it('the commit takes them from the state of that moment, not the snapshot', () => {
        const commit = between('const syncFolders = await db.getFolders();', 'const eligibleHydration');
        const updater = commit.slice(commit.indexOf('setConversations(prev => {'));
        expect(updater).toMatch(/syncMerge\.keepLiveConversations\(\s*mergedResult!, prev, liveIds,/);
        // Streams that began after the sync started are covered too.
        expect(updater).toContain('streamingConversationsRef.current.forEach(');
        expect(updater).toContain('const liveIds = new Set<string>(syncProtectedIds);');
        // Nothing commits the snapshot directly any more.
        expect(updater).not.toContain('return mergedResult!;');
        expect(updater).not.toContain('[...mergedResult!, ...missed]');
        expect(updater).toContain('return [...merged, ...missed];');
    });
});
