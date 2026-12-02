/**
 * @jest-environment jsdom
 *
 * Fix 3.71: explicit `axis.values` that include fractions, with no format.
 *
 * Vega takes the label precision from the scale's domain span and tick count,
 * not from the listed values.  On a linear or symlog scale spanning tens the
 * precision is 0, so `values: [0, 0.1, 0.3, 1, 3, ...]` is labelled
 * "0, 0, 0, 1, 3, ..." (observed 2026-11-23 on a symlog loss chart; confirmed
 * against vega-scale's tickFormat for symlog and linear; log is unaffected).
 *
 * Contract: such an axis gets a format with as many decimals as its values
 * need.  An authored format, formatType or labelExpr is never replaced, and a
 * log axis is left alone.
 *
 * Seam: the last block runs the spec through the real vegaLitePlugin.render
 * and asserts on the spec handed to vega-embed.
 */
const mockEmbedded: any[] = [];
jest.mock('vega-embed', () => ({
  __esModule: true,
  default: async (el: HTMLElement, spec: any) => {
    mockEmbedded.push(JSON.parse(JSON.stringify(spec)));
    const doc = (globalThis as any).document;
    el.appendChild(doc.createElementNS('http://www.w3.org/2000/svg', 'svg'));
    return {
      view: {
        addSignalListener() {}, addEventListener() {}, width: () => 600, height: () => 220,
        runAsync: async () => {}, resize() { return this; }, signal() { return this; }, data: () => [],
      },
      spec, finalize() {},
    };
  },
}));

import { vegaLitePlugin, fixFractionalAxisValueLabels } from '../vegaLitePlugin';

const VALUES = [0, 0.1, 0.3, 1, 3, 10, 30, 100];

const yDef = (scale: any, axis: any = {}): any => ({
  field: 'v', type: 'quantitative', ...(scale ? { scale } : {}), axis: { values: VALUES, ...axis },
});

const view = (y: any): any => ({
  data: { values: [{ day: '11/02', v: 3.7 }, { day: '11/03', v: 0 }, { day: '11/04', v: 32.6 }] },
  mark: { type: 'line', point: true },
  encoding: { x: { field: 'day', type: 'nominal' }, y },
});

describe('fixFractionalAxisValueLabels', () => {
  it.each([
    ['symlog', { type: 'symlog', constant: 0.1 }],
    ['linear (no scale given)', undefined],
  ])('adds a one-decimal format on a %s axis', (_name, scale) => {
    const spec = view(yDef(scale));
    const msgs = fixFractionalAxisValueLabels(spec);
    expect(spec.encoding.y.axis.format).toBe(',.1~f');
    expect(msgs).toHaveLength(1);
    expect(msgs[0]).toContain('y');
  });

  it('uses as many decimals as the values need, ignoring float noise', () => {
    const spec = view(yDef(undefined, { values: [0, 0.125, 0.30000000000000004, 2] }));
    fixFractionalAxisValueLabels(spec);
    expect(spec.encoding.y.axis.format).toBe(',.3~f');
  });

  it.each([
    ['an authored format', { format: '.2f' }, 'format', '.2f'],
    ['an authored labelExpr', { labelExpr: "datum.value + '%'" }, 'format', undefined],
    ['an authored formatType', { formatType: 'myFmt' }, 'format', undefined],
  ])('leaves %s alone', (_name, axis, key, expected) => {
    const spec = view(yDef({ type: 'symlog' }, axis));
    expect(fixFractionalAxisValueLabels(spec)).toEqual([]);
    expect(spec.encoding.y.axis[key]).toBe(expected);
  });

  it('leaves a log axis and whole-number values alone', () => {
    const log = view(yDef({ type: 'log' }, { values: [0.1, 0.3, 1, 3] }));
    const whole = view(yDef({ type: 'symlog' }, { values: [0, 1, 3, 10] }));
    expect(fixFractionalAxisValueLabels(log)).toEqual([]);
    expect(fixFractionalAxisValueLabels(whole)).toEqual([]);
    expect(log.encoding.y.axis.format).toBeUndefined();
    expect(whole.encoding.y.axis.format).toBeUndefined();
  });

  it('reaches an axis defined in a layer', () => {
    const inner = view(yDef({ type: 'symlog' }));
    const spec = { data: inner.data, layer: [{ mark: inner.mark, encoding: inner.encoding }] };
    fixFractionalAxisValueLabels(spec);
    expect(spec.layer[0].encoding.y.axis.format).toBe(',.1~f');
  });
});

describe('through vegaLitePlugin.render', () => {
  beforeAll(() => {
    (global as any).ResizeObserver = class { observe() {} unobserve() {} disconnect() {} };
  });
  beforeEach(() => { mockEmbedded.length = 0; });

  async function embeddedFor(s: any) {
    const c = document.createElement('div');
    document.body.appendChild(c);
    await vegaLitePlugin.render(c, null, s, false);
    return mockEmbedded[mockEmbedded.length - 1];
  }

  it('the embedded symlog axis keeps its values and has the format', async () => {
    const out = await embeddedFor({
      $schema: 'https://vega.github.io/schema/vega-lite/v5.json',
      ...view(yDef({ type: 'symlog', constant: 0.1 })),
      width: 'container', height: 300,
    });
    expect(out.encoding.y.scale.type).toBe('symlog');          // the path ran
    expect(out.encoding.y.axis.values).toEqual(VALUES);
    expect(out.encoding.y.axis.format).toBe(',.1~f');
  });

  it('an authored format reaches vega-embed unchanged', async () => {
    const out = await embeddedFor({
      $schema: 'https://vega.github.io/schema/vega-lite/v5.json',
      ...view(yDef({ type: 'symlog', constant: 0.1 }, { format: '.2f' })),
      width: 'container', height: 300,
    });
    expect(out.encoding.y.axis.format).toBe('.2f');
  });
});
