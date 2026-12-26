/**
 * @jest-environment jsdom
 *
 * A request the server never answers does not hold its caller for good.
 *
 * Measured on the 2026-12-04 stall hunt, one unanswered request each:
 *   GET /projects/startup      the tab stayed on "Loading…" with no project
 *   POST /api/attachments      Send stayed on its spinner, the message unsent
 *   GET /api/current-model     the model sync stopped (its in-flight flag)
 *   GET /api/chat/turns/active the running-turn poll stopped (1 request in
 *                              100 s against 10 per 40 s)
 * A browser fetch has no timeout, so each lasted as long as the socket did.
 */
import { getStartupInfo } from '../projectApi';
import { SINGLE_TIMEOUT_MS, MUTATE_TIMEOUT_MS, _muteDiagnosisForTests } from '../timedFetch';
import { persistAttachments } from '../../utils/attachmentStore';
import { syncNow, _resetForTest, _getLastKnownAlias } from '../../services/modelSyncService';
import { fetchActiveChatTurns, ACTIVE_TURNS_TIMEOUT_MS } from '../../utils/chatTurnReattach';

const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
const signals: Array<AbortSignal | null | undefined> = [];
/** A response that never comes; rejects only when its request is aborted. */
const unanswered = (init?: RequestInit) => new Promise((_resolve, reject) => {
    init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')));
});
const answer = (body: unknown) => Promise.resolve({ ok: true, status: 200, json: async () => body });
let fetchMock: jest.Mock;
/** First request is never answered; later ones get `body`. */
const firstUnanswered = (body: unknown) => {
    fetchMock = jest.fn((_url: string, init?: RequestInit) => {
        signals.push(init?.signal);
        return signals.length === 1 ? unanswered(init) : answer(body);
    });
    (global as any).fetch = fetchMock;
};

beforeEach(() => {
    // The timeout diagnosis (timedFetchDiagnosis.test.ts) sends two probes
    // through the same fetch; these tests count the caller's requests.
    _muteDiagnosisForTests();
    jest.useFakeTimers();
    signals.length = 0;
    jest.spyOn(console, 'warn').mockImplementation(() => undefined);
    jest.spyOn(console, 'info').mockImplementation(() => undefined);
});
afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); jest.restoreAllMocks(); });

describe('startup info', () => {
    it('abandons an unanswered request and asks again', async () => {
        firstUnanswered({ root: '/work/repo', explicit: false });
        let got: any = null;
        void getStartupInfo().then(v => { got = v; });
        await flush();
        expect(fetchMock).toHaveBeenCalledTimes(1);
        jest.advanceTimersByTime(SINGLE_TIMEOUT_MS - 1);
        await flush();
        expect(got).toBeNull();                              // not given up on early
        jest.advanceTimersByTime(1);
        await flush();
        expect(signals[0]?.aborted).toBe(true);              // the connection was released
        expect(fetchMock).toHaveBeenCalledTimes(2);
        expect(got).toEqual({ root: '/work/repo', explicit: false });
    });

    it('does not retry a request that failed', async () => {
        fetchMock = jest.fn(async () => { throw new TypeError('Failed to fetch'); });
        (global as any).fetch = fetchMock;
        await expect(getStartupInfo()).rejects.toThrow('Failed to fetch');
        fetchMock = jest.fn(async () => ({ ok: false, status: 500, json: async () => ({ detail: 'boom' }) }));
        (global as any).fetch = fetchMock;
        await expect(getStartupInfo()).rejects.toThrow('boom');
        expect(fetchMock).toHaveBeenCalledTimes(1);
    });
});

describe('attachment save', () => {
    const doc: any = { filename: 'notes.md', text: 'the text' };

    it('gives up on an unanswered save and leaves the document inline', async () => {
        firstUnanswered({});
        let got: any = null;
        void persistAttachments('conv-1', [doc]).then(v => { got = v; });
        await flush();
        expect(fetchMock).toHaveBeenCalledTimes(1);
        jest.advanceTimersByTime(MUTATE_TIMEOUT_MS);
        await flush();
        expect(signals[0]?.aborted).toBe(true);
        expect(got).toEqual([doc]);                          // unchanged: inline, no path
    });

    it('still takes the path the server gives, and an error answer still means inline', async () => {
        (global as any).fetch = jest.fn(() => answer({ path: '.ziya/attachments/c/notes.md', sha256: 'abc', source: 'copy', inline: false }));
        await expect(persistAttachments('conv-1', [doc])).resolves.toEqual([
            { filename: 'notes.md', text: '', path: '.ziya/attachments/c/notes.md', sha256: 'abc', source: 'copy' }]);
        (global as any).fetch = jest.fn(async () => ({ ok: false, status: 500, json: async () => ({}) }));
        await expect(persistAttachments('conv-1', [doc])).resolves.toEqual([doc]);
    });
});

describe('model sync', () => {
    it('one unanswered request does not end the sync', async () => {
        _resetForTest();
        firstUnanswered({ model_alias: 'sonnet4.5' });
        const first = syncNow();
        await flush();
        expect(fetchMock).toHaveBeenCalledTimes(1);
        jest.advanceTimersByTime(10_000);
        await flush();
        await first;
        expect(signals[0]?.aborted).toBe(true);
        await syncNow();                                     // the next trigger
        expect(fetchMock).toHaveBeenCalledTimes(2);
        expect(_getLastKnownAlias()).toBe('sonnet4.5');
    });
});

describe('running-turn poll', () => {
    it('an unanswered poll ends as a failed one', async () => {
        firstUnanswered({ turns: [{ conversation_id: 'c', turn_id: 't' }] });
        let got: any = null;
        void fetchActiveChatTurns().then(v => { got = v; });
        await flush();
        jest.advanceTimersByTime(ACTIVE_TURNS_TIMEOUT_MS);
        await flush();
        expect(signals[0]?.aborted).toBe(true);
        expect(got).toEqual([]);
        await expect(fetchActiveChatTurns()).resolves.toEqual([{ conversation_id: 'c', turn_id: 't' }]);
    });
});
