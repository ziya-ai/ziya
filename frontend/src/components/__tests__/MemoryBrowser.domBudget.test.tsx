/**
 * DOM cost of the Memory Browser's Explorer tab as the store grows.
 *
 * A flight-recorder death report (RENDERER_DEATH, 2026-12-10) showed one tab
 * go from 5.8k to 287k DOM nodes and 0.9 to 3.4 GB of heap in a single 9 s
 * task while the user was browsing a large memory store.  Each Explorer card
 * is ~25 elements (measured here), and the tab mounted one card per memory,
 * so a store of ~11k memories accounts for the whole jump.  The Explorer now
 * mounts EXPLORER_PAGE cards and adds more on request.
 */
import React from 'react';
import { render, fireEvent, act, screen } from '@testing-library/react';

jest.mock('../../context/ThemeContext', () => ({ useTheme: () => ({ isDarkMode: false }) }));

const mem = (i: number) => ({
    id: `m_${i}`, content: `memory number ${i} with some ordinary text in it`,
    layer: 'domain_context', tags: ['alpha', 'beta', 'gamma'], learned_from: 'conversation',
    created: '2026-12-01T00:00:00Z', last_accessed: '2026-12-01T00:00:00Z',
    status: 'active', importance: 0.5, retrieval_loaded_count: 4, retrieval_used_count: 2,
});

const mockStore: { memories: ReturnType<typeof mem>[] } = { memories: [] };

jest.mock('../../api/memoryApi', () => {
    const actual = jest.requireActual('../../api/memoryApi');
    return {
        ...actual,
        getMemoryStatus: async () => ({ total: mockStore.memories.length, by_layer: {} }),
        getAllMemories: async () => mockStore.memories,
        getProposals: async () => [],
        getMindMap: async () => [],
        getReview: async () => ({ stale: [], oversized_nodes: [], orphans: [] }),
        hydrateReview: (r: unknown) => r,
        getOrganizeHistory: async () => [],
        getMemoryPause: async () => ({ paused: false, record: null }),
    };
});

// eslint-disable-next-line import/first
import MemoryBrowser, { EXPLORER_PAGE } from '../MemoryBrowser';

const flush = () => act(async () => { await new Promise(r => setTimeout(r, 0)); });
const nodes = () => document.getElementsByTagName('*').length;
// Scoped to the active pane: the Dashboard (kept mounted by antd Tabs) lists
// the top five memories too.
const cards = () => Array.from(document.querySelectorAll('.ant-tabs-tabpane-active div'))
    .filter(d => /^memory number \d+ /.test(d.textContent || '') && d.children.length === 0).length;

async function openExplorer(n: number) {
    mockStore.memories = Array.from({ length: n }, (_, i) => mem(i));
    const view = render(<MemoryBrowser visible onClose={() => {}} />);
    await flush();
    const before = nodes();
    fireEvent.click(await screen.findByText(new RegExp(`Explorer \\(${n}\\)`)));
    await flush();
    return { view, added: nodes() - before };
}

it('a small store shows every memory and no Show more button', async () => {
    const { view } = await openExplorer(20);
    expect(cards()).toBe(20);
    expect(screen.queryByText(/Show \d+ more/)).toBeNull();
    view.unmount();
});

it('a large store mounts one page of cards, not one card per memory', async () => {
    const { view, added } = await openExplorer(2000);
    expect(cards()).toBe(EXPLORER_PAGE);
    // ~25 elements a card plus the filter bar; unbounded this was ~50k.
    expect(added).toBeLessThan(EXPLORER_PAGE * 40 + 1000);
    expect(screen.getByText(/Show \d+ more/).textContent).toContain(`${2000 - EXPLORER_PAGE} not shown`);

    fireEvent.click(screen.getByText(/Show \d+ more/));
    await flush();
    expect(cards()).toBe(2 * EXPLORER_PAGE);
    view.unmount();
// Mounting 100 and then 200 antd cards in jsdom takes about 5 s alone and
// longer beside other suites; the budget asserted here is DOM nodes.
}, 60_000);
