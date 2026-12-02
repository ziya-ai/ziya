/**
 * A human turn that carries only attachments has `content: ''`: the composer
 * stores document text on `message.documents[].text` and leaves the typed
 * text (none) in `content`.
 *
 * Observed 2026-11-27: such a turn failed with a context-size error and then
 * could not be edited, retried or deleted, because it was not drawn at all.
 * Three places treated "no text" as "no message":
 *   - Conversation.tsx gated the whole row on `msg.content`;
 *   - chatApi's isValidMessage dropped it from the history of every later
 *     send, so the document was also lost after a turn that succeeded;
 *   - Retry / Resubmit sent `message.content` ('') as the question, which the
 *     server refuses ("No question provided").
 *
 * The same day: attached documents were re-sent in full on every later turn.
 * They are now saved as files (design/attachment-handles.md).  One over the
 * entry limit is sent as a one-line handle from the start; the rest replay as
 * a handle once ATTACHMENT_GRACE_TURNS human turns follow them.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    hasRenderableBody, isSendableMessage, contentWithDocuments,
    attachmentHandleLine, humansAfterEach, ATTACHMENT_GRACE_TURNS,
} from '../messageBody';

const doc = { filename: 'big.log', text: 'line one\nline two' };
const docOnly = { role: 'human', content: '', documents: [doc] };
const imageOnly = { role: 'human', content: '', images: [{ data: 'x', mediaType: 'image/png' }] };
const P = '.ziya/attachments/c1/ab12cd34-big.log';
const saved = { filename: 'big.log', text: 'line one\nline two', chars: 17, path: P };
const savedOversize = { filename: 'big.log', text: '', chars: 9000000, path: P };

describe('hasRenderableBody', () => {
    it('draws a human turn that has only documents or only images', () => {
        expect(hasRenderableBody(docOnly)).toBe(true);
        expect(hasRenderableBody(imageOnly)).toBe(true);
        expect(hasRenderableBody({ role: 'human', content: '', documents: [savedOversize] })).toBe(true);
    });
    it('draws any message with text, as before', () => {
        expect(hasRenderableBody({ role: 'human', content: 'hi' })).toBe(true);
        expect(hasRenderableBody({ role: 'assistant', content: 'answer' })).toBe(true);
    });
    it('still skips messages with nothing to show', () => {
        expect(hasRenderableBody({ role: 'human', content: '' })).toBe(false);
        expect(hasRenderableBody({ role: 'human', content: '', documents: [], images: [] })).toBe(false);
        expect(hasRenderableBody({ role: 'assistant', content: '' })).toBe(false);
        // An assistant row draws from content only; attachments do not make one.
        expect(hasRenderableBody({ role: 'assistant', content: '', images: imageOnly.images })).toBe(false);
        expect(hasRenderableBody(null)).toBe(false);
    });
});

describe('isSendableMessage', () => {
    it('keeps an attachment-only turn in the history sent to the model', () => {
        expect(isSendableMessage(docOnly)).toBe(true);
        expect(isSendableMessage(imageOnly)).toBe(true);
    });
    it('keeps a turn whose only document is a saved file with no inline text', () => {
        expect(isSendableMessage({ role: 'human', content: '', documents: [savedOversize] })).toBe(true);
    });
    it('keeps text messages and drops empty ones, as before', () => {
        expect(isSendableMessage({ role: 'human', content: 'hi' })).toBe(true);
        expect(isSendableMessage({ role: 'assistant', content: '   ' })).toBe(false);
        expect(isSendableMessage({ role: 'human', content: '' })).toBe(false);
        expect(isSendableMessage({ role: 'human' })).toBe(false);
        expect(isSendableMessage(undefined)).toBe(false);
    });
    it('drops a turn whose only document has neither text nor a saved file', () => {
        expect(isSendableMessage({ role: 'human', content: '', documents: [{ filename: 'a.bin' }] })).toBe(false);
    });
});

describe('contentWithDocuments', () => {
    it('gives an attachment-only turn a non-empty question', () => {
        const q = contentWithDocuments(docOnly);
        expect(q).toContain('**📄 big.log:**');
        expect(q).toContain('line one\nline two');
        expect(q.trim().length).toBeGreaterThan(0);
    });
    it('puts the documents before the typed text', () => {
        const q = contentWithDocuments({ role: 'human', content: 'what is this?', documents: [doc] });
        expect(q.indexOf('big.log')).toBeLessThan(q.indexOf('what is this?'));
    });
    it('does not embed a document the content already carries', () => {
        const once = contentWithDocuments(docOnly);
        expect(contentWithDocuments({ role: 'human', content: once, documents: [doc] })).toBe(once);
    });
    it('returns plain content when there are no documents', () => {
        expect(contentWithDocuments({ role: 'human', content: 'hi' })).toBe('hi');
        expect(contentWithDocuments({ role: 'human' })).toBe('');
    });
});

describe('attachment handles', () => {
    const msg = { role: 'human', content: 'look at this', documents: [saved] };

    it('the grace is four human turns', () => {
        expect(ATTACHMENT_GRACE_TURNS).toBe(4);
    });

    it('a saved attachment is inline during the grace', () => {
        for (let n = 0; n < ATTACHMENT_GRACE_TURNS; n++) {
            const q = contentWithDocuments(msg, n);
            expect(q).toContain('line one\nline two');
            expect(q).not.toContain(P);
        }
    });

    it('and is a one-line handle from the fourth following turn on', () => {
        for (const n of [ATTACHMENT_GRACE_TURNS, ATTACHMENT_GRACE_TURNS + 1, 50]) {
            const q = contentWithDocuments(msg, n);
            expect(q).not.toContain('line one');
            expect(q).toContain(P);
            expect(q).toContain('look at this');
        }
    });

    it('the handle has the same bytes on every later turn', () => {
        expect(contentWithDocuments(msg, 4)).toBe(contentWithDocuments(msg, 40));
    });

    it('an attachment over the entry limit is a handle on its own turn', () => {
        const q = contentWithDocuments({ role: 'human', content: '', documents: [savedOversize] }, 0);
        expect(q).toBe(attachmentHandleLine(savedOversize));
        expect(q).toContain(P);
        expect(q).toContain('9000000 chars');
        expect(q.trim().length).toBeGreaterThan(0);
    });

    it('a handle already in the content is not added again', () => {
        const once = contentWithDocuments({ role: 'human', content: '', documents: [savedOversize] });
        expect(contentWithDocuments({ role: 'human', content: once, documents: [savedOversize] })).toBe(once);
    });

    it('an attachment that was never saved stays inline however old it is', () => {
        expect(contentWithDocuments(docOnly, 99)).toContain('line one\nline two');
    });

    it('humansAfterEach counts the human messages after each index', () => {
        const roles = ['human', 'assistant', 'human', 'system', 'assistant', 'human'];
        expect(humansAfterEach(roles.map(role => ({ role })))).toEqual([2, 2, 1, 1, 1, 0]);
        expect(humansAfterEach([])).toEqual([]);
    });
});

// The helpers fix nothing unless the call sites use them.
describe('call sites', () => {
    const src = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf8');

    it('Conversation gates a row on hasRenderableBody, not on msg.content', () => {
        const conv = src('components', 'Conversation.tsx');
        expect(conv).toMatch(/hasRenderableBody\(msg\)\s*\?\s*\(/);
        expect(conv).not.toMatch(/Skip rendering empty messages entirely\s*\n\s*msg\.content \? \(/);
    });

    it('Retry and Resubmit send the documents as the question', () => {
        const conv = src('components', 'Conversation.tsx');
        const sends = conv.match(/question: [^,\n]+/g) || [];
        expect(sends.length).toBeGreaterThanOrEqual(2);
        expect(sends.filter(s => s.includes('contentWithDocuments(message)')).length).toBeGreaterThanOrEqual(2);
        expect(sends.filter(s => /question: message\.content\b/.test(s))).toEqual([]);
    });

    it('sendPayload filters history with isSendableMessage', () => {
        const api = src('apis', 'chatApi.ts');
        expect(api).toMatch(/const isValidMessage = \(message: any\) => isSendableMessage\(message\);/);
        expect(api).toMatch(/messages\.filter\(isValidMessage\)/);
    });

    it('the replayed history ages each attachment by the human turns after it', () => {
        const api = src('apis', 'chatApi.ts');
        expect(api).toMatch(/humansAfterEach\(messages\)/);
        expect(api).toMatch(/contentWithDocuments\(message, humansAfter\[\w+\]\)/);
        // The old unconditional inflation is gone.
        expect(api).not.toMatch(/const docBlocks = message\.documents/);
    });

    it('the composer saves attachments before sending and builds the question from the saved ones', () => {
        const send = src('components', 'SendChatContainer.tsx');
        expect(send).toMatch(/await persistAttachments\(targetConversationId, attachedDocuments\)/);
        expect(send).toMatch(/const fullContent = contentWithDocuments\(userMessage\)/);
        expect(send).not.toMatch(/const docBlocks = attachedDocuments/);
    });
});
