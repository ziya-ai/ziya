/**
 * @jest-environment jsdom
 *
 * The question a handoff carries into its continuation
 * (utils/handoffResubmit.ts).  Reported 2026-12-02: choosing "Continue in a
 * new conversation" on the context recovery card left the continuation at an
 * idle composer; the question that did not fit had to be typed again.
 *
 * The card records the source's last question; the drawer reads it at
 * commit.  These pin which message that is and when the record stops being
 * valid.  The card-to-drawer-to-send path is in
 * components/__tests__/handoffResubmitQuery.test.tsx.
 */
import {
    clearPendingQuery, continuationFirstTurn, lastQuery, pendingQueryFor, rememberPendingQuery,
} from '../handoffResubmit';

const human = (content: string, extra: Record<string, any> = {}): any => ({ role: 'human', content, ...extra });
const ai = (content: string, extra: Record<string, any> = {}): any => ({ role: 'assistant', content, ...extra });
const IMG = { data: 'AAAA', mediaType: 'image/png' as const };
const DOC = { filename: 'notes.txt', text: 'DOC BODY', type: 'txt', chars: 8 };

describe('lastQuery', () => {
    it('is the newest human message, past the error card that followed it', () => {
        const msgs = [human('first', { _timestamp: 1 }), ai('answer'),
            human('the one that did not fit', { _timestamp: 5 }), ai('did not fit', { contextRecovery: {} })];
        expect(lastQuery(msgs)?.content).toBe('the one that did not fit');
    });

    it('skips muted messages, mid-turn tool feedback and empty messages', () => {
        const msgs = [human('the question', { _timestamp: 1 }), ai('working'),
            human('use the other file', { _isFeedback: true }), human('muted later one', { muted: true }),
            human('   ')];
        expect(lastQuery(msgs)?.content).toBe('the question');
    });

    it('accepts a message that is only attachments', () => {
        expect(lastQuery([human('typed'), human('', { images: [IMG] })])?.images).toEqual([IMG]);
    });

    it('is null without a human message or a list', () => {
        expect(lastQuery([ai('hello')])).toBeNull();
        expect(lastQuery(undefined)).toBeNull();
    });
});

describe('the pending question of a source conversation', () => {
    const msgs = [human('first', { _timestamp: 1 }), ai('answer'),
        human('the one that did not fit', { _timestamp: 5, images: [IMG], documents: [DOC] })];

    afterEach(() => { clearPendingQuery('src'); clearPendingQuery('other'); });

    it('is what was recorded, with its attachments, until cleared', () => {
        expect(pendingQueryFor('src')).toBeNull();
        rememberPendingQuery('src', msgs);
        expect(pendingQueryFor('src')).toEqual(
            { content: 'the one that did not fit', images: [IMG], documents: [DOC], askedAt: 5 });
        expect(pendingQueryFor('other')).toBeNull();
        clearPendingQuery('src');
        expect(pendingQueryFor('src')).toBeNull();
    });

    it('recording a conversation with no question removes an earlier record', () => {
        rememberPendingQuery('src', msgs);
        expect(rememberPendingQuery('src', [ai('only this')])).toBeNull();
        expect(pendingQueryFor('src')).toBeNull();
    });

    it('survives replies and an unloaded message list, not a newer question', () => {
        rememberPendingQuery('src', msgs);
        expect(pendingQueryFor('src', [...msgs, ai('did not fit', { contextRecovery: {} })])).not.toBeNull();
        expect(pendingQueryFor('src', [])).not.toBeNull();
        expect(pendingQueryFor('src', [...msgs, human('never mind, do this instead', { _timestamp: 9 })])).toBeNull();
        // The same words asked again later are a different question.
        expect(pendingQueryFor('src', [...msgs, human('the one that did not fit', { _timestamp: 9 })])).toBeNull();
    });

    it('is dropped when the question is sent again in the source', () => {
        rememberPendingQuery('src', msgs);
        rememberPendingQuery('other', msgs);
        window.dispatchEvent(new CustomEvent('retryContextError', { detail: { conversationId: 'src' } }));
        expect(pendingQueryFor('src')).toBeNull();
        expect(pendingQueryFor('other')).not.toBeNull();
    });
});

describe('continuationFirstTurn', () => {
    it('keeps the typed text in the transcript and sends the attachments with it', () => {
        const q = { content: 'summarise this', images: [IMG], documents: [DOC], askedAt: 5 };
        const { userMessage, question } = continuationFirstTurn(q, 1234);
        expect(userMessage).toEqual(
            { role: 'human', content: 'summarise this', _timestamp: 1234, images: [IMG], documents: [DOC] });
        expect(question).toContain('notes.txt');
        expect(question).toContain('DOC BODY');
        expect(question.endsWith('summarise this')).toBe(true);
    });

    it('a plain question is sent as typed', () => {
        const { userMessage, question } = continuationFirstTurn({ content: 'why is it slow?' }, 7);
        expect(question).toBe('why is it slow?');
        expect(userMessage.images).toBeUndefined();
    });
});
