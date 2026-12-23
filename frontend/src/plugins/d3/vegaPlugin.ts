import { type EmbedOptions } from 'vega-embed';
import { D3RenderPlugin } from '../../types/d3';
import { getZoomScript } from '../../utils/popupScriptUtils';
import { sanitizeVegaSpec } from './vegaGraphSanitizer';
import { tolerantParseVegaSpec, KNOWN_VEGA_SCHEMES, reconcileThemeColors, reconcileNativeVegaTextInk, restrictEmbedUsermeta } from './vegaRecovery';
import { classifyColor, isDarkBackground } from './chartTheme';

/**
 * Full Vega renderer plugin.
 *
 * vega-embed already ships in the bundle (used by the Vega-Lite plugin) and
 * accepts both Vega and Vega-Lite specs via its `mode` option.  This thin
 * plugin gives the D3Renderer a path to render full Vega specs — unlocking
 * hierarchical layouts (sunburst, treemap, tree, circle-pack), force graphs,
 * geographic projections, word clouds, contour plots, and everything else in
 * the Vega transform/mark catalogue — without touching vegaLitePlugin.ts.
 */

/**
 * (D-277 / D-273 / D-229) Single source of truth for the "Vega-LITE body wearing
 * a Vega envelope" discriminator.
 *
 * A full Vega spec drives its scenegraph from a `marks` ARRAY; a Vega-Lite spec
 * uses a SINGULAR `mark` together with `encoding` and NO `marks` array. Models
 * routinely emit the latter under a Vega `$schema`/`type:'vega'` (vega-w4-07:
 * `$schema .../vega/v5.json`, singular `mark:'bar'`, object-form `data.values`,
 * `encoding`). If the Vega runtime is handed such a body it finds no
 * marks[]/scales and paints a SILENT BLANK canvas (no error), which the harness
 * reports as a successful render.
 *
 * This predicate lets BOTH decision sites agree without drifting:
 *   - isVegaSpec() returns false for an UNWRAPPED body so vega-lite-renderer
 *     (priority 8) claims and renders it;
 *   - render() detects the WRAPPED body ({type:'vega', definition:{…}}), which
 *     canHandle claims here, and compiles it with vega-embed's 'vega-lite' mode.
 * Structural + theme-independent. PURE + exported for unit testing.
 */
export function isVegaLiteBody(spec: any): boolean {
  return !!(
    spec && typeof spec === 'object' &&
    spec.mark && !Array.isArray(spec.mark) &&
    spec.encoding && typeof spec.encoding === 'object' &&
    !Array.isArray(spec.marks)
  );
}

/**
 * (D-514) Strip a misleading Vega `$schema` from a spec already identified as a
 * Vega-Lite BODY so it compiles in Vega-Lite mode. We pass mode:'vega-lite' to
 * vega-embed, but vega-embed's internal guessMode reads the `$schema`, sees
 * "/vega/", warns ("written in Vega, but mode argument sets Vega-Lite") and
 * compiles the VL body with the VEGA parser anyway — an empty scenegraph / blank
 * canvas (vega-w4-07). The `$schema` is NOT inert; it OVERRIDES the mode.
 * Deleting it (rather than rewriting to a VL URL) lets guessMode fall back to
 * the requested Vega-Lite mode with no version-mismatch warning. Returns true
 * iff a schema was stripped. PURE (mutates spec) + exported for unit testing.
 */
export function reconcileVlBodySchema(spec: any): boolean {
  if (!spec || typeof spec !== 'object') return false;
  if (typeof spec.$schema === 'string' &&
      spec.$schema.includes('/vega/') &&
      !spec.$schema.includes('vega-lite')) {
    delete spec.$schema;
    return true;
  }
  return false;
}

// Detect a full-Vega spec (as opposed to Vega-Lite or other diagram types).
const isVegaSpec = (spec: any): boolean => {
  if (!spec || typeof spec !== 'object') return false;

  // (D-273/D-277) A Vega-Lite BODY defers to the Vega-Lite plugin even when a
  // `$schema` substring or explicit marker says "vega": if this plugin claimed
  // it, the Vega runtime would paint a SILENT BLANK CANVAS (vega-w4-07).
  // Returning false lets vega-lite-renderer (priority 8) claim and render it.
  if (isVegaLiteBody(spec)) {
    return false;
  }

  // Explicit type marker (simplest path for LLM-generated specs)
  if (spec.type === 'vega') return true;

  // $schema that says "vega" but NOT "vega-lite"
  if (
    spec.$schema &&
    typeof spec.$schema === 'string' &&
    spec.$schema.includes('/vega/') &&
    !spec.$schema.includes('vega-lite')
  ) {
    return true;
  }

  // Structural detection: Vega uses `marks` (array), VL uses `mark` (singular)
  if (Array.isArray(spec.marks) && Array.isArray(spec.data)) return true;

  // Vega specs with `signals` + `scales` + `marks` are unambiguously Vega
  if (spec.signals && spec.scales && spec.marks) return true;

  return false;
};

/**
 * Rewrite Vega v5 JS-style method calls to Vega v6 function-call equivalents.
 * Vega v6 dropped MemberExpression callees in its expression evaluator.
 *   arr.join(sep)       → join(arr, sep)
 *   str.slice(a,b)      → slice(str, a, b)
 *   str.split(sep)      → split(str, sep)
 *   str.replace(a,b)    → replace(str, a, b)
 *   str.indexOf(v)      → indexof(str, v)
 *   str.includes(v)     → indexof(str, v) >= 0
 *   str.toLowerCase()   → lower(str)
 *   str.toUpperCase()   → upper(str)
 *   str.trim()          → trim(str)
 *   arr.reverse()       → reverse(arr)
 */
export function rewriteMethodCallsInExpr(expr: string): string {
  const METHOD_MAP: Array<[string, (lhs: string, args: string) => string]> = [
    ['join',        (e, a) => a ? `join(${e}, ${a})` : `join(${e})`],
    ['slice',       (e, a) => a ? `slice(${e}, ${a})` : `slice(${e})`],
    ['split',       (e, a) => a ? `split(${e}, ${a})` : `split(${e})`],
    ['replace',     (e, a) => `replace(${e}, ${a})`],
    ['indexOf',     (e, a) => `indexof(${e}, ${a})`],
    ['includes',    (e, a) => `indexof(${e}, ${a}) >= 0`],
    ['toLowerCase', (e, _) => `lower(${e})`],
    ['toUpperCase', (e, _) => `upper(${e})`],
    ['trim',        (e, _) => `trim(${e})`],
    ['reverse',     (e, _) => `reverse(${e})`],
  ];
  let result = expr;
  let changed = true;
  while (changed) {
    changed = false;
    for (const [method, rewriter] of METHOD_MAP) {
      const searchStr = `.${method}(`;
      const dotIdx = result.indexOf(searchStr);
      if (dotIdx === -1) continue;
      const prevChar = result[dotIdx - 1];
      let lhsStart = -1;
      if (prevChar === ')') {
        let depth = 1, i = dotIdx - 2;
        while (i >= 0 && depth > 0) {
          if (result[i] === ')') depth++;
          else if (result[i] === '(') depth--;
          i--;
        }
        i++;
        while (i > 0 && /[\w$.]/.test(result[i - 1])) i--; // (D-279) cross '.' so a dotted member path (datum.name) is kept whole
        lhsStart = i;
      } else if (/[\w$'"]/.test(prevChar)) {
        let i = dotIdx - 1;
        if (result[i] === "'" || result[i] === '"') {
          const q = result[i]; i--;
          while (i >= 0 && result[i] !== q) i--;
          lhsStart = i;
        } else {
          while (i > 0 && /[\w$.]/.test(result[i - 1])) i--; // (D-279) cross '.' so a dotted member path (datum.name) is kept whole
          lhsStart = i;
        }
      }
      if (lhsStart === -1) continue;
      const lhs = result.slice(lhsStart, dotIdx);
      let depth = 1, j = dotIdx + searchStr.length;
      while (j < result.length && depth > 0) {
        if (result[j] === '(') depth++;
        else if (result[j] === ')') depth--;
        j++;
      }
      const args = result.slice(dotIdx + searchStr.length, j - 1);
      result = result.slice(0, lhsStart) + rewriter(lhs, args) + result.slice(j);
      changed = true; break;
    }
  }
  return result;
}

/**
 * Rewrite Vega v5 let() bindings to inline expressions for v6 compatibility.
 * let(x = defExpr, bodyExpr)  →  bodyExpr with every \bx\b replaced by (defExpr)
 * Handles arbitrarily nested parens in both the definition and body.
 */
function rewriteLetExpressions(expr: string): string {
  let result = expr;
  let changed = true;
  while (changed) {
    changed = false;
    const letIdx = result.indexOf('let(');
    if (letIdx === -1) break;
    let i = letIdx + 4;
    while (i < result.length && result[i] === ' ') i++;
    const varStart = i;
    while (i < result.length && /[\w$]/.test(result[i])) i++;
    const varName = result.slice(varStart, i);
    if (!varName) break;
    while (i < result.length && result[i] === ' ') i++;
    if (result[i] !== '=') break;
    i++;
    while (i < result.length && result[i] === ' ') i++;
    let depth = 0;
    const defStart = i;
    while (i < result.length) {
      if (result[i] === '(' || result[i] === '[') depth++;
      else if ((result[i] === ')' || result[i] === ']') && depth > 0) depth--;
      else if (result[i] === ',' && depth === 0) break;
      else if ((result[i] === ')' || result[i] === ']') && depth === 0) break;
      i++;
    }
    if (result[i] !== ',') break;
    const definition = result.slice(defStart, i).trim();
    i++;
    while (i < result.length && result[i] === ' ') i++;
    const bodyStart = i;
    depth = 0;
    while (i < result.length) {
      if (result[i] === '(' || result[i] === '[') depth++;
      else if (result[i] === ')' || result[i] === ']') {
        if (depth === 0) break;
        depth--;
      }
      i++;
    }
    const body = result.slice(bodyStart, i);
    const expanded = body.replace(new RegExp(`\\b${varName}\\b`, 'g'), `(${definition})`);
    result = result.slice(0, letIdx) + expanded + result.slice(i + 1);
    changed = true;
  }
  return result;
}

const VEGA_EXPR_KEYS = new Set([
  'update', 'calculate', 'test', 'expr', 'signal', 'filter', 'where',
]);
function rewriteV5Expressions(obj: any): any {
  if (!obj || typeof obj !== 'object') return obj;
  if (Array.isArray(obj)) return obj.map(rewriteV5Expressions);
  const out: any = {};
  for (const [k, v] of Object.entries(obj)) {
    out[k] = (VEGA_EXPR_KEYS.has(k) && typeof v === 'string')
      ? rewriteLetExpressions(rewriteMethodCallsInExpr(v))
      : rewriteV5Expressions(v);
  }
  return out;
}

/**
 * (D-274) Drop any unrecognised named colour scheme from a FULL-VEGA spec.
 *
 * An unknown scheme name (e.g. a bespoke `{scheme:'ziyaDark'}`) is a FATAL Vega
 * dataflow error ("Unrecognized scheme name") thrown INSIDE the running view —
 * after vegaEmbed() has already resolved — so it escapes render()'s try/catch
 * and leaves a blank canvas the harness reports as a successful render. Dropping
 * the token lets Vega fall back to its default scheme (a visible chart).
 *
 * NOTE: the sibling `validateColorSchemes` in vegaRecovery.ts only inspects the
 * Vega-LITE `scale.scheme` shape; a full-Vega spec carries the scheme at
 * `scales[].range.scheme`, so this walker covers BOTH forms. A `#hex` value or
 * a recognised scheme name is left untouched (no-op for a correct spec). PURE +
 * exported for unit testing. Returns the number of schemes dropped.
 */
export function sanitizeVegaSchemes(spec: any): number {
  let dropped = 0;
  const dropIfUnknown = (holder: any): void => {
    if (holder && typeof holder === 'object' && typeof holder.scheme === 'string') {
      const raw = holder.scheme.trim();
      if (raw && !raw.startsWith('#') && !KNOWN_VEGA_SCHEMES.has(raw.toLowerCase())) {
        delete holder.scheme;
        dropped += 1;
      }
    }
  };
  const walk = (node: any): void => {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) { node.forEach(walk); return; }
    // Full-Vega form: scales[].range.scheme. Vega-Lite form: <channel>.scale.scheme.
    if (node.range && typeof node.range === 'object' && !Array.isArray(node.range)) {
      dropIfUnknown(node.range);
      // Dropping the scheme can leave `range:{}` — an EMPTY range object, which
      // is ITSELF a fatal Vega error ("Undefined data set name: undefined")
      // that merely swaps one blank canvas for another. Remove the emptied
      // container so the scale falls back to Vega's DEFAULT categorical scheme
      // (a visible, coloured chart) — the intended recovery for vega-w4-14's
      // bespoke `{scheme:'ziyaDark'}`.
      if (Object.keys(node.range).length === 0) delete node.range;
    }
    if (node.scale && typeof node.scale === 'object' && !Array.isArray(node.scale)) {
      dropIfUnknown(node.scale);
      if (Object.keys(node.scale).length === 0) delete node.scale;
    }
    for (const k in node) {
      if (Object.prototype.hasOwnProperty.call(node, k)) walk(node[k]);
    }
  };
  walk(spec);
  return dropped;
}

/**
 * (D-282) Canonical d3-scale-chromatic colour arrays for the small categorical
 * schemes, IN VEGA'S OWN ORDER, so that replacing `{scheme:name}` with this
 * explicit array is byte-for-byte identical for any ordinal domain that fits
 * inside the scheme (domain[i] -> array[i] is exactly what `{scheme}` produces).
 * Only schemes whose exact ordering is known are listed; an unknown scheme is
 * left as `{scheme}` (no-op) so we can never silently recolour a spec.
 */
const CATEGORICAL_SCHEME_COLORS: Record<string, string[]> = {
  category10: ['#1f77b4', '#ff7f0e', '#2ca02c', '#d62728', '#9467bd', '#8c564b', '#e377c2', '#7f7f7f', '#bcbd22', '#17becf'],
  tableau10: ['#4e79a7', '#f28e2c', '#e15759', '#76b7b2', '#59a14f', '#edc949', '#af7aa1', '#ff9da7', '#9c755f', '#bab0ab'],
  category20: ['#1f77b4', '#aec7e8', '#ff7f0e', '#ffbb78', '#2ca02c', '#98df8a', '#d62728', '#ff9896', '#9467bd', '#c5b0d5', '#8c564b', '#c49c94', '#e377c2', '#f7b6d2', '#7f7f7f', '#c7c7c7', '#bcbd22', '#dbdb8d', '#17becf', '#9edae5'],
};

/** HSL -> #rrggbb (deterministic, for generating extra distinct hues). */
function hslToHex(h: number, s: number, l: number): string {
  h = ((h % 360) + 360) % 360;
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((h / 60) % 2) - 1));
  const m = l - c / 2;
  let r = 0, g = 0, b = 0;
  if (h < 60) { r = c; g = x; } else if (h < 120) { r = x; g = c; }
  else if (h < 180) { g = c; b = x; } else if (h < 240) { g = x; b = c; }
  else if (h < 300) { r = x; b = c; } else { r = c; b = x; }
  const to = (v: number) => Math.round((v + m) * 255).toString(16).padStart(2, '0');
  return `#${to(r)}${to(g)}${to(b)}`;
}

/**
 * Extend a base categorical palette to `target` entries by appending
 * golden-angle-rotated hues after the base colours. The base prefix is
 * untouched, so output is identical for domains that fit the base.
 */
export function buildExtendedCategoricalPalette(base: string[], target = 40): string[] {
  const out = base.slice();
  let hue = 20;
  let i = 0;
  while (out.length < target) {
    hue = (hue + 137.508) % 360;
    // alternate lightness so adjacent generated hues stay distinguishable
    out.push(hslToHex(hue, 0.62, i % 2 === 0 ? 0.58 : 0.40));
    i += 1;
  }
  return out;
}

/**
 * (D-282) Stop an ordinal colour scale from RECYCLING its scheme when the
 * (data-driven) domain exceeds the scheme length. Vega maps domain[i] ->
 * scheme[i % len], so a 40-series chart on category10 gives series 0/10/20/30
 * the IDENTICAL colour — hue stops being an identifier and the legend becomes
 * misleading. Because the domain here is produced by transforms (sequence/
 * formula) it is unknowable before the view runs, so we cannot "detect" the
 * overflow statically. Instead we replace `{scheme:name}` with an explicit,
 * longer range that BEGINS with the scheme's own colours in order: identical
 * output for any domain that fit the scheme (<= base length), and distinct
 * colours instead of a silent recycle for larger domains (up to 40).
 *
 * Guarded so it can only ever be a no-op or an output-preserving extension:
 *  - only ORDINAL scales,
 *  - only a range that is EXACTLY `{scheme:<known small categorical>}` (no
 *    `count`/`extent`/other keys — those signal author intent we must respect),
 *  - only schemes whose canonical colour ordering is known.
 * PURE + exported for unit testing. Returns the number of scales extended.
 */
export function extendRecycledOrdinalSchemes(spec: any): number {
  if (!spec || typeof spec !== 'object' || !Array.isArray(spec.scales)) return 0;
  let extended = 0;
  for (const sc of spec.scales) {
    if (!sc || typeof sc !== 'object' || sc.type !== 'ordinal') continue;
    const range = sc.range;
    if (!range || typeof range !== 'object' || Array.isArray(range)) continue;
    const keys = Object.keys(range);
    if (keys.length !== 1 || keys[0] !== 'scheme' || typeof range.scheme !== 'string') continue;
    const base = CATEGORICAL_SCHEME_COLORS[range.scheme.trim().toLowerCase()];
    if (!base) continue;
    sc.range = buildExtendedCategoricalPalette(base, 40);
    extended += 1;
  }
  return extended;
}

/**
 * (D-513) Give a native-Vega ordinal COLOUR scale a default categorical range
 * when it has none.
 *
 * A `scales[]` entry of type 'ordinal' that a legend references for a colour
 * role (`fill` / `stroke` / `color`) but that carries NO `range` — and no
 * `scheme` — resolves every domain entry to `undefined`: the legend renders its
 * labels with an EMPTY swatch column and any mark filled through the scale
 * falls back to Vega's single default hue. This is exactly vega-w3-14, a chart
 * that authored no colour anywhere: its `col` ordinal scale drives a `series`
 * legend but has no range. Vega-Lite auto-assigns a categorical scheme to such
 * a scale; native Vega does not, so we inject Vega's default categorical scheme
 * here — the legend gets swatches and the scale becomes injective.
 *
 * Strictly scoped so a correct spec is a no-op:
 *  - only scales a legend uses as a colour role,
 *  - only type 'ordinal',
 *  - only when neither an array/string `range` nor a `range.scheme` is present
 *    (a scale that already has colours, including via sanitizeVegaSchemes'
 *    default-scheme fallback, is left alone).
 * PURE + exported for unit testing. Returns the number of scales given a range.
 */
export function injectRangelessOrdinalColorScaleRange(spec: any): number {
  if (!spec || typeof spec !== 'object' || !Array.isArray(spec.scales)) return 0;
  const legends = Array.isArray(spec.legends) ? spec.legends : [];
  const colourScaleNames = new Set<string>();
  for (const lg of legends) {
    if (!lg || typeof lg !== 'object') continue;
    for (const role of ['fill', 'stroke', 'color']) {
      if (typeof lg[role] === 'string') colourScaleNames.add(lg[role]);
    }
  }
  // (D-515) A colour scale also becomes rangeless-and-fatal when it drives MARK
  // fills/strokes with NO legend at all: vega-w4-14's `col` ordinal scale is
  // referenced only by `rect.encode.update.fill = {scale:'col', field:'c'}`, so
  // after sanitizeVegaSchemes drops its bespoke `{scheme:'ziyaDark'}` the scale
  // is left with no range and every bar fill resolves to undefined — no bars.
  // Collect the colour scales referenced by mark fill/stroke encoders too, so
  // such a scale gets the same default categorical range the legend path grants.
  const collectFromMarks = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    for (const m of marks) {
      if (!m || typeof m !== 'object') continue;
      const enc = m.encode && typeof m.encode === 'object' ? m.encode : null;
      if (enc) {
        for (const phase of Object.values(enc)) {
          if (!phase || typeof phase !== 'object') continue;
          for (const role of ['fill', 'stroke']) {
            const d = (phase as any)[role];
            if (d && typeof d === 'object' && typeof d.scale === 'string') colourScaleNames.add(d.scale);
          }
        }
      }
      if (Array.isArray(m.marks)) collectFromMarks(m.marks);
    }
  };
  collectFromMarks(spec.marks);
  if (colourScaleNames.size === 0) return 0;

  let injected = 0;
  for (const sc of spec.scales) {
    if (!sc || typeof sc !== 'object' || sc.type !== 'ordinal') continue;
    if (typeof sc.name !== 'string' || !colourScaleNames.has(sc.name)) continue;
    const r = sc.range;
    const hasScheme = r && typeof r === 'object' && !Array.isArray(r) && typeof r.scheme === 'string';
    const hasRange = Array.isArray(r) || typeof r === 'string' || hasScheme;
    if (hasRange) continue;
    sc.range = { scheme: 'category10' };
    injected += 1;
  }
  return injected;
}

/**
 * (D-248) Reconcile a HARDCODED monochrome text-label fill against the
 * categorical fill it actually sits on.
 *
 * A `text` mark whose fill is a constant near-white or near-black `value`, drawn
 * on top of a sibling mark that fills from a categorical colour SCALE, is
 * illegible over the fills that clash with the label: white labels vanish on the
 * light cells of tableau10/category10 (white on #edc949 = 1.16:1, on #ff9da7 =
 * 1.42:1), black labels vanish on the dark ones. The native-Vega path never
 * reconciled a label colour against the per-datum fill beneath it (the sibling
 * of the chartTheme.ts contrast guard the d3 chart engines already use).
 *
 * Rewrite that constant fill to a per-datum Vega expression that picks black or
 * white by WCAG `contrast()` against the ACTUAL scale colour under each label
 * (`contrast` and `scale` are Vega expression built-ins). Because it takes the
 * higher-contrast of black/white, the chosen label clears >= 4.58:1 against ANY
 * fill (the black/white crossover minimum) - readable on every cell in BOTH
 * themes, since the categorical fills are theme-independent.
 *
 * Gated hard so it can only ever help:
 *   - the text mark's fill is a constant near-white/near-black hex/keyword,
 *   - a SIBLING mark in the same marks[] scope shares the text mark's
 *     `from.data` and fills from `{scale:<s>, field:<f>}` (a real categorical
 *     backdrop), with `<f>` a plain field string.
 * Standalone text (titles, totals, un-backed annotations) is never touched.
 * PURE + exported for unit testing. Returns the number of labels rewritten.
 */
export function isMonochromeLabelValue(v: any): boolean {
  if (typeof v !== 'string') return false;
  const s = v.trim().toLowerCase();
  return s === '#fff' || s === '#ffffff' || s === 'white'
    || s === '#000' || s === '#000000' || s === 'black';
}

export function reconcileVegaTextLabelContrast(spec: any): number {
  let rewritten = 0;
  const ENC_PHASES = ['enter', 'update'];
  const walk = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    // Map from.data name -> {scale, field} of a categorical-scale-filled mark.
    const backdrop: Record<string, { scale: string; field: string }> = {};
    for (const m of marks) {
      if (!m || typeof m !== 'object' || m.type === 'text' || !m.encode) continue;
      const dataName = m.from && typeof m.from === 'object' ? m.from.data : undefined;
      if (typeof dataName !== 'string') continue;
      for (const phase of ENC_PHASES) {
        const f = m.encode[phase] && m.encode[phase].fill;
        if (f && typeof f === 'object' && typeof f.scale === 'string' && typeof f.field === 'string') {
          backdrop[dataName] = { scale: f.scale, field: f.field };
          break;
        }
      }
    }
    for (const m of marks) {
      if (!m || typeof m !== 'object') continue;
      if (m.type === 'text' && m.encode && typeof m.encode === 'object') {
        const dataName = m.from && typeof m.from === 'object' ? m.from.data : undefined;
        const bd = typeof dataName === 'string' ? backdrop[dataName] : undefined;
        if (bd) {
          for (const phase of ENC_PHASES) {
            const holder = m.encode[phase];
            const f = holder && holder.fill;
            if (f && typeof f === 'object' && !Array.isArray(f) && isMonochromeLabelValue(f.value)) {
              const cell = `scale('${bd.scale}', datum['${bd.field}'])`;
              holder.fill = {
                signal: `contrast('#ffffff', ${cell}) >= contrast('#000000', ${cell}) ? '#ffffff' : '#000000'`,
              };
              rewritten += 1;
            }
          }
        }
      }
      if (Array.isArray(m.marks)) walk(m.marks);
    }
  };
  if (spec && typeof spec === 'object') walk(spec.marks);
  return rewritten;
}

/**
 * (D-268) Suppress an ILLEGIBLE data-bound text-label layer.
 *
 * Band/heatmap specs frequently pair a data mark (rect/symbol) with a
 * co-indexed `{type:'text', from.data}` label mark. Axis ticks are auto-thinned
 * by the `config.axis.labelOverlap` default (D-280/D-281), but DATA-BOUND text
 * marks receive NO decimation, NO labelOverlap and no warning — so 400 value
 * labels at ~2.25px pitch (vega-w2-01) or 6000 in-cell labels at ~3px
 * (vega-w2-11) pile into an unreadable texture that also obscures the marks
 * beneath. At these densities no per-label thinning survives (even keeping every
 * Nth leaves sub-pixel type), so the correct decluttering is to HIDE the whole
 * label layer — the bars/cells, axes and legend still render as a real chart.
 *
 * The bound row count is knowable statically for the two shapes that produce it:
 * an inline `values` array (its length) and a `sequence` transform (its
 * derivable count). When that count exceeds `maxLegibleLabels` — a hard ceiling
 * on how many text labels can EVER be individually legible in a normal content
 * column, regardless of layout — the text mark's `opacity` is set to 0. Every
 * other spec (a text mark with no resolvable count, or a modest labelled bar
 * chart) is left byte-for-byte unchanged, so this can only ever declutter an
 * already-illegible layer. Theme-independent (opacity, not colour). PURE +
 * exported for unit testing. Returns the number of label layers suppressed.
 */
export function estimateVegaDataRowCount(dataDef: any): number | null {
  if (!dataDef || typeof dataDef !== 'object') return null;
  if (Array.isArray(dataDef.values)) return dataDef.values.length;
  if (Array.isArray(dataDef.transform)) {
    for (const t of dataDef.transform) {
      if (
        t && typeof t === 'object' && t.type === 'sequence' &&
        typeof t.start === 'number' && typeof t.stop === 'number'
      ) {
        const step = typeof t.step === 'number' && t.step !== 0 ? t.step : 1;
        const n = Math.ceil((t.stop - t.start) / step);
        if (n > 0) return n;
      }
    }
  }
  return null;
}

export function thinDenseDataBoundTextMarks(spec: any, maxLegibleLabels = 150): number {
  if (!spec || typeof spec !== 'object' || !Array.isArray(spec.marks)) return 0;
  const counts: Record<string, number> = {};
  if (Array.isArray(spec.data)) {
    for (const d of spec.data) {
      if (d && typeof d.name === 'string' && d.name) {
        const n = estimateVegaDataRowCount(d);
        if (n != null) counts[d.name] = n;
      }
    }
  }
  let suppressed = 0;
  const walk = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    for (const m of marks) {
      if (!m || typeof m !== 'object') continue;
      if (
        m.type === 'text' &&
        m.from && typeof m.from === 'object' && typeof m.from.data === 'string'
      ) {
        const n = counts[m.from.data];
        if (typeof n === 'number' && n > maxLegibleLabels) {
          if (!m.encode || typeof m.encode !== 'object' || Array.isArray(m.encode)) m.encode = {};
          // Target the phase that actually paints (`update`, else `enter`),
          // creating `update` when neither is present. normalizeVegaEncodeLifecycle
          // runs first, so a bare-channel encode is already wrapped by now.
          let phase: any;
          if (m.encode.update && typeof m.encode.update === 'object') phase = m.encode.update;
          else if (m.encode.enter && typeof m.encode.enter === 'object') phase = m.encode.enter;
          else { m.encode.update = {}; phase = m.encode.update; }
          phase.opacity = { value: 0 };
          suppressed += 1;
        }
      }
      if (Array.isArray(m.marks)) walk(m.marks);
    }
  };
  walk(spec.marks);
  return suppressed;
}

/**
 * (D-509) Count the DISTINCT band categories a native-Vega axis will draw:
 * resolve the axis' scale, then its `domain` — an explicit array's length, or
 * the distinct values of `{data, field}` over an inline `data[].values` array.
 * Returns null when the count is not statically knowable (a transform-generated
 * or external domain). PURE + exported for unit testing.
 */
export function estimateVegaAxisBandCount(spec: any, axis: any): number | null {
  if (!spec || typeof spec !== 'object' || !axis || typeof axis !== 'object') return null;
  if (!Array.isArray(spec.scales)) return null;
  const scale = spec.scales.find((s: any) => s && typeof s === 'object' && s.name === axis.scale);
  if (!scale || typeof scale !== 'object') return null;
  const dom = scale.domain;
  if (Array.isArray(dom)) return dom.length || null;
  if (!dom || typeof dom !== 'object' || typeof dom.data !== 'string' || typeof dom.field !== 'string') return null;
  if (!Array.isArray(spec.data)) return null;
  const dataDef = spec.data.find((d: any) => d && typeof d === 'object' && d.name === dom.data);
  if (!dataDef || !Array.isArray(dataDef.values)) return null; // transform/external: unknowable
  const seen = new Set<any>();
  for (const row of dataDef.values) {
    if (row && typeof row === 'object' && dom.field in row) seen.add(row[dom.field]);
  }
  return seen.size || null;
}

/**
 * (D-509) Restore Vega's NATIVE `labelOverlap:false` on a band axis whose
 * labels the author explicitly rotated on a DIAGONAL (a labelAngle that is not
 * 0 / ±90 / 180) to fit them, when the band count is modest.
 *
 * buildVegaEmbedOptions injects a `config.axis.labelOverlap:true` DEFAULT so a
 * high-cardinality horizontal band axis thins instead of smearing (D-280/D-281).
 * But for a diagonally-rotated axis Vega measures each label's ROTATED bounding
 * box, and wide CJK/emoji/RTL glyphs (vega-w3-01: 日本語テスト, 한국어, עברית,
 * 🚀🔥💧🌍, Ω±≈∞≠√ …) over-report their extent, so the greedy overlap filter drops
 * 5 of 10 labels even though the rotation already fanned them apart — the exact
 * case rotation exists to solve. Setting `labelOverlap:false` on that specific
 * axis (a per-axis prop that overrides the config default) shows every label
 * again; a modest-count cap keeps a genuinely dense rotated axis on the thinning
 * default. Vega's OWN default for a band/point scale is `labelOverlap:false`, so
 * this only reverses our own over-eager global default for the rotated case.
 *
 * Only fires when (a) axes[] is present, (b) the axis has a numeric diagonal
 * labelAngle, (c) it does not already set labelOverlap (author intent wins),
 * and (d) its band count resolves to <= `maxBands`. Every other axis — a
 * horizontal band axis, a 90° vertical-label axis, a dense rotated axis, an
 * axis with an author labelOverlap — is left byte-for-byte unchanged. PURE +
 * exported for unit testing. Returns the number of axes relaxed.
 */
export function relaxRotatedAxisLabelOverlap(spec: any, maxBands = 80): number {
  if (!spec || typeof spec !== 'object' || !Array.isArray(spec.axes)) return 0;
  let relaxed = 0;
  for (const axis of spec.axes) {
    if (!axis || typeof axis !== 'object') continue;
    if (typeof axis.labelAngle !== 'number') continue;
    if (Object.prototype.hasOwnProperty.call(axis, 'labelOverlap')) continue; // author intent
    // Diagonal rotation only: 0 / ±90 / 180 are the axis-aligned cases the
    // overlap default handles correctly; a diagonal angle is the author's own
    // anti-collision measure that the rotated-bbox filter then over-thins.
    const a = ((axis.labelAngle % 180) + 180) % 180; // → [0,180)
    const isDiagonal = a > 1 && Math.abs(a - 90) > 1 && a < 179;
    if (!isDiagonal) continue;
    const count = estimateVegaAxisBandCount(spec, axis);
    if (count == null || count > maxBands) continue; // unknowable / genuinely dense → keep thinning
    axis.labelOverlap = false;
    relaxed += 1;
  }
  return relaxed;
}

/**
 * (D-508) Largest category-label length (in characters) a native-Vega axis will
 * draw: resolve the axis' scale, then its `domain` — an explicit array's widest
 * `String(value)`, or the widest distinct value of `{data, field}` over an
 * inline `data[].values` array. Returns null when the domain is not statically
 * knowable (transform-generated / external). Sibling of
 * estimateVegaAxisBandCount. PURE + exported for unit testing.
 */
export function estimateVegaAxisMaxLabelChars(spec: any, axis: any): number | null {
  if (!spec || typeof spec !== 'object' || !axis || typeof axis !== 'object') return null;
  if (!Array.isArray(spec.scales)) return null;
  const scale = spec.scales.find((s: any) => s && typeof s === 'object' && s.name === axis.scale);
  if (!scale || typeof scale !== 'object') return null;
  const measure = (v: any): number => String(v ?? '').length;
  const dom = scale.domain;
  if (Array.isArray(dom)) {
    let max = 0;
    for (const v of dom) max = Math.max(max, measure(v));
    return max || null;
  }
  if (!dom || typeof dom !== 'object' || typeof dom.data !== 'string' || typeof dom.field !== 'string') return null;
  if (!Array.isArray(spec.data)) return null;
  const dataDef = spec.data.find((d: any) => d && typeof d === 'object' && d.name === dom.data);
  if (!dataDef || !Array.isArray(dataDef.values)) return null; // transform/external: unknowable
  let max = 0;
  for (const row of dataDef.values) {
    if (row && typeof row === 'object' && dom.field in row) max = Math.max(max, measure(row[dom.field]));
  }
  return max || null;
}

/** True when a Vega axis `title` prop carries visible text. */
export function hasVegaAxisTitle(title: any): boolean {
  if (typeof title === 'string') return title.trim().length > 0;
  if (Array.isArray(title)) return title.some((t) => typeof t === 'string' && t.trim().length > 0);
  if (title && typeof title === 'object' && typeof title.text === 'string') return title.text.trim().length > 0;
  return false;
}

/**
 * (D-508) Push a native-Vega LEFT/RIGHT band-axis TITLE clear of a wide label
 * band.
 *
 * A band/point axis on the LEFT with long category labels (vega-w2-04: eight
 * 120-190 char names) reserves a wide label column, capped at the effective
 * `labelLimit` (the config default is 320px — see buildVegaEmbedOptions). Vega's
 * automatic axis-title placement UNDER-measures that reserved band on the
 * headless path: the rotated title lands only ~its own default offset from the
 * axis line — i.e. THROUGH the middle of the truncated labels, overprinting
 * every one (in dark, white title over white label text, illegible where they
 * cross; the plot is also letterboxed). Vega exposes no "beyond the labels,
 * whatever they take" title anchor, so we set an explicit `titleX` (LEFT →
 * negative, RIGHT → positive) placing the title beyond the label band's
 * guaranteed-maximum rendered width.
 *
 * The offset is sized from the labels themselves: the widest category string
 * (bounded by the axis' effective labelLimit, since Vega truncates past it) at a
 * conservative per-char width, plus the tick + label-padding + a gap. A
 * SHORT-label band axis therefore stays below the `longBandLabelPx` threshold
 * and is left byte-for-byte unchanged (no regression — Vega's own default title
 * placement already clears short labels); only a genuinely long-label axis is
 * repositioned.
 *
 * Strictly scoped so a correct spec is a no-op:
 *  - only axes with orient left/right (a rotated, collision-prone title);
 *  - only a band/point scale (categorical labels that can be long);
 *  - only when the axis carries a non-empty title;
 *  - only when the axis does not already set titleX (author intent wins);
 *  - only when the estimated label band exceeds `longBandLabelPx`.
 * Theme-independent (a geometry change, no colour touched). PURE (mutates spec)
 * + exported for unit testing. Returns the number of axis titles repositioned.
 */
export function reserveSideBandAxisTitleGap(
  spec: any,
  configLabelLimit = 320,
  opts?: { charPx?: number; tickExtentPx?: number; labelPaddingPx?: number; titleGapPx?: number; longBandLabelPx?: number },
): number {
  if (!spec || typeof spec !== 'object' || !Array.isArray(spec.axes)) return 0;
  if (!Array.isArray(spec.scales)) return 0;
  const CHAR_PX = opts?.charPx ?? 6.5;
  const TICK_EXTENT = opts?.tickExtentPx ?? 7;
  const LABEL_PADDING = opts?.labelPaddingPx ?? 2;
  const TITLE_GAP = opts?.titleGapPx ?? 10;
  const LONG_BAND_LABEL_PX = opts?.longBandLabelPx ?? 120;
  let repositioned = 0;
  for (const axis of spec.axes) {
    if (!axis || typeof axis !== 'object') continue;
    if (axis.orient !== 'left' && axis.orient !== 'right') continue;
    if (Object.prototype.hasOwnProperty.call(axis, 'titleX')) continue; // author intent
    if (!hasVegaAxisTitle(axis.title)) continue;
    const scale = spec.scales.find((s: any) => s && typeof s === 'object' && s.name === axis.scale);
    if (!scale || (scale.type !== 'band' && scale.type !== 'point')) continue;
    const maxChars = estimateVegaAxisMaxLabelChars(spec, axis);
    if (maxChars == null) continue; // unknowable label width → leave Vega's default
    const effectiveLimit =
      typeof axis.labelLimit === 'number' && axis.labelLimit > 0 ? axis.labelLimit : configLabelLimit;
    const estWidthPx = Math.min(effectiveLimit, maxChars * CHAR_PX);
    if (estWidthPx <= LONG_BAND_LABEL_PX) continue; // short labels → Vega default already clears
    const reserve = Math.ceil(TICK_EXTENT + LABEL_PADDING + estWidthPx + TITLE_GAP);
    axis.titleX = axis.orient === 'left' ? -reserve : reserve;
    repositioned += 1;
  }
  return repositioned;
}

/**
 * (D-273) Rewrite the two mechanical Vega v2 dialect shapes to their v3+ form
 * so a v2-authored spec renders instead of dying with an internal
 * "Cannot read properties of undefined" TypeError that names neither field:
 *
 *   marks[].properties  →  marks[].encode        (recursively, incl. group marks)
 *   axes[].type 'x'/'y' →  axes[].orient 'bottom'/'left'
 *
 * Both rewrites are NO-OPS for a modern (v3–v6) spec: current Vega marks never
 * carry a `properties` key and axes never carry `type:'x'|'y'`, so a correct
 * spec is returned byte-for-byte unchanged. PURE + exported for unit testing.
 */
export function rewriteVegaV2Dialect(spec: any): any {
  if (!spec || typeof spec !== 'object') return spec;

  // v2 axes are keyed by the dimension (`type:'x'|'y'`); v3+ use `orient`.
  if (Array.isArray(spec.axes)) {
    for (const ax of spec.axes) {
      if (ax && typeof ax === 'object' && !ax.orient && (ax.type === 'x' || ax.type === 'y')) {
        ax.orient = ax.type === 'x' ? 'bottom' : 'left';
        delete ax.type;
      }
    }
  }

  // v2 positional `ordinal` scales ARE the v3+ band/point scales: a v2 ordinal
  // scale with `points:false` is a band scale and `points:true` a point scale
  // (the split arrived in v3). `points` is not a valid key on ANY v3+ scale, so
  // its presence is an unambiguous v2 marker — convert the type and drop it. A
  // genuine v3+ ordinal (colour) scale never carries `points`, so a modern spec
  // is byte-for-byte unchanged. Without this a v2 ordinal positional scale
  // survives as a pure DISCRETE ordinal whose bandwidth is 0, so `band`-driven
  // rect widths collapse to zero-width (invisible) bars — vega-w4-10 rendered 3
  // zero-width rects after only the properties/axes rewrites.
  if (Array.isArray(spec.scales)) {
    for (const sc of spec.scales) {
      if (
        sc && typeof sc === 'object' && sc.type === 'ordinal' &&
        Object.prototype.hasOwnProperty.call(sc, 'points')
      ) {
        sc.type = sc.points ? 'point' : 'band';
        delete sc.points;
      }
    }
  }

  // v2 marks describe their visual properties under `properties`; v3+ use
  // `encode`. Recurse so nested group-mark children are rewritten too.
  const walkMarks = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    for (const m of marks) {
      if (!m || typeof m !== 'object') continue;
      if (m.properties && typeof m.properties === 'object' && !m.encode) {
        m.encode = m.properties;
        delete m.properties;
      }
      // v2 `band:true` (a BOOLEAN) on a positional channel means "one full
      // band"; v3+ expects a numeric multiplier and treats a non-number as no
      // band (width 0). Coerce the strict boolean `true` to `1` so a
      // band-scaled rect receives full bandwidth. A numeric `band` is left
      // untouched, so a modern spec is unchanged.
      if (m.encode && typeof m.encode === 'object' && !Array.isArray(m.encode)) {
        for (const set of Object.values(m.encode)) {
          if (set && typeof set === 'object') {
            for (const ch of Object.values(set as any)) {
              if (ch && typeof ch === 'object' && (ch as any).band === true) {
                (ch as any).band = 1;
              }
            }
          }
        }
      }
      if (Array.isArray(m.marks)) walkMarks(m.marks);
    }
  };
  walkMarks(spec.marks);
  return spec;
}

/* ---------------------------------------------------------------------------
 * G-34 Vega preprocessing helpers (theme + recovery)
 * ------------------------------------------------------------------------- */

// Light CSS named backgrounds we can recognise without a full name→hex table.
const VEGA_LIGHT_NAMED_BG = new Set([
  'white', 'whitesmoke', 'snow', 'ivory', 'ghostwhite', 'floralwhite',
  'seashell', 'honeydew', 'azure', 'aliceblue', 'mintcream', 'lavenderblush',
  'oldlace', 'linen', 'cornsilk', 'beige', 'lightyellow', 'lightgoldenrodyellow',
  'lightcyan', 'lavender', 'gainsboro',
]);

/**
 * True when `color` resolves to a LIGHT surface. Hex / rgb() are resolved by
 * relative luminance (>=0.5 is light); a bare CSS name is matched against the
 * small light-name set above. Unresolvable input returns false (treated as
 * "not known-light", so nothing is changed on its behalf).
 * PURE + exported for unit testing.
 */
export function isLightColor(color: any): boolean {
  const c = classifyColor(color);
  if (!c) return false;
  if (c.hex) return !isDarkBackground(c.hex);
  if (c.named) return VEGA_LIGHT_NAMED_BG.has(c.named.toLowerCase());
  return false;
}

/**
 * (D-287) In DARK mode an authored light top-level `background` is honoured
 * verbatim by the runtime while vega-embed's 'dark' theme independently whitens
 * every guide (axis / legend / title). The result is guide text painted
 * white-on-white (measured 1.00:1): a coloured grid with no axes, no scale and
 * no legend, while the data marks survive. Removing a *light* authored
 * background in dark mode lets the dark theme's own dark panel colour apply, so
 * the whitened guides regain contrast against a dark surface.
 *
 *  - LIGHT mode: never touched (author background kept verbatim).
 *  - DARK mode + authored DARK background: kept (no whiteout to fix).
 *  - DARK mode + authored LIGHT background: removed (the defect case).
 *
 * PURE + exported for unit testing.
 */
export function reconcileVegaThemeBackground(spec: any, isDarkMode: boolean): any {
  if (!spec || typeof spec !== 'object') return spec;
  if (isDarkMode && spec.background !== undefined && isLightColor(spec.background)) {
    delete spec.background;
  }
  return spec;
}

/**
 * (D-227) Apply the shared theme-colour reconciliation (background polarity +
 * invisible guide-colour nudge + themed text-mark default) that vega-embed's
 * named 'dark' theme does NOT perform for AUTHORED guide colours, on the NATIVE
 * Vega render path.
 *
 * The native path previously imported only tolerantParseVegaSpec +
 * KNOWN_VEGA_SCHEMES, so an authored axis/legend `labelColor`/`gridColor`/
 * `tickColor`/`domainColor`/`titleColor` reached the runtime verbatim and, on
 * the dark panel (#333), a near-black authored guide colour was invisible while
 * the marks survived. reconcileThemeColors resolves the effective canvas from
 * the ACTIVE theme and nudges ONLY a guide colour measuring < 3:1 on that canvas
 * up to a themed readable value; a guide colour that already clears the floor is
 * left untouched, so LIGHT-mode specs whose guides are already legible are
 * unchanged (no light-theme regression). Thin exported wrapper so the wiring is
 * unit-testable without a DOM/vega-embed instance; the try/catch keeps
 * reconciliation from ever breaking a render. Mutates and returns spec.
 */
export function reconcileVegaGuideColors(spec: any, isDarkMode: boolean): any {
  try {
    reconcileThemeColors(spec, isDarkMode);
  } catch { /* theme-colour reconciliation must never itself break a render */ }
  return spec;
}

/**
 * (D-278) Detect the LEGACY sunburst spec that {@link filterVegaChromeMarks}
 * was written for. The original chrome-strip fired on any spec containing a
 * data-bound `arc` mark — but a data-bound arc is exactly what EVERY pie/donut/
 * sunburst has, so a plain donut's centre-total text mark and any group-mark
 * legend on an arc chart were silently deleted (vega-w1-05's "340 total").
 *
 * A genuine Vega sunburst derives its arcs from a hierarchical PARTITION (or
 * STRATIFY) data transform; a plain pie/donut uses a `pie` transform and may
 * carry a legitimate static centre-total text mark. Keying the strip on the
 * partition/stratify signature (in addition to the data-bound arc) fires it
 * only on the legacy sunburst and leaves donut annotations intact.
 * PURE + exported for unit testing.
 */
export function isLegacySunburstSpec(spec: any): boolean {
  if (!spec || typeof spec !== 'object' || !Array.isArray(spec.marks)) return false;
  const hasDataArc = spec.marks.some(
    (m: any) => m && typeof m === 'object' && m.type === 'arc' && m.from?.data,
  );
  if (!hasDataArc) return false;
  const data = spec.data;
  if (!Array.isArray(data)) return false;
  return data.some(
    (d: any) =>
      d && Array.isArray(d.transform) &&
      d.transform.some(
        (t: any) => t && (t.type === 'partition' || t.type === 'stratify'),
      ),
  );
}

const VEGA_LIFECYCLE_KEYS = new Set(['enter', 'update', 'exit', 'hover']);

/**
 * (D-275) Vega mark visual channels must live under an encode LIFECYCLE set
 * (`enter` / `update` / `exit` / `hover`). A common near-miss puts the channels
 * (x / y / fill / …) DIRECTLY under `encode`; Vega finds no lifecycle set,
 * emits NO warning and draws ZERO marks — a fully-furnished empty chart that
 * reads as a real chart of no data (vega-w4-09). If a mark's `encode` holds
 * channel-shaped keys and NONE of the four lifecycle keys, wrap it in
 * `{update: …}`. A correct spec (any encode with a lifecycle key) is left
 * byte-for-byte unchanged. PURE + exported for unit testing.
 */
export function normalizeVegaEncodeLifecycle(spec: any): any {
  if (!spec || typeof spec !== 'object') return spec;
  const walk = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    for (const m of marks) {
      if (!m || typeof m !== 'object') continue;
      const enc = m.encode;
      if (enc && typeof enc === 'object' && !Array.isArray(enc)) {
        const keys = Object.keys(enc);
        if (keys.length > 0 && !keys.some((k) => VEGA_LIFECYCLE_KEYS.has(k))) {
          m.encode = { update: enc };
        }
      }
      if (Array.isArray(m.marks)) walk(m.marks);
    }
  };
  walk(spec.marks);
  return spec;
}

const VEGA_X_CHANNELS = new Set(['x', 'x2', 'xc', 'width']);
const VEGA_Y_CHANNELS = new Set(['y', 'y2', 'yc', 'height']);
const VEGA_DATA_MARK_TYPES = new Set([
  'rect', 'symbol', 'line', 'area', 'arc', 'rule', 'trail', 'point', 'bar', 'path', 'shape',
]);

/**
 * (D-275) Light, conservative defaulting for the "every optional-but-assumed
 * field omitted" shape (vega-w4-15) that errors on the FIRST omission only
 * ("Undefined data set name: t"), so each omission would otherwise need its own
 * round trip. Three inferences, each guarded so a correct spec is untouched:
 *
 *   1. Unnamed dataset naming — if scales/marks reference a data NAME that no
 *      dataset defines AND there is exactly ONE unnamed dataset, give it that
 *      name.
 *   2. Scale range inference — a range-less scale that a mark uses to drive an
 *      x-channel gets `range:'width'`; a y-channel gets `range:'height'`.
 *   3. Mark data binding — a from-less DATA mark (rect/symbol/… , never a
 *      static text/annotation) whose encode references a scale is clearly
 *      data-driven, so bind it to the sole dataset.
 *
 * Every branch no-ops unless its precise precondition holds. PURE + exported.
 */
/**
 * (D-505) Normalise a native-Vega `autosize:"none"` to Vega's responsive
 * default so the scenegraph participates in layout and the runtime emits a
 * proper responsive `viewBox`.
 *
 * `autosize:"none"` (string) or `{type:"none"}` tells Vega to skip layout
 * fitting ENTIRELY: it sizes the SVG to the bare `width`×`height` signals, does
 * not reserve axis/legend/title extent, and — crucially for the headless path —
 * does NOT emit the responsive geometry that {@link postRenderSizing} and the
 * Playwright capture measurement (`merge_declared_svg_extent` /
 * `compute_capture_fit` in diagram_renderer.py) rely on to fit the content to
 * the capture window. The visible symptom is a complete-but-native-size chart
 * (donut vega-w1-05 340², sunburst w1-06 400², circle-pack w1-09 420²,
 * force/fan w2-12 700×560) pinned to the corner of a much larger delivered
 * canvas, ~65-93% blank in BOTH themes — a pure layout/sizing defect, the marks
 * themselves render correctly.
 *
 * Replacing `none` with `{type:"pad", contains:"padding"}` (Vega's default
 * autosize) makes the runtime lay the view out, reserve guide extent and emit a
 * viewBox, after which the existing responsive wrapper scales the chart to the
 * container and the capture fit enlarges an undersize surface to the legibility
 * floor — exactly the path every native spec that already fills the frame takes.
 *
 * Strictly scoped so a correct spec is a no-op:
 *  - only an `autosize` of `"none"` / `{type:"none"}` is rewritten;
 *  - `"pad"`, `"fit"`, `"fit-x"`, `"fit-y"` (string or object) and an ABSENT
 *    autosize are left byte-for-byte unchanged (a spec that already fits, or an
 *    author who deliberately fit/padded, is respected);
 *  - `width`/`height`/`padding` and all marks are untouched, so the authored
 *    geometry (radial centres at `width/2` etc.) is preserved.
 * Theme-independent (a sizing change, no colour touched). PURE (mutates spec) +
 * exported for unit testing. Returns true iff the autosize was rewritten.
 */
export function normalizeNativeVegaAutosize(spec: any): boolean {
  if (!spec || typeof spec !== 'object') return false;
  const a = spec.autosize;
  const isNone =
    a === 'none' ||
    (a && typeof a === 'object' && !Array.isArray(a) && a.type === 'none');
  if (!isNone) return false;
  // (D-510) A `projection`-bearing spec uses `autosize:"none"` DELIBERATELY.
  // A mercator projection with a fixed `translate` plus a world `graticule`
  // generator draws geometry that spans the ENTIRE projected globe, far outside
  // the authored width×height frame; `none` tells Vega to clip that spill to
  // the frame (the intended regional map), and the D-283 post-render flood-clip
  // then honours the authored viewport. Rewriting `none`→`pad` here makes Vega
  // lay the view out to CONTAIN the whole-globe graticule instead, collapsing
  // the intended map into a tiny sliver with the rest of the canvas blank
  // (vega-w1-11: map squeezed into a ~330px column, ~75% blank below). So leave
  // a projection spec's authored `none` intact. D-505's target specs (donut/
  // sunburst/pack/force) declare no projection, so they are unaffected.
  const hasProjection =
    (Array.isArray(spec.projections) && spec.projections.length > 0) ||
    (spec.projection && typeof spec.projection === 'object');
  if (hasProjection) return false;
  spec.autosize = { type: 'pad', contains: 'padding' };
  return true;
}

export function applyVegaMinimalDefaults(spec: any): any {
  if (!spec || typeof spec !== 'object') return spec;

  const data = Array.isArray(spec.data) ? spec.data : [];
  const definedNames = new Set<string>(
    data.filter((d: any) => d && typeof d.name === 'string' && d.name).map((d: any) => d.name),
  );

  // Collect referenced dataset names (scale domains + mark.from.data).
  const referenced: string[] = [];
  const collectRef = (name: any) => {
    if (typeof name === 'string' && name && !referenced.includes(name)) referenced.push(name);
  };
  if (Array.isArray(spec.scales)) {
    for (const s of spec.scales) if (s?.domain?.data) collectRef(s.domain.data);
  }
  const walkFrom = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    for (const m of marks) {
      if (m?.from?.data) collectRef(m.from.data);
      if (Array.isArray(m?.marks)) walkFrom(m.marks);
    }
  };
  walkFrom(spec.marks);

  // (1) name a single unnamed dataset that something references but nothing defines.
  const undefinedRefs = referenced.filter((n) => !definedNames.has(n));
  const unnamed = data.filter((d: any) => d && !d.name);
  if (undefinedRefs.length >= 1 && unnamed.length === 1) {
    unnamed[0].name = undefinedRefs[0];
    definedNames.add(undefinedRefs[0]);
  }

  const soleDataName: string | undefined =
    definedNames.size === 1
      ? (Array.from(definedNames)[0] as string)
      : data.length === 1 && data[0]?.name
        ? data[0].name
        : undefined;

  // Build scale -> axis(x/y) map from mark encode channels.
  const scaleAxis: Record<string, 'x' | 'y'> = {};
  const scanEnc = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    for (const m of marks) {
      const enc = m?.encode;
      if (enc && typeof enc === 'object') {
        for (const set of Object.values(enc)) {
          if (!set || typeof set !== 'object') continue;
          for (const [ch, def] of Object.entries(set as any)) {
            const scaleName = (def as any)?.scale;
            if (typeof scaleName === 'string') {
              if (VEGA_X_CHANNELS.has(ch)) scaleAxis[scaleName] = 'x';
              else if (VEGA_Y_CHANNELS.has(ch)) scaleAxis[scaleName] = 'y';
            }
          }
        }
      }
      if (Array.isArray(m?.marks)) scanEnc(m.marks);
    }
  };
  scanEnc(spec.marks);

  // (2) infer a missing scale range from the channel it drives.
  if (Array.isArray(spec.scales)) {
    for (const s of spec.scales) {
      if (s && typeof s === 'object' && s.range === undefined && s.name && scaleAxis[s.name]) {
        s.range = scaleAxis[s.name] === 'x' ? 'width' : 'height';
      }
    }
  }

  // (2b, D-278) A width/height-ranged scale is meaningless without a top-level
  // width/height: the range resolves to the 0-length signal, every positional
  // channel collapses and the chart renders empty (vega-w4-15 authors scales +
  // marks + axes but NO width/height). When a scale's range is the 'width' /
  // 'height' signal (authored or just inferred above) and that dimension is
  // absent, give it a sensible default plot box so the scales have a real
  // extent to map into. A spec that already sizes itself is untouched.
  if (Array.isArray(spec.scales)) {
    const usesWidth = spec.scales.some((s: any) => s && s.range === 'width');
    const usesHeight = spec.scales.some((s: any) => s && s.range === 'height');
    if (usesWidth && spec.width === undefined) spec.width = 400;
    if (usesHeight && spec.height === undefined) spec.height = 300;
  }

  // (3) bind a from-less DATA mark that references a scale to the sole dataset.
  if (soleDataName) {
    const bind = (marks: any): void => {
      if (!Array.isArray(marks)) return;
      for (const m of marks) {
        if (m && typeof m === 'object' && VEGA_DATA_MARK_TYPES.has(m.type) && !m.from) {
          let usesScale = false;
          const enc = m.encode;
          if (enc && typeof enc === 'object') {
            for (const set of Object.values(enc)) {
              if (set && typeof set === 'object') {
                for (const def of Object.values(set as any)) {
                  if ((def as any)?.scale) usesScale = true;
                }
              }
            }
          }
          if (usesScale) m.from = { data: soleDataName };
        }
        if (Array.isArray(m?.marks)) bind(m.marks);
      }
    };
    bind(spec.marks);
  }
  return spec;
}

// Positional geometry channels grouped by the axis whose extent they define.
const VEGA_GEOM_AXES: Record<'x' | 'y', string[]> = {
  x: ['x', 'x2', 'xc', 'width'],
  y: ['y', 'y2', 'yc', 'height'],
};

/**
 * (D-270) Coalesce a mark's SPLIT positional geometry across encode phases.
 *
 * A rect/area/bar whose extent along an axis is authored with its DRIVING bound
 * in `update` (e.g. `y` bound to a data field) and its BASELINE bound only in
 * `enter` (e.g. `y2:{value:0}`) renders with NO extent under the v6 runtime:
 * the item's geometry is recomputed from the channels present in the painting
 * (`update`) phase, and with only one bound of the pair the rect collapses and
 * is not drawn. vega-w1-14 exhibited exactly this — bars absent while the axes,
 * gridlines, threshold rule and (correctly-rewritten) caption all rendered —
 * which earlier triage misattributed to the let()/method-call expression
 * rewrites (those are correct; a constant-fill repro with the same split still
 * dropped every bar). Authoring a reactive `y` in `update` beside a static `y2`
 * baseline in `enter` is a common, valid Vega pattern, so it must be supported.
 *
 * Fix: for each positional axis (X = x/x2/xc/width, Y = y/y2/yc/height), when
 * `update` drives AT LEAST ONE channel of that axis, mirror any channel of the
 * SAME axis that lives ONLY in `enter` into `update`. `enter` runs first with
 * the same value, so duplicating it forward is semantically inert; a channel
 * already present in `update` is never overwritten (a reactive update value is
 * preserved). The painting phase then holds the complete geometry pair and the
 * mark draws.
 *
 * No-op for: a mark with no `update`; an `update` that touches no positional
 * channel of a given axis (the common "geometry in `enter` + reactive fill in
 * `update`" shape is left byte-for-byte unchanged); or an `update` that already
 * defines the axis fully. PURE + exported for unit testing.
 */
export function coalesceVegaSplitGeometry(spec: any): any {
  if (!spec || typeof spec !== 'object') return spec;
  const walk = (marks: any): void => {
    if (!Array.isArray(marks)) return;
    for (const m of marks) {
      if (!m || typeof m !== 'object') continue;
      const enc = m.encode;
      if (
        enc && typeof enc === 'object' && !Array.isArray(enc) &&
        enc.enter && typeof enc.enter === 'object' && !Array.isArray(enc.enter) &&
        enc.update && typeof enc.update === 'object' && !Array.isArray(enc.update)
      ) {
        for (const chans of Object.values(VEGA_GEOM_AXES)) {
          const updateDrivesAxis = chans.some((c) => c in enc.update);
          if (!updateDrivesAxis) continue;
          for (const c of chans) {
            if (c in enc.enter && !(c in enc.update)) {
              enc.update[c] = enc.enter[c];
            }
          }
        }
      }
      if (Array.isArray(m.marks)) walk(m.marks);
    }
  };
  walk(spec.marks);
  return spec;
}

/**
 * Decide which marks to keep when rendering a Vega spec.
 *
 * HISTORY / Issue 15: the plugin was originally written around one specific
 * "sunburst" spec whose title/footer/legend were authored as static `text`
 * marks + `group` (legend) marks alongside the data-bound `arc` marks. Those
 * chrome marks are rendered as HTML outside the SVG, so the plugin stripped
 * `group` and static (non-data-bound) `text` marks from the Vega spec to avoid
 * double-rendering them. That strip was applied UNCONDITIONALLY to every Vega
 * spec — so ANY spec that legitimately uses `group` marks (faceting, layering,
 * nested-group layouts, legends) or static `text` marks had part or ALL of its
 * scenegraph silently deleted. Issue 15's 5-level group nesting lost 100% of
 * its marks → empty container → the headless harness screenshotted the
 * surrounding SPA instead of a chart.
 *
 * GENERAL FIX: only perform the chrome-strip for the sunburst SIGNATURE — a
 * spec that actually contains a data-bound `arc` mark. Every other spec keeps
 * its marks verbatim. As a belt-and-suspenders guard, if the strip would empty
 * the mark list, the original marks are returned unchanged (a chart is never
 * silently reduced to nothing).
 *
 * PURE + exported so it can be unit-tested without a DOM.
 */
export function filterVegaChromeMarks(marks: any): any {
  if (!Array.isArray(marks)) return marks;
  // Sunburst signature: at least one data-bound arc mark. Absent that, this is
  // a general Vega spec and stripping group/static-text marks would corrupt or
  // erase it — so leave the marks untouched.
  const hasDataArc = marks.some(
    (m) => m && typeof m === 'object' && m.type === 'arc' && m.from?.data,
  );
  if (!hasDataArc) return marks;

  const filtered = marks.filter((mark: any) => {
    if (!mark || typeof mark !== 'object') return true;
    // Keep arc and text-on-arc marks; remove standalone text and group (legend) marks
    if (mark.type === 'arc') return true;
    if (mark.type === 'text' && mark.from?.data) return true; // text labels on data arcs
    // Remove static text marks (title, footer) and group marks (legend)
    if (mark.type === 'text' && !mark.from?.data) return false;
    if (mark.type === 'group') return false;
    return true;
  });
  // Never let the chrome-strip empty the scenegraph.
  return filtered.length > 0 ? filtered : marks;
}

/**
 * Escape a string for safe inclusion in SVG/HTML text content.
 * Prevents a malformed-spec error message (which can contain `<`, `>`, `&`,
 * quotes, or even a `javascript:`-shaped fragment lifted from the offending
 * spec) from breaking the placeholder markup or injecting nodes.
 */
export function escapeForSvgText(s: string): string {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

/**
 * Build the SVG markup for a Vega render-error placeholder.
 *
 * PURE + exported for unit testing (no DOM required). The key contract this
 * satisfies: the returned markup contains a real `<svg>` element. The headless
 * render harness (DiagramRenderPage) detects render completion via a
 * MutationObserver watching for an `<svg>`/`<canvas>`/`<img>` inside the
 * container. When the Vega runtime throws synchronously on a malformed spec
 * (e.g. `Expression parse error: 1 +++ 2`), the plugin previously let the
 * error propagate to D3Renderer, which discarded the (detached) render
 * container and only set React error state the harness could NOT observe — so
 * the ONLY terminal path was the 30s safety watchdog: a ~1s-known error
 * decayed into a 30s "timeout-no-output" with no surfaced message. Emitting an
 * error-placeholder SVG instead makes the failure a fast, terminal, visible
 * outcome.
 */
export function buildVegaErrorSvgMarkup(message: string, isDarkMode: boolean): string {
  const bg = isDarkMode ? '#2a1215' : '#fff2f0';
  const border = isDarkMode ? '#a61d24' : '#ffccc7';
  const fg = isDarkMode ? '#ff7875' : '#cf1322';
  const sub = isDarkMode ? '#d9a7a7' : '#a8071a';
  const safe = escapeForSvgText(message);
  // Wrap long messages onto multiple <tspan> lines (~64 chars/line) so the
  // full parse error stays legible.
  const raw = String(message);
  const lines: string[] = [];
  const CHUNK = 64;
  for (let i = 0; i < raw.length && lines.length < 8; i += CHUNK) {
    lines.push(escapeForSvgText(raw.slice(i, i + CHUNK)));
  }
  if (lines.length === 0) lines.push(safe);
  const tspans = lines
    .map((ln, idx) => `<tspan x="20" dy="${idx === 0 ? 0 : 18}">${ln}</tspan>`)
    .join('');
  const height = 70 + lines.length * 18;
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" width="100%" viewBox="0 0 640 ${height}" ` +
    `role="img" aria-label="Vega render error" data-vega-error="true" ` +
    `style="max-width:100%;font-family:system-ui,-apple-system,sans-serif;display:block">` +
    `<rect x="1" y="1" width="638" height="${height - 2}" rx="6" fill="${bg}" stroke="${border}" stroke-width="1.5"/>` +
    `<text x="20" y="28" fill="${fg}" font-size="14" font-weight="bold">⚠ Vega render error</text>` +
    `<text x="20" y="52" fill="${sub}" font-size="12">${tspans}</text>` +
    `</svg>`
  );
}

/**
 * Paint a Vega render-error placeholder into the container.
 * DOM-touching wrapper around {@link buildVegaErrorSvgMarkup}. Returns the
 * error message (for logging/testing convenience).
 */
export function renderVegaErrorPlaceholder(
  container: HTMLElement,
  err: unknown,
  isDarkMode: boolean,
): string {
  const message =
    err instanceof Error ? err.message : (typeof err === 'string' ? err : 'Vega render failed');
  try {
    container.innerHTML = buildVegaErrorSvgMarkup(message, isDarkMode);
  } catch {
    /* container may be a non-standard element in tests; ignore */
  }
  return message;
}

/**
 * (D-286) Build the vega-embed options, injecting a readable default text-mark
 * fill in DARK mode.
 *
 * vega-embed's built-in 'dark' theme restyles GUIDES (axis / legend / title
 * labels) but NEVER touches raw {type:'text'} marks — those keep Vega's default
 * mark fill #000000, which measures 1.66:1 on the ~#333 dark panel, so any
 * spec whose annotation layer is a text mark loses that layer entirely in dark.
 * Merging a `config.text.fill` over the named theme fixes every such spec at
 * once (#e6e6e6 = 10.12:1 on #333333, well above the 4.5 text floor). This is a
 * DEFAULT only — a spec that sets its own text-mark fill still wins.
 *
 * (D-280/D-281) Both themes also carry a `config.axis` default (labelOverlap +
 * labelLimit:0) so dense band axes thin instead of smear and distinct long
 * labels stop truncating to identical prefixes; see the inline note. These are
 * config defaults too, so a spec's explicit axis props override them and any
 * chart whose labels neither collide nor overrun 180px is unchanged.
 *
 * PURE + exported for unit testing (no DOM / no vega-embed instance required).
 */
export function buildVegaEmbedOptions(
  isDarkMode: boolean,
  mode: 'vega' | 'vega-lite' = 'vega',
): EmbedOptions {
  const opts: EmbedOptions = {
    // (D-229) A Vega-LITE body delivered under a Vega envelope/$schema is
    // compiled with vega-embed's Vega-Lite mode; an explicit `mode` overrides
    // the spec's (misleading) $schema, so a mark-less VL body no longer reaches
    // the Vega runtime as a silent blank canvas.
    mode,
    actions: false,
    theme: isDarkMode ? 'dark' : undefined,
    renderer: 'svg',
    scaleFactor: 1,
  };
  // (D-280/D-281) Axis DEFAULTS injected for BOTH themes:
  //   labelOverlap:true — a high-cardinality band axis (400 bands / 900px, 120
  //     labels / 840px) otherwise emits EVERY tick label and smears them into an
  //     unreadable solid strip; Vega defaults labelOverlap to false for band/
  //     point scales, so nothing thins them. `true` hides only labels that
  //     actually collide — a no-op on any axis whose labels already fit.
  //   labelLimit:0 — Vega's default 180px labelLimit truncates long category
  //     names to a ~35-char ellipsised prefix BEFORE they reach the axis, so two
  //     distinct names sharing a long prefix collapse to the byte-identical
  //     string and the axis stops identifying its rows. 0 = no truncation, so
  //     distinct labels stay distinct. Only affects labels that exceeded 180px.
  // These live in `config.axis` (DEFAULTS), so a spec's own `axes[]` properties
  // still win, and ordinary charts — whose labels neither collide nor overrun
  // 180px — render byte-for-byte as before.
  // (D-267 regression fix) labelLimit is a FINITE 320px, not 0. D-280/D-281
  // wanted labels to stop truncating to identical ~26-char prefixes at the 180px
  // default; 0 (unlimited) went too far. A left-axis band of ~180-char category
  // names (vega-w2-04) then rendered every label at full width, so getBBox
  // ballooned the measured width past 3x the authored canvas and the D-283
  // flood-clip cut the whole chart (or, un-clipped, squeezed the bars into a
  // sliver). 320px still disambiguates prefixes up to ~45 chars (well beyond the
  // 180px default's ~26) yet caps the pathological long labels with an ellipsis,
  // so the bbox stays near the authored width and the bars keep their extent.
  const AXIS_LABEL_LIMIT_PX = 320;
  const config: Record<string, any> = { axis: { labelOverlap: true, labelLimit: AXIS_LABEL_LIMIT_PX } };
  if (isDarkMode) {
    // Readable default text-mark fill in dark (raw {type:'text'} marks are never
    // restyled by vega-embed's 'dark' theme; #e6e6e6 = 10.12:1 on #333333).
    config.text = { fill: '#e6e6e6' };
  }
  opts.config = config;
  return opts;
}

/**
 * (D-277) Decide whether to RE-TICK the Vega view at the delivered size instead
 * of uniformly scaling the authored geometry (which shrinks type to 1-4px above
 * the container, or magnifies label collisions ~18x below it).
 *
 * Keys on the AUTHORED canvas being intrinsically un-scalable into a normal
 * content column — extremely wide/large (>maxLegibleWidth: w2-07 2400px,
 * w2-10 3600px → titles/ticks land sub-4px) or extremely small
 * (<minLegibleWidth: w2-09 70×45 → 24 labels magnified into a scribble). Normal
 * specs (minLegibleWidth..maxLegibleWidth) return null and are left EXACTLY as
 * before, so ordinary charts (and the regression set) do not change. When it
 * fires, the caller re-runs the view at these dims so Vega re-ticks/re-lays text
 * at real pixel size, preserving the authored aspect ratio.
 *
 * PURE + exported for unit testing.
 */
export function computeReTickDimensions(
  authoredW: number,
  authoredH: number,
  containerW: number,
  opts?: {
    minLegibleWidth?: number;
    maxLegibleWidth?: number;
    fallbackWidth?: number;
    minLegibleShortAxis?: number;
  },
): { width: number; height: number } | null {
  const minW = opts?.minLegibleWidth ?? 200;
  const maxW = opts?.maxLegibleWidth ?? 1600;
  const fallbackW = opts?.fallbackWidth ?? 700;
  // (D-221) Short-axis legibility floor. The re-tick preserves the authored
  // aspect ratio, so an extreme-WIDE canvas (vega-w2-07 2400×90, ~26:1)
  // re-ticks to a ~700×26 strip whose axis labels/title stay sub-legible even
  // AFTER the re-tick — the "no text floor" gap this cluster is named for.
  // When the SHORT axis of the re-tick target falls below the floor, lift it so
  // Vega RE-LAYS OUT the chart at a legible size (a taller re-layout, not a
  // pixel stretch). targetW is already clamped to >= minLegibleWidth (>= the
  // floor), so only the derived height can fall below it — a wide/large canvas
  // whose re-tick height already clears the floor (w2-10 3600×2600 → 506) and a
  // tall canvas (w2-08 110×1600, short axis = width) are left EXACTLY as before.
  const minShort = opts?.minLegibleShortAxis ?? 160;
  if (!(authoredW > 0) || !(authoredH > 0)) return null;
  // Normal authored width → leave untouched (no re-tick, no regression).
  if (authoredW >= minW && authoredW <= maxW) return null;
  const target = containerW > 0 ? containerW : fallbackW;
  const targetW = Math.min(maxW, Math.max(minW, Math.round(target)));
  let targetH = Math.max(1, Math.round(authoredH * (targetW / authoredW)));
  if (targetH < minShort) targetH = minShort;
  return { width: targetW, height: targetH };
}

/**
 * (D-283) Resolve the responsive viewBox for the rendered SVG.
 *
 * postRenderSizing normally uses getBBox() so rotated axis labels that overflow
 * the authored viewport a LITTLE are not clipped (D-276). But a geographic spec
 * (mercator + world graticule) projects a scenegraph that overflows the authored
 * canvas by MANY multiples; getBBox then expands the viewBox to that world-sized
 * extent and the intended regional map shrinks to a few percent (the "flood +
 * bbox-shrink"). When the measured content bbox exceeds the authored viewport by
 * more than `floodFactor`, honour the authored viewport (the autosize:'none'
 * intent) and signal a CLIP so the world-scale spill is cut to the canvas
 * instead of shrinking the whole chart. A small overflow (< floodFactor) keeps
 * the D-276 getBBox+overflow-visible behaviour unchanged.
 *
 * PURE + exported for unit testing.
 */
export function resolveVegaViewBox(
  authoredW: number,
  authoredH: number,
  bboxX: number,
  bboxY: number,
  bboxW: number,
  bboxH: number,
  opts?: { floodFactor?: number },
): { x: number; y: number; w: number; h: number; clip: boolean } {
  const floodFactor = opts?.floodFactor ?? 3;
  const useBBox = { x: bboxX, y: bboxY, w: bboxW, h: bboxH, clip: false };
  if (!(authoredW > 0) || !(authoredH > 0) || !(bboxW > 0) || !(bboxH > 0)) return useBBox;
  const overflow = Math.max(bboxW / authoredW, bboxH / authoredH);
  if (overflow > floodFactor) {
    return { x: 0, y: 0, w: authoredW, h: authoredH, clip: true };
  }
  return useBBox;
}

/**
 * (D-505) Resolve the EXPLICIT pixel size a native-Vega SVG must take so it
 * FILLS the delivered container width, preserving the content aspect.
 *
 * postRenderSizing historically sized the SVG with `width:'100%'` +
 * `height:'auto'`, trusting the percentage to resolve against the measured
 * container. That works for a landscape spec (vega-w1-08 480×300, vega-w1-10
 * 460×320 — both fill), but a native spec whose authored canvas is SQUARE or
 * TALL and whose marks are radial/hierarchical/force (donut vega-w1-05 340²,
 * sunburst w1-06 400², circle-pack w1-09 420², tidy-tree fan w2-06 420×900,
 * force w2-12 700×560) rendered at NATIVE size pinned to the top-left of a
 * ~1280-wide canvas, 65-93% blank in BOTH themes. The percentage width never
 * enlarged the SVG: vega-embed wraps the scenegraph in a `display:inline-block`
 * `.vega-embed`, and `width:'100%'` on an SVG whose containing block is that
 * shrink-to-fit inline-block resolves back to the SVG's own intrinsic (viewBox)
 * width — a self-referential cycle that collapses to the native size. The
 * earlier autosize:none→pad rewrite made Vega lay the view out but did NOT
 * break this percentage cycle, so the underfill persisted.
 *
 * Sizing the SVG to a DEFINITE pixel width taken from the measured container
 * removes the cycle: the inline-block wrapper then shrink-wraps to that
 * explicit width (grows to the container) instead of the other way round. It is
 * a NO-OP for a spec that already fills — the definite width equals exactly
 * what `width:'100%'` was supposed to resolve to (the container width), and the
 * height equals `containerWidth × aspect`, i.e. what `height:'auto'` already
 * produced — so the landscape specs and every previously-verified sizing
 * behaviour (re-tick D-277, flood-clip D-283) are byte-for-byte unchanged.
 * Theme-independent (pure geometry). Returns null for a degenerate measurement
 * so the caller keeps the `100%`/`auto` fallback. PURE + exported for testing.
 */
export function computeVegaFillSize(
  containerWidth: number,
  contentWidth: number,
  contentHeight: number,
): { width: number; height: number } | null {
  if (!(containerWidth > 0) || !(contentWidth > 0) || !(contentHeight > 0)) {
    return null;
  }
  const aspect = contentHeight / contentWidth;
  const width = Math.round(containerWidth);
  const height = Math.max(1, Math.round(width * aspect));
  return { width, height };
}

export const vegaPlugin: D3RenderPlugin = {
  name: 'vega-renderer',
  // Higher than vega-lite-renderer (8) so we claim full Vega specs first.
  // VL's canHandle won't match these anyway ($schema check, singular `mark`),
  // but the priority ordering makes the intent explicit.
  priority: 9,
  pointerInteractive: true, // interval selections / brushes own the pointer
  sizingConfig: {
    sizingStrategy: 'responsive',
    needsDynamicHeight: true,
    needsOverflowVisible: true,
    minHeight: 400,
    observeResize: true,
    containerStyles: {
      width: '100%',
      height: 'auto',
      minHeight: '400px',
      overflow: 'visible',
    },
  },

  canHandle: (spec: any): boolean => {
    // Handle string specs that might be JSON. (D-272) Use the tolerant parser
    // so a near-miss shape (trailing comma, unquoted keys, single/smart quotes,
    // ```json fence, comments, trailing ';') is still recognised as a Vega spec
    // rather than being declined at a bare JSON.parse and left to hang.
    if (typeof spec === 'string') {
      try {
        return isVegaSpec(tolerantParseVegaSpec(spec));
      } catch {
        return false;
      }
    }
    // Handle wrapper objects with a definition field
    if (spec?.type === 'vega' && spec?.definition) return true;
    return isVegaSpec(spec);
  },

  render: async (
    container: HTMLElement,
    _d3: any,
    spec: any,
    isDarkMode: boolean,
  ): Promise<void> => {
    // FAIL-FAST GUARD (Issue 15): the Vega runtime throws synchronously on a
    // malformed spec (e.g. an invalid signal expression `1 +++ 2`). If that
    // error propagates out of this render(), D3Renderer discards the detached
    // render container and only sets React error state — which the headless
    // harness (DiagramRenderPage) cannot observe, so its ONLY terminal path is
    // the 30s safety watchdog. Result: an error KNOWN in ~1s decays into a 30s
    // "timeout-no-output" with no surfaced message. By catching here and
    // painting an error-placeholder <svg> into the container, the harness's
    // MutationObserver sees the <svg> immediately → fast, terminal, visible
    // failure carrying the precise Vega message. General: covers EVERY
    // synchronous/async Vega error (parse errors, bad projections, scale math),
    // not just this expression case.
    try {
    const vegaEmbedModule = await import('vega-embed');
    const vegaEmbed = vegaEmbedModule.default;

    // Resolve the actual Vega spec from possible wrapper formats.
    // (D-272) Tolerant parse ahead of JSON.parse: strips a ```json fence,
    // normalises smart quotes, slices to the outermost {...} (drops prose /
    // trailing ';') and falls back to JSON5 (trailing commas, unquoted keys,
    // single quotes, comments). It throws only when truly unrecoverable, and
    // that throw is caught by this render()'s outer try/catch and painted as a
    // styled error placeholder — so error SURFACING is preserved while six
    // previously-fatal near-miss shapes now recover into real charts.
    let vegaSpec: any;
    if (typeof spec === 'string') {
      vegaSpec = tolerantParseVegaSpec(spec);
    } else if (spec.definition && typeof spec.definition === 'string') {
      vegaSpec = tolerantParseVegaSpec(spec.definition);
    } else if (spec.definition && typeof spec.definition === 'object') {
      vegaSpec = spec.definition;
    } else {
      // Clone and strip our internal properties
      const { type, isStreaming, isMarkdownBlockClosed, forceRender, ...rest } = spec;
      vegaSpec = rest;
    }

    // (D-229) A Vega-LITE body delivered under a Vega envelope
    // ({type:'vega', definition:{…}}) or a Vega $schema: a SINGULAR `mark` +
    // `encoding` and NO `marks[]` array. isVegaSpec already recognises this
    // shape and declines an UNWRAPPED VL body so vega-lite-renderer claims it —
    // but the WRAPPER form reaches this plugin via canHandle's
    // `type==='vega' && definition` short-circuit and is claimed HERE, and
    // vega-lite-renderer would not claim the wrapper either, so deferral is
    // impossible. Feeding a mark-less body to the Vega runtime paints a silent
    // blank canvas (vega-w4-07). Detect it and compile with vega-embed's
    // Vega-Lite mode below (mode overrides the misleading $schema).
    // (D-229/D-277) Same discriminator isVegaSpec() uses to DECLINE an unwrapped
    // VL body, applied here to the WRAPPED body canHandle claimed, so the two
    // sites cannot drift. A match compiles below in vega-embed's 'vega-lite'
    // mode (mode overrides the misleading $schema).
    const vlBody = isVegaLiteBody(vegaSpec);

    // Normalise schema — any older Vega schema (v2..v5) must point to v6 to
    // match the installed runtime. (D-273) Widened from a v5-only test to "any
    // /vega/ schema that isn't already v6" so a v2 dialect spec no longer keeps
    // a stale schema URL that trips a version mismatch before the mechanical
    // v2→v3 rewrites below can help it.
    if (!vlBody && (!vegaSpec.$schema || (typeof vegaSpec.$schema === 'string' &&
        vegaSpec.$schema.includes('/vega/') &&
        !vegaSpec.$schema.includes('vega-lite') && !vegaSpec.$schema.includes('v6')))) {
      vegaSpec.$schema = 'https://vega.github.io/schema/vega/v6.json';
    }
    // (D-514) A Vega-LITE body carrying a Vega `$schema` (data.values + singular
    // `mark` + `encoding`, but $schema says /vega/v5). We ask vega-embed for
    // mode:'vega-lite' below, but vega-embed's guessMode reads the $schema, sees
    // "vega", warns ("written in Vega, but mode argument sets Vega-Lite") and
    // compiles the VL body with the Vega parser anyway → an empty scenegraph, a
    // silent blank canvas (vega-w4-07). The $schema is NOT inert; it WINS over
    // the mode. Strip the misleading Vega schema so guessMode honours the
    // Vega-Lite mode. Deleting (rather than rewriting to a VL URL) avoids any
    // VL-version-mismatch warning against the installed compiler.
    else if (vlBody) {
      reconcileVlBodySchema(vegaSpec);
    }
    // (D-273) Rewrite the mechanical Vega v2 dialect shapes (marks.properties →
    // encode, axes.type → orient) BEFORE the runtime sees them. No-op for v3–v6.
    vegaSpec = rewriteVegaV2Dialect(vegaSpec);
    // Rewrite v5 expression syntax to v6 function-call form
    vegaSpec = rewriteV5Expressions(vegaSpec);

    // (D-275) Recover two unambiguous-intent shapes the runtime silently drops:
    // channels placed directly under `encode` (no lifecycle set → zero marks),
    // and specs with every optional-but-assumed field omitted (unnamed dataset,
    // range-less scale, from-less data mark). Both no-op for a correct spec.
    vegaSpec = normalizeVegaEncodeLifecycle(vegaSpec);
    vegaSpec = applyVegaMinimalDefaults(vegaSpec);

    // (D-505) An `autosize:"none"` native spec sizes the SVG to the bare
    // width×height, reserves no guide extent and does not emit the responsive
    // viewBox the headless sizing/capture path relies on, so a complete chart
    // renders at native size in the corner of a much larger delivered canvas
    // (donut w1-05, sunburst w1-06, pack w1-09, force/fan w2-12). Rewrite it to
    // Vega's default {type:'pad'} so the runtime lays the view out and emits a
    // viewBox, after which the wrapper fills the container. No-op for pad/fit/
    // absent autosize.
    normalizeNativeVegaAutosize(vegaSpec);

    // (D-270) Coalesce split positional geometry so a mark whose driving bound
    // lives in `update` and its baseline only in `enter` (a valid, common
    // authoring shape) keeps a COMPLETE geometry pair in the painting phase.
    // Without this the v6 runtime recomputes the item's extent from the update
    // phase alone and, seeing one bound, collapses the mark to nothing
    // (vega-w1-14: bars dropped). No-op for a mark whose update touches no
    // positional channel (geometry-in-enter + reactive-fill-in-update).
    vegaSpec = coalesceVegaSplitGeometry(vegaSpec);

    // (D-287) In dark mode, drop a *light* authored top-level background so the
    // dark theme's own dark panel applies and its whitened guides regain
    // contrast (a light bg + dark-theme-whitened guides = white-on-white). Light
    // mode and dark-on-dark are untouched.
    vegaSpec = reconcileVegaThemeBackground(vegaSpec, isDarkMode);

    // (D-227) Run the SAME theme-colour reconciliation the Vega-Lite plugin
    // applies, on the NATIVE Vega path. Until now vegaPlugin imported only
    // tolerantParseVegaSpec + KNOWN_VEGA_SCHEMES, so authored GUIDE colours
    // (axis/legend labelColor / gridColor / tickColor / domainColor / titleColor)
    // reached the runtime unadapted: on the dark panel #333 a near-black
    // authored guide colour is invisible — vega-w4-12 labelColor rgb(70,70,70)
    // =1.34:1 and gridColor rgba(0,0,0,.12)=1.66:1, vega-w4-13 labelColor
    // dimgray=2.30:1 — so whole axes/gridlines vanish while the marks survive.
    // reconcileThemeColors resolves the effective canvas from the ACTIVE theme
    // and nudges ONLY a guide colour that actually measures < 3:1 on that canvas
    // up to a themed readable value (#e8e8e8 on the dark card = 10.31:1); a guide
    // colour that already clears the floor is left verbatim, so LIGHT mode (where
    // these same colours measure 9.44 / 21.0 / 5.49:1 on white) is byte-for-byte
    // unchanged and there is no light-theme regression. It also drops a
    // wrong-polarity background (the both-directions superset of D-287's
    // dark-only drop) and sets a themed config.text default. Wrapped so
    // reconciliation can never itself break a render. No-op for a spec with no
    // sub-floor guide colours.
    vegaSpec = reconcileVegaGuideColors(vegaSpec, isDarkMode);

    // (Issue 34) Sanitize degenerate graph/geometry data BEFORE the runtime
    // touches it: drop force-`link` links whose endpoint doesn't resolve to a
    // node (d3-force throws `node not found` → blank canvas) and GeoJSON
    // features with null geometry/coordinates (d3-geo throws per feature). Both
    // are no-ops for specs without force/geoshape transforms.
    try {
      sanitizeVegaSpec(vegaSpec);
    } catch { /* never let sanitization itself break a render */ }

    // (D-274) Drop any unrecognised named colour scheme (e.g. a bespoke
    // `{scheme:'ziyaDark'}`) BEFORE the runtime touches it. An unknown scheme
    // name is a fatal Vega dataflow error ("Unrecognized scheme name") thrown
    // INSIDE the running view — after vegaEmbed() has already resolved — so it
    // escapes render()'s try/catch entirely and leaves a blank canvas the
    // harness reports as a SUCCESSFUL render. Dropping it lets Vega fall back to
    // its default scheme (a visible chart) instead. No-op for known schemes.
    try {
      sanitizeVegaSchemes(vegaSpec);
    } catch { /* scheme validation must never itself break a render */ }

    // (D-282) Stop an ordinal colour scale from silently recycling its scheme
    // when a (transform-generated, so statically-unknowable) domain exceeds the
    // scheme length — hue would stop identifying series and the legend would
    // mislead. Replaces `{scheme:<small categorical>}` with an explicit range
    // that begins with that scheme's own colours (identical for small domains,
    // distinct instead of recycled for large ones). No-op for other schemes.
    try {
      extendRecycledOrdinalSchemes(vegaSpec);
    } catch { /* palette extension must never itself break a render */ }

    // (D-513) Give a legend-referenced ordinal COLOUR scale a default
    // categorical range when it has none — otherwise its swatches are empty and
    // marks fall back to a single default hue (vega-w3-14, a chart authoring no
    // colour). Vega-Lite auto-assigns a scheme to such scales; native Vega does
    // not. Runs AFTER sanitizeVegaSchemes so a dropped bad scheme is already
    // gone, and only touches scales with neither range nor scheme. No-op for a
    // spec whose colour scales already have colours.
    try {
      injectRangelessOrdinalColorScaleRange(vegaSpec);
    } catch { /* range injection must never itself break a render */ }

    // (D-248) Reconcile a hardcoded monochrome text-label fill against the
    // categorical fill beneath it, so labels (e.g. a treemap's per-cell names)
    // stay legible on both the light and dark cells of a categorical scheme in
    // BOTH themes instead of a constant white/black that vanishes on the clashing
    // half. Runs AFTER extendRecycledOrdinalSchemes so the label expression reads
    // the final (explicit) scale colours. No-op for un-backed / non-constant
    // labels.
    try {
      reconcileVegaTextLabelContrast(vegaSpec);
    } catch { /* label reconciliation must never itself break a render */ }

    // (D-517) Reconcile an AUTHORED constant text ink on the native Vega path
    // against the effective theme canvas. reconcileVegaGuideColors's
    // reconcileTextMarkColors only understands the Vega-Lite mark shape and
    // reconcileNativeVegaFills skips text marks, so a native
    // `marks[].encode.<phase>.fill.value` (a #333333 value label on a dropped
    // light card, an #eeeeee label on white, a #b03a2e / rgba(20,20,20,.9)
    // caption, a #000 @0.45 overlay annotation) reached the runtime verbatim and
    // fell below the 4.5 text floor on one theme's surface. Runs AFTER
    // reconcileVegaTextLabelContrast so a backdrop-relative label already
    // rewritten to a `fill.signal` is skipped (this pass only touches a constant
    // `fill.value`); composites each ink over the resolved canvas at its own
    // fillOpacity and repaints only a sub-floor ink with the themed readable
    // ink. A label already legible on THIS canvas is untouched, so neither theme
    // regresses. No-op for a spec with no native text marks.
    try {
      reconcileNativeVegaTextInk(vegaSpec, isDarkMode);
    } catch { /* text-ink reconciliation must never itself break a render */ }

    // (D-268) Suppress a data-bound text-label layer whose bound row count
    // (inline `values` length or a `sequence` transform's derivable count)
    // exceeds what can EVER be legibly placed in a content column — 400 value
    // labels at ~2.25px pitch (w2-01), 6000 in-cell labels at ~3px (w2-11) —
    // where the labels are pure illegible texture over the marks. No-op for a
    // modest labelled chart or a text mark with no resolvable count.
    try {
      thinDenseDataBoundTextMarks(vegaSpec);
    } catch { /* label thinning must never itself break a render */ }

    // (D-509) Restore Vega's native labelOverlap:false on a modest-count band
    // axis whose labels the author rotated diagonally (labelAngle not 0/±90/180)
    // to fit them. The global config.axis.labelOverlap:true default (D-280/D-281)
    // otherwise lets Vega's rotated-bbox overlap filter drop wide CJK/emoji/RTL
    // labels (vega-w3-01: 5 of 10 axis labels dropped) even though the rotation
    // already fanned them apart. Per-axis override; no-op for horizontal, 90°,
    // dense, or author-labelOverlap axes.
    try {
      relaxRotatedAxisLabelOverlap(vegaSpec);
    } catch { /* axis-overlap relaxation must never itself break a render */ }

    // (D-508) Push a LEFT/RIGHT band-axis TITLE clear of a wide label band.
    // Long category labels (vega-w2-04: eight 120-190 char names) reserve a wide
    // label column (capped at the config labelLimit, 320px). Vega's automatic
    // axis-title placement UNDER-measures that band on the headless path, so the
    // rotated title lands through the MIDDLE of the truncated labels, overprinting
    // every one (white-on-white in dark). Set an explicit titleX beyond the band's
    // guaranteed-maximum width. No-op for short-label / horizontal / non-band axes,
    // or an author-set titleX. Passes the same 320px labelLimit default
    // buildVegaEmbedOptions injects so the reserved-band estimate matches.
    try {
      reserveSideBandAxisTitleGap(vegaSpec, 320);
    } catch { /* title-gap reservation must never itself break a render */ }

    container.innerHTML = '';
    container.style.position = 'relative';

    // --- Build HTML chrome (title, legend, footer) outside the SVG ---
    // This avoids coordinate issues when postRenderSizing rewrites the viewBox.
    const title = vegaSpec.title?.text || '';
    const titleEl = document.createElement('div');
    titleEl.style.cssText = `text-align:center; font-size:16px; font-weight:bold; color:${isDarkMode ? '#ddd' : '#333'}; padding:8px 0 4px; font-family:system-ui,-apple-system,sans-serif;`;
    titleEl.textContent = title || '';
    if (title) container.appendChild(titleEl);
    // Remove title from spec so Vega doesn't also render it
    delete vegaSpec.title;

    const legendEl = document.createElement('div');
    legendEl.style.cssText = `position:absolute; top:${title ? '36px' : '8px'}; right:12px; z-index:10; font-size:12px; font-family:system-ui,-apple-system,sans-serif; color:${isDarkMode ? '#bbb' : '#555'}; line-height:1.8;`;
    // Build legend from marks if spec has a known color scheme
    // (populated below after we inspect the data)
    container.appendChild(legendEl);

    // (D-285) The 'Hover any section for line details' footer is DEMO furniture
    // (it only ever updates from a `hoveredMove` signal that the legacy chess
    // spec declares). Injecting it under every chart printed a factually-false
    // caption beneath bar charts, histograms, maps and treemaps, and on the two
    // silent-blank specs it was the ONLY ink — making a blank read as "rendered".
    // Gate it on the spec ACTUALLY declaring the hover signal it reflects; when
    // shown, raise the light colour to the 4.5 text floor (#767676 = 4.54:1 on
    // white; dark #888 = 4.54:1 on the #212121 page). Non-hover specs get no
    // footer at all.
    const declaresHoverFooter =
      Array.isArray(vegaSpec.signals) &&
      vegaSpec.signals.some((s: any) => s && s.name === 'hoveredMove');
    let footerEl: HTMLDivElement | null = null;
    if (declaresHoverFooter) {
      footerEl = document.createElement('div');
      footerEl.style.cssText = `text-align:center; font-size:13px; font-style:italic; color:${isDarkMode ? '#888' : '#767676'}; padding:4px 0 8px; font-family:system-ui,-apple-system,sans-serif;`;
      footerEl.textContent = 'Hover any section for line details';
      container.appendChild(footerEl);
    }

    const renderDiv = document.createElement('div');
    // (D-276) overflow:visible, not hidden — a hidden wrapper HARD-CLIPS any
    // content whose authored aspect exceeds the container aspect (radial/tall/
    // wide specs lost their extremities). With preserveAspectRatio 'xMidYMid
    // meet' the SVG already letterboxes to fit the width; letting it overflow
    // the wrapper (rather than being clipped by it) is what makes the fit
    // aspect-preserving instead of destructive.
    renderDiv.style.cssText = 'width:100%; max-width:100%; overflow:visible; box-sizing:border-box;';
    container.appendChild(renderDiv);

    // --- Strip title/legend/footer chrome marks ONLY for the LEGACY sunburst ---
    // (Issue 15 / D-278) The chrome-strip fires ONLY on a genuine sunburst
    // signature (a data-bound arc PLUS a partition/stratify hierarchy transform).
    // A plain pie/donut — same data-bound arc, but no hierarchy transform — is
    // NOT stripped, so its static centre-total text mark and any group-mark
    // legend survive. Every non-sunburst spec keeps its full scenegraph.
    if (vegaSpec.marks && Array.isArray(vegaSpec.marks) && isLegacySunburstSpec(vegaSpec)) {
      vegaSpec.marks = filterVegaChromeMarks(vegaSpec.marks);
    }

    // --- Strip signals that drove the removed footer text ---
    if (vegaSpec.signals && Array.isArray(vegaSpec.signals)) {
      // Keep signals but we'll use them for the HTML footer via the Vega view API
    }

    // (D-286) Dark branch injects a readable default text-mark fill so raw
    // {type:'text'} annotation marks (which vega-embed's 'dark' theme never
    // restyles) are visible on the dark panel instead of default-black 1.66:1.
    // (D-229) Compile a Vega-Lite body in Vega-Lite mode; every other spec
    // keeps the Vega runtime path unchanged.
    const embedOptions: EmbedOptions = buildVegaEmbedOptions(
      isDarkMode,
      vlBody ? 'vega-lite' : 'vega',
    );

    const result = await Promise.race([
      vegaEmbed(renderDiv, restrictEmbedUsermeta(vegaSpec), embedOptions),
      new Promise<never>((_, reject) =>
        setTimeout(() => reject(new Error('Vega render timeout after 15 seconds')), 15000),
      ),
    ]);

    // Store view reference for cleanup
    (container as any)._vegaView = result.view;

    // (D-274) Route errors raised by the RUNNING view (dataflow / async
    // reactive re-runs) into the same error placeholder the setup path uses.
    // render()'s outer try/catch only wraps the awaited embed + synchronous
    // setup; a rejection raised later by the view (e.g. an unresolved scheme
    // token or a transform TypeError) is NOT on that path, so without this
    // listener it escapes entirely — the harness sees the earlier successful
    // embed and reports a SUCCESSFUL render while the user gets an empty panel.
    try {
      if (result.view && typeof result.view.addEventListener === 'function') {
        result.view.addEventListener('error', (evtErr: unknown) => {
          renderVegaErrorPlaceholder(container, evtErr, isDarkMode);
        });
      }
    } catch { /* view error API varies by Vega version; never fail the render */ }

    // Wire up hover signal to HTML footer
    try {
      if (footerEl) {
        result.view.addSignalListener('hoveredMove', (_name: string, value: any) => {
          if (footerEl) footerEl.textContent = value || 'Hover any section for line details';
        });
      }
    } catch { /* signal may not exist in all specs */ }

    // Populate legend from data analysis
    const dataValues = vegaSpec.data?.[0]?.values || [];
    const hasTraps = dataValues.some((d: any) => d.trap);
    const hasGambits = dataValues.some((d: any) => d.gambit);
    const hasAdv = dataValues.some((d: any) => d.adv !== undefined);
    if (hasTraps || hasGambits || hasAdv) {
      const items: string[] = [];
      if (hasAdv) {
        items.push(`<span style="display:inline-block;width:14px;height:14px;background:hsl(145,75%,42%);border-radius:3px;vertical-align:middle;margin-right:6px"></span> ✅ White winning`);
        items.push(`<span style="display:inline-block;width:14px;height:14px;background:hsl(145,25%,22%);border-radius:3px;vertical-align:middle;margin-right:6px"></span> Equal position`);
      }
      if (hasGambits) {
        items.push(`<span style="display:inline-block;width:14px;height:14px;background:hsl(215,65%,42%);border-radius:3px;vertical-align:middle;margin-right:6px"></span> ⚔ White gambit`);
      }
      if (hasTraps) {
        items.push(`<span style="display:inline-block;width:14px;height:14px;background:hsl(0,65%,40%);border-radius:3px;vertical-align:middle;margin-right:6px"></span> 🪤 Black's mistake`);
      }
      legendEl.innerHTML = items.join('<br>');
    }

    // (D-277) Re-tick the view at the DELIVERED size for an intrinsically
    // un-scalable authored canvas (extremely wide/large or tiny). Uniform
    // geometry scaling would otherwise shrink type to 1-4px (w2-07 2400px,
    // w2-10 3600px) or magnify label collisions ~18x (w2-09 70x45). Keys on the
    // AUTHORED spec dims (persist across the repeated postRenderSizing runs);
    // no-op — hence no regression — for normal-sized specs. Re-running the view
    // makes Vega re-tick / re-lay text at real pixel size, aspect preserved.
    const authoredSpecW = typeof vegaSpec.width === 'number' ? vegaSpec.width : 0;
    const authoredSpecH = typeof vegaSpec.height === 'number' ? vegaSpec.height : 0;
    // (D-267 regression fix) The dims postRenderSizing/resolveVegaViewBox must
    // compare the rendered bbox against. For a NORMAL spec this stays the
    // authored canvas (so the D-283 world-flood clip still fires). But once we
    // RE-TICK an intrinsically un-scalable canvas below, the scenegraph is
    // legitimately laid out at the RE-TICK size, not the authored size — and a
    // tiny (w2-09 70×45) or ultra-tall (w2-08 110×1600) authored canvas would
    // otherwise make resolveVegaViewBox see the re-ticked bbox as a >3x "flood"
    // of the authored viewport and CLIP the good chart back down to a sliver.
    // (That clip landed after D-267 was first verified — it is the regression.)
    // Track the effective sizing base so the flood test compares like with like.
    let sizingBaseW = authoredSpecW;
    let sizingBaseH = authoredSpecH;
    try {
      const containerW0 = container.getBoundingClientRect().width || 0;
      const retick = computeReTickDimensions(authoredSpecW, authoredSpecH, containerW0);
      if (retick && result.view && typeof result.view.width === 'function') {
        result.view.width(retick.width).height(retick.height);
        if (typeof result.view.runAsync === 'function') await result.view.runAsync();
        else if (typeof result.view.run === 'function') result.view.run();
        // The content now lives at the re-tick size; measure the flood against it.
        sizingBaseW = retick.width;
        sizingBaseH = retick.height;
      }
    } catch { /* re-tick is best-effort; never break a render */ }

    // --- Post-render sizing: make SVG responsive and expand parents ---
    const postRenderSizing = () => {
      const svg = renderDiv.querySelector('svg');
      const vegaEmbedEl = renderDiv.querySelector('.vega-embed') as HTMLElement;
      if (!svg) return;

      // Use getBBox() to measure the ACTUAL rendered content including
      // rotated text labels that overflow the declared viewBox.
      let svgW = 0, svgH = 0, bboxX = 0, bboxY = 0;
      try {
        const bbox = (svg as unknown as SVGGraphicsElement).getBBox();
        svgW = bbox.width;
        svgH = bbox.height;
        bboxX = bbox.x;
        bboxY = bbox.y;
      } catch {
        // getBBox can fail if SVG isn't rendered yet; fall back to viewBox
        const viewBox = svg.getAttribute('viewBox');
        if (viewBox) {
          const parts = viewBox.split(/[\s,]+/).map(Number);
          svgW = parts[2] || 0;
          svgH = parts[3] || 0;
        }
      }
      if (!svgH) svgH = parseFloat(svg.getAttribute('height') || '0');
      if (!svgW) svgW = parseFloat(svg.getAttribute('width') || '0');

      // (D-283) Resolve the viewBox. Normally the full getBBox extent (so
      // rotated labels that overflow a LITTLE are not clipped — D-276). But a
      // geographic spec (mercator + world graticule) overflows the authored
      // canvas by many multiples; getBBox would then shrink the intended
      // regional map to a few percent. When the content floods far beyond the
      // authored viewport, honour the authored viewport and CLIP the spill.
      // (D-267 regression fix) Compare the bbox against the EFFECTIVE sizing
      // base (re-tick dims when we re-ticked, else the authored canvas), so a
      // legitimately re-laid-out tiny/tall canvas is not mistaken for a flood.
      const vb = resolveVegaViewBox(sizingBaseW, sizingBaseH, bboxX, bboxY, svgW, svgH);
      const usedW = vb.w, usedH = vb.h;

      // Set viewBox so ALL content is visible (or, for a flood, the authored
      // viewport), then make the SVG scale responsively within its container.
      svg.setAttribute('viewBox', `${vb.x} ${vb.y} ${vb.w} ${vb.h}`);
      svg.removeAttribute('width');
      svg.removeAttribute('height');
      // (D-505) Size the SVG to an EXPLICIT container-width in px rather than
      // `width:'100%'`. The percentage resolves against vega-embed's
      // `display:inline-block` `.vega-embed` wrapper, which shrink-wraps to the
      // SVG's own viewBox width — a cycle that collapses a square/tall native
      // spec (donut/sunburst/pack/force) back to its native corner size while a
      // landscape spec happened to fill. A definite px width makes the wrapper
      // grow to the SVG instead. No-op for specs that already fill: the value
      // equals the container width `100%` was meant to resolve to, and the
      // height equals `containerWidth × aspect` that `height:'auto'` produced.
      const fillContainerW = container.getBoundingClientRect().width || 0;
      const fill = computeVegaFillSize(fillContainerW, vb.w, vb.h);
      if (fill) {
        svg.style.maxWidth = 'none';
        svg.style.width = `${fill.width}px`;
        svg.style.height = `${fill.height}px`;
      } else {
        svg.style.width = '100%';
        svg.style.height = 'auto';
      }
      svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');
      svg.style.display = 'block';
      // (D-276) overflow:visible for the normal path — 'xMidYMid meet' already
      // letterboxes the scenegraph to fit, so edge content must be shown, never
      // sliced. (D-283) but for a world-scale FLOOD we clip to the authored
      // canvas so the spill does not paint over the whole panel.
      svg.style.overflow = vb.clip ? 'hidden' : 'visible';

      // Size the container to the actual content aspect ratio (using real bbox).
      // Height tracks the intrinsic bbox aspect so the reserved box MATCHES what
      // 'meet' scales the SVG to (containerW × aspect) — i.e. the container is
      // fitted to the aspect-preserved SVG, it does not force a mismatched box
      // that would then clip. Guard a degenerate/zero bbox so we never collapse.
      const containerW = container.getBoundingClientRect().width || usedW;
      const aspect = (usedW > 0 && usedH > 0) ? usedH / usedW : 1;
      const neededH = Math.ceil(containerW * aspect) + 40;

      renderDiv.style.height = `${neededH}px`;
      container.style.minHeight = `${neededH}px`;
      if (vegaEmbedEl) {
        vegaEmbedEl.style.width = '100%';
        vegaEmbedEl.style.height = `${neededH}px`;
        // (D-276) visible for the normal path; (D-283) clipped for a flood.
        vegaEmbedEl.style.overflow = vb.clip ? 'hidden' : 'visible';
      }

      // Walk up parent chain and expand any constraining containers
      let parent = container.parentElement;
      let levelsWalked = 0;
      while (parent && levelsWalked < 5) {
        levelsWalked++;
        if (parent.classList.contains('d3-container') || parent.hasAttribute('data-visualization-type')) {
          const parentH = parent.getBoundingClientRect().height;
          if (parentH < neededH + 20) {
            (parent as HTMLElement).style.height = 'auto';
            (parent as HTMLElement).style.minHeight = `${neededH + 20}px`;
            (parent as HTMLElement).style.maxHeight = 'none';
            (parent as HTMLElement).style.overflow = 'visible';
          }
        }
        parent = parent.parentElement;
      }
    };

    // Run sizing immediately and again after a short delay for late-layout cases
    postRenderSizing();
    setTimeout(postRenderSizing, 150);
    setTimeout(() => {
      postRenderSizing();
      // Signal completion after sizing is stable
      container.dispatchEvent(
        new CustomEvent('vega-render-complete', { detail: { success: true } }),
      );
    }, 300);

    // Also observe resize to keep sizing correct on window changes
    const resizeObserver = new ResizeObserver(() => postRenderSizing());
    resizeObserver.observe(container);
    // Store for cleanup by D3Renderer
    (container as any)._vegaResizeObserver = resizeObserver;

    // --- Action buttons (Open / Save / Source) ---
    const actions = document.createElement('div');
    actions.className = 'diagram-actions';
    actions.style.cssText =
      'position:absolute; top:-4px; right:8px; z-index:1000; opacity:0; transition:opacity 0.2s;';
    container.style.position = 'relative';

    const mkBtn = (label: string, cls: string): HTMLButtonElement => {
      const b = document.createElement('button');
      b.innerHTML = label;
      b.className = `diagram-action-button ${cls}`;
      return b;
    };

    // Open in popout
    const openBtn = mkBtn('↗️ Open', 'vega-open-button');
    openBtn.onclick = () => {
      const svg = container.querySelector('svg');
      if (!svg) return;
      const svgData = new XMLSerializer().serializeToString(svg);
      const html = `<!DOCTYPE html><html><head><meta charset="UTF-8"><title>Vega Visualization</title>
<style>body{margin:0;display:flex;flex-direction:column;height:100vh;background:${isDarkMode ? '#212529' : '#f8f9fa'};font-family:system-ui}
.toolbar{background:${isDarkMode ? '#343a40' : '#f1f3f5'};border-bottom:1px solid ${isDarkMode ? '#495057' : '#dee2e6'};padding:8px;display:flex;justify-content:space-between}
.toolbar button{background:#4361ee;color:#fff;border:none;border-radius:4px;padding:6px 12px;cursor:pointer;margin-right:8px}
.container{flex:1;display:flex;justify-content:center;align-items:center;overflow:auto;padding:20px}
svg{max-width:100%;max-height:100%;height:auto;width:auto}</style></head>
<body><div class="toolbar"><div><button onclick="zoomIn()">Zoom In</button><button onclick="zoomOut()">Zoom Out</button><button onclick="resetZoom()">Reset</button></div>
<div><button onclick="downloadSvg()">Download SVG</button></div></div>
<div class="container">${svgData}</div>
<script>${getZoomScript()}
function downloadSvg(){const s=new XMLSerializer().serializeToString(document.querySelector('svg'));const b=new Blob([s],{type:'image/svg+xml'});const u=URL.createObjectURL(b);const a=document.createElement('a');a.href=u;a.download='vega-${Date.now()}.svg';a.click();setTimeout(()=>URL.revokeObjectURL(u),1000)}
</script></body></html>`;
      const blob = new Blob([html], { type: 'text/html' });
      const url = URL.createObjectURL(blob);
      const w = window.open(url, 'VegaVis', 'width=900,height=700,resizable=yes,scrollbars=yes');
      if (w) w.focus();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    };
    actions.appendChild(openBtn);

    // Save SVG
    const saveBtn = mkBtn('💾 Save', 'vega-save-button');
    saveBtn.onclick = () => {
      const svg = container.querySelector('svg');
      if (!svg) return;
      const data = new XMLSerializer().serializeToString(svg);
      const blob = new Blob([`<?xml version="1.0" encoding="UTF-8"?>\n${data}`], { type: 'image/svg+xml' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `vega-visualization-${Date.now()}.svg`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
    actions.appendChild(saveBtn);

    // View source
    const srcBtn = mkBtn('📝 Source', 'vega-source-button');
    let showingSrc = false;
    srcBtn.onclick = () => {
      showingSrc = !showingSrc;
      srcBtn.innerHTML = showingSrc ? '🎨 View' : '📝 Source';
      if (showingSrc) {
        renderDiv.style.display = 'none';
        const pre = document.createElement('pre');
        pre.className = 'vega-source-view';
        pre.style.cssText = `background:${isDarkMode ? '#1f1f1f' : '#f6f8fa'};padding:16px;border-radius:4px;overflow:auto;max-height:80vh;margin:0;color:${isDarkMode ? '#e6e6e6' : '#24292e'};font-size:13px;line-height:1.45;`;
        pre.textContent = JSON.stringify(vegaSpec, null, 2);
        container.appendChild(pre);
      } else {
        container.querySelector('.vega-source-view')?.remove();
        renderDiv.style.display = '';
      }
    };
    actions.appendChild(srcBtn);

    container.insertBefore(actions, container.firstChild);
    container.addEventListener('mouseenter', () => (actions.style.opacity = '1'));
    container.addEventListener('mouseleave', () => (actions.style.opacity = '0'));
    } catch (err) {
      // Paint a terminal error-placeholder SVG so the harness detects a
      // completed (failed) render in ~1s instead of hanging to the 30s
      // watchdog. Do NOT re-throw: an error propagated out of render() is
      // exactly what caused the silent 30s timeout-no-output for Issue 15.
      const msg = renderVegaErrorPlaceholder(container, err, isDarkMode);
      // eslint-disable-next-line no-console
      console.error('Vega render error (surfaced as placeholder):', msg);
    }
  },
};
