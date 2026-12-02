/**
 * @jest-environment jsdom
 *
 * "Follow run": which block the run pane opens when nothing is selected,
 * and where a block's output is looked up.
 *
 *  - A running Parallel or Call records no output of its own.  Following
 *    used to open the first running row in tree order, which is the
 *    container, so the pane sat on "Waiting for output…" for the whole
 *    stage while its lanes streamed.
 *  - A block that failed earlier (on_failure: continue) must not pin the
 *    pane while other blocks are still running.
 *  - Output produced anywhere beneath a loop is recorded against the loop
 *    and an iteration index, not only for the loop's direct children.
 */
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { buildThread, defaultFocus, focusFor, liveActivity } from '../deckRunPaneModel';
import { RunThreadPane } from '../RunThreadPane';
import type { LiveTaskState } from '../../../hooks/useTaskRunStream';
import type { Block } from '../../../types/task_card';
import type { TaskRun } from '../../../types/task_run';

jest.mock('../TaskMarkdown', () => ({
  TaskMarkdown: ({ markdown }: { markdown: string }) => (
    <div data-testid="md">{markdown}</div>
  ),
}));
jest.mock('../../../services/taskRunApi', () => ({
  getIterationArtifact: jest.fn(() => Promise.resolve(null)),
}));

const n = (id: string, block_type = 'task', body: Block[] = [], extra: any = {}): Block =>
  ({ id, name: id, block_type, instructions: 'x', body, ...extra } as unknown as Block);

const mkRun = (over: Partial<TaskRun> = {}): TaskRun => ({
  id: 'r', card_id: 'c', status: 'running',
  cancel_requested: false, pause_requested: false,
  block_states: {}, total_tokens: 0, total_tool_calls: 0,
  created_at: 0, updated_at: 0, ...over,
} as TaskRun);

const st = (block_id: string, block_type: string, status: string, extra: any = {}) =>
  ({ block_id, block_type, status, iteration_summaries: [], ...extra });

// plan, then a parallel of two lanes, then a wrap-up.
const PAR_ROOT = n('root', 'group', [
  n('plan'), n('par', 'parallel', [n('y'), n('z')]), n('wrap'),
]);

describe('defaultFocus: what following opens', () => {
  it('a running parallel yields to a lane beneath it', () => {
    const run = mkRun();
    const s = buildThread(PAR_ROOT, run, { plan: 'done', par: 'running', y: 'running', z: 'running' });
    expect(defaultFocus(s, run)?.blockId).toBe('y');
  });

  it('prefers the lane that has output over one that has none yet', () => {
    const run = mkRun();
    const s = buildThread(PAR_ROOT, run, { plan: 'done', par: 'running', y: 'running', z: 'running' });
    expect(defaultFocus(s, run, { z: [0] })?.blockId).toBe('z');
  });

  it('a running call yields to the callee block that is running', () => {
    const root = n('root', 'group', [n('c1', 'call')]);
    const run = mkRun({
      call_snapshots: { c1: { root: n('cr', 'group', [n('ct')]) } },
    });
    const s = buildThread(root, run, { c1: 'running', ct: 'running' });
    expect(defaultFocus(s, run)?.blockId).toBe('ct');
  });

  it('a container with nothing running beneath it is still opened (baseline)', () => {
    const run = mkRun();
    const s = buildThread(PAR_ROOT, run, { plan: 'done', par: 'running' });
    expect(defaultFocus(s, run)?.blockId).toBe('par');
  });

  it('an earlier failure does not pin the pane while the run is still going', () => {
    const run = mkRun({
      block_states: { plan: st('plan', 'task', 'failed', { completed_at: 5 }) as any },
    });
    const s = buildThread(PAR_ROOT, run, { par: 'running', y: 'running' });
    expect(defaultFocus(s, run)?.blockId).toBe('y');
  });

  it('once nothing is running, the failed block is where it opens', () => {
    const run = mkRun({
      status: 'failed',
      block_states: { plan: st('plan', 'task', 'failed', { completed_at: 5 }) as any },
    });
    expect(defaultFocus(buildThread(PAR_ROOT, run), run)?.blockId).toBe('plan');
  });
});

// loop > parallel > task: the task is not a direct child of the loop.
const LOOP_ROOT = n('root', 'group', [
  n('loop', 'repeat', [n('p', 'parallel', [n('a'), n('b')])]),
]);
const LOOP_RUN = mkRun({
  block_states: {
    loop: st('loop', 'repeat', 'running', {
      iteration_summaries: [
        { index: 0, status: 'passed', duration_ms: 1, tokens: 1, has_artifact: true },
      ],
    }) as any,
  },
});

describe('focusFor: output beneath a loop belongs to the loop', () => {
  it('a task nested under a parallel inside a loop resolves to the loop', () => {
    const s = buildThread(LOOP_ROOT, LOOP_RUN);
    const a = s.find(x => x.block.id === 'a')!;
    expect(focusFor(a, LOOP_RUN, [2])).toEqual({ blockId: 'loop', index: 2, passKey: null });
  });

  it('the innermost loop wins', () => {
    const root = n('root', 'group', [
      n('outer', 'repeat', [n('inner', 'until', [n('p', 'parallel', [n('t')])])]),
    ]);
    const run = mkRun();
    const t = buildThread(root, run).find(x => x.block.id === 't')!;
    expect(focusFor(t, run).blockId).toBe('inner');
  });

  it('a block after the loop is not attributed to it', () => {
    const root = n('root', 'group', [n('loop', 'repeat', [n('t')]), n('after')]);
    const run = mkRun();
    const after = buildThread(root, run).find(x => x.block.id === 'after')!;
    expect(focusFor(after, run)).toEqual({ blockId: 'after', index: null, passKey: null });
  });
});

describe('RunThreadPane shows it', () => {
  const pane = (over: Partial<React.ComponentProps<typeof RunThreadPane>>) => (
    <RunThreadPane
      projectId="p" root={PAR_ROOT} run={mkRun()} isLive
      live={{ text: {}, toolCalls: [], events: [], variables: {}, blockStatuses: {}, iterations: [] }}
      focus={null} onFocus={jest.fn()} onFollow={jest.fn()}
      storageKey="t" hasCard card={<div />} {...over}
    />
  );
  beforeEach(() => window.localStorage.clear());

  it('following a run inside a parallel shows a lane\'s transcript', () => {
    const live: LiveTaskState = {
      text: {}, toolCalls: [], events: [], variables: {},
      blockStatuses: { plan: 'done', par: 'running', y: 'running', z: 'running' },
      iterations: [{
        index: 0, blockId: 'z', streamText: 'lane z working', toolCalls: [], events: [],
        status: 'running', segments: [{ kind: 'text', text: 'lane z working' }],
      }],
    };
    render(pane({ live }));
    expect(screen.getByTestId('run-pane-head').textContent).toContain('z');
    expect(screen.getByTestId('md').textContent).toBe('lane z working');
    expect(screen.queryByText('Waiting for output…')).toBeNull();
  });

  it('selecting a task nested in a loop shows the loop iteration\'s transcript', () => {
    const live: LiveTaskState = {
      text: {}, toolCalls: [], events: [], variables: {},
      blockStatuses: { loop: 'running', p: 'running', a: 'running' },
      iterations: [{
        index: 1, blockId: 'loop', streamText: 'iteration one', toolCalls: [], events: [],
        status: 'running', segments: [{ kind: 'text', text: 'iteration one' }],
      }],
    };
    render(pane({
      root: LOOP_ROOT, run: LOOP_RUN, live, focus: { blockId: 'a', index: null },
    }));
    expect(screen.getByTestId('md').textContent).toBe('iteration one');
  });

  const lane = (blockId: string, ts: number, text: string, status = 'running') => ({
    index: 0, blockId, streamText: text, toolCalls: [],
    events: [{ type: 'task_text_delta', ts }],
    status, segments: [{ kind: 'text', text }],
  });
  const liveWith = (iterations: any[], blockStatuses: Record<string, string>) =>
    ({ text: {}, toolCalls: [], events: [], variables: {}, blockStatuses, iterations } as LiveTaskState);
  const BOTH = { plan: 'done', par: 'running', y: 'running', z: 'running' };

  it('joins the lane with the newest output, stays on it, then moves on when it ends', () => {
    const { rerender } = render(pane({
      live: liveWith([lane('y', 10, 'y text'), lane('z', 20, 'z text')], BOTH),
    }));
    expect(screen.getByTestId('md').textContent).toBe('z text');
    // y produces newer output: the pane does not jump.
    rerender(pane({
      live: liveWith([lane('y', 30, 'y newer'), lane('z', 20, 'z text')], BOTH),
    }));
    expect(screen.getByTestId('md').textContent).toBe('z text');
    // z finishes: following moves to the lane still running.
    rerender(pane({
      live: liveWith([lane('y', 30, 'y newer'), lane('z', 20, 'z text', 'passed')],
        { ...BOTH, z: 'done' }),
    }));
    expect(screen.getByTestId('md').textContent).toBe('y newer');
  });

  it('a live run with a selection offers "follow run"', () => {
    render(pane({ focus: { blockId: 'plan', index: null } }));
    expect(screen.getByText('follow run')).toBeTruthy();
    expect(screen.queryByText('show run log')).toBeNull();
  });

  it('a finished run with a selection offers "show run log", wired to the same handler', () => {
    const onFollow = jest.fn();
    render(pane({
      run: mkRun({ status: 'done' }), isLive: false,
      focus: { blockId: 'plan', index: null }, onFollow,
    }));
    expect(screen.queryByText('follow run')).toBeNull();
    fireEvent.click(screen.getByText('show run log'));
    expect(onFollow).toHaveBeenCalledTimes(1);
  });

  it('neither is offered when nothing is selected', () => {
    render(pane({ run: mkRun({ status: 'done' }), isLive: false }));
    expect(screen.queryByText('show run log')).toBeNull();
    expect(screen.queryByText('follow run')).toBeNull();
  });
});

describe('which lane following joins', () => {
  const run = mkRun();
  const sections = () => buildThread(
    PAR_ROOT, run, { plan: 'done', par: 'running', y: 'running', z: 'running' });

  it('liveActivity: newest event time per block, running iterations only', () => {
    expect(liveActivity([
      { blockId: 'y', status: 'running', events: [{ ts: 1 }, { ts: 9 }] },
      { blockId: 'y', status: 'running', events: [{ ts: 4 }] },
      { blockId: 'z', status: 'passed', events: [{ ts: 50 }] },
      { blockId: 'w', status: 'running', events: [] },
      { status: 'running', events: [{ ts: 7 }] },
    ])).toEqual({ y: 9, w: 0 });
  });

  it('with no hint the first lane in card order is opened (baseline)', () => {
    expect(defaultFocus(sections(), run)?.blockId).toBe('y');
  });

  it('the lane with the newest output is joined', () => {
    expect(defaultFocus(sections(), run, {}, { activity: { y: 5, z: 8 } })?.blockId).toBe('z');
    expect(defaultFocus(sections(), run, {}, { activity: { y: 9, z: 8 } })?.blockId).toBe('y');
  });

  it('the lane being followed is kept over a more recent one', () => {
    expect(defaultFocus(sections(), run, {}, { activity: { y: 9, z: 8 }, keep: 'z' })?.blockId)
      .toBe('z');
  });

  it('a kept lane that is no longer running is let go', () => {
    const s = buildThread(
      PAR_ROOT, run, { plan: 'done', par: 'running', y: 'running', z: 'done' });
    expect(defaultFocus(s, run, {}, { activity: { y: 9 }, keep: 'z' })?.blockId).toBe('y');
  });

  it('a kept loop is matched through a task nested beneath it', () => {
    const s = buildThread(LOOP_ROOT, LOOP_RUN, { loop: 'running', p: 'running', a: 'running' });
    expect(defaultFocus(s, LOOP_RUN, { loop: [1] }, { keep: 'loop' }))
      .toEqual({ blockId: 'loop', index: 1, passKey: null });
  });
});
