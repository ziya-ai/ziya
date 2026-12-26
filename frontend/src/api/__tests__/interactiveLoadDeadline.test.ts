/** @jest-environment jsdom */
import { getProject, listProjects } from '../projectApi';
import { getHandoffState } from '../handoffApi';
import { SINGLE_TIMEOUT_MS, _muteDiagnosisForTests } from '../timedFetch';

const calls = [
  ['project', () => getProject('p'), 'Load project'],
  ['handoff', () => getHandoffState('c', 'p'), 'Load handoff state'],
] as const;
const flush = async () => { for (let i = 0; i < 20; i++) await Promise.resolve(); };
// The timeout diagnosis probes through the same fetch and would replace `signal`.
beforeEach(() => { _muteDiagnosisForTests(); jest.useFakeTimers(); (window as any).__ZIYA_CURRENT_PROJECT_PATH__ = '/scope'; });
afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); delete (window as any).__ZIYA_CURRENT_PROJECT_PATH__; });

it.each(calls)('%s retains server error details and project headers', async (_name, read) => {
  global.fetch = jest.fn(async () => ({ ok: false, status: 403, json: async () => ({ detail: 'Access denied to this project' }) })) as any;
  await expect(read()).rejects.toThrow('Access denied to this project');
  expect(global.fetch).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ headers: expect.objectContaining({ 'X-Project-Root': '/scope' }) }));
});
it.each(calls)('%s also bounds an HTTP error whose body stalls', async (_name, read, label) => {
  let signal: AbortSignal | null | undefined;
  global.fetch = jest.fn(async (_url: string, init: RequestInit) => {
    signal = init.signal;
    return { ok: false, status: 503, json: () => new Promise((_r, reject) => signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))) };
  }) as any;
  let error: any;
  const work = read().catch(e => { error = e; });
  await flush(); jest.advanceTimersByTime(SINGLE_TIMEOUT_MS); await flush();
  expect(error?.message).toContain(`${label} timed out`);
  expect(signal?.aborted).toBe(true);
  await work;
});
it('does not impose deadlines on unrelated api.get calls', async () => {
  global.fetch = jest.fn(async () => ({ ok: true, json: async () => [] })) as any;
  await expect(listProjects()).resolves.toEqual([]);
  expect((global.fetch as jest.Mock).mock.calls[0][1].signal).toBeUndefined();
});
