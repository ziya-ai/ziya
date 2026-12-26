/**
 * Messages queued while a shell's body was recovered, applied to that body.
 *
 * Found 2026-12-24 (conversation 41442718): a turn held 11 hours for diff
 * apply.  The record's hold-boundary message (id = the hold's segment id)
 * appeared twice in the tab, and the turn's final message never reached
 * IndexedDB or the server.  Both come from the shell-recovery apply step in
 * ChatContext.addMessageToConversation: it matched queued messages against
 * the body by role+content only, and it put the result in React state
 * without saving it.
 */
import * as fs from 'fs';
import * as path from 'path';
import { applyQueuedToRecovered } from '../shellRecovery';

const M = (id: string, role: string, content: string, extra: any = {}) =>
    ({ id, role, content, ...extra }) as any;

const BASE = [M('h0', 'human', 'q'), M('seg-1', 'assistant', 'said <think:turnA:0> so far', { turnStatus: 'complete' })];

describe('applyQueuedToRecovered', () => {
    it('appends a message the body does not hold', () => {
        const final = M('new-1', 'assistant', 'the rest');
        const { messages, fresh } = applyQueuedToRecovered(BASE, [final]);
        expect(messages.map(m => m.id)).toEqual(['h0', 'seg-1', 'new-1']);
        expect(fresh).toEqual([final]);
    });

    it('drops a replayed message with the same id and different text', () => {
        // The replay of a rejoined turn: same segment id, another stream's
        // thinking-marker id in the text.
        const replay = M('seg-1', 'assistant', 'said <think:turnB:0> so far', { turnStatus: 'complete' });
        const { messages, fresh } = applyQueuedToRecovered(BASE, [replay, M('new-1', 'assistant', 'the rest')]);
        expect(messages.map(m => m.id)).toEqual(['h0', 'seg-1', 'new-1']);
        expect(messages[1].content).toBe(BASE[1].content);
        expect(fresh.map(m => m.id)).toEqual(['new-1']);
    });

    it('still drops a message matched by role and content', () => {
        const { messages } = applyQueuedToRecovered(BASE, [M('other-id', 'human', 'q')]);
        expect(messages.map(m => m.id)).toEqual(['h0', 'seg-1']);
    });

    it("puts a turn's final text in place of the server's partial save", () => {
        const base = [M('h0', 'human', 'q'), M('srv-1', 'assistant', 'part', { turnStatus: 'streaming', serverTurn: { turnId: 't' } })];
        const { messages, fresh } = applyQueuedToRecovered(base, [M('srv-1', 'assistant', 'part and the end', { turnStatus: 'complete' })]);
        expect(messages).toHaveLength(2);
        expect(messages[1]).toMatchObject({ id: 'srv-1', content: 'part and the end', turnStatus: 'complete', serverTurn: { turnId: 't' } });
        expect(fresh).toEqual([]);
    });

    it('returns the body itself when nothing was queued', () => {
        const { messages, fresh } = applyQueuedToRecovered(BASE, []);
        expect(messages).toEqual(BASE);
        expect(fresh).toEqual([]);
    });
});

describe('ChatContext shell-recovery apply step', () => {
    const CHAT = fs.readFileSync(
        path.resolve(__dirname, '..', '..', 'context', 'ChatContext.tsx'), 'utf8');
    const start = CHAT.indexOf('const toApply = queue.get(conversationId) ?? [];');
    const end = CHAT.indexOf("console.error('Shell recovery failed:'", start);
    const step = CHAT.slice(start, end);

    it('is found (positive: the step exists)', () => {
        expect(start).toBeGreaterThan(-1);
        expect(end).toBeGreaterThan(start);
    });

    it('applies the queue through applyQueuedToRecovered', () => {
        expect(step).toMatch(/applyQueuedToRecovered\(base, toApply\)/);
        expect(step).not.toMatch(/b\.role === m\.role && b\.content === m\.content/);
    });

    it('saves the result, so it reaches IndexedDB and the server push', () => {
        expect(step).toMatch(/queueSave\(next, \{ changedIds: \[conversationId\] \}\)/);
    });
});
