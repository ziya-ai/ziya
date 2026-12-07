/** @jest-environment jsdom */
import React from 'react';
import { act, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import { BULK_TIMEOUT_MS } from '../../api/timedFetch';
const mockProject = { currentProject: { id: 'p', path: '/p' }, isLoadingProject: false };
jest.mock('../ProjectContext', () => ({ useProject: () => mockProject }));
jest.mock('../ConfigContext', () => ({ useConfig: () => ({ isEphemeralMode: false }) }));
jest.mock('../../apis/folderApi', () => ({ fetchDefaultIncludedFolders: async () => [] }));
jest.mock('../../utils/tabState', () => ({ getTabState: () => null, setTabState: () => {} }));
import { FolderProvider, useFolderContext } from '../FolderContext';
function View() {
  const f = useFolderContext();
  return <><span>{f.isSwitchingProject ? 'Switching' : 'Ready'}</span><span>{f.isScanning ? 'Scanning' : 'Idle'}</span><span>{f.scanError}</span></>;
}
const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
let mode: 'headers' | 'body' | 'ok';
const signals: AbortSignal[] = [];
const savedChannel = global.MessageChannel;
const savedSocket = global.WebSocket;
beforeEach(() => {
  jest.useFakeTimers(); signals.length = 0; localStorage.clear(); sessionStorage.clear();
  (window as any).__ZIYA_CURRENT_PROJECT_PATH__ = '/p';
  jest.spyOn(console, 'log').mockImplementation(() => {});
  (global as any).MessageChannel = class {
    port1 = { onmessage: null as any, close() {} };
    port2 = { postMessage: () => { void this.port1.onmessage?.(); }, close() {} };
  };
  (global as any).WebSocket = class { close() {} };
  global.fetch = jest.fn((url: string, init?: RequestInit) => {
    if (url.startsWith('/api/folders')) {
      const signal = init?.signal;
      if (signal) signals.push(signal);
      const pending = () => new Promise((_r, reject) => signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError'))));
      if (mode === 'headers') return pending();
      return Promise.resolve({ ok: true, json: mode === 'body' ? pending : async () => ({}) });
    }
    return Promise.resolve({ ok: true, json: async () => ({}) });
  }) as any;
});
afterEach(() => {
  jest.clearAllTimers(); jest.useRealTimers(); jest.restoreAllMocks();
  global.MessageChannel = savedChannel; global.WebSocket = savedSocket;
});
it.each(['headers', 'body'] as const)('clears the folder switch and scan flags and exposes a %s timeout, then recovers', async stall => {
  mode = 'ok'; render(<FolderProvider><View /></FolderProvider>); await act(flush);
  mode = stall;
  act(() => window.dispatchEvent(new CustomEvent('projectSwitched', { detail: { projectPath: '/p' } })));
  await act(flush);
  expect(screen.getByText('Switching')).toBeInTheDocument();
  await act(async () => { jest.advanceTimersByTime(BULK_TIMEOUT_MS); await flush(); });
  expect(screen.getByText('Ready')).toBeInTheDocument();
  expect(screen.getByText('Idle')).toBeInTheDocument();
  expect(screen.getByText(/Load project folders timed out/)).toBeInTheDocument();
  expect(signals.some(s => s.aborted)).toBe(true);
  mode = 'ok'; act(() => window.dispatchEvent(new Event('refreshFolders'))); await act(flush);
  expect(screen.queryByText(/timed out/)).not.toBeInTheDocument();
  expect(screen.getByText('Ready')).toBeInTheDocument();
});
