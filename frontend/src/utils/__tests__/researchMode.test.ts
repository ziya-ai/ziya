/**
 * Research-mode selectors on the client (design/research-modes.md).
 *
 * The client resolves conversation -> folder -> project per selector and
 * sends the result with the turn; the server applies it
 * (app/utils/research_mode.py).  At the defaults nothing is sent.
 *
 * DIRECTION: utils/researchMode does not exist before this change.
 */
import * as fs from 'fs';
import * as path from 'path';

import {
  DEFAULTS, PRESETS, SELECTORS, armExhaustive, coerce, isArmed, layerPatch,
  presetNameFor, requestMode, resolveResearchMode, takeArmed,
} from '../researchMode';

describe('resolution', () => {
  it('is the defaults with no layers, and nothing is sent for them', () => {
    expect(resolveResearchMode([])).toEqual(DEFAULTS);
    expect(requestMode(resolveResearchMode([undefined, null, {}]))).toBeNull();
  });

  it('takes each selector from the most specific layer that sets it', () => {
    const mode = resolveResearchMode([
      { rigor: 'deep' },                          // conversation
      { rigor: 'quick', posture: 'propose' },     // folder
      { output: 'report', posture: 'act' },       // project
    ]);
    expect(mode).toEqual({ rigor: 'deep', evidence: 'off', posture: 'propose', output: 'report' });
    expect(requestMode(mode)).toEqual(mode);
  });

  it('drops unknown keys and values, and exhaustive from a saved layer', () => {
    expect(coerce({ rigor: 'deeper', tone: 'stern', output: 'brief' })).toEqual({ output: 'brief' });
    expect(resolveResearchMode([{ rigor: 'exhaustive' }, { rigor: 'deep' }]).rigor).toBe('deep');
    expect(coerce({ rigor: 'exhaustive' }, false)).toEqual({ rigor: 'exhaustive' });   // control
  });
});

describe('what is written to a layer', () => {
  it('keeps only what differs from the layers outside it', () => {
    expect(layerPatch(undefined, { ...DEFAULTS, rigor: 'deep' }, DEFAULTS)).toEqual({ rigor: 'deep' });
    expect(layerPatch({ rigor: 'deep' }, DEFAULTS, DEFAULTS)).toBeNull();
  });

  it('stores an explicit default when an outer layer says otherwise', () => {
    const outer = { ...DEFAULTS, rigor: 'deep' as const };
    expect(layerPatch(undefined, DEFAULTS, outer)).toEqual({ rigor: 'standard' });
  });

  it('never stores exhaustive', () => {
    expect(layerPatch(undefined, { ...DEFAULTS, rigor: 'exhaustive' }, DEFAULTS)).toBeNull();
  });
});

describe('exhaustive is armed for one send', () => {
  it('is taken once', () => {
    expect(isArmed('c1')).toBe(false);
    armExhaustive('c1', true);
    expect(isArmed('c1')).toBe(true);
    expect(isArmed('c2')).toBe(false);
    expect(takeArmed('c1')).toBe(true);
    expect(takeArmed('c1')).toBe(false);
    expect(isArmed('c1')).toBe(false);
  });

  it('can be disarmed without sending', () => {
    armExhaustive('c1', true);
    armExhaustive('c1', false);
    expect(takeArmed('c1')).toBe(false);
  });
});

describe('presets', () => {
  it('names a matching selection and nothing else', () => {
    expect(presetNameFor(DEFAULTS)).toBe('Default');
    expect(presetNameFor(PRESETS['Deep dive'])).toBe('Deep dive');
    expect(presetNameFor({ ...DEFAULTS, output: 'brief' })).toBeNull();
  });

  it('none selects exhaustive', () => {
    for (const p of Object.values(PRESETS)) expect(p.rigor).not.toBe('exhaustive');
  });
});

describe('the client and server agree on the vocabulary', () => {
  const py = fs.readFileSync(
    path.resolve(__dirname, '..', '..', '..', '..', 'app', 'utils', 'research_mode.py'), 'utf8');

  it('same values per selector, same defaults', () => {
    for (const [key, values] of Object.entries(SELECTORS)) {
      const line = new RegExp(`"${key}": \\(([^)]*)\\)`).exec(py)?.[1] ?? '';
      expect(line.match(/"([a-z]+)"/g)?.map(s => s.slice(1, -1))).toEqual([...values]);
    }
    const defaults = /DEFAULTS: Dict\[str, str\] = \{([^}]*)\}/.exec(py)?.[1] ?? '';
    for (const [key, value] of Object.entries(DEFAULTS)) {
      expect(defaults).toContain(`"${key}": "${value}"`);
    }
  });

  it('same preset names', () => {
    const block = py.slice(py.indexOf('PRESETS: Dict'), py.indexOf('@dataclass'));
    for (const name of Object.keys(PRESETS)) expect(block).toContain(`"${name}":`);
  });
});
