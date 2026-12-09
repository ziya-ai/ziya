/**
 * The plotly.py repairs must run in the pipeline the plugin calls.
 *
 * plotlyPyCompat.test.ts covers the two functions on their own. This file
 * covers the hop from them to `preprocessPlotlySpec`, which is the only
 * entry point plotlyPlugin.render uses: a correct function that is not
 * composed there changes nothing on screen.
 *
 * Before the fix each of the first four tests fails: preprocessPlotlySpec
 * passed "Inferno" / "viridis" / shared_xaxes through untouched, and
 * plotly.js then drew its default scale and unlinked axes.
 */

import { preprocessPlotlySpec } from '../plotlyPreprocessor';

const heat = (colorscale: any) => ({
  data: [{ type: 'heatmap', z: [[0, 1, 2], [3, 4, 5]], colorscale }],
  layout: { title: { text: 't' } },
});

describe('preprocessPlotlySpec applies the plotly.py repairs', () => {
  it('expands a plotly.py colorscale name on a trace', () => {
    const out: any = preprocessPlotlySpec(heat('Inferno'));
    const scale = out.data[0].colorscale;
    expect(Array.isArray(scale)).toBe(true);
    expect(scale[0]).toEqual([0, '#000004']);
    expect(scale[scale.length - 1]).toEqual([1, '#fcffa4']);
  });

  it('expands names nested in line / marker and in frames', () => {
    const out: any = preprocessPlotlySpec({
      data: [{
        type: 'scatter3d', mode: 'lines', x: [0, 1], y: [0, 1], z: [0, 1],
        line: { color: [0, 1], colorscale: 'Turbo' },
      }],
      layout: {},
      frames: [{ name: '0', data: [{ marker: { colorscale: 'Plasma' } }] }],
    });
    expect(out.data[0].line.colorscale[0]).toEqual([0, '#30123b']);
    expect(out.frames[0].data[0].marker.colorscale[0]).toEqual([0, '#0d0887']);
  });

  it('restores the canonical spelling of a native name', () => {
    const out: any = preprocessPlotlySpec(heat('viridis'));
    expect(out.data[0].colorscale).toBe('Viridis');
  });

  it('turns layout.grid.shared_xaxes into axis matches', () => {
    const out: any = preprocessPlotlySpec({
      data: [
        { type: 'scatter', x: [1, 2], y: [1, 2] },
        { type: 'scatter', x: [10, 20], y: [3, 4], xaxis: 'x2', yaxis: 'y2' },
      ],
      layout: { grid: { rows: 2, columns: 1, pattern: 'independent', shared_xaxes: true } },
    });
    expect(out.layout.xaxis2.matches).toBe('x');
    expect('shared_xaxes' in out.layout.grid).toBe(false);
  });

  it('leaves a figure that needs neither repair with its colorscale and grid as written', () => {
    const out: any = preprocessPlotlySpec({
      data: [
        { type: 'heatmap', z: [[0, 1], [2, 3]], colorscale: 'Viridis' },
        { type: 'heatmap', z: [[0, 1], [2, 3]], colorscale: [[0, '#112233'], [1, '#ddeeff']], xaxis: 'x2', yaxis: 'y2' },
      ],
      layout: { grid: { rows: 2, columns: 1, pattern: 'independent' } },
    });
    expect(out.data[0].colorscale).toBe('Viridis');
    expect(out.data[1].colorscale).toEqual([[0, '#112233'], [1, '#ddeeff']]);
    expect(out.layout.grid).toEqual({ rows: 2, columns: 1, pattern: 'independent' });
    expect(out.layout.xaxis2 && out.layout.xaxis2.matches).toBeUndefined();
  });
});
