/**
 * A provider refusal's record reaches the transcript as a card
 * (design/refusal-diagnostics.md).  chatApi.ts's stream handler and
 * showError() are not exported, so the wiring is pinned by source-contract
 * checks, as in chatApiModelMemoryError.test.ts; the record helpers and the
 * card are tested directly (utils/__tests__/refusalRecord.test.ts,
 * components/__tests__/RefusalCard.test.tsx).
 *
 * Reported 2026-12-01: the refusal arrived untagged (error_type "unknown"),
 * fell to the generic collapsed block, claimed a 24-character partial
 * response that was a thinking marker, and was written a second time as
 * "[Response interrupted: ...]".
 *
 * Fails until the chatApi.ts, Conversation.tsx and types.ts diffs are applied.
 */
import * as fs from 'fs';
import * as path from 'path';

const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf-8');
const CHAT_API = read('apis', 'chatApi.ts');
const at = (needle: string) => {
    const i = CHAT_API.indexOf(needle);
    expect(i).toBeGreaterThan(-1);
    return i;
};

describe('chatApi.ts: the error frame', () => {
    it('stashes the record with the reasoning the turn streamed, unless a partial response keeps it', () => {
        const i = at('if (jsonData.refusal) {');
        const block = CHAT_API.slice(i, i + 400);
        expect(block).toContain('stashRefusal(conversationId, jsonData.refusal,');
        expect(block).toContain('visibleText(currentContent) ? undefined');
        expect(block).toContain('{ turnId: thinkingTurnId, blocks: thinkingLocal.length }');
    });

    it('routes a refusal by its type before any keyword in the text can pick another banner', () => {
        // The provider's explanation is free text; "credential" in it used to
        // be enough to show the authentication banner.
        const byType = at("if (jsonData.error_type === 'refusal') {");
        expect(byType).toBeLessThan(at("errorText.includes('credential') ||"));
        expect(byType).toBeLessThan(at("errorText.includes('ValidationException') && errorText.includes('Input is too long')"));
        expect(CHAT_API.slice(byType, byType + 500)).toContain("errorResponse = { error: 'refusal', detail: errorText");
    });
});

describe('chatApi.ts: showError', () => {
    it('adds the card message from the record, ahead of every banner and of auto-resend', () => {
        const take = at('const refusal = takeRefusal(conversationId);');
        const block = CHAT_API.slice(take, take + 400);
        expect(block).toContain('content: refusalMessageContent(refusal),');
        expect(block).toMatch(/\n\s+refusal,\n/);
        expect(block).toContain('return;');
        expect(take).toBeLessThan(at('if (isTransientTurnError(errorDetail, errorType))'));
        expect(take).toBeLessThan(at('const isAuthError ='));
    });
});

describe('chatApi.ts: what streamed before the stop', () => {
    it('is kept once, ahead of the card, and not again as "[Response interrupted"', () => {
        const flag = at("const isRefusal = errorResponse.error === 'refusal' && hasRefusal(targetConversationId);");
        const partial = at('const partial = refusalPartial(targetConversationId, currentContent);');
        const show = at("showError(errorMessage, targetConversationId, addMessageToConversation, currentContent.length > 0 ? 'warning' : 'error', errorResponse.error);");
        expect(flag).toBeLessThan(partial);
        expect(partial).toBeLessThan(show);
        const generic = at('if (!isRefusal && currentContent && currentContent.trim()) {');
        expect(show).toBeLessThan(generic);
        expect(CHAT_API.slice(generic, generic + 400)).toContain('[Response interrupted: ');
    });
});

describe('the transcript', () => {
    it('renders a message that carries a record as the card, muted state included', () => {
        const conv = read('components', 'Conversation.tsx');
        expect(conv).toContain("import RefusalCard from './RefusalCard';");
        const i = conv.indexOf(') : msg.refusal ? (');
        expect(i).toBeGreaterThan(-1);
        // Before the generic body, which would print the plain summary.
        expect(i).toBeLessThan(conv.indexOf('hasRenderableBody(msg) ? ('));
        const block = conv.slice(i, i + 500);
        expect(block).toContain('<RefusalCard record={msg.refusal as any} muted={!!msg.muted}');
        expect(block).toContain('index={actualIndex}');
    });

    it('the message type carries the record', () => {
        expect(read('utils', 'types.ts')).toMatch(/\n\s+refusal\?: Record<string, any>;/);
    });
});
