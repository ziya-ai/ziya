/**
 * @jest-environment jsdom
 *
 * A calculate that derives the x label from a raw column (`as: "d"`) and one
 * that relabels the fold key (`as: "s"`) must both survive preprocessing when
 * the data is inline.  Observed 2026-11-23: a fold line chart came out with
 * `x.field` and `color.field` rewritten to the fold outputs, so the value was
 * plotted against itself and every series fell on the diagonal.
 *
 * Seam: the real vegaLitePlugin.render, asserting on the spec handed to
 * vega-embed.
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

import { vegaLitePlugin } from '../vegaLitePlugin';

const values = [
  { group: 'AEB-Testers', day: 1113, ul_mean: 29.34, ul_adj: 0.66, dl_mean: 1.44, dl_adj: 1.02 },
  { group: 'Brewster', day: 1102, ul_mean: 4.46, ul_adj: 3.72, dl_mean: 1.11, dl_adj: 0.28 },
  { group: 'Brewster', day: 1103, ul_mean: 3.93, ul_adj: 3.35, dl_mean: 1.08, dl_adj: 0.3 },
  { group: 'Brewster', day: 1104, ul_mean: 3.05, ul_adj: 2.75, dl_mean: 1.12, dl_adj: 0.29 },
];

const spec = (xType: string, tooltipTypes: boolean) => ({
  $schema: 'https://vega.github.io/schema/vega-lite/v5.json',
  title: 'Brewster mean loss by PT day: as-sent measure vs adjusted (log scale)',
  data: { values },
  transform: [
    { filter: "datum.group == 'Brewster'" },
    { calculate: "'11/' + substring(toString(datum.day), 2, 4)", as: 'd' },
    { fold: ['ul_mean', 'ul_adj', 'dl_mean', 'dl_adj'], as: ['series', 'v'] },
    {
      calculate: "{'ul_mean':'UL as sent','ul_adj':'UL adjusted','dl_mean':'DL as sent','dl_adj':'DL adjusted'}[datum.series]",
      as: 's',
    },
  ],
  mark: { type: 'line', point: true },
  encoding: {
    x: { field: 'd', type: xType, title: 'PT day', axis: { labelAngle: -45 } },
    y: { field: 'v', type: 'quantitative', scale: { type: 'log' }, title: 'loss %' },
    color: { field: 's', type: 'nominal', title: null },
    strokeDash: {
      condition: { test: "indexof(datum.s,'adjusted')>=0", value: [4, 3] },
      value: [1, 0],
    },
    tooltip: tooltipTypes
      ? [{ field: 's', type: 'nominal' }, { field: 'd', type: 'nominal' }, { field: 'v', type: 'quantitative' }]
      : [{ field: 's' }, { field: 'd' }, { field: 'v' }],
  },
  width: 'container',
  height: 280,
});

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

describe.each([['ordinal', true], ['nominal', true], ['ordinal', false]] as const)(
  'fold + calculate line chart (x type %s, tooltip types %s)', (xType, tooltipTypes) => {
    it('the chart was embedded with its fold intact (the path ran)', async () => {
      const out = await embeddedFor(spec(xType, tooltipTypes));
      expect(out.transform.some((t: any) => Array.isArray(t.fold))).toBe(true);
      expect(out.encoding.y.field).toBe('v');
    });

    it('x stays on the calculated day label, not the fold value', async () => {
      const out = await embeddedFor(spec(xType, tooltipTypes));
      expect(out.encoding.x.field).toBe('d');
    });

    it('color stays on the calculated series label, not the raw fold key', async () => {
      const out = await embeddedFor(spec(xType, tooltipTypes));
      expect(out.encoding.color.field).toBe('s');
    });

    it('tooltip fields are left on the names the author gave', async () => {
      const out = await embeddedFor(spec(xType, tooltipTypes));
      expect(out.encoding.tooltip.map((t: any) => t.field)).toEqual(['s', 'd', 'v']);
      // An authored type is kept.  An untyped item gets Vega-Lite's own
      // default for the channel (nominal), which is not asserted here.
      if (tooltipTypes) {
        expect(out.encoding.tooltip.find((t: any) => t.field === 'v').type).toBe('quantitative');
      }
    });
  },
);
