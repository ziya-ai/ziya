/**
 * Vertical event labels at the top edge of a plot are redrawn as slanted
 * headers above it (vegaEdgeLabels).
 *
 * Reported spec (2026-12-06, "Outage-free UL loss on 11.4 passes, per hour"):
 * six event labels on vertical rules, `angle: 270, align: "left", dx: 4,
 * dy: -4` at `y: {value: 4}`, 9px and grey.  As written they stood on end
 * between the plot and the title; mirrored to run down their rules they lay
 * across the gridlines and the series.  Both were reported unreadable.
 * Measured with real vega-lite + vega under node on that spec (y grows
 * downward, 0 is the top edge of the plot): as written the labels span
 * y = -194..0, mirrored 8..202; after the repair, from either form, every
 * label lies between y = -106 and y = -1, above the plot.
 *
 * DIRECTION: slantTopEdgeLabels does not exist before this change (the
 * module exported fixOutwardEdgeLabels, which kept the labels vertical), so
 * this suite cannot compile against the earlier tree; the seam block fails
 * if the plugin still calls the old name.
 */
import * as fs from 'fs';
import * as path from 'path';
import { SLANTED_LABEL_ANGLE, slantTopEdgeLabels } from '../vegaEdgeLabels';

const label = (mark: Record<string, any> = {}, y: any = { value: 4 }): any => ({
  mark: { type: 'text', angle: 270, align: 'left', dx: 4, dy: -4, fontSize: 9, color: '#888', ...mark },
  encoding: { x: { field: 't', type: 'temporal' }, y, text: { field: 'e' } },
});

const reported = (): any => ({
  data: { values: [{ t: '2026-12-04T06:00:00-08:00', loss_bp: 41.5 }] },
  layer: [
    { mark: 'line', encoding: { x: { field: 't', type: 'temporal' }, y: { field: 'loss_bp', type: 'quantitative' } } },
    {
      data: { values: [{ t: '2026-12-04T08:04:00Z', e: 'DFA-U Tuk' }] },
      layer: [
        { mark: { type: 'rule', strokeDash: [3, 3] }, encoding: { x: { field: 't', type: 'temporal' } } },
        label(),
      ],
    },
  ],
});

describe('slantTopEdgeLabels — the reported spec', () => {
  it('slants the label above the plot, bold, and keeps dx, dy, size and colour', () => {
    const spec = reported();
    const msgs = slantTopEdgeLabels(spec);
    const text = spec.layer[1].layer[1];
    expect(SLANTED_LABEL_ANGLE).toBe(330);
    expect(text.mark).toEqual({
      type: 'text', angle: 330, align: 'left', dx: 4, dy: -4, fontSize: 9, fontWeight: 'bold', color: '#888',
    });
    expect(text.encoding).toEqual({ x: { field: 't', type: 'temporal' }, y: { value: 0 }, text: { field: 'e' } });
    expect(msgs).toHaveLength(1);
    expect(msgs[0]).toMatch(/^Text mark at layer\[1\]\.layer\[1\]: angle 270 -> 330, anchored on the top edge /);
  });

  it('touches nothing else, and is idempotent', () => {
    const spec = reported();
    const before = reported();
    slantTopEdgeLabels(spec);
    expect(spec.data).toEqual(before.data);
    expect(spec.layer[0]).toEqual(before.layer[0]);
    expect(spec.layer[1].layer[0]).toEqual(before.layer[1].layer[0]);
    const once = JSON.parse(JSON.stringify(spec));
    expect(slantTopEdgeLabels(spec)).toEqual([]);
    expect(spec).toEqual(once);
  });
});

describe('slantTopEdgeLabels — what counts', () => {
  it.each([
    [{ angle: -90 }],                  // the same quarter turn, written negative
    [{ angle: 630 }],
    [{ angle: 90 }],                   // reads downward from the anchor
    [{ angle: 90, align: 'right' }],   // reads downward and ends at the anchor
    [{ align: 'right', dx: -4 }],      // runs down its rule, inside the plot
    [{ align: 'center' }],
    [{ align: undefined }],            // Vega centres it
  ])('slants %j', (mark) => {
    const node = label(mark);
    expect(slantTopEdgeLabels(node)).toHaveLength(1);
    expect(node.mark).toMatchObject({ angle: 330, align: 'left', dx: 4, dy: -4, fontWeight: 'bold' });
    expect(node.encoding.y).toEqual({ value: 0 });
  });

  it('keeps a weight the author chose, and does not invent a dx', () => {
    const node = label({ fontWeight: 'normal' });
    delete node.mark.dx;
    expect(slantTopEdgeLabels(node)).toHaveLength(1);
    expect(node.mark.fontWeight).toBe('normal');
    expect('dx' in node.mark).toBe(false);
  });

  it('counts the edge itself and two font sizes below it', () => {
    const bare = (value: number): any => { const n = label({}, { value }); delete n.mark.fontSize; return n; };
    expect(slantTopEdgeLabels(bare(0))).toHaveLength(1);
    expect(slantTopEdgeLabels(bare(22))).toHaveLength(1);                // default 11px font
    expect(slantTopEdgeLabels(bare(23))).toEqual([]);
    expect(slantTopEdgeLabels(label({}, { value: 18 }))).toHaveLength(1); // 9px font
    expect(slantTopEdgeLabels(label({}, { value: 19 }))).toEqual([]);
  });

  it('counts an x given as a datum', () => {
    const node = label();
    node.encoding.x = { datum: { year: 2026, month: 12, date: 5 }, type: 'temporal' };
    expect(slantTopEdgeLabels(node)).toHaveLength(1);
  });

  it('reads x and y inherited from the enclosing layer, and overrides y on the text mark only', () => {
    const spec: any = {
      encoding: { x: { field: 't', type: 'temporal' }, y: { value: 4 } },
      layer: [
        { mark: 'point' },
        { mark: { type: 'text', angle: 270, align: 'left' }, encoding: { text: { field: 'e' } } },
      ],
    };
    expect(slantTopEdgeLabels(spec)).toEqual([expect.stringMatching(/^Text mark at layer\[1\]: /)]);
    expect(spec.layer[1].encoding).toEqual({ text: { field: 'e' }, y: { value: 0 } });
    expect(spec.layer[1].mark).toEqual({ type: 'text', angle: 330, align: 'left', fontWeight: 'bold' });
    expect(spec.encoding.y).toEqual({ value: 4 });
    expect(spec.layer[0]).toEqual({ mark: 'point' });
  });

  it.each([
    ['anchored above the edge', label({}, { value: -6 })],
    ['anchored well inside the plot', label({}, { value: 60 })],
    ['not rotated', label({ angle: 0 })],
    ['slanted by its author', label({ angle: 315 })],
    ['already at the slant this repair uses', label({ angle: 330 })],
    ['y from data', label({}, { field: 'v', type: 'quantitative' })],
    ['y at the bottom edge', label({}, { value: 'height' })],
    ['no y', (() => { const n = label(); delete n.encoding.y; return n; })()],
    ['placed by a pixel x (a hand-made axis title)', (() => { const n = label(); n.encoding.x = { value: -30 }; return n; })()],
    ['no x', (() => { const n = label(); delete n.encoding.x; return n; })()],
    ['a rule', { mark: { type: 'rule', angle: 270, align: 'left' }, encoding: { x: { field: 't' }, y: { value: 4 } } }],
    ['a string mark', { mark: 'text', encoding: { x: { field: 't' }, y: { value: 4 } } }],
  ])('leaves a label that is %s', (_name, node) => {
    const before = JSON.parse(JSON.stringify(node));
    expect(slantTopEdgeLabels(node)).toEqual([]);
    expect(node).toEqual(before);
  });

  it('reaches concat children and facet sub-specs, and survives non-objects', () => {
    const concat: any = { hconcat: [{ layer: [label()] }, label()] };
    expect(slantTopEdgeLabels(concat)).toEqual([
      expect.stringMatching(/^Text mark at hconcat\[0\]\.layer\[0\]: /),
      expect.stringMatching(/^Text mark at hconcat\[1\]: /),
    ]);
    const facet: any = { facet: { field: 'g', type: 'nominal' }, spec: label() };
    expect(slantTopEdgeLabels(facet)).toEqual([expect.stringMatching(/^Text mark at spec: /)]);
    expect(slantTopEdgeLabels(null)).toEqual([]);
    expect(slantTopEdgeLabels({ layer: [null, 'x', 3] })).toEqual([]);
  });
});

describe('seam — vegaLitePlugin applies the repair', () => {
  const src = fs.readFileSync(path.join(__dirname, '..', 'vegaLitePlugin.ts'), 'utf8');

  it('imports the helper, and no longer the mirroring one', () => {
    expect(src).toMatch(/import\s*\{\s*slantTopEdgeLabels\s*\}\s*from\s*'\.\/vegaEdgeLabels'/);
    expect(src).not.toMatch(/fixOutwardEdgeLabels/);
  });

  it('calls it on the spec in the preprocessing pass and reports through console.info', () => {
    expect(src).toMatch(/slantTopEdgeLabels\(spec\)\.forEach\(msg => \{ console\.info\(`🔧 VEGA-PREPROCESS: /);
    const call = src.indexOf('slantTopEdgeLabels(spec)');
    const zone = src.indexOf('fixTemporalZoneMismatch(spec)');
    expect(zone).toBeGreaterThan(-1);
    expect(Math.abs(call - zone)).toBeLessThan(600);
  });
});
