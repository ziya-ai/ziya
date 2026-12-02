/**
 * @jest-environment jsdom
 *
 * The iteration stepper in the run pane's header (top right): which
 * iterations it lists, which ones the arrows land on, and that the pane
 * mounts it for a loop and routes a pick into the tile's focus.
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { fireEvent, render, screen, within } from '@testing-library/react';
import {
  buildIterationNav, stepIteration, windowEntries,
} from '../iterationNav';
import { IterationStepper } from '../IterationStepper';
import { RunThreadPane } from '../RunThreadPane';
import type { IterationSummary } from '../../../types/task_run';
import type { LiveTaskState } from '../../../hooks/useTaskRunStream';
import type { Block } from '../../../types/task_card';

jest.mock('../TaskMarkdown', () => ({
  TaskMarkdown: ({ markdown }: { markdown: string }) => <div>{markdown}</div>,
}));
jest.mock('../../../services/taskRunApi', () => ({
  getIterationArtifact: jest.fn(() => Promise.resolve(null)),
}));

const sum = (index: number, over: Partial<IterationSummary> = {}): IterationSummary => ({
  index, status: 'passed', duration_ms: 1000, tokens: 1, has_artifact: true, ...over,
});

describe('buildIterationNav', () => {
  it('lists recorded, running and (when a count is planned) not-started iterations', () => {
    const nav = buildIterationNav(
      [sum(0), sum(1, { status: 'failed' }), sum(2, { has_artifact: false })],
      { runningIndices: [3], planned: 6 });
    expect(nav.entries.map(e => [e.index, e.status, e.openable])).toEqual([
      [0, 'passed', true], [1, 'failed', true], [2, 'passed', false],
      [3, 'running', true], [4, 'pending', false], [5, 'pending', false],
    ]);
    expect(nav.planned).toBe(6);
    expect(nav.done).toBe(3);
    expect(nav.counts.pending).toBe(2);
  });

  it('invents no not-started rows when the count is not known', () => {
    const nav = buildIterationNav([sum(0), sum(1)], { runningIndices: [2] });
    expect(nav.entries.map(e => e.status)).toEqual(['passed', 'passed', 'running']);
    expect(nav.planned).toBeNull();
    expect(nav.counts.pending).toBe(0);
  });

  it('an iteration with output streamed this session is openable without a kept artifact', () => {
    const nav = buildIterationNav([sum(0, { has_artifact: false })], { liveIndices: [0] });
    expect(nav.entries[0].openable).toBe(true);
  });

  it('keeps passes apart; running and not-started belong to the last pass', () => {
    const nav = buildIterationNav(
      [sum(0, { pass_key: '0' }), sum(1, { pass_key: '0' }), sum(0, { pass_key: '1' })],
      { runningIndices: [1], planned: 2 });
    expect(nav.multiPass).toBe(true);
    expect(nav.entries.map(e => `${e.passKey}:${e.index}:${e.status}`)).toEqual(
      ['0:0:passed', '0:1:passed', '1:0:passed', '1:1:running']);
  });

  it('a re-run of an iteration replaces its earlier record', () => {
    const nav = buildIterationNav([sum(0, { status: 'failed' }), sum(0)], {});
    expect(nav.entries).toHaveLength(1);
    expect(nav.entries[0].status).toBe('passed');
  });
});

describe('stepIteration', () => {
  const nav = buildIterationNav(
    [sum(0), sum(1, { has_artifact: false }), sum(2)],
    { runningIndices: [3], planned: 5 });

  it('skips iterations with no output, in both directions', () => {
    expect(stepIteration(nav, { index: 0, passKey: null }, 1)?.index).toBe(2);
    expect(stepIteration(nav, { index: 2, passKey: null }, -1)?.index).toBe(0);
  });
  it('never lands on a not-started iteration', () => {
    expect(stepIteration(nav, { index: 3, passKey: null }, 1)).toBeNull();
  });
  it('stops at the ends', () => {
    expect(stepIteration(nav, { index: 0, passKey: null }, -1)).toBeNull();
  });
  it('with nothing selected, goes to the first or last one with output', () => {
    expect(stepIteration(nav, { index: null, passKey: null }, 1)?.index).toBe(0);
    expect(stepIteration(nav, { index: null, passKey: null }, -1)?.index).toBe(3);
  });
});

describe('windowEntries', () => {
  it('bounds a long list around the current iteration', () => {
    const nav = buildIterationNav(Array.from({ length: 1000 }, (_, i) => sum(i)), {});
    const w = windowEntries(nav.entries, 500, 10);
    expect(w.shown).toHaveLength(21);
    expect(w.before).toBe(490);
    expect(w.after).toBe(489);
  });
});

describe('IterationStepper', () => {
  const nav = buildIterationNav(
    [sum(0, { resolved_name: 'auth/login.ts' }), sum(1, { has_artifact: false }),
     sum(2, { status: 'failed' })],
    { runningIndices: [3], planned: 6 });

  it('shows where you are and how far the loop has got', () => {
    render(<IterationStepper nav={nav} current={{ index: 2, passKey: null }} onSelect={jest.fn()} />);
    const cur = screen.getByTestId('iter-current');
    expect(cur.textContent).toContain('#2');
    expect(cur.textContent).toContain('3 of 6 done');
  });

  it('the arrows skip an iteration with no output', () => {
    const onSelect = jest.fn();
    render(<IterationStepper nav={nav} current={{ index: 2, passKey: null }} onSelect={onSelect} />);
    fireEvent.click(screen.getByTitle('Previous iteration with output'));
    expect(onSelect).toHaveBeenLastCalledWith(0, null);
    fireEvent.click(screen.getByTitle('Next iteration with output'));
    expect(onSelect).toHaveBeenLastCalledWith(3, null);
  });

  it('the list offers every iteration; ones with no output or not started cannot be picked', () => {
    const onSelect = jest.fn();
    render(<IterationStepper nav={nav} current={{ index: 2, passKey: null }} onSelect={onSelect} />);
    expect(screen.queryByTestId('iter-menu')).toBeNull();
    fireEvent.click(screen.getByTestId('iter-current'));
    const rows = within(screen.getByTestId('iter-menu')).getAllByTestId('iter-row');
    expect(rows).toHaveLength(6);
    expect(rows[0].textContent).toContain('auth/login.ts');
    expect((rows[1] as HTMLButtonElement).disabled).toBe(true);     // no output kept
    expect((rows[4] as HTMLButtonElement).disabled).toBe(true);     // not started
    expect(rows[4].textContent).toContain('not started');
    expect(rows[2].className).toContain('tc-iter__row--current');
    fireEvent.click(rows[0]);
    expect(onSelect).toHaveBeenCalledWith(0, null);
    expect(screen.queryByTestId('iter-menu')).toBeNull();           // closes on pick
  });

  it('says "done" without a total when the count is not known', () => {
    const open = buildIterationNav([sum(0), sum(1)], {});
    render(<IterationStepper nav={open} current={{ index: 1, passKey: null }} onSelect={jest.fn()} />);
    expect(screen.getByTestId('iter-current').textContent).toContain('2 done');
    expect(screen.getByTestId('iter-current').textContent).not.toContain(' of ');
  });
});

describe('the run pane mounts it for a loop', () => {
  const task = (id: string): Block =>
    ({ block_type: 'task', id, name: id, instructions: 'x' } as unknown as Block);
  const ROOT = {
    block_type: 'group', id: 'root', body: [
      task('plan'),
      { block_type: 'repeat', id: 'loop', name: 'Migrate', body: [task('one')] },
    ],
  } as unknown as Block;
  const RUN = {
    id: 'r1', status: 'running', block_states: {
      loop: {
        block_id: 'loop', block_type: 'repeat', status: 'running', planned_iterations: 4,
        iteration_summaries: [sum(0), sum(1)],
      },
    },
  } as any;
  const LIVE: LiveTaskState = {
    text: {}, toolCalls: [], events: [], variables: {},
    blockStatuses: { loop: 'running' },
    iterations: [{
      index: 2, blockId: 'loop', streamText: 'working', toolCalls: [], events: [],
      status: 'running', segments: [{ kind: 'text', text: 'working' }],
    }],
  };
  const pane = (over: Partial<React.ComponentProps<typeof RunThreadPane>> = {}) => (
    <RunThreadPane
      projectId="p" root={ROOT} run={RUN} live={LIVE} isLive
      focus={null} onFocus={jest.fn()} onFollow={jest.fn()}
      storageKey="t" hasCard card={<div />} {...over}
    />
  );

  beforeEach(() => window.localStorage.clear());

  it('in the pane header, and a pick becomes the tile focus on that loop', () => {
    const onFocus = jest.fn();
    render(pane({ onFocus }));
    const head = screen.getByTestId('run-pane-head');
    expect(within(head).getByTestId('iter-current').textContent).toContain('#2');
    fireEvent.click(within(head).getByTitle('Previous iteration with output'));
    expect(onFocus).toHaveBeenCalledWith('loop', 1, null);
  });

  it('not for a block that is not a loop', () => {
    render(pane({ focus: { blockId: 'plan', index: null } }));
    expect(screen.queryByTestId('iter-current')).toBeNull();
  });

  it('the stylesheet has the rules the component names', () => {
    const css = fs.readFileSync(path.resolve(__dirname, '..', 'run-transcript.css'), 'utf8');
    for (const c of ['.tc-iter__menu', '.tc-iter__row--current', '.tc-iter__dot--running']) {
      expect(css).toContain(c);
    }
  });
});
