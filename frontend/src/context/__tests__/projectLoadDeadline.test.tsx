/** @jest-environment jsdom */
import React from 'react';
import { act, render, screen, fireEvent } from '@testing-library/react';
import '@testing-library/jest-dom';
import { SINGLE_TIMEOUT_MS } from '../../api/timedFetch';

const mockErrors: string[] = [];
jest.mock('antd', () => ({ message: { error: (s: string) => mockErrors.push(s) } }));
jest.mock('uuid', () => ({ v4: () => 'uuid' }));
jest.mock('../../utils/db', () => ({ db: {} }));
jest.mock('../../hooks/useBench', () => ({ announceBenchChanged: () => {} }));
jest.mock('../../api/conversationSyncApi', () => ({}));
jest.mock('../../api/folderSyncApi', () => ({}));
jest.mock('../../components/FirstRunProjectDialog', () => () => null);
jest.mock('../../utils/instanceIdentity', () => ({ scopedNameSync: (s: string) => s, setServerInstanceId: () => {} }));
jest.mock('../../utils/tabState', () => ({ getTabState: () => null, setTabState: () => {} }));
import { ProjectProvider, useProject } from '../ProjectContext';

const oldProject = { id: 'old', name: 'Old', path: '/old' };
const newProject = { id: 'new', name: 'New', path: '/new' };
function Controls() {
  const p = useProject();
  return <><span>{p.isLoadingProject ? 'Loading project' : p.currentProject?.name}</span>
    <button onClick={() => { void p.switchProject('new').catch(() => {}); }}>Switch</button></>;
}
const flush = async () => { for (let i = 0; i < 30; i++) await Promise.resolve(); };
let mode: 'headers' | 'body' | 'ok';
let signal: AbortSignal | null | undefined;
beforeEach(() => {
  jest.useFakeTimers(); localStorage.clear(); sessionStorage.clear(); mockErrors.length = 0;
  jest.spyOn(console, 'log').mockImplementation(() => {});
  jest.spyOn(console, 'error').mockImplementation(() => {});
  global.fetch = jest.fn((url: string, init?: RequestInit) => {
    if (url.endsWith('/projects/new')) {
      signal = init?.signal;
      const pending = () => new Promise((_r, reject) => signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError'))));
      if (mode === 'headers') return pending();
      return Promise.resolve({ ok: true, json: mode === 'body' ? pending : async () => newProject });
    }
    const data = url.endsWith('/startup') ? { explicit: true, rootProject: oldProject } : [];
    return Promise.resolve({ ok: true, json: async () => data });
  }) as any;
});
afterEach(() => { jest.clearAllTimers(); jest.useRealTimers(); jest.restoreAllMocks(); });

it.each(['headers', 'body'] as const)('releases the switch UI and surfaces a stalled %s read; retry succeeds', async stall => {
  mode = stall;
  render(<ProjectProvider><Controls /></ProjectProvider>);
  await act(flush);
  expect(screen.getByText('Old')).toBeInTheDocument();
  fireEvent.click(screen.getByText('Switch'));
  await act(flush);
  expect(screen.getByText('Loading project')).toBeInTheDocument();
  await act(async () => { jest.advanceTimersByTime(SINGLE_TIMEOUT_MS); await flush(); });
  expect(screen.queryByText('Loading project')).not.toBeInTheDocument();
  expect(screen.getByText('Old')).toBeInTheDocument();
  expect(mockErrors).toEqual([expect.stringMatching(/Load project timed out/)]);
  expect(signal?.aborted).toBe(true);
  mode = 'ok';
  fireEvent.click(screen.getByText('Switch'));
  await act(flush);
  expect(screen.getByText('New')).toBeInTheDocument();
  expect((window as any).__ZIYA_CURRENT_PROJECT_PATH__).toBe('/new');
});
