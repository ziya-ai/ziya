/**
 * Per-block operator controls on the run map (pause / skip / bypass).
 *
 * Two layers, as in parallelResumeControls.test.ts: the map is rendered
 * and clicked, and the hops between the map, the tile, the stream hook
 * and the API client are checked against source text, because a control
 * that is drawn but never wired would pass any render test.
 */

import * as fs from 'fs';
import * as path from 'path';
import React from 'react';
import { fireEvent, render, screen, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import { TaskRunMap } from '../TaskRunMap';
import { dispatchTaskRunEvent } from '../../../hooks/useTaskRunStream';
import type { Block, TaskCard } from '../../../types/task_card';
import type { TaskRun } from '../../../types/task_run';

const SRC = path.join(__dirname, '..', '..', '..');
const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

const n = (id: string, block_type: string, body: Block[] = []): Block =>
  ({ id, name: id, block_type, body } as unknown as Block);

const card = {
  id: 'card', name: 'card',
  root: n('root', 'group', [
    n('a', 'task'),
    n('par', 'parallel', [n('x', 'task')]),
    n('loop', 'repeat', [n('t', 'task')]),
    n('gate', 'ask'),
  ]),
} as unknown as TaskCard;

const state = (block_id: string, block_type: string, status: string) =>
  ({ block_id, block_type, status, iteration_summaries: [] });

const run = {
  id: 'run-1', card_id: 'card', status: 'running',
  cancel_requested: false, pause_requested: false,
  total_tokens: 0, total_tool_calls: 0,
  block_states: {
    root: state('root', 'group', 'running'),
    a: state('a', 'task', 'done'),
    par: state('par', 'parallel', 'queued'),
    x: state('x', 'task', 'queued'),
    loop: state('loop', 'repeat', 'queued'),
    t: state('t', 'task', 'queued'),
    gate: state('gate', 'ask', 'queued'),
  },
} as unknown as TaskRun;

const live = { blockStatuses: {}, iterations: [], text: {} } as any;

const row = (label: string) =>
  screen.getByText(label).closest('.tc-map__row') as HTMLElement;

function mount(extra: Partial<React.ComponentProps<typeof TaskRunMap>> = {}) {
  const onBlockControl = jest.fn();
  const onFocus = jest.fn();
  render(
    <TaskRunMap
      projectId="p" card={card} run={run} live={live}
      focusedId={null} focusedIndex={null} onFocus={onFocus}
      onBlockControl={onBlockControl}
      {...extra}
    />,
  );
  return { onBlockControl, onFocus };
}

describe('run map block controls', () => {
  it('offers pause and skip on a block that has not finished', () => {
    const { onBlockControl, onFocus } = mount();
    fireEvent.click(within(row('par')).getByRole('button', { name: /pause/ }));
    expect(onBlockControl).toHaveBeenCalledWith('par', 'pause');
    fireEvent.click(within(row('par')).getByRole('button', { name: /skip/ }));
    expect(onBlockControl).toHaveBeenCalledWith('par', 'skip');
    // A control click is not a selection.
    expect(onFocus).not.toHaveBeenCalled();
  });

  it('offers nothing on a finished block', () => {
    mount();
    expect(within(row('a')).queryByRole('button', { name: /pause|skip|bypass/ }))
      .toBeNull();
  });

  it('offers nothing at all without a handler (a run that is not live)', () => {
    render(
      <TaskRunMap projectId="p" card={card} run={run} live={live}
        focusedId={null} focusedIndex={null} onFocus={jest.fn()} />,
    );
    expect(screen.queryByRole('button', { name: /pause|skip|bypass/ })).toBeNull();
  });

  it('offers bypass only inside a loop body', () => {
    mount();
    expect(within(row('t')).getByRole('button', { name: /bypass/ })).toBeInTheDocument();
    expect(within(row('par')).queryByRole('button', { name: /bypass/ })).toBeNull();
  });

  it('never offers to skip an Ask checkpoint', () => {
    mount();
    expect(within(row('gate')).getByRole('button', { name: /pause/ })).toBeInTheDocument();
    expect(within(row('gate')).queryByRole('button', { name: /skip|bypass/ })).toBeNull();
  });

  it('a paused block offers resume, which clears the control', () => {
    const { onBlockControl } = mount({
      blockControls: { par: { action: 'pause', requested_at: 1, holding: true } },
    });
    expect(within(row('par')).getByTestId('block-control-tag')).toHaveTextContent(/paused/i);
    fireEvent.click(within(row('par')).getByRole('button', { name: /resume/ }));
    expect(onBlockControl).toHaveBeenCalledWith('par', null);
  });

  it('marks the blocks beneath a controlled block', () => {
    mount({
      blockControls: { par: { action: 'pause', requested_at: 1, holding: false } },
    });
    expect(within(row('x')).getByTestId('block-control-tag')).toBeInTheDocument();
    expect(within(row('a')).queryByTestId('block-control-tag')).toBeNull();
  });
});

describe('block control wiring', () => {
  it('a block_control event refetches', () => {
    expect(dispatchTaskRunEvent({ type: 'block_control', block_id: 'b' }))
      .toEqual({ kind: 'refetch' });
  });

  it('the tile hands the map the controls and the handler, live runs only', () => {
    const tile = read('components/TaskCard/TaskCardInlineTile.tsx');
    expect(tile).toMatch(/useBlockControls\(/);
    expect(tile).toMatch(/onBlockControl=\{isLive \? /);
    expect(tile).toMatch(/blockControls=\{/);
  });

  it('the client targets the routes the server defines', () => {
    const api = read('services/taskRunApi.ts');
    expect(api).toMatch(/\/block-controls`/);
    expect(api).toMatch(/\/blocks\/\$\{encodeURIComponent\(blockId\)\}\/control`/);
    expect(api).toMatch(/method: 'DELETE'/);
  });

  it('the hook re-reads controls whenever the run snapshot is refetched', () => {
    const hook = read('hooks/useBlockControls.ts');
    expect(hook).toMatch(/getBlockControls\(projectId, runId\)/);
    expect(hook).toMatch(/\[projectId, runId, live, tick\]/);
  });
});
