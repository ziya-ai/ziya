/**
 * scripts/mem_probe/console_heap_probe.js is pasted into a browser console to
 * find which React state holds a large heap.  It reads React's fiber tree
 * through internals, so a React upgrade can break it silently: these run the
 * real script against a real mounted tree.
 */
import React, { createContext, useRef, useState } from 'react';
import { render, waitFor } from '@testing-library/react';
import * as fs from 'fs';
import * as path from 'path';

const SRC = fs.readFileSync(
    path.join(__dirname, '..', '..', '..', '..', 'scripts', 'mem_probe', 'console_heap_probe.js'), 'utf8');

const BIG = 'x'.repeat(300_000);
const convs = [
    { id: 'aaaaaaaa-1', title: 'big one', messages: [{ content: BIG }, { content: 'b' }, { content: 'c', images: [{ data: 'i' }] }] },
    { id: 'bbbbbbbb-2', title: 'shell', _isShell: true, messages: [{ content: 'first' }, { content: 'last' }] },
];
const Ctx = createContext<any>(null);

const App = () => {
    const [conversations] = useState(convs);
    const cache = useRef(new Map([['k', 'y'.repeat(500_000)]]));
    return <Ctx.Provider value={{ conversations }}><span>{cache.current.size}</span></Ctx.Provider>;
};

const run = async () => {
    delete (window as any).__heapProbe;
    // eslint-disable-next-line no-eval
    (0, eval)(SRC);
    await waitFor(() => expect((window as any).__heapProbe).toBeDefined());
    return (window as any).__heapProbe;
};

describe('console heap probe', () => {
    beforeEach(() => {
        document.body.innerHTML = '<div id="root"></div>';
        jest.spyOn(console, 'log').mockImplementation(() => undefined);
    });
    afterEach(() => jest.restoreAllMocks());

    it('finds the conversation list and sizes each conversation', async () => {
        render(<App />, { container: document.getElementById('root')! });
        const out = await run();

        expect(out.conversations.count).toBe(2);
        expect(out.conversations.shells).toBe(1);
        expect(out.conversations.withFullMessages).toBe(1);
        const top = out.conversations.largest[0];
        expect(top.id).toBe('aaaaaaaa');
        expect(top.msgs).toBe(3);
        expect(top.images).toBe(1);
        expect(top.MB).toBeGreaterThan(0.28);
        expect(top.MB).toBeLessThan(0.31);
    });

    it('attributes held data to its owner once, including refs', async () => {
        render(<App />, { container: document.getElementById('root')! });
        const out = await run();

        // 300k string + 500k string = 0.76 MB, each counted once although the
        // list is reachable from both the hook and the context value (counting
        // it twice would give 1.0).
        expect(out.reactHeldMB).toBe(0.8);
        const labels = out.topHolders.map((r: any[]) => r[2]);
        expect(labels.some((l: string) => /hook0 Array\(2\) of \{id,title,messages\}/.test(l))).toBe(true);
        expect(labels.some((l: string) => /hook1 Map\(1\)/.test(l))).toBe(true);
    });
});
