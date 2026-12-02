/**
 * Which conversations have a tool call waiting for the user's approval.
 *
 * Fed by the `consent_opened` / `consent_answered` stream frames, which
 * chatApi forwards as document events (utils/consentStore.ts).  The server
 * sends `consent_answered` however the request ends (approve, reject,
 * cancel), so an entry does not outlive its request.  Read by the
 * conversation list, which shows "Waiting on you" instead of "Processing…".
 *
 * Only the tab streaming the turn receives the frames.
 */
import { useSyncExternalStore } from 'react';
import { CONSENT_ANSWERED_EVENT, CONSENT_OPENED_EVENT } from './consentStore';

const open = new Map<string, Set<string>>();
const listeners = new Set<() => void>();
// Replaced only when the set of waiting conversations changes.
let lookup: (conversationId?: string | null) => boolean = () => false;

function changed(): void {
    const ids = new Set(open.keys());
    lookup = (conversationId) => !!conversationId && ids.has(conversationId);
    listeners.forEach(l => l());
}

export function noteConsentOpened(detail: any): void {
    const cid = detail?.conversation_id ?? detail?.owner_id;
    const rid = detail?.request_id;
    if (typeof cid !== 'string' || !cid || typeof rid !== 'string' || !rid) return;
    const had = open.has(cid);
    const set = open.get(cid) ?? new Set<string>();
    set.add(rid);
    open.set(cid, set);
    if (!had) changed();
}

export function noteConsentAnswered(detail: any): void {
    const rid = detail?.request_id;
    if (typeof rid !== 'string' || !rid) return;
    let emptied = false;
    open.forEach((set, cid) => {
        if (set.delete(rid) && set.size === 0) {
            open.delete(cid);
            emptied = true;
        }
    });
    if (emptied) changed();
}

export function clearConsentWait(conversationId: string): void {
    if (conversationId && open.delete(conversationId)) changed();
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

/** Test seam. */
export function _resetConsentWaitForTests(): void {
    open.clear();
    changed();
}
