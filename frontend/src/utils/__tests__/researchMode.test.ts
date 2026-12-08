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
  DEEP_MAX_LEVELS, DEFAULTS, DEFAULT_LIMITS, LIMITS, PRESETS, SELECTORS, actionBoxShown, armExhaustive,
  armOverlay, armedOverlay, coerce, composerNote, isArmed, keepBoxes, layerPatch, limitRange, limitsFor,
  limitsText, liveTurn, markAgainst, modeLifetime, modeName, noteRunningTurn, planChoice, presetNameFor,
  readTurnMode, requestMode, resolveResearchMode, selectorSources, sendLabel, stampTurnMode, takeArmed,
  takeOverlay, turnMarkFor, turnStamp, withLimit, withoutKeys,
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
    // Exhaustive's limits are written out, so a kept Deep limit is not used for it.
    expect(armedOverlay('c4')).toEqual(
      { output: 'report', rigor: 'exhaustive', levels: '5', perRound: '0', rounds: '0' });
    armExhaustive('c4', false);
    expect(armedOverlay('c4')).toEqual({ output: 'report' });
    armOverlay('c4', null);
    expect(armedOverlay('c4')).toBeNull();
  });
});

describe('limits on child conversations', () => {
  const deep = { ...DEFAULTS, rigor: 'deep' as const };

  it('defaults per depth, and Deep never passes its own ceiling', () => {
    expect(limitsFor(deep)).toEqual({ levels: 1, perRound: 6, rounds: 2 });
    expect(limitsFor({ ...deep, levels: '5', perRound: '3' })).toEqual({ levels: DEEP_MAX_LEVELS, perRound: 3, rounds: 2 });
    expect(limitsFor({ ...DEFAULTS, rigor: 'exhaustive' })).toEqual({ levels: 5, perRound: 0, rounds: 0 });
    expect(limitRange(deep, 'levels')).toEqual([1, DEEP_MAX_LEVELS]);
    expect(limitRange(deep, 'perRound')).toEqual([1, 16]);                       // no "no limit" at Deep
    expect(limitRange({ ...DEFAULTS, rigor: 'exhaustive' }, 'perRound')).toEqual([0, 16]);
  });

  it('a limit at its default is not stored', () => {
    const two = withLimit(deep, 'levels', 2);
    expect(two).toEqual({ ...deep, levels: '2' });
    expect(withLimit(two, 'levels', 1)).toEqual(deep);
    expect(limitsText(deep)).toBe('');
    expect(limitsText({ ...two, rounds: '1' })).toBe('up to 6 per round, up to 1 round, up to 2 levels');
  });

  it('only valid values survive, as strings', () => {
    expect(coerce({ levels: 2, perRound: '4', rounds: '0' })).toEqual({ levels: '2', perRound: '4', rounds: '0' });
    expect(coerce({ levels: 0, perRound: 17, rounds: 'two' })).toEqual({});
  });

  it('for one question they are held and sent; kept, they are saved', () => {
    const next = { ...deep, levels: '2' };
    const once = planChoice(next, false, false, DEFAULTS);
    expect(once).toEqual({ pin: null, overlay: { rigor: 'deep', levels: '2' } });
    armOverlay('c5', once.overlay);
    expect(requestMode({ ...resolveResearchMode([once.pin]), ...takeOverlay('c5') })).toEqual(next);
    const kept = planChoice(next, true, false, DEFAULTS);
    expect(kept).toEqual({ pin: { rigor: 'deep', levels: '2' }, overlay: {} });
    expect(resolveResearchMode([kept.pin])).toEqual(next);
    // A limit-only change to a kept Deep is not lost as "no change".
    armOverlay('c5', { levels: '3' });
    expect(armedOverlay('c5')).toEqual({ levels: '3' });
    armOverlay('c5', null);
  });

  it("Exhaustive's limits are never kept, and the chip's × takes limits off", () => {
    const run = { ...DEFAULTS, rigor: 'exhaustive' as const, levels: '2', perRound: '4' };
    const plan = planChoice(run, true, true, DEFAULTS);
    expect(plan.pin).toBeNull();
    expect(plan.overlay).toEqual({ rigor: 'exhaustive', levels: '2', perRound: '4' });
    expect(withoutKeys({ rigor: 'deep', levels: '2' }, ['rigor', 'levels', 'perRound', 'rounds'])).toBeNull();
  });

  it('a limit held for this question unchecks Keep', () => {
    const src = selectorSources({ levels: '2' }, [{ rigor: 'deep' }, null, null]);
    expect(keepBoxes({ ...deep, levels: '2' }, src, true).keepAll).toBe(false);
    expect(keepBoxes(deep, selectorSources(null, [{ rigor: 'deep' }, null, null]), true).keepAll).toBe(true);   // control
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
    // A fresh pick from Act is for this question: nothing is kept unasked
    // (2026-12-07: a one-question Quick take left Look only on the conversation).
    const fresh = keepBoxes(DEFAULTS, selectorSources(null, [null, null, null]), false);
    expect(fresh).toEqual({ keepAll: false, keepAction: false });
    expect(planChoice(PRESETS['Quick take'], fresh.keepAll, fresh.keepAction, DEFAULTS).pin).toBeNull();
    expect(planChoice(PRESETS['Quick take'], false, true, DEFAULTS).pin).toEqual({ posture: 'investigate' });   // control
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

describe('an answer carries the mode its turn ran at', () => {
  // 2026-12-07: after a one-question Exhaustive in a Quick conversation
  // nothing said which answer ran at which depth.
  const quickMode = { ...DEFAULTS, rigor: 'quick' as const };
  const quick = turnStamp(quickMode, null);
  const exhaustive = turnStamp({ ...DEFAULTS, rigor: 'exhaustive' }, { rigor: 'exhaustive' });
  const standard = turnStamp(DEFAULTS, null);
  const a = (turnMode?: unknown, extra: object = {}) =>
    ({ role: 'assistant', content: 'x', turnStatus: 'complete', turnMode, ...extra });
  const h = { role: 'human', content: 'q' };

  it('the stamp is written at the defaults too, and says what was one question', () => {
    expect(standard).toEqual(DEFAULTS);
    expect(quick.oneShot).toBeUndefined();
    expect(exhaustive).toEqual({ ...DEFAULTS, rigor: 'exhaustive', oneShot: true });
    expect(readTurnMode(undefined)).toBeNull();
    expect(readTurnMode({ rigor: 'deep', junk: 1 })).toEqual({ ...DEFAULTS, rigor: 'deep' });
    expect(readTurnMode({ childOf: 'deep' })).toEqual({ ...DEFAULTS, childOf: 'deep' });
  });

  it('only responses of the turn are stamped, once', () => {
    const stamped = (m: { role: string; turnStatus?: string; heldForApply?: boolean; turnMode?: unknown }) =>
      stampTurnMode(m, quick).turnMode;
    expect(stamped({ role: 'assistant', turnStatus: 'complete' })).toBe(quick);
    expect(stamped({ role: 'assistant', heldForApply: true })).toBe(quick);
    const banner = { role: 'assistant' };                       // an error banner: no turnStatus
    expect(stampTurnMode(banner, quick)).toBe(banner);
    const human = { role: 'human', turnStatus: 'complete' };
    expect(stampTurnMode(human, quick)).toBe(human);
    expect(stampTurnMode({ role: 'assistant', turnStatus: 'complete', turnMode: exhaustive }, quick).turnMode)
      .toBe(exhaustive);
  });

  it('the pill appears where the mode changes, in both directions', () => {
    const messages = [h, a(quick), h, a(quick), h, a(exhaustive), h, a(quick), h, a(standard)];
    expect(messages.map((_, i) => turnMarkFor(messages, i)?.text ?? null)).toEqual([
      null, 'Quick',                                            // the first stamped answer
      null, null,                                               // unchanged: no pill
      null, 'Exhaustive · that question only',
      null, 'Quick',
      null, 'Standard',
    ]);
    expect(turnMarkFor(messages, 5)?.rigor).toBe('exhaustive');
    expect(turnMarkFor(messages, 5)?.details).toBe('This answer ran at:\nDepth: Exhaustive');
    expect(turnMarkFor(messages, 9)?.details).toContain('every setting at its default');
  });

  it('a conversation that starts in Deep and stays there has one pill', () => {
    const deep = turnStamp({ ...DEFAULTS, rigor: 'deep' }, null);
    const messages = [h, a(deep), h, a(deep), h, a(deep)];
    expect(messages.map((_, i) => turnMarkFor(messages, i)?.text ?? null))
      .toEqual([null, 'Deep', null, null, null, null]);
    expect(composerNote(messages, 'c8', { ...DEFAULTS, rigor: 'deep' })).toBeNull();
  });

  it('answers saved before the stamp show nothing, and do not count as a change', () => {
    const messages = [h, a(), h, a(standard), h, a(), h, a(quick)];
    expect(messages.map((_, i) => turnMarkFor(messages, i)?.text ?? null))
      .toEqual([null, null, null, null, null, null, null, 'Quick']);
    expect(markAgainst(null, quick)).toBeNull();
  });

  it('a child of a Deep investigation is named as an avenue', () => {
    expect(markAgainst(readTurnMode({ childOf: 'deep' }), null)?.text).toBe('Deep avenue');
  });

  it('the answer streaming now is marked from what this tab sent', () => {
    const messages = [h, a(quick), h];
    expect(liveTurn(messages, 'c9')).toEqual({ stamp: null, mark: null });
    noteRunningTurn('c9', exhaustive);
    expect(liveTurn(messages, 'c9').mark?.text).toBe('Exhaustive · that question only');
    expect(liveTurn(messages, 'other').mark).toBeNull();
    noteRunningTurn('c9', null);
    expect(liveTurn(messages, 'c9').mark).toBeNull();
    // A server-started turn: the stamp on its checkpoint, compared with
    // the answer before the checkpoint.
    const served = [h, a(quick), h, a({ ...DEFAULTS, rigor: 'deep' }, { turnStatus: 'streaming' })];
    expect(liveTurn(served, 'c9').mark?.text).toBe('Deep');
  });

  it('the composer note compares the answer on screen with the next question', () => {
    const messages = [h, a(quick), h, a(exhaustive)];
    // The reported case: at Quick, looking at an Exhaustive answer.
    expect(composerNote(messages, 'c7', quickMode)).toEqual({
      rigor: 'exhaustive', live: false, name: 'Exhaustive', oneShot: true, next: 'Quick' });
    // After the next Quick answer they match: no note.
    expect(composerNote([...messages, h, a(quick)], 'c7', quickMode)).toBeNull();
    // While streaming, the running turn is what is compared.
    noteRunningTurn('c7', exhaustive);
    expect(composerNote([h, a(quick), h], 'c7', quickMode)).toMatchObject({ live: true, name: 'Exhaustive' });
    noteRunningTurn('c7', null);
    expect(composerNote([h, a(quick), h], 'c7', quickMode)).toBeNull();
    // An unstamped last answer says nothing, even after a stamped one.
    expect(composerNote([h, a(exhaustive), h, a()], 'c7', quickMode)).toBeNull();
    expect(composerNote([], 'c7', quickMode)).toBeNull();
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

  it('same limits on child conversations', () => {
    for (const [key, [low, high]] of Object.entries(LIMITS)) expect(py).toContain(`"${key}": (${low}, ${high})`);
    for (const [rigor, d] of Object.entries(DEFAULT_LIMITS)) {
      expect(py).toContain(`"${rigor}": {"levels": ${d.levels}, "perRound": ${d.perRound}, "rounds": ${d.rounds}}`);
    }
    expect(py).toContain(`DEEP_MAX_LEVELS = ${DEEP_MAX_LEVELS}`);
  });

  it('same preset names', () => {
    const block = py.slice(py.indexOf('PRESETS: Dict'), py.indexOf('@dataclass'));
    for (const name of Object.keys(PRESETS)) expect(block).toContain(`"${name}":`);
  });
});
