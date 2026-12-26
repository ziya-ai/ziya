/**
 * Shared request deadline for the conversation / folder sync APIs.
 *
 * A browser `fetch` has no default timeout.  A request can stay pending
 * indefinitely — laptop sleep/wake, a proxy that half-closes, a network
 * change mid-flight — and nothing will fail it for you.  ChatContext's
 * periodic sync arms `periodicSyncInFlightRef` before its `try` and clears
 * it only in the `finally`, so a request that never settles means the
 * `finally` never runs and every later 30s tick returns at the in-flight
 * guard: cross-instance updates stop arriving for the life of the page,
 * with no error logged anywhere.
 *
 * Every request in those two modules goes through here, deliberately.  The
 * failure mode is "one call site was missed", so the guarantee has to be
 * module-wide to be worth anything.
 */

/**
 * Kept under the 30s poll interval on purpose: a listChats still in flight
 * when the next tick fires can only lose to that tick, so waiting longer
 * buys nothing and extends the window in which the in-flight flag is held.
 */
export const LIST_TIMEOUT_MS = 25_000;
/** Single-record read; small payload, no reason to wait long. */
export const SINGLE_TIMEOUT_MS = 20_000;
/** Bulk body transfer legitimately moves megabytes, so it gets more room. */
export const BULK_TIMEOUT_MS = 60_000;
/** Writes and deletes: bounded, but tolerant of a busy server. */
export const MUTATE_TIMEOUT_MS = 30_000;

/** Raised when OUR deadline aborted the request (not a caller abort). */
export class SyncTimeoutError extends Error {
    readonly isTimeout = true;
    constructor(public readonly label: string, public readonly timeoutMs: number) {
        super(`${label} timed out after ${timeoutMs}ms`);
        this.name = 'SyncTimeoutError';
        // Subclassed Error loses its prototype under some transpile targets,
        // which silently breaks `instanceof` at the call sites that switch on it.
        Object.setPrototypeOf(this, SyncTimeoutError.prototype);
    }
}

/**
 * Raised for a non-2xx response.  Distinct from a transport failure because
 * the call sites treat them differently: "the server answered no" is often a
 * benign empty result, while "we could not ask" must never be mistaken for one.
 */
export class SyncHttpError extends Error {
    constructor(
        public readonly label: string,
        public readonly status: number,
        public readonly statusText: string = '',
    ) {
        super(`${label} failed: HTTP ${status}${statusText ? ` ${statusText}` : ''}`);
        this.name = 'SyncHttpError';
        Object.setPrototypeOf(this, SyncHttpError.prototype);
    }
}

/**
 * fetch + JSON parse under a single abort deadline.
 *
 * The timer spans the BODY read as well as the headers.  A stalled response
 * stream hangs `res.json()` exactly as a stalled request hangs `fetch`, so
 * clearing the deadline once headers arrive would leave that second — and
 * equally wedging — case unguarded.
 *
 * Throws SyncTimeoutError on deadline, SyncHttpError on non-2xx, and passes
 * any other transport error through untouched.
 */
export async function timedFetchJson<T>(
    url: string,
    init: RequestInit,
    timeoutMs: number,
    label: string,
    readResponse?: (response: Response) => Promise<T>,
): Promise<T> {
    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
    // A caller's own signal (init.signal) aborts the request as well; the
    // deadline's controller is the one fetch sees.
    const outer = init.signal;
    const onOuterAbort = () => controller.abort();
    if (outer) {
        if (outer.aborted) controller.abort();
        else outer.addEventListener('abort', onOuterAbort, { once: true });
    }
    try {
        const res = await fetch(url, { ...init, signal: controller.signal });
        // Custom API error decoding stays inside the same body deadline.
        if (readResponse) return await readResponse(res);
        if (!res.ok) throw new SyncHttpError(label, res.status, res.statusText);
        return (await res.json()) as T;
    } catch (e) {
        // Our abort surfaces as a DOMException indistinguishable from a
        // caller-initiated one, so the flag — not the error — decides.
        if (timedOut) {
            void diagnoseTimeout(label, undefined, url);
            throw new SyncTimeoutError(label, timeoutMs);
        }
        throw e;
    } finally {
        clearTimeout(timer);
        outer?.removeEventListener('abort', onOuterAbort);
    }
}

/**
 * Status-only variant for requests with no body worth parsing (DELETE).
 *
 * Deliberately does NOT throw on a non-2xx: these callers inspect the status
 * themselves (a 404 on delete means "already gone", which is success).
 */
export async function timedFetchOk(
    url: string,
    init: RequestInit,
    timeoutMs: number,
    label: string,
): Promise<{ ok: boolean; status: number }> {
    const controller = new AbortController();
    let timedOut = false;
    const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs);
    try {
        const res = await fetch(url, { ...init, signal: controller.signal });
        return { ok: res.ok, status: res.status };
    } catch (e) {
        if (timedOut) {
            void diagnoseTimeout(label, undefined, url);
            throw new SyncTimeoutError(label, timeoutMs);
        }
        throw e;
    } finally {
        clearTimeout(timer);
    }
}

// ── Where a timeout's time went ──────────────────────────────────────────
// "listChats timed out" is printed for three different conditions (reports
// of 2026-11-21, 12-06 and 12-07), and the message alone cannot tell them
// apart: the request never left the browser (its six connections per origin
// are held by streams), the server's thread pool for plain `def` routes is
// full, or that one handler is slow.  Two probes separate them.

/** Async route, answered on the event loop from memory. */
export const LOOP_PROBE_URL = '/api/chat/turns/active';
/** Plain `def` route: needs a thread from the server's sync-route pool. */
export const POOL_PROBE_URL = '/api/update/status';
export const DIAGNOSIS_INTERVAL_MS = 60_000;

let lastDiagnosisAt = -Infinity;

export function _resetDiagnosisForTests(): void {
    lastDiagnosisAt = -Infinity;
}

/**
 * No diagnosis until _resetDiagnosisForTests.  For tests of a caller's
 * deadline that count the requests it sends or keep the last signal they
 * were handed: the two probes go through the same global fetch.
 */
export function _muteDiagnosisForTests(): void {
    lastDiagnosisAt = Infinity;
}

async function probe(url: string, probeMs: number): Promise<number | null> {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), probeMs);
    const started = performance.now();
    try {
        const res = await fetch(url, { signal: controller.signal, cache: 'no-store' });
        await res.text();
        return Math.round(performance.now() - started);
    } catch {
        return null;
    } finally {
        clearTimeout(timer);
    }
}

/**
 * After a sync timeout: one line saying which resource did not answer.
 * At most once per DIAGNOSIS_INTERVAL_MS; resolves to the line, or null
 * when skipped.  Never throws.  `url` is the request that timed out.
 *
 * The probes run after the deadline, so a server that was paused for the
 * whole wait (a long garbage collection holds the GIL for the process)
 * and has since recovered answers them at once.  That is not proof of a
 * slow handler, and when the timed-out request IS a probe URL it is proof
 * of the opposite (2026-12-22: "Running turns handler itself is slow").
 */
export async function diagnoseTimeout(label: string, probeMs = 5000, url?: string): Promise<string | null> {
    const now = Date.now();
    if (now - lastDiagnosisAt < DIAGNOSIS_INTERVAL_MS) return null;
    lastDiagnosisAt = now;
    try {
        const [loopMs, poolMs] = await Promise.all([
            probe(LOOP_PROBE_URL, probeMs), probe(POOL_PROBE_URL, probeMs)]);
        let verdict: string;
        if (loopMs === null) {
            verdict = `requests are not reaching the server's event loop within ${probeMs}ms: `
                + 'this browser\'s connections to the server are all in use '
                + '(streams in this or other tabs), or the event loop is blocked';
        } else if (poolMs === null) {
            verdict = `the event loop answers (${loopMs}ms) but a plain route does not within `
                + `${probeMs}ms: the server's sync-route thread pool is full`;
        } else if (url !== undefined && [LOOP_PROBE_URL, POOL_PROBE_URL].includes(url.split('?')[0])) {
            const sameMs = url.split('?')[0] === LOOP_PROBE_URL ? loopMs : poolMs;
            verdict = `the same request now answers in ${sameMs}ms (event loop ${loopMs}ms, plain `
                + `route ${poolMs}ms): the server was paused while it waited and has recovered, `
                + `so the ${label} handler is not what was slow. A long garbage collection `
                + 'pauses the whole process; see ~/.ziya/logs/stalls.log';
        } else {
            verdict = `the server answers now (event loop ${loopMs}ms, plain route ${poolMs}ms): `
                + `the ${label} handler itself is slow, or the server was paused while the `
                + 'request waited and has recovered (a long garbage collection; see '
                + '~/.ziya/logs/stalls.log)';
        }
        const line = `⏱️ SYNC_TIMEOUT_DIAGNOSIS[${label}]: ${verdict}`;
        console.warn(line);
        return line;
    } catch {
        return null;
    }
}
