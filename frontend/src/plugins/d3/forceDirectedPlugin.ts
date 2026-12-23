/**
 * Force-directed graph plugin for D3 visualization.
 *
 * Handles specs with type "force-directed" or "force".  Uses d3-force
 * simulation for automatic layout of nodes connected by links.
 *
 * Accepted spec shapes:
 *   { type: "force-directed", data: { nodes: [...], links: [...] }, style?: {...} }
 *   { type: "force", nodes: [...], links: [...], style?: {...} }
 */
import { D3RenderPlugin } from '../../types/d3';
import { addDiagramActions, diagramSourceText } from './diagramActions';
import { lightChartSurface } from './chartTheme';
import {
  classifyColor,
  contrastRatio,
  compositeOver,
  ensureReadableFill,
  isDarkBackground,
  namedColorToHex,
  truncateLabel,
  truncateLabelMiddle,
} from './chartTheme';
import JSON5 from 'json5';
import {
  stripDefinitionFence,
  normalizeSmartQuotes,
  withBraceCollapse,
} from '../../utils/d3SpecParser';

// Re-export the contrast primitives so callers/tests can verify a resolved
// force-directed colour against its effective background without reaching into
// chartTheme directly (the composited-edge / label contrast checks in the
// G-FORCE tests import these from here).
export { contrastRatio, compositeOver } from './chartTheme';

interface ForceNode {
  id: string;
  group?: number;
  size?: number;
  color?: string;
  label?: string;
  // d3-force adds these at runtime
  x?: number;
  y?: number;
  fx?: number | null;
  fy?: number | null;
}

interface ForceLink {
  source: string | ForceNode;
  target: string | ForceNode;
  value?: number;
  color?: string;
}

interface ForceStyle {
  background?: string;
  nodeColors?: Record<string, string>;
  nodeColor?: string;
  linkColor?: string;
  linkOpacity?: number;
  labelColor?: string;
  fontSize?: number;
}

/** Default palette for node groups when no explicit colors are given. */
const DEFAULT_GROUP_COLORS = [
  '#4e79a7', '#f28e2b', '#e15759', '#76b7b2', '#59a14f',
  '#edc948', '#b07aa1', '#ff9da7', '#9c755f', '#bab0ac',
];

/** Absolute clamp for a node's rendered radius (px). */
export const FORCE_MAX_NODE_RADIUS = 200;

/** Max characters shown in a node label before ellipsis truncation (D-021). */
export const FORCE_MAX_LABEL_CHARS = 24;

/**
 * Minimum EFFECTIVE link stroke-opacity actually applied, regardless of a lower
 * caller `style.linkOpacity` (D-095). A user value below this composites the
 * edge under the 3:1 graphical floor on both canonical surfaces (0.08 -> ~1.05:1
 * light / ~1.27:1 dark). At 0.5 a canvas-opposite stroke reaches 3.98:1 on
 * #ffffff and 5.04:1 on #212121, so readableStroke can always lift the edge to
 * the floor. Only raises a too-faint value; a higher opacity is left as-is.
 */
export const FORCE_MIN_LINK_OPACITY = 0.5;

/**
 * Interactive zoom-out floor (used for the d3.zoom scaleExtent lower bound).
 * This is a UX bound on how far a user may pan/zoom out, NOT a bound on the
 * automatic fit — see FORCE_FIT_MIN_K. Kept for API compatibility with tests
 * and callers that reference it.
 */
export const FORCE_MIN_FIT_SCALE = 0.05;

/**
 * Positivity guard for the AUTOMATIC fit-to-extent scale (D-110, ex-D-094).
 *
 * The fit's whole job is CONTAINMENT: it must always be able to shrink the
 * settled layout enough to fit the frame. Any non-trivial lower floor on the
 * fit scale can therefore only ever clip a sufficiently large graph — the 0.2
 * floor lost 20-50% of a 6000px-extent graph, and even the lowered 0.05 floor
 * still clamped-and-clipped w2-02/w2-15 whose settled extents exceed ~20x the
 * canvas (needed k < 0.05). Legibility at small k is handled independently by
 * effectiveLabelFontSize (labels enlarge as k shrinks) and the declutter pass,
 * so the fit no longer needs a legibility floor at all. This is a bare
 * epsilon that only keeps k strictly positive and finite; containment always
 * wins. computeFitTransform still applies the maxScale ceiling (2x) so a tiny
 * graph is not blown up.
 */
export const FORCE_FIT_MIN_K = 1e-4;

/**
 * Sane bounds for the render canvas (D-092). A declared width/height that is
 * grossly oversized (6000x4000 -> sub-pixel text), extreme-aspect (3000x200,
 * 15:1) or sub-sized (120x90) renders illegibly or effectively blank because the
 * viewBox is the declared w/h scaled uniformly into a differently-shaped frame.
 * normalizeForceCanvas clamps each dimension into [MIN, MAX] and caps the aspect
 * ratio; the 700x500 default is within range and passes through unchanged.
 */
export const FORCE_MIN_CANVAS_DIM = 320;
export const FORCE_MAX_CANVAS_DIM = 2000;
export const FORCE_MAX_CANVAS_ASPECT = 3;

/**
 * Canonical page surfaces used for contrast resolution when the caller does not
 * pin an explicit background. The DARK surface matches the app's dark page
 * (~#212121) rather than the old hardcoded #1a1a2e, which sat at only 1.06:1
 * against the page and produced a two-tone split panel (D-019).
 */
export const FORCE_LIGHT_BG = '#ffffff';
export const FORCE_DARK_BG = '#212121';

export interface ForceColorResolution {
  /** Opaque hex used for ALL contrast math (the effective canvas). */
  effectiveBg: string;
  /** SVG background to paint, or null = leave transparent so the page shows
   *  through (prevents the dark two-tone seam). */
  paintBg: string | null;
  /** Link stroke colour, guaranteed to clear 3:1 against effectiveBg once
   *  composited at linkOpacity. */
  linkStroke: string;
  /** Link stroke-opacity actually applied. */
  linkOpacity: number;
  /** Node/label text colour, contrast-reconciled against effectiveBg. */
  labelColor: string;
  /** Whether the effective canvas is dark (drives node-stroke halo direction). */
  darkCanvas: boolean;
}

/**
 * Nudge a stroke colour so that, composited over `bg` at `opacity`, it clears
 * `minRatio` (WCAG graphical floor). The stroke is pushed toward the
 * canvas-opposite (white on a dark canvas, black on a light one) in fixed steps;
 * if even the extreme cannot reach the floor at this opacity the extreme is
 * returned (best effort). Pure/testable.
 */
export function readableStroke(
  input: string,
  bg: string,
  opacity: number,
  fallback: string,
  minRatio = 3,
): string {
  const c = classifyColor(input);
  // Resolve a named CSS colour so its composited contrast CAN be reasoned about
  // (D-001). Already-readable at this opacity -> keep verbatim (identity); below
  // the floor -> fall through and nudge toward the canvas-opposite; an unknown
  // name (uncomputable) -> pass through unchanged.
  let hex: string;
  if (c && c.hex) {
    hex = c.hex;
  } else if (c && c.named) {
    const resolved = namedColorToHex(c.named);
    if (!resolved) return c.named;
    if (contrastRatio(compositeOver(resolved, bg, opacity), bg) >= minRatio) return c.named;
    hex = resolved;
  } else {
    hex = classifyColor(fallback)?.hex || fallback;
  }
  const dark = isDarkBackground(bg);
  const target = dark ? '#ffffff' : '#000000';
  // Try the requested colour first, then blend toward the canvas-opposite.
  const parse = (h: string): [number, number, number] | null => {
    // Accept BOTH 3-digit (#468) and 6-digit (#446688) hex. A 6-digit-only regex
    // dropped 3-digit strokes: classifyColor returns the raw 3-digit hex verbatim
    // ({hex:'#468'}), parse then returned null and `if (!start) return hex` emitted
    // the un-lifted short hex, so a low-contrast link stroke (e.g. #468 on #1f1f1f
    // = 2.69:1) skipped the dark-theme contrast lift entirely (D-400). Node fills
    // route through hexToRgb which already expands 3-digit, so only strokes leaked.
    let s = h.trim().replace(/^#/, '');
    if (/^[0-9a-f]{3}$/i.test(s)) s = s.split('').map((ch) => ch + ch).join('');
    if (!/^[0-9a-f]{6}$/i.test(s)) return null;
    return [parseInt(s.slice(0, 2), 16), parseInt(s.slice(2, 4), 16), parseInt(s.slice(4, 6), 16)];
  };
  const start = parse(hex);
  const goal = parse(target)!;
  if (!start) return hex;
  let best = hex;
  for (let t = 0; t <= 1.0001; t += 0.1) {
    const cand = '#' + [0, 1, 2]
      .map((i) => Math.round(start[i] + (goal[i] - start[i]) * t).toString(16).padStart(2, '0'))
      .join('');
    best = cand;
    if (contrastRatio(compositeOver(cand, bg, opacity), bg) >= minRatio) return cand;
  }
  return best;
}

/**
 * Resolve every theme-dependent colour for a force-directed render FROM the
 * effective canvas, not a raw isDarkMode flag.
 *   - D-019: paint no background unless the caller pins one, so the SVG inherits
 *     the page surface (no #1a1a2e-vs-page seam); effectiveBg = pinned hex if
 *     given, else the theme page surface.
 *   - D-017: default link stroke + opacity chosen so the composited edge clears
 *     3:1 in both themes (was #999/#555 @0.6 -> 1.78/1.56, ghost hairlines).
 *   - D-018: label colour is a per-canvas default, and a caller-supplied
 *     labelColor is contrast-reconciled against the effective canvas (text 4.5
 *     floor) instead of being passed through verbatim.
 * Pure/testable (no DOM, no d3).
 */

/**
 * Floor a link stroke-opacity so `stroke` composited over `bg` clears the 3:1
 * graphical floor (D-095). A caller opacity that already clears the floor (e.g.
 * the 0.9 default) is returned verbatim; a too-faint value (0.08 -> ~1.05:1) is
 * raised in small steps to the minimum opacity at which the stroke clears the
 * floor. FORCE_MIN_LINK_OPACITY is an absolute lower bound. The stroke passed in
 * resolveForceColors is the canvas-opposite (white on dark, black on light) —
 * the best case readableStroke can nudge to — so the returned opacity guarantees
 * SOME stroke can reach the floor. Pure/testable.
 */
export function floorLinkOpacity(
  stroke: string,
  bg: string,
  opacity: number,
  minRatio = 3,
): number {
  const o = Number.isFinite(opacity) ? Math.max(0, Math.min(1, opacity)) : 0.9;
  const sHex = classifyColor(stroke)?.hex || (isDarkBackground(bg) ? '#ffffff' : '#000000');
  if (contrastRatio(compositeOver(sHex, bg, o), bg) >= minRatio) return o;
  const start = Math.max(o, FORCE_MIN_LINK_OPACITY);
  for (let a = start; a <= 1.0001; a += 0.05) {
    const aa = Math.min(1, a);
    if (contrastRatio(compositeOver(sHex, bg, aa), bg) >= minRatio) return aa;
  }
  return 1;
}

export function resolveForceColors(isDarkMode: boolean, style: ForceStyle = {}): ForceColorResolution {
  const themeBg = isDarkMode ? FORCE_DARK_BG : lightChartSurface();
  const explicit = classifyColor(style.background);
  const effectiveBg = explicit && explicit.hex ? explicit.hex : themeBg;
  const paintBg = style.background ? style.background : null;
  const darkCanvas = isDarkBackground(effectiveBg);

  const defaultLink = darkCanvas ? '#b0b0b0' : '#6b6b6b';
  // A caller `style.linkOpacity` was taken verbatim, so a value like 0.08
  // composited the edge to ~1.05:1 in both themes — the edges (the actual
  // information) vanished, leaving only arrowheads (D-095). Floor the APPLIED
  // opacity to whatever the canvas-opposite stroke needs to clear the 3:1
  // graphical floor (floorLinkOpacity); readableStroke then nudges the stroke to
  // reach it at that opacity. Only raises a too-faint value — a higher caller
  // opacity (and the 0.9 default) already clears the floor and is left verbatim,
  // so ordinary output is unchanged.
  const rawOpacity = typeof style.linkOpacity === 'number' ? style.linkOpacity : 0.9;
  const canvasOpposite = darkCanvas ? '#ffffff' : '#000000';
  const linkOpacity = floorLinkOpacity(canvasOpposite, effectiveBg, rawOpacity);
  const linkStroke = readableStroke(style.linkColor || defaultLink, effectiveBg, linkOpacity, defaultLink);

  const defaultLabel = darkCanvas ? '#e0e0e0' : '#333333';
  const labelColor = style.labelColor
    ? ensureReadableFill(style.labelColor, effectiveBg, defaultLabel, 4.5)
    : defaultLabel;

  return { effectiveBg, paintBg, linkStroke, linkOpacity, labelColor, darkCanvas };
}

/**
 * Rotate the hue of a hex colour by `deg` degrees (pure RGB<->HSL, no d3), used
 * to de-collide recycled group palette entries past the 10-entry table (D-020):
 * group index %10 alone made the 11th distinct group reuse the 1st group's
 * colour. A per-cycle golden-angle-ish rotation keeps recycled groups visually
 * distinct. Non-hex input is returned unchanged.
 */
export function rotateHue(hex: string, deg: number): string {
  const m = /^#?([0-9a-f]{6})$/i.exec((hex || '').trim());
  if (!m) return hex;
  const v = m[1];
  let r = parseInt(v.slice(0, 2), 16) / 255;
  let g = parseInt(v.slice(2, 4), 16) / 255;
  let b = parseInt(v.slice(4, 6), 16) / 255;
  const max = Math.max(r, g, b), min = Math.min(r, g, b);
  const l = (max + min) / 2;
  let h = 0, s = 0;
  const d = max - min;
  if (d !== 0) {
    s = l > 0.5 ? d / (2 - max - min) : d / (max + min);
    if (max === r) h = ((g - b) / d + (g < b ? 6 : 0));
    else if (max === g) h = (b - r) / d + 2;
    else h = (r - g) / d + 4;
    h *= 60;
  }
  h = (((h + deg) % 360) + 360) % 360;
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const mm = l - c / 2;
  let rp = 0, gp = 0, bp = 0;
  if (h < 60) { rp = c; gp = x; }
  else if (h < 120) { rp = x; gp = c; }
  else if (h < 180) { gp = c; bp = x; }
  else if (h < 240) { gp = x; bp = c; }
  else if (h < 300) { rp = x; bp = c; }
  else { rp = c; bp = x; }
  const toHex = (n: number) =>
    Math.max(0, Math.min(255, Math.round((n + mm) * 255))).toString(16).padStart(2, '0');
  return '#' + toHex(rp) + toHex(gp) + toHex(bp);
}

/**
 * Resolve the group-palette colour for a node group index, contrast-reconciled
 * against the EFFECTIVE canvas (D-020). DEFAULT_GROUP_COLORS is dark-tuned:
 * measured on #ffffff, half its entries fall below the 3:1 graphical floor
 * (e.g. #edc948 1.61, #76b7b2 2.29, #ff9da7 1.98) while all clear it on #212121.
 * Returning the raw entry therefore made light-theme groups near-invisible.
 * Here the entry is nudged toward the surface-opposite until it clears 3:1
 * (per-theme resolution, NOT a constant swap — dark entries are already fine and
 * pass through unchanged), and groups past the palette length are hue-rotated so
 * distinct groups no longer collapse onto the same colour at %10 recycling.
 * Pure/testable.
 */
export function groupColor(group: number | string | undefined, effectiveBg: string): string {
  const n = DEFAULT_GROUP_COLORS.length;
  // Coerce a numeric-STRING group ('1') to its number before indexing (D-399).
  // The wave-4 preprocessor coerces numeric strings for size/value/width/etc. but
  // NOT node.group, so a string group reached here and Number.isFinite('1') is
  // false -> gi fell to 0 and every node collapsed to DEFAULT_GROUP_COLORS[0],
  // destroying colour grouping. toFiniteOrUndefined parses "1"/"2" while still
  // rejecting NaN/Infinity/non-numeric.
  const gv = toFiniteOrUndefined(group as any);
  const gi = gv !== undefined ? Math.max(0, Math.trunc(gv)) : 0;
  const idx = gi % n;
  const cycle = Math.floor(gi / n);
  let base = DEFAULT_GROUP_COLORS[idx];
  if (cycle > 0) base = rotateHue(base, cycle * 137);
  return ensureReadableFill(base, effectiveBg, base, 3);
}

/**
 * Resolve a node's fill against the effective canvas. Precedence:
 *   node.color  ->  style.nodeColors[group]  ->  style.nodeColor (uniform)  ->
 *   group palette.
 * `style.nodeColor` (a declared ForceStyle option) was previously never read —
 * getNodeColor checked only d.color / nodeColors / palette, so a caller's
 * uniform fill was silently ignored and every node fell back to the palette
 * (D-121). A CALLER-supplied colour is contrast-reconciled (D-018/D-023):
 * transparent / zero-alpha / unresolvable tokens fall back to the palette (so a
 * colour can never erase a node), a near-surface hex is nudged to the floor.
 * The palette branch is itself reconciled via groupColor (D-020). Pure/testable.
 */
export function resolveNodeFill(
  d: { color?: string; group?: number | string },
  style: ForceStyle,
  effectiveBg: string,
): string {
  const palette = groupColor(d.group, effectiveBg);
  const nodeColors = style.nodeColors || {};
  const explicit = d.color || nodeColors[String(d.group ?? 0)] || style.nodeColor;
  if (explicit) return ensureReadableFill(explicit, effectiveBg, palette, 3);
  return palette;
}

/**
 * Resolve a single link's stroke. `link.color` (a declared ForceLink option) was
 * dropped because render set `stroke` ONCE on the parent <g> from the global
 * linkColor rather than per-datum, so per-link colours and any ok/warn/err
 * semantics were lost (D-121). Here a per-link colour is contrast-reconciled
 * against the effective canvas at the applied opacity (readableStroke), falling
 * back to the resolved default when absent/unresolvable. Pure/testable.
 */
export function resolveLinkStroke(
  link: { color?: string },
  effectiveBg: string,
  opacity: number,
  defaultStroke: string,
): string {
  if (link && link.color) return readableStroke(link.color, effectiveBg, opacity, defaultStroke);
  return defaultStroke;
}

/**
 * Shorten a link segment so it ends `targetR + gap` before the target node
 * centre, i.e. at the node's rim. The arrow marker is drawn with
 * markerUnits='userSpaceOnUse' (a fixed pixel size independent of stroke-width)
 * and its tip at the line's end coordinate, so shortening the segment to the rim
 * is what makes the arrowhead sit at — and scale independently of — the target
 * node, regardless of that node's radius (D-022). The old fixed refX=20 with the
 * default markerUnits='strokeWidth' drew a giant arrowhead over the node centre
 * on heavy edges and a near-invisible one on thin edges. Pure/testable.
 */
export function shortenToTarget(
  sx: number, sy: number, tx: number, ty: number, targetR: number, gap = 4,
): { x: number; y: number } {
  const dx = tx - sx, dy = ty - sy;
  const dist = Math.hypot(dx, dy);
  if (!(dist > 0)) return { x: tx, y: ty };
  const off = Math.max(0, targetR) + gap;
  const k = Math.max(0, (dist - off)) / dist;
  return { x: sx + dx * k, y: sy + dy * k };
}

/**
 * Normalise a raw {nodes, links} graph so edges are not silently dropped by the
 * render-time endpoint filter (D-124 — the "confident wrong picture" mode).
 * Two independent failures both left every edge unresolved, and with no link
 * force the hardcoded charge repulsion then flung the now-unlinked nodes
 * off-canvas with no signal to the user:
 *   1. endpoint aliases: links carrying `from`/`to` (or `src`/`dst`) never mapped
 *      to `source`/`target`, and nodes carrying `name` never mapped to `id`.
 *   2. array-index endpoints: numeric endpoints (d3-force's own documented
 *      default) never resolved against the `.id(d => d.id)` accessor.
 * Here node ids are back-filled from name/label, endpoint aliases are mapped, a
 * numeric (or numeric-string) endpoint that is not itself a real id resolves to
 * the node at that array index, and links whose endpoints still cannot resolve
 * are counted in `dropped` so the caller can warn instead of rendering a
 * scatter. Returns NEW objects; pure/testable.
 */
export function normalizeGraph<N extends Record<string, any>, L extends Record<string, any>>(
  nodes: N[],
  links: L[],
): { nodes: N[]; links: L[]; dropped: number } {
  const outNodes: N[] = (Array.isArray(nodes) ? nodes : []).map((raw) => {
    const n: Record<string, any> = { ...raw };
    if (n.id == null && n.name != null) n.id = n.name;
    if (n.id == null && n.label != null) n.id = n.label;
    return n as N;
  });
  const idByIndex = outNodes.map((n) => (n.id != null ? String(n.id) : ''));
  const idSet = new Set(idByIndex.filter((id) => id !== ''));

  const resolveEndpoint = (e: any): string => {
    if (e && typeof e === 'object') return e.id != null ? String(e.id) : '';
    if (typeof e === 'number') {
      const asId = String(e);
      if (idSet.has(asId)) return asId; // a real id that happens to be numeric
      if (Number.isInteger(e) && e >= 0 && e < idByIndex.length && idByIndex[e] !== '') return idByIndex[e];
      return '';
    }
    if (typeof e === 'string') {
      if (idSet.has(e)) return e;
      if (/^\d+$/.test(e)) {
        const i = Number(e);
        if (i >= 0 && i < idByIndex.length && idByIndex[i] !== '') return idByIndex[i];
      }
      return e; // an unknown string id — reported as dropped below
    }
    return '';
  };

  let dropped = 0;
  const outLinks: L[] = [];
  for (const raw of Array.isArray(links) ? links : []) {
    const l: Record<string, any> = { ...raw };
    const s = l.source != null ? l.source : (l.from != null ? l.from : l.src);
    const t = l.target != null ? l.target : (l.to != null ? l.to : l.dst);
    const sid = resolveEndpoint(s);
    const tid = resolveEndpoint(t);
    if (idSet.has(sid) && idSet.has(tid)) {
      l.source = sid;
      l.target = tid;
      outLinks.push(l as L);
    } else {
      dropped++;
    }
  }
  return { nodes: outNodes, links: outLinks, dropped };
}

export interface FitTransform { k: number; x: number; y: number; }

/**
 * Compute a zoom-to-bounds transform that fits the settled node extent (each
 * point's circle included) into the [padding, size-padding] viewport, centred.
 *
 * The plugin sizes the SVG to a fixed viewBox with overflow:hidden and never
 * fit the settled simulation, so any graph larger than the box — plus
 * disconnected components thrown wide by charge repulsion, and extreme aspect
 * ratios — was silently clipped or ejected off-canvas (D-016). Applying this
 * transform to the zoom group re-centres and scales the graph to fit.
 *
 * Scale is clamped to (FORCE_FIT_MIN_K, 2] (D-110, ex-D-094): the automatic fit
 * carries only a bare positivity floor, so a graph of ANY settled extent is
 * CONTAINED rather than clamped-then-clipped. The old 0.2 floor lost ~20-50% of
 * a 6000px-extent graph; even a 0.05 floor still clipped w2-02/w2-15, whose
 * settled extents exceed ~20x the canvas (needed k < 0.05). Only the 2x ceiling
 * remains, so a tiny graph is not blown up. On-screen label legibility at small
 * k is preserved separately by effectiveLabelFontSize.
 * Non-finite points are ignored; fewer than one usable point returns identity.
 * Pure/testable.
 */
export function computeFitTransform(
  points: Array<{ x: number; y: number; r?: number }>,
  width: number,
  height: number,
  padding = 30,
  minScale = FORCE_FIT_MIN_K,
  maxScale = 2,
): FitTransform {
  const pts = (points || []).filter(
    (p) => p && Number.isFinite(p.x) && Number.isFinite(p.y),
  );
  if (pts.length === 0 || !(width > 0) || !(height > 0)) return { k: 1, x: 0, y: 0 };

  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const p of pts) {
    const r = Number.isFinite(p.r as number) ? Math.max(0, p.r as number) : 0;
    minX = Math.min(minX, p.x - r);
    minY = Math.min(minY, p.y - r);
    maxX = Math.max(maxX, p.x + r);
    maxY = Math.max(maxY, p.y + r);
  }
  const bw = maxX - minX;
  const bh = maxY - minY;
  const availW = Math.max(1, width - 2 * padding);
  const availH = Math.max(1, height - 2 * padding);

  let k = Math.min(availW / (bw || 1), availH / (bh || 1));
  if (!Number.isFinite(k) || k <= 0) k = 1;
  k = Math.max(minScale, Math.min(maxScale, k));

  const cx = (minX + maxX) / 2;
  const cy = (minY + maxY) / 2;
  return { k, x: width / 2 - k * cx, y: height / 2 - k * cy };
}

/**
 * The minimum on-screen pixel size a node label must render at, AFTER the
 * fit-to-extent zoom scale is applied. Labels live inside the zoom group `g`,
 * which computeFitTransform scales by `fit.k` — so a label authored at
 * `fontSize` px renders on-screen at `fontSize * fit.k` px. For a large graph
 * (e.g. a 6000-wide extent fitted into a ~1280px frame, k≈0.213) a 10px label
 * collapses to ~2px, and a caller `style.fontSize` of 4 renders unreadable 4px
 * glyphs even at k≈1 (D-122).
 */
export const FORCE_MIN_LABEL_ON_SCREEN_PX = 9;

/**
 * Compute the font-size (in user/pre-scale units) to APPLY to node labels so
 * that, once the fit-to-extent scale `fitK` is applied by the zoom group, the
 * on-screen size clears FORCE_MIN_LABEL_ON_SCREEN_PX. A caller-chosen larger
 * size is never shrunk; we only enlarge to meet the floor.
 *
 *   applied = max(base, floor / k)   →   on-screen = applied * k >= floor
 *
 * `fitK` is clamped to (0, 2] by computeFitTransform, so the applied size is
 * bounded (floor / 0.2 = 45px worst case). Pure/testable.
 */
export function effectiveLabelFontSize(
  baseFont: number,
  fitK: number,
  floorPx = FORCE_MIN_LABEL_ON_SCREEN_PX,
): number {
  const base = Number.isFinite(baseFont) && baseFont > 0 ? baseFont : 10;
  const k = Number.isFinite(fitK) && fitK > 0 ? fitK : 1;
  return Math.max(base, floorPx / k);
}

/**
 * Minimum on-screen pixel RADIUS a node disc must render at AFTER the
 * fit-to-extent zoom scale `fit.k` is applied (D-369/D-393). computeFitTransform
 * scales the whole zoom group by k, so a disc authored at radius `r` renders
 * on-screen at `r * k`. For a large settled extent fitted into the frame (k can
 * fall below 0.01) every node collapses to a sub-pixel dot and the topology /
 * 20-group palette becomes unreadable — the label floor
 * (effectiveLabelFontSize) already counter-scales labels but nothing did the
 * same for the discs. This is the disc analog of FORCE_MIN_LABEL_ON_SCREEN_PX.
 */
export const FORCE_MIN_NODE_RADIUS_ON_SCREEN_PX = 2.5;

/**
 * Compute the pre-scale (user-space) radius to APPLY to a node disc so that,
 * once the fit scale `fitK` is applied, the on-screen radius clears
 * FORCE_MIN_NODE_RADIUS_ON_SCREEN_PX. A larger authored radius is never shrunk;
 * we only enlarge to meet the floor.
 *
 *   applied = max(baseR, floor / k)   →   on-screen = applied * k >= floor
 *
 * At k≈1 (a small graph that is not scaled down) this is a no-op, so ordinary
 * output is untouched; it only fires when a large extent forces a tiny k. Pure/
 * testable.
 */
export function effectiveNodeRadius(
  baseR: number,
  fitK: number,
  floorPx = FORCE_MIN_NODE_RADIUS_ON_SCREEN_PX,
): number {
  const r = Number.isFinite(baseR) && baseR > 0 ? baseR : 0;
  const k = Number.isFinite(fitK) && fitK > 0 ? fitK : 1;
  return Math.max(r, floorPx / k);
}

/**
 * Minimum on-screen pixel STROKE-WIDTH a link must render at after the fit scale
 * is applied (D-369/D-393). A link stroke authored at `w` renders on-screen at
 * `w * k`; at tiny k the edges dissolve into sub-pixel hairlines so which node
 * links to which is unrecoverable and the graph reads as a floating word cloud.
 */
export const FORCE_MIN_LINK_STROKE_ON_SCREEN_PX = 0.75;

/**
 * Pre-scale stroke-width to APPLY to a link so on-screen width clears
 * FORCE_MIN_LINK_STROKE_ON_SCREEN_PX. Larger authored strokes are never thinned.
 * No-op at k≈1. Pure/testable.
 */
export function effectiveLinkStrokeWidth(
  baseW: number,
  fitK: number,
  floorPx = FORCE_MIN_LINK_STROKE_ON_SCREEN_PX,
): number {
  const w = Number.isFinite(baseW) && baseW > 0 ? baseW : 1;
  const k = Number.isFinite(fitK) && fitK > 0 ? fitK : 1;
  return Math.max(w, floorPx / k);
}

/**
 * True when a link's endpoints are the same node (a self-loop). Endpoints may be
 * raw ids (before d3-force resolves them) or node objects (after), so compare by
 * identity and by resolved id. Pure/testable (D-397).
 */
export function isSelfLoopLink(link: any): boolean {
  if (!link) return false;
  const s = link.source;
  const t = link.target;
  if (s == null || t == null) return false;
  if (s === t) return true;
  const sid = typeof s === 'object' ? s.id : s;
  const tid = typeof t === 'object' ? t.id : t;
  return sid != null && tid != null && String(sid) === String(tid);
}

/**
 * SVG path for a self-loop drawn as a small arc that bulges up-and-right off the
 * node rim and returns to the rim, so a source===target edge reads as a visible
 * loop rather than a degenerate zero-length arrowhead stub at the rim (D-397).
 * The arc starts near the top of the disc and ends near the right of the disc so
 * the fixed-size arrowhead (marker-end) sits at the returning rim. Pure/testable.
 */
export function selfLoopPath(cx: number, cy: number, r: number): string {
  const x = Number.isFinite(cx) ? cx : 0;
  const y = Number.isFinite(cy) ? cy : 0;
  const rr = Number.isFinite(r) && r > 0 ? r : 8;
  const loop = Math.max(rr * 1.8, rr + 12);
  const x0 = x - rr * 0.35;
  const y0 = y - rr * 0.94;
  const x1 = x + rr * 0.94;
  const y1 = y - rr * 0.35;
  const c1x = x - loop * 0.7;
  const c1y = y - loop * 1.9;
  const c2x = x + loop * 1.9;
  const c2y = y - loop * 0.7;
  return `M${x0},${y0} C${c1x},${c1y} ${c2x},${c2y} ${x1},${y1}`;
}

/**
 * Fraction of the shorter canvas dimension that a node radius may occupy. A
 * node radius past this is disproportionate to the drawing area regardless of
 * the absolute FORCE_MAX_NODE_RADIUS cap.
 */
export const FORCE_NODE_RADIUS_CANVAS_FRACTION = 0.18;

/**
 * Clamp a node radius to a fraction of the canvas rather than the fixed
 * FORCE_MAX_NODE_RADIUS constant. FORCE_MAX_NODE_RADIUS=200 permitted a 400px
 * diameter disc inside a 500px-tall default canvas; at high node counts a few
 * such clamped discs plus forceCollide(size+4) evict every other node off the
 * canvas, so almost no labels survive (D-123). The canvas-relative cap keeps
 * the largest disc proportionate to the drawing area. A small floor (12px)
 * ensures nodes stay visible on a tiny canvas, and the absolute
 * FORCE_MAX_NODE_RADIUS remains an upper bound. Pure/testable.
 */
export function clampNodeRadiusToCanvas(r: number, width: number, height: number): number {
  const rr = Number.isFinite(r) && r > 0 ? r : 0;
  const w = Number.isFinite(width) && width > 0 ? width : 0;
  const h = Number.isFinite(height) && height > 0 ? height : 0;
  const shorter = Math.min(w || Infinity, h || Infinity);
  const canvasCap = Number.isFinite(shorter)
    ? shorter * FORCE_NODE_RADIUS_CANVAS_FRACTION
    : FORCE_MAX_NODE_RADIUS;
  const cap = Math.max(12, Math.min(FORCE_MAX_NODE_RADIUS, canvasCap));
  return Math.min(rr, cap);
}

/**
 * Normalise a declared render canvas into a legible range (D-092). A grossly
 * oversized canvas (6000x4000) drives on-screen text sub-pixel; an extreme
 * aspect ratio (3000x200 = 15:1, or 200x3000) collapses the graph into a thin
 * band; a sub-sized canvas (120x90) leaves it effectively blank. Each dimension
 * is clamped into [FORCE_MIN_CANVAS_DIM, FORCE_MAX_CANVAS_DIM] and the aspect
 * ratio is capped at FORCE_MAX_CANVAS_ASPECT by shrinking the longer side. A
 * canvas already within range (including the 700x500 default) passes through
 * unchanged, so ordinary output is untouched. Pure/testable.
 */
export function normalizeForceCanvas(
  width: number,
  height: number,
): { width: number; height: number } {
  let w = Number.isFinite(width) && width > 0 ? width : 700;
  let h = Number.isFinite(height) && height > 0 ? height : 500;
  w = Math.max(FORCE_MIN_CANVAS_DIM, Math.min(FORCE_MAX_CANVAS_DIM, w));
  h = Math.max(FORCE_MIN_CANVAS_DIM, Math.min(FORCE_MAX_CANVAS_DIM, h));
  if (w > h * FORCE_MAX_CANVAS_ASPECT) w = h * FORCE_MAX_CANVAS_ASPECT;
  else if (h > w * FORCE_MAX_CANVAS_ASPECT) h = w * FORCE_MAX_CANVAS_ASPECT;
  return { width: Math.round(w), height: Math.round(h) };
}

/**
 * Margin (px) subtracted from the capture viewport when sizing the SVG render
 * frame: the harness container has 16px padding on each side plus a small
 * border-radius / rounding allowance. Keeps the emitted SVG strictly inside the
 * visible capture window so it is never cropped by the container's overflow.
 */
export const FORCE_FRAME_MARGIN = 48;

/**
 * Size the on-screen RENDER FRAME (the SVG's intrinsic width/height and viewBox)
 * so it fits inside the actual capture viewport, preserving the declared canvas
 * aspect ratio (D-368/D-392/D-107/D-108/D-369).
 *
 * The layout runs in the DECLARED (normalised) canvas space — up to
 * FORCE_MAX_CANVAS_DIM (2000) — but the SVG must be DISPLAYED at a size the
 * capture window can show. Previously the SVG was emitted at the declared canvas
 * size and relied on CSS `max-width:100%/height:auto` to shrink-to-container;
 * that (a) is defeated when the harness pins the container to the declared width
 * (so the oversized SVG overflows the viewport and is cropped on the
 * right/bottom), and (b) when it DOES shrink, the CSS downscale is invisible to
 * the fit-to-extent scale `fit.k`, so the on-screen legibility floors
 * (effectiveNodeRadius / effectiveLabelFontSize / effectiveLinkStrokeWidth),
 * which assume on-screen px == user px * fit.k, are wrong and every node
 * collapses to a sub-pixel dot.
 *
 * Framing the SVG to `min(declared, viewport - margin)` and fitting the settled
 * graph INTO that frame makes the SVG display 1:1 (no CSS downscale), so
 * `fit.k` reflects the true on-screen scale and the counter-scaling floors
 * become correct, while nothing ever exceeds the capture window. A declared
 * canvas already within the viewport passes through unchanged (s === 1), so the
 * common 700x500 / sub-viewport case is byte-identical. Pure/testable — the
 * viewport is injected so it is deterministic under test.
 */
export function fitFrameToViewport(
  width: number,
  height: number,
  viewportWidth: number,
  viewportHeight: number,
  margin: number = FORCE_FRAME_MARGIN,
): { width: number; height: number } {
  const w = Number.isFinite(width) && width > 0 ? width : 700;
  const h = Number.isFinite(height) && height > 0 ? height : 500;
  const vw = Number.isFinite(viewportWidth) && viewportWidth > 0 ? viewportWidth : 1280;
  const vh = Number.isFinite(viewportHeight) && viewportHeight > 0 ? viewportHeight : 960;
  const m = Number.isFinite(margin) && margin >= 0 ? margin : 0;
  const maxW = Math.max(FORCE_MIN_CANVAS_DIM, vw - m);
  const maxH = Math.max(FORCE_MIN_CANVAS_DIM, vh - m);
  const s = Math.min(1, maxW / w, maxH / h);
  return { width: Math.round(w * s), height: Math.round(h * s) };
}

/**
 * Read the current browser viewport (the headless capture window). Falls back to
 * the golden-tier default (1280x960) when no DOM is present (unit test / SSR).
 */
export function currentViewport(): { width: number; height: number } {
  if (typeof window !== 'undefined') {
    const w = (window as any).innerWidth;
    const h = (window as any).innerHeight;
    if (Number.isFinite(w) && w > 0 && Number.isFinite(h) && h > 0) {
      return { width: w, height: h };
    }
  }
  return { width: 1280, height: 960 };
}

/**
 * Build the point set the fit-to-extent transform must contain (D-091).
 * computeFitTransform previously fitted only the node discs ({x,y,r}); a node
 * label is drawn to the RIGHT of the node (x = radius+4 rightward) with no width
 * term, so the label extent was outside the fit box and clipped at the canvas
 * edge even for a graph that otherwise fits. Here each node contributes its disc
 * plus a point at the far end of its (truncated) label so the label's bounding
 * box is part of the extent. Label width is estimated at ~0.6em per glyph.
 * Non-finite node positions are skipped. Pure/testable.
 */
export function forceFitPoints(
  nodes: Array<{ x?: number; y?: number; label?: string; id?: string }>,
  radiusOf: (n: any) => number,
  fontSize: number,
): Array<{ x: number; y: number; r: number }> {
  const pts: Array<{ x: number; y: number; r: number }> = [];
  const fs = Number.isFinite(fontSize) && fontSize > 0 ? fontSize : 10;
  for (const n of nodes || []) {
    if (!Number.isFinite(n.x as number) || !Number.isFinite(n.y as number)) continue;
    const x = n.x as number;
    const y = n.y as number;
    const rr = radiusOf(n);
    pts.push({ x, y, r: rr + 4 });
    const raw = String(n.label != null ? n.label : (n.id != null ? n.id : ''));
    if (raw) {
      const chars = Math.min(raw.length, FORCE_MAX_LABEL_CHARS);
      const labelEndX = x + labelRightExtent(chars, rr, fs);
      // A zero-height point at the label's far end plus a small vertical extent
      // (half the font) so the label band is bounded on both axes.
      pts.push({ x: labelEndX, y: y + 3, r: Math.max(2, fs / 2) });
    }
  }
  return pts;
}

/**
 * The rightward extent (from a node centre) that its label occupies: the node
 * radius, a small gap, plus the label width estimated at ~0.6em per glyph
 * (D-091). Fitting only the node discs omitted this and clipped labels at the
 * canvas edge. Degenerate inputs coerce to safe finite values. Pure/testable.
 */
export function labelRightExtent(len: number, r: number, fontSize: number): number {
  const L = Number.isFinite(len) && len > 0 ? len : 0;
  const rr = Number.isFinite(r) && r > 0 ? r : 0;
  const fs = Number.isFinite(fontSize) && fontSize > 0 ? fontSize : 10;
  return rr + 4 + L * fs * 0.6;
}

/**
 * Fit that accounts for the on-screen legibility COUNTER-SCALING (D-394, extends
 * D-091/D-369/D-393/D-122).
 *
 * computeFitTransform(forceFitPoints(nodes, radiusOf, fontSize)) frames the
 * graph using the BASE node radii and the AUTHORED fontSize. But once fit.k is
 * known the render path ENLARGES the drawn discs (effectiveNodeRadius) and
 * labels (effectiveLabelFontSize) in USER space so their ON-SCREEN size clears
 * the legibility floors — and at a small fit.k (a large settled extent, e.g. an
 * extreme-aspect 200x3000 canvas or an oversized 6000x4000 one with 40 nodes)
 * that enlargement is substantial (floor/k). The enlarged discs/labels then
 * reach PAST the extent the first fit framed, so nodes and labels are clipped at
 * the canvas edge even though the base-radius fit reported that it "fit"
 * (force-directed w2-08 nodes-clipped; the label-edge clip of d3 w2-13).
 *
 * Refine the fit ONCE using the DRAWN (counter-scaled) radius and applied font
 * at the first fit's k, so the enlarged content is contained. A SINGLE pass
 * (not an iterate-to-convergence loop) is used deliberately: feeding the
 * floor-driven label enlargement (which grows as 1/k) back into the fit
 * repeatedly would spiral k toward zero, so exactly one correction is applied —
 * it removes the dominant first-pass omission without collapsing the graph. It
 * is a strict no-op at k≈1 (drawn radius == base, applied font == base), leaving
 * ordinary small/medium graphs byte-identical. Pure/testable.
 */
export function computeCounterScaledFit(
  nodes: Array<{ x?: number; y?: number; label?: string; id?: string }>,
  radiusOf: (n: any) => number,
  fontSize: number,
  width: number,
  height: number,
  padding = 30,
): FitTransform {
  const base = computeFitTransform(forceFitPoints(nodes, radiusOf, fontSize), width, height, padding);
  const k = base.k;
  const drawRadiusOf = (n: any) => effectiveNodeRadius(radiusOf(n), k);
  const appliedFont = effectiveLabelFontSize(fontSize, k);
  // No-op fast path: when the floors do not enlarge anything (k≈1 / clamped),
  // the refined extent equals the base extent, so return the base fit unchanged.
  if (appliedFont <= fontSize + 1e-9) {
    let enlarged = false;
    for (const n of nodes || []) {
      if (drawRadiusOf(n) > radiusOf(n) + 1e-9) { enlarged = true; break; }
    }
    if (!enlarged) return base;
  }
  return computeFitTransform(
    forceFitPoints(nodes, drawRadiusOf, appliedFont),
    width,
    height,
    padding,
  );
}

/**
 * Greedy label declutter (D-093). Every node label was drawn unconditionally, so
 * at density labels overprint into an unreadable mat (worsened, not helped, by
 * the >=9px on-screen font floor). This selects which labels to SHOW by scanning
 * in priority order (larger nodes first) and keeping a label only when its
 * axis-aligned box does not overlap an already-kept one; hidden labels keep their
 * hover <title>. Boxes are expressed in a single consistent (user) space, so the
 * overlap test is scale-invariant. A sparse graph has no overlaps and shows every
 * label, so low-density output is unchanged. No geometry is moved. Pure/testable.
 */
export function selectVisibleLabels(
  boxes: Array<{ x0: number; y0: number; x1: number; y1: number; priority: number }>,
  discBoxes?: Array<{ x0: number; y0: number; x1: number; y1: number }>,
): boolean[] {
  const n = boxes.length;
  const vis = new Array(n).fill(false);
  const order = boxes
    .map((_, i) => i)
    .sort((a, b) => (boxes[b].priority - boxes[a].priority) || (a - b));
  const shown: number[] = [];
  const overlaps = (
    a: { x0: number; y0: number; x1: number; y1: number },
    b: { x0: number; y0: number; x1: number; y1: number },
  ) => a.x0 < b.x1 && a.x1 > b.x0 && a.y0 < b.y1 && a.y1 > b.y0;
  for (const i of order) {
    const b = boxes[i];
    let ok = true;
    // label-vs-label declutter (D-093)
    for (const j of shown) {
      if (overlaps(b, boxes[j])) { ok = false; break; }
    }
    // label-vs-disc declutter (D-395): a label drawn at a blind fixed offset can
    // overprint an ADJACENT node's DISC (not just another label). label-on-label
    // declutter above never caught that, so a light label overprinted a pale disc
    // at ~1.7:1. Hide a label whose box overlaps any OTHER node's disc; the hidden
    // label keeps its hover <title>, exactly like the label-on-label case. i's own
    // disc (discBoxes[i]) is skipped since the label is anchored just off its rim.
    if (ok && discBoxes) {
      for (let j = 0; j < discBoxes.length; j++) {
        if (j === i) continue;
        if (overlaps(b, discBoxes[j])) { ok = false; break; }
      }
    }
    if (ok) { vis[i] = true; shown.push(i); }
  }
  return vis;
}

/** Sides a node label may be drawn on, in the order placeLabels tries them. */
export type LabelSide = 'right' | 'left' | 'below' | 'above';
export const FORCE_LABEL_SIDES: readonly LabelSide[] = ['right', 'left', 'below', 'above'];

export interface LabelRect { x0: number; y0: number; x1: number; y1: number }

/** Gap (user units) between a node's rim and its label. */
const LABEL_GAP = 4;

/**
 * The box (user space) a label of estimated `width` occupies when drawn on
 * `side` of a disc centred at (cx, cy) with radius `r`. Consistent with
 * labelAttrsForSide: the right/left boxes span [baseline - fontSize, baseline]
 * with the baseline 3 below the centre, as the original right-side box did.
 */
export function labelBoxForSide(
  side: LabelSide, cx: number, cy: number, r: number, width: number, fontSize: number,
): LabelRect {
  switch (side) {
    case 'left':
      return { x0: cx - r - LABEL_GAP - width, y0: cy + 3 - fontSize, x1: cx - r - LABEL_GAP, y1: cy + 3 };
    case 'below':
      return { x0: cx - width / 2, y0: cy + r + LABEL_GAP, x1: cx + width / 2, y1: cy + r + LABEL_GAP + fontSize };
    case 'above':
      return { x0: cx - width / 2, y0: cy - r - LABEL_GAP - fontSize, x1: cx + width / 2, y1: cy - r - LABEL_GAP };
    default:
      return { x0: cx + r + LABEL_GAP, y0: cy + 3 - fontSize, x1: cx + r + LABEL_GAP + width, y1: cy + 3 };
  }
}

/** The <text> x / y / text-anchor (relative to the node centre) for `side`. */
export function labelAttrsForSide(
  side: LabelSide, r: number, fontSize: number,
): { x: number; y: number; anchor: 'start' | 'end' | 'middle' } {
  switch (side) {
    case 'left': return { x: -(r + LABEL_GAP), y: 3, anchor: 'end' };
    case 'below': return { x: 0, y: r + LABEL_GAP + fontSize * 0.8, anchor: 'middle' };
    case 'above': return { x: 0, y: -(r + LABEL_GAP) - fontSize * 0.2, anchor: 'middle' };
    default: return { x: r + LABEL_GAP, y: 3, anchor: 'start' };
  }
}

/**
 * Choose a side for every node label, or null to hide it.
 *
 * selectVisibleLabels (D-093/D-395) had one candidate per label, the right side,
 * so a node sitting just left of a larger node lost its label to that node's
 * disc although the space on its other sides was empty (force-directed
 * "Worker 2" left of "API"). Here labels are taken in priority order (larger
 * nodes first, then index) and each is drawn on the first side in
 * FORCE_LABEL_SIDES whose box overlaps no kept label, no OTHER node's disc,
 * and lies inside `bounds` (the visible frame in user space, when given).
 * Right is tried first, so every label the old declutter showed keeps its
 * position. A label is hidden only when all four sides are blocked.
 * Pure/testable.
 */
export function placeLabels(
  labels: Array<{ cx: number; cy: number; r: number; width: number; priority: number }>,
  fontSize: number,
  bounds?: LabelRect | null,
): Array<LabelSide | null> {
  const out: Array<LabelSide | null> = new Array(labels.length).fill(null);
  const discs: LabelRect[] = labels.map((l) => ({
    x0: l.cx - l.r, y0: l.cy - l.r, x1: l.cx + l.r, y1: l.cy + l.r,
  }));
  const overlaps = (a: LabelRect, b: LabelRect) =>
    a.x0 < b.x1 && a.x1 > b.x0 && a.y0 < b.y1 && a.y1 > b.y0;
  const inside = (a: LabelRect) => !bounds ||
    (a.x0 >= bounds.x0 && a.y0 >= bounds.y0 && a.x1 <= bounds.x1 && a.y1 <= bounds.y1);
  const order = labels
    .map((_, i) => i)
    .sort((a, b) => (labels[b].priority - labels[a].priority) || (a - b));
  const shown: LabelRect[] = [];
  for (const i of order) {
    const l = labels[i];
    if (![l.cx, l.cy, l.r, l.width].every(Number.isFinite)) continue;
    for (const side of FORCE_LABEL_SIDES) {
      const box = labelBoxForSide(side, l.cx, l.cy, l.r, l.width, fontSize);
      if (!inside(box)) continue;
      if (shown.some((s) => overlaps(box, s))) continue;
      if (discs.some((d, j) => j !== i && overlaps(box, d))) continue;
      out[i] = side;
      shown.push(box);
      break;
    }
  }
  return out;
}

/**
 * Coerce an arbitrary value to a finite number, or return `undefined` when it
 * cannot be (non-numeric string, NaN, +/-Infinity, null, object). Numeric
 * strings ("400", "3.5") are accepted; "NaN"/"Infinity"/"-Infinity" and
 * anything else become `undefined`.
 */
export function toFiniteOrUndefined(v: any): number | undefined {
  if (typeof v === 'number') return Number.isFinite(v) ? v : undefined;
  if (typeof v === 'string') {
    const trimmed = v.trim();
    if (trimmed === '') return undefined;
    const n = Number(trimmed);
    return Number.isFinite(n) ? n : undefined;
  }
  return undefined;
}

/**
 * Sanitize force-directed nodes so no non-finite value can reach the d3-force
 * simulation. This is the whole-class guard for the "total render hang" family
 * (ledger Issue 25): a node whose fixed-position pin (`fx`/`fy`) is a non-finite
 * value — e.g. the JSON strings "Infinity"/"-Infinity"/"NaN", or a raw
 * Infinity/NaN — poisons d3's quadtree. `d3.forceManyBody` builds a quadtree via
 * `cover()`, which DOUBLES its extent in a `while` loop until it contains every
 * point; an Infinity coordinate can never be covered, so the loop spins forever
 * and the simulation never emits a frame (30s timeout, zero output). A NaN pin
 * silently corrupts every node position to NaN instead.
 *
 * Rules (pure, no DOM):
 *   - `fx`/`fy`: kept only if they coerce to a finite number; otherwise the pin
 *     is DROPPED (property removed) so the node participates as a free node.
 *   - `size`/`radius`: coerced to a finite number, forced non-negative, and
 *     clamped to FORCE_MAX_NODE_RADIUS; non-finite/absent left untouched so the
 *     render path applies its own default.
 *   - all other fields (id, group, label, color, ...) are preserved verbatim.
 *
 * Returns NEW node objects (does not mutate the input).
 */
export const FORCE_PIN_DEJITTER_STEP = 10;

export function sanitizeForceNodes<T extends Record<string, any>>(nodes: T[]): T[] {
  if (!Array.isArray(nodes)) return [];
  const out = nodes.map((raw) => {
    const n: Record<string, any> = { ...raw };

    // Fixed-position pins: drop any non-finite pin outright.
    if ('fx' in n) {
      const fx = toFiniteOrUndefined(n.fx);
      if (fx === undefined) delete n.fx;
      else n.fx = fx;
    }
    if ('fy' in n) {
      const fy = toFiniteOrUndefined(n.fy);
      if (fy === undefined) delete n.fy;
      else n.fy = fy;
    }

    // Radius-ish numeric fields: clamp to a sane finite range when present.
    for (const key of ['size', 'radius'] as const) {
      if (key in n) {
        const val = toFiniteOrUndefined(n[key]);
        if (val === undefined) {
          delete n[key]; // let the render path fall back to its default
        } else {
          n[key] = Math.min(FORCE_MAX_NODE_RADIUS, Math.max(0, val));
        }
      }
    }

    return n as T;
  });

  // De-collide FULLY-PINNED coincident nodes (D-398). Multiple nodes pinned to
  // the SAME (fx, fy) stack exactly on top of one another and render as a single
  // disc — forceCollide cannot separate them because the positions are FIXED, so
  // N distinct nodes appear as one and their edges converge to a point. Keep the
  // first at its authored pin and fan the rest onto a small deterministic golden-
  // angle spiral around it, so each keeps a distinct fixed position near the
  // requested location (fit-to-extent then frames them all). Nodes with only one
  // axis pinned are not coincident points and are left untouched.
  const seen = new Map<string, number>();
  const GOLDEN = 2.399963229728653; // radians
  for (const n of out as Array<Record<string, any>>) {
    if (typeof n.fx !== 'number' || typeof n.fy !== 'number') continue;
    const key = `${n.fx},${n.fy}`;
    const m = seen.get(key) ?? 0;
    if (m > 0) {
      const r = FORCE_PIN_DEJITTER_STEP * Math.sqrt(m);
      const theta = m * GOLDEN;
      n.fx = n.fx + r * Math.cos(theta);
      n.fy = n.fy + r * Math.sin(theta);
    }
    seen.set(key, m + 1);
  }

  return out;
}

/**
 * Recover a structured force-directed spec from a `definition`-as-JSON-string
 * wrapper.
 *
 * `render_diagram` (app/mcp/tools/diagram_render.py) always ships the real spec
 * as a STRING under `spec.definition`, with only `type` on the outer wrapper
 * (e.g. `{ type: "force-directed", definition: "{...nodes,links,layout...}" }`).
 * `isForceDirectedSpec`/`render` read `nodes`/`links`/`layout` off the top-level
 * object, so a wrapped spec exposes no arrays -> `canHandle` returns false ->
 * findPluginForSpec returns undefined -> the D3Renderer orchestrator busy-retries
 * to a ~30s timeout with ZERO output (ledger Issue 40; same contract-mismatch
 * class as chord#23 / joint#2 / network#11 / music#17). This ALSO masks the
 * Issue-25 non-converging-sim family, because no plugin ever matches to run it.
 *
 * This lifts the structured fields (nodes/links, or data.nodes/data.links, plus
 * layout and any optional style/width/height/charge-family params) from the
 * parsed definition onto a shallow copy so downstream code sees the arrays it
 * expects. If the spec is ALREADY structured, or `definition` is absent /
 * non-JSON / carries no force-directed content, the spec is returned unchanged
 * (guarded — never hijacks a non-force spec).
 *
 * Exported for regression testing.
 */
/**
 * Strip a leading/trailing markdown code fence and any surrounding prose from a
 * definition string. Model output frequently wraps the JSON payload in a
 * ```json ... ``` fence (D-024); the old recovery bailed on the first char not
 * being '{' and never saw the byte-valid JSON inside. Handles a matched fence,
 * an unmatched leading/trailing fence, and a leading language tag.
 * Pure/testable.
 *
 * Both helpers live in utils/d3SpecParser; re-exported here for existing
 * callers and tests.
 */
export { stripDefinitionFence, normalizeSmartQuotes };

/**
 * Rewrite statement/member-separator SEMICOLONS to commas OUTSIDE of string
 * literals (D-037).
 *
 * JSON5 accepts `,` between array/object members but NOT `;`, so a model that
 * writes `{ "a": 1; "b": 2 }` or `[1; 2; 3]` (a habit borrowed from JS/CSS)
 * defeats even the tolerant parse and the whole spec stays unclaimable ->
 * "No plugin found" -> orchestrator retry-to-timeout with zero output
 * (chord-w4-15). A `;` inside a string value must be preserved. Because a bare
 * `;` is never a valid JSON5 separator, converting the out-of-string ones can
 * only ever RECOVER otherwise-doomed input — it cannot corrupt a valid JSON5
 * body (which has none). String scanning honours `\`-escapes so an escaped
 * quote does not prematurely close the literal. Pure/testable.
 */
export function normalizeSemicolonSeparators(raw: string): string {
  const s = String(raw);
  let out = '';
  let inStr: string | null = null; // the quote char of the open string, or null
  for (let i = 0; i < s.length; i++) {
    const ch = s[i];
    if (inStr) {
      out += ch;
      if (ch === '\\') {
        // Copy the escaped character verbatim so `\'` / `\"` don't end the string.
        if (i + 1 < s.length) out += s[++i];
        continue;
      }
      if (ch === inStr) inStr = null;
      continue;
    }
    if (ch === '"' || ch === "'") { inStr = ch; out += ch; continue; }
    out += ch === ';' ? ',' : ch;
  }
  return out;
}

/**
 * Lenient parse of a JSON-ish object string. Tries strict JSON.parse first
 * (fast path, unchanged behaviour), then json5 (trailing commas, unquoted keys,
 * single quotes, comments) after stripping a markdown fence, normalising smart
 * quotes, and slicing to the outermost {...} so leading prose / trailing
 * semicolons are ignored. When json5 still fails, retries ONCE with out-of-string
 * `;` member-separators rewritten to `,` (D-037). Returns the parsed object, or
 * `undefined` when it is unrecoverable. Pure/testable — no DOM.
 */
export function lenientParseObject(raw: any): any {
  if (typeof raw !== 'string') return undefined;
  return withBraceCollapse(lenientParseObjectOnce, raw);
}

function lenientParseObjectOnce(raw: string): any {
  const cleaned = normalizeSmartQuotes(stripDefinitionFence(raw)).trim();
  if (!cleaned) return undefined;
  const first = cleaned.indexOf('{');
  const last = cleaned.lastIndexOf('}');
  if (first === -1 || last === -1 || last < first) return undefined;
  const body = cleaned.slice(first, last + 1);
  try {
    return JSON.parse(body);
  } catch (_e) {
    /* fall through to json5 */
  }
  try {
    return JSON5.parse(body);
  } catch (_e2) {
    /* fall through to the semicolon-separator recovery below */
  }
  // Final fallback: a JSON5 body whose only remaining fault is `;` used as a
  // member separator (chord-w4-15). Semicolons are never a valid JSON5
  // separator, so this pass only recovers input that already failed strict
  // JSON and JSON5 — valid bodies never reach it, so existing consumers
  // (force-directed etc.) are byte-identical.
  try {
    return JSON5.parse(normalizeSemicolonSeparators(body));
  } catch (_e3) {
    return undefined;
  }
}

/**
 * Recursively locate the object that carries the force-directed graph. The old
 * probe only looked at the top level or one `data` level, so a graph nested one
 * level too deep under an arbitrary wrapper key (e.g. { graph: { nodes,links } })
 * was invisible -> no plugin matched -> 30s empty-DOM hang (D-024). Depth-limited
 * DFS for the first object holding a `nodes` array; `links` (or `edges`) is read
 * from the same container. Pure/testable.
 */
export function findGraphContainer(
  obj: any,
  depth = 0,
): { container: any; nodes: any[]; links: any[] } | undefined {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj) || depth > 4) return undefined;
  const linksOf = (o: any): any[] =>
    Array.isArray(o.links) ? o.links : Array.isArray(o.edges) ? o.edges : [];
  // Unambiguous `nodes` array — links read from the same container.
  if (Array.isArray(obj.nodes)) {
    return { container: obj, nodes: obj.nodes, links: linksOf(obj) };
  }
  // Alternately-named node arrays: vega-lite's `data.values`, or `vertices`
  // (D-097). findGraphContainer previously keyed ONLY on `nodes`, so a
  // vega-lite-style node array was never found -> no plugin claimed the spec ->
  // 30s empty-DOM hang. The links may be co-located here or live at the parsed
  // root (w4-09), in which case resolveForceDirectedSpec back-fills them. The
  // downstream type gate in isForceDirectedSpec prevents this from hijacking a
  // non-force spec, so no sibling-links requirement is needed.
  for (const k of ['values', 'vertices'] as const) {
    if (Array.isArray((obj as any)[k])) {
      return { container: obj, nodes: (obj as any)[k], links: linksOf(obj) };
    }
  }
  for (const key of Object.keys(obj)) {
    const found = findGraphContainer(obj[key], depth + 1);
    if (found) return found;
  }
  return undefined;
}

/**
 * Locate a links/edges array that belongs with a discovered node container but
 * may not be co-located with it (D-097). In the vega-lite dialect (w4-09) the
 * node array lives under `data.values` while the links sit at the parsed root,
 * so reading links only from the node container dropped every edge. Checks the
 * object, its `data` wrapper, then a shallow key scan for the first links/edges
 * array. Returns [] when none is found. Pure/testable.
 */
export function findLinkArray(obj: any): any[] {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return [];
  if (Array.isArray(obj.links)) return obj.links;
  if (Array.isArray(obj.edges)) return obj.edges;
  if (obj.data && typeof obj.data === 'object' && !Array.isArray(obj.data)) {
    if (Array.isArray(obj.data.links)) return obj.data.links;
    if (Array.isArray(obj.data.edges)) return obj.data.edges;
  }
  return [];
}

export function resolveForceDirectedSpec(spec: any): any {
  if (typeof spec !== 'object' || spec === null) return spec;

  // Already structured (nodes present at top level or under data)?
  const hasNodes = Array.isArray(spec.nodes) || Array.isArray(spec.data?.nodes);
  if (hasNodes) return spec;

  // Recover the graph either from a `definition` JSON STRING (the render_diagram
  // wrapper), or — when there is no definition string — from the spec OBJECT
  // itself. An object-form spec can bury nodes deeper than spec.data.nodes (e.g.
  // data.data.nodes), or carry `definition` as an already-parsed object; the old
  // `definition must be a string` guard returned such a spec untouched -> no
  // nodes surfaced -> unclaimable -> 30s empty-DOM hang (D-065).
  let parsed: any;
  if (typeof spec.definition === 'string' && spec.definition.trim() !== '') {
    // Lenient parse: strict JSON first, then a fence/smart-quote/json5 recovery
    // so trailing commas, unquoted keys, single/smart quotes, comments and a
    // leading markdown fence no longer leave the spec node-less. D-024.
    parsed = lenientParseObject(spec.definition);
    if (typeof parsed !== 'object' || parsed === null) return spec;
  } else {
    parsed = spec;
  }

  // Recursively discover the nodes/links container (top level, `data`, a wrapper
  // level deeper, or a vega-lite `values`/`vertices` node array). Requires
  // genuine force-directed content: without a nodes array there is nothing to
  // lay out, so leave the spec untouched for another plugin (never hijacks a
  // non-force spec).
  const graph = findGraphContainer(parsed);
  if (!graph) return spec;

  const resolved: any = { ...spec };
  resolved.nodes = graph.nodes;
  // Links may be co-located with the nodes, or (vega-lite dialect, w4-09) sit at
  // the parsed root while the node array is under `data.values`. Back-fill from
  // the root when the discovered container carries none (D-097).
  if (Array.isArray(graph.links) && graph.links.length > 0) {
    resolved.links = graph.links;
  } else {
    const rootLinks = findLinkArray(parsed);
    resolved.links = rootLinks.length > 0 ? rootLinks : graph.links;
  }
  // Tuning / geometry / style discriminators may live on the parsed root OR the
  // discovered container; prefer the container, fall back to the root.
  const pick = (key: string): any =>
    graph.container[key] !== undefined ? graph.container[key] : parsed[key];
  // The layout discriminator commonly lives INSIDE the stringified definition,
  // not on the wrapper; lift it so `isForceDirectedSpec` recognises the family.
  const layout = pick('layout');
  if (layout !== undefined) resolved.layout = layout;
  const parsedType = pick('type');
  if (parsedType !== undefined && resolved.type === undefined) resolved.type = parsedType;
  // Optional geometry / style / force-tuning fields, when present.
  for (const key of ['width', 'height', 'style', 'charge', 'collideRadius', 'linkDistance']) {
    const v = pick(key);
    if (v !== undefined) resolved[key] = v;
  }
  return resolved;
}

function isForceDirectedSpec(rawSpec: any): boolean {
  const spec = resolveForceDirectedSpec(rawSpec);
  if (typeof spec !== 'object' || spec === null) return false;

  // "d3" is a renderer-FAMILY name, not a concrete diagram type. A spec of
  // { type: "d3", layout: "force-directed"|"force", nodes, links } must map
  // onto this concrete plugin — otherwise no plugin's canHandle matches,
  // findPluginForSpec returns undefined, and the D3Renderer orchestrator
  // retries to a ~35s timeout (silent data loss / hang). See ledger Issue 3.
  const type = spec.type;
  const layout = spec.layout;
  const isForceType = type === 'force-directed' || type === 'force';
  // A bare { type: "d3", nodes, links } — the shape a user naively writes for a
  // network — carries NO layout hint. It used to be rejected to keep this plugin
  // from becoming a d3 catch-all, but that left it matching NO plugin at all:
  // findPluginForSpec returned undefined and the D3Renderer orchestrator busy-
  // retried to a ~30s empty-DOM timeout (D-015, silent data loss). The presence
  // of BOTH a nodes array AND a flat links (edge) array — enforced below — already
  // disambiguates the shape from the other d3-family layouts (chord needs a
  // matrix, tree/pack need `children`), so a missing OR force layout is safely
  // inferred as force-directed. A COMPETING explicit layout (chord/tree/radial/…)
  // is still rejected, so this never hijacks another engine's spec.
  const inferForce =
    layout === undefined ||
    layout === null ||
    layout === '' ||
    layout === 'force-directed' ||
    layout === 'force';
  const isD3Family = type === 'd3' && inferForce;
  if (!isForceType && !isD3Family) return false;

  // Nodes/links can be at top level or nested under data
  const nodes = spec.nodes || spec.data?.nodes;
  const links = spec.links || spec.data?.links;

  return Array.isArray(nodes) && Array.isArray(links) && nodes.length > 0;
}

export const forceDirectedPlugin: D3RenderPlugin = {
  name: 'force-directed',
  priority: 5,
  pointerInteractive: true, // nodes are dragged with d3-drag
  sizingConfig: {
    sizingStrategy: 'fixed',
    needsDynamicHeight: false,
    needsOverflowVisible: false,
    observeResize: false,
    containerStyles: {
      overflow: 'hidden',
    },
  },

  canHandle: isForceDirectedSpec,

  render: (container: HTMLElement, d3: any, rawSpec: any, isDarkMode: boolean): (() => void) => {
    // Recover a structured spec from a definition-as-JSON-string wrapper first
    // (render_diagram nests nodes/links/layout as a STRING under spec.definition;
    // without this, nodes/links are invisible and nothing renders). See Issue 40.
    const spec = resolveForceDirectedSpec(rawSpec);
    // Normalize spec: extract nodes/links from either location, then sanitize
    // node geometry. sanitizeForceNodes drops any non-finite fx/fy pin (the JSON
    // strings "Infinity"/"NaN", raw Infinity/NaN) — such a pin poisons d3's
    // forceManyBody quadtree cover() into an infinite doubling loop, hanging the
    // whole render to timeout with zero output. See ledger Issue 25.
    // Normalise endpoint/id aliases and array-index endpoints BEFORE sanitising
    // and filtering (D-124). Previously node ids came only from `n.id` and link
    // endpoints only from `source`/`target`, so a spec using `name`/`from`/`to`
    // (or numeric array-index endpoints) left every edge unresolved: with no link
    // force the charge repulsion then flung the now-unlinked nodes off-canvas —
    // a confident wrong picture with no signal. normalizeGraph back-fills ids
    // from name/label, maps from/to->source/target, resolves index endpoints,
    // and reports how many links still could not resolve.
    const norm = normalizeGraph<any, any>(
      spec.nodes || spec.data?.nodes || [],
      spec.links || spec.data?.links || [],
    );
    // Sanitize node geometry AFTER id normalisation: sanitizeForceNodes drops any
    // non-finite fx/fy pin (the JSON strings "Infinity"/"NaN", raw Infinity/NaN)
    // — such a pin poisons d3's forceManyBody quadtree cover() into an infinite
    // doubling loop, hanging the whole render to timeout with zero output. See
    // ledger Issue 25.
    const nodes: ForceNode[] = sanitizeForceNodes(norm.nodes);

    // normalizeGraph has already dropped links whose endpoints do not resolve to
    // a node (which also protects d3.forceLink().id() from its uncaught "node not
    // found" abort — see ledger Issue 3). Surface the drop instead of silently
    // rendering a scatter.
    const links: ForceLink[] = norm.links as ForceLink[];
    if (norm.dropped > 0) {
      // eslint-disable-next-line no-console
      console.warn(
        `[force-directed] dropped ${norm.dropped} link(s) with unresolved endpoints ` +
        `(no matching node id / index)`,
      );
    }

    const style: ForceStyle = spec.style || {};

    // Normalise the declared canvas into a legible range (D-092): a grossly
    // oversized / extreme-aspect / sub-sized canvas otherwise renders text
    // sub-pixel, as a thin band, or effectively blank. The 700x500 default is
    // in range and passes through unchanged. spec.width/height are coerced so a
    // numeric string ("3000") is honoured rather than dropped to the default.
    const { width, height } = normalizeForceCanvas(
      toFiniteOrUndefined(spec.width) ?? 700,
      toFiniteOrUndefined(spec.height) ?? 500,
    );
    // Resolve every theme-dependent colour from the EFFECTIVE canvas, not a raw
    // isDarkMode flag: no self-painted background (inherit the page, D-019),
    // link stroke/opacity that clears 3:1 composited (D-017), and a
    // contrast-reconciled label colour (D-018).
    const colors = resolveForceColors(isDarkMode, style);
    const { effectiveBg, paintBg, linkStroke: linkColor, linkOpacity, labelColor, darkCanvas } = colors;
    const fontSize = style.fontSize || 10;

    /**
     * Resolve a node's fill against the effective canvas via resolveNodeFill:
     *   node.color -> style.nodeColors[group] -> style.nodeColor -> group palette,
     * with a caller colour contrast-reconciled (transparent/zero-alpha/token fall
     * back to the palette so geometry is never erased) and the palette branch
     * itself nudged to the graphical floor per-theme (D-018/D-020/D-023). The
     * previously-ignored uniform style.nodeColor is now honoured (D-121).
     */
    const getNodeColor = (d: ForceNode): string => resolveNodeFill(d, style, effectiveBg);

    // Effective draw radius: clamp the node radius to a fraction of the canvas
    // (not the fixed FORCE_MAX_NODE_RADIUS constant) so an oversized disc cannot,
    // together with forceCollide, evict every other node off the canvas (D-123).
    const radiusOf = (d: ForceNode): number =>
      clampNodeRadiusToCanvas(d.size || 8, width, height);

    // Clear container
    d3.select(container).selectAll('*').remove();

    // Shrink-to-container like every other d3 plugin (graphviz / mermaid /
    // joint / d2): the SVG's INTRINSIC width/height is the declared/normalised
    // canvas, which routinely exceeds the capture viewport (a declared
    // 900x700 / 1000x800 / 1400x1000 canvas vs the ~632x464 window). Sized at
    // fixed pixels with no responsive scaling, the container's overflow:hidden
    // then CROPS the right/bottom off — and the fit-to-extent transform below
    // fits the nodes into the DECLARED CANVAS, not into the viewport, so it can
    // never prevent this crop (G-2ca2a0: D-107/D-108/D-110/D-368,
    // "fixed-pixel-svg-exceeds-render-viewport-cropped" /
    // "no-fit-to-extent-nodes-clipped-offscreen"). viewBox + preserveAspectRatio
    // 'xMidYMid meet' plus max-width:100% / height:auto scale the WHOLE logical
    // canvas (with the fit-centred graph inside it) down to fit the viewport, so
    // nothing is clipped. Matches the renderer's documented expectation that
    // plugin SVGs use max-width:100%/height:auto to shrink-to-container.
    // Render FRAME: the layout runs in the DECLARED canvas space (width/height,
    // up to FORCE_MAX_CANVAS_DIM), but the SVG must be DISPLAYED at a size the
    // capture window can actually show. Sizing the SVG to the declared canvas
    // and leaning on `max-width:100%` to shrink-to-container fails two ways in
    // the headless harness: an oversized canvas overflows the viewport and is
    // cropped (D-107/D-108/D-368/D-392), and when CSS DOES downscale it the
    // shrink is invisible to the fit scale `fit.k`, so the on-screen legibility
    // floors (they assume on-screen px == user px * fit.k) are wrong and nodes
    // collapse to sub-pixel dots (D-369). Frame the SVG to fit inside the actual
    // capture viewport (preserving aspect) and fit the graph INTO that frame, so
    // the SVG displays 1:1, `fit.k` is truthful and the counter-scaling floors
    // hold. A canvas already within the viewport is unchanged (frame === canvas).
    const viewport = currentViewport();
    const frame = fitFrameToViewport(width, height, viewport.width, viewport.height);
    const svg = d3.select(container)
      .append('svg')
      .attr('width', frame.width)
      .attr('height', frame.height)
      .attr('viewBox', [0, 0, frame.width, frame.height])
      .attr('preserveAspectRatio', 'xMidYMid meet')
      .style('max-width', '100%')
      .style('height', 'auto')
      .style('border-radius', '6px');
    // Only paint a background when the caller pins one; otherwise inherit the
    // page/theme surface so a dark canvas does not render a two-tone split panel
    // (the old #1a1a2e sat at ~1.06:1 against the ~#212121 page). D-019.
    if (paintBg) svg.style('background', paintBg);

    // Zoom group — all rendered content goes inside
    const g = svg.append('g');

    // Zoom / pan behaviour
    const zoom = d3.zoom()
      // Lower bound = the fit's positivity floor, not the interactive
      // FORCE_MIN_FIT_SCALE: a very large graph fits at k < 0.05, and the
      // programmatic fit transform below must be reachable within the extent
      // (and never clamped up) so the whole graph stays contained (D-110).
      .scaleExtent([FORCE_FIT_MIN_K, 5])
      .on('zoom', (event: any) => g.attr('transform', event.transform));
    svg.call(zoom);

    // Arrow marker for directed edges. markerUnits='userSpaceOnUse' fixes the
    // marker at a constant PIXEL size regardless of the edge's stroke-width — the
    // old default 'strokeWidth' units drew a giant arrowhead over the node centre
    // on heavy edges and a near-invisible one on thin edges (D-022). refX=10
    // places the arrow TIP at the line's end coordinate; the tick handler then
    // shortens each segment to the target node's rim (radius-aware), so the head
    // sits at the node boundary for any node size instead of at a fixed refX=20.
    svg.append('defs').append('marker')
      .attr('id', 'fd-arrow')
      .attr('viewBox', '0 -5 10 10')
      .attr('refX', 10)
      .attr('refY', 0)
      .attr('markerUnits', 'userSpaceOnUse')
      .attr('markerWidth', 10)
      .attr('markerHeight', 10)
      .attr('orient', 'auto')
      .append('path')
      .attr('d', 'M0,-5L10,0L0,5')
      .attr('fill', linkColor);

    // Force-tuning levers. resolveForceDirectedSpec lifts charge / linkDistance /
    // collideRadius off the definition onto the resolved spec, but render()
    // previously hardcoded .distance(80) / .strength(-200) / .radius(size+4) and
    // never read them, so the three knobs a user needs to fit a large graph were
    // silently ignored (D-120). Read them now (coerced to finite; else default).
    const linkDistance = toFiniteOrUndefined(spec.linkDistance) ?? 80;
    const chargeStrength = toFiniteOrUndefined(spec.charge) ?? -200;
    const collideRadius = toFiniteOrUndefined(spec.collideRadius);

    // Force simulation
    const simulation = d3.forceSimulation(nodes)
      .force('link', d3.forceLink(links).id((d: ForceNode) => d.id).distance(linkDistance))
      .force('charge', d3.forceManyBody().strength(chargeStrength))
      .force('center', d3.forceCenter(width / 2, height / 2))
      .force('collision', d3.forceCollide().radius((d: ForceNode) =>
        collideRadius !== undefined ? collideRadius : radiusOf(d) + 4));

    // Split self-loops (source===target) out of the straight-line edges: a
    // self-loop routed through the straight-segment + rim-shorten path collapses
    // to a zero-length degenerate arrowhead stub at the rim, not a visible loop
    // (D-397). Straight edges stay <line>; self-loops render as arc <path>s below.
    const straightLinks = links.filter((d: any) => !isSelfLoopLink(d));
    const selfLinks = links.filter((d: any) => isSelfLoopLink(d));

    // Links (non-self)
    const link = g.append('g')
      .attr('stroke', linkColor)
      .attr('stroke-opacity', linkOpacity)
      .selectAll('line')
      .data(straightLinks)
      .join('line')
      // Per-link stroke: a link's own `color` (a declared ForceLink option) was
      // dropped because stroke was set ONCE on the parent <g> from the global
      // linkColor, so per-edge colours / ok-warn-err semantics were lost (D-121).
      // resolveLinkStroke contrast-reconciles a per-link colour against the
      // effective canvas and falls back to the resolved default when absent.
      .attr('stroke', (d: any) => resolveLinkStroke(d, effectiveBg, linkOpacity, linkColor))
      .attr('stroke-width', (d: any) => Math.sqrt(d.value || 1))
      .attr('marker-end', 'url(#fd-arrow)');

    // Self-loop edges as curved arc paths bulging off the node rim (D-397).
    const selfLoop = g.append('g')
      .attr('fill', 'none')
      .attr('stroke', linkColor)
      .attr('stroke-opacity', linkOpacity)
      .selectAll('path')
      .data(selfLinks)
      .join('path')
      .attr('fill', 'none')
      .attr('stroke', (d: any) => resolveLinkStroke(d, effectiveBg, linkOpacity, linkColor))
      .attr('stroke-width', (d: any) => Math.sqrt(d.value || 1))
      .attr('marker-end', 'url(#fd-arrow)');

    // Node groups (circle + label)
    const node = g.append('g')
      .selectAll('g')
      .data(nodes)
      .join('g')
      .call(drag(simulation, d3));

    // Circles
    node.append('circle')
      .attr('r', (d: ForceNode) => radiusOf(d))
      .attr('fill', getNodeColor)
      .attr('stroke', (d: ForceNode) => {
        // Node outline for definition against the CANVAS. A blind brighter()
        // stroke vanished on a light canvas (light node + brighter stroke);
        // instead push toward the canvas-opposite so the border reads in both
        // themes. D-018.
        const fill = getNodeColor(d);
        const c = d3.color(fill);
        if (!c) return darkCanvas ? '#ffffff88' : '#00000088';
        return (darkCanvas ? c.brighter(0.7) : c.darker(0.7)).toString();
      })
      .attr('stroke-width', 1.5);

    // Labels. Previously a blind fixed offset with the full string, no
    // truncation and no halo, so long labels ran off-screen / clipped mid-string
    // and dense labels overprinted each other, the node circles and the link
    // hairball into an unreadable smear (D-021). Now:
    //   - ellipsis-truncate to FORCE_MAX_LABEL_CHARS (full text kept in <title>),
    //   - paint a halo (stroke = the effective canvas, drawn UNDER the glyph via
    //     paint-order:stroke) so the label reads over whatever it overlaps.
    // Collision-aware re-placement is intentionally NOT attempted here: a
    // second label-layout pass in the headless warm-up is disproportionate and
    // would perturb the settled/fitted geometry; the halo + truncation restore
    // legibility without moving anything.
    const labelText = node.append('text')
      // Middle-truncate (keep head AND tail) so distinct labels that share a long
      // common prefix don't all collapse to the same 'prefix…' string — the
      // discriminating suffix survives on-screen, not only in the hover <title>
      // (D-396). Full text is preserved in the <title> below.
      .text((d: ForceNode) => truncateLabelMiddle(String(d.label || d.id), FORCE_MAX_LABEL_CHARS))
      .attr('x', (d: ForceNode) => radiusOf(d) + 4)
      .attr('y', 3)
      .attr('fill', labelColor)
      .attr('stroke', effectiveBg)
      .attr('stroke-width', 3)
      .attr('stroke-linejoin', 'round')
      .attr('paint-order', 'stroke')
      .attr('font-size', `${fontSize}px`)
      .attr('font-family', 'system-ui, -apple-system, sans-serif')
      .attr('pointer-events', 'none');

    // Tooltip on hover
    node.append('title')
      .text((d: ForceNode) => d.label || d.id);

    // Tick handler — update positions every simulation step
    simulation.on('tick', () => {
      link
        .attr('x1', (d: any) => d.source.x)
        .attr('y1', (d: any) => d.source.y)
        // Shorten each segment to the target node's rim so the fixed-size
        // arrowhead (markerUnits=userSpaceOnUse, tip at the line end) sits at the
        // node boundary for ANY node radius, not over the centre (D-022).
        .attr('x2', (d: any) =>
          shortenToTarget(d.source.x, d.source.y, d.target.x, d.target.y, radiusOf(d.target)).x)
        .attr('y2', (d: any) =>
          shortenToTarget(d.source.x, d.source.y, d.target.x, d.target.y, radiusOf(d.target)).y);

      // Self-loops: draw an arc off the node rim (D-397).
      selfLoop.attr('d', (d: any) =>
        selfLoopPath(d.source.x, d.source.y, radiusOf(d.source)));

      node.attr('transform', (d: any) => `translate(${d.x},${d.y})`);
    });

    // Warm up the simulation so the initial render isn't a messy blob
    // (300 ticks ≈ the default alphaMin threshold)
    simulation.alpha(1).restart();
    for (let i = 0; i < 300; i++) simulation.tick();
    // Trigger a final render with settled positions
    simulation.alpha(0.01).restart();

    // Fit-to-extent: the SVG is a fixed viewBox with overflow:hidden and never
    // fit the settled layout, so any graph larger than the box — plus
    // disconnected components thrown wide by charge repulsion and extreme aspect
    // ratios — was silently clipped or ejected off-canvas (D-016). Zoom-to-bounds
    // the settled extent so the whole graph is visible; applied THROUGH the zoom
    // behaviour so pan/zoom stays consistent from the fitted view.
    // Include each node's LABEL bounding box in the fit extent (D-091). Labels
    // are drawn to the right of the node with no width term, so fitting only the
    // discs clipped labels at the canvas edge for a graph that otherwise fits;
    // forceFitPoints adds the label corners so the fit contains them too.
    // computeCounterScaledFit refines the base fit ONCE using the DRAWN
    // (counter-scaled) radius + applied font, so the enlarged discs/labels the
    // legibility floors produce at small k (D-369/D-393/D-122) stay inside the
    // framed extent instead of clipping at the canvas edge on an extreme-aspect
    // or oversized canvas (D-394 w2-08 nodes-clipped; the label-edge clip of the
    // d3 w2-13 long-label graph). No-op at k≈1, so ordinary graphs are unchanged.
    // Fit the settled graph (laid out in DECLARED canvas coords) INTO the render
    // FRAME (the SVG viewBox), not the declared canvas — so on an oversized
    // canvas fit.k < 1 reflects the real on-screen shrink and the counter-scaling
    // floors below keep discs/labels/links legible instead of sub-pixel
    // (D-369). Frame === canvas for an in-viewport canvas, so ordinary graphs are
    // unchanged.
    const fit = computeCounterScaledFit(nodes, radiusOf, fontSize, frame.width, frame.height);
    svg.call(zoom.transform, d3.zoomIdentity.translate(fit.x, fit.y).scale(fit.k));

    // Labels live inside the zoom group scaled by fit.k, so a label authored at
    // `fontSize` px renders on-screen at `fontSize * fit.k` px — collapsing to a
    // sub-pixel smudge when a large extent is fitted into the frame, and unreadable
    // when the caller sets a tiny style.fontSize. Enlarge the applied size so the
    // on-screen size clears FORCE_MIN_LABEL_ON_SCREEN_PX; never shrink a larger
    // caller choice (D-122).
    const appliedFont = effectiveLabelFontSize(fontSize, fit.k);
    labelText.attr('font-size', `${appliedFont}px`);

    // Discs and link strokes are scaled by the same fit.k as everything in the
    // zoom group, so at a tiny fit scale (large settled extent) nodes collapse to
    // sub-pixel dots and links to hairlines that dissolve — the topology and the
    // group palette become unreadable (D-369/D-393). Counter-scale the DRAWN disc
    // radius and link stroke-width so their on-screen size clears the legibility
    // floors, exactly as appliedFont does for labels. No-op at k≈1, so ordinary
    // (small/medium) graphs are untouched. Re-set here — after the fit is known —
    // rather than at join time, mirroring the label re-size.
    const drawRadius = (d: ForceNode): number => effectiveNodeRadius(radiusOf(d), fit.k);
    node.select('circle').attr('r', (d: any) => drawRadius(d));
    labelText.attr('x', (d: any) => drawRadius(d) + 4);
    link.attr('stroke-width', (d: any) => effectiveLinkStrokeWidth(Math.sqrt(d.value || 1), fit.k));
    selfLoop.attr('stroke-width', (d: any) => effectiveLinkStrokeWidth(Math.sqrt(d.value || 1), fit.k));

    // Label placement (D-093 declutter, D-395 disc avoidance). Each label is
    // tried right of its node, then left, below and above, and drawn on the
    // first side whose box overlaps no kept label and no other node's disc
    // and stays inside the visible frame; only when every side is blocked is
    // it hidden (its hover <title> remains). With the right side as the only
    // candidate, a node just left of a bigger node lost its label although
    // the space beside it was empty. Boxes use the DRAWN radius and applied
    // font in the zoom group's user space; `visible` is the SVG frame mapped
    // back through the fit transform, inset by the label halo.
    const halo = 2 / fit.k;
    const visible = {
      x0: -fit.x / fit.k + halo,
      y0: -fit.y / fit.k + halo,
      x1: (frame.width - fit.x) / fit.k - halo,
      y1: (frame.height - fit.y) / fit.k - halo,
    };
    const labelSides = placeLabels(nodes.map((d) => ({
      cx: d.x as number,
      cy: d.y as number,
      r: drawRadius(d),
      width: Math.min(String(d.label || d.id).length, FORCE_MAX_LABEL_CHARS) * appliedFont * 0.6,
      priority: radiusOf(d),
    })), appliedFont, visible);
    const sideAttrs = (d: any, i: number) =>
      labelAttrsForSide(labelSides[i] || 'right', drawRadius(d), appliedFont);
    labelText
      .attr('display', (_d: any, i: number) => (labelSides[i] ? null : 'none'))
      .attr('x', (d: any, i: number) => sideAttrs(d, i).x)
      .attr('y', (d: any, i: number) => sideAttrs(d, i).y)
      .attr('text-anchor', (d: any, i: number) => sideAttrs(d, i).anchor);

    // Open / Source / Save, as on the other SVG plugins.  Guarded for the
    // unit tests that drive this render with a mock d3 and a bare {} container.
    const svgNode = typeof svg.node === 'function' ? svg.node() : null;
    if (container instanceof HTMLElement && svgNode instanceof SVGElement) {
      addDiagramActions(container, {
        view: svgNode, source: diagramSourceText(rawSpec),
        title: 'Force-Directed Graph', filenameBase: 'force-directed-graph', isDarkMode,
      });
    }
    // Cleanup function — stop simulation when component unmounts
    return () => {
      simulation.stop();
    };
  },
};

/**
 * D3 drag behaviour for force-directed nodes.
 *
 * On drag start the node is pinned (fx/fy set) so it doesn't float
 * away.  On drag end it's un-pinned so the simulation can settle.
 */
function drag(simulation: any, d3: any) {
  function dragstarted(event: any) {
    if (!event.active) simulation.alphaTarget(0.3).restart();
    event.subject.fx = event.subject.x;
    event.subject.fy = event.subject.y;
  }

  function dragged(event: any) {
    event.subject.fx = event.x;
    event.subject.fy = event.y;
  }

  function dragended(event: any) {
    if (!event.active) simulation.alphaTarget(0);
    event.subject.fx = null;
    event.subject.fy = null;
  }

  return d3.drag()
    .on('start', dragstarted)
    .on('drag', dragged)
    .on('end', dragended);
}
