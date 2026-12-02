/**
 * The start of a diff-apply hold is a message boundary
 * (design/await-diff-apply.md, "The hold is a message boundary").
 *
 * When a hold starts, the response so far is saved as an ordinary assistant
 * message and the live buffer is emptied; what follows the hold is a second
 * message.  The record then reads as if the connection had closed.
 */
import type { CSSProperties } from 'react';
import type { Message } from './types';
import { THINKING_MARKER_RE } from './thinkingBlocks';

/** Something was said: thinking markers alone are not a response (the
 *  server's writer uses the same rule, server_turn.py `_hold_boundary`). */
function saidSomething(content: string): boolean {
    return content.replace(new RegExp(THINKING_MARKER_RE.source, 'g'), '').trim() !== '';
}

/**
 * The message to save for a `diff_wait` event, or null.
 *
 * Only the first `waiting` event of a segment commits (`committed` is
 * updated here).  A browser-started turn saves it under the segment id.  A
 * server-started turn saves it under the server's message id: the server
 * writes the same message under that id when the hold starts.
 */
export function holdBoundaryMessage(
    ev: any,
    content: string,
    committed: Set<string>,
    serverMessageId: string | null,
): Message | null {
    if (!ev || ev.state !== 'waiting') return null;
    const segment = typeof ev.segment_id === 'string' ? ev.segment_id : '';
    if (!segment || committed.has(segment) || !saidSomething(content)) return null;
    committed.add(segment);
    return {
        id: serverMessageId || segment, role: 'assistant', content,
        _timestamp: Date.now(), heldForApply: true,
    } as Message;
}

/**
 * The server message id for the rest of a turn after `boundary` was taken.
 * The server saves what follows a hold as a second message whose id is the
 * hold's segment id; a browser-started turn has no server id at all.
 */
export function serverMessageIdAfterHold(
    ev: any,
    boundary: Message | null,
    serverMessageId: string | null,
): string | null {
    return boundary && serverMessageId ? String(ev.segment_id) : serverMessageId;
}

type SeamMessage = { role?: string; heldForApply?: boolean };

/** The nearest earlier message that is not a system notice. */
function previousSpoken(messages: ReadonlyArray<SeamMessage>, before: number): SeamMessage | undefined {
    for (let i = before - 1; i >= 0; i--) {
        if (messages[i]?.role !== 'system') return messages[i];
    }
    return undefined;
}

/** messages[index] is the continuation of a response saved at a hold. */
export function continuesHeldTurn(messages: ReadonlyArray<SeamMessage>, index: number): boolean {
    if (messages[index]?.role !== 'assistant') return false;
    const prev = previousSpoken(messages, index);
    return !!prev && prev.role === 'assistant' && !!prev.heldForApply;
}

/** The live stream is the continuation of a response saved at a hold. */
export function streamContinuesHeldTurn(messages: ReadonlyArray<SeamMessage>): boolean {
    const prev = previousSpoken(messages, messages.length);
    return !!prev && prev.role === 'assistant' && !!prev.heldForApply;
}

/** A soft line on the side of the continuation that faces the saved response. */
export function heldTurnSeam(isTopToBottom: boolean): CSSProperties {
    const line = '1px dashed rgba(128, 128, 128, 0.4)';
    return isTopToBottom
        ? { borderTop: line, paddingTop: 10, marginTop: 4 }
        : { borderBottom: line, paddingBottom: 10, marginBottom: 4 };
}
