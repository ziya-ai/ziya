/**
 * Legend labels cut although the spec asked for a wide limit and the chart
 * had room (reported 2026-12-19, a 15-figure HTML report).
 *
 * The reported spec set `config.legend: {labelFontSize: 18, labelLimit: 540}`
 * and a bottom, vertical colour legend.  LEGEND-FIT logged
 * `labelLimit 160 -> 339 (orient=bottom, pane=440px)` and the labels were cut
 * at about 35 characters in a chart drawn 1248px wide.  Three causes:
 *
 *   1. only `encoding.<ch>.legend.labelLimit` counted as authored, so the
 *      config limit was overwritten;
 *   2. labels were measured at the default 10px, not the 18px they are drawn
 *      in: 339px is the longest label at 10px;
 *   3. the pane was unmeasured (headless render page), and the 400px floor
 *      stood in for a 1280px viewport.
 *
 * DIRECTION: every test fails before the fix (the two helpers do not exist);
 * the seam block fails until vegaLitePlugin uses them.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  computeLegendLabelLimitPx, estimateTextWidthPx, resolveAuthoredLegendFit,
  unmeasuredPaneWidthPx, VEGA_LEGEND_LABEL_FONT_PX,
} from '../vegaTextFit';

// jest-canvas-mock measures a flat width per character; use the estimate.
let savedGetContext: any;
beforeAll(() => {
  savedGetContext = (HTMLCanvasElement.prototype as any).getContext;
  (HTMLCanvasElement.prototype as any).getContext = () => null;
});
afterAll(() => {
  (HTMLCanvasElement.prototype as any).getContext = savedGetContext;
});

const LABELS = [
  '1 Target (15 ms)',
  '2 No memory of past error: ratio 0.71 needs a standing error (8.5 ms)',
  '3 Report age and path delay x unused frames (10.7 ms)',
];
const REPORTED_CHANNEL = { orient: 'bottom', direction: 'vertical' };
const REPORTED_CONFIG = { labelFontSize: 18, labelLimit: 540 };

describe('resolveAuthoredLegendFit', () => {
  it('reported spec: the config labelLimit and font size are the author\'s', () => {
    expect(resolveAuthoredLegendFit(REPORTED_CHANNEL, REPORTED_CONFIG)).toEqual({
      labelLimit: 540, fontPx: 18, orient: 'bottom', columns: 1,
    });
  });

  it('the channel wins over config, key by key', () => {
    const fit = resolveAuthoredLegendFit(
      { labelLimit: 300, orient: 'top' }, { labelLimit: 540, labelFontSize: 14, orient: 'bottom', columns: 2 });
    expect(fit).toEqual({ labelLimit: 300, fontPx: 14, orient: 'top', columns: 2 });
  });

  it('0 (never truncate) is an authored limit, in either place', () => {
    expect(resolveAuthoredLegendFit({ labelLimit: 0 }, {}).labelLimit).toBe(0);
    expect(resolveAuthoredLegendFit({}, { labelLimit: 0 }).labelLimit).toBe(0);
  });

  it('nothing authored: no limit, Vega defaults', () => {
    for (const [ch, cfg] of [[undefined, undefined], [{}, {}], [true, null], [{ labelLimit: '9' }, {}]] as any[]) {
      expect(resolveAuthoredLegendFit(ch, cfg)).toEqual({
        labelLimit: null, fontPx: VEGA_LEGEND_LABEL_FONT_PX, orient: 'right', columns: 1,
      });
    }
  });

  it('direction vertical is one label per row whatever columns says', () => {
    expect(resolveAuthoredLegendFit({ direction: 'vertical' }, { columns: 3 }).columns).toBe(1);
    expect(resolveAuthoredLegendFit({}, { columns: 3 }).columns).toBe(3);           // positive pair
    expect(resolveAuthoredLegendFit({ columns: 2, direction: 'horizontal' }, {}).columns).toBe(2);
  });
});

describe('fitted limit when none is authored', () => {
  const fit = (fontPx: number, pane: number) => computeLegendLabelLimitPx({
    labels: LABELS, containerWidthPx: pane, orient: 'bottom', columns: 1, fontPx,
  });

  it('is measured in the font the labels are drawn in', () => {
    const longestAt18 = estimateTextWidthPx(LABELS[1], 18);
    const at18 = fit(18, 1280);
    expect(at18).toBeGreaterThan(longestAt18);                 // the longest label fits
    // What the reported render did: 10px measure, so the 18px label is cut.
    expect(fit(VEGA_LEGEND_LABEL_FONT_PX, 1280)).toBeLessThan(longestAt18);
  });

  it('the unmeasured 440px pane cannot hold the 18px label; the viewport can', () => {
    const longestAt18 = estimateTextWidthPx(LABELS[1], 18);
    expect(fit(18, 440)).toBeLessThan(longestAt18);
    expect(fit(18, unmeasuredPaneWidthPxWithViewport(1280, 440))).toBeGreaterThan(longestAt18);
  });
});

function unmeasuredPaneWidthPxWithViewport(viewport: number, fallback: number): number {
  const el = document.documentElement;
  Object.defineProperty(el, 'clientWidth', { configurable: true, get: () => viewport });
  try {
    return unmeasuredPaneWidthPx(fallback);
  } finally {
    delete (el as any).clientWidth;
  }
}

describe('unmeasuredPaneWidthPx', () => {
  it('uses the viewport when it is wider than the fallback', () => {
    expect(unmeasuredPaneWidthPxWithViewport(1280, 440)).toBe(1280);
  });
  it('keeps the fallback when the viewport is unknown or narrower', () => {
    expect(unmeasuredPaneWidthPx(440)).toBe(440);              // jsdom: clientWidth 0
    expect(unmeasuredPaneWidthPxWithViewport(320, 440)).toBe(440);
  });
});

describe('seam: vegaLitePlugin LEGEND-FIT uses the helpers', () => {
  const src = fs.readFileSync(path.join(__dirname, '..', 'vegaLitePlugin.ts'), 'utf8');
  const start = src.indexOf('const applyLegendWrapping');
  const body = src.slice(start, src.indexOf('// Get the main data source', start));

  it('found the pass', () => {
    expect(start).toBeGreaterThan(0);
    expect(body).toContain('LEGEND-FIT');
  });
  it('reads the authored limit from the channel and config.legend', () => {
    expect(body).toMatch(/resolveAuthoredLegendFit\(\s*authoredLegend\s*,\s*spec\.config\?\.legend\s*\)/);
    expect(body).not.toMatch(/typeof authoredLegend\.labelLimit === 'number'/);
  });
  it('measures in the authored font and fits to the legend width, not the 400px floor', () => {
    expect(body).toMatch(/fontPx:\s*authoredFit\.fontPx/);
    expect(body).toMatch(/containerWidthPx:\s*legendFitWidthPx/);
    expect(src).toMatch(/const legendFitWidthPx[\s\S]{0,200}unmeasuredPaneWidthPx\(fitWidthPx\)/);
  });
});
