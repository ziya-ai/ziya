/**
 * The 'runs' flight-recorder gauge (utils/flightRecorder.ts) reports what
 * the mounted run streams hold.  Each hook instance registers a ref once,
 * so the gauge has to see state that arrived AFTER mount, and has to drop
 * a stream when its hook unmounts.
 */

import { renderHook, act } from '@testing-library/react';
import { useTaskRunStream } from '../useTaskRunStream';
import * as api from '../../services/taskRunApi';
import { readFlightGauges } from '../../utils/flightRecorder';
import type { TaskRun } from '../../types/task_run';

jest.mock('../../services/taskRunApi');

const mockedGetTaskRun = api.getTaskRun as jest.MockedFunction<typeof api.getTaskRun>;

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  onmessage: ((e: { data: string }) => void) | null = null;
  onerror: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onopen: (() => void) | null = null;
  constructor(public url: string) { FakeWebSocket.instances.push(this); }
  close() { if (this.onclose) this.onclose(); }
}

const origWS = (global as any).WebSocket;

beforeEach(() => {
  jest.useFakeTimers();
  FakeWebSocket.instances = [];
  (global as any).WebSocket = FakeWebSocket as any;
  mockedGetTaskRun.mockReset();
  mockedGetTaskRun.mockImplementation(async (_p: string, id: string) => ({ id, status: 'running' } as TaskRun));
});

afterEach(() => {
  jest.clearAllTimers();
  jest.useRealTimers();
  (global as any).WebSocket = origWS;
});

async function flush() {
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
}

const runs = () => readFlightGauges().runs as Record<string, number>;

it('counts mounted streams, sees text that arrived after mount, and forgets unmounted ones', async () => {
  expect(runs().streams).toBe(0);

  const a = renderHook(() => useTaskRunStream('proj-1', 'run-a'));
  const b = renderHook(() => useTaskRunStream('proj-1', 'run-b'));
  await flush();
  expect(FakeWebSocket.instances).toHaveLength(2);
  expect(runs()).toMatchObject({ streams: 2, textKB: 0, events: 0 });

  await act(async () => {
    FakeWebSocket.instances[0].onmessage!({
      data: JSON.stringify({ type: 'task_text_delta', block_id: 'b1', content: 'x'.repeat(8192) }),
    });
  });
  expect(runs().events).toBe(1);
  expect(runs().textKB).toBeGreaterThanOrEqual(8);

  a.unmount();
  expect(runs()).toMatchObject({ streams: 1, textKB: 0, events: 0 });
  b.unmount();
  expect(runs().streams).toBe(0);
});
