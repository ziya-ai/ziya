/**
 * What to do when the connection carrying a chat turn's stream breaks
 * (network drop, laptop suspend) while the turn itself was not stopped.
 *
 * A chat turn is a server-side task (app/agents/chat_turn_relay.py); the
 * connection is one subscriber.  The read-error path in chatApi used to
 * save the text received so far as an assistant message and fire a retry
 * that re-sent the question.  Two things went wrong:
 *
 *  - the retry handler only acts for the conversation on screen, so a
 *    background conversation kept the partial.  The turn went on to finish
 *    on the server, and because the transcript now ended with an assistant
 *    message, nothing ever replayed the finished answer;
 *  - for the conversation on screen, the re-send superseded the turn that
 *    was still running and started it again from nothing.
 *
 * Now chatApi only announces the break.  ChatTurnReattachWatcher probes
 * the server and rejoins the turn; the relay's replay starts from the
 * turn's first frame, so nothing is saved in between.  The partial is
 * saved (and the old retry fired) only when the server has no such turn
 * or cannot be reached.
 *
 * Pure apart from probeTurn's fetch.
 */
import type { Message } from './types';
import { ChatTurnStatus, decideReattach, stampServerMessageId } from './chatTurnReattach';

/** Window event chatApi raises when a stream read fails. */
export const CHAT_STREAM_BROKEN_EVENT = 'chatStreamBroken';

/** Wait before each probe.  After a resume the network takes a while. */
export const RECOVERY_DELAYS_MS = [800, 2000, 4000, 8000, 15000];
/** A turn whose stream keeps breaking is rejoined at most this many times. */
export const MAX_RECOVERIES_PER_TURN = 5;
export const PROBE_TIMEOUT_MS = 5000;
/** Delay before the re-send retry, once the partial has been saved. */
export const FALLBACK_RETRY_DELAY_MS = 800;
/** Marks the saved partial so the retry handler can remove it. */
export const INTERRUPTION_SENTINEL = '<span class="stream-interruption-sentinel"></span>';

export interface StreamBrokenDetail {
    conversationId: string;
    /** Text received on the broken connection ('' when none). */
    partialContent: string;
    /** Id the server saves this turn's message under, when it started the turn. */
    serverMessageId: string | null;
}

export function announceStreamBroken(detail: StreamBrokenDetail): void {
    window.dispatchEvent(new CustomEvent(CHAT_STREAM_BROKEN_EVENT, { detail }));
}

export interface TurnProbe {
    /** False when the server did not answer (or answered with an error). */
    reachable: boolean;
    status: ChatTurnStatus | null;
}

/** The relay's view of the conversation, telling "no turn" from "no answer". */
export async function probeTurn(
    conversationId: string,
    fetchImpl: typeof fetch = fetch,
): Promise<TurnProbe> {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), PROBE_TIMEOUT_MS);
    try {
        const res = await fetchImpl(
            `/api/chat/turn/${encodeURIComponent(conversationId)}`, { signal: ctl.signal });
        if (!res.ok) return { reachable: false, status: null };
        const body = (await res.json()) as Partial<ChatTurnStatus> | null;
        return { reachable: true, status: body && body.turn_id ? (body as ChatTurnStatus) : null };
    } catch {
        return { reachable: false, status: null };
    } finally {
        clearTimeout(timer);
    }
}

export type BreakRecovery =
    | { action: 'reattach'; question: string; turnId: string }
    /** The server did not answer; probe again. */
    | { action: 'wait' }
    /** Nothing to do: the answer is, or will be, on the record. */
    | { action: 'leave'; reason: string }
    /** Save the partial and fall back to the re-send retry. */
    | { action: 'fallback'; reason: string };

export function decideBreakRecovery(
    probe: TurnProbe,
    messages: Message[],
    opts: { lastAttempt: boolean; priorRecoveries: number },
): BreakRecovery {
    if (!probe.reachable) {
        return opts.lastAttempt
            ? { action: 'fallback', reason: 'server unreachable' } : { action: 'wait' };
    }
    const status = probe.status;
    if (!status) return { action: 'fallback', reason: 'no turn on server' };
    if (opts.priorRecoveries >= MAX_RECOVERIES_PER_TURN) {
        return { action: 'fallback', reason: 'turn rejoined too many times' };
    }
    // The turn id is not checked against earlier reattaches: the stream
    // that broke may itself have been one.  This tab holds the streaming
    // mark for the recovery, so "streaming locally" is not a reason to skip.
    const decision = decideReattach(status, messages, false, new Set());
    if (decision.reattach) {
        return { action: 'reattach', question: decision.question, turnId: decision.turnId };
    }
    if (status.server_authored && !status.active) {
        return { action: 'leave', reason: decision.reason };
    }
    let last: Message | undefined;
    for (let i = messages.length - 1; i >= 0 && !last; i--) {
        if (!messages[i].muted) last = messages[i];
    }
    if (last && last.role !== 'human') return { action: 'leave', reason: decision.reason };
    return { action: 'fallback', reason: decision.reason };
}

/** The partial as a stored message, or null when nothing was received. */
export function interruptedPartialMessage(detail: StreamBrokenDetail, now: number = Date.now()): Message | null {
    if (!detail.partialContent || !detail.partialContent.trim()) return null;
    return stampServerMessageId({
        role: 'assistant',
        content: `${detail.partialContent}\n\n${INTERRUPTION_SENTINEL}`,
        turnStatus: 'interrupted',
        _timestamp: now,
    }, detail.serverMessageId);
}
