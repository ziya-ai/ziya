/**
 * Fix 3.7 / Fix 3.8: log-scale preprocessing (design/harness-small-items.md §3).
 *
 * Defect (reproduced 2026-10-02 with render_diagram): Fix 3.7 deleted an
 * authored `scale.type: "log"` whenever max/min of the channel's `field` was
 * below 100. It read only that field, ignoring x2/y2 and sibling layers that
 * share the scale, so a rule from 5 to 25,000 was judged by its low ends (4x)
 * and drawn on a linear axis. It also skipped layers nested in concat children.
 *
 * Contract now:
 *   - an authored log scale is never removed because of the data range;
 *   - log -> symlog only when some value on the SCALE (field, x2/y2, every
 *     layer sharing it, numeric datums) is <= 0;
 *   - Fix 3.8 leaves a pre-logged axis with an axis.labelExpr alone.
 *
 * Each "keeps log" case is paired with a case that must still convert, so a
 * pass that does nothing cannot satisfy the suite.
 */
import * as fs from 'fs';
import * as path from 'path';
import { fixLogScales, convertManualLogAxes } from '../vegaLitePlugin';

const ruleSpec = (hi: number[]): any => ({
  data: { values: [{ lo: 5, hi: hi[0], r: 'a' }, { lo: 20, hi: hi[1], r: 'b' }] },
  mark: 'rule',
  encoding: {
    y: { field: 'r', type: 'nominal' },
    x: { field: 'lo', type: 'quantitative', scale: { type: 'log' } },
    x2: { field: 'hi' },
  },
});

const twoLayer = (pointValues: number[]): any => ({
  data: { values: pointValues.map((v, i) => ({ lo: 5 + i, hi: 25000, v, r: `r${i}` })) },
  encoding: { y: { field: 'r', type: 'nominal' } },
  layer: [
    {
      mark: 'rule',
      encoding: {
        x: { field: 'lo', type: 'quantitative', scale: { type: 'log' } },
        x2: { field: 'hi' },
      },
    },
    { mark: 'point', encoding: { x: { field: 'v', type: 'quantitative' } } },
  ],
});

describe('fixLogScales: authored log survives a small per-field range', () => {
  it('keeps log on the repro rule (x spans 4x, x2 reaches 25,000)', () => {
    const spec = ruleSpec([25000, 900]);
    expect(fixLogScales(spec)).toEqual([]);
    expect(spec.encoding.x.scale.type).toBe('log');
  });

  it('keeps log when every field on the scale spans < 100x (range is never a reason)', () => {
    const spec = ruleSpec([30, 40]);
    expect(fixLogScales(spec)).toEqual([]);
    expect(spec.encoding.x.scale.type).toBe('log');
  });

  it('keeps log on a top-level two-layer spec with log declared on one layer', () => {
    const spec = twoLayer([7, 12]);
    expect(fixLogScales(spec)).toEqual([]);
    expect(spec.layer[0].encoding.x.scale.type).toBe('log');
  });
});

describe('fixLogScales: log -> symlog when a value on the scale is <= 0', () => {
  it('converts when the 0 is only in x2', () => {
    const spec = ruleSpec([25000, 0]);
    const msgs = fixLogScales(spec);
    expect(spec.encoding.x.scale.type).toBe('symlog');
    expect(msgs).toHaveLength(1);
    expect(msgs[0]).toMatch(/Converted x log scale to symlog at top level/);
  });

  it('converts when the <= 0 value is only in the sibling layer', () => {
    const spec = twoLayer([7, -3]);
    const msgs = fixLogScales(spec);
    expect(spec.layer[0].encoding.x.scale.type).toBe('symlog');
    expect(msgs).toHaveLength(1);
  });

  it('converts a shared parent declaration, not a per-layer copy', () => {
    const spec: any = {
      data: { values: [{ a: 0, b: 10 }] },
      encoding: { x: { field: 'a', type: 'quantitative', scale: { type: 'log' } } },
      layer: [{ mark: 'point' }, { mark: 'tick' }],
    };
    fixLogScales(spec);
    expect(spec.encoding.x.scale.type).toBe('symlog');
    expect(spec.layer[0].encoding).toBeUndefined();
    expect(spec.layer[1].encoding).toBeUndefined();
  });

  it('counts a numeric datum on the secondary channel', () => {
    const spec: any = {
      data: { values: [{ lo: 5 }] },
      mark: 'rule',
      encoding: {
        x: { field: 'lo', type: 'quantitative', scale: { type: 'log' } },
        x2: { datum: 0 },
      },
    };
    fixLogScales(spec);
    expect(spec.encoding.x.scale.type).toBe('symlog');
  });

  it('counts numeric strings and handles y/y2', () => {
    const spec: any = {
      data: { values: [{ v: '0' }, { v: '50' }] },
      mark: 'bar',
      encoding: { y: { field: 'v', type: 'quantitative', scale: { type: 'log' } } },
    };
    expect(fixLogScales(spec)[0]).toMatch(/Converted y log scale/);
    expect(spec.encoding.y.scale.type).toBe('symlog');
  });
});

describe('fixLogScales: traversal', () => {
  const concatWithLayers = (v: number): any => ({
    data: { values: [{ lo: 5, hi: 25000, v, r: 'a' }] },
    vconcat: [{
      encoding: { y: { field: 'r', type: 'nominal' } },
      layer: [
        { mark: 'rule', encoding: { x: { field: 'lo', type: 'quantitative', scale: { type: 'log' } }, x2: { field: 'hi' } } },
        { mark: 'point', encoding: { x: { field: 'v', type: 'quantitative', scale: { type: 'log' } } } },
      ],
    }],
  });

  it('visits layers inside a concat child, using inherited data', () => {
    const spec = concatWithLayers(0);
    const msgs = fixLogScales(spec);
    expect(spec.vconcat[0].layer[0].encoding.x.scale.type).toBe('symlog');
    expect(spec.vconcat[0].layer[1].encoding.x.scale.type).toBe('symlog');
    expect(msgs).toEqual([expect.stringMatching(/at vconcat\[0\] /)]);
  });

  it('leaves the same concat spec alone when every value is positive', () => {
    const spec = concatWithLayers(3);
    expect(fixLogScales(spec)).toEqual([]);
    expect(spec.vconcat[0].layer[0].encoding.x.scale.type).toBe('log');
  });

  it('gives concat siblings separate scales', () => {
    const spec: any = {
      hconcat: [
        { data: { values: [{ a: 0 }] }, mark: 'point', encoding: { x: { field: 'a', type: 'quantitative', scale: { type: 'log' } } } },
        { data: { values: [{ a: 3 }] }, mark: 'point', encoding: { x: { field: 'a', type: 'quantitative', scale: { type: 'log' } } } },
      ],
    };
    fixLogScales(spec);
    expect(spec.hconcat[0].encoding.x.scale.type).toBe('symlog');
    expect(spec.hconcat[1].encoding.x.scale.type).toBe('log');
  });

  it('visits a facet sub-spec with inherited data', () => {
    const spec: any = {
      data: { values: [{ a: 0, g: 'x' }] },
      facet: { field: 'g', type: 'nominal' },
      spec: { mark: 'point', encoding: { x: { field: 'a', type: 'quantitative', scale: { type: 'log' } } } },
    };
    fixLogScales(spec);
    expect(spec.spec.encoding.x.scale.type).toBe('symlog');
  });

  it('with resolve.scale independent, converts only the layer that has the 0', () => {
    const spec: any = {
      data: { values: [{ a: 0, b: 10 }] },
      resolve: { scale: { x: 'independent' } },
      encoding: { x: { type: 'quantitative', scale: { type: 'log' } } },
      layer: [
        { mark: 'point', encoding: { x: { field: 'a', type: 'quantitative', scale: { type: 'log' } } } },
        { mark: 'point', encoding: { x: { field: 'b', type: 'quantitative', scale: { type: 'log' } } } },
      ],
    };
    fixLogScales(spec);
    expect(spec.layer[0].encoding.x.scale.type).toBe('symlog');
    expect(spec.layer[1].encoding.x.scale.type).toBe('log');
  });

  it('overrides an inherited declaration locally when the parent resolves independently', () => {
    const spec: any = {
      data: { values: [{ a: 0, b: 10 }] },
      resolve: { scale: { x: 'independent' } },
      encoding: { x: { field: 'a', type: 'quantitative', scale: { type: 'log' } } },
      layer: [{ mark: 'point' }, { mark: 'point', encoding: { x: { field: 'b', type: 'quantitative' } } }],
    };
    fixLogScales(spec);
    expect(spec.layer[0].encoding.x.scale.type).toBe('symlog');
    expect(spec.encoding.x.scale.type).toBe('log');
  });

  it('is a no-op on specs without log scales or without inline data', () => {
    const plain: any = { data: { values: [{ a: 0 }] }, mark: 'point', encoding: { x: { field: 'a', type: 'quantitative' } } };
    const urlData: any = { data: { url: 'x.csv' }, mark: 'point', encoding: { x: { field: 'a', type: 'quantitative', scale: { type: 'log' } } } };
    expect(fixLogScales(plain)).toEqual([]);
    expect(fixLogScales(urlData)).toEqual([]);
    expect(urlData.encoding.x.scale.type).toBe('log');
    expect(fixLogScales(null)).toEqual([]);
  });
});

/**
 * A filter that removes the rows a log scale cannot draw (2026-12-06,
 * "Outage-free UL loss on 11.4 passes, per hour (bp, log scale)"): the spec
 * filtered `datum.loss_bp > 0` and asked for a log y scale; the one 0 bp row
 * the filter removes still converted the scale to symlog, so the axis ran
 * from 0 and the lower half of the plot was empty.
 *
 * DIRECTION: before the fix `guarded()` converts (the pass read unfiltered
 * rows). Every "keeps log" case is paired with one that must still convert.
 */
describe('fixLogScales: rows the spec filters out are not on the scale', () => {
  const rows = [
    { t: '2026-12-04T06:00:00-08:00', d: 'ul', loss_bp: 41.5 },
    { t: '2026-12-05T16:00:00-08:00', d: 'ul', loss_bp: 0 },
    { t: '2026-12-05T18:00:00-08:00', d: 'ul', loss_bp: 184.4 },
  ];
  const guarded = (filter: any, transformAt: 'top' | 'layer' = 'top'): any => {
    const line: any = {
      mark: 'line',
      encoding: {
        x: { field: 't', type: 'temporal' },
        y: { field: 'loss_bp', type: 'quantitative', scale: { type: 'log' } },
      },
    };
    const spec: any = {
      data: { values: rows.map(r => ({ ...r })) },
      layer: [
        line,
        {
          data: { values: [{ t: '2026-12-04T08:04:00Z', e: 'DFA-U Tuk' }] },
          layer: [{ mark: 'rule', encoding: { x: { field: 't', type: 'temporal' } } }],
        },
      ],
    };
    if (filter !== undefined) (transformAt === 'top' ? spec : line).transform = [{ filter }];
    return spec;
  };
  const yType = (spec: any) => spec.layer[0].encoding.y.scale.type;

  it('converts without a filter (the 0 is on the scale)', () => {
    const spec = guarded(undefined);
    expect(fixLogScales(spec)).toHaveLength(1);
    expect(yType(spec)).toBe('symlog');
  });

  it('keeps log on the reported filter', () => {
    const spec = guarded("datum.d == 'ul' && datum.loss_bp > 0 && datum.t >= '2026-12-04T06:00:00'");
    expect(fixLogScales(spec)).toEqual([]);
    expect(yType(spec)).toBe('log');
  });

  it.each([
    ['datum.loss_bp > 0'],
    ["datum['loss_bp'] >= 0.5"],
    ['datum["loss_bp"] > 0'],
    ['0 < datum.loss_bp'],
    ['1e-3 <= datum.loss_bp'],
    ["(datum.d == 'ul') && (datum.loss_bp > 0)"],
    ["(datum.d == 'ul' && (datum.loss_bp > 0))"],
    [{ field: 'loss_bp', gt: 0 }],
    [{ field: 'loss_bp', gte: 1 }],
    [{ field: 'loss_bp', range: [1, 1000] }],
    [{ and: ["datum.d == 'ul'", { field: 'loss_bp', gt: 0 }] }],
  ])('keeps log when the filter is %j', (filter) => {
    const spec = guarded(filter);
    expect(fixLogScales(spec)).toEqual([]);
    expect(yType(spec)).toBe('log');
  });

  it.each([
    ['datum.loss_bp >= 0'],                          // keeps the 0
    ['datum.loss_bp > -1'],
    ["datum.d == 'ul'"],                             // another field
    ["datum.d == 'dl' || datum.loss_bp > 0"],        // not required of every row
    ["datum.d == 'ul' ? datum.loss_bp > 0 : true"],
    ['!(datum.loss_bp > 0)'],
    ['abs(datum.loss_bp) > 0'],
    ["indexof(['ul'], datum.d) >= 0 && (datum.d == 'x' || datum.loss_bp > 0)"],
    ['datum.weight > 0'],                            // a field the rows do not carry
    [{ field: 'loss_bp', gte: 0 }],
    [{ field: 'loss_bp', lt: 1000 }],
    [{ or: [{ field: 'loss_bp', gt: 0 }, { field: 'd', equal: 'ul' }] }],
    [{ not: { field: 'loss_bp', gt: 0 } }],
    [{ param: 'brush' }],
  ])('still converts when the filter is %j', (filter) => {
    const spec = guarded(filter);
    expect(fixLogScales(spec)).toHaveLength(1);
    expect(yType(spec)).toBe('symlog');
  });

  it('honours a filter on the layer that draws the mark', () => {
    const spec = guarded('datum.loss_bp > 0', 'layer');
    expect(fixLogScales(spec)).toEqual([]);
    expect(yType(spec)).toBe('log');
  });

  it('a filter on one layer does not cover a sibling that plots the same rows', () => {
    const spec = guarded('datum.loss_bp > 0', 'layer');
    spec.layer.push({ mark: 'point', encoding: { y: { field: 'loss_bp', type: 'quantitative' } } });
    expect(fixLogScales(spec)).toHaveLength(1);
    expect(yType(spec)).toBe('symlog');
  });

  it('a parent filter does not reach a layer with its own data', () => {
    const spec = guarded('datum.loss_bp > 0');
    spec.layer[1].layer.push({
      data: { values: [{ loss_bp: 0 }] },
      mark: 'point',
      encoding: { y: { field: 'loss_bp', type: 'quantitative' } },
    });
    expect(fixLogScales(spec)).toHaveLength(1);
    expect(yType(spec)).toBe('symlog');
  });

  it('a row removed by the filter does not count through another field either', () => {
    const spec: any = {
      data: { values: [{ lo: 5, hi: 900 }, { lo: 0, hi: -3 }] },
      transform: [{ filter: 'datum.lo > 0' }],
      mark: 'rule',
      encoding: { x: { field: 'lo', type: 'quantitative', scale: { type: 'log' } }, x2: { field: 'hi' } },
    };
    expect(fixLogScales(spec)).toEqual([]);
    expect(spec.encoding.x.scale.type).toBe('log');
    const kept: any = JSON.parse(JSON.stringify(spec));
    kept.data.values[0].hi = 0; // a kept row still carries a 0 on x2
    expect(fixLogScales(kept)).toHaveLength(1);
    expect(kept.encoding.x.scale.type).toBe('symlog');
  });

  it('ignores a bound on a field a transform writes, and any bound once rows are reshaped', () => {
    const point = (): any => ({ mark: 'point', encoding: { x: { field: 'v', type: 'quantitative', scale: { type: 'log' } } } });
    const written: any = {
      data: { values: [{ v: 0 }, { v: 7 }] },
      transform: [{ calculate: 'datum.v - 1', as: 'v' }, { filter: 'datum.v > 0' }],
      ...point(),
    };
    expect(fixLogScales(written)).toHaveLength(1);
    const windowed: any = {
      data: { values: [{ v: 0 }, { v: 7 }] },
      transform: [{ window: [{ op: 'sum', field: 'v', as: 'v' }] }, { filter: 'datum.v > 0' }],
      ...point(),
    };
    expect(fixLogScales(windowed)).toHaveLength(1);
    const aggregated: any = {
      data: { values: [{ v: 0, g: 'a' }, { v: 7, g: 'a' }] },
      transform: [{ filter: 'datum.v > 0' }, { aggregate: [{ op: 'count', as: 'n' }], groupby: ['g', 'v'] }],
      ...point(),
    };
    expect(fixLogScales(aggregated)).toHaveLength(1);
  });

  it('carries a top-level filter into concat children and facet sub-specs', () => {
    const child = (): any => ({ mark: 'point', encoding: { x: { field: 'v', type: 'quantitative', scale: { type: 'log' } } } });
    const concat: any = { data: { values: [{ v: 0 }, { v: 7 }] }, transform: [{ filter: 'datum.v > 0' }], hconcat: [child()] };
    expect(fixLogScales(concat)).toEqual([]);
    expect(concat.hconcat[0].encoding.x.scale.type).toBe('log');
    const facet: any = {
      data: { values: [{ v: 0, g: 'a' }, { v: 7, g: 'a' }] },
      transform: [{ filter: 'datum.v > 0' }],
      facet: { field: 'g', type: 'nominal' },
      spec: child(),
    };
    expect(fixLogScales(facet)).toEqual([]);
    expect(facet.spec.encoding.x.scale.type).toBe('log');
    delete concat.transform;
    expect(fixLogScales(concat)).toHaveLength(1);
  });
});

describe('convertManualLogAxes (Fix 3.8)', () => {
  const preLogged = (axis?: any): any => ({
    data: { values: [{ n: 10 }, { n: 10000 }] },
    transform: [{ calculate: 'log(datum.n)/log(10)', as: 'log_n' }],
    mark: 'point',
    encoding: { x: { field: 'log_n', type: 'quantitative', scale: { domain: [0, 5] }, ...(axis ? { axis } : {}) } },
  });

  it('leaves a pre-logged axis with labelExpr alone', () => {
    const spec = preLogged({ labelExpr: "'1e' + datum.value" });
    expect(convertManualLogAxes(spec)).toEqual([]);
    expect(spec.encoding.x.field).toBe('log_n');
    expect(spec.encoding.x.scale.type).toBeUndefined();
  });

  it('still rewrites a pre-logged axis without labelExpr', () => {
    const spec = preLogged();
    const msgs = convertManualLogAxes(spec);
    expect(spec.encoding.x.field).toBe('n');
    expect(spec.encoding.x.scale).toEqual({ type: 'log', domain: [1, 100000] });
    expect(msgs).toHaveLength(1);
  });

  it('treats axis: null (hidden axis) as having no labelExpr', () => {
    const spec = preLogged();
    spec.encoding.x.axis = null;
    convertManualLogAxes(spec);
    expect(spec.encoding.x.field).toBe('n');
  });
});

/**
 * Seam: the helpers passing in isolation proves nothing unless the preprocess
 * pipeline calls them. Comments are stripped so documentation does not
 * satisfy the check.
 */
describe('vegaLitePlugin wiring', () => {
  const source = fs.readFileSync(path.join(__dirname, '../vegaLitePlugin.ts'), 'utf8');
  const code = source
    .replace(/\/\*[\s\S]*?\*\//g, '')
    .split('\n')
    .map(line => line.replace(/\/\/.*$/, ''))
    .join('\n');

  it('calls fixLogScales and convertManualLogAxes from the preprocess pipeline', () => {
    expect(code).toMatch(/fixLogScales\(spec\)/);
    expect(code).toMatch(/convertManualLogAxes\(spec\)/);
  });

  it('consults the filter guards when it reads rows', () => {
    expect(code).toMatch(/from '\.\/vegaLogScaleGuards'/);
    expect(code).toMatch(/if \(!logScaleRowKept\(row, m\.filters\)\) continue;/);
    expect(code).toMatch(/const filters = logScaleFiltersAt\(view, inheritedFilters\);/);
  });

  it('no longer removes a log scale for a small range', () => {
    expect(code).not.toMatch(/range too small/);
    expect(code).not.toMatch(/delete\s+\w+\.scale\.type/);
  });
});
