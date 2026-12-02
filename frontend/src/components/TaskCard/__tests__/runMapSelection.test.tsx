/**
 * @jest-environment jsdom
 *
 * The block being shown in the transcript must not look like the block
 * that is running.  Both were a light blue row tint.  Selection is now a
 * neutral outline (and a weighted label); blue stays the running colour,
 * and a row that is both keeps the running tint inside the outline.
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { render, screen } from '@testing-library/react';
import { TaskRunMap } from '../TaskRunMap';
import type { Block, TaskCard } from '../../../types/task_card';
import type { TaskRun } from '../../../types/task_run';

const DIR = path.resolve(__dirname, '..');
const css = fs.readFileSync(path.join(DIR, 'task-card-inline-tile.css'), 'utf8');
const paneCss = fs.readFileSync(path.join(DIR, 'run-transcript.css'), 'utf8');

/** Declarations of the rule whose selector list is exactly `selector`. */
function rule(source: string, selector: string): string {
  const esc = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const m = source.match(new RegExp(`(?:^|\\})\\s*${esc}\\s*\\{([^}]*)\\}`, 'm'));
  expect(m).not.toBeNull();
  return m![1];
}

const BLUE = /rgba\(\s*(88,\s*166,\s*255|31,\s*111,\s*235)/;

describe('selected row styling', () => {
  it('selection is an outline, not a blue tint', () => {
    const sel = rule(css, '.tc-map__row--selected');
    expect(sel).toMatch(/outline:\s*[\d.]+px solid/);
    expect(sel).not.toMatch(BLUE);
    expect(rule(css, '.tc-map__row--running')).toMatch(BLUE);
  });

  it('a row that is selected and running keeps the running tint', () => {
    expect(rule(css, '.tc-map__row--selected.tc-map__row--running')).toMatch(BLUE);
  });

  it('the selected label is not dimmed', () => {
    const label = rule(css, '.tc-map__row--selected .tc-map__label');
    expect(label).toMatch(/opacity:\s*1/);
    expect(label).toMatch(/font-weight:\s*600/);
  });

  it('light mode restates the outline in dark ink', () => {
    const sel = rule(css, 'body:not(.dark) .tc-map__row--selected');
    expect(sel).toMatch(/outline-color:/);
    expect(sel).not.toMatch(BLUE);
  });

  it('the selected iteration dot and rail glyph follow the same rule', () => {
    // Not rule(): the selector also ends an earlier selector list.
    expect(css).toMatch(/\.tc-map__dot--selected\s*\{\s*outline-color:/);
    const glyph = rule(paneCss, '.tc-run__rail-glyph--selected');
    expect(glyph).toMatch(/outline:/);
    expect(glyph).not.toMatch(BLUE);
  });
});

describe('the map puts the class on the focused row only', () => {
  const n = (id: string): Block =>
    ({ id, name: id, block_type: 'task', body: [] } as unknown as Block);
  const card = {
    id: 'c', name: 'c',
    root: { id: 'root', block_type: 'group', body: [n('a'), n('b')] },
  } as unknown as TaskCard;
  const st = (id: string, status: string) =>
    ({ block_id: id, block_type: 'task', status, iteration_summaries: [] });
  const run = {
    id: 'r', card_id: 'c', status: 'running', block_states: {
      a: st('a', 'done'), b: st('b', 'running'),
    },
  } as unknown as TaskRun;
  const live = { blockStatuses: {}, iterations: [], text: {} } as any;
  const row = (label: string) =>
    screen.getByText(label).closest('.tc-map__row') as HTMLElement;

  it('selected and running are separate classes on separate rows', () => {
    render(<TaskRunMap projectId="p" card={card} run={run} live={live}
      focusedId="a" focusedIndex={null} onFocus={jest.fn()} />);
    expect(row('a').className).toContain('tc-map__row--selected');
    expect(row('a').className).not.toContain('tc-map__row--running');
    expect(row('b').className).toContain('tc-map__row--running');
    expect(row('b').className).not.toContain('tc-map__row--selected');
  });
});
