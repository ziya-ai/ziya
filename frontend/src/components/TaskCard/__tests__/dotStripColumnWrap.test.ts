/**
 * Static guard: in the run pane's card column, a loop row's iteration dot
 * strip must wrap inside the column instead of running past its edge.
 *
 * The defect (2026-11-20, a 378-item parallel Repeat): `.tc-map__dots` is
 * `flex: none` with no wrapping, sized for the full-width tile.  In the
 * card column the row wraps the strip onto its own line, but the strip
 * itself stayed one unbreakable line of up to MAX_DOTS dots plus one dot
 * per in-flight iteration, wider than the column.  `.tc-run__card` is
 * `overflow: hidden`, so the right end was cut off, and the right end is
 * where the running dots and the "n/m" count are.
 *
 * Static for the reason given in headerControlsLayout.test.ts: jsdom has
 * no layout, so a clipped element is still found by every DOM query.
 */

import * as fs from 'fs';
import * as path from 'path';

const dir = path.resolve(__dirname, '..');
const COLUMN_CSS = fs.readFileSync(path.join(dir, 'run-transcript.css'), 'utf8');
const TILE_CSS = fs.readFileSync(path.join(dir, 'task-card-inline-tile.css'), 'utf8');

/** Declaration bodies of every rule in `css` whose selector list has a
 * selector containing all of `parts` (as whole class tokens). */
function declarationsFor(css: string, ...parts: string[]): string {
  let out = '';
  for (const m of css.matchAll(/([^{}]+)\{([^{}]*)\}/g)) {
    const selectors = m[1].split(',').map(s => s.trim());
    const hit = selectors.some(s => parts.every(p =>
      new RegExp(p.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '(?![\\w-])').test(s)));
    if (hit) out += ' ' + m[2];
  }
  return out.replace(/\s+/g, ' ');
}

describe('iteration dot strip in the run pane card column', () => {
  it('the premise holds: the column clips and the base strip cannot wrap', () => {
    // If either stops being true the override below is no longer what
    // keeps the strip visible, and this file should be revisited.
    expect(declarationsFor(COLUMN_CSS, '.tc-run__card')).toMatch(/overflow:\s*hidden/);
    const base = declarationsFor(TILE_CSS, '.tc-map__dots');
    expect(base).toMatch(/flex:\s*none/);
    expect(base).not.toMatch(/flex-wrap:\s*wrap/);
  });

  it('the strip wraps and is bounded by the column', () => {
    const d = declarationsFor(COLUMN_CSS, '.tc-run__card', '.tc-map__dots');
    expect(d).toMatch(/flex-wrap:\s*wrap/);
    expect(d).toMatch(/max-width:\s*100%/);
    // flex: none would keep it at its unwrapped width.
    expect(d).toMatch(/flex:\s*0 1 auto/);
    expect(d).toMatch(/min-width:\s*0/);
  });

  it('a nested loop\'s pass stack is bounded the same way', () => {
    const d = declarationsFor(COLUMN_CSS, '.tc-run__card', '.tc-map__passes');
    expect(d).toMatch(/max-width:\s*100%/);
    expect(d).toMatch(/min-width:\s*0/);
    expect(declarationsFor(COLUMN_CSS, '.tc-run__card', '.tc-map__pass'))
      .toMatch(/max-width:\s*100%/);
  });

  it('the count is not left alone on a wrapped line start without its dots', () => {
    // The trailing "n/m" stays readable wherever the last line breaks.
    expect(declarationsFor(COLUMN_CSS, '.tc-run__card', '.tc-map__dot-count'))
      .toMatch(/white-space:\s*nowrap/);
  });
});
