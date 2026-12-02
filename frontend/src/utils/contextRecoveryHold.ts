/**
 * A turn held open for the recovery card
 * (design/context-overflow-recovery.md, step 4).
 *
 * Fed by the `context_recovery` stream frame (app/utils/overflow_hold.py):
 * `opened` carries the hold id and the recovery record, `closed` ends it.
 * StreamedContent shows ContextRecoveryCard under the live response while
 * a hold is set; the card answers through answerRecoveryHold.
 */
import { useSyncExternalStore } from 'react';
import { RecoveryRecord, isRecoveryRecord } from './contextRecovery';

export interface RecoveryHold { holdId: string; record: RecoveryRecord; }

export interface RecoveryAnswer {
    action: 'resume' | 'handoff' | 'dismiss';
    muteTurns?: number[];
    removeFiles?: string[];
    removeAutoFiles?: boolean;
}

const holds = new Map<string, RecoveryHold>();
const listeners = new Set<() => void>();
// Replaced on every change, so a list reading it re-renders when a hold
// starts or ends.
let lookup: (conversationId?: string | null) => boolean = () => false;
const emit = () => {
    const ids = new Set(holds.keys());
    lookup = (conversationId) => !!conversationId && ids.has(conversationId);
    listeners.forEach(l => l());
};

export function applyRecoveryHoldEvent(conversationId: string, ev: any): void {
    if (!conversationId || !ev) return;
    if (ev.state === 'opened') {
        if (typeof ev.hold_id !== 'string' || !isRecoveryRecord(ev.recovery)) return;
        holds.set(conversationId, { holdId: ev.hold_id, record: ev.recovery });
        emit();
    } else if (holds.get(conversationId)?.holdId === ev.hold_id) {
        holds.delete(conversationId);
        emit();
    }
}

export function clearRecoveryHold(conversationId: string): void {
    if (conversationId && holds.delete(conversationId)) emit();
}

export function getRecoveryHold(conversationId: string): RecoveryHold | undefined {
    return holds.get(conversationId);
}

export function useRecoveryHold(conversationId?: string | null): RecoveryHold | undefined {
    const snap = () => (conversationId ? holds.get(conversationId) : undefined);
    return useSyncExternalStore(
        (l: () => void) => { listeners.add(l); return () => { listeners.delete(l); }; }, snap, snap);
}

/** The current lookup; its identity changes only when a hold starts or ends. */
export function getRecoveryHoldLookup(): (conversationId?: string | null) => boolean {
    return lookup;
}

/** For lists: "is this conversation's turn held for the recovery card?" */
export function useRecoveryHoldLookup(): (conversationId?: string | null) => boolean {
    return useSyncExternalStore(
        (l: () => void) => { listeners.add(l); return () => { listeners.delete(l); }; },
        getRecoveryHoldLookup, getRecoveryHoldLookup);
}

/** Ask the server for the open hold of a conversation.  A reload loses the
 *  `context_recovery` frame; this brings the card back (and clears a local
 *  hold the server no longer has).  A failed request changes nothing. */
export async function refreshRecoveryHold(conversationId: string): Promise<void> {
    if (!conversationId) return;
    try {
        const res = await fetch(`/api/context-recovery/open?conversation_id=${encodeURIComponent(conversationId)}`);
        if (!res.ok) return;
        const body = await res.json();
        const hold = body?.hold;
        if (hold && typeof hold.hold_id === 'string' && isRecoveryRecord(hold.recovery)) {
            if (holds.get(conversationId)?.holdId === hold.hold_id) return;
            holds.set(conversationId, { holdId: hold.hold_id, record: hold.recovery });
            emit();
        } else if (holds.delete(conversationId)) {
            emit();
        }
    } catch { /* offline or a server without the route: keep what we have */ }
}

/** Send the person's answer to the held turn.  Rejects when the server
 *  refuses it (409: the turn is no longer waiting). */
export async function answerRecoveryHold(holdId: string, answer: RecoveryAnswer): Promise<any> {
    const res = await fetch(`/api/context-recovery/${encodeURIComponent(holdId)}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(answer),
    });
    if (!res.ok) throw new Error(`The held turn refused the answer (${res.status})`);
    return res.json();
}
