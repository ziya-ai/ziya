/**
 * A running server-started turn in a conversation this tab does not hold.
 *
 * 2026-11-22: chat_spawn returned six children; they were on disk and their
 * turns were running, but the sidebar never listed them.  The only path that
 * added them was one fetch made when the tool result streamed
 * (pullBackendCreated).  When that fetch failed or timed out, or the tab was
 * not the one streaming the parent, nothing retried: the full sync does not
 * run while any conversation in the tab is streaming.  The running-turn poll
 * names every such conversation, so the missing ones are found from it.
 *
 * Red until unknownServerTurnIds / listedInProject are added to
 * utils/backendCreatedConversations.ts.
 */
import { unknownServerTurnIds, listedInProject } from '../backendCreatedConversations';

const turn = (id: string, over: Record<string, unknown> = {}) =>
    ({ conversation_id: id, turn_id: `t-${id}`, active: true, server_authored: true, ...over });

describe('unknownServerTurnIds', () => {
    it('names running server-started turns whose conversation is not in the list', () => {
        const statuses = [turn('a'), turn('b'), turn('c')];
        expect(unknownServerTurnIds(statuses, new Set(['b']), new Set())).toEqual(['a', 'c']);
    });

    it('positive control: nothing when every conversation is known', () => {
        expect(unknownServerTurnIds([turn('a')], new Set(['a']), new Set())).toEqual([]);
    });

    it('leaves out browser-started and finished turns', () => {
        const statuses = [turn('a', { server_authored: false }), turn('b', { active: false }), turn('c')];
        expect(unknownServerTurnIds(statuses, new Set(), new Set())).toEqual(['c']);
    });

    it('leaves out ids already given up on', () => {
        expect(unknownServerTurnIds([turn('a'), turn('b')], new Set(), new Set(['a']))).toEqual(['b']);
    });

    it('does not repeat an id and ignores malformed entries', () => {
        const statuses: any[] = [turn('a'), turn('a'), null, {}, turn(''), { conversation_id: 7, active: true, server_authored: true }];
        expect(unknownServerTurnIds(statuses, new Set(), new Set())).toEqual(['a']);
        expect(unknownServerTurnIds(null as any, new Set(), new Set())).toEqual([]);
    });

    it('is capped per call', () => {
        const statuses = Array.from({ length: 50 }, (_, i) => turn(`c${i}`));
        expect(unknownServerTurnIds(statuses, new Set(), new Set(), 8)).toHaveLength(8);
    });
});

describe('listedInProject', () => {
    it('the project\'s own conversations and global ones', () => {
        expect(listedInProject({ id: 'x', projectId: 'p1' }, 'p1')).toBe(true);
        expect(listedInProject({ id: 'x', projectId: 'p2', isGlobal: true }, 'p1')).toBe(true);
        expect(listedInProject({ id: 'x' }, 'p1')).toBe(true);
    });

    it('not another project\'s', () => {
        expect(listedInProject({ id: 'x', projectId: 'p2' }, 'p1')).toBe(false);
        expect(listedInProject({ id: 'x', projectId: 'p2', isGlobal: false }, 'p1')).toBe(false);
        expect(listedInProject(null, 'p1')).toBe(false);
    });
});
