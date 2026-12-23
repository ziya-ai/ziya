/**
 * The rules in utils/syncMerge (bodiesToKeep, canReleaseBody,
 * adoptCrossTabAsShell; unit-tested in syncMergeBodyRelease) are applied at
 * the two places a tab gains or keeps message bodies it is not showing: the
 * cross-tab merge and the server-sync commit.  Static, like the other
 * wiring tests here: both sit inside ChatContext's provider.
 */
import * as fs from 'fs';
import * as path from 'path';

const src = fs.readFileSync(path.resolve(__dirname, '..', 'ChatContext.tsx'), 'utf8');

function slice(start: string, end: string): string {
    const s = src.indexOf(start);
    expect(s).toBeGreaterThan(-1);
    const e = src.indexOf(end, s + start.length);
    expect(e).toBeGreaterThan(s);
    return src.slice(s, e);
}

describe('cross-tab merge', () => {
    const merge = () => slice('const mergeConversations = useCallback(', 'return Array.from(merged.values());');

    it('takes a conversation this tab is not showing as a shell', () => {
        const fn = merge();
        expect(fn).toContain(
            'syncMerge.adoptCrossTabAsShell(localConv, remoteConv.id, currentConversationRef.current)');
        expect(fn).toContain('stripToShell(remoteConv)');
        expect(src).toMatch(/import \{ stripToShell \} from '\.\.\/utils\/conversationShell'/);
    });

    it('decides that after the streaming and version rules, before adopting the body', () => {
        const fn = merge();
        const decide = fn.indexOf('syncMerge.decideCrossTabMerge(');
        const metaOnly = fn.indexOf("decision.action === 'adopt-metadata-only'");
        const asShell = fn.indexOf('syncMerge.adoptCrossTabAsShell(');
        const adoptBody = fn.indexOf('reuseEqualMessages(localConv?.messages, remoteConv.messages)');
        expect(decide).toBeGreaterThan(-1);
        expect(metaOnly).toBeGreaterThan(decide);
        expect(asShell).toBeGreaterThan(metaOnly);
        expect(adoptBody).toBeGreaterThan(asShell);
    });
});

describe('server-sync commit', () => {
    const mapping = () => slice(
        'PERF: Reuse prev object references', 'if (anyReferenceChanged) mergedResult = result;');

    it('keeps the bodies on screen, streaming, and most recently touched', () => {
        const fn = mapping();
        expect(fn).toContain('new Set<string>(syncProtectedIds)');
        expect(fn).toContain('streamingConversationsRef.current.forEach(id => pinnedBodies.add(id))');
        expect(fn).toContain('if (activeConvId) pinnedBodies.add(activeConvId)');
        expect(fn).toContain('syncMerge.bodiesToKeep(prev as any[], pinnedBodies)');
    });

    it('releases a body only where the previous object would have been reused', () => {
        const fn = mapping();
        const reuse = fn.indexOf('syncMerge.canReusePrevConversation(mc, existing)');
        const release = fn.indexOf('keepBodies.has(mc.id) || !syncMerge.canReleaseBody(mc, existing)');
        expect(reuse).toBeGreaterThan(-1);
        expect(release).toBeGreaterThan(reuse);
        // The reused object is still returned for every kept body.
        expect(fn.slice(release)).toMatch(/return existing;/);
    });
});
