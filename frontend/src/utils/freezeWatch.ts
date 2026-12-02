/**
 * Freeze watch: evidence for freezes the page recovers from.
 *
 * The flight recorder (flightRecorder.ts) reports a page that died.  A page
 * that stops responding and then carries on leaves nothing behind: no error
 * is thrown, and by the time anyone can look, the condition is gone.  This
 * module probes once a second and, when a freeze ends, records what kind it
 * was and what happened in the second it ended.
 *
 * Each probe asks three independent questions:
 *   - did the timer run on time?      (late + long task = main thread blocked)
 *   - did a frame get produced?       (one requestAnimationFrame per probe)
 *   - what does the browser say about the page?  (visible, focused) and did
 *     the user's input reach it?      (pointer / key / wheel events seen)
 *
 * Three kinds are recorded:
 *   MAIN_THREAD_BLOCKED       timers late while visible, with a long task
 *   NO_FRAMES_WHILE_VISIBLE   timers on time, page visible, no frames
 *   HIDDEN_BUT_ACTIVE         page reported hidden while focused or while
 *                             receiving input: the browser's visibility
 *                             verdict disagrees with what the user is doing
 * A page that is hidden, unfocused and receiving no input is an ordinary
 * background tab and is not recorded.
 *
 * Episodes go to localStorage (ZIYA_FREEZE_LOG), the console, and the
 * server's client report file (kind UI_FREEZE in
 * ~/.ziya/state/client_crashes.jsonl).  `window.freezeStatus()` returns the
 * last two minutes of probes and every episode of this page load; it is
 * readable after the freeze has cleared.
 */

export interface Probe {
    t: number;          // Date.now() at the probe
    lag: number;        // ms the probe timer was late
    frame: 0 | 1;       // the frame requested at the previous probe arrived
    vis: 0 | 1;         // document.visibilityState === 'visible'
    focus: 0 | 1;       // document.hasFocus()
    inputs: number;     // pointerdown + keydown + wheel events since the previous probe
    long: number;       // longtask entries since the previous probe
    ev: string;         // window events since the previous probe, e.g. "resize,focus"
    target: string;     // target of the last pointerdown since the previous probe
}

export type FreezeClass = 'MAIN_THREAD_BLOCKED' | 'NO_FRAMES_WHILE_VISIBLE' | 'HIDDEN_BUT_ACTIVE';

export interface FreezeEpisode {
    klass: FreezeClass;
    start: number;
    end: number;
    seconds: number;
    inputs: number;
    lastTarget: string;
    maxLagMs: number;
    longTasks: number;
    /** Window events in the second the freeze ended ('' = none seen). */
    endedBy: string;
    probes: Probe[];
}

export const PROBE_MS = 1000;
/** A visible probe this late, with a long task, is a blocked main thread. */
export const BLOCK_MS = 2000;
/** Consecutive frameless probes before a run counts as an episode. */
export const MIN_RUN = 3;
const RING_CAP = 120;
const EPISODE_PROBE_CAP = 40;
const LOG_CAP = 30;
export const FREEZE_LOG_KEY = 'ZIYA_FREEZE_LOG';

/** What one probe shows, or null when it shows nothing wrong. */
export function probeClass(p: Probe, prev: Probe | undefined): FreezeClass | null {
    // Lateness alone is not a block: a hidden page's timers are throttled
    // and a machine waking from sleep fires late with no long task.
    if (p.vis === 1 && prev?.vis === 1 && p.lag >= BLOCK_MS && p.long > 0) return 'MAIN_THREAD_BLOCKED';
    if (p.frame === 1) return null;
    if (p.vis === 1) return 'NO_FRAMES_WHILE_VISIBLE';
    if (p.inputs > 0 || p.focus === 1) return 'HIDDEN_BUT_ACTIVE';
    return null;
}

const trim = (probes: Probe[]): Probe[] =>
    probes.length <= EPISODE_PROBE_CAP
        ? probes
        : [...probes.slice(0, EPISODE_PROBE_CAP / 2), ...probes.slice(-EPISODE_PROBE_CAP / 2)];

const episode = (klass: FreezeClass, run: Probe[], endedBy: string): FreezeEpisode => {
    const start = run[0].t - PROBE_MS - run[0].lag;
    const end = run[run.length - 1].t;
    return {
        klass, start, end, seconds: Math.round((end - start) / 1000),
        inputs: run.reduce((n, p) => n + p.inputs, 0),
        lastTarget: [...run].reverse().find(p => p.target)?.target || '',
        maxLagMs: Math.max(...run.map(p => p.lag)),
        longTasks: run.reduce((n, p) => n + p.long, 0),
        endedBy, probes: trim(run),
    };
};

/** Feed probes in order; returns an episode on the probe that ends one. */
export function createFreezeTracker(): (p: Probe) => FreezeEpisode | null {
    let run: Probe[] = [];
    let klass: FreezeClass | null = null;
    let prev: Probe | undefined;
    return (p: Probe) => {
        const c = probeClass(p, prev);
        prev = p;
        if (c === 'NO_FRAMES_WHILE_VISIBLE' || c === 'HIDDEN_BUT_ACTIVE') {
            if (!klass) klass = c;
            run.push(p);
            return null;
        }
        let out: FreezeEpisode | null = null;
        if (klass && run.length >= MIN_RUN) out = episode(klass, run, p.ev);
        else if (c === 'MAIN_THREAD_BLOCKED') out = episode(c, [p], p.ev);
        run = []; klass = null;
        return out;
    };
}

export function describeFreeze(e: FreezeEpisode): string {
    const ended = e.endedBy ? `ended with ${e.endedBy}` : 'ended with no window event';
    const input = e.inputs
        ? `${e.inputs} input event(s) reached the page${e.lastTarget ? `, last pointer target ${e.lastTarget}` : ''}`
        : 'no input reached the page';
    switch (e.klass) {
        case 'MAIN_THREAD_BLOCKED':
            return `main thread blocked ${Math.round(e.maxLagMs / 1000)} s (${e.longTasks} long task(s)); ${ended}`;
        case 'NO_FRAMES_WHILE_VISIBLE':
            return `no frames for ${e.seconds} s while the page was visible and timers ran on time; ${input}; ${ended}`;
        default:
            return `page reported hidden for ${e.seconds} s while focused or receiving input, no frames; ${input}; ${ended}`;
    }
}

const describeTarget = (t: EventTarget | null): string => {
    const el = t as Element | null;
    if (!el || !el.tagName) return '';
    const cls = typeof el.className === 'string' && el.className ? '.' + el.className.trim().split(/\s+/).slice(0, 3).join('.') : '';
    return (el.tagName.toLowerCase() + (el.id ? '#' + el.id : '') + cls).slice(0, 80);
};

let started = false;

/** Start probing.  Idempotent.  `report` receives each finished episode. */
export function startFreezeWatch(o: { tabId: string; path: string; report?: (body: Record<string, unknown>) => void }): void {
    if (started || typeof window === 'undefined' || typeof document === 'undefined') return;
    started = true;
    const ring: Probe[] = [];
    const episodes: FreezeEpisode[] = [];
    const track = createFreezeTracker();
    let inputs = 0;
    let long = 0;
    let target = '';
    const seen = new Set<string>();
    const passive = { capture: true, passive: true } as AddEventListenerOptions;
    window.addEventListener('pointerdown', e => { inputs++; target = describeTarget(e.target); }, passive);
    window.addEventListener('keydown', () => { inputs++; }, passive);
    window.addEventListener('wheel', () => { inputs++; }, passive);
    for (const name of ['resize', 'focus', 'blur']) window.addEventListener(name, () => seen.add(name), passive);
    document.addEventListener('visibilitychange', () => seen.add('visibilitychange'), passive);
    try {
        new PerformanceObserver(l => { long += l.getEntries().length; }).observe({ entryTypes: ['longtask'] });
    } catch { /* unsupported */ }

    let waitingForFrame = false;
    let last = Date.now();
    const tick = () => {
        const now = Date.now();
        const p: Probe = {
            t: now, lag: Math.max(0, now - last - PROBE_MS), frame: waitingForFrame ? 0 : 1,
            vis: document.visibilityState === 'visible' ? 1 : 0,
            focus: typeof document.hasFocus === 'function' && document.hasFocus() ? 1 : 0,
            inputs, long, ev: Array.from(seen).join(','), target,
        };
        last = now; inputs = 0; long = 0; target = ''; seen.clear();
        if (!waitingForFrame && typeof requestAnimationFrame === 'function') {
            waitingForFrame = true;
            requestAnimationFrame(() => { waitingForFrame = false; });
        }
        ring.push(p);
        while (ring.length > RING_CAP) ring.shift();
        const e = track(p);
        if (!e) return;
        episodes.push(e);
        const verdict = describeFreeze(e);
        console.warn(`🧊 UI freeze ${new Date(e.start).toISOString().slice(11, 19)} UTC: ${verdict}`);
        try {
            const raw = window.localStorage.getItem(FREEZE_LOG_KEY);
            const log: unknown[] = raw ? JSON.parse(raw) : [];
            log.push({ ...e, verdict, probes: undefined });
            while (log.length > LOG_CAP) log.shift();
            window.localStorage.setItem(FREEZE_LOG_KEY, JSON.stringify(log));
        } catch { /* quota or disabled storage: the server copy still lands */ }
        o.report?.({
            tabId: o.tabId, started: e.start, lastBeat: e.end, detectedAt: Date.now(),
            sameTab: true, discarded: false, navType: '', path: o.path,
            kind: 'UI_FREEZE', verdict: `[${e.klass}] ${verdict}`,
            heapMB: 0, limitMB: 0, heapPct: 0, growthMBPerMin: 0, fine: e.probes, slow: [],
        });
    };
    setInterval(tick, PROBE_MS);
    (window as any).freezeStatus = () => ({ probes: ring, episodes });
}

/** Test hook: allow startFreezeWatch to run again. */
export function __resetFreezeWatchForTests(): void { started = false; }
