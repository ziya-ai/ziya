/**
 * slowRender: a time limit on a diagram plugin's render that reports the
 * render as slow without throwing its result away.
 *
 * D3Renderer raced plugin.render against a 10 s timer and, when the timer
 * won, showed an error and dropped the render.  The render itself was not
 * stopped (a promise cannot be): it finished later into a container nobody
 * showed, and the next trigger started the same render again.  Reported
 * 2026-12-06 with many turns running: every diagram failed with "Plugin
 * render timeout after 10s" while requests to the server were waiting for a
 * free connection.  A plugin's render fetches its library chunk (and, for
 * some, data) on first use, and a queued request has no deadline of its own.
 *
 * watchSlowRender rejects at the limit as before, so the caller shows that
 * the diagram is late, and first hands the still-running render to `onLate`
 * so the caller can show it when it does finish.
 */
export const SLOW_RENDER = { ms: 10000 };

export class SlowRenderError extends Error {
    readonly isSlowRender = true;
    constructor(public readonly limitMs: number) {
        super(`Plugin render timeout after ${Math.round(limitMs / 1000)}s`);
        this.name = 'SlowRenderError';
        Object.setPrototypeOf(this, SlowRenderError.prototype);
    }
}

export function watchSlowRender<T>(
    work: Promise<T>, onLate: (work: Promise<T>) => void, limitMs: number = SLOW_RENDER.ms,
): Promise<T> {
    return new Promise<T>((resolve, reject) => {
        let late = false;
        const timer = setTimeout(() => {
            late = true;
            try { onLate(work); } catch (e) { console.warn('slow render hand-over threw:', e); }
            reject(new SlowRenderError(limitMs));
        }, limitMs);
        work.then(
            value => { if (!late) { clearTimeout(timer); resolve(value); } },
            error => { if (!late) { clearTimeout(timer); reject(error); } },
        );
    });
}
