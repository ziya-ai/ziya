/**
 * What counts as a message having a body.
 *
 * A human turn sent with only attachments has `content: ''`: document text
 * lives on `documents[].text` so the bubble can draw file chips.  Testing
 * `content` alone therefore treats such a turn as empty.  It was not drawn
 * (so a failed one could not be edited, retried or deleted) and it was
 * dropped from the history of every later send.
 */

const hasText = (m: any): boolean =>
    typeof m?.content === 'string' && m.content.trim().length > 0;

const hasImages = (m: any): boolean =>
    Array.isArray(m?.images) && m.images.length > 0;

const hasDocuments = (m: any): boolean =>
    Array.isArray(m?.documents) && m.documents.length > 0;

// A saved attachment with no inline text still reaches the model, as a handle.
const hasDocumentText = (m: any): boolean =>
    Array.isArray(m?.documents) && m.documents.some((d: any) => d && (d.text || d.path));

/** The conversation view draws a row for this message. */
export function hasRenderableBody(m: any): boolean {
    if (!m || typeof m !== 'object') return false;
    if (m.content) return true;
    // Only the human branch draws attachments.
    return m.role === 'human' && (hasImages(m) || hasDocuments(m));
}

/** The message carries something to send to the model. */
export function isSendableMessage(m: any): boolean {
    if (!m || typeof m !== 'object') return false;
    if (hasText(m)) return true;
    if (m.content != null && typeof m.content !== 'string') return false;
    return hasImages(m) || hasDocumentText(m);
}

/** Human turns that must follow an attachment before it replays as a handle. */
export const ATTACHMENT_GRACE_TURNS = 4;

/**
 * One line naming a saved attachment.  Built from fixed fields only, so its
 * bytes never change once it is in the replayed history.
 */
export function attachmentHandleLine(d: any): string {
    return `**📎 ${d.filename}** is an attached file that is not in context: `
        + `\`${d.path}\` (${d.chars ?? 0} chars). Read or search it with tools when it is needed.`;
}

/** For each message, how many human messages come after it. */
export function humansAfterEach(messages: any[]): number[] {
    const out: number[] = new Array(messages.length).fill(0);
    let humans = 0;
    for (let i = messages.length - 1; i >= 0; i--) {
        out[i] = humans;
        if (messages[i]?.role === 'human') humans++;
    }
    return out;
}

/**
 * The message's text as the model receives it: its attachments first, then
 * the typed text (design/attachment-handles.md).
 *
 * An attachment is sent in full until ATTACHMENT_GRACE_TURNS human turns
 * follow it, then as a one-line handle.  One saved without inline text (over
 * the entry limit) is a handle from the start; one that was never saved has
 * no path and stays inline.  A block or handle already in the content is
 * not added again.
 */
export function contentWithDocuments(m: any, humansAfter = 0): string {
    const content = typeof m?.content === 'string' ? m.content : '';
    if (!hasDocuments(m)) return content;
    const blocks: string[] = [];
    for (const d of m.documents) {
        if (!d) continue;
        const asHandle = !!d.path && (!d.text || humansAfter >= ATTACHMENT_GRACE_TURNS);
        if (asHandle) {
            if (!content.includes(d.path)) blocks.push(attachmentHandleLine(d));
        } else if (d.text && !content.includes(`**📄 ${d.filename}:**`)) {
            blocks.push(`**📄 ${d.filename}:**\n\`\`\`\n${d.text}\n\`\`\``);
        }
    }
    if (blocks.length === 0) return content;
    return blocks.join('\n\n') + (content.trim() ? '\n\n' + content : '');
}

/** True when the message has attachments of either kind. */
export function hasAttachments(m: any): boolean {
    return hasImages(m) || hasDocuments(m);
}

export const __test = { hasText, hasImages, hasDocuments, hasDocumentText };

export default hasRenderableBody;
