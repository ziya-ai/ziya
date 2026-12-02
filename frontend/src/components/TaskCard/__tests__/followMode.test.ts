/**
 * Follow-mode policy: which block a run pane opens when nothing is
 * selected.
 *
 * History.  This file was written on 2026-08-04 against a module,
 * `../followMode` (followTarget / canResumeFollowing / FocusMode), that
 * was never created.  Following was built on 2026-11-17..19 in a
 * different shape: there is no separate focus mode.  "Following" is
 * `focus === null`; the pane then shows `defaultFocus(...)`
 * (deckRunPaneModel.ts).  The rules the original file pinned are kept
 * here against that function.  Where the later design decided
 * differently, the test says so:
 *
 *   - concurrent lanes: the newest output is joined and then KEPT, not
 *     "the most recently keyed";
 *   - nothing running: the pane opens where the run stopped, not nothing.
 *
 * The rendered half ("follow run" / "show run log", lane stickiness) is
 * in followRunFocus.test.tsx; the tile wiring in followModeWiring.test.tsx.
 */

import { buildThread, defaultFocus, focusFor } from '../deckRunPaneModel';
import type { Block } from '../../../types/task_card';
import type { TaskRun } from '../../../types/task_run';

const n = (id: string, block_type = 'task', body: Block[] = []): Block =>
  ({ id, name: id, block_type, instructions: 'x', body } as unknown as Block);

const st = (block_id: string, block_type: string, status: string) =>
  ({ block_id, block_type, status, iteration_summaries: [] });

const mkRun = (over: Partial<TaskRun> = {}): TaskRun => ({
  id: 'r', card_id: 'c', status: 'running',
  cancel_requested: false, pause_requested: false,
  block_states: {}, total_tokens: 0, total_tool_calls: 0,
  created_at: 0, updated_at: 0, ...over,
} as TaskRun);

const TWO = n('root', 'group', [n('t1'), n('t2')]);
const LOOP = n('root', 'group', [n('loop-1', 'repeat', [n('inner')])]);

// ── rule 1: follow where the output is, not the label ───────────────

describe('defaultFocus — follows the block receiving output', () => {
  it('opens a block that is running', () => {
    const run = mkRun();
    const s = buildThread(TWO, run, { t1: 'running' });
    expect(defaultFocus(s, run, { t1: [0] })?.blockId).toBe('t1');
  });

  it('opens the LOOP iteration, not the inner task, during an iteration', () => {
    // The executor records a loop body's output against the loop's id
    // and an iteration index.  `inner` reads as running but owns no
    // output; opening it would show an empty pane beside the stream.
    const run = mkRun();
    const s = buildThread(LOOP, run, { 'loop-1': 'running', inner: 'running' });
    expect(defaultFocus(s, run, { 'loop-1': [2] }))
      .toEqual({ blockId: 'loop-1', index: 2, passKey: null });
    // The same resolution a click on the inner row gets.
    const inner = s.find(x => x.block.id === 'inner')!;
    expect(focusFor(inner, run, [2]).blockId).toBe('loop-1');
  });

  it('ignores a finished block even when it has the newest activity', () => {
    const run = mkRun();
    const s = buildThread(TWO, run, { t1: 'done', t2: 'running' });
    expect(defaultFocus(s, run, { t1: [0], t2: [0] },
      { activity: { t1: 99, t2: 1 } })?.blockId).toBe('t2');
  });

  it('joins the lane with the newest output, then keeps it', () => {
    // Later design decision (2026-11-19): not "most recently keyed".
    const root = n('root', 'group', [n('par', 'parallel', [n('a'), n('b')])]);
    const run = mkRun();
    const s = buildThread(root, run, { par: 'running', a: 'running', b: 'running' });
    expect(defaultFocus(s, run, {}, { activity: { a: 1, b: 2 } })?.blockId).toBe('b');
    expect(defaultFocus(s, run, {}, { activity: { a: 9, b: 2 }, keep: 'b' })?.blockId)
      .toBe('b');
  });
});

// ── rule 3: useful fallbacks ────────────────────────────────────────

describe('defaultFocus — fallbacks when nothing has streamed', () => {
  it('opens a running block before any output arrives', () => {
    const run = mkRun();
    const s = buildThread(TWO, run, { t1: 'running' });
    expect(defaultFocus(s, run)?.blockId).toBe('t1');
  });

  it('uses the persisted record when live state is empty', () => {
    // A reload mid-run: nothing delivered this session, but the
    // snapshot knows a block is in flight.
    const run = mkRun({
      block_states: {
        t1: st('t1', 'task', 'done') as any,
        t2: st('t2', 'task', 'running') as any,
      },
    });
    expect(defaultFocus(buildThread(TWO, run), run)?.blockId).toBe('t2');
  });

  it('with nothing running, opens the last block that finished', () => {
    // Later design decision: a finished run opens where it ended, so
    // "show run log" has something to show.
    const run = mkRun({
      status: 'done',
      block_states: {
        t1: st('t1', 'task', 'done') as any,
        t2: st('t2', 'task', 'done') as any,
      },
    });
    expect(defaultFocus(buildThread(TWO, run), run)?.blockId).toBe('t2');
  });

  it('returns null when the run has reached no block', () => {
    const run = mkRun();
    expect(defaultFocus(buildThread(TWO, run), run)).toBeNull();
  });

  it('returns null for a missing run rather than throwing', () => {
    expect(defaultFocus(buildThread(TWO, mkRun()), null)).toBeNull();
    expect(defaultFocus([], mkRun())).toBeNull();
  });

  it('tolerates absent hints', () => {
    const run = mkRun();
    const s = buildThread(TWO, run, { t1: 'running' });
    expect(defaultFocus(s, run, undefined, undefined)?.blockId).toBe('t1');
    expect(defaultFocus(s, run, {}, {})?.blockId).toBe('t1');
  });

  it('an empty iteration list is not evidence of output', () => {
    // A bucket keyed but empty must not out-rank a lane that has a
    // running iteration.
    const root = n('root', 'group', [n('par', 'parallel', [n('a'), n('b')])]);
    const run = mkRun();
    const s = buildThread(root, run, { par: 'running', a: 'running', b: 'running' });
    expect(defaultFocus(s, run, { a: [], b: [0] })?.blockId).toBe('b');
    // Control: with neither marked, card order decides.
    expect(defaultFocus(s, run, { a: [], b: [] })?.blockId).toBe('a');
  });
});
