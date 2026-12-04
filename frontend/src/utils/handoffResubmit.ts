/**
 * The question a handoff carries into its continuation.
 *
 * "Continue in a new conversation" on the context recovery card hands off a
 * conversation whose last question was never answered: the prompt did not
 * fit.  The continuation used to open at an idle composer and the question
 * had to be typed again.  The card records the question here; HandoffDrawer
 * sends it as the continuation's first message when it commits.
 *
 * Kept by source conversation, not on the open-drawer event: drafting a
 * conversation that overflowed usually goes to a separate drafter
 * conversation, and the drawer is reopened later from the token bar or the
 * sidebar, which know nothing about the card.
 *
 * In memory only.  After a reload the card is still in the transcript and
 * its button records the question again.
 */
import type { DocumentAttachment, ImageAttachment, Message } from './types';
import { contentWithDocuments } from './messageBody';

export interface PendingQuery {
    content: string;
    images?: ImageAttachment[];
    documents?: DocumentAttachment[];
    /** `_timestamp` of the message in the source conversation. */
    askedAt?: number;
}

const pending = new Map<string, PendingQuery>();

const hasBody = (m: Message): boolean =>
    (typeof m.content === 'string' && m.content.trim().length > 0)
    || (Array.isArray(m.images) && m.images.length > 0)
    || (Array.isArray(m.documents) && m.documents.length > 0);

/** The last question a person asked: the newest human message that is not
 *  muted, is not mid-turn tool feedback, and has something to send. */
export function lastQuery(messages: ReadonlyArray<Message> | null | undefined): Message | null {
    if (!Array.isArray(messages)) return null;
    for (let i = messages.length - 1; i >= 0; i--) {
        const m = messages[i];
        if (m && m.role === 'human' && !m.muted && !m._isFeedback && hasBody(m)) return m;
    }
    return null;
}

/** Record the source's last question as the one its handoff will send.
 *  Replaces any earlier record; with no question, removes it. */
export function rememberPendingQuery(
    conversationId: string, messages: ReadonlyArray<Message> | null | undefined,
): PendingQuery | null {
    if (!conversationId) return null;
    const m = lastQuery(messages);
    if (!m) {
        pending.delete(conversationId);
        return null;
    }
    const q: PendingQuery = {
        content: typeof m.content === 'string' ? m.content : '',
        images: m.images?.length ? m.images : undefined,
        documents: m.documents?.length ? m.documents : undefined,
        askedAt: m._timestamp,
    };
    pending.set(conversationId, q);
    return q;
}

/** The recorded question, while it is still the source's last one.  Pass the
 *  source's messages when they are loaded: a question asked since then
 *  replaces the recorded one, which is no longer what the person is waiting
 *  on.  An empty list (a conversation not loaded in this tab) is not
 *  evidence either way. */
export function pendingQueryFor(
    conversationId: string | null | undefined, messages?: ReadonlyArray<Message> | null,
): PendingQuery | null {
    if (!conversationId) return null;
    const q = pending.get(conversationId);
    if (!q) return null;
    if (Array.isArray(messages) && messages.length > 0) {
        const last = lastQuery(messages);
        if (!last || last.content !== q.content) return null;
        if (q.askedAt != null && last._timestamp != null && last._timestamp !== q.askedAt) return null;
    }
    return q;
}

export function clearPendingQuery(conversationId: string | null | undefined): void {
    if (conversationId) pending.delete(conversationId);
}

/** The continuation's first turn: the message as the transcript keeps it,
 *  and the text the model receives (attachments in front of the typed text,
 *  as SendChatContainer sends a new message). */
export function continuationFirstTurn(q: PendingQuery, now: number): { userMessage: Message; question: string } {
    const userMessage: Message = {
        role: 'human',
        content: q.content,
        _timestamp: now,
        images: q.images,
        documents: q.documents,
    };
    return { userMessage, question: contentWithDocuments(userMessage) };
}

// The question was sent again in the source ("Apply and resume", a retry
// button): it is being answered there and must not also open a continuation.
if (typeof window !== 'undefined') {
    window.addEventListener('retryContextError', (e: Event) => {
        clearPendingQuery((e as CustomEvent).detail?.conversationId);
    });
}
