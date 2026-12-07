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
  DEFAULTS, PRESETS, SELECTORS, actionBoxShown, armExhaustive, armOverlay, armedOverlay, coerce,
  isArmed, keepBoxes, layerPatch, modeLifetime, modeName, planChoice, presetNameFor, requestMode,
  resolveResearchMode, selectorSources, sendLabel, takeArmed, takeOverlay, withoutKeys,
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

describe('a choice is for the next question unless kept', () => {
  // 2026-12-04: a Quick picked for one question stayed on for the
  // conversation and was copied into its forks and children.
  it('one question: nothing is saved, the choice is held and spent once', () => {
    const plan = planChoice(PRESETS['Quick take'], false, false, DEFAULTS);
    expect(plan.pin).toBeNull();
    expect(plan.overlay).toEqual({ rigor: 'quick', posture: 'investigate', output: 'brief' });
    armOverlay('c3', plan.overlay);
    expect(armedOverlay('c3')).toEqual(plan.overlay);
    expect(takeOverlay('c3')).toEqual(plan.overlay);
    expect(takeOverlay('c3')).toBeNull();
  });

  it('kept: saved on the conversation and nothing held', () => {
    const plan = planChoice(PRESETS['Deep dive'], true, true, DEFAULTS);
    expect(plan.pin).toEqual({ rigor: 'deep', evidence: 'cited', posture: 'investigate' });
    expect(plan.overlay).toEqual({});
  });

  it('a restricted Action is kept by itself; the depth is still one question', () => {
    const plan = planChoice(PRESETS['Deep dive'], false, true, DEFAULTS);
    expect(plan.pin).toEqual({ posture: 'investigate' });
    expect(plan.overlay).toEqual({ rigor: 'deep', evidence: 'cited' });
    // ... and with its box unchecked, Action is one question too.
    expect(planChoice(PRESETS['Deep dive'], false, false, DEFAULTS).pin).toBeNull();
  });

  it('a one-question Standard over a kept Deep unpins it', () => {
    const plan = planChoice(DEFAULTS, false, true, DEFAULTS);
    expect(plan).toEqual({ pin: null, overlay: {} });
  });

  it('Exhaustive is never kept', () => {
    const plan = planChoice({ ...DEFAULTS, rigor: 'exhaustive', evidence: 'cited' }, true, true, DEFAULTS);
    expect(plan.pin).toEqual({ evidence: 'cited' });
    expect(plan.overlay).toEqual({ rigor: 'exhaustive' });
  });

  it('armExhaustive leaves the rest of the held choice in place', () => {
    armOverlay('c4', { output: 'report' });
    armExhaustive('c4', true);
    expect(armedOverlay('c4')).toEqual({ output: 'report', rigor: 'exhaustive' });
    armExhaustive('c4', false);
    expect(armedOverlay('c4')).toEqual({ output: 'report' });
    armOverlay('c4', null);
    expect(armedOverlay('c4')).toBeNull();
  });
});

describe('the keep boxes open on what is kept now', () => {
  const lookOnly = { ...DEFAULTS, posture: 'investigate' as const };

  it('kept on the conversation, then unkept: the Action box follows', () => {
    const kept = selectorSources(null, [{ posture: 'investigate' }, null, null]);
    expect(keepBoxes(lookOnly, kept, true)).toEqual({ keepAll: true, keepAction: true });
    // What unchecking the Action box writes ...
    const plan = planChoice(lookOnly, false, false, DEFAULTS);
    expect(plan).toEqual({ pin: null, overlay: { posture: 'investigate' } });
    // ... and how the boxes open afterwards: nothing is kept.
    const held = selectorSources(plan.overlay, [plan.pin, null, null]);
    expect(keepBoxes(lookOnly, held, false)).toEqual({ keepAll: false, keepAction: false });
    expect(actionBoxShown(lookOnly, held)).toBe(true);
  });

  it('Keep is unchecked while any part is for this question only', () => {
    const src = selectorSources({ rigor: 'deep', evidence: 'cited' }, [{ posture: 'investigate' }, null, null]);
    expect(keepBoxes(PRESETS['Deep dive'], src, true)).toEqual({ keepAll: false, keepAction: true });
  });

  it('no Action box at Act, or for a folder or project default', () => {
    expect(actionBoxShown(DEFAULTS, selectorSources(null, [null, null, null]))).toBe(false);
    expect(actionBoxShown(lookOnly, selectorSources(null, [null, { posture: 'investigate' }, null]))).toBe(false);
    expect(actionBoxShown(lookOnly, selectorSources(null, [null, null, { posture: 'investigate' }]))).toBe(false);
    // A fresh pick from Act: the box opens checked, so a new Look only is kept.
    expect(keepBoxes(DEFAULTS, selectorSources(null, [null, null, null]), false).keepAction).toBe(true);
  });
});

describe('the chip says where the mode came from', () => {
  it('per selector: this question, then conversation, folder, project', () => {
    const src = selectorSources({ rigor: 'deep' },
      [{ posture: 'investigate' }, { output: 'brief' }, { evidence: 'cited', rigor: 'quick' }]);
    expect(src).toEqual({ rigor: 'question', posture: 'conversation', output: 'folder', evidence: 'project' });
    expect(selectorSources(null, [null, null, null]).rigor).toBe('default');
  });

  it('a mode lasts as long as its longest-lived part', () => {
    const mode = { ...DEFAULTS, rigor: 'deep' as const, posture: 'investigate' as const };
    const src = selectorSources({ rigor: 'deep' }, [{ posture: 'investigate' }, null, null]);
    expect(modeLifetime(mode, src)).toBe('conversation');
    expect(modeLifetime({ ...DEFAULTS, rigor: 'deep' }, src)).toBe('question');
  });

  it('names a preset, a single changed value, or Custom', () => {
    expect(modeName(DEFAULTS)).toBe('Standard');
    expect(modeName(PRESETS.RCA)).toBe('Root cause');
    expect(modeName({ ...DEFAULTS, posture: 'investigate' })).toBe('Look only');
    expect(modeName({ ...DEFAULTS, rigor: 'deep', output: 'brief' })).toBe('Custom');
    expect(modeName({ ...DEFAULTS, rigor: 'exhaustive' })).toBe('Exhaustive');
    expect(sendLabel('standard')).toBe('Send');
    expect(sendLabel('deep')).toBe('Send deep');
  });
});

describe('the × takes the mode off the layers that set it', () => {
  it('removes those selectors and keeps the rest', () => {
    expect(withoutKeys({ rigor: 'quick', evidence: 'cited' }, ['rigor'])).toEqual({ evidence: 'cited' });
    expect(withoutKeys({ rigor: 'quick' }, ['rigor', 'output'])).toBeNull();
    expect(withoutKeys({ evidence: 'cited' }, ['rigor'])).toBeUndefined();   // nothing to write
    expect(withoutKeys(null, ['rigor'])).toBeUndefined();
  });

  it('cleared from every layer, the mode is back at the defaults', () => {
    const layers = [{ rigor: 'quick' }, { rigor: 'quick' }, { rigor: 'quick', output: 'brief' }];
    const keys = ['rigor', 'output'] as const;
    const cleared = layers.map(l => { const v = withoutKeys(l, [...keys]); return v === undefined ? l : v; });
    expect(resolveResearchMode(cleared)).toEqual(DEFAULTS);
    // Control: the conversation alone leaves the folder's Quick on.
    expect(resolveResearchMode([withoutKeys(layers[0], [...keys]), layers[1], layers[2]]).rigor).toBe('quick');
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
