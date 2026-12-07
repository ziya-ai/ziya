/**
 * Vertical event labels at the top edge of a plot, redrawn as slanted
 * headers above it.
 *
 * Models label a vertical rule with
 *   mark: {type: "text", angle: 270, align: "left", dx: 4, dy: -4}
 *   x: {field: "t", type: "temporal"},  y: {value: 4}
 * A quarter-turned label is hard to read wherever it lands.  Aligned to run
 * upward it stands on end between the plot and the title; aligned to run
 * downward it lies along its rule, across the gridlines and the series.
 * Observed 2026-12-06 on an hourly loss chart with six event rules, 9px and
 * grey, in both forms.
 *
 * Such a mark (text, rotated a quarter turn, x from data, y a pixel constant
 * on the top edge or within two font sizes below it) is redrawn the way a
 * slanted column header is: anchored on the top edge, starting at its rule
 * and reading up and to the right at 30 degrees, above the plot and clear of
 * the data.  Vega's layout makes room for it under the title.  It is set
 * bold unless the author chose a weight.
 *
 * What changes: angle, align (left), the sign of dx (the author's gap from
 * the anchor is kept, pointing away from it), y (0, the edge) and fontWeight
 * when unset.  dy, font, size, colour and the text are kept.  A y inherited
 * from an enclosing layer is overridden on the text mark only.
 *
 * Left alone: a label whose x is not data (a hand-made axis title); a y from
 * data, above the edge, or further inside than two font sizes; any angle
 * other than a quarter turn.
 *
 * Pure apart from mutating the spec it is handed; returns one message per
 * mark changed.  Idempotent.
 */

/** Vega-Lite's text-mark font size when the mark sets none. */
const DEFAULT_TEXT_FONT_PX = 11;
/** An anchor within this many font sizes below the edge counts as "at the edge". */
const EDGE_BAND_FONT_SIZES = 2;
/** Reads up and to the right, 30 degrees above horizontal. */
export const SLANTED_LABEL_ANGLE = 330;

const isObj = (v: any): v is Record<string, any> => !!v && typeof v === 'object' && !Array.isArray(v);

function slantTextMark(node: any, inheritedEncoding: any, path: string): string | null {
  const mark = node.mark;
  if (!isObj(mark) || mark.type !== 'text') return null;
  if (typeof mark.angle !== 'number' || !Number.isFinite(mark.angle)) return null;
  const turn = ((mark.angle % 360) + 360) % 360;
  if (turn !== 90 && turn !== 270) return null;
  const own = isObj(node.encoding) ? node.encoding : {};
  const encoding = { ...(isObj(inheritedEncoding) ? inheritedEncoding : {}), ...own };
  const x = encoding.x;
  if (!isObj(x) || (x.field === undefined && x.datum === undefined)) return null;
  const y = encoding.y;
  if (!isObj(y) || typeof y.value !== 'number') return null;
  const fontPx = typeof mark.fontSize === 'number' && mark.fontSize > 0 ? mark.fontSize : DEFAULT_TEXT_FONT_PX;
  if (!(y.value >= 0 && y.value <= EDGE_BAND_FONT_SIZES * fontPx)) return null;
  const was = mark.angle;
  mark.angle = SLANTED_LABEL_ANGLE;
  mark.align = 'left';
  if (typeof mark.dx === 'number') mark.dx = Math.abs(mark.dx);
  if (mark.fontWeight === undefined) mark.fontWeight = 'bold';
  node.encoding = { ...own, y: { ...y, value: 0 } };
  return `Text mark at ${path}: angle ${was} -> ${SLANTED_LABEL_ANGLE}, anchored on the top edge ` +
    `(a vertical label at the top of the plot is redrawn as a slanted header above it)`;
}

/** Apply the repair to every text mark in a Vega-Lite spec. */
export function slantTopEdgeLabels(view: any, path = 'top level', inheritedEncoding?: any): string[] {
  if (!isObj(view)) return [];
  const rewrites: string[] = [];
  const msg = slantTextMark(view, inheritedEncoding, path);
  if (msg) rewrites.push(msg);
  const sub = (key: string) => (path === 'top level' ? key : `${path}.${key}`);
  if (Array.isArray(view.layer)) {
    // A layer's encoding is inherited by the views it contains.
    const encoding = {
      ...(isObj(inheritedEncoding) ? inheritedEncoding : {}),
      ...(isObj(view.encoding) ? view.encoding : {}),
    };
    view.layer.forEach((child: any, i: number) => {
      rewrites.push(...slantTopEdgeLabels(child, sub(`layer[${i}]`), encoding));
    });
  }
  ['hconcat', 'vconcat', 'concat'].forEach(key => {
    if (Array.isArray(view[key])) {
      view[key].forEach((child: any, i: number) => {
        rewrites.push(...slantTopEdgeLabels(child, sub(`${key}[${i}]`)));
      });
    }
  });
  if (isObj(view.spec)) rewrites.push(...slantTopEdgeLabels(view.spec, sub('spec')));
  return rewrites;
}
