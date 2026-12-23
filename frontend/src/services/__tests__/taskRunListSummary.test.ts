/**
 * @jest-environment jsdom
 *
 * listTaskRuns({ summary: true }) asks the server for run heads.
 *
 * The plain list is every run record of the project in full: 55 MB of JSON
 * for one project's 178 runs.  The Task Cards deck fetched it on open and
 * every 4 s while a run was live, and four page deaths (2026-12-16,
 * 2026-12-21) went from under 400 MB to 3-4 GB of heap within two minutes
 * of the deck mounting.
 */
import { listTaskRuns } from '../taskRunApi';

function setupFetchMock() {
  const fetchMock = jest.fn().mockResolvedValue({
    ok: true, status: 200, json: async () => ([]),
  });
  global.fetch = fetchMock;
  return fetchMock;
}

const requested = (fm: jest.Mock): URL => new URL(fm.mock.calls[fm.mock.calls.length - 1][0]);

afterEach(() => { jest.restoreAllMocks(); });

describe('listTaskRuns', () => {
  it('summary: true adds summary=true to the run list request', async () => {
    const fm = setupFetchMock();
    await listTaskRuns('proj-1', { summary: true });
    const url = requested(fm);
    expect(url.pathname).toBe('/api/v1/projects/proj-1/task-runs');
    expect(url.searchParams.get('summary')).toBe('true');
  });

  it('without it the request is the one sent before', async () => {
    const fm = setupFetchMock();
    await listTaskRuns('proj-1');
    const url = requested(fm);
    expect(url.pathname).toBe('/api/v1/projects/proj-1/task-runs');
    expect(url.searchParams.has('summary')).toBe(false);
    await listTaskRuns('proj-1', { summary: false });
    expect(requested(fm).searchParams.has('summary')).toBe(false);
  });

  it('combines with the card filter', async () => {
    const fm = setupFetchMock();
    await listTaskRuns('proj-1', { cardId: 'card-9', summary: true });
    const url = requested(fm);
    expect(url.searchParams.get('card_id')).toBe('card-9');
    expect(url.searchParams.get('summary')).toBe('true');
  });
});
