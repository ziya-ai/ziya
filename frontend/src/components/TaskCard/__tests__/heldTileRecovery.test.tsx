/**
 * @jest-environment jsdom
 *
 * A held run in the inline tile, mounted whole (the real tile, map and
 * recovery banner; only the transport is stubbed).
 *
 *  - the header offers Resume, wired to the resume-from endpoint;
 *  - a hold inside a called card is marked on the callee's row;
 *  - a parallel branch's resume buttons are disabled without the
 *    "request in flight" cursor, which made them look permanently busy.
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { act, fireEvent, render } from '@testing-library/react';

const t = (id: string, name = id) => ({ id, name, block_type: 'task', instructions: 'x', body: [] });
const st = (block_id: string, block_type: string, status: string) =>
  ({ block_id, block_type, status, iteration_summaries: [] });

const mockRun: any = {
  id: 'run-1', card_id: 'card-1', status: 'held',
  held_reason: 'server_restart', held_at_block_id: 'ct',
  cancel_requested: false, pause_requested: false,
  total_tokens: 0, total_tool_calls: 0, created_at: 1, updated_at: 2,
  card_snapshot: {
    name: 'Daily', description: '',
    root: {
      id: 'root', block_type: 'group', body: [
        t('a', 'first'),
        { id: 'p', name: 'lanes', block_type: 'parallel', body: [t('x', 'lane x'), t('y', 'lane y')] },
        { id: 'c1', name: 'call other', block_type: 'call', body: [] },
      ],
    },
  },
  call_snapshots: {
    c1: { root: { id: 'cr', block_type: 'group', body: [t('ct', 'callee task')] } },
  },
  block_states: {
    root: st('root', 'group', 'running'), a: st('a', 'task', 'done'),
    p: st('p', 'parallel', 'done'), x: st('x', 'task', 'done'), y: st('y', 'task', 'done'),
    c1: st('c1', 'call', 'running'), cr: st('cr', 'group', 'running'),
    ct: st('ct', 'task', 'running'),
  },
};
const mockCalls: any[] = [];

jest.mock('../TaskMarkdown', () => ({
  TaskMarkdown: ({ markdown }: { markdown: string }) => <div>{markdown}</div>,
}));
jest.mock('../../../context/ProjectContext', () => ({
  useProject: () => ({ currentProject: { id: 'p1' } }),
}));
jest.mock('../../../hooks/useTaskRunStream', () => {
  const actual = jest.requireActual('../../../hooks/useTaskRunStream');
  const live = { text: {}, toolCalls: [], events: [], iterations: [], variables: {}, blockStatuses: {} };
  const clearLive = () => {};
  const refresh = async () => {};
  return {
    ...actual,
    useTaskRunStream: () => ({ run: mockRun, error: null, loading: false, live, clearLive, refresh }),
  };
});
jest.mock('../../../services/taskRunApi', () => ({
  getRunLineage: () => Promise.resolve([mockRun]),
  listIterations: () => Promise.resolve({ items: [], total: 0 }),
  getIterationArtifact: () => Promise.resolve(null),
  getBlockControls: () => Promise.resolve({}),
  resumeRunFromBlock: (...args: any[]) => {
    mockCalls.push(args);
    return Promise.resolve({ run: mockRun, binding: null });
  },
}));
jest.mock('../../../services/taskCardApi', () => ({
  taskCardApi: { get: () => Promise.resolve(null) },
}));
jest.mock('../useCardSignatureStatus', () => ({
  countUnsigned: () => 0,
  useCardSignatureStatus: () => ({
    unsignedCount: 0, needsSigning: false, status: null, fetchFresh: async () => null,
  }),
}));
jest.mock('../RunResourcesPanel', () => ({ RunResourcesPanel: () => null }));

import { TaskCardInlineTile } from '../TaskCardInlineTile';

async function mount() {
  const binding: any = { id: 'b1', chat_id: 'c', card_id: 'card-1', run_id: 'run-1', created_at: 1 };
  let container!: HTMLElement;
  await act(async () => {
    ({ container } = render(<TaskCardInlineTile binding={binding} />));
    await new Promise(r => setTimeout(r, 5));
  });
  const row = (label: string) => Array.from(container.querySelectorAll('.tc-map__row'))
    .find(r => r.querySelector('.tc-map__label')?.textContent === label) as HTMLElement;
  return { container, row };
}

describe('held run in the inline tile', () => {
  beforeEach(() => { mockCalls.length = 0; });

  it('the header offers Resume and it calls resume-from on the held block', async () => {
    const { container } = await mount();
    const btn = container.querySelector('.tc-tile__header .tc-tile__resume') as HTMLButtonElement;
    expect(btn).not.toBeNull();
    expect(btn.textContent).toContain('Resume');
    // Restart is still there; Resume sits beside it, not instead of it.
    expect(container.querySelector('.tc-tile__header .tc-tile__rerun')).not.toBeNull();
    await act(async () => { fireEvent.click(btn); await new Promise(r => setTimeout(r, 5)); });
    expect(mockCalls).toEqual([['p1', 'run-1', 'ct', 'retry']]);
    // A header click on the button is not a collapse.
    expect(container.querySelector('.tc-tile--expanded')).not.toBeNull();
  });

  it('the recovery banner is present with its two actions', async () => {
    const { container } = await mount();
    const btns = Array.from(container.querySelectorAll('.tc-recover__btn'));
    expect(btns.map(b => b.textContent)).toEqual(['↻ Retry callee task', '▶ Continue past it']);
  });

  it('the status tag says what held means', async () => {
    const { container } = await mount();
    const tag = Array.from(container.querySelectorAll('.tc-tile__header [title]'))
      .find(e => /infrastructure fault/.test(e.getAttribute('title') || ''));
    expect(tag).toBeTruthy();
  });

  it('a hold inside a called card is marked on the callee row', async () => {
    const { row } = await mount();
    expect(row('callee task').querySelector('.tc-map__hold--local')).not.toBeNull();
    expect(row('call other').querySelector('.tc-map__hold--descendant')).not.toBeNull();
    // A finished block ahead of the hold carries no marker.
    expect(row('first').querySelector('.tc-map__hold')).toBeNull();
  });

  it('parallel-branch buttons are disabled but not shown as busy', async () => {
    const { row } = await mount();
    const dead = row('lane x').querySelector('.tc-map__resume') as HTMLButtonElement;
    expect(dead.disabled).toBe(true);
    expect(dead.className).not.toContain('--busy');
    const live = row('first').querySelector('.tc-map__resume') as HTMLButtonElement;
    expect(live.disabled).toBe(false);
  });

  it('while a resume is in flight every row button is busy', async () => {
    const { container, row } = await mount();
    const btn = row('first').querySelector('.tc-map__continue') as HTMLButtonElement;
    act(() => { fireEvent.click(btn); });
    const all = Array.from(container.querySelectorAll('.tc-map__continue')) as HTMLButtonElement[];
    expect(all.length).toBeGreaterThan(0);
    expect(all.every(b => b.disabled && b.className.includes('--busy'))).toBe(true);
    await act(async () => { await new Promise(r => setTimeout(r, 5)); });
  });

  it('the stylesheet reserves the progress cursor for the busy state', () => {
    const css = fs.readFileSync(
      path.resolve(__dirname, '..', 'task-card-inline-tile.css'), 'utf8');
    expect(css).toMatch(/\.tc-map__resume:disabled,\s*\.tc-map__continue:disabled\s*\{[^}]*cursor:\s*not-allowed/);
    expect(css).toMatch(/\.tc-map__resume--busy:disabled,\s*\.tc-map__continue--busy:disabled[^{]*\{[^}]*cursor:\s*progress/);
    expect(css).not.toMatch(/\.tc-map__resume:disabled\s*\{\s*cursor:\s*progress/);
  });
});
