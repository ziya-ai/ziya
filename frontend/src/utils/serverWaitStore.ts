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

// Conversations with a running server-started turn, from the same poll.  A
// tab attaches only to the one on screen, so the rows of the others get
// their spinner from this set.  Replaced only when its members change.
let running: Set<string> = new Set<string>();
const runningListeners = new Set<() => void>();

export function noteActiveTurnsForRunning(statuses: unknown): void {
    if (!Array.isArray(statuses)) return;
    const next = new Set<string>();
    for (const s of statuses) {
        const cid = (s as any)?.conversation_id;
        if (typeof cid !== 'string' || !cid) continue;
        if ((s as any).active && (s as any).server_authored) next.add(cid);
    }
    let same = next.size === running.size;
    if (same) next.forEach(cid => { if (!running.has(cid)) same = false; });
    if (same) return;
    running = next;
    runningListeners.forEach(l => l());
}

export function getServerRunningIds(): Set<string> {
    return running;
}

function subscribeRunning(l: () => void): () => void {
    runningListeners.add(l);
    return () => { runningListeners.delete(l); };
}

/** For lists: conversations the server is running a turn it started in. */
export function useServerRunningIds(): Set<string> {
    return useSyncExternalStore(subscribeRunning, getServerRunningIds, getServerRunningIds);
}

/** `own` plus the ids of `extra`; `own` itself when there is nothing to add. */
export function unionIds(own: Set<string>, extra: ReadonlySet<string>): Set<string> {
    const missing: string[] = [];
    extra.forEach(id => { if (!own.has(id)) missing.push(id); });
    if (missing.length === 0) return own;
    const out = new Set(own);
    missing.forEach(id => out.add(id));
    return out;
}

if (typeof window !== 'undefined') {
    window.addEventListener(ACTIVE_CHAT_TURNS_EVENT, (e) => {
        const statuses = (e as CustomEvent).detail?.statuses;
        noteActiveTurnsForWaits(statuses);
        noteActiveTurnsForRunning(statuses);
    });
}

/** Test seam. */
export function _resetServerWaitForTests(): void {
    noteActiveTurnsForWaits([]);
    noteActiveTurnsForRunning([]);
}
