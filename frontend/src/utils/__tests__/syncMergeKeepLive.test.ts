/**
 * keepLiveConversations: what the server sync does with the conversations
 * this tab is streaming.
 *
 * The sync used to skip its whole cycle while this tab owned any stream.  A
 * tab that always owned one never synced: measured on 2026-12-05, a tab with
 * 2 to 10 streams in every sample had not read the conversation list for
 * 23 hours, so nothing changed in another browser reached it.  The cycle now
 * runs, and the streaming conversations are put back exactly as live state
 * holds them.
 */
import { keepLiveConversations } from '../syncMerge';

const conv = (id: string, extra: Record<string, unknown> = {}) =>
    ({ id, title: id, messages: [] as unknown[], ...extra });
const anywhere = () => true;

describe('keepLiveConversations', () => {
    it('replaces a streaming conversation with the object live state holds', () => {
        const live = conv('s', { messages: ['q', 'partial answer'], _version: 9 });
        const merged = [conv('a'), conv('s', { _isShell: true, _version: 5 }), conv('b')];
        const out = keepLiveConversations(merged, [live, conv('a')], new Set(['s']), anywhere);
        expect(out.map(c => c.id)).toEqual(['a', 's', 'b']);      // order kept
        expect(out[1]).toBe(live);                                 // the same object, messages and all
        expect(out[0]).toBe(merged[0]);                            // others are the sync's
        expect(out[2]).toBe(merged[2]);
    });

    it('appends a streaming conversation the sync result lacks', () => {
        // On the server already, its IndexedDB write not landed: the sync's
        // own preservation drops an id the server knows.
        const live = conv('s', { messages: ['q'] });
        const out = keepLiveConversations([conv('a')], [live], new Set(['s']), anywhere);
        expect(out.map(c => c.id)).toEqual(['a', 's']);
        expect(out[1]).toBe(live);
    });

    it('does not append one that belongs to another project', () => {
        const live = conv('s', { projectId: 'other' });
        const merged = [conv('a')];
        const out = keepLiveConversations(merged, [live], new Set(['s']),
            (c: any) => c.projectId !== 'other');
        expect(out).toBe(merged);
    });

    it('leaves conversations that are not streaming to the sync', () => {
        const fromSync = conv('a', { title: 'renamed in another browser' });
        const out = keepLiveConversations([fromSync], [conv('a', { title: 'old' })], new Set(['s']), anywhere);
        expect(out[0]).toBe(fromSync);
    });

    it('returns the same array when nothing changes', () => {
        const live = conv('s');
        const merged = [conv('a'), live];
        expect(keepLiveConversations(merged, [live], new Set(['s']), anywhere)).toBe(merged);
        expect(keepLiveConversations(merged, [live], new Set(), anywhere)).toBe(merged);
        expect(keepLiveConversations(merged, [], new Set(['s']), anywhere)).toBe(merged);
    });
});
