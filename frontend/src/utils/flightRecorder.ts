/**
 * Flight recorder: evidence for page deaths that run no JavaScript.
 *
 * A renderer that exhausts the V8 heap, is discarded, or is killed never
 * reaches the error boundary or the window error handlers, so
 * ZIYA_CRASH_LOG (getCrashLog()) stays empty for exactly the failures that
 * take the whole page down.  This module keeps a small rolling trail in
 * localStorage while the page is alive and marks the session ended on
 * pagehide.  On the next load, a session that is not marked ended and whose
 * tab lock is no longer held died without warning: its trail is written to
 * ZIYA_CRASH_LOG and posted to the server
 * (~/.ziya/state/client_crashes.jsonl).
 *
 * Two keys per tab, to keep disk writes small: a compact 5 s ring (heap,
 * event-loop lag, long tasks) and a 60 s ring carrying DOM size and the
 * registered app gauges, which say WHAT was growing.  Both are fixed-size
 * rings that overwrite themselves, and a tab's keys are removed by the next
 * page load.  The 5 s ring is written on every third sample, or on every
 * sample once the heap is high.
 *
 * Gated by the server's ZIYA_FLIGHT_RECORDER (default on), read from
 * /api/config as `flightRecorder`.  Off: nothing is sampled, written,
 * scanned or reported.
 */

import { startFreezeWatch } from './freezeWatch';

export interface FineSample { t: number; h: number; l: number; n: number; v: 0 | 1 }
export type GaugeValues = Record<string, number | string>;
export interface SlowSample { t: number; h: number; dom: number; g: Record<string, GaugeValues> }
export interface FlightRecord {
    v: 1; tabId: string; started: number; beat: number; ended: boolean;
    path: string; limit: number; fine: FineSample[];
    /** Browser and main bundle of THIS session.  Kept with the trail because
     *  the page that reports a death may be running a different build. */
    ua?: string; build?: string;
}
export interface DeathReport {
    tabId: string; started: number; lastBeat: number; detectedAt: number;
    sameTab: boolean; discarded: boolean; navType: string; path: string;
    kind: 'TAB_DISCARDED' | 'RENDERER_DEATH';
    verdict: string; heapMB: number; limitMB: number; heapPct: number;
    growthMBPerMin: number; fine: FineSample[]; slow: SlowSample[];
    /** Of the session that stopped, not of the page reporting it. */
    userAgent: string; build: string;
}

export const FINE_MS = 5000;
export const SLOW_MS = 60000;
/** The 5 s ring is written to localStorage on every Nth sample. */
export const PERSIST_EVERY = 3;
/** At or above this heap share every sample is written: a death is near. */
const PERSIST_ALWAYS_PCT = 60;
/** Tabs whose last written beats are this close stopped together. */
const TOGETHER_MS = (PERSIST_EVERY + 1) * FINE_MS;
const FINE_CAP = 36;
const SLOW_CAP = 90;
export const REC_PREFIX = 'ZIYA_FLIGHT:';
export const SLOW_PREFIX = 'ZIYA_FLIGHT_SLOW:';
const TAB_KEY = 'ZIYA_FLIGHT_TAB';
const LOCK_PREFIX = 'ziya-flight:';
const CRASH_LOG_KEY = 'ZIYA_CRASH_LOG';
/** Without the Web Locks API a silent record counts as dead after this. */
const STALE_WITHOUT_LOCKS_MS = 10 * 60 * 1000;
/** Another tab whose last written beat is newer than this is running,
 *  whatever the lock query says.  Live tabs were reported dead on every
 *  load of any other tab (one session 8 times in two days): their lock was
 *  not in the other tab's query.  A hidden tab ticks once a minute, so its
 *  beat can be a minute or two old. */
export const BEAT_ALIVE_MS = 5 * 60 * 1000;
/** Heap share at or above which a death is attributed to heap exhaustion. */
const HEAP_EXHAUSTION_PCT = 70;

const gauges = new Map<string, () => GaugeValues>();

/** Register a cheap gauge sampled once a minute.  Returns the unregister. */
export function registerFlightGauge(name: string, read: () => GaugeValues): () => void {
    gauges.set(name, read);
    return () => { if (gauges.get(name) === read) gauges.delete(name); };
}

/** Current value of every registered gauge.  A gauge that throws is left out. */
export function readFlightGauges(): Record<string, GaugeValues> {
    const g: Record<string, GaugeValues> = {};
    gauges.forEach((read, name) => { try { g[name] = read(); } catch { /* a gauge must not stop the recorder */ } });
    if (counters.size > 0) {
        const events: GaugeValues = {};
        counters.forEach((n, name) => { events[name] = n; });
        g.events = events;
    }
    return g;
}

const counters = new Map<string, number>();

/** Count one occurrence of a named event (a stream starting, a full cache
 *  rebuild).  The totals since page load are sampled once a minute with the
 *  gauges, under `events`, so a report shows how often each happened while
 *  the heap grew.  Costs one Map write; safe to call from hot paths. */
export function bumpFlightCounter(name: string): void {
    counters.set(name, (counters.get(name) || 0) + 1);
}

/** Count the ids that entered (`<name>Start`) or left (`<name>End`) a set. */
export function bumpSetTransitions(name: string, prev: ReadonlySet<string>, next: ReadonlySet<string>): void {
    next.forEach(id => { if (!prev.has(id)) bumpFlightCounter(`${name}Start`); });
    prev.forEach(id => { if (!next.has(id)) bumpFlightCounter(`${name}End`); });
}

const parse = <T,>(raw: string | null): T | null => {
    if (!raw) return null;
    try { return JSON.parse(raw) as T; } catch { return null; }
};
const hhmmss = (t: number) => new Date(t).toISOString().slice(11, 19);

export function classifyDeath(
    rec: FlightRecord, slow: SlowSample[],
    ctx: { sameTab: boolean; discarded: boolean; navType: string; now: number },
): DeathReport {
    const fine = rec.fine || [];
    const last = fine[fine.length - 1];
    const heapMB = last ? last.h : 0;
    const limitMB = rec.limit || 0;
    const heapPct = limitMB > 0 ? Math.round((heapMB / limitMB) * 100) : 0;
    const series = slow.length >= 2 ? slow : fine;
    const first = series[0];
    const end = series[series.length - 1];
    const minutes = first && end ? (end.t - first.t) / 60000 : 0;
    const growthMBPerMin = minutes > 0 ? Math.round(((end.h - first.h) / minutes) * 10) / 10 : 0;
    const stalled = fine.slice(-3).filter(s => s.v === 1 && s.l > FINE_MS).map(s => s.l);

    let kind: DeathReport['kind'] = 'RENDERER_DEATH';
    let verdict: string;
    if (ctx.discarded) {
        kind = 'TAB_DISCARDED';
        verdict = 'the browser discarded this tab to reclaim memory (not a crash)';
    } else if (limitMB > 0 && heapPct >= HEAP_EXHAUSTION_PCT) {
        verdict = `JS heap was ${heapMB} of ${limitMB} MB (${heapPct}%) at the last sample: consistent with V8 heap exhaustion`;
    } else if (stalled.length) {
        verdict = `main thread was stalled (${Math.round(Math.max(...stalled) / 1000)} s late) before the page stopped; JS heap ${heapMB} MB (${heapPct}%)`;
    } else {
        verdict = `page stopped without pagehide; JS heap ${heapMB} MB (${heapPct}%), cause not visible from JavaScript`;
    }
    return {
        tabId: rec.tabId, started: rec.started, lastBeat: rec.beat, detectedAt: ctx.now,
        sameTab: ctx.sameTab, discarded: ctx.discarded, navType: ctx.navType, path: rec.path,
        kind, verdict, heapMB, limitMB, heapPct, growthMBPerMin, fine, slow,
        userAgent: rec.ua || '', build: rec.build || '',
    };
}

export function formatDeathReport(r: DeathReport): string {
    const lines = [
        `session ${hhmmss(r.started)} -> ${hhmmss(r.lastBeat)} UTC (${Math.round((r.lastBeat - r.started) / 60000)} min), tab ${r.tabId}, ${r.path}`,
        `heap ${r.heapMB}/${r.limitMB} MB (${r.heapPct}%), growth ${r.growthMBPerMin} MB/min, nav=${r.navType || '?'}, sameTab=${r.sameTab}`,
        `build ${r.build || '?'}, ${r.userAgent || 'user agent not recorded'}`,
    ];
    const a = r.slow[0];
    const b = r.slow[r.slow.length - 1];
    if (a && b) {
        lines.push(`gauges ${hhmmss(a.t)} -> ${hhmmss(b.t)}:`, `  dom nodes: ${a.dom} -> ${b.dom}`);
        for (const name of Object.keys(b.g || {})) {
            for (const k of Object.keys(b.g[name])) {
                lines.push(`  ${name}.${k}: ${a.g?.[name]?.[k] ?? '-'} -> ${b.g[name][k]}`);
            }
        }
    }
    lines.push('last samples (UTC  heapMB  lag_ms  longtasks  visible):');
    for (const s of r.fine.slice(-12)) {
        lines.push(`  ${hhmmss(s.t)}  ${s.h}  ${s.l}  ${s.n}  ${s.v}`);
    }
    return lines.join('\n');
}

/**
 * Find sessions that stopped without a clean pagehide.  Reads only; the
 * caller removes `remove`.  `heldLocks` is null when the Web Locks API is
 * unavailable, in which case another tab's record is judged by staleness.
 */
export function scanForDeaths(
    storage: Storage,
    o: { selfTabId: string; selfOwned: boolean; heldLocks: Set<string> | null;
         now: number; discarded: boolean; navType: string },
): { reports: DeathReport[]; remove: string[] } {
    const reports: DeathReport[] = [];
    const remove: string[] = [];
    const keys: string[] = [];
    for (let i = 0; i < storage.length; i++) {
        const k = storage.key(i);
        if (k && k.startsWith(REC_PREFIX)) keys.push(k);
    }
    for (const key of keys) {
        const rec = parse<FlightRecord>(storage.getItem(key));
        const slowKey = SLOW_PREFIX + key.slice(REC_PREFIX.length);
        if (!rec || !rec.tabId) { remove.push(key, slowKey); continue; }
        const self = rec.tabId === o.selfTabId;
        if (self && !o.selfOwned) continue;
        if (!self) {
            const alive = o.now - rec.beat < BEAT_ALIVE_MS || (o.heldLocks
                ? o.heldLocks.has(LOCK_PREFIX + rec.tabId)
                : o.now - rec.beat < STALE_WITHOUT_LOCKS_MS);
            if (alive) continue;
        }
        if (!rec.ended) {
            reports.push(classifyDeath(rec, parse<SlowSample[]>(storage.getItem(slowKey)) || [], {
                sameTab: self, discarded: self && o.discarded, navType: self ? o.navType : '', now: o.now,
            }));
        }
        remove.push(key, slowKey);
    }
    // Several tabs stopping together is the browser going away, not one page.
    for (const r of reports) {
        const together = reports.filter(x => Math.abs(x.lastBeat - r.lastBeat) < TOGETHER_MS).length;
        if (together > 1 && r.kind === 'RENDERER_DEATH') {
            r.verdict += `; ${together} tabs stopped within ${TOGETHER_MS / 1000} s of each other (browser quit or browser crash, not a single page)`;
        }
    }
    return { reports, remove };
}

function publishDeath(storage: Storage, r: DeathReport): void {
    const entry = {
        timestamp: new Date(r.lastBeat).toISOString(),
        message: `[${r.kind}] ${r.verdict}`,
        stack: formatDeathReport(r),
        componentStack: '',
    };
    try {
        const log = parse<unknown[]>(storage.getItem(CRASH_LOG_KEY)) || [];
        log.push(entry);
        while (log.length > 20) log.shift();
        storage.setItem(CRASH_LOG_KEY, JSON.stringify(log));
    } catch { /* quota: the server copy below still lands */ }
    console.warn(`🧨 Previous page session ended abnormally — ${entry.message}\n${entry.stack}`);
}

/** Post the reports to the server, one at a time and without `keepalive`.
 *  A browser allows 64 KiB of keepalive request bodies in flight at once
 *  and a report is about 39 KB, so of several sent together only the first
 *  was accepted.  The page has just loaded: nothing here has to outlive it. */
async function postDeaths(reports: DeathReport[]): Promise<void> {
    if (typeof fetch !== 'function') return;
    for (const r of reports) {
        try {
            await fetch('/api/debug/client-death', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(r),
            });
        } catch { /* server down: the local copy stands */ }
    }
}

const heapNow = (): { used: number; limit: number } => {
    const m = (performance as any)?.memory;
    return m
        ? { used: Math.round(m.usedJSHeapSize / 1048576), limit: Math.round(m.jsHeapSizeLimit / 1048576) }
        : { used: 0, limit: 0 };
};

/** JS heap in use as a percentage of its limit, or null where the browser
 *  does not report it (performance.memory is Chromium-only). */
export function heapSharePct(): number | null {
    const m = (performance as any)?.memory;
    if (!m || !(m.jsHeapSizeLimit > 0)) return null;
    return Math.round((m.usedJSHeapSize / m.jsHeapSizeLimit) * 100);
}

/** Hold a lock for the life of the page.  null = no Web Locks API. */
function holdTabLock(tabId: string): Promise<boolean | null> {
    const locks = (navigator as any)?.locks;
    if (!locks?.request) return Promise.resolve(null);
    return new Promise(resolve => {
        locks.request(LOCK_PREFIX + tabId, { ifAvailable: true }, (lock: unknown) => {
            resolve(!!lock);
            return lock ? new Promise(() => { /* never: released when the page dies */ }) : undefined;
        }).catch(() => resolve(null));
    });
}

async function heldLockNames(): Promise<Set<string> | null> {
    try {
        const locks = (navigator as any)?.locks;
        if (!locks?.query) return null;
        const q = await locks.query();
        return new Set<string>((q.held || []).map((l: { name: string }) => l.name));
    } catch { return null; }
}

/** The server's ZIYA_FLIGHT_RECORDER setting.  On when it cannot be read,
 *  which is the setting's default. */
async function enabledByServer(): Promise<boolean> {
    try {
        if (typeof fetch !== 'function') return true;
        const r = await fetch('/api/config');
        const cfg = r && r.ok ? await r.json() : null;
        return cfg?.flightRecorder !== false;
    } catch { return true; }
}

/** File name of the main bundle this page loaded, e.g. main.5680bc76.js. */
export function currentBuild(): string {
    try {
        for (const s of Array.from(document.scripts)) {
            const m = /\/(main\.[0-9a-f]+\.js)(?:[?#]|$)/.exec(s.src || '');
            if (m) return m[1];
        }
    } catch { /* no document */ }
    return '';
}

const newTabId = () => `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
let started = false;
let clientReporter: ((body: Record<string, unknown>) => void) | null = null;

/** Add one record for this tab to the server's client report file
 *  (~/.ziya/state/client_crashes.jsonl).  Does nothing until the recorder
 *  is running, so nothing is sent on the headless export routes or when the
 *  server has ZIYA_FLIGHT_RECORDER off. */
export function reportClientEvent(body: Record<string, unknown>): void {
    clientReporter?.(body);
}

/** Start recording.  Idempotent; a no-op on the headless export routes and
 *  when the server has ZIYA_FLIGHT_RECORDER off. */
export function startFlightRecorder(): void {
    if (started || typeof window === 'undefined') return;
    started = true;
    if (/^\/(render|print)/.test(window.location.pathname)) return;
    let ls: Storage;
    let ss: Storage;
    try { ls = window.localStorage; ss = window.sessionStorage; ls.getItem(TAB_KEY); } catch { return; }
    void boot(ls, ss);
}

async function boot(ls: Storage, ss: Storage): Promise<void> {
    if (!(await enabledByServer())) return;
    let tabId = ss.getItem(TAB_KEY) || '';
    const inherited = !!tabId;
    if (!tabId) { tabId = newTabId(); ss.setItem(TAB_KEY, tabId); }
    let owned = await holdTabLock(tabId);
    if (owned === false) {
        // A duplicated tab copies sessionStorage: the id belongs to a live page.
        tabId = newTabId(); ss.setItem(TAB_KEY, tabId);
        await holdTabLock(tabId);
        owned = false;
    }
    const nav = (performance.getEntriesByType?.('navigation')[0] as any)?.type || '';
    const { reports, remove } = scanForDeaths(ls, {
        selfTabId: tabId, selfOwned: inherited && owned !== false,
        heldLocks: await heldLockNames(), now: Date.now(),
        discarded: !!(document as any).wasDiscarded, navType: nav,
    });
    remove.forEach(k => { try { ls.removeItem(k); } catch { /* non-fatal */ } });
    reports.forEach(r => publishDeath(ls, r));
    void postDeaths(reports);

    const t0 = Date.now();
    const rec: FlightRecord = {
        v: 1, tabId, started: t0, beat: t0, ended: false,
        path: window.location.pathname + window.location.search, limit: heapNow().limit, fine: [],
        ua: (navigator.userAgent || '').slice(0, 300), build: currentBuild(),
    };
    const slow: SlowSample[] = [];
    let persistOk = true;
    const put = (key: string, value: unknown) => {
        try { ls.setItem(key, JSON.stringify(value)); persistOk = true; } catch (e) {
            if (persistOk) console.warn('flightRecorder: localStorage write failed; trail is not being saved', e);
            persistOk = false;
        }
    };
    let longTasks = 0;
    try {
        new PerformanceObserver(l => { longTasks += l.getEntries().length; }).observe({ entryTypes: ['longtask'] });
    } catch { /* unsupported */ }

    let lastTick = t0;
    let lastRecPut = t0;
    let ticks = 0;
    let lastSlow = t0 - SLOW_MS + 3 * FINE_MS;   // first gauge sample ~15 s in
    const tick = () => {
        const now = Date.now();
        const h = heapNow().used;
        rec.fine.push({
            t: now, h, l: Math.max(0, now - lastTick - FINE_MS), n: longTasks,
            v: document.visibilityState === 'visible' ? 1 : 0,
        });
        while (rec.fine.length > FINE_CAP) rec.fine.shift();
        longTasks = 0; lastTick = now; rec.beat = now;
        ticks++;
        const nearLimit = rec.limit > 0 && (h / rec.limit) * 100 >= PERSIST_ALWAYS_PCT;
        // By time as well as by count: a hidden tab ticks once a minute, and
        // every third tick left its beat three minutes old.
        if (nearLimit || ticks % PERSIST_EVERY === 0
            || now - lastRecPut >= PERSIST_EVERY * FINE_MS) {
            put(REC_PREFIX + tabId, rec);
            lastRecPut = now;
        }
        if (now - lastSlow >= SLOW_MS) {
            lastSlow = now;
            slow.push({ t: now, h, dom: document.getElementsByTagName('*').length, g: readFlightGauges() });
            while (slow.length > SLOW_CAP) slow.shift();
            put(SLOW_PREFIX + tabId, slow);
        }
    };
    put(REC_PREFIX + tabId, rec);
    setInterval(tick, FINE_MS);
    window.addEventListener('pagehide', () => { rec.ended = true; rec.beat = Date.now(); put(REC_PREFIX + tabId, rec); });
    window.addEventListener('pageshow', (e: PageTransitionEvent) => {
        if (e.persisted) { rec.ended = false; put(REC_PREFIX + tabId, rec); }
    });
    (window as any).flightStatus = () => ({ tabId, lockHeld: owned, persistOk, record: rec, slow, gauges: readFlightGauges() });
    // Freezes the page recovers from leave no death to report; see freezeWatch.ts.
    const report = (body: Record<string, unknown>) => {
        try {
            void fetch('/api/debug/client-death', {
                method: 'POST', keepalive: true,
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ ...body, userAgent: rec.ua, build: rec.build }),
            }).catch(() => { /* server down: the local copy stands */ });
        } catch { /* non-fatal */ }
    };
    startFreezeWatch({ tabId, path: rec.path, report });
    clientReporter = body => report({ tabId, path: rec.path, ...body });
}
