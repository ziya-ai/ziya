/**
 * A derived title must never be downgraded back to a placeholder by a
 * merge.  Observed: new conversations stayed "New Conversation" even though
 * the first send derived a title, because a server record re-stamped by a
 * backend writer (tool auto-vivify, bead/handoff/context writes) carried
 * the placeholder with a NEWER _version, and the server-newer merge took
 * `sc.title || local.title`.  Once a human message exists derivation never
 * fires again, so the placeholder was permanent.
 */
import * as fs from 'fs';
import * as path from 'path';
import { mergeTitle } from '../conversationTitle';
import { applyHydratedChat, mergeServerChat, ServerChatSummary, LocalShell, MergeDecisionCtx } from '../syncMerge';

const NOW = 1_750_000_000_000;

describe('mergeTitle', () => {
    it('keeps a real local title over an incoming placeholder', () => {
        expect(mergeTitle('New Conversation', 'why are titles stuck')).toBe('why are titles stuck');
        expect(mergeTitle('', 'real')).toBe('real');
        expect(mergeTitle(undefined, 'real')).toBe('real');
    });

    it('adopts a real incoming title (rename elsewhere)', () => {
        expect(mergeTitle('Renamed', 'old')).toBe('Renamed');
        expect(mergeTitle('Renamed', 'New Conversation')).toBe('Renamed');
    });

    it('both placeholders: incoming wins', () => {
        expect(mergeTitle('New Conversation', 'Loading...')).toBe('New Conversation');
    });
});

describe('mergeServerChat server-newer branch', () => {
    const ctx: MergeDecisionCtx = {
        projectId: 'proj-1', isActiveConv: true, now: NOW, staleShellAgeMs: 600_000,
    };
    const local: LocalShell = {
        id: 'c', title: 'why are titles stuck', messages: [{}, {}],
        lastAccessedAt: NOW - 5_000, _version: NOW - 5_000,
    };

    it('does not replace the derived title with a newer server placeholder', () => {
        const server: ServerChatSummary = {
            id: 'c', title: 'New Conversation', projectId: 'proj-1',
            messageCount: 0, lastActiveAt: NOW, _version: NOW,
        };
        const d = mergeServerChat(server, local, ctx);
        // Positive: the server-newer branch actually ran.
        expect(d.action).toBe('set');
        if (d.action !== 'set') return;
        expect(d.record._version).toBe(NOW);
        expect(d.record.title).toBe('why are titles stuck');
    });

    it('still adopts a real server title', () => {
        const server: ServerChatSummary = {
            id: 'c', title: 'Renamed elsewhere', projectId: 'proj-1',
            messageCount: 2, lastActiveAt: NOW, _version: NOW,
        };
        const d = mergeServerChat(server, local, ctx);
        expect(d.action).toBe('set');
        if (d.action !== 'set') return;
        expect(d.record.title).toBe('Renamed elsewhere');
    });
});

describe('ChatContext wiring', () => {
    const src = fs.readFileSync(
        path.join(__dirname, '..', '..', 'context', 'ChatContext.tsx'), 'utf8');

    // Bulk hydration's merge moved out of ChatContext into
    // syncMerge.applyHydratedChat; the guard is asserted where it now lives,
    // and that ChatContext still routes hydrated records through it.
    it('bulk hydration goes through applyHydratedChat', () => {
        expect(src).toMatch(/syncMerge\.applyHydratedChat\(c, full, projectId\)/);
        // The inline spread it replaced must not come back beside it.
        expect(src).not.toMatch(/\.\.\.full,\s*\n\s*title:/);
    });

    it('applyHydratedChat keeps a derived title over a newer server placeholder', () => {
        const local = { id: 'c', title: 'why are titles stuck', messages: [{ id: 'm1', role: 'human', content: 'q' }], _version: NOW - 5_000 };
        const placeholder = applyHydratedChat(local,
            { id: 'c', title: 'New Conversation', messages: local.messages, _version: NOW }, 'proj-1');
        // Positive: the server record was adopted.
        expect(placeholder._version).toBe(NOW);
        expect(placeholder.title).toBe('why are titles stuck');
        const renamed = applyHydratedChat(local,
            { id: 'c', title: 'Renamed elsewhere', messages: local.messages, _version: NOW }, 'proj-1');
        expect(renamed.title).toBe('Renamed elsewhere');
    });

    it('shell recovery derives the title for a first human message', () => {
        // `fresh`: the queued messages the recovered body did not already hold.
        const start = src.indexOf('fresh } = applyQueuedToRecovered(base, toApply);');
        expect(start).toBeGreaterThan(0);
        const end = src.indexOf('setConversations(prev', start);
        expect(end).toBeGreaterThan(start);
        const block = src.slice(start, end);
        expect(block).toMatch(/shouldDeriveTitleFromMessage\(/);
        // The whole message, so a first message of only attachments is
        // titled by its filenames.  No length argument: a stored title is no
        // longer cut to the sidebar's width at creation time
        // (design/visual-refresh.md).
        expect(block).toMatch(/deriveTitleFromMessage\(firstHuman\)/);
    });
});
