/**
 * Sending the question again, without the user, after a turn failed for a
 * reason that is expected to pass.
 *
 * A turn that ends with a connection error to the model, or that the relay
 * ended because the server restarted or nobody was attached, leaves a
 * warning or error mark on its row and waits for the user to press Retry.
 * After a suspend/resume that is every conversation that was working.  For
 * these causes the question is sent again, at most MAX_AUTO_RESUMES times
 * per question, for any conversation this tab holds in full, on screen or
 * not.  The failed attempt's messages (banner, partial) are removed first,
 * as the Retry buttons do.
 *
 * Not resumed: a turn the user stopped or superseded, authentication and
 * context-size errors (they need the user), a turn that ended by the
 * iteration cap, a turn the server started itself, and a conversation held
 * only as a shell (its history is not in memory to send).
 *
 * Pure.  ChatTurnReattachWatcher listens for the event and acts.
 */
import type { Message } from './types';
import type { TurnProbe } from './streamBreakRecovery';

/** Window event raised when a turn ended in a way that may be resumable. */
export const CHAT_TURN_FAILED_EVENT = 'chatTurnFailed';
export const MAX_AUTO_RESUMES = 2;
/** Wait before the first and before later attempts for the same question. */
export const AUTO_RESUME_DELAYS_MS = [3000, 15000];

export type TurnFailureCause =
    /** The server could not reach the model. */
    | 'connection_error'
    /** The stream closed with a stream_end reason from the relay. */
    | 'stream_end'
    /** The stream broke and the server has no turn to rejoin. */
    | 'no_turn';

export interface TurnFailedDetail {
    conversationId: string;
    cause: TurnFailureCause;
    reason?: string | null;
}

export function announceTurnFailed(detail: TurnFailedDetail): void {
    window.dispatchEvent(new CustomEvent(CHAT_TURN_FAILED_EVENT, { detail }));
}

/** An error the model endpoint or the network is expected to recover from. */
export function isTransientTurnError(errorDetail: string, errorType?: string): boolean {
    const d = errorDetail || '';
    return errorType === 'connection_error'
        || errorType === 'connectivity'
        || d.includes('Could not connect to the endpoint')
        || d.includes('EndpointConnectionError')
        || d.includes('Connection aborted')
        || d.includes('Connection broken')
        || d.includes('Network connectivity issue');
}

/** Relay end reasons (chat_turn_relay.py) that were nobody's decision. */
export const RESUMABLE_END_REASONS: ReadonlySet<string> =
    new Set(['unwatched', 'server_restart', 'server_shutdown']);

/** Whether the server's view of the turn allows sending the question again. */
export function causeIsResumable(
    detail: TurnFailedDetail, probe: TurnProbe,
): { ok: boolean; reason: string } {
    if (!probe.reachable) return { ok: false, reason: 'server unreachable' };
    const status = probe.status;
    if (status?.active) return { ok: false, reason: 'a turn is running' };
    if (status?.server_authored) return { ok: false, reason: 'the server started this turn' };
    if (detail.cause === 'stream_end') {
        const ended = status?.end_reason || '';
        return RESUMABLE_END_REASONS.has(ended)
            ? { ok: true, reason: ended }
            : { ok: false, reason: `turn ended: ${ended || detail.reason || 'unknown'}` };
    }
    return { ok: true, reason: detail.cause };
}

export type AutoResumePlan =
    | { resume: false; reason: string }
    | {
        resume: true;
        question: string;
        /** The messages without the failed attempt. */
        keep: Message[];
        /** Indexes, in the input, of the failed attempt's messages. */
        dropIndexes: number[];
        /** Identifies the question, for the attempt count. */
        key: string;
    };

const FAILED = new Set(['error', 'interrupted']);

export function planAutoResume(
    messages: ReadonlyArray<Message>,
    opts: { isShell: boolean; attempts: number },
): AutoResumePlan {
    if (opts.isShell) return { resume: false, reason: 'conversation history is not loaded' };
    let h = -1;
    for (let i = messages.length - 1; i >= 0; i--) {
        if (!messages[i].muted && messages[i].role === 'human') { h = i; break; }
    }
    if (h < 0) return { resume: false, reason: 'no question to send again' };
    const dropIndexes: number[] = [];
    for (let i = h + 1; i < messages.length; i++) {
        const m = messages[i];
        if (m.muted || m.role === 'system') continue;
        if (m.role === 'assistant' && FAILED.has(m.turnStatus || '')) { dropIndexes.push(i); continue; }
        // Part of the turn stands (a finished segment, a post): sending the
        // question again would answer it twice.
        return { resume: false, reason: 'the turn left more than a failed attempt' };
    }
    if (opts.attempts >= MAX_AUTO_RESUMES) {
        return { resume: false, reason: `already sent again ${opts.attempts} times` };
    }
    const human = messages[h];
    const drop = new Set(dropIndexes);
    return {
        resume: true,
        question: human.content,
        keep: messages.filter((_, i) => !drop.has(i)),
        dropIndexes,
        key: human.id || String(human._timestamp ?? h),
    };
}
