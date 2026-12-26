/**
 * @jest-environment jsdom
 *
 * The chat list's vocabulary for "waiting on you" (components/WaitingOnYou.tsx):
 * an amber mark that is always drawn and says why by its glyph, and the
 * words, drawn only where the title leaves room.
 *
 * Rendered for real.  The layout rule itself (the chip wraps out of a
 * one-line box) is CSS that jsdom does not lay out; what is asserted here
 * is that the box is built to wrap and clip with a chip, and is the plain
 * title box without one.
 */
import React from 'react';
import { render, screen } from '@testing-library/react';
import {
  WaitingMark, WaitingChip, WAIT_HINT, ASK_STATUSES, TITLE_LINE_PX, roomyWrapSx, roomyTitleSx,
} from '../WaitingOnYou';
import { WAIT_REASONS } from '../../utils/chatTreeFolderBadge';
import { RunStatusGears } from '../TaskCard/RunStatusGears';

describe('WaitingMark', () => {
  it('draws a different glyph for each reason, each announced as waiting on you', () => {
    const glyphs = new Set<string>();
    for (const reason of WAIT_REASONS) {
      const { unmount } = render(<WaitingMark reason={reason} />);
      const mark = screen.getByTestId('waiting-mark');
      expect(mark).toHaveAttribute('data-reason', reason);
      expect(mark).toHaveAttribute('role', 'status');
      expect(mark).toHaveAttribute('aria-label', 'Waiting on you');
      const svg = mark.querySelector('svg');
      expect(svg).not.toBeNull();
      glyphs.add(svg!.getAttribute('data-testid') || '');
      expect(WAIT_HINT[reason]).toBeTruthy();
      unmount();
    }
    expect(glyphs.has('')).toBe(false);
    expect(glyphs.size).toBe(WAIT_REASONS.length);
  });

  it('shows a count from 2 upward, and takes the caller\'s test id', () => {
    render(<WaitingMark reason="consent" count={1} testId="one" />);
    render(<WaitingMark reason="consent" count={3} testId="three" />);
    render(<WaitingMark reason="consent" testId="row" />);
    expect(screen.getByTestId('one').parentElement).toHaveTextContent('');
    expect(screen.getByTestId('three').parentElement).toHaveTextContent('3');
    expect(screen.getByTestId('row').parentElement).toHaveTextContent('');
  });
});

describe('WaitingChip', () => {
  it('says the words, one word at compact density, with a count from 2', () => {
    const { unmount } = render(<WaitingChip />);
    expect(screen.getByTestId('waiting-chip')).toHaveTextContent('Waiting on you');
    // The mark carries the status; the chip may be clipped away.
    expect(screen.getByTestId('waiting-chip')).toHaveAttribute('aria-hidden', 'true');
    unmount();
    const compact = render(<WaitingChip compact count={1} />);
    expect(screen.getByTestId('waiting-chip').textContent).toBe('Waiting');
    compact.unmount();
    render(<WaitingChip count={3} />);
    expect(screen.getByTestId('waiting-chip')).toHaveTextContent('3 × Waiting on you');
  });
});

describe('the title box', () => {
  it('with a chip wraps, clips and is one title line tall', () => {
    const wrap = roomyWrapSx(true);
    expect(wrap).toMatchObject({ display: 'flex', flexWrap: 'wrap', overflow: 'hidden', height: TITLE_LINE_PX, minWidth: 0 });
    const title = roomyTitleSx(true);
    // Sized from its content, so the wrap is decided by the whole title.
    expect(title.flex).toBe('1 1 auto');
    expect(title.maxWidth).toBe('100%');
    expect(title.lineHeight).toBe(`${TITLE_LINE_PX}px`);
  });

  it('without a chip is the title as it was', () => {
    expect(roomyWrapSx(false)).toEqual({ flex: 1, minWidth: 0, display: 'flex' });
    expect(roomyTitleSx(false)).toEqual({ flex: 1 });
  });
});

describe('RunStatusGears omit', () => {
  it('leaves the task question to the mark and chip, and keeps the hold chip', () => {
    render(<RunStatusGears counts={{ awaiting_input: 1, held: 1, running: 1 }} omit={ASK_STATUSES} />);
    const chips = screen.getAllByTestId('run-needs-human');
    expect(chips).toHaveLength(1);
    expect(chips[0]).toHaveAttribute('data-status', 'held');
    expect(screen.queryByText(/Waiting/)).toBeNull();
  });

  it('renders nothing when the omitted status was all there was, and everything without omit', () => {
    const { container, unmount } = render(<RunStatusGears counts={{ awaiting_input: 2 }} omit={ASK_STATUSES} />);
    expect(container).toBeEmptyDOMElement();
    unmount();
    render(<RunStatusGears counts={{ awaiting_input: 2 }} />);
    expect(screen.getByTestId('run-needs-human')).toHaveAttribute('data-status', 'awaiting_input');
  });
});
