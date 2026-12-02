/**
 * Which mark a conversation row shows for an unread response.
 *
 * hasUnreadResponse says "something arrived while you were away".  It was
 * drawn as a green check whatever arrived: an error banner, a partial saved
 * when the connection dropped, the replay of a turn a server restart cut
 * off.  unreadOutcome records how the turn ended, and the check is drawn
 * only for a turn that completed.
 *
 * Mirrors unread_outcome in app/utils/server_turn.py.
 */

/** 'posted': another conversation posted a message here; no turn ended. */
export type UnreadOutcome = 'complete' | 'interrupted' | 'error' | 'posted';

/**
 * The outcome for a message's turnStatus.  Anything that is not a
 * registered completion or an error is 'interrupted', an unstamped message
 * included: a caller that forgets to say how the turn ended must not get a
 * check.
 */
export function outcomeOfTurnStatus(status: string | null | undefined): UnreadOutcome {
    if (status === 'complete') return 'complete';
    if (status === 'error') return 'error';
    return 'interrupted';
}

/**
 * The status of the message saved when a stream ends without an error.
 * Complete needs the server's done frame; a stream_end reason (the relay's
 * 'cancelled' or 'interrupted') overrides it.
 */
export function finalTurnStatus(sawDone: boolean, streamEndReason: string | null): 'complete' | 'interrupted' {
    return sawDone && !streamEndReason ? 'complete' : 'interrupted';
}

/** The reason carried by a stream_end frame, or null. */
export function streamEndReasonOf(frame: unknown): string | null {
    if (!frame || typeof frame !== 'object') return null;
    const f = frame as { type?: unknown; reason?: unknown };
    return f.type === 'stream_end' && typeof f.reason === 'string' && f.reason ? f.reason : null;
}

/**
 * The mark for a conversation, or null when nothing is unread.  A record
 * marked before unreadOutcome existed keeps its check.
 */
export function unreadMark(
    conv: { hasUnreadResponse?: boolean; unreadOutcome?: string | null } | null | undefined,
): UnreadOutcome | null {
    if (!conv?.hasUnreadResponse) return null;
    const o = conv.unreadOutcome;
    return o === 'interrupted' || o === 'error' || o === 'posted' ? o : 'complete';
}
