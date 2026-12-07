/**
 * Give attached documents a path before they are sent
 * (design/attachment-handles.md).
 *
 * The server references a matching file in the project or writes a copy
 * under .ziya/attachments/, and says whether the attachment is small enough
 * to send inline.  One that is not has its text dropped here, so it is
 * neither stored on the message nor sent again.
 *
 * A failed save leaves the document as it was: inline, with no path.  So
 * does one the server never answers: the send waits for this, and with no
 * deadline Send stayed on its spinner and the message was never sent.
 */
import { DocumentAttachment } from './types';
import { timedFetchJson, MUTATE_TIMEOUT_MS } from '../api/timedFetch';

async function persistOne(conversationId: string, doc: DocumentAttachment): Promise<DocumentAttachment> {
    if (!doc || !doc.text || doc.path) return doc;
    try {
        const headers: Record<string, string> = { 'Content-Type': 'application/json' };
        const projectPath = (window as any).__ZIYA_CURRENT_PROJECT_PATH__;
        if (projectPath) headers['X-Project-Root'] = projectPath;
        const saved = await timedFetchJson<any>('/api/attachments', {
            method: 'POST',
            headers,
            body: JSON.stringify({
                conversation_id: conversationId,
                filename: doc.filename,
                text: doc.text,
            }),
        }, MUTATE_TIMEOUT_MS, 'Save attachment');
        if (!saved || typeof saved.path !== 'string' || !saved.path) return doc;
        return {
            ...doc,
            path: saved.path,
            sha256: saved.sha256,
            source: saved.source,
            text: saved.inline === false ? '' : doc.text,
        };
    } catch (e) {
        console.warn('Attachment save failed; sending it inline:', doc.filename, e);
        return doc;
    }
}

export async function persistAttachments(
    conversationId: string,
    docs: DocumentAttachment[],
): Promise<DocumentAttachment[]> {
    return Promise.all((docs || []).map(d => persistOne(conversationId, d)));
}
