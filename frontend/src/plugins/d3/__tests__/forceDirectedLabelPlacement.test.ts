/**
 * Force-directed node labels: every label present, shown, and inside the frame.
 *
 * Defect (rendering sweep 2026-12-14): in the spec below "Worker 2" rendered
 * with no label on every render, while "Worker 1" (same group) was labelled.
 * The <text> was in the DOM with display="none": the declutter (D-395) hid it
 * because the only placement it considered, right of the node, ran into the
 * disc of the larger "API" node that the layout settles to its right. It was
 * not clipped and not drawn under another element. placeLabels now tries
 * right, left, below and above before hiding a label.
 *
 * The render test drives the real plugin with the real d3 (jest maps 'd3' to
 * its UMD bundle) and reads the resulting SVG: label attributes, the zoom
 * group's transform and the viewBox. jsdom has no text layout, so a label's
 * width is estimated at 0.6em per glyph, the same estimate the plugin uses.
 */
import * as d3 from 'd3';
import {
  forceDirectedPlugin,
  placeLabels,
  labelBoxForSide,
  labelAttrsForSide,
} from '../forceDirectedPlugin';

const WORKERS_SPEC = {
  type: 'force-directed', linkDistance: 70, charge: -260,
  nodes: [
    { id: 'api', label: 'API', group: 1, size: 20 },
    { id: 'db', label: 'Orders DB', group: 3, size: 16 },
    { id: 'q', label: 'Queue', group: 2 },
    { id: 'w1', label: 'Worker 1', group: 4 },
    { id: 'w2', label: 'Worker 2', group: 4 },
  ],
  links: [
    { source: 'api', target: 'db', value: 16, color: '#d62728' },
    { source: 'api', target: 'q', value: 9 },
    { source: 'q', target: 'w1' }, { source: 'q', target: 'w2' },
    { source: 'w1', target: 'db', value: 4 }, { source: 'w2', target: 'db', value: 4 },
  ],
};

// A hub with spokes on every side, so some labels must leave the right side.
const HUB_SPEC = {
  type: 'force-directed',
  nodes: [
    { id: 'hub', label: 'Hub', size: 22 },
    ...['North', 'South', 'East', 'West', 'NE', 'NW', 'SE', 'SW'].map((n) => ({ id: n, label: `Spoke ${n}` })),
  ],
  links: ['North', 'South', 'East', 'West', 'NE', 'NW', 'SE', 'SW'].map((n) => ({ source: 'hub', target: n })),
};

beforeAll(() => {
  // d3-zoom reads viewBox.baseVal, which jsdom does not implement.
  const P: any = (window as any).SVGElement.prototype;
  if (!Object.getOwnPropertyDescriptor(P, 'viewBox')) {
    Object.defineProperty(P, 'viewBox', {
      configurable: true,
      get() {
        const [x, y, width, height] = (this.getAttribute('viewBox') || '0 0 700 500')
          .split(/[\s,]+/).map(Number);
        return { baseVal: { x, y, width, height } };
      },
    });
  }
});

interface DrawnLabel {
  id: string; label: string; text: string | null; display: string | null;
  screen: { x0: number; y0: number; x1: number; y1: number };
  disc: { x0: number; y0: number; x1: number; y1: number };
}

function renderAndRead(spec: any): { labels: DrawnLabel[]; vb: number[] } {
  const container = document.createElement('div');
  document.body.appendChild(container);
  (forceDirectedPlugin as any).render(container, d3, JSON.parse(JSON.stringify(spec)), false);
  const svg = container.querySelector('svg')!;
  const vb = String(svg.getAttribute('viewBox')).split(/[\s,]+/).map(Number);
  const zoomAttr = svg.querySelector('g')!.getAttribute('transform') || '';
  const m = /translate\(([-\d.e]+),\s*([-\d.e]+)\)\s*scale\(([-\d.e]+)\)/.exec(zoomAttr);
  const [tx, ty, k] = m ? [Number(m[1]), Number(m[2]), Number(m[3])] : [0, 0, 1];
  const labels: DrawnLabel[] = [];
  svg.querySelectorAll('circle').forEach((circle) => {
    const g = circle.parentNode as Element;
    const d: any = (g as any).__data__;
    const t = g.querySelector('text');
    const fs = parseFloat(t?.getAttribute('font-size') || '10');
    const x = Number(t?.getAttribute('x')), y = Number(t?.getAttribute('y'));
    const w = (t?.textContent || '').length * fs * 0.6;
    const anchor = t?.getAttribute('text-anchor') || 'start';
    const lx0 = anchor === 'end' ? x - w : anchor === 'middle' ? x - w / 2 : x;
    const r = Number(circle.getAttribute('r'));
    const toScreen = (ux0: number, uy0: number, ux1: number, uy1: number) => ({
      x0: tx + k * ux0, y0: ty + k * uy0, x1: tx + k * ux1, y1: ty + k * uy1,
    });
    labels.push({
      id: d.id, label: d.label, text: t ? t.textContent : null, display: t ? t.getAttribute('display') : null,
      // Glyph band: up to one em above the baseline, 0.2em below it.
      screen: toScreen(d.x + lx0, d.y + y - fs, d.x + lx0 + w, d.y + y + 0.2 * fs),
      disc: toScreen(d.x - r, d.y - r, d.x + r, d.y + r),
    });
  });
  return { labels, vb };
}

describe.each([
  ['workers spec (Worker 2 sits left of API)', WORKERS_SPEC],
  ['hub-and-spoke spec', HUB_SPEC],
])('force-directed labels: %s', (_name, spec) => {
  let labels: DrawnLabel[] = [];
  let vb: number[] = [];
  beforeAll(() => { ({ labels, vb } = renderAndRead(spec)); });

  it('draws one label per node', () => {
    expect(labels.map((l) => l.id).sort()).toEqual(spec.nodes.map((n: any) => n.id).sort());
    for (const l of labels) expect(l.text).toBe(l.label);
  });

  it('shows every label', () => {
    expect(labels.filter((l) => l.display === 'none').map((l) => l.id)).toEqual([]);
  });

  it('keeps every label inside the visible frame', () => {
    const [vx, vy, vw, vh] = vb;
    for (const l of labels) {
      expect({ id: l.id, inside: l.screen.x0 >= vx && l.screen.y0 >= vy
        && l.screen.x1 <= vx + vw && l.screen.y1 <= vy + vh }).toEqual({ id: l.id, inside: true });
    }
  });

  it('draws no label over another node\'s disc', () => {
    const ov = (a: any, b: any) => a.x0 < b.x1 && a.x1 > b.x0 && a.y0 < b.y1 && a.y1 > b.y0;
    const hits: string[] = [];
    for (const a of labels) for (const b of labels) {
      if (a !== b && a.display !== 'none' && ov(a.screen, b.disc)) hits.push(`${a.id} over ${b.id}`);
    }
    expect(hits).toEqual([]);
  });
});

describe('placeLabels', () => {
  const fs = 10;
  it('keeps the right side when it is free', () => {
    expect(placeLabels([{ cx: 0, cy: 0, r: 8, width: 40, priority: 8 }], fs)).toEqual(['right']);
  });

  it('moves a label off a neighbour\'s disc instead of hiding it', () => {
    const sides = placeLabels([
      { cx: 0, cy: 0, r: 8, width: 40, priority: 8 },   // label would run into node 1
      { cx: 40, cy: 0, r: 20, width: 20, priority: 20 },
    ], fs);
    expect(sides[0]).toBe('left');
    expect(sides[1]).toBe('right');
  });

  it('tries below and above when both sides are blocked', () => {
    const sides = placeLabels([
      { cx: 0, cy: 0, r: 8, width: 40, priority: 1 },
      { cx: 40, cy: 0, r: 12, width: 10, priority: 2 },
      { cx: -40, cy: 0, r: 12, width: 10, priority: 2 },
    ], fs);
    expect(sides[0]).toBe('below');
  });

  it('hides a label only when every side is blocked', () => {
    const ring = [[40, 0], [-40, 0], [0, 30], [0, -30]].map(([cx, cy]) => ({ cx, cy, r: 14, width: 4, priority: 5 }));
    const sides = placeLabels([{ cx: 0, cy: 0, r: 8, width: 40, priority: 1 }, ...ring], fs);
    expect(sides[0]).toBeNull();
  });

  it('skips a side that leaves the visible bounds', () => {
    const sides = placeLabels(
      [{ cx: 90, cy: 50, r: 8, width: 40, priority: 8 }], fs, { x0: 0, y0: 0, x1: 100, y1: 100 });
    expect(sides[0]).toBe('left');
  });

  it('labelAttrsForSide anchors the text where labelBoxForSide puts its box', () => {
    for (const side of ['right', 'left', 'below', 'above'] as const) {
      const a = labelAttrsForSide(side, 8, fs);
      const box = labelBoxForSide(side, 0, 0, 8, 40, fs);
      const x0 = a.anchor === 'end' ? a.x - 40 : a.anchor === 'middle' ? a.x - 20 : a.x;
      expect(x0).toBeCloseTo(box.x0, 6);
      expect(a.y).toBeGreaterThan(box.y0);
      expect(a.y).toBeLessThanOrEqual(box.y1);
    }
  });
});
