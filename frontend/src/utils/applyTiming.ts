/**
 * Where a slow Apply spent its time.
 *
 * An Apply request that waits for minutes leaves nothing behind.  A request
 * queued inside the browser (it sends at most six at a time to one address,
 * across all its tabs) never reaches the server log, and one the server is
 * holding shows only as "pending".  Reported 2026-12-03: nine Apply clicks
 * did nothing for six minutes, then all landed within four seconds, and
 * nothing recorded said which side had held them.
 *
 * fetchApplyTimed() is fetch() for the Apply request.  When the response
 * takes SLOW_APPLY_MS or longer it reads the browser's own timing of that
 * request (Resource Timing: when it was asked for, when it was sent, when
 * the first byte came back) and the server's `Server-Timing` header
 * (app/routes/diff_routes.py), and reports the split through the flight
 * recorder: a `kind: "APPLY_SLOW"` record in
 * ~/.ziya/state/client_crashes.jsonl and one warning in the server log.
 *
 * A fast Apply costs two clock reads and a resource-timing observer that
 * lives for the length of the request.  No timer runs for it and nothing is
 * stored in the browser.
 */
import { reportClientEvent } from './flightRecorder';

/** An Apply whose response takes this long is reported. */
export const SLOW_APPLY_MS = 5000;
/** The browser files its timing entry when the response body ends; a slow
 *  Apply waits this long for it before reporting without one. */
export const ENTRY_WAIT_MS = 2000;
/** An entry that starts this close to a fetch call belongs to that call. */
const MATCH_WINDOW_MS = 250;

export interface ApplyTiming {
    /** fetch() called to response headers received. */
    totalMs: number;
    /** Asked for to actually sent: the wait for a free connection.  null
     *  when the browser recorded no timing for the request. */
    queuedMs: number | null;
    /** Sent to first byte of the response. */
    serverMs: number | null;
    /** From the server's Server-Timing header: the route handler in all,
     *  the diff pipeline, and the bookkeeping after the write. */
    handlerMs: number | null;
    applyMs: number | null;
    recordMs: number | null;
}

/** The fields of a PerformanceResourceTiming entry this module reads. */
export interface TimingEntry {
    name: string;
    startTime: number;
    requestStart: number;
    responseStart: number;
}

/** `Server-Timing: handler;dur=12, apply;dur=9` -> { handler: 12, apply: 9 }. */
export function parseServerTiming(header: string | null | undefined): Record<string, number> {
    const out: Record<string, number> = {};
    for (const part of (header || '').split(',')) {
        const [name, ...params] = part.trim().split(';');
        for (const param of params) {
            const m = /^\s*dur\s*=\s*"?([0-9]+(?:\.[0-9]+)?)"?\s*$/.exec(param);
            if (name && m) out[name.trim()] = Number(m[1]);
        }
    }
    return out;
}

const whole = (v: number | null | undefined): number | null =>
    (typeof v === 'number' && Number.isFinite(v) ? Math.max(0, Math.round(v)) : null);

export function splitTiming(
    totalMs: number, entry: TimingEntry | null, serverTiming: Record<string, number>,
): ApplyTiming {
    // requestStart is 0 when the browser withheld or never took the detail.
    const sent = entry && entry.requestStart > 0 ? entry.requestStart : null;
    const first = entry && sent !== null && entry.responseStart >= sent ? entry.responseStart : null;
    return {
        totalMs: Math.max(0, Math.round(totalMs)),
        queuedMs: entry && sent !== null ? whole(sent - entry.startTime) : null,
        serverMs: sent !== null && first !== null ? whole(first - sent) : null,
        handlerMs: whole(serverTiming.handler),
        applyMs: whole(serverTiming.apply),
        recordMs: whole(serverTiming.record),
    };
}

/** One sentence naming where most of the time went, then the numbers. */
export function describeApplyTiming(file: string, t: ApplyTiming, failed = false): string {
    const s = (ms: number) => `${(ms / 1000).toFixed(1)} s`;
    const head = `Apply to ${file} ${failed ? 'failed after' : 'took'} ${s(t.totalMs)}`;
    if (t.queuedMs === null) {
        return `${head}; the browser recorded no timing for the request, so the wait cannot be split`;
    }
    const phases: Array<[number, string]> = [[
        t.queuedMs,
        'waiting in the browser before it was sent (no free connection to the server: '
        + 'a browser sends six requests at a time to one address, across all its tabs)',
    ]];
    if (t.serverMs === null) {
        phases.push([Math.max(0, t.totalMs - t.queuedMs), 'after it was sent, with no response received']);
    } else if (t.handlerMs === null) {
        phases.push([t.serverMs, 'waiting for the server to answer']);
    } else {
        phases.push([Math.max(0, t.serverMs - t.handlerMs), 'sent but not yet picked up by the server']);
        if (t.applyMs !== null) phases.push([t.applyMs, 'in the server applying the diff']);
        if (t.recordMs !== null) phases.push([t.recordMs, 'in the server recording the write on the conversation']);
        phases.push([
            Math.max(0, t.handlerMs - (t.applyMs || 0) - (t.recordMs || 0)),
            'in the server before and after the diff was applied',
        ]);
    }
    const [most, where] = phases.reduce((a, b) => (b[0] > a[0] ? b : a));
    const numbers = [`queued ${t.queuedMs} ms`, `server ${t.serverMs ?? '?'} ms`];
    if (t.handlerMs !== null) {
        numbers.push(`handler ${t.handlerMs} ms (apply ${t.applyMs ?? '?'}, record ${t.recordMs ?? '?'})`);
    }
    return `${head}: ${s(most)} ${where} [${numbers.join(', ')}]`;
}

// ── the browser's timing entries ──────────────────────────────────────────
// One observer while any Apply is in flight.  An observer, not
// performance.getEntriesByType: the browser's buffer of resource entries
// holds 250 and then stops taking new ones, which a long-lived page with
// polls has long since reached.

let observer: PerformanceObserver | null = null;
const watched = new Map<string, number>();
let seen: TimingEntry[] = [];
const wake = new Set<() => void>();

function store(entries: ArrayLike<unknown>): boolean {
    let added = false;
    for (const e of Array.from(entries) as TimingEntry[]) {
        if (e && watched.has(e.name)) { seen.push(e); added = true; }
    }
    return added;
}

function begin(href: string): void {
    watched.set(href, (watched.get(href) || 0) + 1);
    if (observer || typeof PerformanceObserver !== 'function') return;
    try {
        const created = new PerformanceObserver(list => {
            if (store(list.getEntries())) wake.forEach(w => w());
        });
        created.observe({ entryTypes: ['resource'] });
        observer = created;
    } catch { observer = null; }
}

function end(href: string): void {
    const left = (watched.get(href) || 1) - 1;
    if (left > 0) watched.set(href, left); else watched.delete(href);
    if (watched.size > 0) return;
    try { observer?.disconnect(); } catch { /* already gone */ }
    observer = null;
    seen = [];
}

/** The entry of the request to `href` that started nearest `t0`, removed
 *  from the pool so a second Apply in flight cannot take it too. */
function claim(href: string, t0: number): TimingEntry | null {
    try { if (observer) store(observer.takeRecords()); } catch { /* unsupported */ }
    let best = -1;
    seen.forEach((e, i) => {
        const off = Math.abs(e.startTime - t0);
        if (e.name !== href || off > MATCH_WINDOW_MS) return;
        if (best < 0 || off < Math.abs(seen[best].startTime - t0)) best = i;
    });
    return best < 0 ? null : seen.splice(best, 1)[0];
}

function entryFor(href: string, t0: number): Promise<TimingEntry | null> {
    const found = claim(href, t0);
    if (found || !observer) return Promise.resolve(found);
    return new Promise(resolve => {
        const finish = (e: TimingEntry | null) => { wake.delete(check); clearTimeout(timer); resolve(e); };
        const check = () => { const e = claim(href, t0); if (e) finish(e); };
        const timer = setTimeout(() => finish(claim(href, t0)), ENTRY_WAIT_MS);
        wake.add(check);
    });
}

const clock = (): number =>
    (typeof performance !== 'undefined' && typeof performance.now === 'function' ? performance.now() : Date.now());

async function report(
    href: string, t0: number, startedAt: number, totalMs: number, file: string, response: Response | null,
): Promise<void> {
    try {
        const entry = await entryFor(href, t0);
        const timing = splitTiming(totalMs, entry, parseServerTiming(response?.headers?.get?.('Server-Timing')));
        const verdict = describeApplyTiming(file, timing, !response);
        console.warn(`⏱️ ${verdict}`);
        reportClientEvent({
            kind: 'APPLY_SLOW', verdict, file, ...timing,
            started: startedAt, lastBeat: startedAt + Math.round(totalMs), detectedAt: Date.now(),
            sameTab: true, discarded: false, navType: '',
            heapMB: 0, limitMB: 0, heapPct: 0, growthMBPerMin: 0, fine: [], slow: [],
        });
    } catch { /* a report must never change the outcome of an Apply */ }
}

/**
 * fetch() for an Apply request to `file`.  Resolves and rejects exactly as
 * fetch does; a response slower than SLOW_APPLY_MS is reported afterwards.
 */
export async function fetchApplyTimed(url: string, init: RequestInit, file: string): Promise<Response> {
    let href = url;
    try { href = new URL(url, window.location.href).href; } catch { /* keep as given */ }
    begin(href);
    const t0 = clock();
    const startedAt = Date.now();
    let response: Response | null = null;
    try {
        response = await fetch(url, init);
        return response;
    } finally {
        const totalMs = clock() - t0;
        if (totalMs >= SLOW_APPLY_MS) {
            void report(href, t0, startedAt, totalMs, file, response).then(() => end(href));
        } else {
            end(href);
        }
    }
}

/** Test hook: observers and pending entries of this module, for assertions. */
export function _applyTimingStateForTests(): { observing: boolean; watched: number; seen: number } {
    return { observing: observer !== null, watched: watched.size, seen: seen.length };
}
