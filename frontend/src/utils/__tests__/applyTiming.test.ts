/**
 * @jest-environment jsdom
 *
 * A slow Apply reports where its time went.
 *
 * Reported 2026-12-03: nine Apply clicks did nothing for six minutes, then
 * all landed within four seconds.  The server log was silent throughout and
 * nothing recorded could tell a request queued in the browser (six at a time
 * to one address, across all tabs) from one the server was holding.
 *
 * The end-to-end tests run the real flight recorder and the real
 * fetchApplyTimed in one module registry and assert on what leaves the page:
 * the POST to /api/debug/client-death.  The browser's Resource Timing is
 * stood in for by an observer the test feeds entries to.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    ENTRY_WAIT_MS, SLOW_APPLY_MS,
    describeApplyTiming, parseServerTiming, splitTiming,
} from '../applyTiming';

const SRC = path.resolve(__dirname, '..', '..');
const read = (rel: string) => fs.readFileSync(path.join(SRC, rel), 'utf8');
const py = (rel: string) => fs.readFileSync(path.resolve(SRC, '..', '..', 'app', rel), 'utf8');

describe('parseServerTiming', () => {
    it('reads the durations and ignores the rest', () => {
        expect(parseServerTiming('handler;dur=5210, apply;dur=40, record;dur=5100'))
            .toEqual({ handler: 5210, apply: 40, record: 5100 });
        expect(parseServerTiming('cache;desc="hit", db;dur=1.5;desc=x')).toEqual({ db: 1.5 });
        expect(parseServerTiming(null)).toEqual({});
        expect(parseServerTiming('handler;dur=abc')).toEqual({});
    });
});

describe('where the time went', () => {
    const entry = (startTime: number, requestStart: number, responseStart: number) =>
        ({ name: 'x', startTime, requestStart, responseStart });

    it('names the wait for a connection when the request was sent late', () => {
        const t = splitTiming(360050, entry(1000, 361000, 361040), { handler: 30, apply: 20, record: 5 });
        expect(t).toEqual({ totalMs: 360050, queuedMs: 360000, serverMs: 40, handlerMs: 30, applyMs: 20, recordMs: 5 });
        expect(describeApplyTiming('app/x.py', t))
            .toMatch(/^Apply to app\/x\.py took 360\.1 s: 360\.0 s waiting in the browser before it was sent/);
    });

    it('names the server when the request was sent at once and not picked up', () => {
        const t = splitTiming(90010, entry(1000, 1002, 91002), { handler: 40, apply: 30, record: 5 });
        expect(t.queuedMs).toBe(2);
        expect(describeApplyTiming('app/x.py', t)).toMatch(/: 90\.0 s sent but not yet picked up by the server \[/);
    });

    it('names the step inside the server', () => {
        const record = splitTiming(60020, entry(1000, 1002, 61012), { handler: 60000, apply: 100, record: 59800 });
        expect(describeApplyTiming('app/x.py', record)).toMatch(/: 59\.8 s in the server recording the write on the conversation \[/);
        const apply = splitTiming(60020, entry(1000, 1002, 61012), { handler: 60000, apply: 59000, record: 100 });
        expect(describeApplyTiming('app/x.py', apply)).toMatch(/: 59\.0 s in the server applying the diff \[/);
    });

    it('says what it cannot tell', () => {
        const noHeader = splitTiming(8000, entry(1000, 1002, 8990), {});
        expect(describeApplyTiming('a.py', noHeader)).toMatch(/: 8\.0 s waiting for the server to answer \[/);
        const noEntry = splitTiming(8000, null, { handler: 7000 });
        expect(noEntry.queuedMs).toBeNull();
        expect(describeApplyTiming('a.py', noEntry)).toMatch(/recorded no timing for the request/);
        // Sent, and the connection failed before any response.
        const failed = splitTiming(30000, entry(1000, 1500, 0), {});
        expect(failed).toMatchObject({ queuedMs: 500, serverMs: null });
        expect(describeApplyTiming('a.py', failed, true))
            .toMatch(/^Apply to a\.py failed after 30\.0 s: 29\.5 s after it was sent, with no response received/);
    });
});

describe('a slow Apply is reported through the flight recorder', () => {
    let nowMs = 0;
    let resourceObservers: FakeObserver[] = [];
    let applyQueue: Array<() => Promise<unknown>> = [];
    let warn: jest.SpyInstance;
    const HREF = () => new URL('/api/apply-changes', window.location.href).href;

    class FakeObserver {
        pending: unknown[] = [];
        constructor(public cb: (list: { getEntries: () => unknown[] }) => void) { }
        observe(o: { entryTypes?: string[] }) {
            if ((o.entryTypes || []).includes('resource')) resourceObservers.push(this);
        }
        disconnect() { resourceObservers = resourceObservers.filter(x => x !== this); }
        takeRecords() { const p = this.pending; this.pending = []; return p; }
    }
    /** The browser files an entry: queued for the observer, not yet delivered. */
    const fileEntry = (startTime: number, requestStart: number, responseStart: number) =>
        resourceObservers.forEach(o => o.pending.push({ name: HREF(), startTime, requestStart, responseStart }));
    /** The browser delivers what it has queued. */
    const deliver = () => resourceObservers.forEach(o => {
        const p = o.takeRecords();
        if (p.length) o.cb({ getEntries: () => p });
    });

    const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
    const response = (serverTiming: string | null) => ({
        ok: true, status: 200,
        headers: { get: (k: string) => (k === 'Server-Timing' ? serverTiming : null) },
        json: async () => ({ status: 'success' }),
    });
    const mockFetch = (config: Record<string, unknown>) => {
        (global as any).fetch = jest.fn((url: string) => {
            if (url === '/api/config') return Promise.resolve({ ok: true, json: async () => config });
            if (url === '/api/apply-changes') return applyQueue.shift()!();
            return Promise.resolve({});
        });
    };
    const posts = (): any[] => (global as any).fetch.mock.calls
        .filter((c: any[]) => c[0] === '/api/debug/client-death').map((c: any[]) => JSON.parse(c[1].body));
    /** One page: the recorder started, and the Apply fetch from the same registry. */
    const load = async (config: Record<string, unknown> = { flightRecorder: true }) => {
        mockFetch(config);
        let timing: any;
        let recorder: any;
        jest.isolateModules(() => {
            recorder = require('../flightRecorder');
            timing = require('../applyTiming');
        });
        recorder.startFlightRecorder();
        await flush();
        return timing;
    };
    const after = (ms: number, serverTiming: string | null) =>
        async () => { nowMs += ms; return response(serverTiming); };

    beforeEach(() => {
        jest.useFakeTimers();
        localStorage.clear();
        sessionStorage.clear();
        nowMs = 1000;
        resourceObservers = [];
        applyQueue = [];
        jest.spyOn(performance, 'now').mockImplementation(() => nowMs);
        (global as any).PerformanceObserver = FakeObserver;
        warn = jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    });
    afterEach(() => {
        jest.clearAllTimers();
        jest.useRealTimers();
        jest.restoreAllMocks();
        delete (global as any).PerformanceObserver;
    });

    it('posts where the wait was, in fields the server keeps', async () => {
        const timing = await load();
        applyQueue.push(after(360050, 'handler;dur=30, apply;dur=20, record;dur=5'));
        const res = await timing.fetchApplyTimed('/api/apply-changes', { method: 'POST' }, 'app/x.py');
        expect(res.status).toBe(200);                       // the caller gets fetch's response
        await flush();
        expect(posts()).toEqual([]);                        // the browser has not filed its entry yet

        fileEntry(1000, 361000, 361040);
        deliver();
        await flush();
        const sent = posts();
        expect(sent).toHaveLength(1);
        expect(sent[0]).toMatchObject({
            kind: 'APPLY_SLOW', file: 'app/x.py',
            totalMs: 360050, queuedMs: 360000, serverMs: 40, handlerMs: 30, applyMs: 20, recordMs: 5,
        });
        expect(sent[0].verdict).toMatch(/360\.0 s waiting in the browser before it was sent/);
        expect(sent[0].tabId).toBeTruthy();                 // filled in by the recorder
        expect(warn.mock.calls.some(c => String(c[0]).includes('Apply to app/x.py took'))).toBe(true);

        // Seam: every field the page sends is one the server stores.
        const src = py('utils/client_flight.py');
        const kept = (/_SCALAR_KEYS = \(([\s\S]*?)\n\)/.exec(src)![1] + /_LIST_KEYS = \(([^)]*)\)/.exec(src)![1]);
        for (const key of Object.keys(sent[0])) expect(kept).toContain(`"${key}"`);

        expect(timing._applyTimingStateForTests()).toEqual({ observing: false, watched: 0, seen: 0 });
        expect(resourceObservers).toHaveLength(0);
    });

    it('an ordinary Apply reports nothing and leaves nothing running', async () => {
        const timing = await load();
        applyQueue.push(after(SLOW_APPLY_MS - 1, 'handler;dur=30'));
        await timing.fetchApplyTimed('/api/apply-changes', { method: 'POST' }, 'app/x.py');
        fileEntry(1000, 1001, 1030);
        deliver();
        jest.advanceTimersByTime(ENTRY_WAIT_MS * 2);
        await flush();
        expect(posts()).toEqual([]);
        expect(warn).not.toHaveBeenCalled();
        expect(timing._applyTimingStateForTests()).toEqual({ observing: false, watched: 0, seen: 0 });
        expect(resourceObservers).toHaveLength(0);
    });

    it('reports without the split when the browser never files an entry', async () => {
        const timing = await load();
        applyQueue.push(after(SLOW_APPLY_MS, 'handler;dur=4900, apply;dur=10, record;dur=4800'));
        await timing.fetchApplyTimed('/api/apply-changes', { method: 'POST' }, 'app/x.py');
        await flush();
        expect(posts()).toEqual([]);
        jest.advanceTimersByTime(ENTRY_WAIT_MS);
        await flush();
        const [body] = posts();
        expect(body).toMatchObject({ kind: 'APPLY_SLOW', queuedMs: null, serverMs: null, handlerMs: 4900, recordMs: 4800 });
        expect(body.verdict).toMatch(/recorded no timing for the request/);
        expect(timing._applyTimingStateForTests().observing).toBe(false);
    });

    it('gives each of two Applies in flight its own entry', async () => {
        const timing = await load();
        let releaseA!: () => void;
        let releaseB!: () => void;
        applyQueue.push(() => new Promise(r => { releaseA = () => r(response(null)); }));
        applyQueue.push(() => new Promise(r => { releaseB = () => r(response(null)); }));
        const a = timing.fetchApplyTimed('/api/apply-changes', { method: 'POST' }, 'a.py');   // asked for at 1000
        nowMs = 3000;
        const b = timing.fetchApplyTimed('/api/apply-changes', { method: 'POST' }, 'b.py');   // asked for at 3000
        nowMs = 20000;
        // Filed out of order, and before either response is read.
        fileEntry(3000, 19000, 19900);
        fileEntry(1000, 12000, 19950);
        releaseB();
        releaseA();
        await a; await b;
        await flush();
        const byFile = Object.fromEntries(posts().map(p => [p.file, p]));
        expect(Object.keys(byFile).sort()).toEqual(['a.py', 'b.py']);
        expect(byFile['a.py']).toMatchObject({ totalMs: 19000, queuedMs: 11000, serverMs: 7950 });
        expect(byFile['b.py']).toMatchObject({ totalMs: 17000, queuedMs: 16000, serverMs: 900 });
        expect(timing._applyTimingStateForTests()).toEqual({ observing: false, watched: 0, seen: 0 });
    });

    it('rethrows a failed request and still says how long it waited', async () => {
        const timing = await load();
        const boom = new TypeError('Failed to fetch');
        applyQueue.push(async () => { nowMs += 30000; throw boom; });
        await expect(timing.fetchApplyTimed('/api/apply-changes', { method: 'POST' }, 'a.py')).rejects.toBe(boom);
        fileEntry(1000, 1500, 0);
        deliver();
        await flush();
        const [body] = posts();
        expect(body.verdict).toMatch(/^Apply to a\.py failed after 30\.0 s: 29\.5 s after it was sent/);
    });

    it('sends nothing when the server has the recorder off', async () => {
        const timing = await load({ flightRecorder: false });
        applyQueue.push(after(60000, null));
        await timing.fetchApplyTimed('/api/apply-changes', { method: 'POST' }, 'a.py');
        fileEntry(1000, 59000, 60990);
        deliver();
        await flush();
        expect(posts()).toEqual([]);
        // Still visible to whoever has the console open.
        expect(warn.mock.calls.some(c => /58\.0 s waiting in the browser/.test(String(c[0])))).toBe(true);
    });
});

describe('wiring', () => {
    it('the Apply button request goes through fetchApplyTimed', () => {
        const api = read('apis/chatApi.ts');
        expect(api).toMatch(/import \{ fetchApplyTimed \} from '\.\.\/utils\/applyTiming'/);
        expect(api).toMatch(/await fetchApplyTimed\('\/api\/apply-changes',/);
        expect(api).not.toMatch(/await fetch\('\/api\/apply-changes'/);
    });

    it('the server sends the header the page reads', () => {
        const route = py('routes/diff_routes.py');
        expect(route).toContain('"Server-Timing"');
        for (const name of ['handler', 'apply', 'record']) expect(route).toContain(`${name};dur=`);
        expect(route).toMatch(/JSONResponse\(content=result, status_code=status_code, headers=_timing\)/);
        expect(read('utils/applyTiming.ts')).toContain("get?.('Server-Timing')");
    });
});
