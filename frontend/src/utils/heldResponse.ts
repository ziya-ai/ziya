/**
 * The finished response of a turn that is held open
 * (design/await-diff-apply.md).
 *
 * A held turn has stopped generating, but its response is not a stored
 * message until the stream ends: it lives in streamedContentMap.  Anything
 * that copies or sends a conversation's messages (fork, handoff draft) must
 * add it, or the copy ends on a question with no answer.
 *
 * Returns null when the turn is not held: streamed text is then a response
 * still being written, which is not copied.
 */
import type { Message } from './types';
import { getDiffWait } from './diffWaitStore';

export function heldResponseMessage(
    conversationId: string,
    streamedContentMap: ReadonlyMap<string, string>,
): Message | null {
    if (!conversationId || !getDiffWait(conversationId)) return null;
    const content = streamedContentMap.get(conversationId) ?? '';
    if (!content.trim()) return null;
    return { role: 'assistant', content, _timestamp: Date.now() } as Message;
}
