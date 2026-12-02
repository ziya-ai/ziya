/**
 * Wiring tests for follow-mode.
 *
 * The policy is covered in followMode.test.ts and the rendered pane in
 * followRunFocus.test.tsx.  These assert the TILE and the pane are
 * connected, because each interesting failure is a wiring failure: a
 * handler not passed, a selection that is not cleared on an attempt
 * switch, a default that is computed but not shown.
 *
 * History.  Written 2026-08-04 against a design that was never built
 * (`./followMode`, a `FocusMode` state in the tile, `.tc-focus__mode`
 * styles).  Following shipped 2026-11-17..19 as: `focus === null` means
 * following, RunThreadPane shows `defaultFocus(...)` for it, and a
 * "follow run" button clears the selection.  Each original assertion is
 * kept in the form that design has; two are reversed on purpose and say
 * so.
 *
 * Source assertions: the tile needs a ProjectContext, a WebSocket, three
 * API modules and a live run before it renders anything.
 */

import * as fs from 'fs';
import * as path from 'path';

const read = (f: string) => fs.readFileSync(path.resolve(__dirname, '..', f), 'utf-8');
const TILE = read('TaskCardInlineTile.tsx');
const PANE = read('RunThreadPane.tsx');
const CSS = read('run-transcript.css');

/** Text from `start` to the next `end` after it. */
function slice(src: string, start: string, end: string): string {
  const s = src.indexOf(start);
  expect(s).toBeGreaterThan(-1);
  const e = src.indexOf(end, s + start.length);
  expect(e).toBeGreaterThan(s);
  return src.slice(s, e);
}

describe('the pane consults the follow policy', () => {
  it('imports the policy rather than re-deriving a target', () => {
    expect(PANE).toMatch(/import \{[^}]*\bdefaultFocus\b[^}]*\} from '\.\/deckRunPaneModel'/);
  });

  it('shows the derived target when nothing is selected', () => {
    const shown = slice(PANE, 'const shown = useMemo', 'const bucket = useMemo');
    expect(shown).toMatch(/if \(!focus\) \{\s*return defaultFocus\(sections, run, runningByBlock,/);
  });

  it('passes the lane being followed, so the pane does not jump between lanes', () => {
    const shown = slice(PANE, 'const shown = useMemo', 'const bucket = useMemo');
    expect(shown).toMatch(/\{ activity, keep: followedRef\.current \}/);
    // A selection ends following; the next follow joins afresh.
    expect(shown).toMatch(/followedRef\.current = focus \? null : \(shown\?\.blockId \?\? null\)/);
  });

  it('keys the derivation on the inputs, not on the whole live object', () => {
    // `live` changes on every text delta; the target changes at stage
    // boundaries.
    const shown = slice(PANE, 'const shown = useMemo', 'const bucket = useMemo');
    expect(shown).toMatch(/\}, \[focus, sections, run, runningByBlock, activity\]\);/);
    expect(shown).not.toMatch(/\[[^\]]*\blive\b[^\]]*\]\);/);
  });
});

describe('the tile starts out following', () => {
  it('holds the selection in state, initially none', () => {
    // No selection is what following is: a live run shows work at once.
    // The type contains ';', so scope to the next state declaration.
    const decl = slice(TILE, 'const [focus, setFocus] = useState<', 'const [iterArtifact');
    expect(decl).toMatch(/\| null>\(null\);\s*$/);
  });

  it('mounts the pane with the selection and both handlers', () => {
    const pane = slice(TILE, '<RunThreadPane', 'storageKey=');
    expect(pane).toMatch(/focus=\{focus\}/);
    expect(pane).toMatch(/onFocus=\{onFocus\}/);
    expect(pane).toMatch(/onFollow=\{clearFocus\}/);
    expect(pane).toMatch(/isLive=\{isLive\}/);
  });
});

describe('a manual click selects, so the run cannot drag the view away', () => {
  it('row/dot focus sets the selection', () => {
    const onFocus = slice(TILE, 'const onFocus = useCallback', 'const clearFocus = useCallback');
    expect(onFocus).toMatch(/setFocus\(prev =>/);
    expect(onFocus).toMatch(/: \{ blockId, index, passKey \}\);/);
  });

  it('the map reports clicks through the same handler', () => {
    const map = slice(TILE, '<TaskRunMap', 'onResumeFrom=');
    expect(map).toMatch(/onFocus=\{onFocus\}/);
  });

  it('"Whole run" returns to following (reversed from the 2026-08 design)', () => {
    // The unbuilt design pinned on "Whole run".  As built, clearing the
    // selection IS following, and the pane shows the run's default.
    const clearFocus = slice(TILE, 'const clearFocus = useCallback', '}, []);');
    expect(clearFocus).toMatch(/setFocus\(null\)/);
    expect(TILE).toMatch(/className="tc-focus__crumb" onClick=\{clearFocus\}/);
  });
});

describe('the way back exists and is honest', () => {
  const head = slice(PANE, 'data-testid="run-pane-head"', 'className="tc-run__body"');

  it('is offered only while something is selected', () => {
    expect(head).toMatch(/\{focus && \(\s*<button type="button" className="tc-run__follow"/);
  });

  it('acts at once through the handler the tile passed', () => {
    expect(head).toMatch(/onClick=\{onFollow\}/);
  });

  it('says "follow run" only while the run is live', () => {
    // On a finished run there is no "now" to follow; the same control
    // reads "show run log" (decided 2026-11-19; the 2026-08 design hid it).
    expect(head).toMatch(/\{isLive \? 'follow run' : 'show run log'\}/);
  });
});

describe('the selection is scoped to the attempt being viewed', () => {
  it('is cleared when switching attempts', () => {
    const selectAttempt = slice(TILE, 'const selectAttempt = useCallback', '}, [clearLive]);');
    expect(selectAttempt).toMatch(/setFocus\(null\)/);
  });
});

describe('follow control styling', () => {
  it('defines the control', () => {
    expect(CSS).toMatch(/\.tc-run__follow\s*\{/);
  });

  it('is not hover-revealed', () => {
    // It appears exactly when the view is known to be stale.  It is a
    // <button> (keyboard-reachable) and no rule hides it at rest.
    const rule = CSS.match(/\.tc-run__follow\s*\{([^}]*)\}/);
    expect(rule).not.toBeNull();
    expect(rule![1]).not.toMatch(/opacity:\s*0\b|display:\s*none|visibility:\s*hidden|outline:\s*(none|0)\b/);
  });

  it('sits on the pane header row', () => {
    const m = CSS.match(/\.tc-run__pane-head\s*\{([^}]*)\}/);
    expect(m).not.toBeNull();
    expect(m![1]).toMatch(/display:\s*flex/);
  });
});
