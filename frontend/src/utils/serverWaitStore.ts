/**
 * What the server says each running conversation is waiting on the user
 * for, from the running-turn poll (ACTIVE_CHAT_TURNS_EVENT) every visible
 * tab already makes.
 *
 * The other wait stores are fed by stream frames, so the list trusts them
 * only while this window has the conversation marked as streaming.  A
 * window that never saw the turn start (another browser, a mirror tab
 * that did not take an orphaned turn over) then showed no amber mark, or
 * an unread check left by an earlier turn.  This answer needs no such
 * gate: each poll replaces the last, and a failed poll publishes an empty
 * list, so an entry cannot outlive its wait by more than one poll.
 */
import { useSyncExternalStore } from 'react';
import { ACTIVE_CHAT_TURNS_EVENT } from './chatTurnReattach';
import { CONSENT_HOLD_PREFIX } from './consentWaitStore';
import type { WaitReason } from './chatTreeFolderBadge';

/** The waits the server can report (a task's question comes from the run index). */
export type ServerWait = Exclude<WaitReason, 'question'>;

/** Prefix of the relay hold reason the context recovery hold sets
 *  (app/utils/overflow_hold.py). */
export const CONTEXT_HOLD_PREFIX = 'context_recovery:';

/** One status's wait, in the row's order: diffs, context card, approval. */
export function serverWaitOf(status: any): ServerWait | null {
    if (!status || status.active === false) return null;
    if (status.awaiting_apply === true) return 'apply';
    const reasons: unknown[] = Array.isArray(status.hold_reasons) ? status.hold_reasons : [];
    const has = (prefix: string) => reasons.some(r => typeof r === 'string' && r.startsWith(prefix));
    if (has(CONTEXT_HOLD_PREFIX)) return 'context';
    if (has(CONSENT_HOLD_PREFIX)) return 'consent';
    return null;
}

let current = new Map<string, ServerWait>();
const listeners = new Set<() => void>();
// Replaced only when some conversation's wait changes.
let lookup: (conversationId?: string | null) => ServerWait | null = () => null;

export function noteActiveTurnsForWaits(statuses: unknown): void {
    if (!Array.isArray(statuses)) return;
    const next = new Map<string, ServerWait>();
    for (const s of statuses) {
        const cid = (s as any)?.conversation_id;
        if (typeof cid !== 'string' || !cid) continue;
        const w = serverWaitOf(s);
        if (w) next.set(cid, w);
    }
    let same = next.size === current.size;
    if (same) next.forEach((w, cid) => { if (current.get(cid) !== w) same = false; });
    if (same) return;
    current = next;
    lookup = (conversationId) => (conversationId && next.get(conversationId)) || null;
    listeners.forEach(l => l());
}

export function getServerWaitLookup(): (conversationId?: string | null) => ServerWait | null {
    return lookup;
}

function subscribe(l: () => void): () => void {
    listeners.add(l);
    return () => { listeners.delete(l); };
}

/** For lists: "what does the server say this conversation waits on me for?" */
export function useServerWaitLookup(): (conversationId?: string | null) => ServerWait | null {
    return useSyncExternalStore(subscribe, getServerWaitLookup, getServerWaitLookup);
}

if (typeof window !== 'undefined') {
    window.addEventListener(ACTIVE_CHAT_TURNS_EVENT,
        (e) => noteActiveTurnsForWaits((e as CustomEvent).detail?.statuses));
}

/** Test seam. */
export function _resetServerWaitForTests(): void {
    noteActiveTurnsForWaits([]);
}
