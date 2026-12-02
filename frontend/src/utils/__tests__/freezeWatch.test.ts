/**
 * @jest-environment jsdom
 *
 * Freeze watch: a freeze the page recovers from throws nothing, so the only
 * evidence is what the once-a-second probe saw.  The pure tests pin which
 * probe sequences count as a freeze and which are an ordinary background
 * tab; the runtime tests drive the real timer, frame and event wiring and
 * assert on what is reported; the last group checks the hops to the server.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    PROBE_MS, BLOCK_MS, MIN_RUN, FREEZE_LOG_KEY, Probe,
    probeClass, createFreezeTracker, describeFreeze,
    startFreezeWatch, __resetFreezeWatchForTests,
} from '../freezeWatch';

const SRC = path.resolve(__dirname, '..', '..');
let clock = 1_000_000;
const probe = (over: Partial<Probe> = {}): Probe => ({
    t: (clock += PROBE_MS), lag: 0, frame: 1, vis: 1, focus: 1, inputs: 0, long: 0, ev: '', target: '', ...over,
});
const feed = (probes: Probe[]) => {
    const track = createFreezeTracker();
    return probes.map(p => track(p)).filter(Boolean);
};
const times = (n: number, over: Partial<Probe>) => Array.from({ length: n }, () => probe(over));

describe('probeClass', () => {
    it('a healthy probe shows nothing', () => {
        expect(probeClass(probe(), probe())).toBeNull();
    });
    it('no frame while visible is a frame stall', () => {
        expect(probeClass(probe({ frame: 0 }), probe())).toBe('NO_FRAMES_WHILE_VISIBLE');
    });
    it('hidden with no focus and no input is a background tab; focus or input makes it a contradiction', () => {
        expect(probeClass(probe({ frame: 0, vis: 0, focus: 0 }), probe())).toBeNull();
        expect(probeClass(probe({ frame: 0, vis: 0, focus: 1 }), probe())).toBe('HIDDEN_BUT_ACTIVE');
        expect(probeClass(probe({ frame: 0, vis: 0, focus: 0, inputs: 2 }), probe())).toBe('HIDDEN_BUT_ACTIVE');
    });
    it('a late timer is a blocked main thread only when visible and a long task was seen', () => {
        const late = { lag: BLOCK_MS + 1000 };
        expect(probeClass(probe({ ...late, long: 1 }), probe())).toBe('MAIN_THREAD_BLOCKED');
        expect(probeClass(probe({ ...late, long: 0 }), probe())).toBeNull();                       // wake from sleep
        expect(probeClass(probe({ ...late, long: 1, vis: 0, focus: 0 }), probe())).toBeNull();     // throttled hidden tab
        expect(probeClass(probe({ ...late, long: 1 }), probe({ vis: 0 }))).toBeNull();             // just became visible
    });
});

describe('createFreezeTracker', () => {
    it('reports a frame stall when it ends, with what ended it and the input that arrived', () => {
        const got = feed([
            ...times(2, {}),
            ...times(4, { frame: 0 }),
            probe({ frame: 0, inputs: 3, target: 'div.ant-modal-wrap' }),
            probe({ ev: 'resize,blur' }),
        ]);
        expect(got).toHaveLength(1);
        const e = got[0]!;
        expect(e.klass).toBe('NO_FRAMES_WHILE_VISIBLE');
        expect(e.seconds).toBe(5);
        expect(e.endedBy).toBe('resize,blur');
        expect(e.inputs).toBe(3);
        expect(e.lastTarget).toBe('div.ant-modal-wrap');
        expect(describeFreeze(e)).toMatch(/no frames for 5 s.*3 input event.*div\.ant-modal-wrap.*ended with resize,blur/);
    });
    it('ignores a stall shorter than MIN_RUN, and reports one of exactly MIN_RUN', () => {
        expect(feed([...times(MIN_RUN - 1, { frame: 0 }), probe()])).toHaveLength(0);
        expect(feed([...times(MIN_RUN, { frame: 0 }), probe()])).toHaveLength(1);
    });
    it('does not report a background tab, however long, and does report a hidden page that is focused', () => {
        expect(feed([...times(50, { frame: 0, vis: 0, focus: 0 }), probe()])).toHaveLength(0);
        const got = feed([...times(6, { frame: 0, vis: 0, focus: 1 }), probe({ ev: 'visibilitychange' })]);
        expect(got.map(e => e!.klass)).toEqual(['HIDDEN_BUT_ACTIVE']);
        expect(got[0]!.endedBy).toBe('visibilitychange');
    });
    it('reports a blocked main thread as a single-probe episode', () => {
        const got = feed([probe(), probe({ lag: 7000, long: 2 }), probe()]);
        expect(got.map(e => e!.klass)).toEqual(['MAIN_THREAD_BLOCKED']);
        expect(describeFreeze(got[0]!)).toMatch(/main thread blocked 7 s \(2 long task/);
    });
    it('caps the probes kept for a long episode but not its duration', () => {
        const got = feed([...times(300, { frame: 0 }), probe()]);
        expect(got[0]!.probes.length).toBeLessThanOrEqual(40);
        expect(got[0]!.seconds).toBe(300);
    });
});

describe('startFreezeWatch in a page', () => {
    let frames: Array<() => void> = [];
    let vis = 'visible';
    let focus = true;
    const step = (n: number, withFrames: boolean) => {
        for (let i = 0; i < n; i++) {
            if (withFrames) { const q = frames; frames = []; q.forEach(cb => cb()); }
            jest.advanceTimersByTime(PROBE_MS);
        }
    };
    beforeEach(() => {
        jest.useFakeTimers();
        localStorage.clear();
        frames = []; vis = 'visible'; focus = true;
        (global as any).requestAnimationFrame = (cb: () => void) => { frames.push(cb); return 1; };
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => vis });
        (document as any).hasFocus = () => focus;
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
        __resetFreezeWatchForTests();
    });
    afterEach(() => {
        jest.clearAllTimers();
        jest.useRealTimers();
        jest.restoreAllMocks();
    });

    it('reports nothing while frames flow, then reports a stall once a resize brings frames back', () => {
        const report = jest.fn();
        startFreezeWatch({ tabId: 'tab1', path: '/', report });
        step(4, true);
        expect(report).not.toHaveBeenCalled();
        expect((window as any).freezeStatus().probes.length).toBe(4);     // the probe did run
        step(5, false);
        expect(report).not.toHaveBeenCalled();                            // still frozen: nothing to say yet
        window.dispatchEvent(new Event('resize'));
        step(1, true);
        expect(report).toHaveBeenCalledTimes(1);
        const body = report.mock.calls[0][0];
        expect(body.kind).toBe('UI_FREEZE');
        expect(body.tabId).toBe('tab1');
        expect(body.verdict).toMatch(/^\[NO_FRAMES_WHILE_VISIBLE\] no frames for \d+ s.*ended with resize/);
        expect(body.fine.length).toBeGreaterThanOrEqual(MIN_RUN);
        expect(JSON.parse(localStorage.getItem(FREEZE_LOG_KEY)!)).toHaveLength(1);
        expect((window as any).freezeStatus().episodes).toHaveLength(1);
    });

    it('counts input that reached the page during the stall and names the pointer target', () => {
        const report = jest.fn();
        startFreezeWatch({ tabId: 't', path: '/', report });
        step(2, true);
        step(3, false);
        const wrap = document.createElement('div');
        wrap.className = 'ant-modal-wrap';
        document.body.appendChild(wrap);
        const Ev: any = (window as any).PointerEvent || MouseEvent;
        wrap.dispatchEvent(new Ev('pointerdown', { bubbles: true }));
        step(1, false);
        step(1, true);
        expect(report.mock.calls[0][0].verdict).toMatch(/1 input event\(s\) reached the page, last pointer target div\.ant-modal-wrap/);
    });

    it('stays silent for a background tab and speaks for a hidden page that still has focus', () => {
        const report = jest.fn();
        startFreezeWatch({ tabId: 't', path: '/', report });
        vis = 'hidden'; focus = false;
        step(10, false);
        vis = 'visible'; focus = true;
        step(2, true);
        expect(report).not.toHaveBeenCalled();
        vis = 'hidden';                    // focus stays true
        step(5, false);
        vis = 'visible';
        document.dispatchEvent(new Event('visibilitychange'));
        step(1, true);
        expect(report).toHaveBeenCalledTimes(1);
        expect(report.mock.calls[0][0].verdict).toMatch(/^\[HIDDEN_BUT_ACTIVE\].*ended with visibilitychange/);
    });
});

describe('the hops from the page to the report file', () => {
    const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
    const freezePosts = () => (global as any).fetch.mock.calls
        .filter((c: any[]) => c[0] === '/api/debug/client-death')
        .map((c: any[]) => JSON.parse(c[1].body))
        .filter((b: any) => b.kind === 'UI_FREEZE');
    const boot = async (config: Record<string, unknown>) => {
        (global as any).fetch = jest.fn((url: string) => Promise.resolve(
            url === '/api/config' ? { ok: true, json: async () => config } : {},
        ));
        let frames: Array<() => void> = [];
        (global as any).requestAnimationFrame = (cb: () => void) => { frames.push(cb); return 1; };
        Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
        jest.isolateModules(() => { require('../flightRecorder').startFlightRecorder(); });
        await flush();
        jest.advanceTimersByTime(PROBE_MS * 6);          // six probes, no frame ever delivered
        frames.forEach(cb => cb()); frames = [];
        jest.advanceTimersByTime(PROBE_MS);
        await flush();
    };
    beforeEach(() => {
        jest.useFakeTimers();
        localStorage.clear(); sessionStorage.clear();
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    });
    afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); jest.restoreAllMocks(); });

    it('the flight recorder starts the watch and a stall is posted to the death-report route', async () => {
        await boot({ flightRecorder: true });
        const posts = freezePosts();
        expect(posts).toHaveLength(1);
        expect(posts[0].verdict).toMatch(/^\[NO_FRAMES_WHILE_VISIBLE\]/);
    });

    it('nothing is watched or posted when the server has ZIYA_FLIGHT_RECORDER off', async () => {
        await boot({ flightRecorder: false });
        expect(freezePosts()).toHaveLength(0);
        expect(localStorage.getItem(FREEZE_LOG_KEY)).toBeNull();
    });

    it('the server sink keeps the fields a freeze report carries', () => {
        const py = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'utils', 'client_flight.py'), 'utf8');
        const scalars = py.slice(py.indexOf('_SCALAR_KEYS'), py.indexOf('_LIST_KEYS'));
        for (const k of ['"tabId"', '"kind"', '"verdict"', '"started"', '"lastBeat"', '"path"']) expect(scalars).toContain(k);
        expect(py).toMatch(/_LIST_KEYS = \([^)]*"fine"/);
    });
});
