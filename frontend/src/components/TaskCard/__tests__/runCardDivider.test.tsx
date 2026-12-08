/**
 * @jest-environment jsdom
 *
 * The divider between the card column and the transcript in the inline
 * tile's run view (RunThreadPane): drag to resize, remembered; drag far
 * left to put the card away; double-click to reset.
 */
import React from 'react';
import * as fs from 'fs';
import * as path from 'path';
import { fireEvent, render, screen } from '@testing-library/react';
import {
  RunThreadPane, clampCardWidth, CARD_MIN_WIDTH, PANE_MIN_WIDTH,
} from '../RunThreadPane';
import type { LiveTaskState } from '../../../hooks/useTaskRunStream';
import type { Block } from '../../../types/task_card';

jest.mock('../TaskMarkdown', () => ({
  TaskMarkdown: ({ markdown }: { markdown: string }) => <div>{markdown}</div>,
}));
jest.mock('../../../services/taskRunApi', () => ({
  getIterationArtifact: jest.fn(() => Promise.resolve(null)),
}));

const task = (id: string): Block =>
  ({ block_type: 'task', id, name: id, instructions: 'x' } as unknown as Block);
const ROOT = { block_type: 'group', id: 'root', body: [task('t1'), task('t2')] } as unknown as Block;
const RUN = { id: 'r1', status: 'running', block_states: {} } as any;
const LIVE: LiveTaskState = {
  text: {}, toolCalls: [], events: [], variables: {}, blockStatuses: {}, iterations: [],
};
const KEY = 'test.cardAway';

const pane = (over: Partial<React.ComponentProps<typeof RunThreadPane>> = {}) => (
  <RunThreadPane
    projectId="p" root={ROOT} run={RUN} live={LIVE} isLive
    focus={null} onFocus={jest.fn()} onFollow={jest.fn()}
    storageKey={KEY} hasCard
    card={<div data-testid="card-slot">MAP</div>}
    {...over}
  />
);

const root = () => screen.getByTestId('run-thread-pane');
const divider = () => screen.getByTestId('run-card-divider');
const width = () => root().style.getPropertyValue('--tc-run-card-w');

// jsdom lays nothing out, so the column's measured width is 0 and the
// pane starts a drag from its fallback width (280).
function drag(from: number, to: number) {
  fireEvent.mouseDown(divider(), { clientX: from });
  fireEvent.mouseMove(document, { buttons: 1, clientX: to });
}

describe('clampCardWidth', () => {
  it('keeps the card column at least its minimum', () => {
    expect(clampCardWidth(50, 900)).toBe(CARD_MIN_WIDTH);
  });
  it('leaves the transcript its minimum', () => {
    expect(clampCardWidth(900, 900)).toBe(900 - PANE_MIN_WIDTH);
  });
  it('applies no upper bound when the container is not measured', () => {
    expect(clampCardWidth(700, 0)).toBe(700);
  });
});

describe('card column divider', () => {
  beforeEach(() => window.localStorage.clear());

  it('starts unsized, at the stylesheet default', () => {
    render(pane());
    expect(root().className).not.toContain('tc-run--sized');
    expect(width()).toBe('');
  });

  it('dragging right widens the card column and the width is remembered', () => {
    const { unmount } = render(pane());
    drag(300, 400);
    expect(width()).toBe('380px');
    expect(root().className).toContain('tc-run--sized');
    fireEvent.mouseUp(document);
    expect(window.localStorage.getItem(`${KEY}.width`)).toBe('380');
    unmount();
    render(pane());
    expect(width()).toBe('380px');
  });

  it('a tile with no width of its own starts at the last width dragged anywhere', () => {
    const { unmount } = render(pane());
    drag(300, 420);
    fireEvent.mouseUp(document);
    unmount();
    render(pane({ storageKey: 'another.tile' }));
    expect(width()).toBe('400px');
  });

  it('dragging left stops at the minimum', () => {
    render(pane());
    drag(300, 200);      // 280 - 100 = 180: under the minimum, over the snap
    expect(width()).toBe(`${CARD_MIN_WIDTH}px`);
    fireEvent.mouseUp(document);
    expect(screen.getByTestId('card-slot')).toBeTruthy();
  });

  it('dragging far left puts the card away and keeps the earlier width', () => {
    render(pane());
    drag(300, 400);
    fireEvent.mouseUp(document);
    drag(400, 10);
    fireEvent.mouseUp(document);
    expect(screen.queryByTestId('card-slot')).toBeNull();
    expect(window.localStorage.getItem(KEY)).toBe('1');
    expect(window.localStorage.getItem(`${KEY}.width`)).toBe('380');
    fireEvent.click(screen.getByTitle('Show the card'));
    expect(width()).toBe('380px');
  });

  it('a click without a drag changes nothing', () => {
    render(pane());
    fireEvent.mouseDown(divider(), { clientX: 300 });
    fireEvent.mouseUp(document);
    expect(width()).toBe('');
    expect(window.localStorage.getItem(`${KEY}.width`)).toBeNull();
  });

  it('double-click returns to the default width', () => {
    render(pane());
    drag(300, 400);
    fireEvent.mouseUp(document);
    fireEvent.doubleClick(divider());
    expect(width()).toBe('');
    expect(window.localStorage.getItem(`${KEY}.width`)).toBeNull();
  });

  it('arrow keys resize it', () => {
    render(pane());
    fireEvent.keyDown(divider(), { key: 'ArrowRight' });
    expect(width()).toBe('304px');
    fireEvent.keyDown(divider(), { key: 'ArrowLeft' });
    expect(width()).toBe('280px');
  });

  it('is absent when the card is away or the card has one block', () => {
    const { unmount } = render(pane());
    fireEvent.click(screen.getByTitle('Put the card away'));
    expect(screen.queryByTestId('run-card-divider')).toBeNull();
    unmount();
    window.localStorage.clear();
    render(pane({ hasCard: false }));
    expect(screen.queryByTestId('run-card-divider')).toBeNull();
  });

  it('the stylesheet sizes the column from the variable the pane sets', () => {
    const css = fs.readFileSync(
      path.resolve(__dirname, '..', 'run-transcript.css'), 'utf8');
    expect(css).toMatch(/\.tc-run__divider\s*\{[^}]*cursor:\s*col-resize/);
    expect(css).toMatch(/\.tc-run--sized > \.tc-run__card\s*\{[^}]*var\(--tc-run-card-w\)/);
  });
});

describe('cancelled card divider', () => {
  beforeEach(() => window.localStorage.clear());
  it.each(['blur', 'buttons'])('does not snap shut or save after %s', cause => {
    render(pane());
    drag(300, 10);
    if (cause === 'blur') fireEvent.blur(window);
    else fireEvent.mouseMove(document, { buttons: 0, clientX: 0 });
    fireEvent.mouseUp(document);
    expect(screen.getByTestId('card-slot')).toBeTruthy();
    expect(window.localStorage.getItem(KEY)).toBeNull();
    expect(window.localStorage.getItem(`${KEY}.width`)).toBeNull();
    expect(document.body.style.userSelect).toBe('');
  });
});
