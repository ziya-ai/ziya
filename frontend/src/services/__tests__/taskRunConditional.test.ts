/**
 * @jest-environment jsdom
 *
 * getTaskRun with a validator and getRunLineage({ light }).
 *
 * A run tile polled its whole run record every 15 s (9 MB for a long run)
 * whether or not it had changed, and fetched whole records for an attempt
 * rail that shows status and progress.
 */
import { getRunLineage, getTaskRun, RunValidator } from '../taskRunApi';

type Reply = { status: number; etag?: string; body?: unknown };

function mockFetch(replies: Reply[]) {
  const fm = jest.fn().mockImplementation(() => {
    const r = replies.shift() ?? { status: 200, body: {} };
    return Promise.resolve({
      ok: r.status >= 200 && r.status < 300,
      status: r.status,
      headers: { get: (name: string) => (name.toLowerCase() === 'etag' ? r.etag ?? null : null) },
      json: async () => r.body,
    });
  });
  global.fetch = fm;
  return fm;
}
const sentHeaders = (fm: jest.Mock, call: number): Record<string, string> =>
  (fm.mock.calls[call][1]?.headers ?? {}) as Record<string, string>;

afterEach(() => { jest.restoreAllMocks(); });

describe('getTaskRun with a validator', () => {
  it('sends the last ETag and returns null for a 304', async () => {
    const fm = mockFetch([
      { status: 200, etag: '"v1"', body: { id: 'run-1', status: 'running' } },
      { status: 304, etag: '"v1"' },
      { status: 200, etag: '"v2"', body: { id: 'run-1', status: 'done' } },
    ]);
    const validator: RunValidator = { etag: null };

    const first = await getTaskRun('proj-1', 'run-1', validator);
    expect(first).toEqual({ id: 'run-1', status: 'running' });
    expect(sentHeaders(fm, 0)['If-None-Match']).toBeUndefined();   // nothing to validate yet
    expect(validator.etag).toBe('"v1"');

    const second = await getTaskRun('proj-1', 'run-1', validator);
    expect(second).toBeNull();
    expect(sentHeaders(fm, 1)['If-None-Match']).toBe('"v1"');
    expect(validator.etag).toBe('"v1"');                           // a 304 keeps it

    const third = await getTaskRun('proj-1', 'run-1', validator);
    expect(third).toEqual({ id: 'run-1', status: 'done' });
    expect(validator.etag).toBe('"v2"');
  });

  it('without a validator the request and the result are as before', async () => {
    const fm = mockFetch([{ status: 200, etag: '"v1"', body: { id: 'run-1' } }]);
    await expect(getTaskRun('proj-1', 'run-1')).resolves.toEqual({ id: 'run-1' });
    expect(sentHeaders(fm, 0)['If-None-Match']).toBeUndefined();
  });

  it('an error status still throws', async () => {
    mockFetch([{ status: 500 }]);
    await expect(getTaskRun('proj-1', 'run-1', { etag: '"v1"' })).rejects.toThrow(/500/);
  });
});

describe('getRunLineage', () => {
  it('light: true asks for the lineage without bodies', async () => {
    const fm = mockFetch([{ status: 200, body: [] }, { status: 200, body: [] }]);
    await getRunLineage('proj-1', 'run-1', { light: true });
    expect(new URL(fm.mock.calls[0][0], 'http://x').searchParams.get('light')).toBe('true');
    expect(new URL(fm.mock.calls[0][0], 'http://x').pathname)
      .toBe('/api/v1/projects/proj-1/task-runs/run-1/lineage');
    await getRunLineage('proj-1', 'run-1');
    expect(new URL(fm.mock.calls[1][0], 'http://x').searchParams.has('light')).toBe(false);
  });
});
