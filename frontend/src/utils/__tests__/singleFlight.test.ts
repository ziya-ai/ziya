/**
 * singleFlight: one run at a time, and one trailing run for calls made
 * meanwhile.  Used for a run tile's snapshot request, where each event of a
 * burst used to start its own request for the whole run record.
 */
import { singleFlight } from '../singleFlight';

function deferredFn() {
    const pending: Array<() => void> = [];
    let calls = 0;
    const fn = () => new Promise<void>(resolve => { calls++; pending.push(resolve); });
    return { fn, finishOne: () => pending.shift()!(), calls: () => calls, pending: () => pending.length };
}
const tick = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); };

describe('singleFlight', () => {
    it('calls made while one is running share a single trailing run', async () => {
        const d = deferredFn();
        const run = singleFlight(d.fn);
        const first = run();
        const others = [run(), run(), run(), run()];
        expect(d.calls()).toBe(1);                       // not five at once
        d.finishOne();
        await tick();
        expect(d.calls()).toBe(2);                       // one more, for the four
        let done = false;
        void Promise.all([first, ...others]).then(() => { done = true; });
        await tick();
        expect(done).toBe(false);                        // callers wait for the trailing run
        d.finishOne();
        await tick();
        expect(done).toBe(true);
        expect(d.calls()).toBe(2);
    });

    it('a call after everything finished starts a new run', async () => {
        const d = deferredFn();
        const run = singleFlight(d.fn);
        const a = run();
        d.finishOne();
        await a;
        const b = run();
        expect(d.calls()).toBe(2);
        d.finishOne();
        await b;
        expect(d.pending()).toBe(0);
    });

    it('a failed run does not block the next one', async () => {
        let n = 0;
        const run = singleFlight(async () => { n++; if (n === 1) throw new Error('boom'); });
        await expect(run()).rejects.toThrow('boom');
        await run();
        expect(n).toBe(2);
    });
});
