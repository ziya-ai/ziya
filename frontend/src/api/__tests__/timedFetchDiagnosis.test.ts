/**
 * @jest-environment jsdom
 *
 * A sync timeout says which resource did not answer (api/timedFetch.ts).
 *
 * Reports of 2026-11-21, 12-06 and 12-07 all read "listChats timed out
 * after 25000ms".  That one message is printed when the request never left
 * the browser, when the server's sync-route thread pool is full, and when
 * the handler is slow.
 *
 * DIRECTION: diagnoseTimeout does not exist before this change.
 */
import {
  DIAGNOSIS_INTERVAL_MS, LOOP_PROBE_URL, POOL_PROBE_URL, SyncTimeoutError,
  _resetDiagnosisForTests, diagnoseTimeout, timedFetchJson,
} from '../timedFetch';

const origFetch = global.fetch;
let warn: jest.SpyInstance;

beforeEach(() => {
  _resetDiagnosisForTests();
  warn = jest.spyOn(console, 'warn').mockImplementation(() => { });
});
afterEach(() => {
  global.fetch = origFetch;
  warn.mockRestore();
});

const answers = () => Promise.resolve({ ok: true, status: 200, text: () => Promise.resolve('{}') });
const hangs = (init?: RequestInit) => new Promise((_resolve, reject) => {
  init?.signal?.addEventListener('abort',
    () => reject(new DOMException('The operation was aborted.', 'AbortError')));
});

/** fetch whose behaviour depends on the URL asked for. */
function serverWhere(up: { loop: boolean; pool: boolean }) {
  const mock = jest.fn((url: string, init?: RequestInit) => {
    if (url === LOOP_PROBE_URL) return up.loop ? answers() : hangs(init);
    if (url === POOL_PROBE_URL) return up.pool ? answers() : hangs(init);
    return hangs(init);
  });
  global.fetch = mock as unknown as typeof fetch;
  return mock;
}

describe('the three conditions get three different lines', () => {
  it('both probes answer: the handler is slow', async () => {
    serverWhere({ loop: true, pool: true });
    const line = await diagnoseTimeout('listChats', 30);
    expect(line).toContain('SYNC_TIMEOUT_DIAGNOSIS[listChats]');
    expect(line).toContain('the listChats handler itself is slow');
    expect(warn).toHaveBeenCalledWith(line);
  });

  it('only the plain route hangs: the sync-route thread pool', async () => {
    serverWhere({ loop: true, pool: false });
    const line = await diagnoseTimeout('getChat', 30);
    expect(line).toContain('sync-route thread pool is full');
    expect(line).not.toContain('handler itself');
  });

  it('the async route hangs: connections or the event loop', async () => {
    serverWhere({ loop: false, pool: false });
    const line = await diagnoseTimeout('bulkSync', 30);
    expect(line).toContain('not reaching the server\'s event loop');
    expect(line).not.toContain('thread pool');
  });
});

describe('a pause the server has recovered from is not blamed on the handler', () => {
  // 2026-12-22: "Running turns" (GET /api/chat/turns/active) timed out at
  // 10 s during an 11.5 s garbage collection, and the diagnosis said that
  // handler was slow, although the same URL, the loop probe, answered in
  // 174 ms right after.
  it('the timed-out request is the loop probe: the server was paused', async () => {
    // Paused for the request itself, recovered by the time the probes run.
    let first = true;
    const mock = jest.fn((url: string, init?: RequestInit) => {
      if (first) { first = false; return hangs(init); }
      return url === LOOP_PROBE_URL || url === POOL_PROBE_URL ? answers() : hangs(init);
    });
    global.fetch = mock as unknown as typeof fetch;
    await expect(timedFetchJson(LOOP_PROBE_URL, {}, 20, 'Running turns'))
      .rejects.toBeInstanceOf(SyncTimeoutError);
    await new Promise(r => setTimeout(r, 20));               // the probes settle
    expect(mock.mock.calls.map(c => c[0])).toContain(POOL_PROBE_URL);   // control: it probed
    const line = warn.mock.calls.map(c => String(c[0]))
      .find(l => l.includes('SYNC_TIMEOUT_DIAGNOSIS[Running turns]'));
    expect(line).toBeDefined();
    expect(line).toContain('the same request now answers');
    expect(line).toContain('server was paused');
    expect(line).not.toContain('handler itself is slow');
  });

  it('another request: a slow handler is named, and so is a recovered pause', async () => {
    serverWhere({ loop: true, pool: true });
    const line = await diagnoseTimeout('getChat', 30, '/api/v1/projects/p/chats/c');
    expect(line).toContain('the getChat handler itself is slow');
    expect(line).toContain('garbage collection');
  });
});

describe('rate limit', () => {
  it('one diagnosis per interval', async () => {
    const mock = serverWhere({ loop: true, pool: true });
    expect(await diagnoseTimeout('listChats', 30)).not.toBeNull();
    const calls = mock.mock.calls.length;
    expect(calls).toBe(2);                                   // control: it probed
    expect(await diagnoseTimeout('listChats', 30)).toBeNull();
    expect(mock.mock.calls.length).toBe(calls);
    expect(DIAGNOSIS_INTERVAL_MS).toBeGreaterThanOrEqual(30_000);
  });
});

describe('the seam: a real timeout starts the diagnosis', () => {
  it('timedFetchJson probes both routes when its deadline fires', async () => {
    const mock = serverWhere({ loop: true, pool: true });
    await expect(timedFetchJson('/api/v1/projects/p/chats', {}, 20, 'listChats'))
      .rejects.toBeInstanceOf(SyncTimeoutError);
    await new Promise(r => setTimeout(r, 20));               // the probes settle
    const urls = mock.mock.calls.map(c => c[0]);
    expect(urls).toContain(LOOP_PROBE_URL);
    expect(urls).toContain(POOL_PROBE_URL);
    expect(warn.mock.calls.some(c => String(c[0]).includes('handler itself is slow'))).toBe(true);
  });

  it('a request that succeeds probes nothing', async () => {
    const mock = jest.fn(() => Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve([]) }));
    global.fetch = mock as unknown as typeof fetch;
    await timedFetchJson('/x', {}, 50, 'listChats');
    expect(mock).toHaveBeenCalledTimes(1);
  });
});
