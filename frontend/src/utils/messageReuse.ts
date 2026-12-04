/**
 * Keep the message objects a tab already holds when it adopts another copy
 * of the same conversation.
 *
 * A conversation re-read from IndexedDB or refetched from the server arrives
 * as all-new objects and all-new strings, even when nothing in it changed.
 * Adopting it as it arrives leaves the tab with two copies of every message
 * for as long as anything still references the old list, and old lists stay
 * referenced for a long time: by closures of mounted components, by queued
 * animation-frame callbacks in a background tab, by event listeners.
 *
 * Measured 2026-12-03 (heap snapshots, two tabs viewing a conversation whose
 * turns the server started): an 81 KB message went from 2 live copies to 6
 * in four turns in one tab and to 4 in the other.
 *
 * reuseEqualMessages returns a list that is value-equal to the incoming one
 * in every case.  It only chooses WHICH of two equal objects (or equal
 * strings) the result refers to, so it cannot change what a merge decides.
 *
 * Pure: no React, no I/O.
 */

/** Strings shorter than this are not worth a copied message object. */
const MIN_SHARED_STRING = 64;

function isPlain(v: unknown): v is Record<string, unknown> {
    if (v === null || typeof v !== 'object') return false;
    const proto = Object.getPrototypeOf(v);
    return proto === Object.prototype || proto === null;
}

const own = (o: object, k: string) => Object.prototype.hasOwnProperty.call(o, k);

/**
 * Structural equality for JSON-shaped values.  Allocates nothing.
 *
 * Conservative where it could be wrong: a key holding `undefined` is not the
 * same as a missing key, and objects that are neither arrays nor plain
 * objects (a Date from a structured clone, a Map) are equal only when they
 * are the same object.
 */
export function sameValue(a: unknown, b: unknown): boolean {
    if (a === b) return true;
    if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object') {
        return a !== a && b !== b;   // NaN
    }
    if (Array.isArray(a)) {
        if (!Array.isArray(b) || a.length !== b.length) return false;
        for (let i = 0; i < a.length; i++) if (!sameValue(a[i], b[i])) return false;
        return true;
    }
    if (Array.isArray(b) || !isPlain(a) || !isPlain(b)) return false;
    let keys = 0;
    for (const k in a) {
        if (!own(a, k)) continue;
        keys++;
        if (!own(b, k) || !sameValue(a[k], b[k])) return false;
    }
    for (const k in b) if (own(b, k)) keys--;
    return keys === 0;
}

/** `incoming` with each field that equals the held one referring to the
 *  held value.  Returns `incoming` itself when no field qualifies. */
function shareFields(held: any, incoming: any): any {
    if (!isPlain(incoming) || !isPlain(held)) return incoming;
    let out = incoming;
    for (const k of Object.keys(incoming)) {
        const v = incoming[k];
        const hv = (held as any)[k];
        const equal = typeof v === 'string'
            ? v.length >= MIN_SHARED_STRING && v === hv
            : v !== null && typeof v === 'object' && v !== hv && sameValue(v, hv);
        if (!equal) continue;
        if (out === incoming) out = { ...incoming };
        out[k] = hv;
    }
    return out;
}

/**
 * The incoming message list, referring to the held message objects wherever
 * a held message is equal.
 *
 * Messages are paired by id.  Two messages without ids are paired by
 * position.  For a pair:
 *   - equal in every field: the held object is used;
 *   - otherwise: the incoming message, with each long string field and each
 *     object-valued field that equals the held one referring to the held
 *     value (a finished turn changes `turnStatus`, not its text).
 *
 * Returns `incoming` itself when nothing was substituted, and never returns
 * the held array, so a caller's identity checks on the list still mean what
 * they meant.  Neither argument is modified.  Anything that is not an array
 * is returned as given.
 */
export function reuseEqualMessages<T>(held: unknown, incoming: T): T {
    if (!Array.isArray(incoming) || !Array.isArray(held) || held.length === 0
        || (incoming as unknown) === held) {
        return incoming;
    }
    const byId = new Map<string, any>();
    for (const m of held) {
        if (m && typeof m === 'object' && typeof m.id === 'string' && m.id) byId.set(m.id, m);
    }
    let out: any[] | null = null;
    for (let i = 0; i < incoming.length; i++) {
        const m = incoming[i];
        if (!m || typeof m !== 'object') continue;
        const hasId = typeof m.id === 'string' && m.id !== '';
        const h = hasId ? byId.get(m.id) : held[i];
        if (!h || typeof h !== 'object' || h === m) continue;
        // Position pairs only two messages that both lack an id.
        if (!hasId && typeof h.id === 'string' && h.id !== '') continue;
        const kept = sameValue(h, m) ? h : shareFields(h, m);
        if (kept === m) continue;
        if (!out) out = incoming.slice();
        out[i] = kept;
    }
    return (out || incoming) as unknown as T;
}
