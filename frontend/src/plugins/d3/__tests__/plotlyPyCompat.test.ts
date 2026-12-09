/**
 * @jest-environment jsdom
 *
 * plotly.py idioms in figure JSON (plotlyPyCompat.ts).
 *
 * Basis (plotly.js 3.7.0, 2026-12-08):
 *   - Seen through the real renderer: lower-case "viridis" drew a
 *     grey-to-red ramp, plotly.js's default sequential scale, with no error.
 *   - From the plotly.js source and Plotly.validate: any name outside its
 *     18-entry table ("Inferno", "Plasma", "Turbo", "Tealgrn", ...) takes
 *     the same fallback. plotly.py defines 76 more and resolves them in
 *     Python.
 *   - Plotly.validate: layout.grid.shared_xaxes is not in the schema. It is
 *     a make_subplots argument. Seen through the renderer: xaxis2.matches
 *     "x" puts two stacked subplots on one x range.
 *
 * The colorscale cases are checked against the real plotly.js bundle
 * (Plotly.validate), so the list of native names cannot drift from the
 * library without this file failing.
 */

import { createHash } from 'crypto';
import {
  normalizeNamedColorscales,
  linkGridSharedAxes,
  resolveColorscaleName,
  PLOTLY_JS_NATIVE_COLORSCALES,
  PLOTLY_PY_COLORSCALE_NAMES,
} from '../plotlyPyCompat';

// sha256 over "<lower-case name>:<packed hex stops>" lines, one per scale,
// computed from plotly.py's _plotly_utils/colors when the table was built.
// A mistyped stop in the table changes it.
const PACKED_TABLE_SHA256 = 'ec8e90042cf4670ec83a881935d96dfc30169ecea8a2f633ecbe5b6d117cfe70';

let Plotly: any;

beforeAll(() => {
  (window.URL as any).createObjectURL = () => '';
  const quiet = jest.spyOn(console, 'error').mockImplementation(() => undefined);
  Plotly = require('plotly.js-dist-min');
  quiet.mockRestore();
});

/** Plotly.validate returns undefined for a clean figure, else a list. */
function colorscaleRejected(colorscale: any): boolean {
  const issues = Plotly.validate([{ type: 'heatmap', z: [[1, 2], [3, 4]], colorscale }], {});
  return Array.isArray(issues) && issues.some((i: any) => /colorscale/.test(i.msg));
}

describe('colorscale names against the real plotly.js', () => {
  it('lists exactly names plotly.js accepts as native', () => {
    expect(PLOTLY_JS_NATIVE_COLORSCALES).toHaveLength(18);
    for (const name of PLOTLY_JS_NATIVE_COLORSCALES) {
      expect([name, colorscaleRejected(name)]).toEqual([name, false]);
    }
  });

  it('plotly.js rejects every plotly.py name as written, and accepts each after the rewrite', () => {
    expect(PLOTLY_PY_COLORSCALE_NAMES.length).toBe(76);
    for (const name of PLOTLY_PY_COLORSCALE_NAMES) {
      // Direction: without the rewrite the name is invalid (silent fallback).
      expect([name, colorscaleRejected(name)]).toEqual([name, true]);
      const out: any = normalizeNamedColorscales({ data: [{ type: 'heatmap', colorscale: name }] });
      const scale = out.data[0].colorscale;
      expect(Array.isArray(scale)).toBe(true);
      expect([name, colorscaleRejected(scale)]).toEqual([name, false]);
    }
  });

  it('plotly.js lookup is case-sensitive; the rewrite restores the canonical spelling', () => {
    expect(colorscaleRejected('viridis')).toBe(true);
    const out: any = normalizeNamedColorscales({ data: [{ colorscale: 'viridis' }, { colorscale: 'RDBU' }] });
    expect(out.data.map((t: any) => t.colorscale)).toEqual(['Viridis', 'RdBu']);
  });
});

describe('the packed table', () => {
  it('matches the checksum of the plotly.py source it was built from', () => {
    const lines = PLOTLY_PY_COLORSCALE_NAMES.map(name => {
      const r = resolveColorscaleName(name);
      if (!r || r.kind !== 'stops') throw new Error(`${name} did not resolve to stops`);
      return `${name.toLowerCase()}:${r.stops.map(s => s[1].slice(1)).join('')}`;
    });
    expect(createHash('sha256').update(lines.join('\n')).digest('hex')).toBe(PACKED_TABLE_SHA256);
  });

  it('gives evenly spaced offsets from 0 to 1', () => {
    for (const name of PLOTLY_PY_COLORSCALE_NAMES) {
      const r: any = resolveColorscaleName(name);
      const offsets = r.stops.map((s: any) => s[0]);
      expect(offsets[0]).toBe(0);
      expect(offsets[offsets.length - 1]).toBe(1);
      for (let i = 1; i < offsets.length; i++) expect(offsets[i]).toBeGreaterThan(offsets[i - 1]);
    }
  });

  it('does not shadow a name plotly.js owns', () => {
    const packed = new Set(PLOTLY_PY_COLORSCALE_NAMES.map(n => n.toLowerCase()));
    for (const name of PLOTLY_JS_NATIVE_COLORSCALES) expect(packed.has(name.toLowerCase())).toBe(false);
  });

  it('resolves the four names from the gallery to their plotly.py endpoints', () => {
    const ends = (name: string) => {
      const r: any = resolveColorscaleName(name);
      return [r.stops[0][1], r.stops[r.stops.length - 1][1], r.stops.length];
    };
    expect(ends('Inferno')).toEqual(['#000004', '#fcffa4', 10]);
    expect(ends('Plasma')).toEqual(['#0d0887', '#f0f921', 10]);
    expect(ends('Turbo')).toEqual(['#30123b', '#7a0402', 15]);
    expect(ends('Tealgrn')).toEqual(['#b0f2bc', '#257d98', 7]);
  });
});

describe('normalizeNamedColorscales', () => {
  it('rewrites every place a figure names a colorscale', () => {
    const spec = {
      data: [
        { type: 'scatter3d', line: { colorscale: 'Turbo' }, marker: { colorscale: 'Plasma' } },
        { type: 'choropleth', colorscale: 'Tealgrn' },
      ],
      layout: {
        coloraxis: { colorscale: 'Magma' },
        colorscale: { sequential: 'Inferno', sequentialminus: 'Teal', diverging: 'rdbu' },
      },
      frames: [{ name: '0', data: [{ colorscale: 'Spectral' }] }],
    };
    const out: any = normalizeNamedColorscales(spec);
    expect(out.data[0].line.colorscale[0]).toEqual([0, '#30123b']);
    expect(out.data[0].marker.colorscale[0]).toEqual([0, '#0d0887']);
    expect(out.data[1].colorscale[0]).toEqual([0, '#b0f2bc']);
    expect(out.layout.coloraxis.colorscale[0]).toEqual([0, '#000004']);
    expect(out.layout.colorscale.sequential[0]).toEqual([0, '#000004']);
    expect(out.layout.colorscale.sequentialminus[0]).toEqual([0, '#d1eeea']);
    expect(out.layout.colorscale.diverging).toBe('RdBu');
    expect(out.frames[0].data[0].colorscale[0]).toEqual([0, '#9e0142']);
    // The input is not mutated.
    expect(spec.data[0].line.colorscale).toBe('Turbo');
  });

  it('honours the plotly.py _r suffix', () => {
    const out: any = normalizeNamedColorscales({
      data: [
        { colorscale: 'Inferno_r' },
        { colorscale: 'Viridis_r' },
        { colorscale: 'Blues_r', reversescale: true },
      ],
    });
    expect(out.data[0].colorscale[0]).toEqual([0, '#fcffa4']);
    expect(out.data[0].colorscale[9]).toEqual([1, '#000004']);
    // A native scale keeps its name; the sibling flag carries the reversal.
    expect(out.data[1]).toEqual({ colorscale: 'Viridis', reversescale: true });
    expect(out.data[2]).toEqual({ colorscale: 'Blues', reversescale: false });
  });

  it('leaves alone what it does not recognise', () => {
    const stops = [[0, '#000'], [1, '#fff']];
    const spec = {
      data: [
        { colorscale: 'NoSuchScale' },
        { colorscale: stops },
        { colorscale: '[[0,"red"],[1,"blue"]]' },
        { colorscale: 'Viridis', z: [[1, 2], [3, 4]] },
      ],
    };
    // Positive control: the same walk does rewrite a known name.
    expect((normalizeNamedColorscales({ data: [{ colorscale: 'Plasma' }] }) as any).data[0].colorscale).not.toBe('Plasma');
    expect(normalizeNamedColorscales(spec)).toBe(spec);
  });
});

describe('linkGridSharedAxes', () => {
  const stacked = (grid: any, layoutExtra: any = {}) => ({
    data: [
      { x: [1, 2, 3, 4], y: [10, 20, 10, 40] },
      { x: [10, 20, 30, 40], y: [3, 1, 4, 1], xaxis: 'x2', yaxis: 'y2' },
    ],
    layout: { ...layoutExtra, grid: { rows: 2, columns: 1, pattern: 'independent', ...grid } },
  });

  it('links stacked subplots for shared_xaxes: true and drops the key', () => {
    const out: any = linkGridSharedAxes(stacked({ shared_xaxes: true }));
    expect(out.layout.xaxis2).toEqual({ matches: 'x' });
    expect(out.layout.yaxis2).toBeUndefined();
    expect(out.layout.grid).toEqual({ rows: 2, columns: 1, pattern: 'independent' });
  });

  it('maps a 2x2 grid as make_subplots does (x by column, y by row)', () => {
    const spec = {
      data: [{}, { xaxis: 'x2', yaxis: 'y2' }, { xaxis: 'x3', yaxis: 'y3' }, { xaxis: 'x4', yaxis: 'y4' }],
      layout: { grid: { rows: 2, columns: 2, pattern: 'independent', shared_xaxes: true, shared_yaxes: true } },
    };
    const out: any = linkGridSharedAxes(spec);
    expect(out.layout.xaxis3).toEqual({ matches: 'x' });
    expect(out.layout.xaxis4).toEqual({ matches: 'x2' });
    expect(out.layout.yaxis2).toEqual({ matches: 'y' });
    expect(out.layout.yaxis4).toEqual({ matches: 'y3' });
    expect(out.layout.xaxis2).toBeUndefined();
    expect(out.layout.yaxis3).toBeUndefined();
  });

  it('accepts "all" and keeps an axis the author already linked or configured', () => {
    const out: any = linkGridSharedAxes(stacked(
      { shared_xaxes: 'all', shared_yaxes: 'all' },
      { xaxis2: { matches: 'x9', title: { text: 't' } }, yaxis2: { title: { text: 'u' } } },
    ));
    expect(out.layout.xaxis2).toEqual({ matches: 'x9', title: { text: 't' } });
    expect(out.layout.yaxis2).toEqual({ title: { text: 'u' }, matches: 'y' });
  });

  it('only removes the key when the cell-to-axis mapping is not the default one', () => {
    for (const grid of [
      { rows: 2, columns: 1, shared_xaxes: true },
      { rows: 2, columns: 1, pattern: 'coupled', shared_xaxes: true },
      { rows: 2, columns: 1, pattern: 'independent', subplots: [['xy'], ['x2y2']], shared_xaxes: true },
    ]) {
      const out: any = linkGridSharedAxes({ data: stacked({}).data, layout: { grid } });
      expect('shared_xaxes' in out.layout.grid).toBe(false);
      expect(out.layout.xaxis2).toBeUndefined();
    }
  });

  it('does not link to or from an axis no trace uses, and ignores false', () => {
    const unused: any = linkGridSharedAxes({
      data: [{ x: [1], y: [1] }],
      layout: { grid: { rows: 2, columns: 1, pattern: 'independent', shared_xaxes: true } },
    });
    expect(unused.layout.xaxis2).toBeUndefined();
    const off: any = linkGridSharedAxes(stacked({ shared_xaxes: false }));
    expect(off.layout.xaxis2).toBeUndefined();
    expect('shared_xaxes' in off.layout.grid).toBe(false);
  });

  it('returns a spec without the keys by reference', () => {
    const spec = stacked({});
    expect(linkGridSharedAxes(spec)).toBe(spec);
    const noLayout = { data: [] };
    expect(linkGridSharedAxes(noLayout)).toBe(noLayout);
  });
});
