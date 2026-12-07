/**
 * Curly double quotes inside an author-quoted label are text.
 *
 * Reported 2026-12-06: a flowchart node
 *
 *     C["composer line: 'latest activity 4m ago in “Deep one”'<br/>Show tree"]
 *
 * failed with `Expecting ... got 'STR'`. The unicode pass (priority 490)
 * rewrote every curly double quote to a straight one, so the label's string
 * ended at `in "`.
 *
 * DIRECTION: on the unpatched pass the label line holds four straight quotes
 * and no curly ones, so the first test fails without the fix. The delimiter
 * tests are the control: the conversion still happens where it is needed.
 */
import {
  preprocessDefinition,
  initMermaidEnhancer,
  straightenSmartQuotes,
} from '../mermaidEnhancer';

beforeAll(() => {
  initMermaidEnhancer();
});

const Q = String.fromCharCode(34);
const L = '\u201C';
const R = '\u201D';
const count = (s: string, ch: string) => s.split(ch).length - 1;

describe('curly quotes inside a straight-quoted label', () => {
  it('survive the whole preprocessing chain, and the label stays one string', () => {
    const def = [
      'flowchart LR',
      `  W[${Q}GET wait${Q}] --> C[${Q}composer line: 'latest activity 4m ago in ${L}Deep one${R}'<br/>Show tree${Q}]`,
    ].join('\n');
    const out = preprocessDefinition(def, 'flowchart');
    const line = out.split('\n').find(l => l.includes('Deep one')) ?? '';
    expect(line).toContain(`${L}Deep one${R}`);
    expect(line).not.toContain(`${Q}Deep one${Q}`);
    // Two strings on the line: four delimiters, none added inside a label.
    expect(count(line, Q)).toBe(4);
  });

  it('are kept by the pass itself', () => {
    const line = `C[${Q}say ${L}hi${R} now${Q}]`;
    expect(straightenSmartQuotes(line)).toBe(line);
  });
});

describe('curly quotes used as delimiters (control)', () => {
  it('become straight quotes', () => {
    expect(straightenSmartQuotes(`A[${L}label${R}] --> B`)).toBe(`A[${Q}label${Q}] --> B`);
  });

  it('are converted after a closed string on the same line', () => {
    expect(straightenSmartQuotes(`A[${Q}x${Q}] --> B[${L}y${R}]`))
      .toBe(`A[${Q}x${Q}] --> B[${Q}y${Q}]`);
  });

  it('curly single quotes always become straight', () => {
    expect(straightenSmartQuotes(`A[${Q}it\u2019s${Q}]`)).toBe(`A[${Q}it's${Q}]`);
  });
});
