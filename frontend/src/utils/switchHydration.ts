/**
 * Moving into a conversation whose messages are not in memory yet.
 *
 * The sidebar holds most conversations as shells: message bodies stripped to
 * first+last with empty content, or no messages at all (utils/conversationShell.ts,
 * syncMerge's summary records).  loadConversation used to switch the view
 * first and read the full record from IndexedDB afterwards, so for the length
 * of that read the view showed the shell: an empty conversation, as if a new
 * one had been created, until the transcript replaced it.  Longer
 * conversations read longer, so the blank lasted longer.
 *
 * Now the local read runs first, bounded by SWITCH_HYDRATE_BUDGET_MS, and the
 * body and the switch commit together.  Past the budget (or when only the
 * server has the body) the view switches and Conversation shows a loading
 * placeholder for a record isAwaitingBody reports, instead of the shell.
 */
import type { Conversation, Message } from './types';

/** How long a click waits on IndexedDB before switching without the body. */
export const SWITCH_HYDRATE_BUDGET_MS = 1000;

export const BUDGET_EXPIRED: unique symbol = Symbol('switch-hydrate-budget-expired');

/** `p`'s value, or BUDGET_EXPIRED if it has not settled within `ms`. */
export function withinBudget<T>(p: Promise<T>, ms: number): Promise<T | typeof BUDGET_EXPIRED> {
    return new Promise(resolve => {
        const timer = setTimeout(() => resolve(BUDGET_EXPIRED), ms);
        p.then(
            value => { clearTimeout(timer); resolve(value); },
            () => { clearTimeout(timer); resolve(BUDGET_EXPIRED); },
        );
    });
}

const contentLength = (messages: readonly any[] | undefined): number =>
    (messages || []).reduce(
        (n: number, m: any) => n + (typeof m?.content === 'string' ? m.content.length : 0), 0);

/**
 * The stored record's messages if they should replace what is in memory, else
 * null.  The same test loadConversation applies to its IndexedDB read: a
 * stored shell is never a body, and the stored record must hold more messages
 * or more text (a stripped pair and a real two-message chat have the same
 * length).
 */
export function usableLocalBody(entry: Pick<Conversation, 'messages'> | null | undefined,
                                stored: Conversation | null | undefined): Message[] | null {
    const stored_msgs = stored?.messages ?? [];
    if (!stored || stored_msgs.length === 0 || (stored as any)._isShell) return null;
    const local = entry?.messages ?? [];
    if (stored_msgs.length > local.length || contentLength(stored_msgs) > contentLength(local)) {
        return stored_msgs;
    }
    return null;
}

/**
 * True when what is in memory for `conv` is not its transcript: a shell with
 * stripped bodies, or a summary that knows of messages it does not hold.  A
 * conversation that really is empty (no messages, count 0) is not awaiting.
 */
export function isAwaitingBody(conv: Conversation | null | undefined): boolean {
    if (!conv) return false;
    const held = conv.messages?.length ?? 0;
    if ((conv as any)._isShell && held > 0) return true;
    return held === 0 && ((conv as any)._fullMessageCount ?? 0) > 0;
}
