/**
 * Which conversations have a tool call waiting for the user's approval.
 *
 * Two sources, and a conversation in either is waiting:
 *   - the `consent_opened` / `consent_answered` stream frames, which chatApi
 *     forwards as document events (utils/consentStore.ts).  Immediate, but
 *     only the tab streaming the turn receives them.  The server sends
 *     `consent_answered` however the request ends (approve, reject, cancel),
 *     so an entry does not outlive its request.
 *   - the running-turn poll (ACTIVE_CHAT_TURNS_EVENT), whose statuses carry
 *     the relay's hold reasons.  Every visible tab gets it, so a tab that
 *     mirrors another tab's stream, or attached after the frame was sent,
 *     learns of the wait within one poll.
 *
 * Read by the conversation list, which shows "Waiting on you" instead of
 * "Processing…".
 */
import { useSyncExternalStore } from 'react';
import { ACTIVE_CHAT_TURNS_EVENT } from './chatTurnReattach';
import { CONSENT_ANSWERED_EVENT, CONSENT_OPENED_EVENT } from './consentStore';

/** Prefix of the relay hold reason the consent gate sets
 *  (app/utils/consent_gate.py `_HOLD_PREFIX`). */
export const CONSENT_HOLD_PREFIX = 'consent:';

const open = new Map<string, Set<string>>();
// Conversations the last running-turn poll reported as held on a consent.
let polled = new Set<string>();
let waiting = new Set<string>();
const listeners = new Set<() => void>();
// Replaced only when the set of waiting conversations changes.
let lookup: (conversationId?: string | null) => boolean = () => false;

function refresh(): void {
    const next = new Set<string>(polled);
    open.forEach((_requests, cid) => next.add(cid));
    let same = next.size === waiting.size;
    if (same) next.forEach(cid => { if (!waiting.has(cid)) same = false; });
    if (same) return;
    waiting = next;
    lookup = (conversationId) => !!conversationId && next.has(conversationId);
    listeners.forEach(l => l());
}

export function noteConsentOpened(detail: any): void {
    const cid = detail?.conversation_id ?? detail?.owner_id;
    const rid = detail?.request_id;
    if (typeof cid !== 'string' || !cid || typeof rid !== 'string' || !rid) return;
    const set = open.get(cid) ?? new Set<string>();
    set.add(rid);
    open.set(cid, set);
    refresh();
}

export function noteConsentAnswered(detail: any): void {
    const rid = detail?.request_id;
    if (typeof rid !== 'string' || !rid) return;
    open.forEach((set, cid) => {
        if (set.delete(rid) && set.size === 0) open.delete(cid);
    });
    refresh();
}

/** Statuses of GET /api/chat/turns/active: the conversations whose turn is
 *  held on a consent replace the previous poll's. */
export function noteActiveTurns(statuses: unknown): void {
    if (!Array.isArray(statuses)) return;
    const next = new Set<string>();
    for (const s of statuses) {
        const cid = s?.conversation_id;
        const reasons = s?.hold_reasons;
        if (typeof cid !== 'string' || !cid || !Array.isArray(reasons)) continue;
        if (reasons.some(r => typeof r === 'string' && r.startsWith(CONSENT_HOLD_PREFIX))) {
            next.add(cid);
        }
    }
    polled = next;
    refresh();
}

export function clearConsentWait(conversationId: string): void {
    if (!conversationId) return;
    open.delete(conversationId);
    polled.delete(conversationId);
    refresh();
}

/** The current lookup; its identity changes only when membership does. */
export function getConsentWaitLookup(): (conversationId?: string | null) => boolean {
    return lookup;
}

function subscribe(l: () => void): () => void {
    listeners.add(l);
    return () => { listeners.delete(l); };
}

/** For lists: "is a tool call of this conversation waiting for approval?" */
export function useConsentWaitLookup(): (conversationId?: string | null) => boolean {
    return useSyncExternalStore(subscribe, getConsentWaitLookup, getConsentWaitLookup);
}

if (typeof document !== 'undefined') {
    document.addEventListener(CONSENT_OPENED_EVENT, (e) => noteConsentOpened((e as CustomEvent).detail));
    document.addEventListener(CONSENT_ANSWERED_EVENT, (e) => noteConsentAnswered((e as CustomEvent).detail));
}
if (typeof window !== 'undefined') {
    window.addEventListener(ACTIVE_CHAT_TURNS_EVENT,
        (e) => noteActiveTurns((e as CustomEvent).detail?.statuses));
}

/** Test seam. */
export function _resetConsentWaitForTests(): void {
    open.clear();
    polled = new Set<string>();
    refresh();
}
