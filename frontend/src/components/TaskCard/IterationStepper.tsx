/**
 * IterationStepper — move between a loop's iterations from the run
 * pane's header.
 *
 * ‹ and › go to the previous / next iteration that has output; the
 * middle opens a list of every iteration.  The dot strip in the card
 * column does the same job in less space; this one names each iteration
 * and says how far the loop has got.
 */
import React, { useEffect, useRef, useState } from 'react';
import {
  entryPosition, stepIteration, windowEntries,
  type IterationNav, type NavEntry, type NavPosition,
} from './iterationNav';
import { formatElapsed } from './deckRunPaneModel';

interface Props {
  nav: IterationNav;
  current: NavPosition;
  onSelect: (index: number, passKey: string | null) => void;
}

const STATUS_TEXT: Record<NavEntry['status'], string> = {
  passed: 'passed', failed: 'failed', cancelled: 'cancelled',
  running: 'running', pending: 'not started',
};

function rowTitle(e: NavEntry): string {
  if (e.status === 'pending') return 'Not started';
  if (!e.openable) return 'No output was kept for this iteration';
  return e.replayed ? 'Carried over from an earlier attempt' : 'Show this iteration';
}

export const IterationStepper: React.FC<Props> = ({ nav, current, onSelect }) => {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLSpanElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setOpen(false); };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  if (nav.entries.length === 0) return null;

  const at = entryPosition(nav, current);
  const cur = at >= 0 ? nav.entries[at] : null;
  const prev = stepIteration(nav, current, -1);
  const next = stepIteration(nav, current, 1);
  const progress = nav.planned != null
    ? `${nav.done} of ${nav.planned} done`
    : `${nav.done} done`;
  const win = windowEntries(nav.entries, at);
  const c = nav.counts;
  const tally = [
    c.passed && `${c.passed} passed`, c.failed && `${c.failed} failed`,
    c.cancelled && `${c.cancelled} cancelled`, c.running && `${c.running} running`,
    c.pending && `${c.pending} not started`,
  ].filter(Boolean) as string[];

  return (
    <span className="tc-iter" ref={ref} data-testid="iter-stepper">
      <button type="button" className="tc-iter__btn" disabled={!prev}
              title="Previous iteration with output"
              onClick={() => prev && onSelect(prev.index, prev.passKey)}>‹</button>
      <button type="button" className="tc-iter__btn tc-iter__cur"
              data-testid="iter-current" aria-haspopup="listbox" aria-expanded={open}
              title="Show all iterations" onClick={() => setOpen(o => !o)}>
        {cur && <span className={`tc-iter__dot tc-iter__dot--${cur.status}`} />}
        {cur?.passKey != null && <span className="tc-iter__dim">pass {cur.passKey}</span>}
        <b>{cur ? `#${cur.index}` : 'iterations'}</b>
        <span className="tc-iter__dim">· {progress}</span>
        <span className="tc-iter__dim">▾</span>
      </button>
      <button type="button" className="tc-iter__btn" disabled={!next}
              title="Next iteration with output"
              onClick={() => next && onSelect(next.index, next.passKey)}>›</button>

      {open && (
        <div className="tc-iter__menu" role="listbox" data-testid="iter-menu">
          {tally.length > 0 && (
            <div className="tc-iter__counts">{tally.join(' · ')}</div>
          )}
          {win.before > 0 && (
            <div className="tc-iter__more">{win.before} earlier</div>
          )}
          {win.shown.map((e, i) => {
            const newPass = nav.multiPass
              && (i === 0 || win.shown[i - 1].passKey !== e.passKey);
            const isCur = e === cur;
            return (
              <React.Fragment key={`${e.passKey ?? ''}:${e.index}`}>
                {newPass && <div className="tc-iter__pass">pass {e.passKey}</div>}
                <button
                  type="button" role="option" aria-selected={isCur}
                  data-testid="iter-row"
                  className={
                    `tc-iter__row tc-iter__row--${e.status}`
                    + (isCur ? ' tc-iter__row--current' : '')
                  }
                  disabled={!e.openable}
                  title={rowTitle(e)}
                  onClick={() => { onSelect(e.index, e.passKey); setOpen(false); }}
                >
                  <span className={`tc-iter__dot tc-iter__dot--${e.status}`} />
                  <span className="tc-iter__num">#{e.index}</span>
                  <span className="tc-iter__name">{e.label ?? ''}</span>
                  <span className="tc-iter__meta">
                    {e.status === 'passed' && e.openable
                      ? formatElapsed(e.durationMs)
                      : e.status === 'passed' ? 'no output kept' : STATUS_TEXT[e.status]}
                  </span>
                </button>
              </React.Fragment>
            );
          })}
          {win.after > 0 && (
            <div className="tc-iter__more">{win.after} later</div>
          )}
        </div>
      )}
    </span>
  );
};

export default IterationStepper;
