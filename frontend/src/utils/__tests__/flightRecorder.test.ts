/**
 * @jest-environment jsdom
 *
 * Flight recorder: a page whose renderer dies runs no JavaScript, so the
 * only evidence is what was written while it was alive and what the NEXT
 * load concludes from it.  The end-to-end tests drive two "page loads"
 * against the same storage; the rest pin the classification and the scan.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    FINE_MS, SLOW_MS, REC_PREFIX, SLOW_PREFIX, PERSIST_EVERY,
    classifyDeath, formatDeathReport, scanForDeaths,
    FlightRecord, SlowSample,
} from '../flightRecorder';

const MODULE = '../flightRecorder';
const SRC = path.resolve(__dirname, '..', '..');

const rec = (over: Partial<FlightRecord> = {}): FlightRecord => ({
    v: 1, tabId: 't1', started: 1_000_000, beat: 1_600_000, ended: false,
    path: '/', limit: 4096,
    fine: [
        { t: 1_590_000, h: 1000, l: 0, n: 0, v: 1 },
        { t: 1_600_000, h: 1200, l: 0, n: 1, v: 1 },
    ],
    ...over,
});
const ctx = { sameTab: true, discarded: false, navType: 'reload', now: 2_000_000 };

/** fetch stub: /api/config answers with `config` (the server's gate is its
 *  `flightRecorder` key); every other request succeeds with an empty body. */
const mockFetch = (config: Record<string, unknown> = { flightRecorder: true }) => {
    (global as any).fetch = jest.fn((url: string) => Promise.resolve(
        url === '/api/config' ? { ok: true, json: async () => config } : {},
    ));
};
const deathPosts = (): any[][] =>
    (global as any).fetch.mock.calls.filter((c: any[]) => c[0] === '/api/debug/client-death');

describe('classifyDeath', () => {
    it('attributes a death at high heap share to heap exhaustion', () => {
        const r = classifyDeath(rec({ fine: [{ t: 1_600_000, h: 3400, l: 0, n: 0, v: 1 }] }), [], ctx);
        expect(r.kind).toBe('RENDERER_DEATH');
        expect(r.heapPct).toBe(83);
        expect(r.verdict).toMatch(/3400 of 4096 MB.*V8 heap exhaustion/);
    });

    it('reports a discard as a discard, whatever the heap was', () => {
        const r = classifyDeath(rec({ fine: [{ t: 1_600_000, h: 3400, l: 0, n: 0, v: 0 }] }), [], { ...ctx, discarded: true });
        expect(r.kind).toBe('TAB_DISCARDED');
        expect(r.verdict).toMatch(/not a crash/);
    });

    it('names a stalled main thread only when the tab was visible', () => {
        const stalledVisible = classifyDeath(rec({ fine: [{ t: 1_600_000, h: 500, l: 42_000, n: 9, v: 1 }] }), [], ctx);
        expect(stalledVisible.verdict).toMatch(/stalled \(42 s late\)/);
        // A hidden tab's timers are throttled by the browser: lag there is not a stall.
        const throttledHidden = classifyDeath(rec({ fine: [{ t: 1_600_000, h: 500, l: 42_000, n: 0, v: 0 }] }), [], ctx);
        expect(throttledHidden.verdict).toMatch(/cause not visible from JavaScript/);
    });

    it('computes growth from the minute ring and shows which gauge moved', () => {
        const slow: SlowSample[] = [
            { t: 1_000_000, h: 500, dom: 2000, g: { runs: { textMB: 1 } } },
            { t: 1_600_000, h: 2500, dom: 90_000, g: { runs: { textMB: 640 } } },
        ];
        const r = classifyDeath(rec(), slow, ctx);
        expect(r.growthMBPerMin).toBe(200);     // 2000 MB over 10 min
        const text = formatDeathReport(r);
        expect(text).toContain('dom nodes: 2000 -> 90000');
        expect(text).toContain('runs.textMB: 1 -> 640');
    });

    it('names the browser and bundle of the session that died', () => {
        const r = classifyDeath(rec({ ua: 'TestBrowser/1.0', build: 'main.aaaa1111.js' }), [], ctx);
        expect([r.userAgent, r.build]).toEqual(['TestBrowser/1.0', 'main.aaaa1111.js']);
        expect(formatDeathReport(r)).toContain('build main.aaaa1111.js, TestBrowser/1.0');
        // A trail written by a build that predates these fields still reports.
        const old = classifyDeath(rec(), [], ctx);
        expect([old.userAgent, old.build]).toEqual(['', '']);
        expect(formatDeathReport(old)).toContain('build ?, user agent not recorded');
    });
});

describe('scanForDeaths', () => {
    beforeEach(() => localStorage.clear());
    const put = (r: FlightRecord) => localStorage.setItem(REC_PREFIX + r.tabId, JSON.stringify(r));
    const scan = (over: Partial<Parameters<typeof scanForDeaths>[1]> = {}) => scanForDeaths(localStorage, {
        selfTabId: 't1', selfOwned: true, heldLocks: new Set<string>(), now: 2_000_000,
        discarded: false, navType: 'reload', ...over,
    });

    it('reports this tab\'s previous session when it never said goodbye', () => {
        put(rec());
        localStorage.setItem(SLOW_PREFIX + 't1', '[]');
        const { reports, remove } = scan();
        expect(reports.map(r => [r.tabId, r.sameTab, r.navType])).toEqual([['t1', true, 'reload']]);
        expect(remove).toEqual(expect.arrayContaining([REC_PREFIX + 't1', SLOW_PREFIX + 't1']));
    });

    it('does not report a session that ended cleanly, and still cleans it up', () => {
        put(rec({ ended: true }));
        const { reports, remove } = scan();
        expect(reports).toEqual([]);
        expect(remove).toContain(REC_PREFIX + 't1');
    });

    it('leaves a live sibling tab alone and reports a dead one', () => {
        put(rec({ tabId: 'alive' }));
        put(rec({ tabId: 'dead' }));
        const { reports, remove } = scan({ heldLocks: new Set(['ziya-flight:alive']) });
        expect(reports.map(r => r.tabId)).toEqual(['dead']);
        expect(reports[0].sameTab).toBe(false);
        expect(remove).not.toContain(REC_PREFIX + 'alive');
    });

    it('does not claim a duplicated tab\'s id as its own past', () => {
        put(rec());
        expect(scan({ selfOwned: false }).reports).toEqual([]);
        expect(scan({ selfOwned: true }).reports).toHaveLength(1);   // the path does fire when owned
    });

    it('without Web Locks, judges another tab by staleness', () => {
        put(rec({ tabId: 'other', beat: 2_000_000 - 30_000 }));
        expect(scan({ heldLocks: null }).reports).toEqual([]);
        put(rec({ tabId: 'other', beat: 2_000_000 - 11 * 60_000 }));
        expect(scan({ heldLocks: null }).reports.map(r => r.tabId)).toEqual(['other']);
    });

    it('says so when several tabs stopped together', () => {
        put(rec({ tabId: 'a' }));
        put(rec({ tabId: 'b', beat: 1_600_000 + FINE_MS }));
        const { reports } = scan({ selfTabId: 'zz' });
        expect(reports).toHaveLength(2);
        reports.forEach(r => expect(r.verdict).toMatch(/2 tabs stopped within/));
    });
});

describe('two page loads against the same storage', () => {
    const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
    const load = async () => {
        let mod: any;
        jest.isolateModules(() => { mod = require(MODULE); });
        mod.startFlightRecorder();
        await flush();
        return mod;
    };
    const crashLog = () => JSON.parse(localStorage.getItem('ZIYA_CRASH_LOG') || '[]');

    beforeEach(() => {
        jest.useFakeTimers();
        localStorage.clear();
        sessionStorage.clear();
        (performance as any).memory = { usedJSHeapSize: 3400 * 1048576, jsHeapSizeLimit: 4096 * 1048576 };
        mockFetch();
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    });
    afterEach(() => {
        jest.clearAllTimers();
        jest.useRealTimers();
        jest.restoreAllMocks();
        delete (performance as any).memory;
    });

    it('a renderer that dies mid-session is reported on the next load, with its gauges', async () => {
        const first = await load();
        first.registerFlightGauge('runs', () => ({ streams: 12, textMB: 640 }));
        jest.advanceTimersByTime(SLOW_MS + FINE_MS);
        expect(crashLog()).toEqual([]);
        expect(deathPosts()).toEqual([]);

        jest.clearAllTimers();          // the renderer is gone: no pagehide, no more ticks
        await load();

        const log = crashLog();
        expect(log).toHaveLength(1);
        expect(log[0].message).toMatch(/^\[RENDERER_DEATH\].*3400 of 4096 MB.*V8 heap exhaustion/);
        expect(log[0].stack).toContain('runs.textMB: 640 -> 640');
        const [url, init] = deathPosts()[0];
        expect(url).toBe('/api/debug/client-death');
        expect(JSON.parse(init.body).slow[0].g.runs.streams).toBe(12);
        // The dead session's record is consumed, so a third load reports nothing new.
        jest.clearAllTimers();
        window.dispatchEvent(new Event('pagehide'));
        await load();
        expect(crashLog()).toHaveLength(1);
    });

    it('a normal reload (pagehide fired) is not reported', async () => {
        await load();
        jest.advanceTimersByTime(3 * FINE_MS);
        // The session was recording: the record exists and is not ended.
        const key = Object.keys(localStorage).find(k => k.startsWith(REC_PREFIX))!;
        expect(JSON.parse(localStorage.getItem(key)!).fine.length).toBe(3);
        window.dispatchEvent(new Event('pagehide'));
        jest.clearAllTimers();
        await load();
        expect(crashLog()).toEqual([]);
        expect(deathPosts()).toEqual([]);
    });

    it('does not record on the headless export routes', async () => {
        window.history.pushState({}, '', '/render');
        try {
            await load();
            jest.advanceTimersByTime(3 * FINE_MS);
            expect(Object.keys(localStorage).filter(k => k.startsWith(REC_PREFIX))).toEqual([]);
        } finally {
            window.history.pushState({}, '', '/');
        }
    });

    // jsdom does not fetch a script element's src, so this only names a bundle.
    const setBundle = (name: string | null) => {
        document.querySelectorAll('script[data-test-bundle]').forEach(s => s.remove());
        if (!name) return;
        const s = document.createElement('script');
        s.setAttribute('data-test-bundle', '1');
        s.setAttribute('src', `/static/js/${name}`);
        document.head.appendChild(s);
    };

    it('reports the dead session\'s bundle and browser, not the reporting page\'s', async () => {
        jest.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue('TestBrowser/9.9');
        try {
            setBundle('main.aaaa1111.js');
            await load();
            jest.advanceTimersByTime(PERSIST_EVERY * FINE_MS);
            jest.clearAllTimers();                 // the renderer is gone
            setBundle('main.bbbb2222.js');         // the reload picks up a newer build
            await load();
            const body = JSON.parse(deathPosts()[0][1].body);
            expect(body.build).toBe('main.aaaa1111.js');
            expect(body.userAgent).toBe('TestBrowser/9.9');
            expect(crashLog()[0].stack).toContain('build main.aaaa1111.js, TestBrowser/9.9');
        } finally {
            setBundle(null);
        }
    });

    it('samples event counters with the gauges and shows them in the report', async () => {
        const first = await load();
        expect(first.readFlightGauges().events).toBeUndefined();   // nothing counted, no key
        first.bumpFlightCounter('shellFullScan');
        first.bumpSetTransitions('stream', new Set(), new Set(['a', 'b']));
        jest.advanceTimersByTime(3 * FINE_MS);                     // first minute-ring sample
        first.bumpSetTransitions('stream', new Set(['a', 'b']), new Set(['b', 'c']));
        jest.advanceTimersByTime(SLOW_MS);
        expect(first.readFlightGauges().events).toEqual({ shellFullScan: 1, streamStart: 3, streamEnd: 1 });

        jest.clearAllTimers();
        await load();
        const stack = crashLog()[0].stack;
        expect(stack).toContain('events.streamStart: 2 -> 3');
        expect(stack).toContain('events.streamEnd: - -> 1');
        expect(JSON.parse(deathPosts()[0][1].body).slow[0].g.events.shellFullScan).toBe(1);
    });
});

describe('write rate, ring size and the off switch', () => {
    const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
    const load = async () => {
        let mod: any;
        jest.isolateModules(() => { mod = require(MODULE); });
        mod.startFlightRecorder();
        await flush();
        return mod;
    };
    const setHeap = (usedMB: number) => {
        (performance as any).memory = { usedJSHeapSize: usedMB * 1048576, jsHeapSizeLimit: 4096 * 1048576 };
    };
    const flightKeys = () => Object.keys(localStorage).filter(k => k.startsWith(REC_PREFIX) || k.startsWith(SLOW_PREFIX));
    const storedFine = () => {
        const key = flightKeys().find(k => k.startsWith(REC_PREFIX))!;
        return JSON.parse(localStorage.getItem(key)!).fine as unknown[];
    };

    beforeEach(() => {
        jest.useFakeTimers();
        localStorage.clear();
        sessionStorage.clear();
        setHeap(500);
        mockFetch();
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    });
    afterEach(() => {
        jest.clearAllTimers();
        jest.useRealTimers();
        jest.restoreAllMocks();
        delete (performance as any).memory;
    });

    it('writes the 5 s ring on every third sample while the heap is low', async () => {
        await load();
        jest.advanceTimersByTime((PERSIST_EVERY - 1) * FINE_MS);
        expect(storedFine()).toHaveLength(0);                 // sampled, not yet written
        jest.advanceTimersByTime(FINE_MS);
        expect(storedFine()).toHaveLength(PERSIST_EVERY);     // no sample was dropped
    });

    it('writes every sample once the heap is high', async () => {
        setHeap(3000);
        await load();
        jest.advanceTimersByTime(FINE_MS);
        expect(storedFine()).toHaveLength(1);
    });

    it('overwrites fixed-size rings instead of growing', async () => {
        await load();
        jest.advanceTimersByTime(200 * SLOW_MS);              // 200 minutes of samples
        expect(flightKeys()).toHaveLength(2);                 // one key per ring, per tab
        expect(storedFine()).toHaveLength(36);
        const slowKey = flightKeys().find(k => k.startsWith(SLOW_PREFIX))!;
        expect(JSON.parse(localStorage.getItem(slowKey)!)).toHaveLength(90);
    });

    it('records nothing and reports nothing when the server has ZIYA_FLIGHT_RECORDER off', async () => {
        // A dead session's record is in storage; with the gate off it is left alone.
        localStorage.setItem(REC_PREFIX + 'old', JSON.stringify(rec({ tabId: 'old' })));
        mockFetch({ flightRecorder: false });
        await load();
        jest.advanceTimersByTime(2 * SLOW_MS);
        expect(flightKeys()).toEqual([REC_PREFIX + 'old']);
        expect(localStorage.getItem('ZIYA_CRASH_LOG')).toBeNull();
        expect(deathPosts()).toEqual([]);
        // Same storage with the gate on: the recorder runs and reports it.
        mockFetch({ flightRecorder: true });
        await load();
        expect(JSON.parse(localStorage.getItem('ZIYA_CRASH_LOG')!)).toHaveLength(1);
        expect(deathPosts()).toHaveLength(1);
    });

    it('stays on when the config has no such key or cannot be read', async () => {
        mockFetch({});                                        // a server that predates the key
        await load();
        jest.advanceTimersByTime(PERSIST_EVERY * FINE_MS);
        expect(storedFine()).toHaveLength(PERSIST_EVERY);

        jest.clearAllTimers(); localStorage.clear(); sessionStorage.clear();
        (global as any).fetch = jest.fn(() => Promise.reject(new Error('server down')));
        await load();
        jest.advanceTimersByTime(PERSIST_EVERY * FINE_MS);
        expect(storedFine()).toHaveLength(PERSIST_EVERY);
    });
});

describe('wiring', () => {
    const read = (rel: string) => fs.readFileSync(path.join(SRC, rel), 'utf8');

    it('index.tsx starts the recorder', () => {
        const src = read('index.tsx');
        expect(src).toMatch(/import\s*\{\s*startFlightRecorder\s*\}\s*from\s*'\.\/utils\/flightRecorder'/);
        expect(src).toMatch(/^startFlightRecorder\(\);/m);
    });

    it('the chat store and the task-run stream register gauges', () => {
        expect(read('context/ChatContext.tsx')).toMatch(/registerFlightGauge\('chat'/);
        expect(read('hooks/useTaskRunStream.ts')).toMatch(/registerFlightGauge\('runs'/);
    });

    it('reads its gate from the key /api/config serves for ZIYA_FLIGHT_RECORDER', () => {
        const py = (rel: string) => fs.readFileSync(path.resolve(SRC, '..', '..', 'app', rel), 'utf8');
        expect(py('config/env_registry.py')).toContain('"ZIYA_FLIGHT_RECORDER"');
        expect(py('routes/model_routes.py')).toContain("'flightRecorder':");
        expect(read('utils/flightRecorder.ts')).toContain('cfg?.flightRecorder');
    });

    it('posts to a route the server defines', () => {
        const routes = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'routes', 'debug_routes.py'), 'utf8');
        expect(routes).toContain("'/api/debug/client-death'");
        expect(read('utils/flightRecorder.ts')).toContain("'/api/debug/client-death'");
    });

    it('counts stream starts/ends and shell-cache rebuilds where they happen', () => {
        expect(read('context/ChatContext.tsx'))
            .toMatch(/bumpSetTransitions\('stream',\s*flightStreamIdsRef\.current,\s*streamingConversations\)/);
        const db = read('utils/db.ts');
        for (const name of ['shellFullScan', 'shellLsSeed']) {
            expect(db).toContain(`bumpFlightCounter('${name}')`);
        }
        // One call counts a refused write and a too-large snapshot apart.
        expect(db).toMatch(/bumpFlightCounter\([^)]*'shellLsTooLarge'[^)]*'shellLsWriteFail'\)/);
    });

    it('the server keeps the build and user agent, and freeze reports send them too', () => {
        const py = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'utils', 'client_flight.py'), 'utf8');
        const keys = /_SCALAR_KEYS = \(([\s\S]*?)\)/.exec(py)![1];
        expect(keys).toContain('"userAgent"');
        expect(keys).toContain('"build"');
        // Freeze reports are posted from the same module to the same sink.
        expect(read('utils/flightRecorder.ts')).toMatch(/\.\.\.body,\s*userAgent: rec\.ua,\s*build: rec\.build/);
    });
});
