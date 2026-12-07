/**
 * A diagram render that outlasts its time limit is reported as slow and
 * still shown when it finishes (utils/slowRender.ts, D3Renderer).
 *
 * Reported 2026-12-06 with many turns running: every diagram failed with
 * "Plugin render timeout after 10s".  The render was waiting on a request
 * queued behind the browser's held connections; the timer dropped its
 * result, and the next trigger rendered the same diagram again.
 */
import * as fs from 'fs';
import * as path from 'path';

import { SLOW_RENDER, SlowRenderError, watchSlowRender } from '../slowRender';

const deferred = <T,>() => {
    let resolve!: (v: T) => void;
    let reject!: (e: unknown) => void;
    const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
    return { promise, resolve, reject };
};
const sleep = (ms: number) => new Promise<void>(r => setTimeout(r, ms));

describe('watchSlowRender', () => {
    it('a render inside the limit resolves and is never handed over', async () => {
        const onLate = jest.fn();
        const work = deferred<string>();
        const watched = watchSlowRender(work.promise, onLate, 40);
        work.resolve('svg');
        await expect(watched).resolves.toBe('svg');
        await sleep(60);
        expect(onLate).not.toHaveBeenCalled();
    });

    it('a render that fails inside the limit rejects with its own error', async () => {
        const onLate = jest.fn();
        const work = deferred<string>();
        const watched = watchSlowRender(work.promise, onLate, 40);
        work.reject(new Error('parse error'));
        await expect(watched).rejects.toThrow('parse error');
        expect(onLate).not.toHaveBeenCalled();
    });

    it('past the limit it rejects as a timeout and hands over the running render', async () => {
        const work = deferred<string>();
        let handed: Promise<string> | null = null;
        const watched = watchSlowRender(work.promise, late => { handed = late; }, 30);
        const error = await watched.then(() => null, e => e);
        expect(error).toBeInstanceOf(SlowRenderError);
        // D3Renderer's error branch recognises it by this word.
        expect(error.message).toMatch(/^Plugin render timeout after \d+s$/);
        expect(handed).toBe(work.promise);
        // The result is still deliverable: the caller's hand-over sees it.
        work.resolve('svg, late');
        await expect(handed).resolves.toBe('svg, late');
    });

    it('a late failure reaches the hand-over, not the caller a second time', async () => {
        const work = deferred<string>();
        const seen: string[] = [];
        const watched = watchSlowRender(work.promise, late => {
            late.then(() => seen.push('ok'), e => seen.push(e.message));
        }, 30);
        await expect(watched).rejects.toBeInstanceOf(SlowRenderError);
        work.reject(new Error('late boom'));
        await sleep(0);
        expect(seen).toEqual(['late boom']);
    });

    it('a hand-over that throws does not hide the timeout', async () => {
        const warn = jest.spyOn(console, 'warn').mockImplementation(() => { });
        const watched = watchSlowRender(new Promise<string>(() => { }), () => { throw new Error('x'); }, 20);
        await expect(watched).rejects.toBeInstanceOf(SlowRenderError);
        warn.mockRestore();
    });

    it('the default limit is the 10 s the old timer allowed', () => {
        expect(SLOW_RENDER.ms).toBe(10000);
    });
});

describe('D3Renderer keeps a slow render instead of dropping it', () => {
    const src = fs.readFileSync(
        path.resolve(__dirname, '..', '..', 'components', 'D3Renderer.tsx'), 'utf8');
    const at = src.indexOf('const renderPromise = watchSlowRender(work,');
    const handOver = src.slice(at, src.indexOf("console.info('🔧 D3RENDERER: Awaiting plugin render...')", at));

    it('plugin.render is watched, with no timer of its own', () => {
        expect(at).toBeGreaterThan(-1);
        expect(src).toMatch(/import \{ SLOW_RENDER, watchSlowRender \} from '\.\.\/utils\/slowRender';/);
        expect(src.split('currentPlugin.render(').length - 1).toBe(1);
        expect(src).not.toContain("'Plugin render timeout after 10s')), 10000");
        expect(src).toContain("errorMessage.includes('timeout')");
    });

    it('the late result is put in the live container and the error cleared', () => {
        expect(handOver).toContain('lateRenderRef.current = entry');
        expect(handOver).toContain('container.appendChild(tempContainer)');
        expect(handOver).toContain('setRenderError(null)');
        expect(handOver).toContain('hasSuccessfulRenderRef.current = true');
        // Only the render that is still the current one, in a mounted component.
        expect(handOver).toContain('if (lateRenderRef.current !== entry) return;');
        expect(handOver).toContain('!mounted.current || hasSuccessfulRenderRef.current');
    });

    it('the same spec is not rendered again while the slow render is running', () => {
        const gate = src.indexOf('lateRenderRef.current?.key === cacheKey && !forceRender');
        expect(gate).toBeGreaterThan(-1);
        // Before any plugin work is started.
        expect(gate).toBeLessThan(src.indexOf('loadedPlugin = await Promise.race(['));
        // The Retry button starts over on purpose.
        expect(src).toMatch(/retryButton\.onclick = \(\) => \{\s*lateRenderRef\.current = null;\s*initializeVisualization\(\);/);
    });
});
