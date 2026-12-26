/**
 * @jest-environment jsdom
 *
 * The Find view is a renderer over ``find``/``install`` (design/capabilities-hub.md,
 * slice 8b).  It makes no network call; the home panels and the per-source
 * columns are exactly what the model returned; browse is a query, never a shelf.
 */
import React from 'react';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { BenchActionsProvider } from '../BenchActions';
import { BenchFind, DEBOUNCE_MS } from '../BenchFind';
import { BenchPanel } from '../BenchPanel';
import type { FindHit, FindHome, FindResults } from '../../../hooks/useBench';
import { REGISTRY_OFF_KEY } from '../../../utils/registrySelection';
import { mk } from '../benchTestUtils';

const hit = (source: string, id: string, over: Partial<FindHit> = {}): FindHit =>
    ({ source, id, name: id, description: `${id} does things`, installed: false, missing_requires: [], ...over });

const HOME: FindHome = {
    needs: [{ key: 'skill:beta', name: 'beta', missing: ['mcp:slack'] }],
    updates: [{ key: 'skill:alpha', name: 'alpha', source: 'local', id: 'alpha',
                installed_version: 'aaaa1111bbbb2222', current_version: 'cccc3333dddd4444' }],
    pairs_with: [hit('local', 'gamma', { requires: ['mcp:jira'] })],
};
const RESULTS: FindResults = { q: 'jira', per_source: [
    { source: 'local', name: 'Local', kind: 'folder', total: 1, hits: [hit('local', 'jira-notes')] },
    { source: 'pkg', name: 'Packages', kind: 'pkg', total: 1451,
      hits: [hit('pkg', 'SetA', { support_level: 'Recommended', matched: ['jira-search', 'jira-write'], installed: true }),
             hit('pkg', 'SetB', { missing_requires: ['mcp:jira-mcp'] })] },
    { source: 'mcp-servers', name: 'MCP registry', kind: 'mcp', total: 3,
      registries: [{ id: 'amazon-internal', name: 'Amazon', selected: true },
                   { id: 'awesome-lists', name: 'Awesome lists', selected: false }],
      hits: [hit('mcp-servers', 'svc-1', { name: 'jira-mcp', matched: ['search_issues'], provider: 'amazon-internal',
                                              tags: ['issues', 'tracker'] })] },
    { source: 'dead', name: 'Dead', kind: 'git', total: null, hits: [], error: 'down' },
] };

function setup(over: { install?: jest.Mock; installServer?: jest.Mock; actions?: { openRegistry?: () => void } } = {}) {
    const find = jest.fn(async (q: string) => (q ? RESULTS : HOME));
    const ui = <BenchFind model={{ find, install: over.install, installServer: over.installServer, lens: 'project' }} />;
    render(over.actions ? <BenchActionsProvider actions={over.actions}>{ui}</BenchActionsProvider> : ui);
    return { find };
}
const type = async (q: string) => {
    fireEvent.change(screen.getByTestId('find-input'), { target: { value: q } });
    return screen.findByTestId('find-columns', {}, { timeout: DEBOUNCE_MS + 1000 });
};

let fetchSpy: jest.Mock;
beforeEach(() => { fetchSpy = jest.fn(); (global as any).fetch = fetchSpy; localStorage.clear(); });

describe('home: only what this bench implies', () => {
    it('renders needs / updates / pairs-with from find("") with zero network', async () => {
        const { find } = setup();
        expect(await screen.findByTestId('find-home')).toBeInTheDocument();
        expect(find).toHaveBeenCalledWith('', 8);
        expect(screen.getByTestId('find-needs')).toHaveTextContent('beta');
        expect(screen.getByTestId('find-needs')).toHaveTextContent('mcp:slack');
        expect(screen.getByTestId('find-updates')).toHaveTextContent('alpha');
        expect(screen.getByTestId('find-pairs')).toHaveTextContent('gamma');
        expect(screen.queryByTestId('find-columns')).toBeNull();
        expect(fetchSpy).not.toHaveBeenCalled();
    });
    it('an empty home says so rather than listing a catalog', async () => {
        const find = jest.fn(async () => ({ needs: [], updates: [], pairs_with: [] }));
        render(<BenchFind model={{ find, lens: 'user' }} />);
        expect(await screen.findByTestId('find-home-empty')).toBeInTheDocument();
        expect(find).toHaveBeenCalledTimes(1);
    });
    it('a missing server in "needs" becomes the query', async () => {
        const { find } = setup();
        await screen.findByTestId('find-home');
        fireEvent.click(within(screen.getByTestId('find-needs')).getByText('mcp:slack'));
        expect(screen.getByTestId('find-input')).toHaveValue('slack');
        await waitFor(() => expect(find).toHaveBeenCalledWith('slack', 8), { timeout: DEBOUNCE_MS + 1000 });
    });
    it('update calls install with a null placement (the pin is kept by name)', async () => {
        const install = jest.fn(async () => ({}));
        setup({ install });
        await screen.findByTestId('find-updates');
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Update alpha' })); });
        expect(install).toHaveBeenCalledWith('local', 'alpha', null);
        expect(screen.getByRole('status')).toHaveTextContent('alpha updated');
    });
});

describe('query: per-source columns', () => {
    it('one column per source with hits, totals, more, errors -- and no fetch', async () => {
        const { find } = setup();
        await screen.findByTestId('find-home');
        await type('jira');
        expect(find).toHaveBeenLastCalledWith('jira', 8);
        expect(screen.getAllByTestId(/^find-col-/).filter(e => e.tagName === 'SECTION')).toHaveLength(4);
        const pkg = screen.getByTestId('find-col-pkg');
        expect(within(pkg).getByTestId('hit-pkg:SetA')).toHaveTextContent('jira-search, jira-write');
        expect(within(pkg).getByTestId('hit-installed-SetA')).toBeInTheDocument();
        expect(within(pkg).getByTestId('hit-support')).toHaveTextContent('Recommended');
        expect(within(pkg).getByTestId('hit-needs-SetB')).toHaveTextContent('needs mcp:jira-mcp');
        expect(within(pkg).getByTestId('find-more-pkg')).toHaveTextContent('+1449 more');
        expect(screen.getByTestId('find-col-dead')).toHaveTextContent('unavailable: down');
        expect(fetchSpy).not.toHaveBeenCalled();
    });
    it('install buttons call install(source, id, state) and skip installed hits', async () => {
        const install = jest.fn(async () => ({}));
        setup({ install });
        await screen.findByTestId('find-home');
        await type('jira');
        expect(screen.queryByRole('button', { name: 'Install SetA on hand' })).toBeNull();     // already installed
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Install SetB within reach' })); });
        expect(install).toHaveBeenCalledWith('pkg', 'SetB', 'ondemand');
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Install jira-notes on hand' })); });
        expect(install).toHaveBeenCalledWith('local', 'jira-notes', 'always');
        expect(screen.getByRole('status')).toHaveTextContent('jira-notes installed → on hand');
    });
    it('a 409 from install is phrased, not swallowed', async () => {
        const install = jest.fn(async () => { throw Object.assign(new Error('x'), { reason: 'environment_not_placeable' }); });
        setup({ install });
        await screen.findByTestId('find-home');
        await type('jira');
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Install SetB within reach' })); });
        expect(screen.getByRole('status')).toHaveTextContent('part of the environment');
    });
    it('MCP hits link to the registry and never offer a local install', async () => {
        const openRegistry = jest.fn();
        setup({ install: jest.fn(), actions: { openRegistry } });
        await screen.findByTestId('find-home');
        await type('jira');
        const mcp = screen.getByTestId('find-col-mcp-servers');
        expect(within(mcp).queryByRole('button', { name: /Install/ })).toBeNull();
        expect(within(mcp).getByTestId('hit-provider-svc-1')).toHaveTextContent('amazon-internal');
        expect(screen.queryByTestId('hit-provider-SetA')).toBeNull();     // skill hits name no registry
        fireEvent.click(within(mcp).getByTestId('find-open-registry'));
        expect(openRegistry).toHaveBeenCalledTimes(1);
    });
    it('without registry actions the MCP column has no link', async () => {
        setup();
        await screen.findByTestId('find-home');
        await type('jira');
        expect(screen.queryByTestId('find-open-registry')).toBeNull();
    });
});

describe('MCP registries: shown on hits, selectable, shared with the registry panel', () => {
    it('a hit shows its tags, and the column shows every registry with its state', async () => {
        setup();
        await screen.findByTestId('find-home');
        await type('jira');
        expect(screen.getByTestId('hit-tags-svc-1')).toHaveTextContent('issues');
        expect(screen.getByTestId('hit-tags-svc-1')).toHaveTextContent('tracker');
        expect(screen.queryByTestId('hit-tags-SetA')).toBeNull();
        expect(screen.getByTestId('find-registry-amazon-internal')).toHaveAttribute('aria-checked', 'true');
        expect(screen.getByTestId('find-registry-awesome-lists')).toHaveAttribute('aria-checked', 'false');
        expect(within(screen.getByTestId('find-col-pkg')).queryByTestId('find-registries')).toBeNull();
    });
    it('switching a registry off asks again without it and remembers the choice', async () => {
        const { find } = setup();
        await screen.findByTestId('find-home');
        await type('jira');
        expect(find).toHaveBeenLastCalledWith('jira', 8);                 // nothing off yet
        fireEvent.click(screen.getByTestId('find-registry-amazon-internal'));
        await waitFor(() => expect(find).toHaveBeenLastCalledWith('jira', 8, ['amazon-internal']));
        expect(JSON.parse(localStorage.getItem(REGISTRY_OFF_KEY)!)).toEqual(['amazon-internal']);
        fireEvent.click(screen.getByTestId('find-registry-amazon-internal'));
        await waitFor(() => expect(find).toHaveBeenLastCalledWith('jira', 8));
        expect(localStorage.getItem(REGISTRY_OFF_KEY)).toBeNull();
    });
    it('a choice made in the registry panel is used by the first query', async () => {
        localStorage.setItem(REGISTRY_OFF_KEY, JSON.stringify(['awesome-lists']));
        const { find } = setup();
        await screen.findByTestId('find-home');
        await type('jira');
        expect(find).toHaveBeenLastCalledWith('jira', 8, ['awesome-lists']);
    });
});

describe('MCP hits install directly', () => {
    it('the button calls installServer(id, registry), reports it and asks again', async () => {
        const installServer = jest.fn(async () => ({ server_name: 'jira_mcp', warnings: [] }));
        const openRegistry = jest.fn();
        const { find } = setup({ installServer, actions: { openRegistry } });
        await screen.findByTestId('find-home');
        await type('jira');
        const asked = find.mock.calls.length;
        const mcp = screen.getByTestId('find-col-mcp-servers');
        expect(within(mcp).queryByText('open registry ▸')).toBeNull();      // the button replaces the per-row link
        await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Install jira-mcp' })); });
        expect(installServer).toHaveBeenCalledWith('svc-1', 'amazon-internal');
        expect(screen.getByRole('status')).toHaveTextContent('jira_mcp installed');
        await waitFor(() => expect(find.mock.calls.length).toBeGreaterThan(asked));
        expect(fetchSpy).not.toHaveBeenCalled();
    });
    it('a failed install shows the installer\'s message', async () => {
        const installServer = jest.fn(async () => { throw new Error('access denied on version set'); });
        setup({ installServer });
        await screen.findByTestId('find-home');
        await type('jira');
        await act(async () => { fireEvent.click(screen.getByTestId('hit-install-svc-1')); });
        expect(screen.getByRole('status')).toHaveTextContent('Could not install jira-mcp: access denied on version set');
    });
    it('without installServer the row keeps the registry link and offers no install', async () => {
        setup({ actions: { openRegistry: jest.fn() } });
        await screen.findByTestId('find-home');
        await type('jira');
        expect(screen.queryByTestId('hit-install-svc-1')).toBeNull();
        expect(within(screen.getByTestId('find-col-mcp-servers')).getByText('open registry ▸')).toBeInTheDocument();
    });
});

describe('BenchPanel arrange/find toggle', () => {
    const panel = (find?: jest.Mock) => ({
        ready: true, error: null, items: [mk('skill:Concise', { project: 'always', def: 'off' })], dropped: [],
        weight: { always: 10, ondemand: 0, environment: 0 }, deltas: { conversation: 0, project: 1, user: 0 },
        lenses: ['project', 'user'] as const, lens: 'project' as const, setLens: () => {}, place: async () => {}, find,
    });
    it('toggle appears only when the model can find; find hides the board, arrange restores it', async () => {
        const { unmount } = render(<BenchPanel bench={panel() as any} />);
        expect(screen.queryByTestId('mode-find')).toBeNull();
        unmount();
        const find = jest.fn(async () => ({ needs: [], updates: [], pairs_with: [] }));
        render(<BenchActionsProvider actions={{ openRegistry: () => {} }}><BenchPanel bench={panel(find) as any} /></BenchActionsProvider>);
        expect(screen.getByTestId('bench-board')).toBeInTheDocument();
        expect(screen.getByTestId('bench-find-more')).toBeInTheDocument();
        expect(find).not.toHaveBeenCalled();                          // arrange mode asks nothing
        fireEvent.click(screen.getByTestId('mode-find'));
        expect(await screen.findByTestId('bench-find')).toBeInTheDocument();
        expect(screen.queryByTestId('bench-board')).toBeNull();
        expect(screen.queryByTestId('bench-find-more')).toBeNull();   // the MCP column carries the registry link
        fireEvent.click(screen.getByTestId('mode-arrange'));
        expect(screen.getByTestId('bench-board')).toBeInTheDocument();
    });
});

/**
 * Reported 2026-12-25: Find was slow to show anything and gave no sign it was
 * searching.  Measured: the MCP column answers in 0.16 s, the package source
 * in 2.5 to 19 s, and the one request returned only when both had.
 *
 * Hops: key press -> indicator (at once) -> findSources -> a column per
 * source -> find(q, n, off, source) per source -> that column filled.
 */
describe('each source is asked on its own', () => {
    type Ask = { q: string; source: string; resolve: (r: unknown) => void; reject: (e: unknown) => void };
    function progressive() {
        const asks: Ask[] = [];
        const find = jest.fn((q: string, _n?: number, _off?: string[], source?: string) => (!q
            ? Promise.resolve(HOME as any)
            : new Promise<any>((resolve, reject) => { asks.push({ q, source: source ?? '', resolve, reject }); })));
        const findSources = jest.fn(async () => [
            { id: 'local', name: 'Local', kind: 'folder' }, { id: 'pkg', name: 'Packages', kind: 'pkg' }]);
        render(<BenchFind model={{ find, findSources, lens: 'project' }} />);
        const ask = (q: string, source: string) => asks.find(a => a.q === q && a.source === source)!;
        const answer = async (q: string, source: string, r: unknown) => { await act(async () => { ask(q, source).resolve(r); }); };
        const asked = (q: string) => waitFor(() => expect(asks.filter(a => a.q === q)).toHaveLength(3),
                                             { timeout: DEBOUNCE_MS + 1000 });
        return { find, findSources, asks, ask, answer, asked };
    }
    const only = (source: string, q = 'jira') => ({ q, per_source: RESULTS.per_source.filter(c => c.source === source) });

    it('says it is searching as soon as a key is pressed, before anything is asked', async () => {
        const { find } = progressive();
        await screen.findByTestId('find-home');
        await waitFor(() => expect(screen.queryByTestId('find-loading')).toBeNull());      // home has answered
        expect(screen.getByTestId('find-progress')).toHaveAttribute('data-active', 'false');
        fireEvent.change(screen.getByTestId('find-input'), { target: { value: 'jira' } });
        expect(screen.getByTestId('find-loading')).toHaveTextContent('searching');
        expect(screen.getByTestId('find-progress')).toHaveAttribute('data-active', 'true');
        expect(screen.getByTestId('find-home')).toHaveAttribute('data-stale', 'true');     // the old answer is dimmed
        expect(find).toHaveBeenCalledTimes(1);                                              // only the home ask so far
    });

    it('a column appears for every source at once and fills when its source answers', async () => {
        const { find, answer, asked } = progressive();
        await type('jira');                                    // the columns are there with no answer yet
        await asked('jira');
        for (const s of ['local', 'pkg', 'mcp-servers']) {
            expect(find).toHaveBeenCalledWith('jira', 8, undefined, s);
            expect(screen.getByTestId(`find-col-pending-${s}`)).toHaveTextContent('searching');
            expect(screen.getByTestId(`find-col-${s}`)).toHaveAttribute('aria-busy', 'true');
        }
        expect(screen.queryByText('no match')).toBeNull();     // not yet known
        await answer('jira', 'mcp-servers', only('mcp-servers'));
        expect(screen.getByTestId('hit-mcp-servers:svc-1')).toBeInTheDocument();           // shown while the others wait
        expect(screen.queryByTestId('find-col-pending-mcp-servers')).toBeNull();
        expect(screen.getByTestId('find-col-pending-pkg')).toBeInTheDocument();
        expect(screen.getByTestId('find-loading')).toHaveTextContent('1 of 3 sources answered');
        await answer('jira', 'local', only('local'));
        await answer('jira', 'pkg', only('pkg'));
        expect(screen.getByTestId('hit-pkg:SetA')).toBeInTheDocument();
        expect(screen.queryByTestId('find-loading')).toBeNull();
        expect(screen.getByTestId('find-progress')).toHaveAttribute('data-active', 'false');
    });

    it('a source that fails says so in its own column; one that is unavailable loses its column', async () => {
        const { ask, answer, asked } = progressive();
        await type('jira');
        await asked('jira');
        await act(async () => { ask('jira', 'pkg').reject(new Error('boom')); });
        expect(within(screen.getByTestId('find-col-pkg')).getByRole('alert')).toHaveTextContent('unavailable: boom');
        await answer('jira', 'mcp-servers', { q: 'jira', per_source: [] });
        expect(screen.queryByTestId('find-col-mcp-servers')).toBeNull();
        await answer('jira', 'local', only('local'));
        expect(screen.getByTestId('hit-local:jira-notes')).toBeInTheDocument();
        expect(screen.queryByTestId('find-loading')).toBeNull();
    });

    it('keeps the last hits, dimmed, until the next answer, and drops a late answer to an earlier query', async () => {
        const { answer, asked, findSources } = progressive();
        await type('jira');
        await asked('jira');
        await answer('jira', 'local', only('local'));
        expect(screen.getByTestId('find-col-hits-local')).toHaveAttribute('data-stale', 'false');
        fireEvent.change(screen.getByTestId('find-input'), { target: { value: 'quip' } });
        await asked('quip');
        expect(screen.getByTestId('hit-local:jira-notes')).toBeInTheDocument();
        expect(screen.getByTestId('find-col-hits-local')).toHaveAttribute('data-stale', 'true');
        await answer('jira', 'pkg', only('pkg'));                                // late: for the query before
        expect(screen.queryByTestId('hit-pkg:SetA')).toBeNull();
        expect(screen.getByTestId('find-col-pending-pkg')).toBeInTheDocument();
        await answer('quip', 'local', { q: 'quip', per_source: [{ source: 'local', name: 'Local', kind: 'folder', total: 0, hits: [] }] });
        expect(screen.queryByTestId('hit-local:jira-notes')).toBeNull();
        expect(within(screen.getByTestId('find-col-local')).getByText('no match')).toBeInTheDocument();
        expect(findSources).toHaveBeenCalledTimes(1);                            // the source list is asked for once
    });

    it('falls back to one request when the source list cannot be had', async () => {
        const find = jest.fn(async (q: string) => (q ? RESULTS : HOME));
        const findSources = jest.fn(async () => { throw new Error('down'); });
        render(<BenchFind model={{ find, findSources, lens: 'project' }} />);
        await type('jira');
        await waitFor(() => expect(screen.getByTestId('hit-local:jira-notes')).toBeInTheDocument());
        expect(find).toHaveBeenCalledWith('jira', 8);
    });

    it('the panel hands the hook\'s findSources to the view, and the hook asks the API for one source', () => {
        const fs = require('fs'); const path = require('path');
        const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', '..', ...p), 'utf8');
        expect(read('components', 'Bench', 'BenchPanel.tsx')).toContain('findSources: bench.findSources');
        const hook = read('hooks', 'useBench.ts');
        expect(hook).toContain('fetchBenchFind(projectId, q, n, registriesOff, source)');
        expect(hook).toContain('fetchBenchSources(projectId)');
        expect(hook).toMatch(/\n\s+findSources,\n/);                            // returned from the hook
        expect(read('apis', 'benchApi.ts')).toContain('`&source=${encodeURIComponent(source)}`');
    });
});

// Reported 2026-12-25: the source headings looked like results (a kind mark
// and a bold name, as every hit has), so they read as things to pick.
describe('a source heading is a heading, not a result', () => {
    it('each column has one heading, styled apart from the hits, and no hit is one', async () => {
        setup();
        await type('jira');
        const heads = screen.getAllByRole('heading');
        expect(heads.map(h => h.getAttribute('data-testid')))
            .toEqual(['find-col-head-local', 'find-col-head-pkg', 'find-col-head-mcp-servers', 'find-col-head-dead']);
        const head = screen.getByTestId('find-col-head-pkg');
        expect(head).toHaveTextContent('Packages');
        expect(head.style.background).not.toBe('');
        // The rule under it is a var() border, which jsdom's style parser drops; the gap is checked instead.
        expect(head.style.marginBottom).not.toBe('');
        const name = within(head).getByText('Packages');
        expect(name.style.textTransform).toBe('uppercase');
        // Control: a hit's name is bold and not a heading.
        const hitEl = screen.getByTestId('hit-pkg:SetA');
        expect(within(hitEl).queryByRole('heading')).toBeNull();
        expect(within(hitEl).getByText('SetA').style.textTransform).toBe('');
        expect(head).not.toContainElement(hitEl);
        // Nothing in a heading can be pressed.
        expect(within(head).queryByRole('button')).toBeNull();
    });
});

// Reported 2026-12-25: a skill install showed nothing until it returned (and
// a second click started a second one); a server install changed one word.
describe('an install says what it is doing while it runs', () => {
    const deferred = () => {
        let resolve!: (v: unknown) => void; let reject!: (e: unknown) => void;
        const promise = new Promise<unknown>((res, rej) => { resolve = res; reject = rej; });
        return { promise, resolve, reject };
    };

    it('a skill install names the item and source, marks its row, and blocks a second install', async () => {
        const d = deferred();
        const install = jest.fn(() => d.promise);
        setup({ install });
        await type('jira');
        expect(screen.queryByTestId('find-installing')).toBeNull();
        fireEvent.click(screen.getByRole('button', { name: 'Install jira-notes on hand' }));
        const strip = screen.getByTestId('find-installing');
        expect(strip).toHaveTextContent('Installing jira-notes from Local');
        expect(strip).toHaveTextContent("this project's skills");                       // where it lands
        expect(screen.getByTestId('hit-installing-jira-notes')).toHaveTextContent('installing');
        expect(screen.queryByRole('button', { name: 'Install jira-notes on hand' })).toBeNull();
        // Another row cannot start one meanwhile.
        const other = screen.getByRole('button', { name: 'Install SetB within reach' });
        expect(other).toBeDisabled();
        fireEvent.click(other);
        expect(install).toHaveBeenCalledTimes(1);
        await act(async () => { d.resolve({}); });
        expect(screen.queryByTestId('find-installing')).toBeNull();
        expect(screen.queryByTestId('hit-installing-jira-notes')).toBeNull();
        expect(screen.getByRole('status')).toHaveAttribute('data-outcome', 'ok');
        expect(screen.getByRole('status')).toHaveTextContent('jira-notes installed → on hand');
    });

    it('a failed install ends the indicator and is marked as a failure', async () => {
        const d = deferred();
        setup({ install: jest.fn(() => d.promise) });
        await type('jira');
        fireEvent.click(screen.getByRole('button', { name: 'Install jira-notes on hand' }));
        expect(screen.getByTestId('find-installing')).toBeInTheDocument();
        await act(async () => { d.reject(new Error('bench install failed: 500')); });
        expect(screen.queryByTestId('find-installing')).toBeNull();
        expect(screen.getByRole('status')).toHaveAttribute('data-outcome', 'failed');
        expect(screen.getByRole('status')).toHaveTextContent('Could not install jira-notes: bench install failed: 500');
        expect(screen.getByRole('button', { name: 'Install jira-notes on hand' })).toBeEnabled();   // can be tried again
    });

    it('a server install and an update say so too', async () => {
        const d = deferred();
        const installServer = jest.fn(() => d.promise as any);
        setup({ installServer });
        await type('jira');
        fireEvent.click(screen.getByTestId('hit-install-svc-1'));
        expect(screen.getByTestId('find-installing')).toHaveTextContent('Installing jira-mcp from MCP registry');
        expect(screen.getByTestId('hit-install-svc-1')).toHaveTextContent('installing…');
        await act(async () => { d.resolve({ server_name: 'jira_mcp', warnings: [] }); });
        expect(screen.queryByTestId('find-installing')).toBeNull();
    });

    it('an update reads as an update', async () => {
        const d = deferred();
        setup({ install: jest.fn(() => d.promise) });
        await screen.findByTestId('find-updates');
        fireEvent.click(screen.getByRole('button', { name: 'Update alpha' }));
        expect(screen.getByTestId('find-installing')).toHaveTextContent('Updating alpha from local');
        expect(screen.getByRole('button', { name: 'Update alpha' })).toHaveTextContent('updating…');
        await act(async () => { d.resolve({}); });
        expect(screen.getByRole('status')).toHaveTextContent('alpha updated');
    });
});
