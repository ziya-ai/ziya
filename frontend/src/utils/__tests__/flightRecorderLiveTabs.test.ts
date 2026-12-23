/**
 * @jest-environment jsdom
 *
 * Death reports of 2026-12-19 to 2026-12-21:
 *
 *  - Live tabs were reported dead by every load of any other tab.  One
 *    session was reported 8 times in two days, its last beat later each
 *    time; the Web Lock that marks a tab alive was not in the other tab's
 *    lock query.  A recent beat now counts as alive whatever the locks say.
 *  - A hidden tab ticks once a minute and wrote its beat every third tick,
 *    so a live hidden tab's beat was up to three minutes old.
 *  - Reports were POSTed with keepalive, whose bodies share a 64 KiB quota.
 *    A report is about 39 KB, so of four sent on one load one arrived.
 */
import {
    BEAT_ALIVE_MS, FINE_MS, REC_PREFIX, SLOW_PREFIX, scanForDeaths, FlightRecord,
} from '../flightRecorder';

const MODULE = '../flightRecorder';
const NOW = 10_000_000_000;

const rec = (over: Partial<FlightRecord> = {}): FlightRecord => ({
    v: 1, tabId: 'other', started: NOW - 3_600_000, beat: NOW - 60_000, ended: false,
    path: '/', limit: 4096,
    fine: [{ t: NOW - 60_000, h: 1200, l: 55_000, n: 0, v: 0 }],
    ...over,
});

describe('scanForDeaths: a tab with a recent beat is running', () => {
    beforeEach(() => localStorage.clear());
    const put = (r: FlightRecord) => localStorage.setItem(REC_PREFIX + r.tabId, JSON.stringify(r));
    const scan = (over: Partial<Parameters<typeof scanForDeaths>[1]> = {}) => scanForDeaths(localStorage, {
        selfTabId: 'me', selfOwned: true, heldLocks: new Set<string>(), now: NOW,
        discarded: false, navType: 'navigate', ...over,
    });

    it('another tab whose lock is not seen but whose beat is a minute old is left alone', () => {
        put(rec());
        const { reports, remove } = scan();
        expect(reports).toEqual([]);
        // Its record stays: it is still writing it.
        expect(remove).not.toContain(REC_PREFIX + 'other');
        expect(remove).not.toContain(SLOW_PREFIX + 'other');
    });

    it('the same tab is reported once its beat is older than the limit', () => {
        put(rec({ beat: NOW - BEAT_ALIVE_MS - 1000 }));
        const { reports, remove } = scan();
        expect(reports.map(r => [r.tabId, r.sameTab])).toEqual([['other', false]]);
        expect(remove).toContain(REC_PREFIX + 'other');
    });

    it('a held lock still counts as alive, however old the beat', () => {
        put(rec({ beat: NOW - 2 * BEAT_ALIVE_MS }));
        expect(scan({ heldLocks: new Set(['ziya-flight:other']) }).reports).toEqual([]);
    });

    it('this tab\'s own previous session is reported at once (a reload after a crash)', () => {
        put(rec({ tabId: 'me', beat: NOW - 5000 }));
        expect(scan().reports.map(r => [r.tabId, r.sameTab])).toEqual([['me', true]]);
    });
});

describe('a page load', () => {
    const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
    const load = async () => {
        let mod: any;
        jest.isolateModules(() => { mod = require(MODULE); });
        mod.startFlightRecorder();
        await flush();
        return mod;
    };
    let posts: Array<{ init: any; answer: () => void }>;

    beforeEach(() => {
        jest.useFakeTimers();
        localStorage.clear();
        sessionStorage.clear();
        (performance as any).memory = { usedJSHeapSize: 500 * 1048576, jsHeapSizeLimit: 4096 * 1048576 };
        posts = [];
        (global as any).fetch = jest.fn((url: string, init?: any) => {
            if (url === '/api/config') return Promise.resolve({ ok: true, json: async () => ({ flightRecorder: true }) });
            if (url === '/api/debug/client-death') {
                return new Promise(resolve => posts.push({ init, answer: () => resolve({}) }));
            }
            return Promise.resolve({});
        });
        jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    });
    afterEach(() => {
        jest.clearAllTimers();
        jest.useRealTimers();
        jest.restoreAllMocks();
        delete (performance as any).memory;
    });

    it('posts every report, one at a time and without keepalive', async () => {
        // Two other tabs that stopped long ago (jsdom has no Web Locks, so
        // they are judged by staleness).
        const old = Date.now() - 30 * 60_000;
        for (const tabId of ['dead-a', 'dead-b']) {
            localStorage.setItem(REC_PREFIX + tabId, JSON.stringify(rec({ tabId, beat: old })));
        }
        await load();
        expect(posts).toHaveLength(1);                       // the second waits for the first
        expect(posts[0].init.keepalive).toBeUndefined();
        posts[0].answer();
        await flush();
        expect(posts).toHaveLength(2);
        expect(posts[1].init.keepalive).toBeUndefined();
        const tabs = posts.map(p => JSON.parse(p.init.body).tabId).sort();
        expect(tabs).toEqual(['dead-a', 'dead-b']);
    });

    it('a tab whose timers are throttled still writes its beat on each tick', async () => {
        await load();
        const key = Object.keys(localStorage).find(k => k.startsWith(REC_PREFIX))!;
        const stored = () => JSON.parse(localStorage.getItem(key)!) as FlightRecord;
        jest.advanceTimersByTime(FINE_MS);                   // first tick: sampled, not yet written
        expect(stored().fine).toHaveLength(0);
        // The browser holds the next tick back for a minute.
        jest.setSystemTime(Date.now() + 60_000);
        jest.advanceTimersByTime(FINE_MS);
        expect(stored().fine).toHaveLength(2);               // written on the second tick, not the third
        expect(Date.now() - stored().beat).toBeLessThan(FINE_MS);
    });
});
