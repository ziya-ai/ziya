/**
 * A mirror that is short of heap does not take over an orphaned turn.
 *
 * Death report of 2026-12-23 (build main.62c9acd4.js): a hidden tab at
 * 3.6 to 3.7 GB of a 4.2 GB heap limit was mirroring the turns of another
 * tab.  That tab went away, 52 of its turns were orphaned at once, and the
 * hidden tab took all of them over: turnAttach 66 -> 118, 17 MB of replayed
 * text in under three minutes.  It was dead at the next sample.
 *
 * Unit half: the heap reading and the decision.  Seam half: the watcher's
 * reclaim path reads both before it marks or attaches anything (the
 * behaviour is covered in chatTurnReattachWatcher.test.tsx).
 */
import * as fs from 'fs';
import * as path from 'path';
import * as reattach from '../chatTurnReattach';
import * as flight from '../flightRecorder';

const MB = 1048576;
const setMemory = (value: unknown) =>
    Object.defineProperty(performance, 'memory', { configurable: true, value });

afterEach(() => { delete (performance as any).memory; });

describe('heapSharePct', () => {
    const pct = () => (flight as any).heapSharePct() as number | null;

    it('is the used share of the limit, in percent', () => {
        setMemory({ usedJSHeapSize: 3737 * MB, jsHeapSizeLimit: 4192 * MB });
        expect(pct()).toBe(89);
        setMemory({ usedJSHeapSize: 1048 * MB, jsHeapSizeLimit: 4192 * MB });
        expect(pct()).toBe(25);
    });

    it('is null where the browser reports no heap figure', () => {
        expect(pct()).toBeNull();
        setMemory({ usedJSHeapSize: 100 * MB, jsHeapSizeLimit: 0 });
        expect(pct()).toBeNull();
    });
});

describe('orphanTakeoverAllowed', () => {
    const allowed = (p: number | null) => (reattach as any).orphanTakeoverAllowed(p) as boolean;
    const limit = (reattach as any).ORPHAN_TAKEOVER_MAX_HEAP_PCT as number;

    it('refuses at and above the limit, the reported 89% included', () => {
        expect(typeof limit).toBe('number');
        expect(allowed(limit)).toBe(false);
        expect(allowed(89)).toBe(false);
        expect(allowed(100)).toBe(false);
    });

    it('allows below the limit', () => {
        expect(allowed(limit - 1)).toBe(true);
        expect(allowed(0)).toBe(true);
    });

    it('allows when there is no reading, as before the guard existed', () => {
        expect(allowed(null)).toBe(true);
    });

    it('leaves room for a batch: 0.75 GB fits under a 4.2 GB limit at the threshold', () => {
        // 40 to 52 turns attached together cost up to 737 MB in the reports.
        expect((limit / 100) * 4192 + 750).toBeLessThan(4192);
    });
});

describe('the watcher consults the guard before it takes a turn over', () => {
    const src = fs.readFileSync(
        path.resolve(__dirname, '..', '..', 'components', 'ChatTurnReattachWatcher.tsx'), 'utf8');
    const start = src.indexOf('const reclaim = async (id: string) => {');
    const end = src.indexOf('const onOrphaned = (e: Event) => {');

    it('reclaim reads the heap and the decision ahead of the mark and the send', () => {
        expect(start).toBeGreaterThan(-1);
        expect(end).toBeGreaterThan(start);
        const body = src.slice(start, end);
        const guard = body.indexOf('orphanTakeoverAllowed(');
        expect(body).toContain('heapSharePct()');
        expect(guard).toBeGreaterThan(-1);
        expect(guard).toBeLessThan(body.indexOf('markRef.current.add(id)'));
        expect(guard).toBeLessThan(body.indexOf('await send('));
        expect(guard).toBeLessThan(body.indexOf('fetchChatTurnStatus(id)'));
    });

    it('a declined takeover is counted for the next death report', () => {
        expect(src.slice(start, end)).toContain("bumpFlightCounter('orphanDeclined')");
    });
});
