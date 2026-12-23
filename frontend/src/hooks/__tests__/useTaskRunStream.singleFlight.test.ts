/**
 * @jest-environment jsdom
 *
 * useTaskRunStream requests its run snapshot one at a time.
 *
 * Each refetch-type event (iteration_completed, block_completed, ...)
 * used to start its own GET of the whole run record, 9 MB for a long run,
 * so a parallel fan-out finishing held that many responses at once.  A
 * request made while one is running now asks for one trailing request, and
 * a 304 (the record has not changed) leaves the snapshot in place.
 */
import { renderHook, act } from '@testing-library/react';
import { useTaskRunStream } from '../useTaskRunStream';
import * as api from '../../services/taskRunApi';
import type { TaskRun } from '../../types/task_run';

jest.mock('../../services/taskRunApi');

const mockedGetTaskRun = api.getTaskRun as jest.MockedFunction<typeof api.getTaskRun>;

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  url: string;
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onopen: (() => void) | null = null;
  constructor(url: string) { this.url = url; FakeWebSocket.instances.push(this); }
  close() { if (this.onclose) this.onclose(); }
}

const makeRun = (status: TaskRun['status'], updated_at = 1000): TaskRun =>
  ({ id: 'run-1', status, updated_at } as TaskRun);
const origWS = (global as any).WebSocket;

beforeEach(() => {
  jest.useFakeTimers();
  FakeWebSocket.instances = [];
  (global as any).WebSocket = FakeWebSocket as any;
  mockedGetTaskRun.mockReset();
});
afterEach(() => {
  jest.clearAllTimers();
  jest.useRealTimers();
  (global as any).WebSocket = origWS;
});

async function flush() {
  await act(async () => { for (let i = 0; i < 6; i++) await Promise.resolve(); });
}

describe('useTaskRunStream snapshot requests', () => {
  it('a burst of events makes one request, then one trailing request', async () => {
    let answer: (r: TaskRun) => void = () => undefined;
    mockedGetTaskRun
      .mockResolvedValueOnce(makeRun('running'))                                   // mount
      .mockImplementationOnce((() => new Promise<TaskRun>(res => { answer = res; })) as any)
      .mockResolvedValue(makeRun('running', 3000));

    const { result } = renderHook(() => useTaskRunStream('proj-1', 'run-1'));
    await flush();
    expect(FakeWebSocket.instances).toHaveLength(1);
    const ws = FakeWebSocket.instances[0];
    const before = mockedGetTaskRun.mock.calls.length;
    expect(before).toBe(1);

    await act(async () => {
      for (let i = 0; i < 5; i++) {
        ws.onmessage!({ data: JSON.stringify({ type: 'iteration_completed', block_id: 'loop', index: i }) });
      }
      await Promise.resolve();
    });
    expect(mockedGetTaskRun.mock.calls.length).toBe(before + 1);    // not five in flight

    await act(async () => { answer(makeRun('running', 2000)); });
    await flush();
    expect(mockedGetTaskRun.mock.calls.length).toBe(before + 2);    // one for the other four
    await flush();
    expect(mockedGetTaskRun.mock.calls.length).toBe(before + 2);
    expect(result.current.run?.updated_at).toBe(3000);              // the trailing answer is in state
  });

  it('passes one validator per run and keeps the snapshot on "unchanged"', async () => {
    mockedGetTaskRun
      .mockResolvedValueOnce(makeRun('running'))
      .mockResolvedValue(null as any);                              // 304 from then on

    const { result } = renderHook(() => useTaskRunStream('proj-1', 'run-1'));
    await flush();
    expect(result.current.run?.status).toBe('running');

    await act(async () => { jest.advanceTimersByTime(15000); });    // the safety-net poll
    await flush();
    expect(mockedGetTaskRun.mock.calls.length).toBeGreaterThanOrEqual(2);
    const validators = mockedGetTaskRun.mock.calls.map(c => c[2]);
    expect(validators[0]).toEqual(expect.objectContaining({ etag: null }));
    expect(validators.every(v => v === validators[0])).toBe(true);
    expect(result.current.run?.status).toBe('running');             // still there
    expect(result.current.error).toBeNull();
  });
});
