/**
 * @jest-environment jsdom
 *
 * The time signature is printed at the start of the piece and where the meter
 * changes -- not at the head of every system.  Clef and key signature ARE
 * repeated on each line; the meter is not.  The renderer used to call
 * stave.addTimeSignature on every system, so a wrapped 4/4 piece showed 4/4
 * on every line.
 *
 * Signatures are counted by their SMuFL digit glyphs: timeSig3 (U+E083) and
 * timeSig4 (U+E084).  "4/4" is two U+E084; "3/4" is one U+E083 + one U+E084.
 * Systems are counted by the treble clef (U+E050), which pairs every "not
 * re-printed" assertion with proof that the continuation lines were drawn.
 */

if (typeof (globalThis as any).structuredClone !== 'function') {
  (globalThis as any).structuredClone = (v: any) =>
    (v === undefined ? undefined : JSON.parse(JSON.stringify(v)));
}

import { renderMusicSpec, type MusicMeasure, type MusicSpec } from '../musicPlugin';

const SVG_NS = 'http://www.w3.org/2000/svg';
const makeSel = (node: any): any => {
  const sel: any = {};
  sel.append = (tag: string) => {
    const child = document.createElementNS(SVG_NS, tag);
    if (node && typeof node.appendChild === 'function') node.appendChild(child);
    return makeSel(child);
  };
  sel.attr = (k: string, v: any) => {
    if (node && typeof node.setAttribute === 'function') node.setAttribute(k, String(v));
    return sel;
  };
  sel.text = (t: any) => { if (node) node.textContent = String(t); return sel; };
  sel.style = () => sel;
  sel.classed = () => sel;
  sel.html = () => sel;
  return sel;
};
const d3Stub = { select: (el: any) => makeSel(el) };

let warnSpy: jest.SpyInstance;
beforeEach(() => { warnSpy = jest.spyOn(console, 'warn').mockImplementation(() => {}); });
afterEach(() => { warnSpy.mockRestore(); });

beforeAll(() => {
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const { Element } = require('vexflow');
  const CH = 8;
  Element.setTextMeasurementCanvas({
    getContext: () => ({
      font: '',
      measureText: (t: string) => ({
        width: (t ?? '').length * CH,
        actualBoundingBoxAscent: CH,
        actualBoundingBoxDescent: 2,
        actualBoundingBoxLeft: 0,
        actualBoundingBoxRight: (t ?? '').length * CH,
        fontBoundingBoxAscent: CH,
        fontBoundingBoxDescent: 2,
      }),
    }),
  });
});

const draw = async (spec: MusicSpec) => {
  const container = document.createElement('div');
  document.body.appendChild(container);
  await renderMusicSpec(container, spec, false, d3Stub);
  return container;
};

const glyphs = (c: HTMLElement) =>
  Array.from(c.querySelectorAll('text')).map((t) => t.textContent ?? '').join('');
const count = (c: HTMLElement, re: RegExp) => (glyphs(c).match(re) ?? []).length;
const trebleClefs = (c: HTMLElement) => count(c, /\ue050/g);
const bassClefs = (c: HTMLElement) => count(c, /\ue062/g);
const threes = (c: HTMLElement) => count(c, /\ue083/g);
const fours = (c: HTMLElement) => count(c, /\ue084/g);

/** n eighths: 8 fills a 4/4 bar and is wide enough to take a system alone. */
const eighths = (n: number): MusicMeasure => ({
  notes: Array.from({ length: n }, () => ({ keys: ['c/5'], duration: '8' })),
});

describe('time signature is printed once, then only where it changes', () => {
  it('an unchanged meter is not repeated on continuation systems', async () => {
    const c = await draw({
      type: 'music', timeSignature: '4/4',
      measures: [eighths(8), eighths(8), eighths(8)],
    });
    expect(trebleClefs(c)).toBe(3);      // three systems were drawn
    expect(fours(c)).toBe(2);            // one "4/4", on the first
  });

  it('the key signature is still repeated on every system', async () => {
    const c = await draw({
      type: 'music', keySignature: 'D', timeSignature: '4/4',
      measures: [eighths(8), eighths(8), eighths(8)],
    });
    expect(count(c, /\ue262/g)).toBe(6); // two sharps x three systems
    expect(fours(c)).toBe(2);
  });

  it('a change on the first bar of a system is printed there, and not again', async () => {
    const c = await draw({
      type: 'music', timeSignature: '4/4',
      measures: [
        eighths(8),
        { ...eighths(6), timeSignature: '3/4', systemBreak: true },
        { ...eighths(6), systemBreak: true },
      ],
    });
    expect(trebleClefs(c)).toBe(3);
    expect(threes(c)).toBe(1);           // "3/4" once, at system 2
    expect(fours(c)).toBe(3);            // "4/4" (2) + the 4 of "3/4" (1)
  });

  it('a change mid-line is printed there and not at the next system', async () => {
    const q = (): MusicMeasure => ({ notes: [{ keys: ['c/5'], duration: 'h' }] });
    const c = await draw({
      type: 'music', timeSignature: '4/4',
      measures: [q(), { ...q(), timeSignature: '3/4' }, { ...q(), systemBreak: true }],
    });
    expect(trebleClefs(c)).toBe(2);
    expect(threes(c)).toBe(1);
    expect(fours(c)).toBe(3);
  });

  it('a meter restated unchanged at a system start is not printed', async () => {
    const c = await draw({
      type: 'music', timeSignature: '4/4',
      measures: [eighths(8), { ...eighths(8), timeSignature: '4/4', systemBreak: true }],
    });
    expect(trebleClefs(c)).toBe(2);
    expect(fours(c)).toBe(2);
  });

  it('each staff of a grand staff prints it once', async () => {
    const c = await draw({
      type: 'music', timeSignature: '4/4',
      staves: [
        { clef: 'treble', measures: [eighths(8), eighths(8)] },
        { clef: 'bass', measures: [eighths(8), eighths(8)] },
      ],
    } as MusicSpec);
    expect(trebleClefs(c)).toBe(2);
    expect(bassClefs(c)).toBe(2);
    expect(fours(c)).toBe(4);            // one "4/4" per staff
  });

  it('a single-system score still opens with its meter', async () => {
    const c = await draw({ type: 'music', timeSignature: '3/4', measures: [eighths(6)] });
    expect(trebleClefs(c)).toBe(1);
    expect(threes(c)).toBe(1);
    expect(fours(c)).toBe(1);
  });
});
