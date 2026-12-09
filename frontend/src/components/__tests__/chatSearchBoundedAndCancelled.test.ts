/**
 * @jest-environment jsdom
 *
 * Sidebar search: titles first, superseded requests cancelled, and nothing
 * unbounded held in the page.
 *
 * Report of 2026-12-08: the tab died during a search with the JS heap at
 * 3.4-3.6 GB of 4.2 GB.  A search fired 300 ms after a keystroke whatever
 * the query's length.  Against a 486 MB project the server answered "e"
 * with 730 MB of JSON after 34 s and "the" with 40 MB, and requests for the
 * earlier keystrokes were neither aborted in the browser nor stopped on the
 * server.  A request that passed the 25 s deadline fell back to the local
 * scan, which kept every matching message's whole body and one object per
 * occurrence.
 *
 * The transport tests call the real searchChats / timedFetchJson.  The
 * performSearch and local-scan tests are source-anchored: both live inside
 * modules that need the provider tree or IndexedDB to run.
 */
import * as fs from 'fs';
import * as path from 'path';
import { searchChats } from '../../api/conversationSyncApi';
import { timedFetchJson } from '../../api/timedFetch';
import { SEARCH_RESULT_LIMIT } from '../../utils/titleSearch';

const HIST = fs.readFileSync(path.join(__dirname, '..', 'MUIChatHistory.tsx'), 'utf8');
const DB = fs.readFileSync(path.join(__dirname, '..', '..', 'utils', 'db.ts'), 'utf8');
const PY = fs.readFileSync(
    path.join(__dirname, '..', '..', '..', '..', 'app', 'storage', 'chat_search.py'), 'utf8');

function slice(src: string, start: string, end: string): string {
    const s = src.indexOf(start);
    expect(s).toBeGreaterThan(-1);
    const e = src.indexOf(end, s + start.length);
    expect(e).toBeGreaterThan(s);
    return src.slice(s, e);
}

const origFetch = global.fetch;
afterEach(() => { global.fetch = origFetch; });

/** A fetch that settles only when its signal aborts, as a real one does. */
const hangingFetch = () => jest.fn((_url: string, init?: RequestInit) =>
    new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener('abort', () =>
            reject(new DOMException('The operation was aborted.', 'AbortError')));
    }));

const respondingFetch = (status: number, body: unknown = []) =>
    jest.fn((_url: string, _init?: RequestInit) => Promise.resolve({
        ok: status >= 200 && status < 300, status, statusText: '',
        json: () => Promise.resolve(body),
    } as unknown as Response));

const queryOf = (spy: jest.Mock): URLSearchParams => {
    const url = String(spy.mock.calls[0][0]);
    return new URLSearchParams(url.slice(url.indexOf('?') + 1));
};

describe('timedFetchJson', () => {
    it('aborts the request when the caller\'s signal aborts', async () => {
        const spy = hangingFetch();
        global.fetch = spy as any;
        const caller = new AbortController();
        const pending = timedFetchJson('/x', { signal: caller.signal }, 60_000, 't');
        caller.abort();
        await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
        // The signal fetch was given is the deadline's, and it fired.
        expect((spy.mock.calls[0][1] as RequestInit).signal!.aborted).toBe(true);
    });

    it('does not start waiting on a signal that is already aborted', async () => {
        const spy = hangingFetch();
        global.fetch = jest.fn((url: string, init?: RequestInit) =>
            init?.signal?.aborted
                ? Promise.reject(new DOMException('aborted', 'AbortError'))
                : spy(url, init)) as any;
        const caller = new AbortController();
        caller.abort();
        await expect(timedFetchJson('/x', { signal: caller.signal }, 60_000, 't'))
            .rejects.toMatchObject({ name: 'AbortError' });
        expect(spy).not.toHaveBeenCalled();
    });

    it('still answers when no signal is given', async () => {
        global.fetch = respondingFetch(200, [1]) as any;
        await expect(timedFetchJson('/x', {}, 60_000, 't')).resolves.toEqual([1]);
    });
});

describe('searchChats', () => {
    it('asks for a bounded result and names the page', async () => {
        const spy = respondingFetch(200);
        global.fetch = spy as any;
        await searchChats('p1', 'quota');
        await searchChats('p1', 'quota again');
        const q = queryOf(spy);
        expect(q.get('limit')).toBe(String(SEARCH_RESULT_LIMIT));
        expect(q.get('client')).toMatch(/^[a-z0-9]+-[a-z0-9]+$/);
        // One id per page, so the server can tell which search is newest.
        const second = String(spy.mock.calls[1][0]);
        expect(new URLSearchParams(second.slice(second.indexOf('?') + 1)).get('client'))
            .toBe(q.get('client'));
    });

    it('rejects when cancelled, so the caller does not fall back', async () => {
        global.fetch = hangingFetch() as any;
        const caller = new AbortController();
        const pending = searchChats('p1', 'quota', { signal: caller.signal });
        caller.abort();
        await expect(pending).rejects.toMatchObject({ name: 'AbortError' });
    });

    it('rejects when the server ended it for a newer search', async () => {
        global.fetch = respondingFetch(409) as any;
        await expect(searchChats('p1', 'quota')).rejects.toMatchObject({ name: 'AbortError' });
    });

    it('still returns null for a real failure, so the caller falls back', async () => {
        global.fetch = respondingFetch(500) as any;
        await expect(searchChats('p1', 'quota')).resolves.toBeNull();
        global.fetch = jest.fn(() => Promise.reject(new TypeError('network'))) as any;
        await expect(searchChats('p1', 'quota')).resolves.toBeNull();
    });
});

describe('db.searchConversations', () => {
    const dbSearch = slice(DB, 'async searchConversations(query: string, options: SearchOptions = {})',
        'private async _searchConversationsLocal');

    it('passes the signal to the server search', () => {
        expect(dbSearch).toMatch(/signal: options\.signal,/);
    });

    it('rethrows a cancellation before reaching the local scan', () => {
        const rethrow = dbSearch.search(/if \(\(e as any\)\?\.name === 'AbortError' \|\| options\.signal\?\.aborted\) throw e;/);
        const local = dbSearch.indexOf('return this._searchConversationsLocal(query, options);');
        expect(rethrow).toBeGreaterThan(-1);
        expect(local).toBeGreaterThan(rethrow);
    });
});

describe('local scan bounds', () => {
    const local = DB.slice(DB.indexOf('private async _searchConversationsLocal'));

    it('uses the server\'s per-message bounds', () => {
        for (const name of ['MAX_OCCURRENCES_PER_MESSAGE', 'WIRE_HIGHLIGHTS']) {
            const js = local.match(new RegExp(`const ${name} = (\\d+);`));
            const py = PY.match(new RegExp(`^${name} = (\\d+)$`, 'm'));
            expect(js).not.toBeNull();
            expect(py).not.toBeNull();
            expect(js![1]).toBe(py![1]);
        }
    });

    it('stops counting at the cap and keeps only the first positions', () => {
        const loop = slice(local, 'for (const m of contentStr.matchAll(pattern)) {', 'if (occurrences.length > 0) {');
        expect(loop).toMatch(/if \(occurrences\.length < WIRE_HIGHLIGHTS\)/);
        expect(loop).toMatch(/if \(\+\+occurrenceCount >= MAX_OCCURRENCES_PER_MESSAGE\) break;/);
        expect(local).toMatch(/occurrences: occurrenceCount/);
    });

    it('scores from the count, not the shortened list', () => {
        expect(local).toMatch(/const occ = Math\.max\(1, m\.occurrences \?\? m\.highlightPositions\?\.length \?\? 0\);/);
    });

    it('does not keep whole message bodies in the results', () => {
        expect(local).not.toMatch(/fullContent: contentStr/);
        expect(local).toMatch(/fullContent: snippet,/);
    });
});

describe('performSearch', () => {
    const perform = slice(HIST, 'const performSearch = useCallback(async (query: string) => {',
        '}, [searchAllProjects, searchSort, currentProject?.id, projects]);');

    it('aborts the search in flight before starting another', () => {
        expect(HIST).toMatch(/const searchAbortRef = useRef<AbortController \| null>\(null\);/);
        const abort = perform.indexOf('searchAbortRef.current?.abort();');
        const send = perform.indexOf('await db.searchConversations');
        expect(abort).toBeGreaterThan(-1);
        expect(send).toBeGreaterThan(abort);
        expect(perform).toMatch(/searchAbortRef\.current = controller;/);
        expect(perform.slice(send)).toMatch(/signal: controller\.signal/);
    });

    it('shows title matches before the server is asked', () => {
        const titles = perform.indexOf('titleSearchResults(conversationsRef.current || [], query,');
        const shown = perform.indexOf('setSearchResults(withProjectNames(titleHits));');
        const send = perform.indexOf('await db.searchConversations');
        expect(titles).toBeGreaterThan(-1);
        expect(shown).toBeGreaterThan(titles);
        expect(send).toBeGreaterThan(shown);
        // Same scope and order as the server search that follows.
        const call = perform.slice(titles, shown);
        expect(call).toMatch(/projectId: searchAllProjects \? undefined : currentProject\?\.id,/);
        expect(call).toMatch(/sort: searchSort,/);
    });

    it('keeps title matches the server response does not carry', () => {
        expect(perform).toMatch(/const enriched = withProjectNames\(mergeTitleHits\(results, titleHits\)\);/);
        expect(perform).toMatch(/setSearchResults\(enriched\);/);
    });

    it('does not send a one-character query to the message search', () => {
        const gate = perform.indexOf('if (query.trim().length < MIN_CONTENT_QUERY_LENGTH) {');
        const send = perform.indexOf('await db.searchConversations');
        expect(gate).toBeGreaterThan(perform.indexOf('setSearchResults(withProjectNames(titleHits));'));
        expect(send).toBeGreaterThan(gate);
        expect(perform.slice(gate, send)).toMatch(/setIsSearching\(false\);\s*return;/);
    });

    it('treats a cancellation as neither a failure nor an empty result', () => {
        const caught = perform.slice(perform.indexOf('} catch (error) {'));
        const cancelled = caught.indexOf("if ((error as any)?.name === 'AbortError') return;");
        expect(cancelled).toBeGreaterThan(-1);
        expect(caught.indexOf("message.error('Search failed');")).toBeGreaterThan(cancelled);
        expect(caught.indexOf('setSearchResults([]);')).toBeGreaterThan(cancelled);
    });

    it('says so while only title matches are showing', () => {
        expect(HIST).toMatch(/title match\$\{searchResults\.length !== 1 \? 'es' : ''\} · searching messages…/);
        expect(HIST).toMatch(/searchResults\.length >= SEARCH_RESULT_LIMIT \? '\+' : ''/);
    });
});
