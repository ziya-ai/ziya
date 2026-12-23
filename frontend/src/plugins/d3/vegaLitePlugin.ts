import { type EmbedOptions } from 'vega-embed';
import { D3RenderPlugin } from '../../types/d3';
import { escapeHtml } from '../../utils/htmlSanitize';
import { applyHeightFloor, applySizing, isCompositeSpec, resolveAutosize, resolveSpecWidth } from './vegaSizing';
import { estimateChartWidthPx, fitNarrowConcatCellLegends, legendWidthPx, relocateOverflowingSideLegend, repairTinyLegendLabelLimits } from './vegaLegendPlacement';
import { fixUnparsedDateFormatting } from './vegaDateExpr';
import { fixTemporalZoneMismatch } from './vegaTemporalZone';
import { slantTopEdgeLabels } from './vegaEdgeLabels';
import { type LogScaleFilters, NO_LOG_SCALE_FILTERS, logScaleFiltersAt, logScaleRowKept } from './vegaLogScaleGuards';
import {
  MAX_AXIS_LABEL_LIMIT,
  applySharedAxisDefaults,
  axisLabelLimitCap,
  deduplicateLegendDomains,
  sinkSecondaryChannels,
  synthesizeColorLegend,
  transposeLongLabelBarChart,
} from './vegaLayerDefaults';
import { computeTextOverflow, growPadding } from './vegaTextOverflow';
import { applyDefaultChartFont, computeLegendLabelLimitPx, resolveAuthoredLegendFit, titleWrapWidthPx, unmeasuredPaneWidthPx, wrapSpecTitles, VEGA_DEFAULT_LEGEND_LABEL_LIMIT } from './vegaTextFit';
import { hoistFacetColumns, sinkFacetCellSize, isFacetedSpec } from './vegaFacetLayout';
import { applyFacetCellWidth, calibrateFacetView } from './vegaFacetFit';
import { isDiagramDefinitionComplete } from '../../utils/diagramUtils';
import { lightChartSurface } from './chartTheme';
import { RENDERER_ENVELOPE_KEYS } from '../../utils/pluginDimensions';
import { extractDefinitionFromYAML } from '../../utils/diagramUtils';
import { resolveDatasetRefs } from './datasetRefs';
import { collectDeclaredParamNames, dropDanglingParamConditions, neutralizeFacetedSelectionParams } from './vegaLiteParamGuard';
import {
  tolerantParseVegaSpec,
  hoistMarkEncoding,
  validateColorSchemes,
  normalizeBareArrayData,
  inferEncodingTypes,
  reconcileThemeColors,
  enhanceArcChartsWithTextLabels,
  resolveConcatScaleConflicts,
  sanitizeResolveScale,
  absorbFacetParentFilters,
  applyCategoricalPaletteFix,
  liftLowOpacityLightCategorical,
  sanitizeThemeTokens,
  fixBogusColorNameValues,
  restrictEmbedUsermeta,
} from './vegaRecovery';

// SSRF hardening (PenPal #83, CWE-918). A Vega-Lite spec's `data.url`
// makes Vega's default loader issue an HTTP fetch. This plugin also drives
// the SERVER-SIDE headless-Chromium renderer (app/services/diagram_renderer.py
// via the /render harness), which then screenshots the result back to the
// LLM — so a prompt-injected spec (`{"data":{"url":"http://localhost:PORT/
// api/debug/mcp-state"},"mark":"text"}`) turns the renderer into a read-only
// window onto any loopback endpoint (conversation history, file tree, MCP
// state), since CORS allows all loopback origins and the harness itself runs
// at localhost:PORT. The renderer works EXCLUSIVELY with inline data (no
// first-party spec uses data.url), so the loader below refuses every fetch
// outright. This is deliberately stronger than a same-origin allowlist: the
// exfil target is same-origin with the harness, so a host/port check would
// not stop it.
let _restrictedVegaLoaderPromise: Promise<any> | null = null;

async function getRestrictedVegaLoader(): Promise<any> {
  if (_restrictedVegaLoaderPromise === null) {
    _restrictedVegaLoaderPromise = (async () => {
      const vega: any = await import('vega');
      const loader = vega.loader();
      const blocked = (uri: string) => {
        const msg = `Vega loader: external data fetch blocked (data.url is not permitted): ${uri}`;
        console.warn(msg);
        return Promise.reject(new Error(msg));
      };
      // Refuse both the network load and the URL-sanitize step Vega runs
      // before loading, so no data.url (same-origin or not) is ever fetched.
      loader.load = (uri: string) => blocked(uri);
      loader.sanitize = (uri: string) => blocked(uri);
      return loader;
    })().catch((e) => {
      // If vega fails to import, fall back to null; embedOptions omits the
      // loader and Vega uses its default — but data.url is still stripped at
      // preprocess time (see stripExternalDataUrls), so no fetch occurs.
      console.warn('Could not build restricted Vega loader:', e);
      _restrictedVegaLoaderPromise = null;
      return null;
    });
  }
  return _restrictedVegaLoaderPromise;
}

export interface VegaLiteSpec {
  type: 'vega-lite';
  isStreaming?: boolean;
  isMarkdownBlockClosed?: boolean;
  forceRender?: boolean;
  definition?: string;
  spec?: any; // The actual Vega-Lite specification
  $schema?: string;
  data?: any;
  mark?: any;
  encoding?: any;
  width?: number | string;
  height?: number;
  // Width of the LIVE container D3Renderer will attach this render into.
  // The plugin renders into a detached div, so this is the only pre-render
  // knowledge of the eventual width; width-dependent caps use it as a hint.
  containerWidth?: number;
  [key: string]: any; // Allow other Vega-Lite properties
}

// Type guard to check if a spec is for Vega-Lite
const isVegaLiteSpec = (spec: any): spec is VegaLiteSpec => {
  if (typeof spec === 'string') {
    try {
      const parsed = JSON.parse(spec);
      return isVegaLiteObject(parsed);
    } catch {
      return false;
    }
  }

  return isVegaLiteObject(spec);
};

// Helper to check if an object is a Vega-Lite specification
const isVegaLiteObject = (obj: any): boolean => {
  return (
    typeof obj === 'object' &&
    obj !== null &&
    // Explicitly reject other known diagram types to prevent mis-identification
    (!obj.type || !['mermaid', 'graphviz', 'network', 'd2', 'joint'].includes(obj.type)) &&
    (
      obj.type === 'vega-lite' ||
      (obj.$schema && typeof obj.$schema === 'string' && obj.$schema.includes('vega-lite')) ||
      // Vega v5 native specs — routed to vega-embed which handles them directly
      (obj.$schema && typeof obj.$schema === 'string' && obj.$schema.includes('/vega/') && !obj.$schema.includes('/vega-lite/')) ||
      (Array.isArray(obj.marks) && (Array.isArray(obj.data) || Array.isArray(obj.signals))) ||
      (obj.mark && (obj.encoding || obj.data)) ||
      (obj.layer && Array.isArray(obj.layer)) ||
      (obj.vconcat && Array.isArray(obj.vconcat)) ||
      (obj.hconcat && Array.isArray(obj.hconcat)) ||
      (obj.facet && obj.spec)
    )
  );
};

// A Vega-Lite spec may carry its data at the top level, in datasets, in
// individual layers, or inside any sub-view of a composition
// (vconcat / hconcat / concat / facet / repeat).  Walk the tree and return
// true if *anywhere* in the spec there is a data source.
const hasVegaLiteDataAnywhere = (node: any): boolean => {
  if (!node || typeof node !== 'object') return false;
  if (node.data || node.datasets) return true;
  if (Array.isArray(node.layer) && node.layer.some(hasVegaLiteDataAnywhere)) return true;
  if (Array.isArray(node.vconcat) && node.vconcat.some(hasVegaLiteDataAnywhere)) return true;
  if (Array.isArray(node.hconcat) && node.hconcat.some(hasVegaLiteDataAnywhere)) return true;
  if (Array.isArray(node.concat) && node.concat.some(hasVegaLiteDataAnywhere)) return true;
  if (node.spec && hasVegaLiteDataAnywhere(node.spec)) return true;
  return false;
};

// Vega-Lite properties on which `null` is a MEANINGFUL value, not an absent
// one. On these keys `null` means "explicitly disable this", and deleting it
// is not a no-op — it re-enables the thing the author turned off, using
// Vega-Lite's default. The visible symptom is a chart that grows labels the
// author suppressed: `title: null` on an encoding falls back to the field
// name, so an intentionally unlabelled axis reappears as "step" and an
// unlabelled legend reappears as "k".
//
// Nulls on any OTHER key are treated as model noise and dropped, because a
// stray `"field": null` or `"data": null` aborts the Vega view build with an
// error far removed from its cause. That asymmetry is the whole point of
// this function; it is not a blanket null filter.
export const NULLABLE_VEGA_KEYS = new Set([
  'title',    // hide axis / legend / header / view title
  'axis',     // hide the axis entirely
  'legend',   // hide the legend entirely
  'scale',    // identity mapping (values used verbatim)
  'stack',    // disable stacking
  'sort',     // disable sorting
  'tooltip',  // disable tooltips
  'header',   // hide facet header
  'value',    // e.g. fill: {value: null} for no fill
  'labels',
  'ticks',
  'grid',
]);

/**
 * Strip `undefined` (never valid in a serialized spec) and strip `null`
 * EXCEPT on the keys listed in NULLABLE_VEGA_KEYS, where null carries
 * semantics. `key` is the property name `obj` was reached under, which is
 * how the exception is scoped; it is undefined at the root.
 */
export function sanitizeSpec(obj: any, key?: string): any {
  if (obj === null) {
    return typeof key === 'string' && NULLABLE_VEGA_KEYS.has(key)
      ? null
      : undefined;
  }
  if (obj === undefined) {
    return undefined;
  }
  if (Array.isArray(obj)) {
    // Deliberately does not forward `key`: a null ELEMENT of an array is
    // noise even under a nullable key, and passing sanitizeSpec directly to
    // map would forward the array index as `key`.
    return obj.map((v: any) => sanitizeSpec(v)).filter(v => v !== undefined);
  }
  if (typeof obj === 'object') {
    const newObj: any = {};
    for (const k in obj) {
      if (Object.prototype.hasOwnProperty.call(obj, k)) {
        const value = sanitizeSpec(obj[k], k);
        if (value !== undefined) {
          newObj[k] = value;
        }
      }
    }
    return newObj;
  }
  return obj;
}

// d3-format (used internally by Vega) only accepts `$` as its currency
// placeholder. A literal symbol such as `£`, `€`, `¥` or `₹` in a format
// string (e.g. "£,.0f") throws `invalid format: £,.0f`, which aborts the
// Vega view build and surfaces downstream as the misleading
// "Cannot read properties of undefined (reading 'marktype')" error.
//
// This walks the spec, rewrites the first-seen non-`$` currency symbol to
// `$` in every `format` string, and returns that symbol so the caller can
// install a matching d3 formatLocale (preserving the intended glyph in the
// rendered output). Only string `format` values on objects that are NOT
// declared as time/date formats are rewritten.
export const CURRENCY_SYMBOL_RE = /[£€¥₹₩₪₫฿]/;
export const rewriteCurrencyFormats = (node: any): string | null => {
  let detected: string | null = null;
  const walk = (obj: any): void => {
    if (!obj || typeof obj !== 'object') return;
    if (Array.isArray(obj)) {
      obj.forEach(walk);
      return;
    }
    if (typeof obj.format === 'string' && obj.formatType !== 'time' &&
        obj.formatType !== 'utc') {
      const m = obj.format.match(CURRENCY_SYMBOL_RE);
      if (m) {
        const symbol = m[0];
        if (!detected) detected = symbol;
        // Replace the detected symbol with the d3 currency placeholder.
        obj.format = obj.format.split(symbol).join('$');
      }
    }
    for (const key in obj) {
      if (Object.prototype.hasOwnProperty.call(obj, key)) {
        walk(obj[key]);
      }
    }
  };
  walk(node);
  return detected;
};

// Build a complete en-US-style d3 format locale whose currency prefix is the
// supplied symbol, so "$,.0f" renders as e.g. "£19,790".
export const buildCurrencyLocale = (symbol: string): Record<string, unknown> => ({
  decimal: '.',
  thousands: ',',
  grouping: [3],
  currency: [symbol, ''],
});

// ── G-53 / D-264: stale Vega-Lite $schema upgrade ──────────────────────────
// A model frequently declares an old Vega-Lite schema URL (v1..v4) while using
// syntax that only compiles under v5 (e.g. mark.cornerRadiusEnd, encoding-level
// title, legend orient). vega-embed selects the compiler by the $schema
// version, so the v5-only features are silently dropped. Upgrade any *stale
// Vega-Lite* schema to v5. Non-lite Vega schemas ('/vega/vN') and already-v5
// schemas are left untouched, so this never changes a spec that was correct.
export function upgradeStaleVegaLiteSchema(schema: unknown): string | null {
  if (typeof schema !== 'string') return null;
  if (!schema.includes('vega-lite')) return null; // leave Vega (non-lite) / unknown alone
  const m = schema.match(/vega-lite\/v(\d+)/);
  if (!m) return null;
  const major = parseInt(m[1], 10);
  if (Number.isFinite(major) && major < 5) {
    return 'https://vega.github.io/schema/vega-lite/v5.json';
  }
  return null;
}

// ── G-53 / D-266: high-cardinality legend cardinality estimate ─────────────
// The legend-layout optimiser counts distinct values from data.values. For
// generated data (data.sequence) or transform-derived colour fields the field
// is absent from the raw rows, so the count is 0, the wrapping/symbolLimit
// override never fires, and Vega's default legend symbolLimit (30) silently
// truncates the legend. This estimates the cardinality when a direct distinct
// count is unavailable: an upper bound from the sequence length or row count.
export function estimateLegendCardinality(data: any, fieldName?: string): number {
  if (!data || typeof data !== 'object') return 0;
  const vals = (data as any).values;
  if (Array.isArray(vals) && vals.length) {
    if (fieldName) {
      const s = new Set<any>();
      for (const row of vals) {
        if (row && row[fieldName] !== undefined && row[fieldName] !== null) s.add(row[fieldName]);
      }
      if (s.size) return s.size;
    }
    // field not present in raw rows (transform-derived): row count is the upper bound
    return vals.length;
  }
  const seq = (data as any).sequence;
  if (seq && typeof seq.start === 'number' && typeof seq.stop === 'number') {
    const step = typeof seq.step === 'number' && seq.step !== 0 ? seq.step : 1;
    const n = Math.ceil((seq.stop - seq.start) / step);
    return n > 0 ? n : 0;
  }
  return 0;
}

// Vega's built-in default symbol legend cap. Legends above this are silently
// truncated unless symbolLimit is overridden.
export const VEGA_DEFAULT_SYMBOL_LIMIT = 30;

// ── D-313: legend labelLimit that preserves distinguishing characters ───────
// Vega truncates legend labels from the TAIL with an ellipsis. When entries
// share a long prefix and differ only in a suffix (e.g. "category-name-00" ..
// "category-name-49"), a tight labelLimit clips exactly the distinguishing
// digits, so many distinct series collapse to one identical visible label
// ("category-name-…"). The colour encoding then stops being injective — the
// legend can no longer say which series is which. This computes a labelLimit
// (in px) wide enough to show past the longest common prefix; when the concrete
// label strings are not known (generated/transform-derived data) it falls back
// to a generous default rather than the old collision-prone 80px.
export const LEGEND_LABEL_CHAR_PX = 6;             // ~char advance at legend fontSize
export const LEGEND_LABEL_LIMIT_MAX_PX = 260;      // ceiling so labels never run away
export const LEGEND_LABEL_LIMIT_FALLBACK_PX = 160; // used when label strings unknown

export function longestCommonPrefixLen(strings: string[]): number {
  if (!strings || strings.length === 0) return 0;
  let prefix = strings[0];
  for (let i = 1; i < strings.length && prefix.length > 0; i++) {
    const s = strings[i];
    let j = 0;
    const max = Math.min(prefix.length, s.length);
    while (j < max && prefix[j] === s[j]) j++;
    prefix = prefix.slice(0, j);
  }
  return prefix.length;
}

export function computeLegendLabelLimit(
  values: Array<string | number | null | undefined>,
  fallbackPx: number = LEGEND_LABEL_LIMIT_FALLBACK_PX,
): number {
  const strs = Array.from(new Set(
    (values || [])
      .filter((v) => v !== null && v !== undefined)
      .map((v) => String(v)),
  ));
  // < 2 distinct labels: nothing to disambiguate, but still avoid the old tight
  // 80px clip — use the generous fallback so prefixed labels are not truncated.
  if (strs.length < 2) return fallbackPx;
  const prefix = longestCommonPrefixLen(strs);
  const maxLen = strs.reduce((m, s) => Math.max(m, s.length), 0);
  // Must show the shared prefix PLUS enough diverging characters to tell the
  // entries apart; a few chars past the divergence point is sufficient.
  const needChars = Math.min(maxLen, prefix + 6);
  const px = Math.ceil(needChars * LEGEND_LABEL_CHAR_PX);
  return Math.min(Math.max(px, fallbackPx), LEGEND_LABEL_LIMIT_MAX_PX);
}

// ── D-262: declutter dense text-mark layers (overplot with no collision pass) ─
// A text-mark layer emits one label per datum at full opacity with no built-in
// collision avoidance, so at high count (~150 labels over 150 points) labels in
// dense regions overprint into unreadable composites, and adding data only
// worsens it. Vega/Vega-Lite has no static text-mark declutter, so this injects
// a graceful fallback: keep every Nth label (a uniform sample) via a window
// row_number + filter, where N is chosen so the surviving labels fit a readable
// density. The point/data marks are untouched — every datum is still plotted;
// only the LABELS are thinned, which is the standard dashboard behaviour when
// labels would otherwise collide. Returns the number of layers decluttered.
export const TEXT_MARK_DECLUTTER_MIN = 60; // below this, overplot is tolerable
export const TEXT_MARK_DECLUTTER_IDX = '__declutterIdx';

export function computeTextMarkReadableCap(height?: number): number {
  const h = typeof height === 'number' && height > 0 ? height : 400;
  // ~one label per 12px of height, clamped to a sane band.
  return Math.max(20, Math.min(60, Math.round(h / 12)));
}

function isDataLabelTextMark(node: any): boolean {
  const t = node?.mark?.type ?? node?.mark;
  if (t !== 'text') return false;
  // Only thin marks that label DATA (a text field), never fixed annotations
  // (mark text bound to a constant datum/value).
  return !!node?.encoding?.text?.field;
}

function alreadyDecluttered(node: any): boolean {
  return Array.isArray(node?.transform) && node.transform.some(
    (t: any) => Array.isArray(t?.window) && t.window.some(
      (w: any) => w?.as === TEXT_MARK_DECLUTTER_IDX,
    ),
  );
}

// D-262 / D-501: resolve the quantitative POSITION fields the text mark is
// plotted at, from the layer's own x/y encoding or the shared top-level one.
// Only a plain field reference (no aggregate/bin) is usable as a datum property
// in a declutter transform; returns null for either axis when it is not a bare
// field, in which case the caller falls back to the index-stride sample.
function resolvePositionFields(node: any, sharedEnc: any): { x: string; y: string } | null {
  const pick = (channel: any): string | null => {
    if (!channel || typeof channel !== 'object') return null;
    if (channel.aggregate || channel.bin) return null;
    return typeof channel.field === 'string' && channel.field.length > 0 ? channel.field : null;
  };
  const enc = node?.encoding && typeof node.encoding === 'object' ? node.encoding : {};
  const xf = pick(enc.x) ?? pick(sharedEnc?.x);
  const yf = pick(enc.y) ?? pick(sharedEnc?.y);
  if (!xf || !yf) return null;
  return { x: xf, y: yf };
}

// D-501: build a COLLISION-based declutter. The old policy kept every Nth label
// by row_number (a uniform sample over datum INDEX, blind to where labels
// actually land), so isolated points lost their label while clustered ones kept
// overlapping. Instead, partition the plot into a `side`×`side` grid over the
// observed x/y range and keep the FIRST label to fall in each cell — one label
// per cell means no two survivors sit in the same grid square, so overlap is
// bounded by cell size while every occupied region keeps a representative label.
// The grid is derived purely from data values available post-transform
// (joinaggregate min/max + a bucket calculate), so it needs no rendered
// geometry. `side` is ~sqrt(cap) so the survivor count tracks the same readable
// density the index policy targeted.
const TEXT_MARK_DECLUTTER_CX = '__declutterCx';
const TEXT_MARK_DECLUTTER_CY = '__declutterCy';

function buildGridDeclutterTransforms(xField: string, yField: string, cap: number): any[] {
  const side = Math.max(4, Math.round(Math.sqrt(cap)));
  const xmin = '__declutterXmin', xmax = '__declutterXmax';
  const ymin = '__declutterYmin', ymax = '__declutterYmax';
  const dx = (f: string) => `datum[${JSON.stringify(f)}]`;
  // min(side-1, floor(norm*side)) clamps the datum sitting exactly at the max
  // edge (norm===1) back into the last cell rather than an out-of-range bucket.
  return [
    { joinaggregate: [
      { op: 'min', field: xField, as: xmin }, { op: 'max', field: xField, as: xmax },
      { op: 'min', field: yField, as: ymin }, { op: 'max', field: yField, as: ymax },
    ] },
    { calculate: `min(${side - 1}, floor((${dx(xField)}-datum.${xmin})/max(1e-9,datum.${xmax}-datum.${xmin})*${side}))`, as: TEXT_MARK_DECLUTTER_CX },
    { calculate: `min(${side - 1}, floor((${dx(yField)}-datum.${ymin})/max(1e-9,datum.${ymax}-datum.${ymin})*${side}))`, as: TEXT_MARK_DECLUTTER_CY },
    { window: [{ op: 'row_number', as: TEXT_MARK_DECLUTTER_IDX }], groupby: [TEXT_MARK_DECLUTTER_CX, TEXT_MARK_DECLUTTER_CY] },
    { filter: `datum.${TEXT_MARK_DECLUTTER_IDX} === 1` },
  ];
}

function applyDeclutterToNode(node: any, dataObj: any, cap: number, sharedEnc?: any): boolean {
  if (!isDataLabelTextMark(node) || alreadyDecluttered(node)) return false;
  const count = estimateLegendCardinality(dataObj) || 0;
  if (count <= TEXT_MARK_DECLUTTER_MIN || count <= cap) return false;
  const transforms = Array.isArray(node.transform) ? node.transform : [];
  const pos = resolvePositionFields(node, sharedEnc);
  if (pos) {
    // Position-aware, collision-based grid cull (preferred).
    node.transform = transforms.concat(buildGridDeclutterTransforms(pos.x, pos.y, cap));
    return true;
  }
  // Fallback: uniform index sample when position fields are not plain fields
  // (aggregated/binned/absent) — better than unbounded overplot.
  const stride = Math.ceil(count / cap);
  if (stride <= 1) return false;
  transforms.push({ window: [{ op: 'row_number', as: TEXT_MARK_DECLUTTER_IDX }] });
  transforms.push({ filter: `(datum.${TEXT_MARK_DECLUTTER_IDX} % ${stride}) === 1` });
  node.transform = transforms;
  return true;
}

export function declutterDenseTextMarks(spec: any): number {
  if (!spec || typeof spec !== 'object') return 0;
  const cap = computeTextMarkReadableCap(spec.height);
  const sharedEnc = spec.encoding && typeof spec.encoding === 'object' ? spec.encoding : {};
  let changed = 0;
  // Top-level single text mark.
  if (spec.mark) {
    if (applyDeclutterToNode(spec, spec.data || {}, cap, sharedEnc)) changed++;
  }
  // Layered text marks (the common data-label-over-points case).
  if (Array.isArray(spec.layer)) {
    for (const layer of spec.layer) {
      const dataObj = layer.data || spec.data || {};
      if (applyDeclutterToNode(layer, dataObj, cap, sharedEnc)) changed++;
    }
  }
  return changed;
}

// ── D-263: redundant colour-legend suppression (author-legend-safe) ─────────
// When the colour field duplicates an axis field the legend is redundant and is
// hidden. But this must NOT fire when the author EXPLICITLY configured a legend
// (an object like {orient:"top"}, or an explicit null/false): that is a
// deliberate request and silently nulling it drops the legend the author asked
// for. Only `legend === undefined` (author said nothing) is suppressed.
// Returns true when the legend was hidden. Mutates encoding.color.
export function hideRedundantColorLegend(encoding: any): boolean {
  if (!encoding || !encoding.color || typeof encoding.color !== 'object') return false;
  const colorField = encoding.color.field;
  if (!colorField) return false;
  const xField = encoding.x?.field;
  const yField = encoding.y?.field;
  if (colorField !== xField && colorField !== yField) return false;
  if (encoding.color.legend === undefined) {
    encoding.color.legend = null;
    return true;
  }
  return false;
}

// ── G-53 / D-269: temporal axis tick-count normalisation ───────────────────
// A temporal x/y axis with no timeUnit/tickCount lets Vega pick nice ticks that
// can be FINER than the data granularity, so multiple ticks format to the same
// label (e.g. "Jan 2024" repeated) while the last period gets no label. When a
// temporal field has only a few distinct values, target that many ticks so the
// axis places roughly one tick per period. Author-set tickCount/values/timeUnit
// and hidden axes (axis:null) are left untouched. Returns the number of axes
// adjusted (for testing). Mutates the spec in place.
export function applyTemporalTickCountFix(spec: any): number {
  if (!spec || typeof spec !== 'object') return 0;
  let changed = 0;
  const topValues = Array.isArray(spec.data?.values) ? spec.data.values : null;
  const fixEncoding = (encoding: any, values: any[] | null) => {
    if (!encoding || !values) return;
    for (const ch of ['x', 'y']) {
      const enc = encoding[ch];
      if (!enc || typeof enc !== 'object') continue;
      if (enc.type !== 'temporal') continue;
      if (enc.timeUnit) continue;              // already bucketed to a period
      if (!enc.field) continue;
      const axis = enc.axis;
      if (axis === null) continue;             // hidden axis, nothing to label
      if (axis && typeof axis === 'object' && (axis.tickCount != null || axis.values != null)) {
        continue;                              // author already controls ticks
      }
      const s = new Set<string>();
      for (const row of values) {
        const v = row?.[enc.field];
        if (v !== undefined && v !== null) s.add(String(v));
      }
      const distinct = s.size;
      // Only intervene for a small number of distinct periods, where Vega's
      // default tick density would exceed the data and produce duplicate labels.
      if (distinct >= 2 && distinct <= 12) {
        enc.axis = { ...(axis && typeof axis === 'object' ? axis : {}), tickCount: distinct };
        changed++;
      }
    }
  };
  fixEncoding(spec.encoding, topValues);
  if (Array.isArray(spec.layer)) {
    for (const layer of spec.layer) {
      const lv = Array.isArray(layer.data?.values) ? layer.data.values : topValues;
      fixEncoding(layer.encoding, lv);
    }
  }
  return changed;
}

// ── Ranged-bar normalisation (x/x2 or y/y2 interval marks) ─────────────────
// Two Vega-Lite semantics models consistently get wrong when they draw an
// interval bar (x = start, x2 = end):
//
//  1. A timeUnit on the primary channel is a BUCKETING transform, not a label
//     format. It moves `x` into Vega-Lite's reference year (2012) while `x2`
//     stays in the data's year, so the shared scale spans a decade and every
//     bar is off-screen or hairline; and it floors sub-unit intervals (a 30-s
//     episode under "hoursminutes" has zero width). The intent is an axis
//     label format, so the timeUnit is translated to `axis.format` (+ a utc
//     scale for utc* units) on EVERY view sharing that channel - a layer that
//     kept the timeUnit would still live in 2012 on the shared scale. Units
//     with no d3 format equivalent (week, quarter, dayofyear) are instead
//     copied to the secondary channel so both ends at least share a year.
//
//  2. Once x2 is set, the bar is ranged on x and `y` becomes a POINT
//     position: without `y2` each bar is a default-thickness sliver at
//     y = value (and vanishes entirely with cornerRadius). A quantitative `y`
//     on an x-ranged bar is "height", so `y2: {datum: 0}` is supplied.
//     Only this orientation is anchored: a y-ranged bar with a quantitative x
//     (a vertical whisker at a numeric position) legitimately wants the
//     sliver, and a log y has no zero.
//
// Returns the number of encodings changed (for testing). Mutates in place.
const TIME_UNIT_FORMATS: Record<string, string> = {
  year: '%Y',
  yearmonth: '%b %Y',
  yearmonthdate: '%Y-%m-%d',
  yearmonthdatehours: '%Y-%m-%d %H',
  yearmonthdatehoursminutes: '%Y-%m-%d %H:%M',
  yearmonthdatehoursminutesseconds: '%Y-%m-%d %H:%M:%S',
  month: '%b',
  monthdate: '%b %d',
  monthdatehours: '%b %d %H',
  date: '%d',
  day: '%a',
  hours: '%H',
  hoursminutes: '%H:%M',
  hoursminutesseconds: '%H:%M:%S',
  minutes: '%M',
  minutesseconds: '%M:%S',
  seconds: '%S',
};

function parseTimeUnit(tu: any): { unit: string; utc: boolean } | null {
  if (typeof tu === 'string') {
    const utc = tu.startsWith('utc');
    return { unit: utc ? tu.slice(3) : tu, utc };
  }
  if (tu && typeof tu === 'object' && typeof tu.unit === 'string') {
    return parseTimeUnit(tu.utc ? `utc${tu.unit}` : tu.unit);
  }
  return null;
}

export function applyRangedBarFixes(spec: any): number {
  if (!spec || typeof spec !== 'object') return 0;
  let changed = 0;
  const hasRef = (enc: any) => enc && typeof enc === 'object' && ('field' in enc || 'datum' in enc);
  const isBar = (mark: any) => mark === 'bar' || (mark && typeof mark === 'object' && mark.type === 'bar');

  // A "view group" is the set of encodings that share scales: a top-level
  // encoding plus its layers. concat/facet children are separate groups.
  const fixGroup = (view: any) => {
    const members: { encoding: any; mark: any }[] = [];
    if (view.encoding && typeof view.encoding === 'object') {
      members.push({ encoding: view.encoding, mark: view.mark });
    }
    if (Array.isArray(view.layer)) {
      for (const layer of view.layer) {
        if (layer?.encoding && typeof layer.encoding === 'object') {
          members.push({ encoding: layer.encoding, mark: layer.mark ?? view.mark });
        }
      }
    }
    if (members.length === 0) return;

    for (const [primary, secondary] of [['x', 'x2'], ['y', 'y2']] as const) {
      // (1) timeUnit on a ranged channel, anywhere in the group.
      const ranged = members.find(m =>
        hasRef(m.encoding[primary]) && m.encoding[primary].timeUnit && hasRef(m.encoding[secondary]));
      if (ranged) {
        const tu = ranged.encoding[primary].timeUnit;
        const parsed = parseTimeUnit(tu);
        const format = parsed ? TIME_UNIT_FORMATS[parsed.unit] : undefined;
        for (const m of members) {
          const p = m.encoding[primary];
          const s = m.encoding[secondary];
          if (!p || typeof p !== 'object' || JSON.stringify(p.timeUnit) !== JSON.stringify(tu)) continue;
          if (format) {
            delete p.timeUnit;
            if (p.type === undefined) p.type = 'temporal';
            if (p.axis !== null) {
              const axis = p.axis && typeof p.axis === 'object' ? p.axis : {};
              if (axis.format === undefined) axis.format = format;
              p.axis = axis;
            }
            if (parsed!.utc) {
              const scale = p.scale && typeof p.scale === 'object' ? p.scale : {};
              if (scale.type === undefined) scale.type = 'utc';
              p.scale = scale;
            }
            if (s && typeof s === 'object' && 'timeUnit' in s) delete s.timeUnit;
            console.info(`🔧 RANGED-BAR-FIX: ${primary} timeUnit "${typeof tu === 'string' ? tu : parsed?.unit}" -> axis.format "${format}" (interval marks must not be bucketed)`);
          } else if (hasRef(s) && s.timeUnit === undefined) {
            s.timeUnit = tu;
            console.info(`🔧 RANGED-BAR-FIX: copied ${primary} timeUnit to ${secondary} so both ends share a reference year`);
          } else {
            continue;
          }
          changed++;
        }
      }
    }

    // (2) x-ranged bar with a quantitative y and no y2: anchor the height at 0.
    for (const m of members) {
      const e = m.encoding;
      if (!isBar(m.mark)) continue;
      if (!hasRef(e.x) || !hasRef(e.x2) || e.y2 !== undefined) continue;
      const y = e.y;
      if (!y || typeof y !== 'object' || !('field' in y) || y.type !== 'quantitative') continue;
      if (y.scale && typeof y.scale === 'object' && /^(log|symlog|pow|sqrt)$/.test(String(y.scale.type))) continue;
      e.y2 = { datum: 0 };
      changed++;
      console.info('🔧 RANGED-BAR-FIX: x/x2 bar with quantitative y had no y2; anchored at 0 so y is a height, not a sliver');
    }
  };

  fixGroup(spec);
  for (const key of ['concat', 'hconcat', 'vconcat']) {
    if (Array.isArray(spec[key])) spec[key].forEach(fixGroup);
  }
  if (spec.spec && typeof spec.spec === 'object') fixGroup(spec.spec);
  return changed;
}

// SSRF hardening (PenPal #83): recursively remove any `data.url` from a
// spec before it reaches vegaEmbed, at every nesting level (top-level,
// layer[], vconcat/hconcat/concat[], facet spec, named datasets). A
// url-bearing data object is replaced with an empty inline dataset so the
// spec still parses; the renderer never supports external data, so this
// is loss-free for legitimate diagrams. Belt-and-suspenders alongside the
// restricted loader: this guarantees no fetch even on a vegaEmbed path
// that never received the loader (e.g. the popup CDN re-render).
function stripExternalDataUrls(obj: any): number {
  let stripped = 0;
  const walk = (node: any) => {
    if (!node || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      node.forEach(walk);
      return;
    }
    if (node.data && typeof node.data === 'object' && !Array.isArray(node.data)
        && typeof node.data.url === 'string') {
      node.data = { values: [] };
      stripped += 1;
    }
    for (const key in node) {
      if (Object.prototype.hasOwnProperty.call(node, key)) walk(node[key]);
    }
  };
  walk(obj);
  return stripped;
}

// Helper to check if a Vega-Lite definition is complete
export const isVegaLiteDefinitionComplete = (definition: string): boolean => {
  if (!definition || definition.trim().length === 0) return false;

  // Check for obviously incomplete JSON (common during streaming)
  const trimmed = definition.trim();
  if (trimmed.endsWith(',') || trimmed.endsWith('{') || trimmed.endsWith('[')) {
    return false;
  }

  // Check for unterminated strings (common streaming issue)
  if (trimmed.includes('"$') && !trimmed.includes('"$schema"')) {
    return false;
  }

  try {
    const parsed = JSON.parse(definition);

    // Basic completeness checks
    if (!parsed || typeof parsed !== 'object') return false;

    // Check for incomplete schema URLs (common during streaming)
    if (parsed.$schema && typeof parsed.$schema === 'string' && !parsed.$schema.endsWith('.json')) {
      return false;
    }

    // Vega v5 uses `marks` (array) not `mark` — check accordingly
    if (parsed.$schema && typeof parsed.$schema === 'string' &&
      parsed.$schema.includes('/vega/') && !parsed.$schema.includes('/vega-lite/')) {
      return Array.isArray(parsed.marks) && parsed.marks.length > 0 &&
        Array.isArray(parsed.data) && parsed.data.length > 0;
    }

    // Check for required Vega-Lite properties.  Data can live in the top
    // level, in datasets, in layers, or in any sub-view of a composition.
    const hasData = hasVegaLiteDataAnywhere(parsed);
    const hasVisualization = parsed.mark || parsed.layer || parsed.concat ||
      parsed.hconcat || parsed.vconcat || parsed.facet || parsed.repeat;

    // A complete spec should have both data and visualization
    return Boolean(hasData && hasVisualization);
  } catch (error) {
    // If JSON is malformed, it's not complete
    return false;
  }
};

// Fix 3.8: honour an explicitly authored numeric scale domain.
//
// Vega-Lite applies `nice: true` to quantitative scales by default, which
// rounds the domain outward: an authored [0, 430] becomes [0, 450]. That
// silently rescales the plot, so a reference rule or annotation placed at a
// specific value no longer sits where the author put it.
//
// `zero` widens the domain from the other end. Vega-Lite defaults `zero` to
// false when the encoding carries its own domain, but a SIBLING layer on the
// shared scale that has no domain (a `rule` at `y: {datum: 35}`) still
// contributes the default `zero: true`, and the compiled scale keeps both:
// `domain: [28, 80], zero: true`, which Vega extends to [0, 80]. No warning
// is emitted. An explicit `zero: false` on the authored encoding wins the
// merge (verified against the vega-lite compiler, 2026-11-10).
//
// An explicit two-element numeric domain is a deliberate statement about the
// axis bounds, so nice-ing is disabled for it and, when the domain excludes
// 0, so is zero-inclusion. An authored `nice` or `zero` (either value) is
// always respected. Mutates in place; returns the number of scales changed.
export function respectExplicitNumericDomain(view: any): number {
  if (!view || typeof view !== 'object') return 0;
  let changed = 0;

  if (view.encoding) {
    ['x', 'y'].forEach(channel => {
      const scale = view.encoding[channel]?.scale;
      if (!scale ||
          !Array.isArray(scale.domain) ||
          scale.domain.length !== 2 ||
          !scale.domain.every((v: any) => typeof v === 'number')) {
        return;
      }
      const notes: string[] = [];
      if (scale.nice === undefined) {
        scale.nice = false;
        notes.push('nice-ing');
      }
      const lo = Math.min(scale.domain[0], scale.domain[1]);
      const hi = Math.max(scale.domain[0], scale.domain[1]);
      if (scale.zero === undefined && (lo > 0 || hi < 0)) {
        scale.zero = false;
        notes.push('zero-inclusion');
      }
      if (notes.length) {
        changed++;
        console.info(
          `🔧 VEGA-PREPROCESS: Disabled ${notes.join(' and ')} on ${channel} to preserve ` +
          `the authored domain ${JSON.stringify(scale.domain)}`
        );
      }
    });
  }

  ['layer', 'hconcat', 'vconcat', 'concat'].forEach(key => {
    if (Array.isArray(view[key])) {
      view[key].forEach((child: any) => { changed += respectExplicitNumericDomain(child); });
    }
  });
  if (view.spec) changed += respectExplicitNumericDomain(view.spec);
  return changed;
}

// Fix 3.9 helper: clip zero-baselined marks whose explicit domain excludes 0.
//
// A bar/area mark anchors one end at the zero baseline. When an authored
// quantitative positional domain excludes zero (e.g. [75, 100] for a
// percentage chart), scale(0) lands far outside the plot — for a 700px-wide
// plot with that domain, roughly 2000px off-canvas. Without clipping, those
// giant overflowing rects dominate the rendered bounds and push the visible
// chart out of the viewport, so the whole chart appears blank.
//
// Vega-Lite's own guidance for explicit domains that exclude data is to set
// clip: true on the mark, and that is all this pass does. It fires only when:
//  - the mark is baseline-anchored (bar or area),
//  - a positional quantitative channel has an authored two-number domain
//    that excludes 0,
//  - stacking hasn't been explicitly disabled (stack: null baselines the
//    mark at the domain edge instead of 0, so nothing overflows), and
//  - the author hasn't set clip themselves (either value is respected).
// Returns the number of marks that received clip: true.
export function clipZeroBaselineMarksToDomain(view: any, inheritedEncoding?: any): number {
  if (!view || typeof view !== 'object') return 0;
  let clipped = 0;

  // Layer children inherit positional encodings from their parent view.
  const effectiveEncoding = { ...(inheritedEncoding || {}), ...(view.encoding || {}) };

  const domainExcludesZero = (channel: string): boolean => {
    const enc = effectiveEncoding[channel];
    if (!enc || enc.type !== 'quantitative' || enc.stack === null) return false;
    const domain = enc.scale?.domain;
    if (!Array.isArray(domain) || domain.length !== 2 ||
        !domain.every((v: any) => typeof v === 'number')) return false;
    return Math.min(domain[0], domain[1]) > 0 || Math.max(domain[0], domain[1]) < 0;
  };

  const markType = typeof view.mark === 'object' ? view.mark?.type : view.mark;
  if ((markType === 'bar' || markType === 'area') &&
      (domainExcludesZero('x') || domainExcludesZero('y'))) {
    if (typeof view.mark === 'string') {
      view.mark = { type: view.mark, clip: true };
      clipped++;
    } else if (view.mark.clip === undefined) {
      view.mark.clip = true;
      clipped++;
    }
  }

  if (Array.isArray(view.layer)) {
    view.layer.forEach((child: any) => {
      clipped += clipZeroBaselineMarksToDomain(child, effectiveEncoding);
    });
  }
  // Concat children do not inherit encodings; facet/repeat sub-specs do.
  ['hconcat', 'vconcat', 'concat'].forEach(key => {
    if (Array.isArray(view[key])) {
      view[key].forEach((child: any) => {
        clipped += clipZeroBaselineMarksToDomain(child);
      });
    }
  });
  if (view.spec) clipped += clipZeroBaselineMarksToDomain(view.spec, effectiveEncoding);

  return clipped;
}

// ---------------------------------------------------------------------------
// Log scales (Fix 3.7).
//
// log is undefined at 0 and below, so a log scale that would receive a value
// <= 0 is converted to symlog. Nothing else about an authored scale type is
// changed: an author who wrote `log` asked for it, whatever the data range.
// (An earlier version also deleted `log` when one field spanned < 100x. It
// judged the scale by that field alone, so a rule from 5 to 25,000 was
// measured by its low ends (4x) and drawn on a linear axis.)
//
// The decision is made per SCALE, not per field. A positional scale is
// shared by:
//  - the primary and secondary channel of a view (x/x2, y/y2), and
//  - every layer of a layered view, including nested layers (Vega-Lite's
//    default resolve is shared), unless resolve.scale.<ch> is "independent".
// Concat children and facet/repeat sub-specs get their own scales, so each
// starts a new group. They inherit data; facet/repeat specs also inherit
// encodings.
//
// Only inline data.values and numeric datums are inspected. Values produced
// by transforms (calculate, fold, aggregate) are not visible here.
//
// A row the spec's own filter removes (`datum.v > 0` guarding a log scale)
// never reaches the scale and is not counted; see vegaLogScaleGuards.
//
// Returns one message per converted scale.
const LOG_SCALE_CHANNELS: ReadonlyArray<[string, string]> = [['x', 'x2'], ['y', 'y2']];

const logScaleNumber = (v: any): number | null => {
  if (typeof v === 'number') return Number.isFinite(v) ? v : null;
  if (typeof v === 'string' && v.trim() !== '') {
    const n = Number(v);
    return Number.isFinite(n) ? n : null;
  }
  return null;
};

interface LogScaleMember {
  node: any;
  effective: any;
  data: any[] | undefined;
  filters: LogScaleFilters;
}

function collectLogScaleGroups(
  node: any,
  data: any[] | undefined,
  inheritedEncoding: any,
  channel: string,
  members: LogScaleMember[],
  groups: LogScaleMember[][],
  inheritedFilters: LogScaleFilters = NO_LOG_SCALE_FILTERS,
): void {
  const nodeData = Array.isArray(node.data?.values) ? node.data.values : data;
  const effective = { ...(inheritedEncoding || {}), ...(node.encoding || {}) };
  const filters = logScaleFiltersAt(node, inheritedFilters);
  members.push({ node, effective, data: nodeData, filters });
  if (!Array.isArray(node.layer)) return;
  const independent = node.resolve?.scale?.[channel] === 'independent';
  node.layer.forEach((child: any) => {
    if (!child || typeof child !== 'object') return;
    if (independent) {
      const own: LogScaleMember[] = [];
      groups.push(own);
      collectLogScaleGroups(child, nodeData, effective, channel, own, groups, filters);
    } else {
      collectLogScaleGroups(child, nodeData, effective, channel, members, groups, filters);
    }
  });
}

function convertLogScaleGroup(
  group: LogScaleMember[], channel: string, secondary: string, path: string,
): string | null {
  if (!group.some(m => m.effective[channel]?.scale?.type === 'log')) return null;

  // Only views that draw marks put values on the scale.
  let min = Infinity;
  for (const m of group) {
    if (m.node.mark === undefined) continue;
    for (const ch of [channel, secondary]) {
      const def = m.effective[ch];
      if (!def || typeof def !== 'object') continue;
      if ('datum' in def) {
        const n = logScaleNumber(def.datum);
        if (n !== null && n < min) min = n;
      }
      if (typeof def.field === 'string' && m.data) {
        for (const row of m.data) {
          if (!logScaleRowKept(row, m.filters)) continue;
          const n = logScaleNumber(row?.[def.field]);
          if (n !== null && n < min) min = n;
        }
      }
    }
  }
  if (!(min <= 0)) return null;

  // Every declaration in the group changes together; a shared scale with
  // log in one layer and symlog in another is a conflict.
  for (const m of group) {
    const def = m.node.encoding?.[channel];
    if (def?.scale?.type === 'log') def.scale.type = 'symlog';
  }
  // A leaf that still sees log inherited it from outside this group (its
  // parent resolves this channel independently): override it locally.
  for (const m of group) {
    if (m.node.mark === undefined) continue;
    const def = m.effective[channel];
    if (def?.scale?.type === 'log') {
      m.node.encoding = {
        ...(m.node.encoding || {}),
        [channel]: { ...def, scale: { ...def.scale, type: 'symlog' } },
      };
    }
  }
  return `Converted ${channel} log scale to symlog at ${path} ` +
    `(a value on that scale is ${min}; log is undefined at 0 and below)`;
}

export function fixLogScales(
  view: any, inheritedData?: any[], inheritedEncoding?: any, path = 'top level',
  inheritedFilters: LogScaleFilters = NO_LOG_SCALE_FILTERS,
): string[] {
  if (!view || typeof view !== 'object') return [];
  const rewrites: string[] = [];
  const data = Array.isArray(view.data?.values) ? view.data.values : inheritedData;
  const filters = logScaleFiltersAt(view, inheritedFilters);
  const sub = (key: string) => (path === 'top level' ? key : `${path}.${key}`);

  if (view.mark !== undefined || Array.isArray(view.layer)) {
    for (const [channel, secondary] of LOG_SCALE_CHANNELS) {
      const groups: LogScaleMember[][] = [[]];
      collectLogScaleGroups(view, inheritedData, inheritedEncoding, channel, groups[0], groups, inheritedFilters);
      for (const group of groups) {
        const msg = convertLogScaleGroup(group, channel, secondary, path);
        if (msg) rewrites.push(msg);
      }
    }
  }
  ['hconcat', 'vconcat', 'concat'].forEach(key => {
    if (Array.isArray(view[key])) {
      view[key].forEach((child: any, i: number) => {
        rewrites.push(...fixLogScales(child, data, undefined, sub(`${key}[${i}]`), filters));
      });
    }
  });
  if (view.spec && typeof view.spec === 'object') {
    rewrites.push(...fixLogScales(view.spec, data, view.encoding, sub('spec'), filters));
  }
  return rewrites;
}

// Fix 3.71: explicit axis.values that include fractions, with no format.
// Vega takes the label precision from the scale's domain span and tick count,
// not from the listed values, so on a linear or symlog scale spanning tens the
// ticks 0.1 and 0.3 are both labelled "0". The axis gets a format with as many
// decimals as its values need. An authored format, formatType or labelExpr is
// kept, and a log axis is left alone (its own formatter labels these values).
// Returns one message per axis changed.
export function fixFractionalAxisValueLabels(view: any, path = 'top level'): string[] {
  if (!view || typeof view !== 'object') return [];
  const rewrites: string[] = [];
  const sub = (key: string) => (path === 'top level' ? key : `${path}.${key}`);
  const encoding = view.encoding;

  if (encoding && typeof encoding === 'object') {
    for (const channel of ['x', 'y']) {
      const def = encoding[channel];
      const axis = def?.axis;
      if (!axis || typeof axis !== 'object' || !Array.isArray(axis.values)) continue;
      if (def.type !== 'quantitative') continue;
      if (axis.format !== undefined || axis.formatType !== undefined || axis.labelExpr !== undefined) continue;
      const scaleType = def.scale?.type;
      if (scaleType === 'log' || scaleType === 'time' || scaleType === 'utc') continue;

      // Decimals needed by the listed values, capped at 6 so float noise
      // (0.30000000000000004) counts as 0.3.
      let decimals = 0;
      for (const v of axis.values) {
        if (typeof v !== 'number' || !Number.isFinite(v)) continue;
        const text = String(Number(v.toFixed(6)));
        const dot = text.indexOf('.');
        if (dot >= 0) decimals = Math.max(decimals, text.length - dot - 1);
      }
      if (decimals === 0) continue;

      axis.format = `,.${decimals}~f`;
      rewrites.push(`Set ${channel} axis format "${axis.format}" at ${path} (fractional axis.values would be labelled as whole numbers)`);
    }
  }

  ['layer', 'hconcat', 'vconcat', 'concat'].forEach(key => {
    if (Array.isArray(view[key])) {
      view[key].forEach((child: any, i: number) => {
        rewrites.push(...fixFractionalAxisValueLabels(child, sub(`${key}[${i}]`)));
      });
    }
  });
  if (view.spec && typeof view.spec === 'object') {
    rewrites.push(...fixFractionalAxisValueLabels(view.spec, sub('spec')));
  }
  return rewrites;
}

// Fix 3.8: a spec that computes log(field) in a calculate transform and plots
// it against a small numeric domain (log10 exponents) is rewritten to plot the
// original field on a real log scale. Skipped when the axis has a labelExpr:
// a pre-logged axis with its own labels is a deliberate choice.
// Top-level encoding only. Returns one message per rewritten axis.
export function convertManualLogAxes(spec: any): string[] {
  const rewrites: string[] = [];
  if (!Array.isArray(spec?.transform)) return rewrites;
  const logCalculation = spec.transform.find((t: any) =>
    typeof t?.calculate === 'string' && t.calculate.includes('log(') && t.as);
  const logFieldName = logCalculation?.as;
  if (!logFieldName) return rewrites;

  ['x', 'y'].forEach(axis => {
    const axisSpec = spec.encoding?.[axis];
    if (axisSpec?.field !== logFieldName || axisSpec.type !== 'quantitative') return;
    if (axisSpec.axis && typeof axisSpec.axis === 'object' && axisSpec.axis.labelExpr) {
      console.info(`🔧 LOG-SCALE-FIX: Left pre-logged ${axis} axis alone (it has a labelExpr)`);
      return;
    }
    const domain = axisSpec.scale?.domain;
    // A small domain (< 20) on a logged field is read as log10 exponents.
    if (!(Array.isArray(domain) && domain.length === 2 &&
      domain[0] < 20 && domain[1] < 20 && domain[1] > domain[0])) return;
    const fieldMatch = logCalculation.calculate.match(/log\(datum\.(\w+)\)/);
    if (!fieldMatch) return;

    const originalField = fieldMatch[1];
    axisSpec.field = originalField;
    axisSpec.scale = axisSpec.scale || {};
    axisSpec.scale.type = 'log';
    axisSpec.scale.domain = [Math.pow(10, domain[0]), Math.pow(10, domain[1])];
    rewrites.push(
      `Replaced pre-logged ${axis} field "${logFieldName}" with "${originalField}" on a log ` +
      `scale, domain ${JSON.stringify(axisSpec.scale.domain)}`,
    );
  });
  return rewrites;
}

// ---------------------------------------------------------------------------
// Repeat references inside TRANSFORM positions (D-315).
//
// Vega-Lite substitutes a `{repeat: "column"|"row"|"repeat"}` reference only in
// ENCODING field definitions when it expands a `repeat` operator.  A repeat ref
// sitting in a *transform* position — e.g. `{regression: {repeat: "column"}}`,
// `{density: {repeat: ...}}`, or a window/aggregate `field` — is left verbatim,
// so the transform is handed an object where it expects a field name.  The
// mis-compiled transform then executes against every generated view and the
// renderer hangs past its timeout (in both themes).
//
// The correct, general repair is to perform the substitution the library omits:
// when a repeat spec carries a transform-position repeat ref, expand the
// `repeat` operator ourselves into an explicit concat of concrete sub-specs,
// deep-substituting EVERY `{repeat: <key>}` occurrence (encoding AND transform)
// with the concrete field string.  This only fires for the unsupported
// combination; ordinary repeat specs (encoding-only refs) are left untouched so
// Vega-Lite keeps rendering them natively.
const isRepeatRef = (node: any): node is { repeat: string } =>
  !!node && typeof node === 'object' && !Array.isArray(node) &&
  typeof node.repeat === 'string' &&
  Object.keys(node).length === 1;

// True when a `{repeat}` reference appears anywhere inside a `transform` array
// in the subtree — the position Vega-Lite cannot substitute.
export function specHasRepeatRefInTransform(node: any, insideTransform = false): boolean {
  if (Array.isArray(node)) {
    return node.some((child) => specHasRepeatRefInTransform(child, insideTransform));
  }
  if (!node || typeof node !== 'object') return false;
  if (insideTransform && isRepeatRef(node)) return true;
  for (const [key, value] of Object.entries(node)) {
    const nowInside = insideTransform || key === 'transform';
    if (specHasRepeatRefInTransform(value, nowInside)) return true;
  }
  return false;
}

// Deep clone `node`, replacing every `{repeat: <key>}` with substitutions[<key>].
function substituteRepeatRefs(node: any, substitutions: Record<string, string>): any {
  if (Array.isArray(node)) {
    return node.map((child) => substituteRepeatRefs(child, substitutions));
  }
  if (!node || typeof node !== 'object') return node;
  if (isRepeatRef(node) && node.repeat in substitutions) {
    return substitutions[node.repeat];
  }
  const out: any = {};
  for (const [key, value] of Object.entries(node)) {
    out[key] = substituteRepeatRefs(value, substitutions);
  }
  return out;
}

export function expandRepeatRefsInTransforms(spec: any): any {
  if (!spec || typeof spec !== 'object') return spec;
  const repeat = spec.repeat;
  const inner = spec.spec;
  if (!repeat || !inner) return spec;
  // Only intervene when the library would mishandle the spec.
  if (!specHasRepeatRefInTransform(inner)) return spec;

  const buildCell = (subs: Record<string, string>): any =>
    substituteRepeatRefs(JSON.parse(JSON.stringify(inner)), subs);

  // Container keeps everything except the repeat operator and its inner spec
  // (data/transform/resolve stay at the top so concat children inherit them).
  const container: any = {};
  for (const [k, v] of Object.entries(spec)) {
    if (k === 'repeat' || k === 'spec') continue;
    container[k] = JSON.parse(JSON.stringify(v));
  }

  if (Array.isArray(repeat)) {
    // Wrapping form: refs are `{repeat: "repeat"}`.
    container.concat = repeat.map((val: string) => buildCell({ repeat: String(val) }));
    if (spec.columns != null) container.columns = spec.columns;
    console.info(`🔧 VEGA-PREPROCESS: expanded transform-position repeat (wrapping, ${repeat.length} cells) — D-315`);
    return container;
  }

  const cols: string[] | undefined = Array.isArray(repeat.column) ? repeat.column : undefined;
  const rows: string[] | undefined = Array.isArray(repeat.row) ? repeat.row : undefined;

  if (cols && rows) {
    container.vconcat = rows.map((rowVal) => ({
      hconcat: cols.map((colVal) => buildCell({ row: String(rowVal), column: String(colVal) })),
    }));
  } else if (cols) {
    container.hconcat = cols.map((colVal) => buildCell({ column: String(colVal) }));
  } else if (rows) {
    container.vconcat = rows.map((rowVal) => buildCell({ row: String(rowVal) }));
  } else {
    // Unknown repeat shape — leave untouched rather than guess.
    return spec;
  }
  console.info('🔧 VEGA-PREPROCESS: expanded transform-position repeat (grid) — D-315');
  return container;
}

// Fix 0.05: Swap datum/field in primary/secondary encoding channels.
// Vega-Lite requires the primary channel (x, y) to carry the field reference
// and the secondary channel (x2, y2) to hold the datum value.  LLMs frequently
// generate lollipop charts with x:{datum:0}, x2:{field:"val"}, which crashes
// the compiler ("Cannot destructure property 'aggregate' of 'i'").
export const fixDatumFieldSwap = (encoding: any) => {
  if (!encoding) return;
  const pairs: [string, string][] = [['x', 'x2'], ['y', 'y2']];
  for (const [primary, secondary] of pairs) {
    const prim = encoding[primary];
    const sec = encoding[secondary];
    if (prim && sec && 'datum' in prim && 'field' in sec) {
      console.info(`🔧 DATUM-SWAP-FIX: Swapping ${primary} (datum) with ${secondary} (field) to satisfy Vega-Lite channel requirements`);
      encoding[primary] = sec;
      encoding[secondary] = prim;
    }
  }
};

// Helper function to generate a color palette from a base hex color
const generateColorPalette = (baseColor: string, count: number): string[] => {
  // Simple color variations based on the base color
  const variations = [
    '#ff6b6b', '#4ecdc4', '#45b7d1', '#96ceb4', '#ffd93d',
    '#ff9ff3', '#54a0ff', '#5f27cd', '#ff9f43', '#0abde3',
    '#006ba6', '#f18701', '#d00000', '#8900f2', '#a8e6cf'
  ];

  // If we have enough variations, use them; otherwise cycle through
  const palette: string[] = [];
  for (let i = 0; i < count; i++) {
    palette.push(variations[i % variations.length]);
  }
  return palette;
};

// Fix 8: Handle arc/pie charts with invalid color schemes (hex instead of scheme name)
export const fixInvalidColorSchemeInArcs = (spec: any): any => {
  // Fix invalid color scheme (hex color instead of scheme name).
  // LLMs frequently put a hex color like "#ff6b6b" in the scheme field.
  // Vega-Lite expects a named scheme (e.g. "viridis", "category10").
  // This must run on top-level encoding AND on each layer's encoding,
  // since layered specs (arc + text label) don't have spec.mark at the
  // top level.
  const fixHexSchemeInEncoding = (encoding: any, dataLength: number) => {
    if (!encoding) return;
    ['color', 'fill', 'stroke'].forEach(channel => {
      const channelSpec = encoding[channel];
      if (channelSpec?.scale?.scheme &&
        typeof channelSpec.scale.scheme === 'string' &&
        channelSpec.scale.scheme.startsWith('#')) {
        console.info(`🔧 ARC-COLOR-FIX: Converting invalid hex scheme "${channelSpec.scale.scheme}" to color range in ${channel} channel`);
        const hexColor = channelSpec.scale.scheme;
        delete channelSpec.scale.scheme;
        channelSpec.scale.range = generateColorPalette(hexColor, dataLength);
      }
    });
  };

  const dataLength = spec.data?.values?.length || 8;
  // Top-level encoding
  fixHexSchemeInEncoding(spec.encoding, dataLength);
  // Layer encodings
  if (spec.layer && Array.isArray(spec.layer)) {
    spec.layer.forEach((layer: any) => {
      fixHexSchemeInEncoding(layer.encoding, layer.data?.values?.length || dataLength);
    });
  }
  // Concat sub-specs
  if (spec.hconcat) {
    spec.hconcat.forEach((s: any) => fixHexSchemeInEncoding(s.encoding, s.data?.values?.length || dataLength));
  }
  if (spec.vconcat) {
    spec.vconcat.forEach((s: any) => fixHexSchemeInEncoding(s.encoding, s.data?.values?.length || dataLength));
  }

  return spec;
};

// FOLD-DATA-FIX support. Field names produced by a top-level transform
// chain, or null when a transform makes them unknowable (pivot names its
// outputs after data values).
function topLevelTransformOutputs(transforms: any[]): Set<string> | null {
  const out = new Set<string>();
  const addAs = (as: any) => {
    if (typeof as === 'string') out.add(as);
    else if (Array.isArray(as)) as.forEach((a: any) => { if (typeof a === 'string') out.add(a); });
  };
  for (const t of transforms) {
    if (!t || typeof t !== 'object') continue;
    if (t.pivot) return null;
    if (t.fold) { addAs(t.as ?? ['key', 'value']); continue; }
    if (t.density) { addAs(t.as ?? ['value', 'density']); continue; }
    if (t.quantile) { addAs(t.as ?? ['prob', 'value']); continue; }
    addAs(t.as);
    for (const k of ['aggregate', 'window', 'joinaggregate']) {
      if (Array.isArray(t[k])) t[k].forEach((op: any) => addAs(op?.as));
    }
  }
  return out;
}

function encodingFieldNames(encoding: any): string[] {
  const names: string[] = [];
  const visit = (def: any) => {
    if (Array.isArray(def)) { def.forEach(visit); return; }
    if (!def || typeof def !== 'object') return;
    if (typeof def.field === 'string') names.push(def.field);
    if (def.condition) visit(def.condition);
  };
  Object.values(encoding || {}).forEach(visit);
  return names;
}

/**
 * Indices of layers that should receive the pre-transform rows because they
 * plot a folded field directly.  Fold keeps every input field on each output
 * row, so such a layer would draw one mark per folded column (and double an
 * aggregate).  A layer that references any transform output (the fold's
 * key/value, a calculate, ...) must stay on the parent data: layer-level data
 * does not get the parent's transform, so those fields would not exist and
 * the layer would draw nothing.
 */
export function layersNeedingPreTransformData(spec: any): number[] {
  if (!Array.isArray(spec?.layer) || !Array.isArray(spec?.transform)) return [];
  const fold = spec.transform.find((t: any) => Array.isArray(t?.fold));
  if (!fold) return [];
  const derived = topLevelTransformOutputs(spec.transform);
  if (!derived) return [];
  const folded = new Set<string>(fold.fold);
  const picked: number[] = [];
  spec.layer.forEach((layer: any, index: number) => {
    if (!layer || layer.data || layer.transform || !layer.encoding) return;
    const fields = encodingFieldNames(layer.encoding);
    if (fields.some(f => derived.has(f))) return;
    if (fields.some(f => folded.has(f))) picked.push(index);
  });
  return picked;
}

// Fix 10: Handle layered charts with mismatched y-axis scales
export const fixLayeredChartsWithMismatchedScales = (spec: any): any => {
  if (!spec.layer || !Array.isArray(spec.layer) || spec.layer.length < 2) {
    return spec;
  }

  // Check layers for different y-axis fields and scales.
  // Include top-level encoding since layers inherit from it when they
  // don't define their own y-encoding.
  const topLevelYField = spec.encoding?.y?.field;
  const yFields = spec.layer.map((layer: any) =>
    layer.encoding?.y?.field || topLevelYField
  ).filter(Boolean);
  const uniqueYFields: string[] = [...new Set(yFields)] as string[];

  const hasLogScale = spec.layer.some((layer: any) => layer.encoding?.y?.scale?.type === 'log');
  const hasLinearScale = spec.layer.some((layer: any) => !layer.encoding?.y?.scale?.type || layer.encoding?.y?.scale?.type === 'linear');

  // Detect mismatched scales: log/linear mix OR different fields whose
  // value ranges differ by more than 3×.  The range check catches specs
  // like bars plotting "pop" (0–5000) layered with circles plotting
  // "infra" (0–100) — an explicit domain on one layer constrains the
  // shared axis and clips the other layer's marks completely.
  const hasScaleTypeMismatch = hasLogScale && hasLinearScale;
  const hasRangeMismatch = uniqueYFields.length > 1 && spec.data?.values && (() => {
    const ranges = uniqueYFields.map((field: string) => {
      const values = spec.data.values
        .map((d: any) => d[field])
        .filter((v: any) => typeof v === 'number' && !isNaN(v));
      if (values.length === 0) return null;
      return { field, min: Math.min(...values), max: Math.max(...values) };
    }).filter(Boolean) as { field: string; min: number; max: number }[];

    if (ranges.length < 2) return false;

    for (let i = 0; i < ranges.length; i++) {
      for (let j = i + 1; j < ranges.length; j++) {
        const span1 = ranges[i].max - ranges[i].min || 1;
        const span2 = ranges[j].max - ranges[j].min || 1;
        const ratio = Math.max(span1 / span2, span2 / span1);
        if (ratio > 3) {
          console.info(`🔧 DUAL-AXIS-FIX: "${ranges[i].field}" (${ranges[i].min}–${ranges[i].max}) and "${ranges[j].field}" (${ranges[j].min}–${ranges[j].max}) differ by ${ratio.toFixed(1)}x`);
          return true;
        }
      }
    }
    return false;
  })();

  if (yFields.length > 1 && (hasScaleTypeMismatch || hasRangeMismatch)) {
    console.info('🔧 DUAL-AXIS-FIX: Detected layered chart with mismatched y-axis scales');

    // CRITICAL: Remove problematic domains that cause scale conflicts
    spec.layer.forEach((layer: any, index: number) => {
      if (layer.encoding?.y?.scale?.domain) {
        console.info(`🔧 DUAL-AXIS-FIX: Removing conflicting domain from layer ${index}`);
        delete layer.encoding.y.scale.domain;
      }
    });

    // Add resolve scales to use independent y-axes
    spec.resolve = {
      scale: {
        y: 'independent'
      }
    };

    // For nominal x-axis with log y-axis, ensure proper positioning
    if (spec.layer.some(layer => layer.encoding?.x?.type === 'nominal' && layer.encoding?.y?.scale?.type === 'log')) {
      console.info('🔧 DUAL-AXIS-FIX: Converting nominal x-axis to ordinal for better log scale compatibility');
      spec.layer.forEach(layer => {
        if (layer.encoding?.x?.type === 'nominal') {
          layer.encoding.x.type = 'ordinal';
        }
      });
    }

    // Ensure each layer has proper axis configuration
    spec.layer.forEach((layer, index) => {
      if (layer.encoding?.y) {
        if (!layer.encoding.y.axis) {
          layer.encoding.y.axis = {};
        }
        // First layer gets left axis, subsequent layers get right axis
        layer.encoding.y.axis.orient = index === 0 ? 'left' : 'right';
        layer.encoding.y.axis.grid = index === 0; // Only show grid for first layer
      }
    });

    console.info('🔧 DUAL-AXIS-FIX: Added independent y-axis scaling');
  }

  return spec;
};

// Fix: Bar marks on log scale are fundamentally broken — bars imply a
// zero baseline but log(0) = -∞.  Adjusting the domain doesn't help
// because the bar length represents distance from a meaningless
// baseline.  Convert to tick + text layers: ticks show position on
// the log axis, text labels show the human-readable value.
export const fixBarLogScaleBaseline = (s: any): any => {
  const markType = typeof s.mark === 'string' ? s.mark : s.mark?.type;
  if (markType !== 'bar') return s;

  // Identify which axis is quantitative+log
  let logAxis: 'x' | 'y' | null = null;
  for (const axis of ['x', 'y'] as const) {
    const enc = s.encoding?.[axis];
    if (enc?.type === 'quantitative' && enc?.scale?.type === 'log') {
      logAxis = axis;
    }
  }
  if (!logAxis) return s;

  const logEnc = s.encoding[logAxis];
  const field = logEnc.field;
  if (!field || !s.data?.values) return s;

  const values = s.data.values
    .map((d: any) => d[field])
    .filter((v: any) => typeof v === 'number' && v > 0);
  if (values.length === 0) return s;

  const minVal = Math.min(...values);
  const maxVal = Math.max(...values);
  const lowerBound = minVal * 0.3;
  const upperBound = maxVal * 3;

  // Build human-readable labels
  const labelledData = s.data.values.map((d: any) => {
    const v = d[field];
    let label: string;
    if (typeof v !== 'number' || v <= 0) label = String(v);
    else if (v >= 1e9) label = (v / 1e9).toFixed(1).replace(/\.0$/, '') + 'B';
    else if (v >= 1e6) label = (v / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
    else if (v >= 1e3) label = (v / 1e3).toFixed(1).replace(/\.0$/, '') + 'K';
    else label = String(v);
    return { ...d, _barLogLabel: label };
  });

  // Compute clean power-of-10 grid values
  const logLow = Math.floor(Math.log10(lowerBound));
  const logHigh = Math.ceil(Math.log10(upperBound));
  const gridValues: number[] = [];
  for (let exp = logLow; exp <= logHigh; exp++) {
    const v = Math.pow(10, exp);
    if (v >= lowerBound && v <= upperBound) gridValues.push(v);
  }

  const fixedLogEnc = {
    ...logEnc,
    scale: { ...logEnc.scale, domain: [lowerBound, upperBound] },
    axis: {
      ...(logEnc.axis || {}),
      values: gridValues,
      gridDash: [2, 4],
    },
  };

  const sharedEncoding = { ...s.encoding, [logAxis]: fixedLogEnc };
  delete sharedEncoding.size;

  // Label positioning: offset away from the tick mark
  const labelOffset = logAxis === 'x'
    ? { dy: -14 }
    : { dx: 12, align: 'left' as const };

  const result: any = {
    ...s,
    data: { values: labelledData },
    mark: undefined,
    encoding: undefined,
    layer: [
      {
        mark: { type: 'tick', thickness: 6, size: 40 },
        encoding: { ...sharedEncoding },
      },
      {
        mark: { type: 'text', fontSize: 11, ...labelOffset },
        encoding: {
          ...sharedEncoding,
          text: { field: '_barLogLabel', type: 'nominal' },
          color: sharedEncoding.color
            ? { ...sharedEncoding.color, legend: null }
            : { value: '#999' },
        },
      },
    ],
  };
  delete result.mark;

  console.info(
    `🔧 BAR-LOG-FIX: Converted bar+log to tick+text layers ` +
    `(${logAxis}-axis, field: "${field}", range: ${minVal}–${maxVal})`
  );

  return result;
};

/**
 * Whether a render error should be shown as a "waiting" placeholder rather
 * than an error panel.  Suppresses errors while the block is still streaming
 * or the JSON is visibly truncated, unless the user forced a render.  A fully
 * formed object spec (schema, data somewhere, a view operator) is never
 * suppressed: its error is real.
 */
export const shouldSuppressVegaLiteError = (spec: any, error: unknown): boolean => {
  const isStreamingError = (error instanceof Error) && (
    error.message.includes('Unterminated string') ||
    error.message.includes('Unexpected end of JSON input') ||
    error.message.includes('Unexpected token')
  );
  const isIncompleteDefinition = spec.definition && !isVegaLiteDefinitionComplete(spec.definition);
  const specIsCompleteObject = spec.$schema && hasVegaLiteDataAnywhere(spec) &&
    (spec.mark || spec.layer || spec.vconcat || spec.hconcat || spec.facet || spec.repeat);
  return Boolean(
    (!spec.forceRender && (
      (spec.isStreaming && !spec.isMarkdownBlockClosed) ||
      (spec.isStreaming && isIncompleteDefinition)
    )) ||
    (!spec.definition && !specIsCompleteObject) ||
    (isStreamingError && !spec.forceRender)
  );
};

export const vegaLitePlugin: D3RenderPlugin = {
  name: 'vega-lite-renderer',
  priority: 8, // Higher priority than basic chart but lower than mermaid/graphviz
  pointerInteractive: true, // interval selections / brushes own the pointer

  // The spec handed to render() IS the Vega-Lite document. Its `width` /
  // `height` are PLOT-AREA properties (and `width` may be the string
  // 'container'), not a canvas request, so D3Renderer must neither overwrite
  // them with its 600x400 props nor pin its container to them. The latter is
  // what produced the "chart followed by a chart-sized blank": a spec with
  // width:420 got a 420px container, Vega initialised its container-width
  // signal from that box and emitted a 420-wide SVG with a viewBox; the
  // container was then widened to 100% and the `svg { width:100% }` CSS
  // stretched that SVG ~3x, whose inflated height the wrapper height writers
  // locked in.
  ownsSpecDimensions: true,

  // This was the ONLY diagram plugin in the registry without a sizingConfig,
  // and its absence is what made charts render small-and-centered. D3Renderer
  // derives three things from it, each of which falls back to a fixed-size
  // interpretation when the config is missing:
  //   1. isFlexible — the ternary reads
  //      "sizingConfig ? strategy !== 'fixed' : false", so no config means
  //      FALSE, and the container is pinned to the width prop (600px default,
  //      default, since MarkdownRenderer passes no explicit width).
  //   2. containerStyles — falls through to the generic default instead of
  //      the 'responsive' branch that forces width/maxWidth: 100%.
  //   3. minWidth: '100%' on the outer container, which combined with the
  //      d3-container's "alignItems: center" centered the 600px box and
  //      produced symmetric wasted whitespace on both sides.
  sizingConfig: {
    sizingStrategy: 'responsive',
    needsDynamicHeight: true,
    needsOverflowVisible: true,
    observeResize: false,
    containerStyles: {
      width: '100%',
      maxWidth: '100%',
      height: 'auto',
      minHeight: 'unset',
      overflow: 'visible',
    },
  },

  canHandle: (spec: any): boolean => {
    return isVegaLiteSpec(spec);
  },

  // Helper to check if a vega-lite definition is complete
  isDefinitionComplete: (definition: string): boolean => {
    return isVegaLiteDefinitionComplete(definition);
  },

  render: async (container: HTMLElement, d3: any, spec: VegaLiteSpec, isDarkMode: boolean): Promise<void> => {
    console.log('Vega-Lite plugin render called with spec:', spec);

    // Lazy load vega-embed
    const vegaEmbedModule = await import('vega-embed');
    const vegaEmbed = vegaEmbedModule.default;
    console.log('Vega-Lite streaming state:', {
      isStreaming: spec.isStreaming,
      isMarkdownBlockClosed: spec.isMarkdownBlockClosed,
      forceRender: spec.forceRender
    });

    // Clean up any existing Vega view first
    const existingView = (container as any)._vegaView;
    if (existingView) {
      existingView.finalize();
      delete (container as any)._vegaView;
    }

    // Clear container
    container.innerHTML = '';

    // Remove any existing vega-embed instances
    const existingEmbeds = container.querySelectorAll('.vega-embed');
    existingEmbeds.forEach(embed => {
      if (embed.parentNode) embed.parentNode.removeChild(embed);
    });

    const loadingSpinner = document.createElement('div');
    loadingSpinner.className = 'vega-lite-loading-spinner';
    loadingSpinner.style.cssText = `
        display: flex;
        flex-direction: column;
        align-items: center;
        justify-content: center;
        padding: 2em;
        min-height: 150px;
        width: 100%;
      `;
    loadingSpinner.innerHTML = `
        <div style="
          border: 4px solid rgba(0, 0, 0, 0.1);
          border-top: 4px solid ${isDarkMode ? '#4cc9f0' : '#3498db'};
          border-radius: 50%;
          width: 40px;
          height: 40px;
          animation: vega-lite-spin 1s linear infinite;
          margin-bottom: 15px;
        "></div>
        <div style="font-family: system-ui, -apple-system, sans-serif; color: ${isDarkMode ? '#eceff4' : '#333333'};">
          Loading Vega-Lite visualization...
        </div>
      `;
    container.appendChild(loadingSpinner);

    // Add spinner animation
    if (!document.querySelector('#vega-lite-spinner-keyframes')) {
      const keyframes = document.createElement('style');
      keyframes.id = 'vega-lite-spinner-keyframes';
      keyframes.textContent = `
          @keyframes vega-lite-spin {
            0% { transform: rotate(0deg); }
            100% { transform: rotate(360deg); }
          }
        `;
      document.head.appendChild(keyframes);
    }

    // Determine if we should wait for more content
    // Priority: explicit streaming flags, then content analysis
    let shouldWaitForComplete = false;

    // Content analysis - this takes priority over streaming flags
    // Check if this is a complete Vega-Lite object (has schema, data, mark, etc.)
    const isCompleteVegaLiteObject = spec.$schema && hasVegaLiteDataAnywhere(spec) &&
      (spec.mark || spec.layer || spec.vconcat || spec.hconcat || spec.facet || spec.repeat);

    if (isCompleteVegaLiteObject) {
      console.log('Vega-Lite: Complete object spec detected, proceeding with render');
      shouldWaitForComplete = false;
    } else if (spec.definition) {
      // Only check definition if we don't have a complete object
      if (spec.definition) {
        const definition = spec.definition || JSON.stringify(spec);

        // If definition is empty or just whitespace, always wait unless forced
        if (!definition || definition.trim().length === 0) {
          console.log('Vega-Lite: Waiting due to empty definition', { isStreaming: spec.isStreaming, isMarkdownBlockClosed: spec.isMarkdownBlockClosed });
          shouldWaitForComplete = !spec.forceRender;
        } else {

          const isComplete = isDiagramDefinitionComplete(definition, 'vega-lite');
          console.log('Vega-Lite definition completeness check:', {
            isComplete,
            definitionLength: definition.length,
            definitionPreview: definition.substring(0, 100)
          });

          // If definition is incomplete and we're not forcing render, wait
          if (!isComplete && !spec.forceRender) {
            console.log('Vega-Lite: Waiting due to incomplete definition', { isStreaming: spec.isStreaming, isMarkdownBlockClosed: spec.isMarkdownBlockClosed });
            shouldWaitForComplete = true;
          }

          // Special case: obvious streaming indicators
          if (definition.includes('Unterminated string') || definition.includes('Unexpected end')) {
            console.log('Vega-Lite: Waiting due to JSON parsing indicators');
            shouldWaitForComplete = true;
          }
        }
      } else if (!isCompleteVegaLiteObject) {
        // No definition at all, wait unless forced
        console.log('Vega-Lite: Waiting due to missing definition', { isStreaming: spec.isStreaming, isMarkdownBlockClosed: spec.isMarkdownBlockClosed });
        shouldWaitForComplete = !spec.forceRender;
      }
    }

    // Final override: if markdown block is closed, try to render regardless of other conditions
    if (spec.isMarkdownBlockClosed && (isCompleteVegaLiteObject || (spec.definition && spec.definition.trim().length > 0))) {
      console.log('Vega-Lite: Markdown block closed with content, forcing render');
      shouldWaitForComplete = false;
    }

    // Additional check: if we're actively streaming and block isn't closed, wait regardless of content
    if (spec.isStreaming && !spec.isMarkdownBlockClosed && !spec.forceRender) {
      console.log('Vega-Lite: Waiting due to active streaming state');
      shouldWaitForComplete = true;
    }

    console.log('🔍 VEGA-LITE-RENDER: Decision point:', {
      shouldWaitForComplete,
      isStreaming: spec.isStreaming,
      isMarkdownBlockClosed: spec.isMarkdownBlockClosed,
      forceRender: spec.forceRender,
      hasDefinition: !!spec.definition,
      definitionLength: spec.definition?.length || 0,
      isCompleteVegaLiteObject
    });

    console.log('Vega-Lite: About to check shouldWaitForComplete condition...');
    if (shouldWaitForComplete) {
      console.log('Vega-Lite: Inside shouldWaitForComplete block');
      // Create enhanced waiting interface with debugging options like Mermaid
      const waitingContainer = document.createElement('div');
      waitingContainer.style.cssText = `
        text-align: center; 
        padding: 20px; 
        background-color: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'}; 
        border: 1px dashed #ccc; 
        border-radius: 4px;
        position: relative;
      `;

      waitingContainer.innerHTML = `
        <p>Waiting for complete Vega-Lite specification...</p>
        <div style="margin-top: 15px;">
          <button class="vega-lite-retry-btn" style="
            background-color: #4361ee;
            color: white;
            border: none;
            border-radius: 4px;
            padding: 8px 16px;
            margin: 0 5px;
            cursor: pointer;
            font-size: 14px;
          ">🔄 Force Render</button>
          <button class="vega-lite-source-btn" style="
            background-color: #6c757d;
            color: white;
            border: none;
            border-radius: 4px;
            padding: 8px 16px;
            margin: 0 5px;
            cursor: pointer;
            font-size: 14px;
          ">📝 View Source</button>
        </div>
      `;

      container.innerHTML = '';
      container.appendChild(waitingContainer);

      // Add event listeners for the buttons using querySelector instead of getElementById
      const retryButton = waitingContainer.querySelector('.vega-lite-retry-btn') as HTMLButtonElement;
      const sourceButton = waitingContainer.querySelector('.vega-lite-source-btn') as HTMLButtonElement;

      if (retryButton) {
        retryButton.onclick = () => {
          console.log('Force rendering Vega-Lite visualization');
          const forceSpec = { ...spec, forceRender: true };
          vegaLitePlugin.render(container, d3, forceSpec, isDarkMode);
        };
      }

      if (sourceButton) {
        sourceButton.onclick = () => {
          console.log('Showing Vega-Lite source for debugging');
          const sourceDefinition = spec.definition || JSON.stringify(spec, null, 2);
          container.innerHTML = `
              <div style="
                background-color: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'};
                border: 1px solid ${isDarkMode ? '#444' : '#e1e4e8'};
                border-radius: 6px;
                padding: 16px;
                margin: 10px 0;
              ">
                <div style="margin-bottom: 15px; display: flex; justify-content: space-between; align-items: center;">
                  <strong style="color: ${isDarkMode ? '#f8f9fa' : '#24292e'};">Vega-Lite Source:</strong>
                  <div>
                    <button class="force-render-from-source" style="
                      background-color: #28a745;
                      color: white;
                      border: none;
                      border-radius: 4px;
                      padding: 6px 12px;
                      margin-right: 8px;
                      cursor: pointer;
                      font-size: 13px;
                    ">🔄 Force Render</button>
                    <button class="expand-source" style="
                      background-color: #6c757d;
                      color: white;
                      border: none;
                      border-radius: 4px;
                      padding: 6px 12px;
                      cursor: pointer;
                      font-size: 13px;
                    ">📄 Expand</button>
                  </div>
                </div>
                <pre style="
                  background-color: ${isDarkMode ? '#0d1117' : '#f6f8fa'};
                  padding: 12px;
                  border-radius: 4px;
                  overflow: auto;
                  max-height: 300px;
                  margin: 0;
                  border: 1px solid ${isDarkMode ? '#30363d' : '#e1e4e8'};
                  font-family: 'SFMono-Regular', 'Monaco', 'Inconsolata', 'Liberation Mono', 'Courier New', monospace;
                  font-size: 13px;
                  line-height: 1.45;
                  color: ${isDarkMode ? '#e6edf3' : '#24292f'};
                "><code>${escapeHtml(sourceDefinition)}</code></pre>
                <div style="margin-top: 12px; font-size: 13px; color: ${isDarkMode ? '#8b949e' : '#656d76'};">
                  <strong>Debug Info:</strong><br>
                  • Streaming: ${spec.isStreaming ? 'Yes' : 'No'}<br>
                  • Block Closed: ${spec.isMarkdownBlockClosed ? 'Yes' : 'No'}<br>
                  • Definition Length: ${sourceDefinition.length} characters<br>
                  • Complete Object: ${isCompleteVegaLiteObject ? 'Yes' : 'No'}
                </div>
              </div>
            `;

          // Add event listeners for the new buttons in the source view
          setTimeout(() => {
            const forceRenderBtn = container.querySelector('.force-render-from-source') as HTMLButtonElement;
            const expandBtn = container.querySelector('.expand-source') as HTMLButtonElement;

            if (forceRenderBtn) {
              forceRenderBtn.onclick = () => {
                console.log('Force rendering from source view');
                const forceSpec = { ...spec, forceRender: true };
                vegaLitePlugin.render(container, d3, forceSpec, isDarkMode);
              };
            }

            if (expandBtn) {
              expandBtn.onclick = () => {
                const pre = container.querySelector('pre') as HTMLElement;
                if (pre) {
                  const isExpanded = pre.style.maxHeight === 'none';
                  pre.style.maxHeight = isExpanded ? '300px' : 'none';
                  expandBtn.textContent = isExpanded ? '📄 Expand' : '📄 Collapse';
                }
              };
            }
          }, 0);
        };
      }

      return; // Exit early and wait for complete definition
    }
    console.log('Vega-Lite: Past shouldWaitForComplete check, about to declare vegaSpec');
    console.log('Vega-Lite: Proceeding with spec processing...');
    let vegaSpec: any;

    // CRITICAL PREPROCESSING: Fix common issues that cause "Cannot read properties of undefined (reading 'type')"
    const preprocessVegaSpec = (rawSpec: any): any => {
      if (!rawSpec || typeof rawSpec !== 'object') {
        return rawSpec;
      }

      const spec = JSON.parse(JSON.stringify(rawSpec)); // Deep clone

      // Detect Vega-only transforms that Vega-Lite will silently ignore.
      // If found, return the spec unmodified — running our preprocessing on a spec
      // Vega v5 specs must bypass all Vega-Lite transforms — they use marks/signals/data
      // at the top level and vega-embed renders them natively via the $schema URL.
      if (spec.$schema && typeof spec.$schema === 'string' &&
        spec.$schema.includes('/vega/') && !spec.$schema.includes('/vega-lite/')) {
        console.info('🔧 VEGA-PREPROCESS: Vega v5 spec — skipping Vega-Lite preprocessing');
        return spec;
      }

      // whose data pipeline will be dropped causes cascading destruction of encodings.
      const vegaOnlyTransforms = [
        'stratify', 'partition', 'treemap', 'tree', 'pack', 'nest',
        'force', 'voronoi', 'contour', 'isocontour', 'linkpath',
        'pie', 'label', 'crossfilter', 'resolvefilter', 'kde2d'
      ];
      if (spec.transform && Array.isArray(spec.transform)) {
        const vegaTransforms = spec.transform.filter((t: any) =>
          t.type && vegaOnlyTransforms.includes(t.type)
        );
        if (vegaTransforms.length > 0) {
          console.warn(`🔧 VEGA-PREPROCESS: Spec uses Vega-only transforms (${vegaTransforms.map((t: any) => t.type).join(', ')}). Skipping preprocessing to avoid mangling the spec.`);
          return spec;
        }
      }

      console.info('🔧 VEGA-PREPROCESS: Starting comprehensive preprocessing');

      // Fix 0.02 (D-315): a repeat operator whose inner spec places a
      // `{repeat: ...}` reference in a TRANSFORM position (e.g. a regression /
      // density / window field) is not substituted by Vega-Lite and hangs the
      // renderer. Expand such repeats into an explicit concat of concrete,
      // fully-substituted sub-specs before any other processing runs.
      const repeatExpanded = expandRepeatRefsInTransforms(spec);
      if (repeatExpanded !== spec) {
        return preprocessVegaSpec(repeatExpanded);
      }

      // Fix 0.05: datum/field channel swap (see fixDatumFieldSwap).
      // Apply to top-level encoding
      fixDatumFieldSwap(spec.encoding);

      // Apply to each layer
      if (spec.layer && Array.isArray(spec.layer)) {
        spec.layer.forEach((layer: any) => fixDatumFieldSwap(layer.encoding));
      }
      // Apply to concat/facet sub-specs
      if (spec.hconcat) spec.hconcat.forEach((s: any) => {
        fixDatumFieldSwap(s.encoding);
        if (s.layer) s.layer.forEach((l: any) => fixDatumFieldSwap(l.encoding));
      });
      if (spec.vconcat) spec.vconcat.forEach((s: any) => {
        fixDatumFieldSwap(s.encoding);
        if (s.layer) s.layer.forEach((l: any) => fixDatumFieldSwap(l.encoding));
      });

      // Fix 0.1: Repair malformed gradient objects in mark properties
      // LLMs generate invalid gradient syntax like: {"#4ecdc4": "linear", "x1": 1, "stops": [...]}
      // Vega-Lite expects: {"gradient": "linear", "x1": 0, "y1": 0, "x2": 0, "y2": 1, "stops": [...]}
      const fixMalformedGradient = (markObj: any): any => {
        if (!markObj || typeof markObj !== 'object') return markObj;

        const gradientProps = ['color', 'fill', 'stroke'];
        for (const prop of gradientProps) {
          const val = markObj[prop];
          if (!val || typeof val !== 'object' || typeof val === 'string') continue;

          // Detect gradient-like objects that have stops but missing/wrong "gradient" key
          const hasStops = Array.isArray(val.stops) && val.stops.length > 0;
          const hasValidGradient = val.gradient === 'linear' || val.gradient === 'radial';

          if (hasStops && !hasValidGradient) {
            console.info(`🔧 GRADIENT-FIX: Detected malformed gradient in mark.${prop}`);

            // Try to salvage: build a proper gradient from the stops
            const cleanGradient: any = {
              gradient: 'linear',
              x1: typeof val.x1 === 'number' ? val.x1 : 0,
              y1: typeof val.y1 === 'number' ? val.y1 : 0,
              x2: typeof val.x2 === 'number' ? val.x2 : 0,
              y2: typeof val.y2 === 'number' ? val.y2 : 1,
              stops: val.stops.filter((s: any) =>
                s && typeof s.offset === 'number' && typeof s.color === 'string'
              ),
            };

            if (cleanGradient.stops.length >= 2) {
              markObj[prop] = cleanGradient;
              console.info(`🔧 GRADIENT-FIX: Repaired gradient in mark.${prop}`);
            } else {
              // Fall back to first valid color from stops
              const fallback = val.stops.find((s: any) => typeof s.color === 'string')?.color || '#888888';
              markObj[prop] = fallback;
              console.info(`🔧 GRADIENT-FIX: Gradient in mark.${prop} not repairable; using flat ${fallback}`);
            }
          }
        }
        return markObj;
      };

      if (spec.mark && typeof spec.mark === 'object') {
        fixMalformedGradient(spec.mark);
        // Also fix nested line property (area marks use mark.line.color for the stroke)
        if (spec.mark.line && typeof spec.mark.line === 'object') {
          fixMalformedGradient(spec.mark.line);
        }
      }
      if (spec.layer && Array.isArray(spec.layer)) {
        spec.layer.forEach((layer: any) => {
          if (layer.mark && typeof layer.mark === 'object') {
            fixMalformedGradient(layer.mark);
            if (layer.mark.line && typeof layer.mark.line === 'object') {
              fixMalformedGradient(layer.mark.line);
            }
          }
        });
      }

      // Fix 0.2: Preserve data order for nominal x-axis
      // LLMs use nominal type for ordered categories (e.g., cosmic epochs, process steps).
      // Nominal sorts alphabetically by default, losing the intended order.
      if (spec.encoding?.x?.type === 'nominal' && !spec.encoding.x.sort && spec.data?.values) {
        const xField = spec.encoding.x.field;
        if (xField) {
          const dataOrder = spec.data.values
            .map((d: any) => d[xField])
            .filter((v: any, i: number, arr: any[]) => arr.indexOf(v) === i);
          if (dataOrder.length > 1 && dataOrder.length <= 100) {
            spec.encoding.x.sort = dataOrder;
            console.info(`🔧 NOMINAL-SORT-FIX: Preserved data order for x-axis field "${xField}":`, dataOrder);
          }
        }
      }

      // Fix 0.25: Area marks with fold transforms on categorical x-axis
      //
      // Two issues that commonly co-occur in LLM-generated area charts:
      //
      // A) nominal → ordinal: Area marks interpolate between points and
      //    need an ordered axis.  Convert to 'ordinal' so paths render.
      //
      // B) Explicit y-domain + fold: Vega-Lite fails to render area
      //    paths when an explicit y scale domain is combined with fold
      //    transforms on categorical (ordinal/nominal) x-axes with
      //    enough categories.  Remove the explicit domain and let
      //    Vega-Lite auto-scale; add stack:null so overlapping areas
      //    are layered rather than stacked.
      {
        const markType = typeof spec.mark === 'string' ? spec.mark : spec.mark?.type;
        const hasFold = spec.transform?.some((t: any) => t.fold);
        const hasColorEncoding = spec.encoding?.color?.field;

        if (markType === 'area' && hasFold && hasColorEncoding) {
          // Sub-fix A: nominal → ordinal for area marks
          if (spec.encoding?.x?.type === 'nominal') {
            console.info('🔧 AREA-FOLD-FIX: Converting x-axis from nominal to ordinal for area mark');
            spec.encoding.x.type = 'ordinal';
          }

          // Sub-fix B: remove explicit y-domain that breaks area paths
          const yEnc = spec.encoding?.y;
          if (yEnc?.scale?.domain && (spec.encoding?.x?.type === 'ordinal' || spec.encoding?.x?.type === 'nominal')) {
            console.info(`🔧 AREA-FOLD-FIX: Removing explicit y-domain ${JSON.stringify(yEnc.scale.domain)} that breaks area rendering with fold+categorical x`);
            delete yEnc.scale.domain;
            // Clean up empty scale object
            if (yEnc.scale && Object.keys(yEnc.scale).length === 0) {
              delete yEnc.scale;
            }
          }

          // Sub-fix C: disable default stacking for overlapping areas
          if (yEnc && yEnc.stack !== false && yEnc.stack !== null) {
            console.info('🔧 AREA-FOLD-FIX: Disabling stacking for area+fold chart');
            yEnc.stack = null;
          }
        }
      }

      // Fix 0.3: Handle row/column faceting with binning where some facets have very few points
      // This causes data to disappear (e.g., Category C with only 2 points)
      // Solution: Auto-convert to overlay layout when sample sizes are too small
      if ((spec.row || spec.column) && spec.encoding && spec.data?.values) {
        const xHasBin = spec.encoding.x?.bin === true || (typeof spec.encoding.x?.bin === 'object');
        const yHasBin = spec.encoding.y?.bin === true || (typeof spec.encoding.y?.bin === 'object');
        const xHasCountAggregate = spec.encoding.x?.aggregate === 'count';
        const yHasCountAggregate = spec.encoding.y?.aggregate === 'count';

        const isHistogramPattern = (xHasBin && yHasCountAggregate) || (yHasBin && xHasCountAggregate);

        if (isHistogramPattern) {
          const facetField = spec.row?.field || spec.column?.field;

          if (facetField) {
            // Check sample size per facet
            const facetCounts: Record<string, number> = {};
            spec.data.values.forEach((d: any) => {
              const facetValue = d[facetField];
              facetCounts[facetValue] = (facetCounts[facetValue] || 0) + 1;
            });

            const minSampleSize = Math.min(...Object.values(facetCounts));
            const avgSampleSize = Object.values(facetCounts).reduce((a, b) => a + b, 0) / Object.keys(facetCounts).length;

            console.info('🔧 FACET-BIN-FIX: Histogram with faceting detected', {
              facetField,
              facetCounts,
              minSampleSize,
              avgSampleSize
            });

            // If any facet has < 3 points, or average is < 5, convert to overlay
            if (minSampleSize < 3 || avgSampleSize < 5) {
              console.info('🔧 FACET-BIN-FIX: Small sample sizes detected, converting to overlay layout for better visibility');

              const countAxis = xHasBin ? 'y' : 'x';
              const binAxis = xHasBin ? 'x' : 'y';
              const binConfig = spec.encoding[binAxis].bin;

              // Calculate bin extent from full data if not specified
              let binParams = binConfig;
              if (binConfig === true || !binConfig.extent) {
                const binField = spec.encoding[binAxis].field;
                const values = spec.data.values
                  .map((d: any) => d[binField])
                  .filter((v: any) => typeof v === 'number' && !isNaN(v));

                const minVal = Math.min(...values);
                const maxVal = Math.max(...values);
                const range = maxVal - minVal;
                const padding = range * 0.05;

                binParams = {
                  extent: [minVal - padding, maxVal + padding],
                  step: Math.max(1, Math.ceil(range / 15))
                };
              }

              // Convert to overlay layout
              const newSpec = {
                ...spec,
                row: undefined,
                column: undefined,
                mark: {
                  type: 'bar',
                  opacity: 0.6
                },
                encoding: {
                  ...spec.encoding,
                  [binAxis]: {
                    ...spec.encoding[binAxis],
                    bin: binParams
                  },
                  [countAxis]: {
                    aggregate: 'count',
                    type: 'quantitative',
                    stack: null,
                    title: 'Count'
                  },
                  color: {
                    field: facetField,
                    type: 'nominal',
                    title: facetField.charAt(0).toUpperCase() + facetField.slice(1)
                  }
                }
              };

              console.info('🔧 FACET-BIN-FIX: Converted to overlay layout - all categories will be visible');
              return preprocessVegaSpec(newSpec);
            }
          }
        }
      }

      // Fix 0.5: Auto-detect and fix fold transforms missing 'as' parameter  
      if (spec.transform && spec.transform.some((t: any) => t.fold && !t.as)) {
        console.info('🔧 VEGA-PREPROCESS: Found fold transform without "as" parameter');

        const foldTransform = spec.transform.find((t: any) => t.fold && !t.as);
        if (foldTransform && spec.data?.values && Array.isArray(spec.data.values) && spec.data.values.length > 0) {
          // Get fields available in the original data
          const originalDataFields = new Set(Object.keys(spec.data.values[0]));
          console.info('🔧 FOLD-AS-FIX: Original data fields:', Array.from(originalDataFields));

          // Collect all field names referenced in encodings
          const referencedFields = new Set<string>();
          if (spec.encoding) {
            Object.values(spec.encoding).forEach((encoding: any) => {
              if (encoding?.field) {
                referencedFields.add(encoding.field);
              }
            });
          }

          // Also check layer encodings
          if (spec.layer) {
            spec.layer.forEach((layer: any) => {
              if (layer.encoding) {
                Object.values(layer.encoding).forEach((encoding: any) => {
                  if (encoding?.field) {
                    referencedFields.add(encoding.field);
                  }
                });
              }
            });
          }

          console.info('🔧 FOLD-AS-FIX: Referenced fields in encodings:', Array.from(referencedFields));

          // Find fields that are referenced but don't exist in original data
          // These are likely the intended output fields from the fold transform
          const missingFields = Array.from(referencedFields).filter(
            field => !originalDataFields.has(field)
          );

          console.info('🔧 FOLD-AS-FIX: Fields referenced but not in data:', missingFields);

          // If we found missing fields, use them as the 'as' parameter
          if (missingFields.length > 0) {
            // Fold transform outputs two fields: key field (category name) and value field (numeric value)
            // Try to identify which is which based on common naming patterns
            const keyFieldCandidates = missingFields.filter(f =>
              !f.includes('value') && !f.includes('amount') && !f.includes('count') && !f.includes('score')
            );
            const valueFieldCandidates = missingFields.filter(f =>
              f.includes('value') || f.includes('amount') || f.includes('count') || f.includes('score')
            );

            const keyField = keyFieldCandidates[0] || missingFields[0] || 'key';
            const valueField = valueFieldCandidates[0] || missingFields[1] || 'value';

            foldTransform.as = [keyField, valueField];
            console.info(`🔧 FOLD-AS-FIX: Added 'as' parameter to fold transform: ["${keyField}", "${valueField}"]`);
          } else {
            console.info('🔧 FOLD-AS-FIX: No missing fields found in encoding, adding default ["key", "value"]');
            foldTransform.as = ['key', 'value'];
          }
        }
      }

      // Fix 3.8: pre-logged field on a small domain -> real log scale (see convertManualLogAxes).
      convertManualLogAxes(spec).forEach(msg => { console.info(`🔧 LOG-SCALE-FIX: ${msg}`); });

      // Fix 1: Remove problematic shape encodings entirely - this is the most common cause
      if (spec.encoding?.shape) {
        console.info('🔧 VEGA-PREPROCESS: Found shape encoding, analyzing...');
        const shapeEnc = spec.encoding.shape;

        // Remove shape encoding in these problematic cases:
        let shouldRemoveShape = false;

        if (shapeEnc.type === 'ordinal' && spec.data?.values) {
          const fieldValues = spec.data.values.map((d: any) => d[shapeEnc.field]).filter((v: any) => v !== undefined);
          const isNumeric = fieldValues.length > 0 && fieldValues.every((v: any) => typeof v === 'number');
          if (isNumeric) {
            console.info('🔧 VEGA-PREPROCESS: Removing ordinal shape encoding with numeric data');
            shouldRemoveShape = true;
          }
        }

        if (shapeEnc.scale?.range?.some((s: any) => typeof s === 'string' && s.includes('triangle'))) {
          console.info('🔧 VEGA-PREPROCESS: Removing shape encoding with problematic triangle shapes');
          shouldRemoveShape = true;
        }

        if (!shapeEnc.field || !spec.data?.values) {
          console.info('🔧 VEGA-PREPROCESS: Removing shape encoding with missing field or data');
          shouldRemoveShape = true;
        }

        if (shouldRemoveShape) {
          console.info('🔧 VEGA-PREPROCESS: Removing problematic shape encoding');
          delete spec.encoding.shape;
        }
      }

      // Fix 1.5: Fix fold transform field name mismatches
      if (spec.transform && spec.transform.some((t: any) => t.fold) && spec.encoding) {
        const foldTransform = spec.transform.find((t: any) => t.fold);
        if (foldTransform && foldTransform.as) {
          const keyField = foldTransform.as[0] || 'key';
          const valueField = foldTransform.as[1] || 'value';

          Object.keys(spec.encoding).forEach(channel => {
            const channelSpec = spec.encoding[channel];
            if (channelSpec && channelSpec.field) {
              // Fix "value" -> actual value field name from fold transform
              if (channelSpec.field === 'value' && valueField !== 'value') {
                console.info(`🔧 FOLD-FIX: Fixed fold transform field mismatch: "value" -> "${valueField}" in ${channel} encoding`);
                channelSpec.field = valueField;
              }
              // Fix "key" -> actual key field name from fold transform
              if (channelSpec.field === 'key' && keyField !== 'key') {
                console.info(`🔧 FOLD-FIX: Fixed fold transform field mismatch: "key" -> "${keyField}" in ${channel} encoding`);
                channelSpec.field = keyField;
              }
              // Fix "dimension" -> actual key field name from fold transform (common in parallel coordinates)
              if (channelSpec.field === 'dimension' && keyField !== 'dimension') {
                console.info(`🔧 FOLD-FIX: Fixed fold transform field mismatch: "dimension" -> "${keyField}" in ${channel} encoding`);
                channelSpec.field = keyField;
              }
            }
          });
        }
      }

      // Fix 1.6: Handle encodings that reference non-existent fields after fold transform
      // This fixes population pyramids and similar charts where encodings use semantic names
      // (like 'gender', 'signed_population') instead of fold output names ('key', 'value')
      if (spec.transform && spec.transform.some((t: any) => t.fold && t.as)) {
        const foldTransform = spec.transform.find((t: any) => t.fold && t.as);
        if (foldTransform && spec.encoding && spec.data?.values && spec.data.values.length > 0) {
          const [foldKeyField, foldValueField] = foldTransform.as;
          console.info(`🔧 FOLD-FIELD-MAP-FIX: Fold transform outputs ["${foldKeyField}", "${foldValueField}"]`);

          // Get fields available in original data (before fold)
          const originalDataFields = new Set(Object.keys(spec.data.values[0]));
          // A field some transform produces exists too (calculate, bin,
          // timeUnit, window, aggregate, ...).  Treating only raw columns and
          // fold outputs as real rewrote `color.field: "Stage"` from a
          // calculate back to the fold key, so the legend showed column names
          // instead of the author's labels.
          const addAs = (as: any) => {
            for (const a of Array.isArray(as) ? as : [as]) if (typeof a === 'string') originalDataFields.add(a);
          };
          for (const t of spec.transform) {
            if (!t || typeof t !== 'object') continue;
            addAs(t.as);
            for (const key of ['aggregate', 'window', 'joinaggregate']) {
              if (Array.isArray(t[key])) t[key].forEach((op: any) => addAs(op?.as));
            }
          }
          console.info('🔧 FOLD-FIELD-MAP-FIX: Original data fields:', Array.from(originalDataFields));

          // Check each encoding channel for non-existent field references
          Object.keys(spec.encoding).forEach(channel => {
            const channelSpec = spec.encoding[channel];
            if (!channelSpec?.field) return;

            const referencedField = channelSpec.field;

            // If the field doesn't exist in original data AND doesn't match fold output names
            if (!originalDataFields.has(referencedField) &&
              referencedField !== foldKeyField &&
              referencedField !== foldValueField) {
              console.info(`🔧 FOLD-FIELD-MAP-FIX: Channel "${channel}" references non-existent field "${referencedField}"`);

              // Determine if this should map to key or value field
              // Heuristic: fields that sound like categories/types -> key field
              //            fields that sound like numeric values -> value field
              const categoryPatterns = ['gender', 'type', 'category', 'key', 'group', 'series', 'class'];
              const valuePatterns = ['population', 'value', 'amount', 'count', 'total', 'sum', 'size'];

              const looksLikeCategory = categoryPatterns.some(pattern =>
                referencedField.toLowerCase().includes(pattern)
              );
              const looksLikeValue = valuePatterns.some(pattern =>
                referencedField.toLowerCase().includes(pattern)
              );

              if (looksLikeCategory && !looksLikeValue) {
                // Map to key field
                console.info(`🔧 FOLD-FIELD-MAP-FIX: Mapping "${referencedField}" -> "${foldKeyField}" (category pattern)`);
                channelSpec.field = foldKeyField;
              } else if (looksLikeValue || channel === 'x' || channel === 'y') {
                // Map to value field (also default for x/y axes)
                console.info(`🔧 FOLD-FIELD-MAP-FIX: Mapping "${referencedField}" -> "${foldValueField}" (value pattern)`);
                channelSpec.field = foldValueField;
              } else {
                // Default fallback: color/detail -> key, x/y -> value
                const mappedField = ['color', 'detail', 'row', 'column'].includes(channel) ? foldKeyField : foldValueField;
                console.info(`🔧 FOLD-FIELD-MAP-FIX: Mapping "${referencedField}" -> "${mappedField}" (channel default)`);
                channelSpec.field = mappedField;
              }
            }
          });
        }
      }

      // Fix 1.75: Convert boolean values to strings in data
      if (spec.data?.values && Array.isArray(spec.data.values)) {
        spec.data.values = spec.data.values.map((row: any) => {
          const newRow = { ...row };
          Object.keys(newRow).forEach(key => {
            if (typeof newRow[key] === 'boolean') {
              newRow[key] = newRow[key] ? 'Yes' : 'No';
            }
          });
          return newRow;
        });
        console.info('🔧 VEGA-PREPROCESS: Converted boolean values to strings');
      }

      // Fix 1.8: Convert boolean values in hconcat/vconcat/layer specs
      const processNestedSpecs = (specs: any[]) => {
        specs.forEach((nestedSpec: any) => {
          if (nestedSpec.data?.values && Array.isArray(nestedSpec.data.values)) {
            nestedSpec.data.values = nestedSpec.data.values.map((row: any) => {
              const newRow = { ...row };
              Object.keys(newRow).forEach(key => {
                if (typeof newRow[key] === 'boolean') {
                  newRow[key] = newRow[key] ? 'Yes' : 'No';
                }
              });
              return newRow;
            });
          }
        });
      };

      if (spec.hconcat) processNestedSpecs(spec.hconcat);
      if (spec.vconcat) processNestedSpecs(spec.vconcat);
      if (spec.layer) processNestedSpecs(spec.layer);

      // Fix 1.85: Keep scale domains consistent with the boolean->string data
      // rewrite performed by Fixes 1.75/1.8 above.
      //
      // Those fixes convert boolean DATA values to 'Yes'/'No' but leave an
      // authored scale.domain of [false, true] untouched. The domain then no
      // longer matches any value in the data, every scale lookup returns
      // undefined, and marks render with no fill at all — a blank chart with
      // correct axes. This pass applies the same mapping to scale domains so
      // the two halves agree.
      //
      // Applied to every channel, not just color: a boolean domain on x/y or
      // any other channel has exactly the same failure mode.
      const convertBooleanScaleDomains = (view: any): void => {
        if (!view || typeof view !== 'object') return;

        if (view.encoding) {
          Object.keys(view.encoding).forEach(channel => {
            const domain = view.encoding[channel]?.scale?.domain;
            if (Array.isArray(domain) && domain.some((v: any) => typeof v === 'boolean')) {
              view.encoding[channel].scale.domain = domain.map((v: any) =>
                typeof v === 'boolean' ? (v ? 'Yes' : 'No') : v);
              console.info(
                `🔧 VEGA-PREPROCESS: Converted boolean ${channel} scale domain ` +
                `to strings to match the converted data values`
              );
            }
          });
        }

        ['layer', 'hconcat', 'vconcat', 'concat'].forEach(key => {
          if (Array.isArray(view[key])) view[key].forEach(convertBooleanScaleDomains);
        });
        if (view.spec) convertBooleanScaleDomains(view.spec);
      };

      convertBooleanScaleDomains(spec);

      // Fix 1.9: Convert deprecated 'ordinal' type to 'nominal'
      const convertOrdinalToNominal = (encoding: any) => {
        if (!encoding) return;
        Object.keys(encoding).forEach(channel => {
          const channelSpec = encoding[channel];
          if (Array.isArray(channelSpec)) {
            channelSpec.forEach(c => {
              if (c?.type === 'ordinal') {
                c.type = 'nominal';
                console.info(`🔧 VEGA-PREPROCESS: Converted ${channel} type from ordinal to nominal`);
              }
            });
          } else if (channelSpec?.type === 'ordinal') {
            channelSpec.type = 'nominal';
            console.info(`🔧 VEGA-PREPROCESS: Converted ${channel} type from ordinal to nominal`);
          }
        });
      };

      convertOrdinalToNominal(spec.encoding);
      if (spec.hconcat) spec.hconcat.forEach((s: any) => convertOrdinalToNominal(s.encoding));
      if (spec.vconcat) spec.vconcat.forEach((s: any) => convertOrdinalToNominal(s.encoding));
      if (spec.layer) spec.layer.forEach((s: any) => convertOrdinalToNominal(s.encoding));

      // Fix 1.92: Sort numeric-prefixed nominal categories by magnitude.
      //
      // A nominal scale sorts its domain lexically, so size/bucket labels like
      // '150 B', '300 B', '1500 B' come out as 150, 1500, 300 — the largest
      // value lands second and the chart reads as noise rather than a trend.
      //
      // Guards, so this never reorders a genuinely alphabetical axis:
      //  - every category must begin with a number,
      //  - lexical and numeric order must actually disagree,
      //  - an authored \`sort\` is always left alone.
      const NUMERIC_PREFIX_RE = /^\s*-?\d+(?:\.\d+)?/;

      const fixNumericNominalSort = (view: any, inheritedData?: any[]): void => {
        if (!view || typeof view !== 'object') return;
        const values = view.data?.values || inheritedData;

        if (view.encoding && Array.isArray(values)) {
          ['x', 'y'].forEach(channel => {
            const channelSpec = view.encoding[channel];
            if (!channelSpec?.field ||
                channelSpec.type !== 'nominal' ||
                channelSpec.sort !== undefined) return;

            const unique = [...new Set(
              values.map((row: any) => row?.[channelSpec.field])
                    .filter((v: any) => typeof v === 'string')
            )];
            if (unique.length < 2) return;
            if (!unique.every((v: any) => NUMERIC_PREFIX_RE.test(v))) return;

            const numeric = [...unique].sort((a: any, b: any) =>
              parseFloat(a.match(NUMERIC_PREFIX_RE)![0]) -
              parseFloat(b.match(NUMERIC_PREFIX_RE)![0]));

            if (JSON.stringify([...unique].sort()) === JSON.stringify(numeric)) return;

            channelSpec.sort = numeric;
            console.info(
              `🔧 VEGA-PREPROCESS: Sorted ${channel} nominal domain numerically ` +
              `(lexical order put larger values out of sequence)`
            );
          });
        }

        ['layer', 'hconcat', 'vconcat', 'concat'].forEach(key => {
          if (Array.isArray(view[key])) {
            view[key].forEach((child: any) => fixNumericNominalSort(child, values));
          }
        });
        if (view.spec) fixNumericNominalSort(view.spec, values);
      };

      fixNumericNominalSort(spec, spec.data?.values);

      // Fix 1.91: Fix color legends showing hex codes instead of meaningful labels
      const fixColorLegendLabels = (encoding: any, dataValues: any[]) => {
        if (!encoding || !dataValues || dataValues.length === 0) return;

        ['color', 'fill', 'stroke'].forEach(channel => {
          const channelSpec = encoding[channel];
          if (channelSpec?.field && channelSpec?.type === 'nominal') {
            // Respect explicit identity mapping (scale: null) and hidden legends (legend: null)
            if (channelSpec.scale === null || channelSpec.legend === null) {
              console.info(`🔧 LEGEND-LABEL-FIX: Skipping ${channel} - has explicit scale:null or legend:null`);
              return;
            }
            // Check if the field contains literal color values (hex codes)
            const fieldValues = [...new Set(dataValues.map(d => d[channelSpec.field]))].filter(v => v !== null && v !== undefined);
            const hasHexColors = fieldValues.some(value =>
              typeof value === 'string' && /^#[0-9A-Fa-f]{6}$/.test(value)
            );

            if (hasHexColors) {
              console.info(`🔧 LEGEND-LABEL-FIX: Color field "${channelSpec.field}" contains hex codes, switching to meaningful field for legend`);

              // Find a more meaningful field for legend labels
              const meaningfulFields = ['rating', 'label', 'name', 'category', 'type', 'status', 'group'];
              const labelField = meaningfulFields.find(field =>
                dataValues.length > 0 && dataValues[0].hasOwnProperty(field)
              );

              if (labelField) {
                // Create mapping from meaningful label to color
                const labelToColor = new Map();
                dataValues.forEach(d => {
                  if (d[channelSpec.field] && d[labelField]) {
                    labelToColor.set(d[labelField], d[channelSpec.field]);
                  }
                });

                // Get unique labels and their corresponding colors
                const uniqueLabels = [...new Set(dataValues.map(d => d[labelField]).filter(v => v !== null && v !== undefined))];
                const colorRange = uniqueLabels.map(label => labelToColor.get(label));

                // Update encoding to use the meaningful field with proper color mapping
                channelSpec.field = labelField;
                channelSpec.scale = {
                  domain: uniqueLabels,
                  range: colorRange,
                  type: 'ordinal'
                };

                console.info(`🔧 LEGEND-LABEL-FIX: Switched to meaningful field "${labelField}" with color mapping:`,
                  uniqueLabels.map((label, i) => `${label} -> ${colorRange[i]}`));
              }
            }
          }
        });
      };

      if (spec.data?.values) {
        fixColorLegendLabels(spec.encoding, spec.data.values);
      }
      if (spec.hconcat) {
        spec.hconcat.forEach((s: any) => {
          const dataValues = s.data?.values || spec.data?.values;
          if (dataValues) fixColorLegendLabels(s.encoding, dataValues);
        });
      }
      if (spec.vconcat) {
        spec.vconcat.forEach((s: any) => {
          const dataValues = s.data?.values || spec.data?.values;
          if (dataValues) fixColorLegendLabels(s.encoding, dataValues);
        });
      }
      if (spec.layer) {
        spec.layer.forEach((s: any) => {
          const dataValues = s.data?.values || spec.data?.values;
          if (dataValues) fixColorLegendLabels(s.encoding, dataValues);
        });
      }

      // Fix 1.92 / D-263: Remove redundant color legends when the categorical
      // field is already on an axis — but preserve an explicitly authored
      // legend. Delegates to the exported, unit-tested hideRedundantColorLegend.
      const removeRedundantColorLegends = (encoding: any) => {
        if (hideRedundantColorLegend(encoding)) {
          console.info(`🔧 LEGEND-REMOVE-FIX: Color field "${encoding.color.field}" is redundant with axis, hiding legend`);
        } else if (encoding?.color?.field && encoding.color.legend !== undefined &&
          (encoding.color.field === encoding.x?.field || encoding.color.field === encoding.y?.field)) {
          console.info(`🔧 LEGEND-REMOVE-FIX: Color field "${encoding.color.field}" is redundant with axis, but an explicit legend was authored — preserving it`);
        }
      };

      removeRedundantColorLegends(spec.encoding);
      if (spec.hconcat) {
        spec.hconcat.forEach((s: any) => removeRedundantColorLegends(s.encoding));
      }
      if (spec.vconcat) {
        spec.vconcat.forEach((s: any) => removeRedundantColorLegends(s.encoding));
      }
      if (spec.layer) {
        spec.layer.forEach((s: any) => removeRedundantColorLegends(s.encoding));
      }

      // Fix literal color values being used as field references
      const fixLiteralColorFields = (encoding: any, dataValues: any[]) => {
        if (!encoding || !dataValues || dataValues.length === 0) return;

        ['color', 'fill', 'stroke'].forEach(channel => {
          const channelSpec = encoding[channel];
          if (channelSpec?.field && channelSpec?.type === 'nominal') {
            // Respect explicit identity mapping (scale: null)
            if (channelSpec.scale === null) {
              console.info(`🔧 LITERAL-COLOR-FIX: Skipping ${channel} - has explicit scale:null (identity mapping)`);
              return;
            }
            // Check if the field contains literal color values (hex codes)
            const fieldValues = [...new Set(dataValues.map(d => d[channelSpec.field]))].filter(v => v !== null && v !== undefined);
            const hasHexColors = fieldValues.some(value =>
              typeof value === 'string' && /^#[0-9A-Fa-f]{6}$/.test(value)
            );

            if (hasHexColors) {
              console.info(`🔧 LITERAL-COLOR-FIX: Converting literal color field "${channelSpec.field}" in ${channel} channel`);

              // Create a proper scale mapping the field values to themselves as colors
              channelSpec.scale = {
                domain: fieldValues,
                range: fieldValues, // Use the hex values as the actual colors
                type: 'ordinal'
              };

              // Update legend to show meaningful labels if possible
              if (channelSpec.legend === undefined) {
                // Try to find a more meaningful field for legend labels
                const meaningfulFields = ['signal', 'type', 'category', 'label', 'name'];
                const labelField = meaningfulFields.find(field =>
                  dataValues.length > 0 && dataValues[0].hasOwnProperty(field)
                );

                if (labelField) {
                  // Create mapping from color to meaningful label
                  const colorToLabel = new Map();
                  dataValues.forEach(d => {
                    if (d[channelSpec.field] && d[labelField]) {
                      colorToLabel.set(d[channelSpec.field], d[labelField]);
                    }
                  });

                  // Update domain and range to use meaningful labels
                  const uniqueLabels = [...new Set(Array.from(colorToLabel.values()))];
                  const labelToColor = new Map();
                  colorToLabel.forEach((label, color) => {
                    labelToColor.set(label, color);
                  });

                  channelSpec.scale.domain = uniqueLabels;
                  channelSpec.scale.range = uniqueLabels.map(label => labelToColor.get(label));
                  channelSpec.field = labelField;

                  console.info(`🔧 LITERAL-COLOR-FIX: Switched to meaningful field "${labelField}" with proper color mapping`);
                }
              }
            }
          }
        });
      };

      // Fix grid-based layouts with overlapping elements and poor axis labeling
      const fixGridLayoutIssues = (spec: any) => {
        if (!spec.layer || !Array.isArray(spec.layer) || !spec.data?.values) return;

        const dataValues = spec.data.values;

        // Check if this looks like a grid layout (has x,y coordinates and multiple layers)
        const hasGridCoordinates = dataValues.every(d =>
          typeof d.x === 'number' && typeof d.y === 'number'
        );

        if (!hasGridCoordinates) return;

        console.info('🔧 GRID-LAYOUT-FIX: Detected grid-based layout with overlapping elements');

        // Check for layers that use the same x/y fields but with different ranges (causing overlap)
        const hasOverlappingRanges = spec.layer.some((layer, i) => {
          if (!layer.encoding?.x?.field || !layer.encoding?.y?.field) return false;

          return spec.layer.some((otherLayer, j) => {
            if (i >= j || !otherLayer.encoding?.x?.field || !otherLayer.encoding?.y?.field) return false;

            const sameFields = layer.encoding.x.field === otherLayer.encoding.x.field &&
              layer.encoding.y.field === otherLayer.encoding.y.field;
            const differentRanges = JSON.stringify(layer.encoding.x.scale?.range) !==
              JSON.stringify(otherLayer.encoding.x.scale?.range);

            return sameFields && differentRanges;
          });
        });

        if (hasOverlappingRanges) {
          console.info('🔧 GRID-LAYOUT-FIX: Found overlapping ranges, standardizing positioning');

          // Get unique x and y values to determine grid dimensions
          const uniqueX = [...new Set(dataValues.map(d => d.x))].sort((a, b) => (a as number) - (b as number));
          const uniqueY = [...new Set(dataValues.map(d => d.y))].sort((a, b) => (a as number) - (b as number));

          // Find the best fields to use for meaningful axis labels (generic approach)
          const availableFields = Object.keys(dataValues[0] || {});
          const xLabelField = availableFields.find(field =>
            field !== 'x' && field !== 'y' && field !== 'color' &&
            dataValues.every(d => d.x !== undefined && d[field] !== undefined)
          ) || 'x';
          const yLabelField = availableFields.find(field =>
            field !== 'x' && field !== 'y' && field !== 'color' && field !== xLabelField &&
            dataValues.every(d => d.y !== undefined && d[field] !== undefined)
          ) || 'y';

          console.info('🔧 GRID-LAYOUT-FIX: Grid dimensions:', { uniqueX, uniqueY, xLabelField, yLabelField });

          // Calculate proper spacing for grid
          const cellWidth = Math.max(100, (spec.width || 600) / (uniqueX.length + 1));
          const cellHeight = Math.max(60, (spec.height || 400) / (uniqueY.length + 1));

          // Standardize all layers to use the same consistent positioning
          spec.layer.forEach((layer, index) => {
            // Handle rectangle layer (usually first layer with fill encoding)
            if (layer.encoding?.x?.field === 'x' && layer.encoding?.fill) {
              // Fix mark sizing to ensure consistent rectangle dimensions
              // Remove explicit width/height and let ordinal bands handle sizing
              const { width, height, ...markProps } = layer.mark;
              layer.mark = {
                ...markProps,
                type: 'rect'
              };

              console.info('🔧 GRID-LAYOUT-FIX: Removed explicit width/height from rect mark to use ordinal bands');
            }

            // Update encoding for any layer using x/y coordinates
            if (layer.encoding?.x?.field === 'x') {

              layer.encoding.x = {
                field: xLabelField,
                type: 'ordinal',
                axis: index === 0 ? {
                  title: xLabelField.charAt(0).toUpperCase() + xLabelField.slice(1).replace('_', ' '),
                  labelAngle: -45,
                  labelLimit: 120,
                  labelPadding: 10,
                  titlePadding: 15,
                  offset: 5,
                  grid: false,
                  ticks: true,
                  labelFontSize: 10
                } : {
                  labels: false, ticks: false, title: null, grid: false
                }
              };
              layer.encoding.y = {
                field: yLabelField,
                type: 'ordinal',
                axis: index === 0 ? {
                  title: yLabelField.charAt(0).toUpperCase() + yLabelField.slice(1).replace('_', ' '),
                  labelAngle: 0,
                  labelPadding: 10,
                  titlePadding: 15,
                  offset: 5,
                  grid: false,
                  ticks: true,
                  labelFontSize: 11
                } : {
                  labels: false, ticks: false, title: null, grid: false
                }
              };
            }
            // Handle text layers - remove them entirely as they'll be redundant with proper axis labels
            if (layer.mark?.type === 'text') {
              // Check if this text layer shows symbols or other meaningful data
              const textField = layer.encoding?.text?.field;
              if (textField && textField !== xLabelField && textField !== yLabelField) {
                // This is a symbol/data text layer - preserve it but fix its positioning
                console.info('🔧 GRID-LAYOUT-FIX: Preserving symbol text layer', index, 'field:', textField);

                // Update positioning to match the rectangle layer
                layer.encoding.x = {
                  field: xLabelField,
                  type: 'ordinal',
                  axis: null // No axis for text layer
                };
                layer.encoding.y = {
                  field: yLabelField,
                  type: 'ordinal',
                  axis: null // No axis for text layer
                };

                // Ensure text is visible with proper styling
                if (!layer.mark.color) {
                  layer.mark.color = 'black';
                }
                if (!layer.mark.fontSize) {
                  layer.mark.fontSize = 12;
                }
              } else {
                console.info('🔧 GRID-LAYOUT-FIX: Removing redundant text layer', index);
                layer._remove = true;
              }
            }
          });

          // Remove marked layers
          spec.layer = spec.layer.filter((layer: any) => !layer._remove);

          console.info('🔧 GRID-LAYOUT-FIX: Applied consistent grid positioning');
        }
      };

      // Fix 1.95: Add explicit domain for nominal scales with range but no domain
      const addDomainForNominalScales = (encoding: any, dataValues: any[]) => {
        if (!encoding || !dataValues || dataValues.length === 0) return;
        ['color', 'fill', 'stroke', 'size', 'shape', 'opacity'].forEach(channel => {
          const channelSpec = encoding[channel];
          if (channelSpec?.field && channelSpec?.type === 'nominal' && channelSpec?.scale?.range && !channelSpec?.scale?.domain) {
            const uniqueValues = [...new Set(dataValues.map(d => d[channelSpec.field]))].filter(v => v !== null && v !== undefined).sort();
            if (uniqueValues.length > 0) {
              channelSpec.scale.domain = uniqueValues;
              console.info(`🔧 VEGA-PREPROCESS: Added domain ${JSON.stringify(uniqueValues)} for ${channel} channel`);

              // Fix range length to match domain length
              if (Array.isArray(channelSpec.scale.range) && channelSpec.scale.range.length !== uniqueValues.length) {
                if (uniqueValues.length === 1) {
                  channelSpec.scale.range = [channelSpec.scale.range[channelSpec.scale.range.length - 1]];
                  console.info(`🔧 VEGA-PREPROCESS: Adjusted ${channel} range to match single-value domain`);
                } else if (channelSpec.scale.range.length < uniqueValues.length) {
                  // Extend range by repeating last value
                  const lastValue = channelSpec.scale.range[channelSpec.scale.range.length - 1];
                  while (channelSpec.scale.range.length < uniqueValues.length) {
                    channelSpec.scale.range.push(lastValue);
                  }
                  console.info(`🔧 VEGA-PREPROCESS: Extended ${channel} range to match domain length`);
                }
              }
            }
          }
        });
      };

      if (spec.data?.values) {
        addDomainForNominalScales(spec.encoding, spec.data.values);
        fixLiteralColorFields(spec.encoding, spec.data.values);
        if (spec.data?.values) {
          addDomainForNominalScales(spec.encoding, spec.data.values);
          fixLiteralColorFields(spec.encoding, spec.data.values);
          fixGridLayoutIssues(spec);
        }
        if (spec.hconcat) {
          spec.hconcat.forEach((s: any) => {
            const dataValues = s.data?.values || spec.data?.values;
            if (dataValues) {
              addDomainForNominalScales(s.encoding, dataValues);
              fixLiteralColorFields(s.encoding, dataValues);
            }
          });
        }
        if (spec.vconcat) {
          spec.vconcat.forEach((s: any) => {
            const dataValues = s.data?.values || spec.data?.values;
            if (dataValues) {
              addDomainForNominalScales(s.encoding, dataValues);
              fixLiteralColorFields(s.encoding, dataValues);
            }
          });
        }
        if (spec.layer) {
          spec.layer.forEach((s: any) => {
            const dataValues = s.data?.values || spec.data?.values;
            if (dataValues) {
              addDomainForNominalScales(s.encoding, dataValues);
              fixLiteralColorFields(s.encoding, dataValues);
            }
          });
        }

        console.info('🔧 VEGA-PREPROCESS: Preprocessing complete');
        fixGridLayoutIssues(spec);
      }
      if (spec.hconcat) {
        spec.hconcat.forEach((s: any) => {
          const dataValues = s.data?.values || spec.data?.values;
          if (dataValues) {
            addDomainForNominalScales(s.encoding, dataValues);
            fixLiteralColorFields(s.encoding, dataValues);
          }
        });
      }
      if (spec.vconcat) {
        spec.vconcat.forEach((s: any) => {
          const dataValues = s.data?.values || spec.data?.values;
          if (dataValues) {
            addDomainForNominalScales(s.encoding, dataValues);
            fixLiteralColorFields(s.encoding, dataValues);
          }
        });
      }
      if (spec.layer) {
        spec.layer.forEach((s: any) => {
          const dataValues = s.data?.values || spec.data?.values;
          if (dataValues) {
            addDomainForNominalScales(s.encoding, dataValues);
            fixLiteralColorFields(s.encoding, dataValues);
          }
        });
      }

      // Fix 2: Validate all encoding field references
      if (spec.encoding && spec.data?.values && Array.isArray(spec.data.values) && spec.data.values.length > 0) {
        const availableFields = Object.keys(spec.data.values[0]);

        // Track whether we can fully determine available fields from transforms.
        // If there are transforms whose output fields we can't predict, skip
        // field validation — removing encodings based on incomplete info is worse
        // than letting Vega-Lite surface the error itself.
        const knownTransformTypes = new Set(['fold', 'calculate', 'window', 'filter', 'bin', 'timeUnit', 'sample', 'extent']);
        let hasUnknownTransformOutputs = false;
        if (spec.transform) {
          spec.transform.forEach((t: any) => {
            const tKeys = Object.keys(t).filter(k => k !== 'as');
            const isKnown = tKeys.some(k => knownTransformTypes.has(k));
            if (!isKnown) {
              hasUnknownTransformOutputs = true;
              console.info(`🔧 VEGA-PREPROCESS: Transform with keys [${tKeys.join(', ')}] has unpredictable output fields`);
            }
          });
        }

        // CRITICAL: If there's a fold transform, add the fold output fields to available fields
        if (spec.transform) {
          spec.transform.forEach((t: any) => {
            if (t.fold && t.as) {
              // Add fields created by fold transform
              availableFields.push(t.as[0]);
              availableFields.push(t.as[1]);
              console.info(`🔧 VEGA-PREPROCESS: Fold transform will create fields: ${t.as[0]}, ${t.as[1]}`);
            }
            // Add fields created by calculate transforms
            if (t.calculate && t.as) {
              availableFields.push(t.as);
              console.info(`🔧 VEGA-PREPROCESS: Calculate transform will create field: ${t.as}`);
            }
            // Add fields created by window transforms
            if (t.window && Array.isArray(t.window)) {
              t.window.forEach((w: any) => {
                if (w.as) {
                  availableFields.push(w.as);
                  console.info(`🔧 VEGA-PREPROCESS: Window transform will create field: ${w.as}`);
                }
              });
            }
          });
        }

        console.info('🔧 VEGA-PREPROCESS: Available fields:', availableFields);

        if (hasUnknownTransformOutputs) {
          console.info('🔧 VEGA-PREPROCESS: Skipping field validation — transforms with unpredictable outputs detected');
        } else {
          Object.keys(spec.encoding).forEach(channel => {
            const channelSpec = spec.encoding[channel];
            if (channelSpec?.field && !availableFields.includes(channelSpec.field)) {
              console.info(`🔧 VEGA-PREPROCESS: Removing ${channel} encoding with invalid field: ${channelSpec.field}`);
              delete spec.encoding[channel];
            }
          });
        }
      }

      // Fix 3: Clean up null/undefined values in scale domains
      ['x', 'y', 'color', 'fill', 'stroke', 'opacity', 'size'].forEach(channel => {
        if (spec.encoding?.[channel]?.scale?.domain) {
          const domain = spec.encoding[channel].scale.domain;
          if (Array.isArray(domain)) {
            const cleanDomain = domain.filter(v => v !== null && v !== undefined);
            if (cleanDomain.length !== domain.length) {
              console.info(`🔧 VEGA-PREPROCESS: Cleaned null values from ${channel} domain`);
              if (cleanDomain.length > 0) {
                spec.encoding[channel].scale.domain = cleanDomain;
              } else {
                delete spec.encoding[channel].scale.domain;
              }
            }
          } else if (domain === null || domain === undefined) {
            console.info(`🔧 VEGA-PREPROCESS: Removed null ${channel} domain`);
            delete spec.encoding[channel].scale.domain;
          }
        }
      });

      // Fix 3.7: log -> symlog where a value on the scale is <= 0 (see fixLogScales).
      fixLogScales(spec).forEach(msg => { console.info(`🔧 VEGA-PREPROCESS: ${msg}`); });

      // Fix 3.71: fractional axis.values with no format are labelled as whole
      // numbers (see fixFractionalAxisValueLabels). After 3.7, so a log axis
      // converted to symlog is covered.
      fixFractionalAxisValueLabels(spec).forEach(msg => { console.info(`🔧 VEGA-PREPROCESS: ${msg}`); });

      // Fix 3.72: timeFormat/utcFormat over a field that is still a string
      // (never encoded temporal) formats every row to "NaN" (see vegaDateExpr).
      fixUnparsedDateFormatting(spec).forEach(msg => { console.info(`🔧 VEGA-PREPROCESS: ${msg}`); });

      // Fix 3.73: an axis labelled UTC (title, literal Z in the format,
      // utcFormat labelExpr, Z-stated or date-only values) rendered in the
      // browser's zone: make the shared scale, timeUnits and tooltips UTC
      // on every layer (see vegaTemporalZone).
      fixTemporalZoneMismatch(spec).forEach(msg => { console.info(`🔧 VEGA-PREPROCESS: ${msg}`); });

      // Fix 3.74: a vertical label pinned to the top edge of the plot is
      // redrawn as a slanted header above it (see vegaEdgeLabels).
      slantTopEdgeLabels(spec).forEach(msg => { console.info(`🔧 VEGA-PREPROCESS: ${msg}`); });

      // Fix 3.75: A bar/area on a log scale must not be auto-stacked.
      //
      // Vega-Lite implicitly stacks a quantitative bar/area position channel,
      // which compiles to x/x2 driven by a stack transform whose lower bound
      // ("<field>_start") is 0. On a log scale scale(0) is undefined, so x2
      // resolves to null and the rect gets no extent — every bar silently
      // disappears, leaving axes and labels on an empty plot.
      //
      // Setting stack:null makes Vega-Lite baseline the bar at domain('x')[0]
      // instead, which is the only defined baseline for a log axis.
      //
      // Scope notes:
      //  - 'log' only. symlog is defined at 0 and stacks correctly, so it is
      //    deliberately excluded (Fix 3.7 above converts log→symlog when the
      //    data contains zero/negatives, and those specs must keep stacking).
      //  - An explicitly authored stack value is never overridden; only the
      //    implicit default is filled in.
      //  - A layered spec commonly carries one shared top-level encoding with
      //    the bar mark in a child layer, so the mark check considers both.
      const fixLogScaleBarStacking = (view: any): void => {
        if (!view || typeof view !== 'object') return;

        const markTypeOf = (m: any) => (typeof m === 'object' ? m?.type : m);
        const isBarOrArea = (t: any) => t === 'bar' || t === 'area';
        const layerMarks = Array.isArray(view.layer)
          ? view.layer.map((l: any) => markTypeOf(l?.mark))
          : [];

        if (view.encoding &&
            (isBarOrArea(markTypeOf(view.mark)) || layerMarks.some(isBarOrArea))) {
          ['x', 'y'].forEach(channel => {
            const channelSpec = view.encoding[channel];
            if (channelSpec?.field &&
                channelSpec.type === 'quantitative' &&
                channelSpec.scale?.type === 'log' &&
                channelSpec.stack === undefined) {
              channelSpec.stack = null;
              console.info(
                `🔧 VEGA-PREPROCESS: Disabled implicit stacking on ${channel} ` +
                `(log scale bars baseline at 0, which is undefined on a log axis)`
              );
            }
          });
        }

        ['layer', 'hconcat', 'vconcat', 'concat'].forEach(key => {
          if (Array.isArray(view[key])) view[key].forEach(fixLogScaleBarStacking);
        });
        if (view.spec) fixLogScaleBarStacking(view.spec);
      };

      fixLogScaleBarStacking(spec);

      // Fix 3.8: honour an explicitly authored numeric domain (nice:false,
      // and zero:false when the domain excludes 0). Module-level + exported
      // so it is tested against the shipped code; see its doc comment.
      respectExplicitNumericDomain(spec);

      // Fix 3.9: bar/area marks baseline at 0, so an authored domain that
      // excludes 0 sends the baseline end of every bar far off-plot; the
      // unclipped overflow blows out the rendered bounds and the chart
      // appears blank. Clip such marks to the plot area.
      const clippedMarks = clipZeroBaselineMarksToDomain(spec);
      if (clippedMarks > 0) {
        console.info(
          `🔧 VEGA-PREPROCESS: Set clip:true on ${clippedMarks} zero-baselined ` +
          `mark(s) whose explicit scale domain excludes 0`
        );
      }

      // Fix 4: Ensure schema exists
      if (!spec.$schema) {
        spec.$schema = 'https://vega.github.io/schema/vega-lite/v5.json';
      }

      console.info('🔧 VEGA-PREPROCESS: Preprocessing complete');
      return spec;
    };


    // Fix 16: Adjust axis domains to prevent line extrapolation beyond data range
    // This fixes cases where domain starts at 0 but data starts at 1, causing lines to extend below visible area
    const fixAxisDomainExtrapolation = (spec: any): any => {
      {
        // Only apply to line and area charts that interpolate between points
        const markType = spec.mark?.type || spec.mark;
        if (!['line', 'area'].includes(markType)) {
          {
            return spec;
          }
        }

        // Need data to check against
        if (!spec.data?.values || !Array.isArray(spec.data.values) || spec.data.values.length === 0) {
          {
            return spec;
          }
        }

        console.info('🔧 AXIS-DOMAIN-FIX: Checking for axis domain extrapolation issues');

        ['x', 'y'].forEach(axis => {
          {
            const axisSpec = spec.encoding?.[axis];
            if (!axisSpec || axisSpec.type !== 'quantitative') return;
            if (!axisSpec.scale?.domain || !Array.isArray(axisSpec.scale.domain)) return;
            if (axisSpec.scale.type === 'log') return; // Don't mess with log scales

            const field = axisSpec.field;
            if (!field) return;

            // Get actual data range
            const dataValues = spec.data.values
              .map((d: any) => d[field])
              .filter((v: any) => typeof v === 'number' && !isNaN(v) && isFinite(v));

            if (dataValues.length === 0) return;

            const dataMin = Math.min(...dataValues);
            const dataMax = Math.max(...dataValues);
            const [domainMin, domainMax] = axisSpec.scale.domain;

            let adjusted = false;

            // If domain extends below data range, clip it to data minimum
            if (domainMin < dataMin) {
              {
                axisSpec.scale.domain[0] = dataMin;
                console.info(`🔧 AXIS-DOMAIN-FIX: Adjusted ${axis}-axis domain minimum from ${domainMin} to ${dataMin} (data range starts here)`);
                adjusted = true;
              }
            }

            // If domain extends above data range, clip it to data maximum (with small padding)
            if (domainMax > dataMax * 1.1) {
              { // Allow 10% padding
                const newMax = dataMax * 1.05; // Use 5% padding
                axisSpec.scale.domain[1] = newMax;
                console.info(`🔧 AXIS-DOMAIN-FIX: Adjusted ${axis}-axis domain maximum from ${domainMax} to ${newMax} (data range ends at ${dataMax})`);
                adjusted = true;
              }
            }
          }
        });

        return spec;
      }
    };
    // Fix 6: Handle rect charts with fixed y values that render as single rectangles
    const fixRectChartsWithFixedY = (spec: any): any => {
      if (!spec.mark || (spec.mark !== 'rect' && spec.mark.type !== 'rect')) {
        return spec;
      }

      // Check if we have a fixed y value that would cause stacking
      if (spec.encoding?.y?.value !== undefined && spec.encoding?.x?.field) {
        console.info('🔧 RECT-Y-FIX: Detected rect chart with fixed y value, converting to proper visualization');

        // Analyze the data to determine what kind of chart this should be
        if (spec.data?.values && Array.isArray(spec.data.values)) {
          const firstRow = spec.data.values[0] || {};
          const numericFields = Object.keys(firstRow).filter(key =>
            key !== spec.encoding.x.field &&
            (typeof firstRow[key] === 'number' ||
              spec.transform?.some((t: any) => t.as === key))
          );

          // If we have calculated fields or multiple numeric fields, this should probably be a bar chart
          if (numericFields.length > 0) {
            console.info(`🔧 RECT-Y-FIX: Converting to bar chart using field: ${numericFields[0]}`);

            // Convert to bar chart
            spec.mark = 'bar';

            // Use the first numeric field or calculated field for y-axis
            spec.encoding.y = {
              field: numericFields[0],
              type: 'quantitative',
              title: numericFields[0].replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
            };

            // If there are multiple numeric fields and transforms, suggest using fold transform
            if (numericFields.length > 1 && !spec.transform?.some((t: any) => t.fold)) {
              console.info('🔧 RECT-Y-FIX: Multiple numeric fields detected, might benefit from fold transform');
            }
          }
        }
      }

      return spec;
    };

    // Fix 7: Handle area/line charts missing y-axis encoding after window transforms
    const fixChartsWithMissingYAfterTransforms = (spec: any): any => {
      // Check for area or line charts with transforms but missing y encoding
      if (spec.mark && (spec.mark.type === 'area' || spec.mark === 'area' || spec.mark.type === 'line' || spec.mark === 'line') &&
        spec.transform && spec.encoding?.x && !spec.encoding?.y) {

        console.info('🔧 MISSING-Y-FIX: Detected area/line chart with transforms but missing y-axis encoding');

        // Look for window transforms that create calculated fields
        const windowTransform = spec.transform.find((t: any) => t.window);
        if (windowTransform && windowTransform.window && Array.isArray(windowTransform.window)) {
          const calculatedField = windowTransform.window.find((w: any) => w.as && w.field);

          if (calculatedField?.as) {
            console.info(`🔧 MISSING-Y-FIX: Adding y-axis encoding using calculated field: ${calculatedField.as}`);
            spec.encoding.y = {
              field: calculatedField.as,
              type: 'quantitative',
              title: calculatedField.as.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
            };
          }
        }

        // Handle case where window transform creates cumulative field but we need better field detection
        if (!spec.encoding.y && windowTransform?.window) {
          // Find any calculated field from the window transform
          const windowOp = windowTransform.window.find((w: any) => w.as);
          if (windowOp?.as) {
            console.info(`🔧 MISSING-Y-FIX: Using window transform output field: ${windowOp.as}`);
            spec.encoding.y = {
              field: windowOp.as,
              type: 'quantitative',
              title: windowOp.as.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
            };
          }
        }
      }

      return spec;
    };

    // Fix 9: Handle arc/pie charts missing theta2 encoding
    const fixMissingTheta2InArcs = (spec: any): any => {
      if (!spec.mark || (spec.mark !== 'arc' && spec.mark.type !== 'arc')) {
        return spec;
      }

      // Only add theta2 for non-stacked arc segments (like gauge charts).
      // For standard pie/donut charts, theta alone with stack handles proportional
      // sizing — adding theta2: {value:0} would break the stacking.
      const thetaIsStacked = spec.encoding?.theta?.stack !== false;
      if (spec.encoding?.theta && !spec.encoding?.theta2) {
        if (!thetaIsStacked) {
          console.info('🔧 ARC-THETA2-FIX: Adding theta2 encoding for non-stacked arc segments');
          spec.encoding.theta2 = { value: 0 };
        }
      }

      return spec;
    };

    // Fix 11: Handle rect charts with fold transforms missing x-axis and color encodings
    const fixRectChartsWithFoldMissingEncodings = (spec: any): any => {
      if (!spec.mark || (spec.mark !== 'rect' && spec.mark.type !== 'rect')) {
        return spec;
      }

      // Check if we have a fold transform but missing x or color encodings
      if (spec.transform?.some((t: any) => t.fold) && spec.encoding?.y &&
        (!spec.encoding?.x || !spec.encoding?.color)) {

        console.info('🔧 RECT-FOLD-FIX: Detected rect chart with fold transform missing x/color encodings');

        const foldTransform = spec.transform.find((t: any) => t.fold);
        const keyField = foldTransform?.as?.[0] || 'key';    // skill_level
        const valueField = foldTransform?.as?.[1] || 'value'; // percentage

        // Add missing x encoding (for the values)
        if (!spec.encoding.x) {
          spec.encoding.x = {
            field: valueField,
            type: 'quantitative',
            title: valueField.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
          };
        }

        // Add missing color encoding (for the categories)  
        if (!spec.encoding.color) {
          spec.encoding.color = {
            field: keyField,
            type: 'nominal',
            title: keyField.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
          };
        }

        console.info(`🔧 RECT-FOLD-FIX: Added x="${valueField}" and color="${keyField}" encodings`);
      }

      return spec;
    };

    // Fix 12: Handle layered charts with inappropriate y-axis domains
    const fixInappropriateYAxisDomainsInLayers = (spec: any): any => {
      if (!spec.layer || !Array.isArray(spec.layer)) {
        return spec;
      }

      console.info('🔧 Y-DOMAIN-FIX: Checking layered chart y-axis domains');

      spec.layer.forEach((layer: any, index: number) => {
        if (layer.encoding?.y?.scale?.domain && layer.encoding.y.field) {
          const yField = layer.encoding.y.field;

          // Check if the scale domain is inappropriate for the data
          if (spec.data?.values) {
            const fieldValues = spec.data.values.map(d => d[yField]).filter(v => v !== undefined);
            const minVal = Math.min(...fieldValues);
            const maxVal = Math.max(...fieldValues);
            const domainMin = layer.encoding.y.scale.domain[0];
            const domainMax = layer.encoding.y.scale.domain[1];

            // If the domain is much larger than the data range, remove it to use auto-scaling
            if (domainMax > maxVal * 5 || domainMin < minVal - (maxVal - minVal)) {
              console.info(`🔧 Y-DOMAIN-FIX: Removing inappropriate y-axis domain [${domainMin}, ${domainMax}] for field "${yField}" with range [${minVal}, ${maxVal}]`);
              delete layer.encoding.y.scale.domain;
            }
          }
        }
      });

      return spec;
    };

    // Fix 13: Handle point charts with fold transforms missing y-axis and color encodings
    const fixPointChartsWithFoldMissingEncodings = (spec: any): any => {
      if (!spec.mark || (spec.mark !== 'point' && spec.mark.type !== 'point')) {
        return spec;
      }

      // Check if we have a fold transform and x-axis but missing y-axis or color
      if (spec.transform?.some((t: any) => t.fold) && spec.encoding?.x &&
        (!spec.encoding?.y || !spec.encoding?.color)) {

        console.info('🔧 POINT-FOLD-FIX: Detected point chart with fold transform missing encodings');

        const foldTransform = spec.transform.find((t: any) => t.fold);
        const keyField = foldTransform?.as?.[0] || 'key';     // skill_type
        const valueField = foldTransform?.as?.[1] || 'value'; // level

        // Add missing y-axis encoding
        if (!spec.encoding.y) {
          spec.encoding.y = {
            field: valueField,
            type: 'quantitative',
            title: valueField.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
          };
        }

        // Add missing color encoding to differentiate skill types
        if (!spec.encoding.color) {
          spec.encoding.color = {
            field: keyField,
            type: 'nominal',
            title: keyField.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
          };
        }

        console.info(`🔧 POINT-FOLD-FIX: Added y="${valueField}" and color="${keyField}" encodings`);
      }

      return spec;
    };

    // Fix 14: Handle bar charts with fold transforms missing x-axis and color encodings
    const fixBarChartsWithFoldMissingEncodings = (spec: any): any => {
      if (!spec.mark || (spec.mark !== 'bar' && spec.mark.type !== 'bar')) {
        return spec;
      }

      // Check if we have a fold transform and y-axis but missing x-axis or color encodings
      if (spec.transform?.some((t: any) => t.fold) && spec.encoding?.y &&
        (!spec.encoding?.x || !spec.encoding?.color || !spec.encoding?.yOffset)) {

        console.info('🔧 BAR-FOLD-FIX: Detected bar chart with fold transform missing x/color encodings');

        const foldTransform = spec.transform.find((t: any) => t.fold);
        const keyField = foldTransform?.as?.[0] || 'key';     // period (before/after)
        const valueField = foldTransform?.as?.[1] || 'value'; // performance

        // Add missing x encoding (for the values)
        if (!spec.encoding.x) {
          spec.encoding.x = {
            field: valueField,
            type: 'quantitative',
            title: valueField.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
          };
        }

        // Add missing color encoding (for the categories)
        if (!spec.encoding.color) {
          spec.encoding.color = {
            field: keyField,
            type: 'nominal',
            title: keyField.replace(/_/g, ' ').replace(/\b\w/g, (l: string) => l.toUpperCase())
          };
        }

        // Add missing yOffset encoding for grouped bars (horizontal layout)
        if (!spec.encoding.yOffset && spec.encoding.y.type === 'nominal') {
          spec.encoding.yOffset = {
            field: keyField
          };
          console.info(`🔧 BAR-FOLD-FIX: Added yOffset="${keyField}" encoding for grouped bars`);
        }

        console.info(`🔧 BAR-FOLD-FIX: Added x="${valueField}" and color="${keyField}" encodings`);
      }

      return spec;
    };

    // Fix 15: Handle tooltip encodings that can cause destructuring errors
    const fixTooltipEncodings = (spec: any): any => {
      if (!spec.encoding?.tooltip) return spec;

      console.info('🔧 TOOLTIP-FIX: Fixing tooltip encodings that may cause destructuring errors');

      // If tooltip is an array, validate each item
      if (Array.isArray(spec.encoding.tooltip)) {
        spec.encoding.tooltip = spec.encoding.tooltip.map((tooltipItem: any, index: number) => {
          // Ensure each tooltip item has the required structure
          if (typeof tooltipItem === 'object' && tooltipItem !== null) {
            // If missing required properties, fix them
            if (!tooltipItem.field && !tooltipItem.aggregate && !tooltipItem.value) {
              console.info(`🔧 TOOLTIP-FIX: Removing invalid tooltip item at index ${index}:`, tooltipItem);
              return null; // Mark for removal
            }

            // Ensure type is set if field is present
            if (tooltipItem.field && !tooltipItem.type) {
              // Infer type from field name or data
              tooltipItem.type = tooltipItem.field.includes('cases') || tooltipItem.field === 'complexity' ? 'quantitative' : 'nominal';
              console.info(`🔧 TOOLTIP-FIX: Added missing type '${tooltipItem.type}' to tooltip field '${tooltipItem.field}'`);
            }
          }
          return tooltipItem;
        }).filter(item => item !== null); // Remove invalid items
      }

      return spec;
    };


    // Fix 17 / D-261: arc/pie/donut text-label enhancement (incl. the radial
    // label-placement fix) now lives in vegaRecovery.enhanceArcChartsWithTextLabels
    // — an exported, unit-tested pure function. Called below with isDarkMode.


    // Fix 5: Improve LLM-generated chart compatibility
    const fixLLMGeneratedCharts = (spec: any): any => {
      console.info('🔧 LLM-CHART-FIX: Starting LLM-generated chart fixes');

      // Fix 5.1: Convert sequential numeric fields with nominal type to proper ordinal
      if (spec.encoding && spec.data?.values) {
        Object.keys(spec.encoding).forEach(channel => {
          const channelSpec = spec.encoding[channel];
          if (channelSpec?.field && channelSpec?.type === 'nominal') {
            const fieldValues = spec.data.values.map((d: any) => d[channelSpec.field]);

            // Check if this looks like years (4-digit numbers)
            const looksLikeYears = fieldValues.every((val: any) =>
              typeof val === 'number' && val >= 1900 && val <= 2100
            );

            if (looksLikeYears && channel === 'x') {
              console.info(`🔧 LLM-CHART-FIX: Converting numeric years in ${channel} from nominal to ordinal`);
              channelSpec.type = 'ordinal';
              // Convert numeric years to strings for better ordinal handling
              spec.data.values = spec.data.values.map((row: any) => ({
                ...row,
                [channelSpec.field]: String(row[channelSpec.field])
              }));
            }

            // Check if this is sequential numbers (like attempts 1,2,3,4,5)
            const looksLikeSequence = fieldValues.every((val: any) => typeof val === 'number') &&
              fieldValues.length > 1 &&
              Math.max(...fieldValues) - Math.min(...fieldValues) === fieldValues.length - 1;

            if (looksLikeSequence && channel === 'x') {
              console.info(`🔧 LLM-CHART-FIX: Converting sequential numbers in ${channel} from nominal to ordinal`);
              channelSpec.type = 'ordinal';
            }
          }
        });
      }

      // Fix 5.2: Ensure line charts have proper mark configuration
      if (spec.mark === 'line' && spec.encoding?.x && spec.encoding?.y) {
        console.info('🔧 LLM-CHART-FIX: Adding points to line chart for better visibility');
        spec.mark = {
          type: 'line',
          point: true,
          tooltip: true
        };
      }

      return spec;
    };
    // Parse spec into a common format first
    let parsedSpec: any;
    if (typeof spec === 'string') {
      const extractedContent = extractDefinitionFromYAML(spec, 'vega-lite');
      try {
        // D-252: tolerant parse (fence/prose strip, smart quotes, trailing
        // commas, unquoted keys, single quotes, trailing ';') before failing.
        parsedSpec = tolerantParseVegaSpec(extractedContent);
      } catch (parseError) {
        console.debug('Vega-Lite: JSON parse error during processing:', parseError);
        throw parseError; // Re-throw to be handled by outer try-catch
      }
    } else if (spec.definition) {
      const extractedContent = extractDefinitionFromYAML(spec.definition, 'vega-lite');
      try {
        // D-252: tolerant parse first (fence/prose strip, smart quotes,
        // trailing commas, unquoted keys, single quotes, trailing ';').
        parsedSpec = tolerantParseVegaSpec(extractedContent);
      } catch (parseError) {
        const errorPos = (parseError as SyntaxError).message.match(/position (\d+)/)?.[1];
        const isNearEnd = errorPos && parseInt(errorPos) >= extractedContent.length - 5;
        if (isNearEnd) {
          const suffixes = ['}', '}\n', '}]\n}', ']\n}'];
          let repaired = false;
          for (const suffix of suffixes) {
            try {
              parsedSpec = JSON.parse(extractedContent + suffix);
              repaired = true;
              break;
            } catch (_) { /* try next */ }
          }
          if (!repaired) {
            console.debug('Vega-Lite: JSON parse error during processing:', parseError);
            throw parseError;
          }
        } else {
          console.debug('Vega-Lite: JSON parse error during processing:', parseError);
          throw parseError;
        }
      }
    } else {
      // Use the spec object directly, but remove our custom properties
      parsedSpec = { ...spec };
      // Everything D3Renderer adds to the envelope, so none of it reaches
      // vega-embed (an unknown top-level key draws a validation warning).
      RENDERER_ENVELOPE_KEYS.forEach(prop => delete parsedSpec[prop]);
    }

    // Swap ziya://dataset/<id> references for inline rows BEFORE sanitizeSpec
    // and stripExternalDataUrls. Without this the stripper deletes the url and
    // the chart renders empty with no visible error. A failed fetch throws so
    // the error card names the dataset instead of drawing a blank chart.
    const _datasetRes = await resolveDatasetRefs(parsedSpec);
    if (_datasetRes.failed.length > 0) {
      throw new Error(
        'Could not load dataset ' + _datasetRes.failed.join(', ') + ' ' +
        '(not registered, expired, or the server is unreachable).',
      );
    }

    // Sanitize and apply all chart fixes in one place
    let fixedSpec = sanitizeSpec(parsedSpec);
    // D-252 (rider): mis-nested `mark.encoding` -> `spec.encoding`.
    fixedSpec = hoistMarkEncoding(fixedSpec);
    // D-256: a bare-array `data:[...]` -> `data:{values:[...]}` (skips Vega v5).
    fixedSpec = normalizeBareArrayData(fixedSpec);
    // D-243: an encoding field with NO `type` defaults to nominal — a numeric
    // measure then draws as discrete bands / equal-height bars. Infer
    // quantitative for numeric fields and temporal for ISO-date fields from the
    // (now-normalised) data; non-numeric/non-date fields keep Vega's nominal
    // default. Runs after normalizeBareArrayData so data.values is populated.
    inferEncodingTypes(fixedSpec);
    // D-255: drop an unknown scale.scheme name (else the render collapses to a
    // blank canvas). Hex schemes are left for the arc fixer below.
    validateColorSchemes(fixedSpec);
    // D-016: strip theme directives / `$design-token` colour strings the
    // runtime cannot resolve (a bogus top-level `theme`, an unknown
    // usermeta.embedOptions.theme that would override the renderer's own theme,
    // and '$surface'/'$textPrimary'-style colours) so the active theme applies.
    fixedSpec = sanitizeThemeTokens(fixedSpec);
    fixedSpec = fixRectChartsWithFixedY(fixedSpec);
    fixedSpec = fixChartsWithMissingYAfterTransforms(fixedSpec);
    fixedSpec = fixInvalidColorSchemeInArcs(fixedSpec);
    fixedSpec = fixMissingTheta2InArcs(fixedSpec);
    fixedSpec = fixLayeredChartsWithMismatchedScales(fixedSpec);
    fixedSpec = fixRectChartsWithFoldMissingEncodings(fixedSpec);
    fixedSpec = fixInappropriateYAxisDomainsInLayers(fixedSpec);
    fixedSpec = fixPointChartsWithFoldMissingEncodings(fixedSpec);
    fixedSpec = fixBarChartsWithFoldMissingEncodings(fixedSpec);
    fixedSpec = fixLLMGeneratedCharts(fixedSpec);
    fixedSpec = fixTooltipEncodings(fixedSpec);

    fixedSpec = enhanceArcChartsWithTextLabels(fixedSpec, isDarkMode);
    fixedSpec = fixAxisDomainExtrapolation(fixedSpec);

    // Fix area/line marks on log scale: ensure domain lower bound > 0
    // log(0) is undefined, so area marks collapse to nothing when the
    // scale domain includes 0 or is unset (Vega-Lite defaults to [0, max]).
    const fixAreaLogScaleDomain = (s: any): any => {
      const markType = typeof s.mark === 'string' ? s.mark : s.mark?.type;
      if (!['area', 'line'].includes(markType)) return s;

      const yEnc = s.encoding?.y;
      if (!yEnc || yEnc.type !== 'quantitative') return s;
      if (!yEnc.scale || yEnc.scale.type !== 'log') return s;

      // Already has a valid lower bound
      if (Array.isArray(yEnc.scale.domain) && yEnc.scale.domain[0] > 0) return s;

      const field = yEnc.field;
      if (!field || !s.data?.values) return s;

      const values = s.data.values
        .map((d: any) => d[field])
        .filter((v: any) => typeof v === 'number' && v > 0);

      if (values.length === 0) return s;

      const minVal = Math.min(...values);
      const maxVal = Math.max(...values);
      // Lower bound: use 1 or the minimum positive value, whichever is smaller
      const lowerBound = Math.min(1, minVal);
      // Upper bound: pad slightly above max
      const upperBound = maxVal * 2;

      yEnc.scale.domain = [lowerBound, upperBound];
      console.info(`🔧 AREA-LOG-FIX: Set log scale domain to [${lowerBound}, ${upperBound}] for area/line mark (field: "${field}")`);

      return s;
    };

    fixedSpec = fixAreaLogScaleDomain(fixedSpec);
    fixedSpec = fixBarLogScaleBaseline(fixedSpec);

    // Now preprocess the fixed spec
    vegaSpec = preprocessVegaSpec(fixedSpec);

    console.log('Vega-Lite: Spec processed, starting try block for rendering...');

    try {
      // COMPREHENSIVE FIX: Handle all cases that cause "Cannot read properties of null (reading 'slice')" error
      // This error occurs when Vega-Lite tries to process invalid scale domains or ranges

      // Fix 0 (G-53/D-264): Upgrade ANY stale Vega-Lite schema (v1..v4) to v5.
      // A model commonly declares an old schema URL while using v5-only syntax
      // (cornerRadiusEnd, encoding-level title, legend orient); vega-embed picks
      // the compiler by $schema version, so those features are silently dropped.
      const upgradedSchema = upgradeStaleVegaLiteSchema(vegaSpec.$schema);
      if (upgradedSchema) {
        console.log(`SCHEMA FIX: Upgrading stale Vega-Lite schema (${vegaSpec.$schema}) to v5`);
        vegaSpec.$schema = upgradedSchema;
      }

      // Fix 0.01 (G-53/D-269): normalise temporal axis tick counts so a
      // low-cardinality temporal axis does not repeat the same formatted label.
      try {
        applyTemporalTickCountFix(vegaSpec);
      } catch (e) {
        console.warn('Temporal tick-count normalisation skipped:', e);
      }

      // Fix 0.02: interval (x/x2, y/y2) bars - translate a bucketing timeUnit
      // to an axis format and anchor a quantitative height at 0. Runs AFTER the
      // tick-count fix so that fix still sees the timeUnit and leaves these alone.
      try {
        applyRangedBarFixes(vegaSpec);
      } catch (e) {
        console.warn('Ranged-bar normalisation skipped:', e);
      }

      // Fix 0.1: Handle nominal fields with many categories that might cause slice errors
      if (vegaSpec.encoding?.x?.field === 'file' && vegaSpec.data?.values) {
        const fileCount = vegaSpec.data.values.length;
        if (fileCount > 20) {
          console.log('FILE COUNT FIX: Too many files for x-axis, limiting to top 20');
          vegaSpec.data.values = vegaSpec.data.values.slice(0, 20);
        }
      }

      // Fix bar charts with xOffset where y-axis is hardcoded to one rate field
      // but the data has multiple rate fields that should be selected based on the xOffset/color field
      if (vegaSpec.mark && (vegaSpec.mark === 'bar' || vegaSpec.mark.type === 'bar') &&
        vegaSpec.encoding?.xOffset?.field && vegaSpec.encoding?.y?.field &&
        vegaSpec.data?.values && Array.isArray(vegaSpec.data.values) && vegaSpec.data.values.length > 0) {

        const metricField = vegaSpec.encoding.xOffset.field;
        const currentYField = vegaSpec.encoding.y.field;
        const firstRow = vegaSpec.data.values[0];

        // Find all fields in the data that look like rate fields (end with _rate)
        const rateFields = Object.keys(firstRow).filter(key =>
          key.endsWith('_rate') && typeof firstRow[key] === 'number'
        );

        console.info('🔧 XOFFSET-RATE-FIX: Checking bar chart with xOffset:', {
          metricField,
          currentYField,
          rateFields,
          hasMultipleRates: rateFields.length > 1
        });

        // Only apply fix if:
        // 1. We have multiple rate fields in the data
        // 2. The y-axis is currently hardcoded to one of them
        // 3. The metric field values correspond to the rate field names
        if (rateFields.length > 1 && rateFields.includes(currentYField)) {
          // Get unique metric values from the data
          const metricValues = [...new Set(vegaSpec.data.values.map(d => d[metricField]))].filter(v => v !== null && v !== undefined);

          // Check if metric values correspond to rate field names
          // e.g., "Hospitalization" -> "hospitalization_rate", "Mortality" -> "mortality_rate"
          const metricToFieldMap: { [key: string]: string } = {};
          metricValues.forEach(metricValue => {
            const metricKey = String(metricValue);
            const normalizedMetric = String(metricValue).toLowerCase().replace(/\s+/g, '_');
            const matchingField = rateFields.find(field =>
              field.toLowerCase().startsWith(normalizedMetric) ||
              normalizedMetric.includes(field.replace('_rate', ''))
            );
            if (matchingField) {
              metricToFieldMap[metricKey] = matchingField;
            }
          });

          console.info('🔧 XOFFSET-RATE-FIX: Metric to field mapping:', metricToFieldMap);

          // If we found mappings for all metrics, apply the fix
          if (Object.keys(metricToFieldMap).length === metricValues.length && metricValues.length > 1) {
            console.info('🔧 XOFFSET-RATE-FIX: Applying fix - adding calculate transform to select correct rate field');

            // Build a conditional expression: datum.metric === 'X' ? datum.x_rate : datum.metric === 'Y' ? datum.y_rate : ...
            const conditions = metricValues.map((metricValue, idx) => {
              const metricKey = String(metricValue);
              const field = metricToFieldMap[metricKey];
              if (idx === metricValues.length - 1) {
                // Last condition - no ternary needed
                return `datum['${field}']`;
              }
              return `datum['${metricField}'] === '${metricValue}' ? datum['${field}'] :`;
            }).join(' ');

            // Add transform to calculate the correct rate
            if (!vegaSpec.transform) vegaSpec.transform = [];
            vegaSpec.transform.push({
              calculate: conditions,
              as: 'calculated_rate'
            });

            // Update y-axis to use the calculated field
            vegaSpec.encoding.y.field = 'calculated_rate';

            console.info('🔧 XOFFSET-RATE-FIX: Updated y-axis to use calculated_rate field');
          }
        }
      }

      // Fix 1: Handle shape encoding with null/undefined values
      if (vegaSpec.encoding?.shape) {
        const shapeEncoding = vegaSpec.encoding.shape;
        console.log('SHAPE FIX: Processing shape encoding:', JSON.stringify(shapeEncoding, null, 2));

        // Check if we have data to validate against
        if (vegaSpec.data?.values && Array.isArray(vegaSpec.data.values)) {
          const fieldValues = vegaSpec.data.values
            .map(d => d[shapeEncoding.field])
            .filter(v => v !== null && v !== undefined);

          // If field has null/undefined values or is numeric with ordinal type, remove shape encoding
          if (fieldValues.length === 0 ||
            (shapeEncoding.type === 'ordinal' && fieldValues.every(v => typeof v === 'number'))) {
            console.log('SHAPE FIX: Removing problematic shape encoding');
            delete vegaSpec.encoding.shape;
          } else if (shapeEncoding.scale?.range) {
            // Fix invalid shape names in scale range
            const validShapes = ['circle', 'square', 'cross', 'diamond', 'triangle-up', 'triangle-down', 'triangle-right', 'triangle-left'];
            vegaSpec.encoding.shape.scale.range = shapeEncoding.scale.range
              .map(shape => validShapes.includes(shape) ? shape : 'circle')
              .slice(0, Math.min(shapeEncoding.scale.range.length, fieldValues.length));
          }
        } else {
          // No data available to validate, remove shape encoding as safety measure
          console.log('SHAPE FIX: No data available, removing shape encoding as safety measure');
          delete vegaSpec.encoding.shape;
        }
      }

      // Fix 2: Handle color encoding with invalid scale domains
      ['color', 'fill', 'stroke', 'opacity', 'size'].forEach(channel => {
        if (vegaSpec.encoding?.[channel]?.scale?.domain) {
          const domain = vegaSpec.encoding[channel].scale.domain;
          if (domain === null || (Array.isArray(domain) && domain.some(v => v === null || v === undefined))) {
            console.log(`DOMAIN FIX: Removing null values from ${channel} domain`);
            if (Array.isArray(domain)) {
              vegaSpec.encoding[channel].scale.domain = domain.filter(v => v !== null && v !== undefined);
            } else {
              delete vegaSpec.encoding[channel].scale.domain;
            }
          }
        }
      });

      // Fix 3: Validate data fields before rendering
      if (vegaSpec.data?.values && Array.isArray(vegaSpec.data.values)) {
        // Remove any rows with all null/undefined values
        const cleanedValues = vegaSpec.data.values.filter(row =>
          row && typeof row === 'object' && Object.values(row).some(v => v !== null && v !== undefined)
        );

        if (cleanedValues.length < vegaSpec.data.values.length) {
          console.log(`DATA FIX: Cleaned ${vegaSpec.data.values.length - cleanedValues.length} empty rows`);
          vegaSpec.data.values = cleanedValues;
        }
      }

      // Handle shape encoding that causes "Cannot read properties of null (reading 'slice')" error

      // Apply this fix EARLY in the preprocessing pipeline
      // Additional post-preprocessing validations and fixes
      console.info('🔧 VEGA-POST-PROCESS: Starting additional fixes');

      // Clamp unbounded axis labelLimit values.
      //
      // labelLimit:0 is not malformed — it is Vega's documented "do not
      // truncate" sentinel (vega-scenegraph guards on \`limit > 0\`). Deleting
      // it therefore restored default truncation and clipped exactly the long
      // category labels the spec was asking to keep.
      //
      // Honouring 0 verbatim is not safe either: an unbounded label consumes
      // the axis extent, and under a container width the plot area can be
      // driven to 0px while the total layout overflows its container. So the
      // value is clamped to a generous ceiling instead of dropped, which keeps
      // realistic labels intact while bounding the pathological case.
      //
      // The ceiling is width-aware: at the 400px detached-container floor it
      // is the legacy MAX_AXIS_LABEL_LIMIT, but when D3Renderer has told us
      // the real container width a wider chart may keep a longer label
      // (see axisLabelLimitCap for the bounds).
      const labelLimitCap = axisLabelLimitCap(
        typeof spec.containerWidth === 'number' && spec.containerWidth > 0
          ? spec.containerWidth - 40
          : 0,
      );

      const clampAxisLabelLimits = (view: any): void => {
        if (!view || typeof view !== 'object') return;

        if (view.encoding) {
          ['x', 'y'].forEach(channel => {
            const axis = view.encoding[channel]?.axis;
            if (axis && typeof axis.labelLimit === 'number' &&
                (axis.labelLimit <= 0 || axis.labelLimit > labelLimitCap)) {
              console.info(
                `🔧 VEGA-POST-PROCESS: Clamped ${channel} axis labelLimit ` +
                `${axis.labelLimit} to ${labelLimitCap}`
              );
              axis.labelLimit = labelLimitCap;
            }
          });
        }

        ['layer', 'hconcat', 'vconcat', 'concat'].forEach(key => {
          if (Array.isArray(view[key])) view[key].forEach(clampAxisLabelLimits);
        });
        if (view.spec) clampAxisLabelLimits(view.spec);
      };

      clampAxisLabelLimits(vegaSpec);

      // A shared x2/y2 inherited by a text/point layer is dropped with a
      // warning on every render. Move it onto the layers that can use it.
      {
        const sunk = sinkSecondaryChannels(vegaSpec);
        if (sunk.length) {
          console.info(`🔧 VEGA-POST-PROCESS: Sank shared secondary channels to layers: ${sunk.join(', ')}`);
        }
      }

      // Fix layered charts with mismatched y-axis scales and missing legends
      if (vegaSpec.layer && Array.isArray(vegaSpec.layer) && vegaSpec.layer.length > 1) {
        console.info('🔧 VEGA-POST-PROCESS: Fixing layered chart scales and legends');

        // A layer that plots a folded field directly gets the pre-fold rows;
        // one that uses a transform output keeps the parent data (see
        // layersNeedingPreTransformData).
        if (vegaSpec.data?.values) {
          for (const index of layersNeedingPreTransformData(vegaSpec)) {
            console.info(`🔧 FOLD-DATA-FIX: Layer ${index} plots a folded field directly; giving it the pre-fold rows`);
            vegaSpec.layer[index].data = { values: vegaSpec.data.values };
          }
        }

        vegaSpec.layer.forEach((layer: any, index: number) => {
          if (layer.encoding?.y?.scale?.domain && layer.encoding.y.field) {
            const yField = layer.encoding.y.field;

            // Check if the scale domain is inappropriate for the data
            if (vegaSpec.data?.values) {
              const fieldValues = vegaSpec.data.values.map(d => d[yField]).filter(v => v !== undefined);
              const minVal = Math.min(...fieldValues);
              const maxVal = Math.max(...fieldValues);
              const domainMin = layer.encoding.y.scale.domain[0];
              const domainMax = layer.encoding.y.scale.domain[1];

              // If the domain is much larger than the data range, remove it to use auto-scaling
              if (domainMax > maxVal * 5 || domainMin < minVal - (maxVal - minVal)) {
                console.log(`Removing inappropriate y-axis domain [${domainMin}, ${domainMax}] for field "${yField}" with range [${minVal}, ${maxVal}]`);
                delete layer.encoding.y.scale.domain;
              }
            }
          }

          // Add legend labels for layered charts if missing
          if (layer.mark?.color && !layer.encoding?.color && index > 0) {
            // This layer has a hardcoded color but no legend - we'll handle this in resolve below
          }
        });
      }

      // Fix faceted charts with bars using fixed y values instead of proper encodings
      if (vegaSpec.facet && vegaSpec.spec?.layer) {
        console.info('🔧 VEGA-POST-PROCESS: Fixing faceted chart layer encodings');

        vegaSpec.spec.layer.forEach((layer, index) => {
          if (layer.mark?.type === 'bar' && layer.encoding?.y?.value !== undefined) {
            console.log(`Fixing bar layer ${index} with fixed y value`);

            // Remove the fixed y value and create proper bar encoding
            delete layer.encoding.y.value;

            // For horizontal bars, we need to swap x and y
            if (layer.encoding.x?.field && layer.encoding.x.type === 'quantitative') {
              // This should be a horizontal bar chart
              const xField = layer.encoding.x.field;
              const xConfig = { ...layer.encoding.x };

              // Swap x and y for horizontal bars
              layer.encoding.y = xConfig;
              layer.encoding.x = {
                field: vegaSpec.facet.row?.field || vegaSpec.facet.column?.field,
                type: 'nominal'
              };
            }
          }
        });
      }

      // Legend repair and synthesis both live in ./vegaLayerDefaults, where
      // the guards are documented and unit-tested. The dedup pass was inlined
      // here TWICE, byte-identically. The synthesis guard is also stricter
      // than the inline version it replaces: rejecting a set whose labels
      // collapse to one distinct value catches layers that share a y field,
      // which the previous field-name-length heuristic let through.
      deduplicateLegendDomains(vegaSpec);
      const legendResult = synthesizeColorLegend(vegaSpec);
      console.log(
        legendResult.added
          ? `🔧 VEGA-POST-PROCESS: Added color legend for [${legendResult.series.join(', ')}]`
          : `🔧 VEGA-POST-PROCESS: Skipped legend synthesis (${legendResult.skipped})`
      );

      // Fix invalid color-NAME string VALUES ("#green", "rainbow", "gradient",
      // "multicolor"). D-319: this was an inline string-replace that renamed
      // EVERY "gradient" token, including the KEY of a legitimate gradient-fill
      // object ({"gradient":"linear",...} -> {"#4ecdc4":"linear",...}), so the
      // gradient did not survive preprocessing and the mark rendered with no
      // fill (w3-07). fixBogusColorNameValues anchors the palette-name
      // substitutions to a VALUE position, leaving gradient objects intact.
      vegaSpec = fixBogusColorNameValues(vegaSpec);
      console.info('🔧 VEGA-POST-PROCESS: Applied color-name value fixes to spec');

      // Validate the spec before rendering
      if (!vegaSpec || typeof vegaSpec !== 'object') {
        throw new Error('Invalid Vega-Lite specification: spec must be an object');
      }

      // Whether the AUTHOR supplied a positive top-level height, captured here
      // BEFORE the default below can fill one in. The small-height floor
      // further down must fire only for a DEFAULTED height, never for an
      // authored sparkline / wide-and-short height (D-267).
      const _heightWasAuthored =
        typeof vegaSpec.height === 'number' && vegaSpec.height > 0;

      // Measured container geometry. applySizing() decides whether the chart
      // uses 'container' width or a pixel width, but it still needs a concrete
      // fallback measurement, and availableHeight is used below and in the
      // vega-embed options. The 400/300 floors keep a chart usable when the
      // container has not been laid out yet and reports 0.
      const containerRect = container.getBoundingClientRect();
      const availableWidth = Math.max(containerRect.width - 40, 400); // account for padding
      const availableHeight = Math.max(containerRect.height || 400, 300);

      // Width + autosize are resolved by the pure helpers in ./vegaSizing so
      // the decision is unit-testable without vegaEmbed/jsdom. See that module
      // for why a fixed pixel width is never used for an inline chart, and for
      // why width:'container' is paired with autosize 'fit-x' rather than
      // 'pad' (pad adds axis/label extent outside a plot area already sized to
      // the full container, so the assembled view overflows it).
      const _sizing = applySizing(vegaSpec, availableWidth);
      if (_sizing.replacedWidth !== null) {
        console.info(
          `🔧 VEGA-WIDTH: Replaced authored width ${_sizing.replacedWidth} ` +
          `with '${_sizing.width}' (fixed widths are not used for inline charts)`
        );
      }

      // Only set height if not explicitly specified and not using complex layouts
      // A composite spec's top-level height is a PER-CELL height, so a default
      // sized for one chart gets multiplied by the cell count: six row facets
      // at 500px assembled to 3144px tall. isCompositeSpec also covers concat,
      // repeat and channel faceting, none of which this guard excluded.
      if (!vegaSpec.height && vegaSpec.height !== 0 && !isCompositeSpec(vegaSpec)) {
        // For simple charts without explicit height, use a reasonable default
        vegaSpec.height = Math.min(availableHeight * 0.8, 500);
      }

      // D-309/D-500: a bar chart with a few but VERY LONG nominal x labels is
      // transposed to horizontal bars BEFORE axis defaulting — the long labels
      // move to the y axis where they lie flat, so the rotation/overlap/title-
      // collision failure of the vertical form never arises. No-op for every
      // other chart shape (guarded on mark, channel types, cardinality, length).
      if (transposeLongLabelBarChart(vegaSpec, availableWidth)) {
        console.info('🔧 VEGA-POST-PROCESS: transposed long-label bar chart to horizontal (D-309/D-500)');
      }

      // Axis label defaults, injected ONCE per channel. Extracted to
      // ./vegaLayerDefaults, which additionally handles
      // resolve.axis:'independent' — where layers draw separate axes, so a
      // per-layer default is correct and a single shared one is not.
      const axesDefaulted = applySharedAxisDefaults(vegaSpec);
      if (axesDefaulted.length > 0) {
        console.info(`🔧 VEGA-POST-PROCESS: Applied axis label defaults to ${axesDefaulted.join(', ')}`);
      }

      // Ensure it has a schema if not present
      if (!vegaSpec.$schema) {
        vegaSpec.$schema = 'https://vega.github.io/schema/vega-lite/v5.json';
      }

      // Normalize radial charts without replacing the fields selected by the
      // caller. Replacing these encodings with hard-coded `level` and `skill`
      // fields makes otherwise valid specs render as an empty chart.
      if (vegaSpec.encoding?.theta && vegaSpec.encoding?.radius) {
        const existingMark = typeof vegaSpec.mark === 'object' ? vegaSpec.mark : {};
        vegaSpec.mark = { ...existingMark, type: 'arc' };
      }

      // Fix common violin plot specification issues - correct field mappings for density transform
      if (vegaSpec.transform && vegaSpec.transform.some((t: any) => t.density)) {
        console.log('Processing violin plot specification');

        // For violin plots with density transform, we need to fix the encoding
        // The density transform creates 'value' (x-axis) and 'density' (y-axis) fields
        if (vegaSpec.encoding) {
          // Check if this is incorrectly mapping original data fields instead of density output
          const hasIncorrectMapping = vegaSpec.encoding.x && vegaSpec.encoding.y &&
            (vegaSpec.encoding.x.field !== 'value' || vegaSpec.encoding.y.field !== 'density');

          if (hasIncorrectMapping) {
            console.log('Fixing violin plot field mappings for density transform');

            // Store the grouping field for faceting/coloring
            const groupField = vegaSpec.transform.find((t: any) => t.density)?.groupby?.[0];

            // Fix the encoding to use density transform output fields
            vegaSpec.encoding = {
              x: {
                field: 'value',
                type: 'quantitative',
                title: vegaSpec.encoding.y?.title || 'Value'
              },
              y: {
                field: 'density',
                type: 'quantitative',
                title: 'Density'
              },
              // Preserve color/faceting based on the grouping field
              ...(groupField && vegaSpec.encoding.color && { color: { ...vegaSpec.encoding.color, field: groupField } }),
              ...(groupField && vegaSpec.encoding.column && { column: { ...vegaSpec.encoding.column, field: groupField } }),
              ...(groupField && vegaSpec.encoding.row && { row: { ...vegaSpec.encoding.row, field: groupField } })
            };
          }
        }

        // Ensure proper mark configuration for violin plots  
        if (!vegaSpec.mark || (typeof vegaSpec.mark === 'string' && vegaSpec.mark === 'area')) {
          vegaSpec.mark = { type: "area", opacity: 0.7 };
        };
      }

      // Minimum WIDTH clamp removed: width is now either 'container' (a
      // string, so the numeric comparison was silently inert) or a measured
      // container width that already has a 400px floor via availableWidth.
      // Height keeps its floor — it is still a concrete pixel value — but the
      // floor applies ONLY to a height the plugin defaulted. An explicitly
      // authored small height (sparkline / wide-and-short aspect) is honoured
      // verbatim; inflating it to 300px silently killed those aspect ratios
      // (D-267). See applyHeightFloor in ./vegaSizing.
      if (vegaSpec.height) {
        vegaSpec.height = applyHeightFloor(vegaSpec.height, _heightWasAuthored);
      }

      // Fix unrecognized signal references that may be added during preprocessing
      const removeInvalidSignals = (obj: any): any => {
        if (obj && typeof obj === 'object') {
          if (Array.isArray(obj)) {
            return obj.map(removeInvalidSignals);
          } else {
            const cleaned: any = {};
            for (const [key, value] of Object.entries(obj)) {
              // Skip signal references that aren't defined
              if (key === 'signal' && typeof value === 'string' && value.includes('tier_focus')) {
                console.log('Removing invalid signal reference:', value);
                continue;
              }
              cleaned[key] = removeInvalidSignals(value);
            }
            return cleaned;
          }
        }
        return obj;
      };

      vegaSpec = removeInvalidSignals(vegaSpec);

      // Fix treemap charts missing x and color encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'rect' || vegaSpec.mark === 'rect') &&
        vegaSpec.params && vegaSpec.params.some(p => p.bind && p.bind.input === 'select') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.aggregate) &&
        vegaSpec.encoding && vegaSpec.encoding.y && !vegaSpec.encoding.x && !vegaSpec.encoding.color) {
        console.log('Fixing treemap chart x and color encodings');

        vegaSpec.encoding.x = {
          field: 'total_budget',
          type: 'quantitative',
          title: 'Budget'
        };
        vegaSpec.encoding.color = {
          field: 'display_category',
          type: 'nominal',
          title: 'Category'
        };
      }

      // Fix population density plots with sequence/coordinate issues
      if (vegaSpec.transform && vegaSpec.data?.values && vegaSpec.data.values[0]?.lat && vegaSpec.data.values[0]?.lon) {
        console.log('Fixing population density plot sequence and coordinates');

        // Fix any sequence transform that uses datum.count instead of datum.dot_count
        vegaSpec.transform.forEach(transform => {
          if (transform.calculate && transform.calculate.includes('datum.count')) {
            transform.calculate = transform.calculate.replace('datum.count', 'datum.dot_count');
            console.log('Fixed sequence transform to use dot_count');
          }
        });

        // Fix x/y encodings to use jittered coordinates correctly
        if (vegaSpec.encoding && (vegaSpec.encoding.x?.field === 'lat' || vegaSpec.encoding.y?.field === 'lon')) {
          vegaSpec.encoding.x = {
            field: 'jittered_lon',
            type: 'quantitative',
            axis: null
          };
          vegaSpec.encoding.y = {
            field: 'jittered_lat',
            type: 'quantitative',
            axis: null
          };
          console.log('Fixed x/y encodings to use jittered coordinates');
        }
      }

      // Fix sequence transforms that use expressions (need to be flattened)
      if (vegaSpec.transform && vegaSpec.transform.some(t => t.sequence && t.sequence.stop && t.sequence.stop.expr)) {
        console.log('Fixing sequence transform with expression');

        // Find the sequence transform and convert it to a flatten transform
        const sequenceIndex = vegaSpec.transform.findIndex(t => t.sequence);
        if (sequenceIndex >= 0) {
          const sequenceTransform = vegaSpec.transform[sequenceIndex];

          // Replace sequence with flatten transform
          vegaSpec.transform[sequenceIndex] = {
            flatten: [sequenceTransform.as || 'unit']
          };

          // Add a calculate transform to generate the sequence data
          vegaSpec.transform.splice(sequenceIndex, 0, {
            calculate: `sequence(1, datum.count + 1)`,
            as: sequenceTransform.as || 'unit'
          });
        }
      }

      // Fix indexOf function usage in calculate transforms (not supported in Vega-Lite)
      if (vegaSpec.transform && Array.isArray(vegaSpec.transform)) {
        vegaSpec.transform.forEach((transform, index) => {
          if (transform.calculate && transform.calculate.includes('indexOf(')) {
            console.log(`Fixing indexOf usage in transform ${index}: ${transform.calculate}`);

            // Replace indexOf with conditional expressions using regex
            let newCalculate = transform.calculate.replace(
              /indexOf\(\[([^\]]+)\],\s*([^)]+)\)/g,
              (match, arrayStr, field) => {
                console.log(`Match found: ${match}, Array: ${arrayStr}, Field: ${field}`);
                const items = arrayStr.split(',').map(item => item.trim().replace(/['"]/g, ''));
                console.log(`Parsed items:`, items);
                const conditions = items.map((item, idx) =>
                  `${field.trim()} == '${item}' ? ${idx}`
                ).join(' : ');
                const result = `(${conditions} : -1)`;
                console.log(`Generated replacement: ${result}`);
                return result;
              }
            );

            transform.calculate = newCalculate;
            console.log(`Final calculate: ${newCalculate}`);
          }
        });
      }

      // Fix strokeDash encoding without proper scale (causes 'slice' error)
      if (vegaSpec.encoding?.strokeDash && vegaSpec.encoding.strokeDash.type === 'nominal' && !vegaSpec.encoding.strokeDash.scale) {
        console.log('Fixing strokeDash encoding scale');
        vegaSpec.encoding.strokeDash.scale = {
          range: [[1, 0], [5, 5]]  // solid line, dashed line
        };
      }

      // Fix radar chart transform order - window transforms must come before calculate transforms that use them
      if (vegaSpec.transform && Array.isArray(vegaSpec.transform)) {
        const hasWindowTransform = vegaSpec.transform.some(t => t.window);
        const hasCalculateUsingSkillIndex = vegaSpec.transform.some(t =>
          t.calculate && t.calculate.includes('skill_index')
        );

        if (hasWindowTransform && hasCalculateUsingSkillIndex) {
          console.log('Fixing radar chart transform order');
          // Move window transforms before calculate transforms
          const windowTransforms = vegaSpec.transform.filter(t => t.window);
          const otherTransforms = vegaSpec.transform.filter(t => !t.window);
          vegaSpec.transform = [...windowTransforms, ...otherTransforms];
        }
      }

      // Fix population pyramid charts missing x and color encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'bar' || vegaSpec.mark === 'bar') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold && t.fold.includes('male') && t.fold.includes('female')) &&
        vegaSpec.encoding && vegaSpec.encoding.y && !vegaSpec.encoding.x && !vegaSpec.encoding.color) {
        console.log('Fixing population pyramid chart x and color encodings');

        vegaSpec.encoding.x = {
          field: 'signed_population',
          type: 'quantitative',
          title: 'Population',
          axis: {
            format: '~s'
          }
        };
        vegaSpec.encoding.color = {
          field: 'gender',
          type: 'nominal',
          scale: {
            domain: ['male', 'female'],
            range: ['#4575b4', '#d73027']
          },
          title: 'Gender'
        };
      }

      // Fix hierarchical drill-down charts missing x,y encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'bar' || vegaSpec.mark === 'bar') &&
        vegaSpec.params && vegaSpec.params.some(p => p.bind && p.bind.input === 'select') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && t.calculate.includes('drill_level')) &&
        vegaSpec.encoding && vegaSpec.encoding.color && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing hierarchical drill-down chart x,y encodings');

        vegaSpec.encoding.x = {
          field: 'display_category',
          type: 'nominal',
          title: 'Category'
        };
        vegaSpec.encoding.y = {
          field: 'total_value',
          type: 'quantitative',
          title: 'Value'
        };
      }

      // Fix 2D histograms missing x,y,color encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'rect' || vegaSpec.mark === 'rect') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.aggregate && t.groupby && t.groupby.length === 2 && t.groupby.every(g => g.bin)) &&
        vegaSpec.encoding && !vegaSpec.encoding.x && !vegaSpec.encoding.y && !vegaSpec.encoding.color) {
        console.log('Fixing 2D histogram x,y,color encodings');

        vegaSpec.encoding.x = {
          field: 'x_center',
          type: 'quantitative',
          title: 'X'
        };
        vegaSpec.encoding.y = {
          field: 'y_center',
          type: 'quantitative',
          title: 'Y'
        };
        vegaSpec.encoding.color = {
          field: 'count',
          type: 'quantitative',
          scale: { scheme: 'blues' },
          title: 'Count'
        };
      }

      // Fix combined violin/box plots with incorrect field references
      if (vegaSpec.layer && Array.isArray(vegaSpec.layer)) {
        vegaSpec.layer.forEach((layer, index) => {
          if (layer.transform && layer.transform.some(t => t.density) &&
            layer.mark && (layer.mark.type === 'area' || layer.mark === 'area') &&
            layer.encoding && layer.encoding.x && layer.encoding.x.field === 'value') {
            console.log(`Fixing violin layer ${index} field references`);

            // For violin plots, x should be the density transform output field 'value', not the original 'value'
            // The density transform creates new 'value' and 'density' fields
            layer.encoding.x = {
              field: 'value', // This is the density transform output, not original data
              type: 'quantitative',
              title: layer.encoding.x.title || 'Value'
            };

            // Remove xOffset as it's causing issues - the density field should control the shape
            if (layer.encoding.xOffset) {
              delete layer.encoding.xOffset;
              console.log(`Removed xOffset from violin layer ${index}`);
            }
          }
        });
      }

      // Fix gauge charts missing theta2 encoding (enhanced for multi-layer gauges)
      if (vegaSpec.facet && vegaSpec.spec && vegaSpec.spec.layer &&
        vegaSpec.spec.layer.some(layer => layer.mark && layer.mark.type === 'arc')) {
        console.log('Fixing multi-layer gauge chart encodings');

        vegaSpec.spec.layer.forEach((layer, index) => {
          if (layer.mark && layer.mark.type === 'arc') {
            // Case 1: Background arc with theta2 in mark - don't add theta encoding
            if (layer.mark.theta2 && layer.encoding?.color?.value) {
              // This is a background arc, remove any theta encodings we might have added
              if (layer.encoding.theta) {
                delete layer.encoding.theta;
                console.log(`Removed theta encoding from background arc layer ${index}`);
              }
              if (layer.encoding.theta2) {
                delete layer.encoding.theta2;
                console.log(`Removed theta2 encoding from background arc layer ${index}`);
              }
            }
            // Case 2: Data arc with theta field but missing theta2
            else if (layer.encoding && layer.encoding.theta && layer.encoding.theta.field && !layer.encoding.theta2) {
              layer.encoding.theta2 = { value: 0 };
              console.log(`Added theta2 to data arc layer ${index}`);
            }
          }
        });
      }

      // Fix geographic dot density plots with wrong x,y field references
      if (vegaSpec.mark && (vegaSpec.mark.type === 'circle' || vegaSpec.mark === 'circle') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.sequence) &&
        vegaSpec.encoding && vegaSpec.encoding.x && vegaSpec.encoding.y &&
        (vegaSpec.encoding.x.field === 'x' || vegaSpec.encoding.y.field === 'y') &&
        vegaSpec.data?.values && vegaSpec.data.values[0]?.lat && vegaSpec.data.values[0]?.lon) {
        console.log('Fixing geographic dot density plot x,y field references');

        vegaSpec.encoding.x = {
          field: 'jittered_lon',
          type: 'quantitative',
          axis: null
        };
        vegaSpec.encoding.y = {
          field: 'jittered_lat',
          type: 'quantitative',
          axis: null
        };
      }

      // Fix annual calendar charts missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'rect' || vegaSpec.mark === 'rect') &&
        vegaSpec.encoding && vegaSpec.encoding.x && vegaSpec.encoding.x.field === 'weekday' && !vegaSpec.encoding.y &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && t.calculate.includes('week('))) {
        console.log('Fixing annual calendar chart y-axis encoding');

        vegaSpec.encoding.y = {
          field: 'week',
          type: 'ordinal',
          title: 'Week of Year'
        };
      }

      // Fix hexbin plots missing x,y,size encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'circle' || vegaSpec.mark === 'circle') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.aggregate && t.groupby && t.groupby.some(g => g.bin)) &&
        vegaSpec.encoding && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing hexbin plot x,y,size encodings');

        vegaSpec.encoding.x = {
          field: 'x_center',
          type: 'quantitative',
          title: 'X'
        };
        vegaSpec.encoding.y = {
          field: 'y_center',
          type: 'quantitative',
          title: 'Y'
        };
        vegaSpec.encoding.size = {
          field: 'count',
          type: 'quantitative',
          title: 'Count',
          scale: { range: [50, 500] }
        };
      }

      // Fix stacked bar charts missing x,y encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'bar' || vegaSpec.mark === 'bar') &&
        vegaSpec.encoding && vegaSpec.encoding.color && !vegaSpec.encoding.x && !vegaSpec.encoding.y &&
        vegaSpec.data?.values && vegaSpec.data.values.length > 0) {
        console.log('Fixing stacked bar chart x,y encodings');

        const firstRow = vegaSpec.data.values[0];
        const fields = Object.keys(firstRow);
        const categoricalField = fields.find(f => typeof firstRow[f] === 'string' && f !== vegaSpec.encoding.color.field);
        const quantitativeField = fields.find(f => typeof firstRow[f] === 'number' && (f.includes('revenue') || f.includes('value') || f.includes('amount')));

        if (categoricalField && quantitativeField) {
          vegaSpec.encoding.x = {
            field: categoricalField,
            type: 'nominal',
            title: categoricalField.charAt(0).toUpperCase() + categoricalField.slice(1)
          };
          vegaSpec.encoding.y = {
            field: quantitativeField,
            type: 'quantitative',
            title: quantitativeField.charAt(0).toUpperCase() + quantitativeField.slice(1)
          };
        }
      }

      // Fix spiral charts missing x,y encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'circle' || vegaSpec.mark === 'circle') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && (t.calculate.includes('cos(') || t.calculate.includes('sin('))) &&
        vegaSpec.encoding && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing spiral chart x,y encodings');

        vegaSpec.encoding.x = {
          field: 'x',
          type: 'quantitative',
          axis: null
        };
        vegaSpec.encoding.y = {
          field: 'y',
          type: 'quantitative',
          axis: null
        };
      }

      // Fix diverging bar charts missing x and color encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'bar' || vegaSpec.mark === 'bar') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold && t.fold.includes('positive') && t.fold.includes('negative')) &&
        vegaSpec.encoding && vegaSpec.encoding.y && !vegaSpec.encoding.x && !vegaSpec.encoding.color) {
        console.log('Fixing diverging bar chart x and color encodings');

        vegaSpec.encoding.x = {
          field: 'value',
          type: 'quantitative',
          title: 'Value'
        };
        vegaSpec.encoding.color = {
          field: 'sentiment',
          type: 'nominal',
          scale: {
            domain: ['positive', 'negative'],
            range: ['#2ca02c', '#d62728']
          },
          title: 'Sentiment'
        };
      }

      // Fix scatter plots missing encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'point' || vegaSpec.mark === 'point' || vegaSpec.mark.type === 'circle') &&
        vegaSpec.data?.values && !vegaSpec.encoding?.x && !vegaSpec.encoding?.y) {
        console.log('Fixing scatter plot x,y encodings');
        const firstRow = vegaSpec.data.values[0];
        const numericFields = Object.keys(firstRow).filter(key => typeof firstRow[key] === 'number');
        if (numericFields.length >= 2) {
          vegaSpec.encoding = vegaSpec.encoding || {};
          vegaSpec.encoding.x = { field: numericFields[0], type: 'quantitative' };
          vegaSpec.encoding.y = { field: numericFields[1], type: 'quantitative' };
        }
      }

      // Fix line charts missing encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.data?.values && !vegaSpec.encoding?.x && !vegaSpec.encoding?.y && !vegaSpec.transform?.some(t => t.fold)) {
        console.log('Fixing line chart x,y encodings');
        const firstRow = vegaSpec.data.values[0];
        const fields = Object.keys(firstRow);
        const dateField = fields.find(f => firstRow[f] && (f.includes('date') || f.includes('time') || (typeof firstRow[f] === 'string' && firstRow[f].match(/\d{4}-\d{2}-\d{2}/))));
        const numericField = fields.find(f => typeof firstRow[f] === 'number');

        if (dateField && numericField) {
          vegaSpec.encoding = vegaSpec.encoding || {};
          vegaSpec.encoding.x = { field: dateField, type: 'temporal' };
          vegaSpec.encoding.y = { field: numericField, type: 'quantitative' };
        }
      }

      // Fix heatmaps missing encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'rect' || vegaSpec.mark === 'rect') &&
        vegaSpec.encoding?.color && !vegaSpec.encoding?.x && !vegaSpec.encoding?.y &&
        !vegaSpec.transform?.some(t => t.calculate && (t.calculate.includes('day(') || t.calculate.includes('week(')))) {
        console.log('Fixing heatmap x,y encodings');
        const firstRow = vegaSpec.data?.values?.[0];
        if (firstRow) {
          const fields = Object.keys(firstRow);
          const categoricalFields = fields.filter(f => typeof firstRow[f] === 'string' || typeof firstRow[f] === 'number');
          if (categoricalFields.length >= 2) {
            vegaSpec.encoding.x = { field: categoricalFields[0], type: 'nominal' };
            vegaSpec.encoding.y = { field: categoricalFields[1], type: 'nominal' };
          }
        }
      }

      // Fix violin plots missing x,y encodings after density transform
      if (vegaSpec.mark && (vegaSpec.mark.type === 'area' || vegaSpec.mark === 'area') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.density) &&
        vegaSpec.encoding && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing violin plot x,y encodings');

        // Add x and y encodings for density plot
        vegaSpec.encoding.x = {
          field: 'value',
          type: 'quantitative',
          title: 'Response Time'
        };
        vegaSpec.encoding.y = {
          field: 'density',
          type: 'quantitative',
          title: 'Density'
        };
      }

      // Fix histograms with aggregate count issues (enhanced)
      if (vegaSpec.mark === 'bar' && vegaSpec.encoding && vegaSpec.encoding.x && vegaSpec.encoding.x.bin &&
        vegaSpec.encoding.y && vegaSpec.encoding.y.aggregate === 'count') {
        console.log('Fixing histogram aggregate count encoding');

        // Ensure proper y encoding structure for count aggregate
        vegaSpec.encoding.y = {
          aggregate: 'count',
          type: 'quantitative',
          title: vegaSpec.encoding.y.title || 'Count'
        };
        // Remove any incorrect field reference
        delete vegaSpec.encoding.y.field;
      }

      // Fix calendar heatmaps missing x,y encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'rect' || vegaSpec.mark === 'rect') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && (t.calculate.includes('day(') || t.calculate.includes('week('))) &&
        vegaSpec.encoding && vegaSpec.encoding.color && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing calendar heatmap x,y encodings');

        // Add x and y encodings for calendar layout
        vegaSpec.encoding.x = {
          field: 'day',
          type: 'ordinal',
          title: 'Day of Week'
        };
        vegaSpec.encoding.y = {
          field: 'week',
          type: 'ordinal',
          title: 'Week'
        }
      }

      // Fix line charts with y encoding missing field property
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.encoding && vegaSpec.encoding.y && !vegaSpec.encoding.y.field) {
        console.log('Fixing line chart with y encoding missing field property');

        // If there's a fold transform, use the value field from it
        if (vegaSpec.transform && vegaSpec.transform.some(t => t.fold)) {
          const foldTransform = vegaSpec.transform.find(t => t.fold);
          const valueField = foldTransform?.as?.[1] || 'value';
          vegaSpec.encoding.y.field = valueField;
          console.log(`Added y field from fold transform: "${valueField}"`);
        } else if (vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && t.as === 'y')) {
          // If there's a calculated field 'y', use that
          vegaSpec.encoding.y.field = 'y';
          console.log('Added y field from calculated field: "y"');
        }
      }

      // Fix area charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'area' || vegaSpec.mark === 'area') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing area chart with fold transform missing y-axis encoding');

        // Find the fold transform to get the correct field name for the y-axis
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value'; // Default to 'value' if not specified

        vegaSpec.encoding.y = {
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        // Also add color encoding to distinguish the different areas
        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key'; // Default to 'key' if not specified
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal'
          };
        }
      }

      // Fix bar charts with fold transforms missing y-axis encoding for the 'value' field
      if (vegaSpec.mark && (vegaSpec.mark.type === 'bar' || vegaSpec.mark === 'bar') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && (!vegaSpec.encoding.y || !vegaSpec.encoding.y.field)) {
        console.log('Fixing bar chart with fold transform missing y-axis encoding for value field');

        // Find the fold transform to get the correct field name for the y-axis
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value'; // Use the second field from fold's 'as' array

        // Create or update y encoding
        if (!vegaSpec.encoding.y) {
          vegaSpec.encoding.y = {};
        }
        vegaSpec.encoding.y = {
          ...vegaSpec.encoding.y,
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        // Also add color encoding to distinguish the different characters
        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key'; // Use the first field from fold's 'as' array
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        };
      }

      // Fix bar charts with fold transforms missing y-axis encoding for the 'value' field
      if (vegaSpec.mark && (vegaSpec.mark.type === 'bar' || vegaSpec.mark === 'bar') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x &&
        (!vegaSpec.encoding.y || !vegaSpec.encoding.y.field) &&
        !vegaSpec.encoding.xOffset) {  // Don't apply if xOffset is used (different pattern)
        console.log('Fixing bar chart with fold transform missing y-axis encoding for value field');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        vegaSpec.encoding.y = {
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };
      }

      // Fix for bar charts missing y-axis encoding (common issue with flow/journey charts)
      if (vegaSpec.mark && (vegaSpec.mark === 'bar' || vegaSpec.mark.type === 'bar') &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y &&
        !vegaSpec.encoding.xOffset) {  // Don't apply if xOffset is used (different pattern)
        console.log('Fixing bar chart missing y-axis encoding');

        // Check if we have a calculated flow field or similar categorical field
        console.log('Fixing line chart with y encoding missing field property');

        // If there's a fold transform, use the value field from it
        if (vegaSpec.transform && vegaSpec.transform.some(t => t.fold)) {
          const foldTransform = vegaSpec.transform.find(t => t.fold);
          const valueField = foldTransform?.as?.[1] || 'value';
          vegaSpec.encoding.y.field = valueField;
          console.log(`Added y field from fold transform: "${valueField}"`);
        } else if (vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && t.as === 'y')) {
          // If there's a calculated field 'y', use that
          vegaSpec.encoding.y.field = 'y';
          console.log('Added y field from calculated field: "y"');
        }

        // If no fold transform or calculated field, look for a suitable field in the data
        if (!vegaSpec.encoding.y?.field && vegaSpec.data?.values && vegaSpec.data.values.length > 0) {
          const firstRow = vegaSpec.data.values[0];
          const flowField = vegaSpec.transform?.find(t => t.calculate && t.as)?.as;
          const categoricalFields = ['flow', 'source', 'target', 'category', 'group'];

          const yField = flowField || categoricalFields.find(field => firstRow.hasOwnProperty(field));
          if (yField) {
            vegaSpec.encoding.y = {
              field: yField,
              type: 'nominal',
              title: yField.charAt(0).toUpperCase() + yField.slice(1)
            };
            console.log(`Added y-axis encoding with field: ${yField}`);
          }
        }
      }

      // Fix regular line charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && (!vegaSpec.encoding.y || !vegaSpec.encoding.y.field)) {
        console.log('Fixing line chart with fold transform missing y-axis encoding');

        // Find the fold transform to get the correct field name for the y-axis
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        if (!vegaSpec.encoding.y) {
          vegaSpec.encoding.y = {};
        }
        vegaSpec.encoding.y = {
          ...vegaSpec.encoding.y,
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        // Also add color encoding to distinguish the different lines if not already present
        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix area charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'area' || vegaSpec.mark === 'area') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing area chart with fold transform missing y-axis encoding');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        vegaSpec.encoding.y = {
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix rect/heatmap charts with fold transforms missing y-axis and color encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'rect' || vegaSpec.mark === 'rect') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing rect chart with fold transform missing y-axis encoding');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const keyField = foldTransform?.as?.[0] || 'key'; // Element field
        const valueField = foldTransform?.as?.[1] || 'value'; // Mastery level field

        vegaSpec.encoding.y = {
          field: keyField,
          type: 'nominal',
          title: keyField.charAt(0).toUpperCase() + keyField.slice(1)
        };

        // Use the value field for color encoding to show intensity
        if (!vegaSpec.encoding.color) {
          vegaSpec.encoding.color = {
            field: valueField,
            type: 'quantitative',
            title: valueField.charAt(0).toUpperCase() + valueField.slice(1).replace('_', ' '),
            scale: {
              scheme: 'viridis'
            }
          };
        }
      }

      // Fix rect/heatmap charts with aggregate transforms missing color encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'rect' || vegaSpec.mark === 'rect') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.aggregate) &&
        vegaSpec.encoding && vegaSpec.encoding.x && vegaSpec.encoding.y && !vegaSpec.encoding.color) {
        console.log('Fixing rect chart with aggregate transform missing color encoding');

        // Look for calculated fields or aggregated fields to use for color
        const calculateTransform = vegaSpec.transform.find(t => t.calculate);
        const aggregateTransform = vegaSpec.transform.find(t => t.aggregate);

        let colorField: string | null = null;
        if (calculateTransform?.as) {
          colorField = calculateTransform.as; // Use calculated field like "effective_power"
        } else if (aggregateTransform?.aggregate) {
          // Use the first aggregated field
          colorField = aggregateTransform.aggregate[0]?.as;
        }

        if (colorField) {
          vegaSpec.encoding.color = {
            field: colorField,
            type: 'quantitative',
            title: colorField.charAt(0).toUpperCase() + colorField.slice(1).replace('_', ' '),
            scale: {
              scheme: 'blues'
            }
          };
          console.log(`Added color encoding with field: "${colorField}"`);
        }
      }

      // Fix line charts with detail encoding that may be interfering with proper rendering
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.encoding && vegaSpec.encoding.detail && vegaSpec.encoding.color &&
        vegaSpec.encoding.detail.field === vegaSpec.encoding.color.field) {
        console.log('Fixing line chart with redundant detail encoding');

        // Remove redundant detail encoding when it duplicates color encoding
        delete vegaSpec.encoding.detail;
        console.log('Removed redundant detail encoding that duplicated color encoding');

        // Ensure we have proper x and y encodings after field fixes
        if (vegaSpec.encoding.x && vegaSpec.encoding.y && vegaSpec.encoding.x.field && vegaSpec.encoding.y.field) {
          console.log(`Line chart encodings verified: x="${vegaSpec.encoding.x.field}", y="${vegaSpec.encoding.y.field}", color="${vegaSpec.encoding.color.field}"`);
        } else {
          console.warn('Line chart still missing required encodings after detail fix');
        }
      }

      // Fix line charts with fold transforms missing both x and y encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing line chart with fold transform missing both x and y encodings');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const keyField = foldTransform?.as?.[0] || 'key';
        const valueField = foldTransform?.as?.[1] || 'value';

        vegaSpec.encoding.x = {
          field: keyField,
          type: 'nominal',
          title: keyField.charAt(0).toUpperCase() + keyField.slice(1)
        };
        vegaSpec.encoding.y = {
          field: valueField,
          type: 'quantitative',
          title: valueField.charAt(0).toUpperCase() + valueField.slice(1).replace('_', ' ')
        };
      }

      // Fix chronological ordering for time-based fold transforms
      if (vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && vegaSpec.encoding.x.type === 'nominal') {
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        if (foldTransform?.fold && Array.isArray(foldTransform.fold)) {
          // Check if this looks like a time-based sequence that should be ordered
          const foldFields = foldTransform.fold;
          const hasTimeSequence = foldFields.some(field =>
            field.includes('before') || field.includes('after') ||
            field.includes('start') || field.includes('end') ||
            field.includes('initial') || field.includes('final')
          );

          if (hasTimeSequence) {
            console.log('Fixing chronological ordering for time-based fold transform');
            vegaSpec.encoding.x.sort = foldFields; // Use original fold order
          }
        }
      }

      // Fix line charts with fold transforms missing y-axis encoding for the folded value field
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && (!vegaSpec.encoding.y || !vegaSpec.encoding.y.field)) {
        console.log('Fixing line chart with fold transform missing y-axis encoding');

        // Find the fold transform to get the correct field name for the y-axis
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        if (!vegaSpec.encoding.y) {
          vegaSpec.encoding.y = {};
        }
        vegaSpec.encoding.y = {
          ...vegaSpec.encoding.y,
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        // Also add color encoding to distinguish the different lines if not already present
        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix area charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'area' || vegaSpec.mark === 'area') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing area chart with fold transform missing y-axis encoding');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        vegaSpec.encoding.y = {
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix line charts with y encoding missing field property
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.encoding && vegaSpec.encoding.y && !vegaSpec.encoding.y.field) {
        console.log('Fixing line chart with y encoding missing field property');

        // If there's a fold transform, use the value field from it
        if (vegaSpec.transform && vegaSpec.transform.some(t => t.fold)) {
          const foldTransform = vegaSpec.transform.find(t => t.fold);
          const valueField = foldTransform?.as?.[1] || 'value';
          vegaSpec.encoding.y.field = valueField;
          console.log(`Added y field from fold transform: "${valueField}"`);
        } else if (vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && t.as === 'y')) {
          // If there's a calculated field 'y', use that
          vegaSpec.encoding.y.field = 'y';
          console.log('Added y field from calculated field: "y"');
        }
      }

      // Fix regular line charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && (!vegaSpec.encoding.y || !vegaSpec.encoding.y.field)) {
        console.log('Fixing line chart with fold transform missing y-axis encoding');

        // Find the fold transform to get the correct field name for the y-axis
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        if (!vegaSpec.encoding.y) {
          vegaSpec.encoding.y = {};
        }
        vegaSpec.encoding.y = {
          ...vegaSpec.encoding.y,
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        // Also add color encoding to distinguish the different lines if not already present
        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix area charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'area' || vegaSpec.mark === 'area') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing area chart with fold transform missing y-axis encoding');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        vegaSpec.encoding.y = {
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix line charts with y encoding missing field property
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.encoding && vegaSpec.encoding.y && !vegaSpec.encoding.y.field) {
        console.log('Fixing line chart with y encoding missing field property');

        // If there's a fold transform, use the value field from it
        if (vegaSpec.transform && vegaSpec.transform.some(t => t.fold)) {
          const foldTransform = vegaSpec.transform.find(t => t.fold);
          const valueField = foldTransform?.as?.[1] || 'value';
          vegaSpec.encoding.y.field = valueField;
          console.log(`Added y field from fold transform: "${valueField}"`);
        } else if (vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && t.as === 'y')) {
          // If there's a calculated field 'y', use that
          vegaSpec.encoding.y.field = 'y';
          console.log('Added y field from calculated field: "y"');
        }
      }

      // Fix regular line charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && (!vegaSpec.encoding.y || !vegaSpec.encoding.y.field)) {
        console.log('Fixing line chart with fold transform missing y-axis encoding');

        // Find the fold transform to get the correct field name for the y-axis
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        if (!vegaSpec.encoding.y) {
          vegaSpec.encoding.y = {};
        }
        vegaSpec.encoding.y = {
          ...vegaSpec.encoding.y,
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        // Also add color encoding to distinguish the different lines if not already present
        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix area charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'area' || vegaSpec.mark === 'area') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing area chart with fold transform missing y-axis encoding');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        vegaSpec.encoding.y = {
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix line charts with y encoding missing field property
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.encoding && vegaSpec.encoding.y && !vegaSpec.encoding.y.field) {
        console.log('Fixing line chart with y encoding missing field property');

        // If there's a fold transform, use the value field from it
        if (vegaSpec.transform && vegaSpec.transform.some(t => t.fold)) {
          const foldTransform = vegaSpec.transform.find(t => t.fold);
          const valueField = foldTransform?.as?.[1] || 'value';
          vegaSpec.encoding.y.field = valueField;
          console.log(`Added y field from fold transform: "${valueField}"`);
        } else if (vegaSpec.transform && vegaSpec.transform.some(t => t.calculate && t.as === 'y')) {
          // If there's a calculated field 'y', use that
          vegaSpec.encoding.y.field = 'y';
          console.log('Added y field from calculated field: "y"');
        }
      }

      // Fix regular line charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && (!vegaSpec.encoding.y || !vegaSpec.encoding.y.field)) {
        console.log('Fixing line chart with fold transform missing y-axis encoding');

        // Find the fold transform to get the correct field name for the y-axis
        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        if (!vegaSpec.encoding.y) {
          vegaSpec.encoding.y = {};
        }
        vegaSpec.encoding.y = {
          ...vegaSpec.encoding.y,
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        // Also add color encoding to distinguish the different lines if not already present
        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix area charts with fold transforms missing y-axis encoding
      if (vegaSpec.mark && (vegaSpec.mark.type === 'area' || vegaSpec.mark === 'area') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing area chart with fold transform missing y-axis encoding');

        const foldTransform = vegaSpec.transform.find(t => t.fold);
        const yFieldName = foldTransform?.as?.[1] || 'value';

        vegaSpec.encoding.y = {
          field: yFieldName,
          type: 'quantitative',
          title: yFieldName.charAt(0).toUpperCase() + yFieldName.slice(1)
        };

        if (!vegaSpec.encoding.color) {
          const colorFieldName = foldTransform?.as?.[0] || 'key';
          vegaSpec.encoding.color = {
            field: colorFieldName,
            type: 'nominal',
            title: colorFieldName.charAt(0).toUpperCase() + colorFieldName.slice(1)
          };
        }
      }

      // Fix arc/pie charts missing theta encoding for segment sizing
      if (vegaSpec.mark && (vegaSpec.mark.type === 'arc' || vegaSpec.mark === 'arc') &&
        vegaSpec.encoding && vegaSpec.encoding.color && !vegaSpec.encoding.theta) {
        console.log('Fixing arc chart missing theta encoding for segment sizing');

        // Look for calculated fields first (like total_value)
        const calculatedField = vegaSpec.transform?.find(t => t.calculate && t.as)?.as;

        if (calculatedField) {
          // Verify the calculated field produces numeric values before using it as theta
          let isNumericField = false;
          if (vegaSpec.data?.values && Array.isArray(vegaSpec.data.values) && vegaSpec.data.values.length > 0) {
            const sampleValue = vegaSpec.data.values[0][calculatedField];
            isNumericField = typeof sampleValue === 'number';
          }
          // Also reject fields that are obviously parent/key references
          const isParentRef = calculatedField.includes('parent') || calculatedField.includes('key') || calculatedField.includes('id');

          if (isNumericField && !isParentRef) {
            vegaSpec.encoding.theta = {
              field: calculatedField,
              type: 'quantitative',
              title: calculatedField.charAt(0).toUpperCase() + calculatedField.slice(1).replace('_', ' ')
            };
            console.log(`Added theta encoding with calculated field: "${calculatedField}"`);
          } else {
            console.info(`🔧 ARC-THETA-SKIP: Skipping calculated field "${calculatedField}" - not numeric or is a reference field`);
          }
        }
      }

      // Fix line charts with fold transforms missing y-axis encoding for the folded value field
      if (vegaSpec.mark && (vegaSpec.mark.type === 'line' || vegaSpec.mark === 'line') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.fold) &&
        vegaSpec.encoding && vegaSpec.encoding.detail && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing parallel coordinates chart x,y encodings');

        // Add x and y encodings for parallel coordinates
        vegaSpec.encoding.x = {
          field: 'dimension',
          type: 'nominal',
          title: 'Dimensions'
        };
        vegaSpec.encoding.y = {
          field: 'value',
          type: 'quantitative',
          title: 'Value'
        };
      }

      // Fix isotope/dot plot charts missing x,y encodings
      if (vegaSpec.mark && (vegaSpec.mark.type === 'circle' || vegaSpec.mark === 'circle') &&
        vegaSpec.transform && vegaSpec.transform.some(t => t.sequence) &&
        vegaSpec.encoding && !vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing isotope chart x,y encodings');

        // Add x and y encodings using calculated positions
        vegaSpec.encoding.x = {
          field: 'x',
          type: 'ordinal',
          axis: null  // Hide axis for cleaner look
        };
        vegaSpec.encoding.y = {
          field: 'y',
          type: 'ordinal',
          axis: null  // Hide axis for cleaner look
        };
      }

      // Fix waterfall charts missing y-axis encoding
      if (vegaSpec.mark === 'bar' && vegaSpec.transform &&
        vegaSpec.transform.some(t => t.window && t.window.some(w => w.op === 'sum')) &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing waterfall chart y-axis encoding');

        // Add y and y2 encoding for proper waterfall display
        vegaSpec.encoding.y = {
          field: 'previous_sum',
          type: 'quantitative',
          title: 'Value'
        };
        vegaSpec.encoding.y2 = {
          field: 'sum',
          type: 'quantitative'
        };
      }

      // Fix for bar charts missing y-axis encoding (common issue with flow/journey charts)
      if (vegaSpec.mark && (vegaSpec.mark === 'bar' || vegaSpec.mark.type === 'bar') &&
        vegaSpec.encoding && vegaSpec.encoding.x && !vegaSpec.encoding.y) {
        console.log('Fixing bar chart missing y-axis encoding');

        // Check if we have a calculated flow field or similar categorical field
        const flowField = vegaSpec.transform?.find(t => t.calculate && t.as)?.as;
        const categoricalFields = ['flow', 'source', 'target', 'category', 'group'];

        let yField = flowField;
        if (!yField) {
          // Look for a suitable categorical field in the data
          if (vegaSpec.data?.values && vegaSpec.data.values.length > 0) {
            const firstRow = vegaSpec.data.values[0];
            yField = categoricalFields.find(field => firstRow.hasOwnProperty(field));
          }
        }

        if (yField) {
          vegaSpec.encoding.y = {
            field: yField,
            type: 'nominal',
            title: yField.charAt(0).toUpperCase() + yField.slice(1)
          };
          console.log(`Added y-axis encoding with field: ${yField}`);
        }
      }

      // Fix boxplot charts with invalid axis configuration
      if (vegaSpec.mark && (vegaSpec.mark.type === 'boxplot' || vegaSpec.mark === 'boxplot') &&
        vegaSpec.encoding && vegaSpec.encoding.x && vegaSpec.encoding.y) {
        console.log('Fixing boxplot chart axis configuration');

        // Boxplots need the continuous field on x-axis and categorical on y-axis, or vice versa
        // Check if we have the axes swapped (continuous on y, categorical on x)
        if (vegaSpec.encoding.x.type === 'nominal' && vegaSpec.encoding.y.type === 'quantitative') {
          console.log('Swapping x and y axes for boxplot to put continuous field on x-axis');

          // Swap the encodings
          const tempX = vegaSpec.encoding.x;
          vegaSpec.encoding.x = vegaSpec.encoding.y;
          vegaSpec.encoding.y = tempX;

          // Update titles appropriately
          if (!vegaSpec.encoding.x.title) vegaSpec.encoding.x.title = 'Value';
          if (!vegaSpec.encoding.y.title) vegaSpec.encoding.y.title = 'Category';

          console.log('Boxplot axes swapped successfully');
        }
      }

      // Fix for layered charts with selections
      if ((vegaSpec.layer || vegaSpec.facet || vegaSpec.vconcat || vegaSpec.hconcat) && vegaSpec.params) {
        // Check if we have selection parameters
        const selectionParams = vegaSpec.params.filter(param => param.select);

        if (selectionParams.length > 0) {
          console.log("Found top-level selection parameters in composite chart, applying fix");

          // Create a deep clone of the spec to avoid modifying the original
          const modifiedSpec = JSON.parse(JSON.stringify(vegaSpec));

          // Remove the top-level params
          delete modifiedSpec.params;

          if (modifiedSpec.layer) {
            if (!modifiedSpec.layer[0].params) modifiedSpec.layer[0].params = [];
            modifiedSpec.layer[0].params.push(...selectionParams);
            console.log("Moved selection parameters to first layer");
          } else if (modifiedSpec.facet) {
            if (!modifiedSpec.spec.params) modifiedSpec.spec.params = [];
            modifiedSpec.spec.params.push(...selectionParams);
            console.log("Moved selection parameters to facet spec");
          } else if (modifiedSpec.vconcat) {
            if (!modifiedSpec.vconcat[0].params) modifiedSpec.vconcat[0].params = [];
            modifiedSpec.vconcat[0].params.push(...selectionParams);
            console.log("Moved selection parameters to first vconcat view");
          } else if (modifiedSpec.hconcat) {
            if (!modifiedSpec.hconcat[0].params) modifiedSpec.hconcat[0].params = [];
            modifiedSpec.hconcat[0].params.push(...selectionParams);
            console.log("Moved selection parameters to first hconcat view");
          }

          // Use the modified spec
          vegaSpec = modifiedSpec;
        }
      }

      // Fix for top-level facet with transforms - transforms should be in spec
      if (vegaSpec.facet && vegaSpec.transform && !vegaSpec.spec) {
        console.log("Found top-level facet with transforms, moving transforms to spec");
        console.log("Original spec:", JSON.stringify(vegaSpec, null, 2));

        // Extract facet configuration and transforms
        const { facet, transform, layer, mark, encoding, ...otherProps } = vegaSpec;

        // Create the corrected spec structure
        const correctedSpec = {
          ...otherProps, // Preserve $schema, data, description, etc.
          facet: facet,
          spec: {
            transform: transform,
            ...(layer && { layer }),
            ...(mark && { mark }),
            ...(encoding && { encoding })
          }
        };

        vegaSpec = correctedSpec;
        console.log("Corrected facet specification structure:");
        console.log("New spec:", JSON.stringify(vegaSpec, null, 2));
      }

      // Fix for facet encoding incorrectly placed inside encoding object (common LLM mistake)
      if (vegaSpec.encoding?.facet) {
        console.log("Found facet in encoding, moving to top level");
        console.log("Original spec:", JSON.stringify(vegaSpec, null, 2));

        // Extract facet configuration
        const facetConfig = vegaSpec.encoding.facet;

        // Create new spec structure - preserve all original properties except mark and encoding
        const { mark, encoding, ...otherProps } = vegaSpec;

        // Create the corrected encoding without facet
        const correctedEncoding = { ...encoding };
        delete correctedEncoding.facet;

        const correctedSpec = {
          ...otherProps, // Preserve $schema, data, description, etc.
          facet: facetConfig,
          spec: {
            mark: mark,
            encoding: correctedEncoding
          }
        };

        vegaSpec = correctedSpec;
        console.log("Corrected facet specification structure:");
        console.log("New spec:", JSON.stringify(vegaSpec, null, 2));
      }

      // A wrapped facet's grid `columns` is honoured by Vega-Lite ONLY at the
      // operator top level. The encoding.facet -> operator rewrite above moves
      // the facet field def verbatim, burying `columns` at spec.facet.columns
      // where the compiler ignores it — collapsing an N-column wrap into one
      // compressed single row (D-234). Lift it to the top level. No-op unless a
      // buried positive columns is present, so non-wrapped/operator specs are
      // untouched.
      if (hoistFacetColumns(vegaSpec)) {
        console.info(`🔧 VEGA-FACET: hoisted wrapped-facet columns to top level (${vegaSpec.columns})`);
      }

      // A facet OPERATOR reads its per-cell width/height from the INNER `spec`;
      // a width/height on the operator top level is ignored and the cell falls
      // back to Vega-Lite's 300x300 default. The encoding.facet -> operator
      // rewrite above leaves the authored top-level width/height at the top
      // level, so the authored cell (e.g. 110x80) inflated to 300px and a
      // wrapped high-cell grid grew tall enough to be clipped by the capture
      // window (D-255 regression / D-312). Mirror the authored cell size down
      // to the inner spec where the operator honours it. No-op unless the
      // operator form is present with a usable top-level dimension.
      if (sinkFacetCellSize(vegaSpec)) {
        console.info(
          `🔧 VEGA-FACET: mirrored authored cell size to inner spec ` +
          `(w=${vegaSpec.spec?.width}, h=${vegaSpec.spec?.height})`
        );
      }

      // Pane width for text fitting: the live container width D3Renderer
      // measured (the plugin's own container is detached and reports 0), else
      // the local measurement with its gutter added back.
      const fitWidthPx = typeof spec.containerWidth === 'number' && spec.containerWidth > 0
        ? spec.containerWidth
        : availableWidth + 40;
      // Legend labels: with no measured pane, the 400px floor above cut
      // labels of a chart that was then drawn 1248px wide (headless render
      // page).  Use the viewport instead; a measured pane is unchanged.
      const legendFitWidthPx = typeof spec.containerWidth === 'number' && spec.containerWidth > 0
        ? spec.containerWidth
        : unmeasuredPaneWidthPx(fitWidthPx);

      // Pre-render legend optimization - configure legends to wrap based on estimated size
      const optimizeLegendLayout = (spec: any) => {
        const chartHeight = spec.height || 400;
        const maxLegendHeight = chartHeight * 0.6; // Legend shouldn't exceed 60% of chart height
        const estimatedItemHeight = 20; // Approximate height per legend item including padding
        const maxItemsPerColumn = Math.floor(maxLegendHeight / estimatedItemHeight);

        console.log(`Legend optimization: Chart height=${chartHeight}, Max legend height=${maxLegendHeight}, Max items per column=${maxItemsPerColumn}`);

        // Helper to count unique values in a field
        const countUniqueValues = (fieldName: string, data: any[]): number => {
          if (!data || !Array.isArray(data)) return 0;
          const uniqueValues = new Set();
          data.forEach((row: any) => {
            if (row[fieldName] !== undefined && row[fieldName] !== null) {
              uniqueValues.add(row[fieldName]);
            }
          });
          return uniqueValues.size;
        };

        // Helper to apply legend column wrapping
        // dataObj is the data OBJECT (may carry .values OR a generator such as
        // .sequence). D-266: when a legend field is transform-derived or the
        // data is generated, distinct-value counting yields 0 and Vega's default
        // symbolLimit (30) silently truncates the legend; estimateLegendCardinality
        // recovers an upper bound so high-cardinality legends still wrap/uncap.
        const applyLegendWrapping = (encoding: any, channel: string, dataObj: any) => {
          if (!encoding[channel] || !encoding[channel].field) return;

          // Don't wrap legends that are explicitly hidden
          if (encoding[channel].legend === null || encoding[channel].legend === false) return;
          if (encoding[channel].scale === null) return; // identity scale, no legend needed

          const fieldName = encoding[channel].field;
          const dataArr = Array.isArray(dataObj?.values) ? dataObj.values : [];
          const uniqueCount = countUniqueValues(fieldName, dataArr);
          const labelStrs: string[] = dataArr
            .map((r: any) => r?.[fieldName])
            .filter((v: any) => v !== null && v !== undefined)
            .map(String);
          // D-313: the width that keeps prefixed labels distinguishable. This
          // is a FLOOR, not the limit: it only guards prefix collisions, and
          // when labels share no prefix it collapses to Vega's default 160px
          // — which is exactly the value that was truncating labels that had
          // plenty of room. The actual limit is fitted to the longest label,
          // bounded by the space the legend's orientation leaves in the pane.
          const disambiguationPx = computeLegendLabelLimit(labelStrs);
          const authoredLegend = encoding[channel].legend && typeof encoding[channel].legend === 'object'
            ? encoding[channel].legend : {};
          // config.legend applies to every legend that does not override it:
          // an authored limit there is the author's, and its font size is the
          // one the labels are measured in.
          const authoredFit = resolveAuthoredLegendFit(authoredLegend, spec.config?.legend);
          const authoredLabelLimit = authoredFit.labelLimit !== null;
          const fitLabelLimit = (orient: string, columns: number): number => {
            if (authoredFit.labelLimit !== null) return authoredFit.labelLimit;
            // Generated / transform-derived data: strings unknown, keep the
            // prefix-safe fallback.
            if (labelStrs.length === 0) return disambiguationPx;
            return computeLegendLabelLimitPx({
              labels: labelStrs, containerWidthPx: legendFitWidthPx,
              orient, columns, floorPx: disambiguationPx, fontPx: authoredFit.fontPx,
            });
          };

          const applyWrapping = (count: number) => {
            const neededColumns = Math.ceil(count / maxItemsPerColumn);
            // An authored column count wins; otherwise cap at 3 to prevent horizontal overflow.
            const columns = typeof authoredLegend.columns === 'number' && authoredLegend.columns > 0
              ? authoredLegend.columns
              : Math.min(neededColumns, 3);
            const labelLimit = fitLabelLimit('bottom', columns);

            console.log(`Applying legend wrapping to ${channel} field "${fieldName}": ${count} items -> ${columns} columns (labelLimit=${labelLimit})`);

            if (!encoding[channel].legend) {
              encoding[channel].legend = {};
            }

            encoding[channel].legend = {
              ...encoding[channel].legend,
              columns: columns,
              symbolLimit: 0, // lift Vega's default 30-entry cap so nothing is dropped
              labelLimit: labelLimit, // fitted to the longest label within the pane; D-313 floor
              titleLimit: 100,
              orient: 'bottom', // Move to bottom to avoid vertical overflow
              offset: 5,
              padding: 3,
              rowPadding: 2,
              columnPadding: 6
            };
          };

          if (uniqueCount > maxItemsPerColumn) {
            applyWrapping(uniqueCount);
          } else if (uniqueCount === 0) {
            // Could not count from raw rows (generated/sequence data or a
            // transform-derived colour field). Estimate the cardinality and only
            // intervene when it EXCEEDS Vega's silent 30-entry truncation cap, so
            // legends that would render complete (<=30) are left byte-unchanged.
            const est = estimateLegendCardinality(dataObj, fieldName);
            if (est > VEGA_DEFAULT_SYMBOL_LIMIT) {
              applyWrapping(est);
            }
          } else if (!authoredLabelLimit && labelStrs.length > 0) {
            // The legend fits without wrapping, but Vega still clips every label
            // at its fixed 160px default. Lift that to what the labels need,
            // bounded by the pane. Left byte-unchanged when the default already
            // suffices, so short-labelled legends are untouched.
            const limit = fitLabelLimit(authoredFit.orient, authoredFit.columns);
            if (limit > VEGA_DEFAULT_LEGEND_LABEL_LIMIT) {
              encoding[channel].legend = { ...authoredLegend, labelLimit: limit };
              console.info(`🔧 LEGEND-FIT: ${channel} "${fieldName}" labelLimit ${VEGA_DEFAULT_LEGEND_LABEL_LIMIT} -> ${limit} (orient=${authoredFit.orient}, pane=${legendFitWidthPx}px)`);
            }
          }
        };

        // Get the main data source (as the OBJECT so generators are visible)
        const mainDataObj = spec.data || {};

        // Apply to main spec encoding
        if (spec.encoding) {
          ['color', 'fill', 'stroke', 'shape', 'size', 'opacity'].forEach(channel => {
            applyLegendWrapping(spec.encoding, channel, mainDataObj);
          });
        }

        // Apply to layer encodings
        if (spec.layer && Array.isArray(spec.layer)) {
          spec.layer.forEach((layer: any, layerIndex: number) => {
            if (layer.encoding) {
              // Use layer-specific data if available, otherwise use main data
              const layerDataObj = layer.data || spec.data || {};
              ['color', 'fill', 'stroke', 'shape', 'size', 'opacity'].forEach(channel => {
                applyLegendWrapping(layer.encoding, channel, layerDataObj);
              });
            }
          });
        }
      };

      // An authored legend labelLimit under ~1 character (labelLimit: 6,
      // meant as characters but read as px) renders every label as "…".
      // Replace it with a fitted width before the passes below treat it as
      // the author's choice.
      // Sized to the chart, not the unmeasured 400px floor: a bottom legend
      // spans the chart's views.
      const legendPaneKnown = typeof spec.containerWidth === 'number' && spec.containerWidth > 0
        ? spec.containerWidth : null;
      const legendRoomPx = legendWidthPx(
        legendPaneKnown, estimateChartWidthPx(vegaSpec, _sizing.width), fitWidthPx,
      );
      for (const r of repairTinyLegendLabelLimits(vegaSpec, legendRoomPx)) {
        console.info(`🔧 VEGA-LEGEND: ${r.site} legend labelLimit ${r.from}px shows no text; set to ${r.to}px`);
      }

      // Apply legend optimization before rendering
      optimizeLegendLayout(vegaSpec);

      // A composite spec keeps its authored per-view pixel width, and Vega
      // adds the y-axis and a default right-hand legend outside it. When that
      // sum is wider than the pane the whole SVG gets scaled down to fit (the
      // PDF pipeline shrinks any figure wider than the print column), so the
      // plot and its text shrink to make room for a legend that fits for free
      // below the plot. optimizeLegendLayout does not visit concat sub-views
      // and keys off entry count, not width; this pass is width-driven.
      const relocatedLegend = relocateOverflowingSideLegend(
        vegaSpec, estimateChartWidthPx(vegaSpec, _sizing.width), fitWidthPx,
      );
      if (relocatedLegend) {
        console.info(
          `🔧 VEGA-LEGEND: side legend (~${relocatedLegend.estimatedSideLegendPx}px) would push a ` +
          `${relocatedLegend.chartWidthPx}px chart past the ${relocatedLegend.paneWidthPx}px pane; ` +
          `moved below the plot in ${relocatedLegend.columns} column(s)`
        );
      }

      // A top/bottom legend wider than its own hconcat cell widens that
      // cell's whole grid column (Vega sizes columns by full cell bounds) and
      // shifts every later panel right. Runs after the relocation above,
      // which can itself move a legend to the bottom.
      for (const fit of fitNarrowConcatCellLegends(vegaSpec)) {
        console.info(
          `🔧 VEGA-LEGEND: ${fit.channel} legend (~${fit.estimatedLegendPx}px) is wider than its ` +
          `${fit.cellWidthPx}px hconcat cell ${fit.cellIndex}; ${fit.columns} column(s)` +
          (fit.flushed ? ', row bounds flush' : '')
        );
      }

      // D-262: thin dense text-mark layers so labels don't overprint into
      // unreadable composites. Data/point marks are untouched — only the labels
      // are uniformly sampled down to a readable density. Theme-independent.
      const decluttered = declutterDenseTextMarks(vegaSpec);
      if (decluttered > 0) {
        console.info(`🔧 VEGA-POST-PROCESS: Decluttered ${decluttered} dense text-mark layer(s) to reduce label overplot`);
      }

      // Generic fix for specifications that have conflicting width/height with container
      if (vegaSpec.width === 0 || vegaSpec.height === 0) {
        delete vegaSpec.width;
        delete vegaSpec.height;
      }

      // D-262: strip resolve.scale only where it hangs/mislayouts the renderer,
      // but PRESERVE it for a top-level LAYERED chart (the legitimate dual-axis
      // case). The blanket delete used to flatten an `independent` y-scale so a
      // bar+line combo collapsed the second series onto the first axis' domain.
      // Nested spec.resolve (faceted/repeated) is still stripped to avoid the
      // layout hang.
      // D-263 runs first: a concat whose shared colour domain provably hides a
      // sibling panel's marks gets `independent`, which sanitizeResolveScale
      // keeps for composites.
      resolveConcatScaleConflicts(vegaSpec);
      sanitizeResolveScale(vegaSpec);

      // A facet sub-layer with its own data filtered on `parent.<field>`
      // fails with `Unrecognized signal name: "parent"` (Vega-Lite hoists
      // layer data to the root, where no facet signal exists). Merge the rows
      // into the faceted dataset instead; see absorbFacetParentFilters.
      const absorbedLayers = absorbFacetParentFilters(vegaSpec);
      if (absorbedLayers) {
        console.info(
          `🔧 VEGA-FACET: merged ${absorbedLayers} sub-layer dataset(s) filtered on ` +
          `parent.<facet field> into the faceted data`
        );
      }

      // Rewrite literal currency symbols (£, €, ¥, …) in format strings to the
      // d3 currency placeholder `$`, capturing the symbol so we can restore it
      // via a matching formatLocale below. Prevents "invalid format" crashes.
      const currencySymbol = rewriteCurrencyFormats(vegaSpec);
      if (currencySymbol) {
        console.info(`🔧 VEGA-POST-PROCESS: Rewrote currency symbol "${currencySymbol}" in format strings to "$" and installing matching formatLocale`);
      }

      // vega-embed's own width/height options OVERWRITE the spec's values, and
      // for a composite spec those are per-cell dimensions — injecting the
      // container size there re-creates the overflow applySizing just resolved.
      const embedMaySize = !isCompositeSpec(vegaSpec);

      // D-257: reconcile theme-blind colours against the ACTIVE theme — set a
      // themed default text-mark fill (invisible near-black text marks in dark)
      // and nudge any explicit guide colour that is invisible on the effective
      // canvas (e.g. axis.labelColor:'black' in dark = 1.66:1). The Vega 'dark'
      // theme already whitens guide labels but not text marks or explicit
      // overrides, so this closes the gap without altering legible author colours.
      reconcileThemeColors(vegaSpec, isDarkMode);

      // Under fit-x the SVG is exactly the pane width and Vega neither wraps
      // nor shrinks a title, so a long one is clipped at both edges. Wrap an
      // authored string title/subtitle to the pane; an authored array or
      // `limit` is left alone.
      //
      // The width is the wider of the MEASURED pane and the chart's own
      // width: a composite keeps its authored view widths, so its title
      // spans far more than the pane.  An unmeasured pane (PDF print page,
      // detached render) is not a width; its 400px floor broke a ~1000px
      // chart's title at 400px.
      if (applyDefaultChartFont(vegaSpec)) {
        console.debug('🔧 VEGA-FONT: no config.font; using the UI font stack');
      }
      const paneWidthKnown = typeof spec.containerWidth === 'number' && spec.containerWidth > 0
        ? spec.containerWidth : null;
      const titleWidthPx = titleWrapWidthPx(
        paneWidthKnown, estimateChartWidthPx(vegaSpec, _sizing.width),
      );
      if (titleWidthPx !== null && wrapSpecTitles(vegaSpec, titleWidthPx)) {
        console.info(`🔧 TITLE-FIT: wrapped title to ${titleWidthPx}px`);
      }

      // G-72 / D-260, D-265: ensure the categorical colour range is adequate.
      // Both active theme palettes are only 10 entries (light 'excel' explicit,
      // dark 'tableau10' fallback), so >10 series alias/repeat (D-265); and the
      // light muted range dissolves at low mark opacity (D-260). This writes a
      // themed config.range.category only when needed and never over an
      // author-supplied colour scale/palette (see applyCategoricalPaletteFix).
      applyCategoricalPaletteFix(vegaSpec, isDarkMode);

      // D-258 (regression): the saturated palette keeps the LEGEND swatches
      // separable, but under the LIGHT theme a low-opacity categorical scatter
      // still washes together in the PLOT — compositing over #fff floods the
      // channels toward white and compresses between-group ΔE (16.6 on the dark
      // canvas vs 12.4 on white at opacity 0.35). Lift the effective light
      // opacity to the floor that restores dark-parity separability. Light-only
      // and categorical-only; the dark theme (which already survives) is
      // untouched, so the themes stay a matched pair.
      liftLowOpacityLightCategorical(vegaSpec, isDarkMode);

      // Apply theme
      const embedOptions: EmbedOptions = {
        actions: false,
        theme: isDarkMode ? 'dark' : 'excel',
        renderer: 'svg' as const, // Use SVG for better scaling with complex layouts
        scaleFactor: 1,
        // SSRF hardening (PenPal #83): refuse all external data fetches.
        loader: await getRestrictedVegaLoader(),
        ...(currencySymbol && { formatLocale: buildCurrencyLocale(currencySymbol) }),
        // Don't override width/height in embed options if they're set in the spec
        ...(embedMaySize && (!vegaSpec.width || vegaSpec.width === 0) && { width: availableWidth }),
        ...(embedMaySize && (!vegaSpec.height || vegaSpec.height === 0) && { height: availableHeight * 0.6 }),
        config: {
          // The 'excel' theme paints #fff; use the page's paper colour. A
          // background set in the spec still wins over this config value.
          ...(isDarkMode ? {} : { background: lightChartSurface() }),
          view: {
            // Only set continuous dimensions if not explicitly specified
            ...(embedMaySize && (!vegaSpec.width || vegaSpec.width === 0) && { continuousWidth: availableWidth }),
            ...(embedMaySize && (!vegaSpec.height || vegaSpec.height === 0) && { continuousHeight: availableHeight * 0.6 }),
            stroke: 'transparent' // Remove default border
          }
        }
      }

      // Final validation: ensure the spec is still valid after preprocessing
      if (vegaSpec.encoding && Object.keys(vegaSpec.encoding).length === 0) {
        throw new Error('Invalid Vega-Lite specification: all encoding channels were invalid and removed');
      }

      // Set explicit container dimensions for complex layouts
      if (vegaSpec.vconcat || vegaSpec.hconcat || vegaSpec.facet) {
        container.style.minHeight = `${availableHeight}px`;
      }

      // Remove loading spinner
      try {
        if (loadingSpinner && loadingSpinner.parentNode) {
          container.removeChild(loadingSpinner);
        }
      } catch (e) {
        console.warn('Could not remove loading spinner (this is normal for multiple renders):', e instanceof Error ? e.message : String(e));
      }

      // Create a fresh container div to ensure no conflicts
      const renderContainer = document.createElement('div');
      renderContainer.style.width = '100%';
      renderContainer.style.maxWidth = '100%';
      renderContainer.style.overflow = 'hidden';
      renderContainer.style.boxSizing = 'border-box';
      container.appendChild(renderContainer);

      const sanitizedSpec = vegaSpec;

      // Render the visualization
      // Deep clone and sanitize the spec one last time to be safe by serializing and parsing.
      // This removes any non-plain-object properties that might be causing issues.
      const finalSpec = JSON.parse(JSON.stringify(sanitizedSpec));

      // SSRF hardening (PenPal #83): strip any data.url before embedding so
      // no fetch is issued even if a downstream vegaEmbed path lacks the
      // restricted loader. Loss-free — the renderer only supports inline data.
      const _strippedUrls = stripExternalDataUrls(finalSpec);
      if (_strippedUrls > 0) {
        console.warn(`Vega-Lite: stripped ${_strippedUrls} external data.url reference(s) (not permitted)`);
      }

      // Make finalSpec available globally for debugging
      (window as any).__lastVegaSpec = finalSpec;

      console.log('Vega-Lite: About to call vegaEmbed with finalSpec:', finalSpec);
      console.log('🎯 VEGA-EMBED-CALL: About to render', {
        container: container.id || container.className,
        specType: finalSpec.mark || 'composite',
        hasData: !!finalSpec.data,
        embedOptions
      });
      console.log('Vega-Lite: finalSpec available as window.__lastVegaSpec');

      // Log final spec before rendering for violin plots
      if (finalSpec.transform && finalSpec.transform.some((t: any) => t.density)) {
        console.log('Final spec being sent to vega-embed for violin plot:', JSON.stringify(finalSpec, null, 2));
      }


      // Additional validation before calling vega-embed
      try {
        // Validate that all field references exist in the data
        if (finalSpec.encoding && finalSpec.data?.values && Array.isArray(finalSpec.data.values) && finalSpec.data.values.length > 0) {
          const dataFields = new Set();
          Object.keys(finalSpec.data.values[0]).forEach(key => dataFields.add(key));

          // Check encoding fields
          Object.values(finalSpec.encoding).forEach((encoding: any) => {
            if (encoding?.field && !dataFields.has(encoding.field) && !finalSpec.transform) {
              console.warn(`Field '${encoding.field}' referenced in encoding but not found in data`);
            }
          });
        } else if (finalSpec.transform) {
          // For specs with transforms (like violin plots), skip field validation
          // as fields may be generated by the transform
          console.log('Spec uses transforms, skipping field validation');
        } else {
          console.log('Skipping field validation for this spec type');
        }
      } catch (validationError) {
        console.warn('Spec validation warning:', validationError);
      }

      // Issue 32: strip encoding `condition` clauses that reference a param
      // declared nowhere in the spec. An undeclared-param condition drives the
      // Vega-Lite compiler into a synchronous non-terminating loop, so the
      // render hangs to the harness timeout with zero DOM output (the plugin's
      // own Promise.race timeout can't fire while the event loop is blocked).
      // Dropping the dangling condition leaves the base encoding intact; a
      // condition whose param IS declared is preserved unchanged.
      {
        const declaredParams = collectDeclaredParamNames(finalSpec);
        const droppedConds = dropDanglingParamConditions(finalSpec, declaredParams);
        if (droppedConds > 0) {
          console.warn(`🔧 VEGA-PARAM-GUARD: Dropped ${droppedConds} encoding condition(s) referencing undeclared param(s) to avoid a compile hang`);
        }
      }

      // D-314: a point/interval SELECTION param on a FACETED spec is fanned
      // out per facet cell, and the per-cell selection signals + legend
      // bindings compile to a dataflow that grows with the cell count and
      // exceeds the render timeout in both themes. A headless screenshot
      // cannot use hover/click anyway, so refuse the fan-out: drop the
      // selection param(s) and resolve their encoding conditions to the
      // matched (selected-state) branch. Non-faceted interactive specs and
      // non-selection (variable) params are untouched.
      {
        const { removedParams, resolvedConditions } = neutralizeFacetedSelectionParams(finalSpec);
        if (removedParams > 0) {
          console.warn(`🔧 VEGA-PARAM-GUARD: Neutralized ${removedParams} selection param(s) on a faceted spec (resolved ${resolvedConditions} condition(s)) to avoid a per-cell dataflow explosion`);
        }
      }

      // WORKAROUND: Remove $schema as it can cause parser issues in some Vega versions
      const embedSpec = { ...finalSpec };
      // Vega v5 specs must keep $schema so vega-embed selects the Vega runtime.
      // Removing it causes vega-embed to default to Vega-Lite, which rejects v5 syntax.
      const isVegaV5 = typeof finalSpec.$schema === 'string' &&
        finalSpec.$schema.includes('/vega/') && !finalSpec.$schema.includes('/vega-lite/');
      if (!isVegaV5) {
        delete embedSpec.$schema;
      }
      console.info('🔧 VEGA-EMBED:', isVegaV5 ? 'Preserved $schema for Vega v5' : 'Removed $schema for compatibility');

      // Add timeout to detect hanging renders
      const embedPromise = vegaEmbed(renderContainer, restrictEmbedUsermeta(embedSpec), embedOptions);
      const timeoutPromise = new Promise<never>((_, reject) =>
        setTimeout(() => reject(new Error('Vega-Lite render timeout after 15 seconds')), 15000)
      );

      console.log('🎯 VEGA-EMBED-CALL: Awaiting vegaEmbed...');
      const result = await Promise.race([embedPromise, timeoutPromise]);
      console.log('🎯 VEGA-EMBED-CALL: vegaEmbed completed successfully');

      if (!result) {
        throw new Error('vegaEmbed returned null/undefined result');
      }

      console.log('Vega-Lite: vegaEmbed completed successfully:', result);

      // Log successful render for violin plots
      if (finalSpec.transform && finalSpec.transform.some((t: any) => t.density)) {
        console.log('Violin plot vega-embed result:', result);
        console.log('Violin plot SVG element:', renderContainer.querySelector('svg'));
        console.log('Violin plot container dimensions:', renderContainer.getBoundingClientRect());
      }

      // CRITICAL FIX: Signal completion to parent component
      // Dispatch a custom event that D3Renderer can listen for
      const renderCompleteEvent = new CustomEvent('vega-render-complete', {
        detail: { success: true, container: renderContainer },
        bubbles: true
      });
      container.dispatchEvent(renderCompleteEvent);
      // Store the view for cleanup
      (container as any)._vegaView = result.view;

      // width:'container' compiles to a width signal initialised from
      // containerSize() === [el.clientWidth, el.clientHeight]. D3Renderer
      // renders plugins into a DETACHED div and only appends it to the live
      // DOM after render() resolves, so clientWidth is 0 at init time. Zero
      // is finite, so Vega-Lite's `isFinite(...) ? ... : config.view.width`
      // fallback does not fire and the view initialises at width 0 — which
      // is why the chart appears as a vertical line segment until some later
      // window:resize re-evaluates the signal.
      //
      // Re-measure once the node is actually attached and push the real
      // width into the signal. Only needed for the 'container' width mode;
      // a pixel width was never measured from the DOM.
      if (finalSpec.width === 'container' && result.view) {
        const view = result.view;
        const syncContainerWidth = () => {
          // view.container() is the element vega-embed initialised into.
          const el: HTMLElement | null = typeof view.container === 'function'
            ? view.container() : null;
          const measured = el?.clientWidth ?? 0;
          if (!measured) return false;
          try {
            if (view.signal('width') !== measured) {
              view.signal('width', measured).run();
            }
          } catch (e) {
            console.warn('Vega-Lite: could not sync container width', e);
          }
          return true;
        };

        if (!syncContainerWidth()) {
          // Still detached (the normal D3Renderer case). Retry after the
          // append + layout that follows this render's resolution.
          let attempts = 0;
          const retry = () => {
            if (syncContainerWidth() || ++attempts > 20) return;
            requestAnimationFrame(retry);
          };
          requestAnimationFrame(retry);
        }
      }

      // Data labels (text marks) anchored near the end of a scale extend past
      // the plot by their own pixel length, and under fit-x anything past the
      // SVG edge is clipped. Vega does not lay out mark extents, so measure
      // after render and feed the overrun back as view padding: with
      // `contains: 'padding'` that shrinks the plot area and pulls the anchor
      // inward. The anchor moves by less than the padding grows (it sits at a
      // fraction of the plot width), so iterate a few times rather than solve.
      //
      // Only role-mark text is measured — axis labels, titles and legends are
      // laid out by Vega itself. Must wait for attach: a detached SVG reports
      // zero rects, which computeTextOverflow treats as "nothing to do".
      if (result.view) {
        const view = result.view;
        const fitTextMarks = async (): Promise<void> => {
          const el: HTMLElement | null = typeof view.container === 'function'
            ? view.container() : null;
          const svgEl = el?.querySelector('svg');
          if (!svgEl) return;
          for (let pass = 0; pass < 3; pass++) {
            const rects = Array.from(
              svgEl.querySelectorAll('g.mark-text.role-mark text'),
            ).map(t => t.getBoundingClientRect());
            const overflow = computeTextOverflow(rects, svgEl.getBoundingClientRect());
            if (!overflow.right && !overflow.left) return;
            try {
              const padding = growPadding(view.padding(), overflow);
              console.info(
                `🔧 VEGA-POST-RENDER: text marks overflow by ` +
                `${overflow.right}px right / ${overflow.left}px left; padding -> ` +
                JSON.stringify(padding),
              );
              view.padding(padding);
              await view.runAsync();
            } catch (e) {
              console.warn('Vega-Lite: could not grow padding for clipped labels', e);
              return;
            }
          }
        };
        let fitAttempts = 0;
        const whenAttached = () => {
          const el: HTMLElement | null = typeof view.container === 'function'
            ? view.container() : null;
          if (!el || !el.isConnected || !el.clientWidth) {
            if (++fitAttempts <= 20) requestAnimationFrame(whenAttached);
            return;
          }
          void fitTextMarks();
        };
        requestAnimationFrame(whenAttached);
      }

      // A faceted spec's width is a PER-CELL width, and the width vegaSizing
      // had to work from was the 400px detached floor (D3Renderer appends
      // tempContainer only after this render resolves), so what the spec
      // carries right now is an estimate that cannot be correct. Measure the
      // real relationship instead of guessing at chrome.
      //
      // Every faceting spelling compiles to one settable `child_width` signal,
      // and assembled width is linear in it: `slope * cell + chrome`, where
      // slope is the number of horizontally-tiled cells. Two probe points give
      // the exact model. Calibration runs HERE, while still detached and
      // therefore invisible; the solve happens once the real width is known.
      if (isFacetedSpec(finalSpec) && result.view) {
        const view = result.view;
        const model = await calibrateFacetView(view);
        if (!model) {
          console.warn(
            '🔧 VEGA-FACET-FIT: could not calibrate cell width; keeping the opening estimate'
          );
        } else {
          const fitToContainer = (): boolean => {
            const el: HTMLElement | null = typeof view.container === 'function'
              ? view.container() : null;
            // Same 0-is-not-a-measurement guard as the container-width sync
            // above: 0 is finite, and treating it as real is what produced the
            // original zero-width render.
            const target = el?.clientWidth ?? 0;
            if (!target) return false;
            void applyFacetCellWidth(view, model, target)
              .then((fit) => {
                // A grid that cannot fit even at the floor must SCROLL rather
                // than clip. This container is overflow:visible by design and
                // nothing scales an oversized view back down, so without this
                // the right-hand cells are simply lost off the edge.
                if (fit.overflows) {
                  renderContainer.style.overflowX = 'auto';
                  renderContainer.style.maxWidth = '100%';
                }
                console.info(
                  `🔧 VEGA-FACET-FIT: ~${model.slope.toFixed(0)} cell(s) across, ` +
                  `chrome ~${Math.round(model.chrome)}px → cell ${fit.cellWidth}px, ` +
                  `assembled ${Math.round(fit.assembledWidth ?? 0)}px in ${target}px` +
                  (fit.clamped ? ' (at floor — scrolling)' : '')
                );
              })
              .catch((e) => console.warn('🔧 VEGA-FACET-FIT: fit failed', e));
            return true;
          };

          if (!fitToContainer()) {
            // Still detached, the normal D3Renderer case. Retry after the
            // append + layout that follows this render's resolution.
            let attempts = 0;
            const retry = () => {
              if (fitToContainer() || ++attempts > 20) return;
              requestAnimationFrame(retry);
            };
            requestAnimationFrame(retry);
          }
        }
      }

      // Post-render: add an HTML details panel for arc charts with descriptive text
      // The enhanceArcChartsWithTextLabels preprocessor stashes metadata on the spec
      // (__arcDescriptiveFields, __arcColorField, __arcColorScale).  We read it from
      // the pre-sanitized vegaSpec (finalSpec has been through JSON.stringify so the
      // __ keys survive).
      const arcDescFields: string[] = vegaSpec.__arcDescriptiveFields;
      const arcColorField: string = vegaSpec.__arcColorField;
      const arcColorScale: any = vegaSpec.__arcColorScale;
      if (arcDescFields && arcDescFields.length > 0 && vegaSpec.data?.values) {
        console.info('🔧 ARC-DETAILS-PANEL: Building descriptive details panel');

        const dataValues: any[] = vegaSpec.data.values;
        const colorDomain: string[] = arcColorScale?.domain || dataValues.map((d: any) => d[arcColorField]);
        const colorRange: string[] = arcColorScale?.range || [];

        const detailsPanel = document.createElement('div');
        detailsPanel.className = 'vega-arc-details-panel';
        detailsPanel.style.cssText = `
          margin: 12px 8px 4px;
          padding: 12px 16px;
          border-radius: 6px;
          background: ${isDarkMode ? 'rgba(255,255,255,0.06)' : 'rgba(0,0,0,0.03)'};
          border: 1px solid ${isDarkMode ? 'rgba(255,255,255,0.1)' : 'rgba(0,0,0,0.08)'};
          font-family: system-ui, -apple-system, sans-serif;
          font-size: 13px;
          line-height: 1.6;
          color: ${isDarkMode ? '#ccc' : '#333'};
        `;

        const rows = dataValues.map((row: any) => {
          const label = row[arcColorField] || 'Unknown';
          const idx = colorDomain.indexOf(label);
          const swatchColor = idx >= 0 && idx < colorRange.length ? colorRange[idx] : '#888';

          const details = arcDescFields
            .map(f => row[f])
            .filter(v => typeof v === 'string' && v.length > 0)
            .join(' · ');

          return `
            <div style="display:flex; align-items:baseline; gap:8px; margin-bottom:6px;">
              <span style="
                display:inline-block; width:12px; height:12px; min-width:12px;
                border-radius:3px; background:${escapeHtml(String(swatchColor))}; margin-top:3px;
              "></span>
              <span>
                <strong style="color:${isDarkMode ? '#eee' : '#222'}">${escapeHtml(String(label))}:</strong>
                ${escapeHtml(details)}
              </span>
            </div>`;
        }).join('');

        detailsPanel.innerHTML = rows;
        container.appendChild(detailsPanel);
        console.info('🔧 ARC-DETAILS-PANEL: Added details panel with', dataValues.length, 'entries');
      }

      // Parent height propagation is owned SOLELY by the ResizeObserver in
      // setupVegaLiteResizing() below. This 100ms timer was one of three
      // mechanisms writing the same height/minHeight on the same parents
      // (the others being forceContainerResize's 100ms + 500ms timers), which
      // is why a single render logged duplicate resize lines per container.
      // The observer is the only one that reacts to actual size change rather
      // than guessing at a settling time, so it is the one kept.

      // Set up Vega-Lite specific resize handling
      const setupVegaLiteResizing = () => {
        const vegaEmbedDiv = renderContainer.querySelector('.vega-embed') as HTMLElement;
        const vegaSvg = renderContainer.querySelector('svg') as SVGSVGElement;


        // Only create one observer per renderContainer
        if ((renderContainer as any)._vegaResizeObserver) {
          return;
        }

        if (vegaEmbedDiv || vegaSvg) {
          const targetElement = vegaEmbedDiv || vegaSvg;

          let resizeRafId: number | null = null;
          const vegaResizeObserver = new ResizeObserver((entries) => {
            if (resizeRafId !== null) return;
            resizeRafId = requestAnimationFrame(() => {
              resizeRafId = null;
              for (const entry of entries) {
                const actualHeight = entry.contentRect.height;
                const actualWidth = entry.contentRect.width;

                // Update parent containers
                let parent = container.parentElement;
                while (parent && (parent.classList.contains('d3-container') || parent.classList.contains('vega-lite-container'))) {
                  const parentElement = parent as HTMLElement;
                  const currentHeight = parentElement.getBoundingClientRect().height;

                  if (currentHeight < actualHeight + 40) {
                    parentElement.style.height = `${actualHeight + 40}px`;
                    parentElement.style.minHeight = `${actualHeight + 40}px`;
                    parentElement.style.overflow = 'visible';
                  }

                  parent = parent.parentElement;
                }
              }
            });
          });

          vegaResizeObserver.observe(targetElement);
          (renderContainer as any)._vegaResizeObserver = vegaResizeObserver;
          renderContainer.setAttribute('data-vega-ro', '1');
        }
      };

      // Also set up a MutationObserver to catch when Vega-Lite adds elements
      const mutationObserver = new MutationObserver((mutations) => {
        mutations.forEach((mutation) => {
          if (mutation.type === 'childList') {
            mutation.addedNodes.forEach((node) => {
              if (node.nodeType === Node.ELEMENT_NODE) {
                const element = node as Element;
                if (element.classList.contains('vega-embed') || element.tagName.toLowerCase() === 'svg') {
                  console.log('Vega-Lite element added via mutation observer:', element.tagName, element.className);
                  setTimeout(setupVegaLiteResizing, 100);
                }
              }
            });
          }
        });
      });

      // Observe the render container for changes
      mutationObserver.observe(renderContainer, {
        childList: true,
        subtree: true
      });

      // Clean up mutation observer after a reasonable time
      setTimeout(() => {
        mutationObserver.disconnect();
      }, 5000);

      // Set up resizing with multiple attempts
      setTimeout(setupVegaLiteResizing, 100);
      setTimeout(setupVegaLiteResizing, 500);
      setTimeout(setupVegaLiteResizing, 1000);

      // Immediate size check and adjustment
      setTimeout(() => {
        const vegaEmbedDiv = renderContainer.querySelector('.vega-embed') as HTMLElement;
        if (vegaEmbedDiv) {
          const vegaRect = vegaEmbedDiv.getBoundingClientRect();
          console.log('Immediate Vega-Lite size check:', vegaRect);

          let parent = container.parentElement;
          while (parent && parent.classList.contains('d3-container')) {
            const parentRect = parent.getBoundingClientRect();
            console.log(`Parent ${parent.className} size:`, parentRect);

            if (parentRect.height < vegaRect.height + 40) {
              (parent as HTMLElement).style.height = `${vegaRect.height + 40}px`;
              (parent as HTMLElement).style.minHeight = `${vegaRect.height + 40}px`;
              console.log(`Immediately adjusted parent ${parent.className} to ${vegaRect.height + 40}px`);
            }
            parent = parent.parentElement;
          }
        }
      }, 200);

      // Store references to the vega view and container content
      const vegaContainer = renderContainer.querySelector('.vega-embed') as HTMLElement;

      // Add action buttons container
      const actionsContainer = document.createElement('div');
      actionsContainer.className = 'diagram-actions';
      // Position the buttons in the top-right corner, 12px higher than default
      actionsContainer.style.cssText = `
        position: absolute;
        top: -4px;
        right: 8px;
        z-index: 1000;
        opacity: 0;
        transition: opacity 0.2s ease-in-out;
      `;
      // The diagram-actions class from index.css will handle additional styling

      // Force container to have position: relative for absolute positioning
      container.style.position = 'relative';

      // Add Open button
      const openButton = document.createElement('button');
      openButton.innerHTML = '↗️ Open';
      openButton.className = 'diagram-action-button vega-lite-open-button';
      openButton.onclick = () => {
        // Get the SVG element - check both the stored container and current container
        let svgElement = vegaContainer?.querySelector('svg');
        if (!svgElement) {
          // Fallback: look in the current container
          svgElement = container.querySelector('svg');
        }
        if (!svgElement) return;

        console.log('Opening Vega-Lite visualization in popup');

        // Get the SVG dimensions
        const svgGraphics = svgElement as unknown as SVGGraphicsElement;
        let width = 800;
        let height = 600;

        try {
          // Try to get the bounding box
          const bbox = svgGraphics.getBBox();
          width = Math.max(bbox.width + 100, 600); // Add padding, minimum 600px
          height = Math.max(bbox.height + 150, 400); // Add padding, minimum 400px
        } catch (e) {
          console.warn('Could not get SVG dimensions, using defaults', e);
        }

        // Get SVG data
        const svgData = new XMLSerializer().serializeToString(svgElement);

        // Create an HTML document that will display the SVG responsively
        const htmlContent = `
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="UTF-8">
            <title>Vega-Lite Visualization</title>
            <style>
                :root {
                    --bg-color: #f8f9fa;
                    --text-color: #212529;
                    --toolbar-bg: #f1f3f5;
                    --toolbar-border: #dee2e6;
                    --button-bg: #4361ee;
                    --button-hover: #3a0ca3;
                }
                
                [data-theme="dark"] {
                    --bg-color: #212529;
                    --text-color: #f8f9fa;
                    --toolbar-bg: #343a40;
                    --toolbar-border: #495057;
                    --button-bg: #4361ee;
                    --button-hover: #5a72f0;
                }
                
                body {
                    margin: 0;
                    padding: 0;
                    display: flex;
                    flex-direction: column;
                    height: 100vh;
                    background-color: var(--bg-color);
                    color: var(--text-color);
                    font-family: system-ui, -apple-system, sans-serif;
                    transition: background-color 0.3s ease, color 0.3s ease;
                }
                
                .toolbar {
                    background-color: var(--toolbar-bg);
                    border-bottom: 1px solid var(--toolbar-border);
                    padding: 8px;
                    display: flex;
                    justify-content: space-between;
                    align-items: center;
                    transition: background-color 0.3s ease, border-color 0.3s ease;
                }
                
                .toolbar button {
                    background-color: var(--button-bg);
                    color: white;
                    border: none;
                    border-radius: 4px;
                    padding: 6px 12px;
                    cursor: pointer;
                    margin-right: 8px;
                    font-size: 14px;
                    transition: background-color 0.3s ease;
                }
                
                .toolbar button:hover {
                    background-color: var(--button-hover);
                }
                
                .theme-toggle {
                    background-color: transparent;
                    border: 1px solid var(--text-color);
                    color: var(--text-color);
                    padding: 4px 8px;
                    font-size: 12px;
                }
                
                .theme-toggle:hover {
                    background-color: var(--text-color);
                    color: var(--bg-color);
                }
                
                .container {
                    flex: 1;
                    display: flex;
                    justify-content: center;
                    align-items: center;
                    overflow: auto;
                    padding: 20px;
                    position: relative;
                }
                
                svg {
                    max-width: 100%;
                    max-height: 100%;
                    height: auto;
                    width: auto;
                    transition: all 0.3s ease;
                }
            </style>
        </head>
        <body data-theme="${isDarkMode ? 'dark' : 'light'}">
            <div class="toolbar">
                <div>
                    <button onclick="zoomIn()">Zoom In</button>
                    <button onclick="zoomOut()">Zoom Out</button>
                    <button onclick="resetZoom()">Reset</button>
                    <button class="theme-toggle" onclick="toggleTheme()">${isDarkMode ? '☀️ Light' : '🌙 Dark'}</button>
                </div>
                <div>
                    <button onclick="downloadSvg()">Download SVG</button>
                    <button onclick="downloadSpec()">Download Spec</button>
                </div>
            </div>
            <div class="container" id="svg-container">
            </div>
            <script>
                let currentScale = 1;
                let isDarkMode = ${isDarkMode};
                
                // Store the original Vega-Lite spec
                const vegaSpec = ${JSON.stringify(vegaSpec, null, 2)};

                // The inline chart as rendered in the chat. Shown at once and
                // kept if vega-embed cannot be loaded from the CDN. "<" is
                // escaped so chart text cannot close this script element.
                const fallbackSvg = ${JSON.stringify(svgData).replace(/</g, '\\u003c')};
                
                function zoomIn() { const s = document.querySelector('#svg-container svg'); if (s) { currentScale *= 1.2; s.style.transform = 'scale(' + currentScale + ')'; } }
                function zoomOut() { const s = document.querySelector('#svg-container svg'); if (s) { currentScale /= 1.2; s.style.transform = 'scale(' + currentScale + ')'; } }
                function resetZoom() { const s = document.querySelector('#svg-container svg'); if (s) { currentScale = 1; s.style.transform = 'scale(1)'; } }
                reRenderVegaVisualization();
                function toggleTheme() {
                    isDarkMode = !isDarkMode;
                    const body = document.body;
                    const themeButton = document.querySelector('.theme-toggle');
                    
                    if (isDarkMode) {
                        body.setAttribute('data-theme', 'dark');
                        themeButton.textContent = '☀️ Light';
                    } else {
                        body.setAttribute('data-theme', 'light');
                        themeButton.textContent = '🌙 Dark';
                    }
                    
                    // Re-render Vega-Lite visualization with new theme
                    reRenderVegaVisualization();
                }
                
                function reRenderVegaVisualization() {
                    const container = document.getElementById('svg-container');
                    if (!container) return;

                    // Never leave the pane empty: start from the inline snapshot.
                    if (!container.querySelector('svg')) container.innerHTML = fallbackSvg;

                    // Render into a hidden overlay that is attached and sized
                    // like the pane (width:'container' measures clientWidth), and
                    // swap it in only once it has produced an SVG. Until then, and
                    // on any failure, whatever chart is showing stays.
                    const target = document.createElement('div');
                    target.style.cssText = 'position:absolute;inset:0;visibility:hidden;';
                    container.appendChild(target);

                    // vega-embed merges spec.usermeta.embedOptions over the options
                    // below (GHSA-fhjj-hhxx-xwpp); the popup sets its own theme.
                    if (vegaSpec && vegaSpec.usermeta) delete vegaSpec.usermeta.embedOptions;
                    import('https://cdn.jsdelivr.net/npm/vega-embed@6').then(vegaEmbedModule => {
                        const vegaEmbed = vegaEmbedModule.default || vegaEmbedModule;
                        return vegaEmbed(target, vegaSpec, {
                            actions: false,
                            theme: isDarkMode ? 'dark' : 'excel',
                            renderer: 'svg',
                            scaleFactor: 1
                        });
                    }).then(() => {
                        const svg = target.querySelector('svg');
                        if (!svg) throw new Error('vega-embed produced no SVG');
                        svg.setAttribute('width', '100%');
                        svg.setAttribute('height', '100%');
                        svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');
                        target.style.cssText = 'width:100%;height:100%;';
                        Array.from(container.childNodes).forEach(n => {
                            if (n !== target) container.removeChild(n);
                        });
                    }).catch(err => {
                        console.error('Vega-Lite popup: live render failed; showing the inline chart', err);
                        if (target.parentNode) target.parentNode.removeChild(target);
                    });
                }
                
                function downloadSvg() {
                    const svg = document.querySelector('#svg-container svg');
                    if (!svg) return;
                    const svgData = new XMLSerializer().serializeToString(svg);
                    const svgDoc = \`<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">
\${svgData}\`;
                    
                    const svgBlob = new Blob([svgDoc], {type: 'image/svg+xml'});
                    const url = URL.createObjectURL(svgBlob);
                    
                    const link = document.createElement('a');
                    link.href = url;
                    link.download = 'vega-lite-visualization-${Date.now()}.svg';
                    document.body.appendChild(link);
                    link.click();
                    document.body.removeChild(link);
                    
                    setTimeout(() => URL.revokeObjectURL(url), 1000);
                }
                
                function downloadSpec() {
                    const specBlob = new Blob([JSON.stringify(vegaSpec, null, 2)], {type: 'application/json'});
                    const url = URL.createObjectURL(specBlob);
                    
                    const link = document.createElement('a');
                    link.href = url;
                    link.download = 'vega-lite-spec-${Date.now()}.json';
                    document.body.appendChild(link);
                    link.click();
                    document.body.removeChild(link);
                    
                    setTimeout(() => URL.revokeObjectURL(url), 1000);
                }
            </script>
        </body>
        </html>
        `;

        // Create a blob with the HTML content
        const blob = new Blob([htmlContent], { type: 'text/html' });
        const url = URL.createObjectURL(blob);

        // Open in a new window with specific dimensions
        const popupWindow = window.open(
          url,
          'VegaLiteVisualization',
          `width=${width},height=${height},resizable=yes,scrollbars=yes,status=no,toolbar=no,menubar=no,location=no`
        );

        // Focus the new window
        if (popupWindow) {
          popupWindow.focus();
          console.log('Popup window opened successfully');
        } else {
          console.error('Failed to open popup window - popup blocked?');
          alert('Popup blocked! Please allow popups for this site to open the visualization.');
        }

        // Clean up the URL object after a delay
        setTimeout(() => URL.revokeObjectURL(url), 10000);
      };
      actionsContainer.appendChild(openButton);

      // Add Save button
      const saveButton = document.createElement('button');
      saveButton.innerHTML = '💾 Save';
      saveButton.className = 'diagram-action-button vega-lite-save-button';
      saveButton.onclick = () => {
        // Get the SVG element - check both the stored container and current container
        let svgElement = vegaContainer?.querySelector('svg');
        if (!svgElement) {
          // Fallback: look in the current container
          svgElement = container.querySelector('svg');
        }
        if (!svgElement) return;

        console.log('Saving Vega-Lite visualization as SVG');

        // Create a new SVG with proper XML declaration and doctype
        const svgData = new XMLSerializer().serializeToString(svgElement);

        // Create a properly formatted SVG document with XML declaration
        const svgDoc = `<?xml version="1.0" encoding="UTF-8" standalone="no"?>
<!DOCTYPE svg PUBLIC "-//W3C//DTD SVG 1.1//EN" "http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd">
${svgData}`;

        // Create a blob with the SVG content
        const blob = new Blob([svgDoc], { type: 'image/svg+xml' });
        const url = URL.createObjectURL(blob);

        // Create a download link
        const link = document.createElement('a');
        link.href = url;
        link.download = `vega-lite-visualization-${Date.now()}.svg`;
        document.body.appendChild(link);
        console.log('Triggering download for:', link.download);
        link.click();
        document.body.removeChild(link);

        // Clean up the URL object after a delay
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      };
      actionsContainer.appendChild(saveButton);

      // Add Source button
      let showingSource = false;
      const originalVegaContainer = vegaContainer;
      const originalContent = vegaContainer?.innerHTML || '';
      const sourceButton = document.createElement('button');
      sourceButton.innerHTML = showingSource ? '🎨 View' : '📝 Source';
      sourceButton.className = 'diagram-action-button vega-lite-source-button';
      sourceButton.onclick = () => {
        showingSource = !showingSource;
        sourceButton.innerHTML = showingSource ? '🎨 View' : '📝 Source';

        if (showingSource) {
          // Hide the vega container and show source
          if (originalVegaContainer) {
            vegaContainer.style.display = 'none';
          }

          // Clear container and add source view
          const sourceView = document.createElement('pre');
          sourceView.style.cssText = `
            background-color: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'};
            padding: 16px;
            border-radius: 4px;
            overflow: auto;
            width: 100%;
            height: auto;
            max-height: 80vh;
            margin: 0;
            box-sizing: border-box;
            color: ${isDarkMode ? '#e6e6e6' : '#24292e'};
        `;
          sourceView.innerHTML = `<div style="
          font-weight: bold;
          color: ${isDarkMode ? '#58a6ff' : '#0366d6'};
          margin-bottom: 12px;
          font-size: 14px;
        ">📊 Vega-Lite Specification:</div><code>${escapeHtml(JSON.stringify(vegaSpec, null, 2))}</code>`;

          container.innerHTML = '';
          container.appendChild(sourceView);

          // Force parent container to accommodate the source view
          let parent = container.parentElement;
          while (parent && (parent.classList.contains('d3-container') || parent.classList.contains('vega-lite-renderer-container'))) {
            const parentElement = parent as HTMLElement;
            parentElement.style.height = 'auto';
            parentElement.style.minHeight = 'auto';
            parentElement.style.overflow = 'auto';
            parent = parent.parentElement;
          }

          // Re-add the actions container after clearing innerHTML
          container.insertBefore(actionsContainer, container.firstChild);
        } else {
          // Restore the visualization
          const sourceView = container.querySelector('pre');
          if (sourceView) {
            container.removeChild(sourceView);
          }

          // Restore the vega container
          if (originalVegaContainer && originalVegaContainer.parentNode !== container) {
            originalVegaContainer.style.display = '';
            container.appendChild(originalVegaContainer);
          } else if (originalVegaContainer) {
            originalVegaContainer.style.display = '';
          } else {
            // Re-render the visualization if the container was lost
            const renderContainer = document.createElement('div');
            renderContainer.style.cssText = 'width: 100%; max-width: 100%; overflow: hidden; box-sizing: border-box;';
            container.appendChild(renderContainer);
            vegaEmbed(renderContainer, restrictEmbedUsermeta(vegaSpec), embedOptions);
          }
          // Re-add the actions container
          container.insertBefore(actionsContainer, container.firstChild);

          // Restore parent container sizing for visualization
          let parent = container.parentElement;
          while (parent && (parent.classList.contains('d3-container') || parent.classList.contains('vega-lite-renderer-container'))) {
            const parentElement = parent as HTMLElement;
            // Let the visualization determine its own height again
            parentElement.style.height = '';
            parent = parent.parentElement;
          }
        };
      };
      actionsContainer.appendChild(sourceButton);

      // Force the container to have position: relative
      container.style.position = 'relative';

      // Insert actions container at the beginning of the container
      container.insertBefore(actionsContainer, container.firstChild);

      // Ensure the actions container is visible on hover
      container.addEventListener('mouseenter', () => actionsContainer.style.opacity = '1');
      container.addEventListener('mouseleave', () => actionsContainer.style.opacity = '0');

      // Post-render fixes for sizing issues
      setTimeout(() => {
        const svgElement = container.querySelector('svg');
        const vegaEmbedDiv = container.querySelector('.vega-embed') as HTMLElement;

        // Width is delegated to Vega via "width: 'container'", so there is no
        // longer an "explicit width" case to branch on. Height remains a
        // concrete pixel value and still needs the auto-height treatment.
        const hasExplicitHeight = vegaSpec.height && vegaSpec.height > 0;

        // The scale() transform that used to live here is deliberately gone.
        // It measured the SVG against its parent and applied a CSS transform
        // of up to 2.5x with "transformOrigin: center" — a visual scale that
        // does not affect layout, so it could only ever mask a sizing bug
        // while introducing a second, competing notion of the chart's size.
        // With Vega sizing to the container there is no gap left to paper over.

        // Critical fix: Ensure vega-embed div doesn't exceed parent width
        if (vegaEmbedDiv) {
          vegaEmbedDiv.style.maxWidth = '100%';
          vegaEmbedDiv.style.overflow = 'hidden';
        }

        if (svgElement) {
          svgElement.style.width = '100%';
          svgElement.style.maxWidth = '100%';

          if (!hasExplicitHeight) {
            svgElement.style.height = 'auto';
          }

          svgElement.style.display = 'block';

          console.log(">>> vegaLitePlugin: SVG sizing applied:", {
            svgWidth: svgElement.style.width,
            containerWidth: container.getBoundingClientRect().width,
            svgRect: svgElement.getBoundingClientRect()
          });
        }

        if (vegaEmbedDiv) {
          vegaEmbedDiv.style.width = '100%';
          vegaEmbedDiv.style.maxWidth = '100%';
        }

        // Force parent containers to use full width
        let parent = container.parentElement;
        while (parent && parent.classList.contains('d3-container')) {
          (parent as HTMLElement).style.width = '100%';
          (parent as HTMLElement).style.maxWidth = '100%';
          parent = parent.parentElement;
        }

        // Add global debugging functions to window
        (window as any).debugVegaLite = {
          container,
          svgElement,
          vegaEmbedDiv,
          getSVGActualSize: () => {
            if (!svgElement) return null;
            const rect = svgElement.getBoundingClientRect();
            const viewBox = svgElement.getAttribute('viewBox');
            const [vbX, vbY, vbWidth, vbHeight] = viewBox ? viewBox.split(' ').map(Number) : [0, 0, 0, 0];
            return {
              actualWidth: rect.width,
              actualHeight: rect.height,
              viewBoxWidth: vbWidth,
              viewBoxHeight: vbHeight,
              scaleRatio: rect.width / vbWidth
            };
          },
          // console.info, not log: production strips console.log (craco.config.js).
          inspect: () => {
            console.info('=== Vega-Lite Debug Info ===');
            console.info('Container:', container);
            console.info('SVG Element:', svgElement);
            console.info('Vega Embed Div:', vegaEmbedDiv);

            if (svgElement) {
              console.info('SVG getBoundingClientRect():', svgElement.getBoundingClientRect());
              console.info('SVG viewBox:', svgElement.getAttribute('viewBox'));
              console.info('SVG style:', svgElement.style.cssText);
              console.info('SVG computed style:', window.getComputedStyle(svgElement));
            }

            if (vegaEmbedDiv) {
              console.info('Embed div getBoundingClientRect():', vegaEmbedDiv.getBoundingClientRect());
              console.info('Embed div style:', vegaEmbedDiv.style.cssText);
              console.info('Embed div computed style:', window.getComputedStyle(vegaEmbedDiv));
            }

            console.info('Container getBoundingClientRect():', container.getBoundingClientRect());

            // Check if SVG is being clipped
            const svgRect = svgElement?.getBoundingClientRect();
            const containerRect = container.getBoundingClientRect();
            if (svgRect && containerRect) {
              console.info('SVG overflow check:', {
                svgBottom: svgRect.bottom,
                containerBottom: containerRect.bottom,
                isOverflowing: svgRect.bottom > containerRect.bottom,
                overflowAmount: svgRect.bottom - containerRect.bottom
              });
            }

            // Check parent containers that might be constraining height
            let parent = container.parentElement;
            let level = 0;
            while (parent && level < 3) {
              const parentRect = parent.getBoundingClientRect();
              console.info(`Parent level ${level}:`, {
                element: parent,
                className: parent.className,
                rect: parentRect,
                style: parent.style.cssText,
                computedHeight: window.getComputedStyle(parent).height
              });
              parent = parent.parentElement;
              level++;
            }
          }
        };

        console.log('Vega-Lite debugging available: window.debugVegaLite.inspect()');

        if (svgElement) {
          // Get the SVG viewBox dimensions (the actual content size)
          const viewBox = svgElement.getAttribute('viewBox');
          let svgWidth = 680;
          let svgHeight = 774;

          if (viewBox) {
            const [, , width, height] = viewBox.split(' ').map(Number);
            svgWidth = width;
            svgHeight = height;
          } else {
            // Try to get dimensions from the SVG attributes
            const width = svgElement.getAttribute('width');
            const height = svgElement.getAttribute('height');
            if (width && height) {
              svgWidth = parseFloat(width);
              svgHeight = parseFloat(height);
            }
          }

          console.log('SVG content dimensions:', { svgWidth, svgHeight, viewBox });

          // Only apply responsive sizing if chart doesn't have explicit dimensions

          // CRITICAL FIX: Signal completion one more time after all sizing is done
          const finalRenderCompleteEvent = new CustomEvent('vega-render-complete', {
            detail: { success: true, container: renderContainer, phase: 'sizing-complete' },
            bubbles: true
          });
          container.dispatchEvent(finalRenderCompleteEvent);

          // No explicit-pixel-width branch here: width is always 'container'
          // (a string, so the old "> 0" test was silently false) or a measured
          // container width. The branch it guarded is now unconditional.
          // Keeping the dead test would imply a fixed-width path still exists
          // — the exact ambiguity that made the small-centered-chart bug hard
          // to locate.
          const hasExplicitHeight = vegaSpec.height && vegaSpec.height > 0;

          svgElement.style.width = '100%';
          svgElement.style.maxWidth = '100%';

          if (!hasExplicitHeight) {
            svgElement.style.height = 'auto';
          }

          svgElement.style.overflow = 'visible';

          // Force the vega-embed container to accommodate the full SVG content
          if (vegaEmbedDiv) {
            // Only calculate responsive height if height isn't explicitly set
            if (!hasExplicitHeight) {
              const containerWidth = vegaEmbedDiv.getBoundingClientRect().width;
              const aspectRatio = svgHeight / svgWidth;
              const neededHeight = containerWidth * aspectRatio;

              vegaEmbedDiv.style.height = `${neededHeight}px`;
              vegaEmbedDiv.style.minHeight = `${neededHeight}px`;

              console.log('Container sizing:', { containerWidth, aspectRatio, neededHeight });
            }

            vegaEmbedDiv.style.display = 'block';
            vegaEmbedDiv.style.overflow = 'visible';
          }

          // forceContainerResize's 100ms/500ms timers removed — they were the
          // second and third writers of the same parent height/minHeight as
          // the ResizeObserver, and the source of the duplicated
          // "Force resized parent …" log lines. The observer covers this case
          // (it fires on the SVG's actual size change) and additionally covers
          // later resizes that fixed timers miss entirely, e.g. window resize.

          // Only adjust parent containers if height isn't explicitly set
          if (!hasExplicitHeight) {
            let parent = container.parentElement;
            while (parent) {
              if (parent.classList.contains('vega-lite-renderer-container')) {
                (parent as HTMLElement).style.height = 'auto';
                (parent as HTMLElement).style.minHeight = `${svgHeight}px`;
                (parent as HTMLElement).style.overflow = 'visible';
                console.log('Updated Vega-Lite parent container:', parent.className, 'to height: auto, minHeight:', svgHeight);
                break; // Only modify our own container
              }
              parent = parent.parentElement;
            }
          }

          // For complex layouts, ensure proper scaling
          if (vegaSpec.vconcat || vegaSpec.hconcat || vegaSpec.facet) {
            svgElement.setAttribute('preserveAspectRatio', 'xMidYMid meet');

            // Force a reflow to ensure proper sizing
            setTimeout(() => {
              container.style.display = 'none';
              void container.offsetHeight; // Trigger reflow
              container.style.display = '';
            }, 100);
          }

          console.log('Vega-Lite visualization rendered successfully');
        }
      }, 100);

    } // End of try block
    catch (error) {
      console.error('Vega-Lite rendering error:', error);

      // Log streaming state during error for debugging
      console.log('Vega-Lite error context:', {
        isStreaming: spec.isStreaming,
        isMarkdownBlockClosed: spec.isMarkdownBlockClosed,
        forceRender: spec.forceRender
      });

      const shouldSuppressError = shouldSuppressVegaLiteError(spec, error);

      if (shouldSuppressError) {
        console.debug('Suppressing Vega-Lite streaming error:', error instanceof Error ? error.message : String(error));
        // Show waiting message instead of error
        const suppressedErrorContainer = document.createElement('div');
        suppressedErrorContainer.style.cssText = `
      text-align: center; 
      padding: 20px; 
      background-color: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'}; 
      border: 1px dashed #ccc; 
      border-radius: 4px;
      position: relative;
    `;

        suppressedErrorContainer.innerHTML = `
      <p>Waiting for complete Vega-Lite specification...</p>
      <div style="margin-top: 15px;">
        <button class="vega-lite-force-retry-btn" style="
          background-color: #dc3545;
          color: white;
          border: none;
          border-radius: 4px;
          padding: 8px 16px;
          margin: 0 5px;
          cursor: pointer;
          font-size: 14px;
        ">🔄 Force Render Anyway</button>
        <button id="vega-lite-debug-source-${Date.now()}" style="
          background-color: #6c757d;
          color: white;
          border: none;
          border-radius: 4px;
          padding: 8px 16px;
          margin: 0 5px;
          cursor: pointer;
          font-size: 14px;
        ">🔍 Debug Source</button>
      </div>
      <div style="margin-top: 10px; font-size: 12px; color: ${isDarkMode ? '#8b949e' : '#656d76'};">
        Error: ${escapeHtml(error instanceof Error ? error.message : String(error))}
      </div>
    `;

        container.innerHTML = '';
        container.appendChild(suppressedErrorContainer);

        // Add event listeners
        const forceRetryId = suppressedErrorContainer.querySelector('[id^="vega-lite-force-retry-"]')?.id;
        const debugSourceId = suppressedErrorContainer.querySelector('[id^="vega-lite-debug-source-"]')?.id;

        if (forceRetryId) {
          const forceRetryButton = document.getElementById(forceRetryId);
          if (forceRetryButton) {
            forceRetryButton.onclick = () => {
              console.log('Force rendering Vega-Lite despite streaming error');
              const forceSpec = { ...spec, forceRender: true };
              vegaLitePlugin.render(container, d3, forceSpec, isDarkMode);
            };
          }
        }

        if (debugSourceId) {
          const debugSourceButton = document.getElementById(debugSourceId);
          if (debugSourceButton) {
            debugSourceButton.onclick = () => {
              showVegaLiteDebugView(container, spec, isDarkMode, error instanceof Error ? error : new Error(String(error)));
            };
          }
        }

        return;
      }

      // Special error handling for violin plots
      if (vegaSpec && vegaSpec.transform && vegaSpec.transform.some((t: any) => t.density || t.kde)) {
        console.error('Violin plot specific error details:', {
          hasData: !!vegaSpec.data,
          hasTransform: !!vegaSpec.transform,
          hasMark: !!vegaSpec.mark,
          transformTypes: vegaSpec.transform.map((t: any) => Object.keys(t))
        });
      }

      // Add more specific error information for debugging
      if (error instanceof Error) {
        console.error('Error details:', {
          message: error.message,
          stack: error.stack
        });
      }

      // Remove loading spinner if it exists
      try {
        const spinner = container.querySelector('.vega-lite-loading-spinner') as HTMLElement;
        if (spinner && spinner.parentNode) {
          container.removeChild(spinner);
        }
      } catch (e) {
        console.warn('Could not remove loading spinner during error handling:', e instanceof Error ? e.message : String(e));
      }

      // Create error container with proper sizing
      showVegaLiteErrorView(container, spec, isDarkMode, error instanceof Error ? error : new Error(String(error)));

      // Apply the same container sizing logic used for successful renders
      setTimeout(() => {
        const errorDiv = container.querySelector('.vega-lite-error, .vega-lite-debug') as HTMLElement;
        if (errorDiv) {
          const errorRect = errorDiv.getBoundingClientRect();
          console.log('Error container size:', errorRect);

          // Force parent containers to accommodate the error content
          let parent = container.parentElement;
          while (parent && (parent.classList.contains('d3-container') || parent.classList.contains('vega-lite-renderer-container'))) {
            const parentElement = parent as HTMLElement;

            // Only modify Vega-Lite containers, not all d3-containers
            if (parentElement.classList.contains('vega-lite-renderer-container')) {
              // Force auto height and visible overflow for error display
              parentElement.style.height = 'auto';
              parentElement.style.minHeight = `${errorRect.height + 40}px`;
              parentElement.style.overflow = 'visible';

              // Also ensure the container can grow
              if (parentElement.style.maxHeight) {
                parentElement.style.maxHeight = 'none';
              }
              console.log(`Updated parent ${parentElement.className} height to ${errorRect.height + 40}px for error display`);
            }
            parent = parent.parentElement;
          }
        }
      }, 100);
    };

    /**
     * Show enhanced error view with debugging options similar to Mermaid
     */
    function showVegaLiteErrorView(container: HTMLElement, spec: VegaLiteSpec, isDarkMode: boolean, error: Error): void {
      const sourceDefinition = spec.definition || JSON.stringify(spec, null, 2);
      const isCompleteVegaLiteObject = spec.$schema && hasVegaLiteDataAnywhere(spec) &&
        (spec.mark || spec.layer || spec.vconcat || spec.hconcat || spec.facet || spec.repeat);

      container.innerHTML = `
    <div class="vega-lite-error" style="
      padding: 16px;
      margin: 16px 0;
      border-radius: 6px;
      background-color: ${isDarkMode ? '#2a1f1f' : '#fff2f0'};
      border: 1px solid ${isDarkMode ? '#a61d24' : '#ffa39e'};
      color: ${isDarkMode ? '#ff7875' : '#cf1322'};
    ">
      <div style="margin-bottom: 15px;">
        <strong>Vega-Lite Rendering Error:</strong>
        <p>${escapeHtml(error.message || 'Unknown error')}</p>
      </div>
      
      <div style="margin-bottom: 15px;">
        <button class="vega-lite-retry-error-btn" style="
          background-color: #28a745;
          color: white;
          border: none;
          border-radius: 4px;
          padding: 8px 16px;
          margin: 0 5px;
          cursor: pointer;
          font-size: 14px;
        ">🔄 Retry Rendering</button>
        <button class="vega-lite-show-source-btn" style="
          background-color: #007bff;
          color: white;
          border: none;
          border-radius: 4px;
          padding: 8px 16px;
          margin: 0 5px;
          cursor: pointer;
          font-size: 14px;
        ">📝 Show Source</button>
        <button class="vega-lite-force-render-btn" style="
          background-color: #dc3545;
          color: white;
          border: none;
          border-radius: 4px;
          padding: 8px 16px;
          margin: 0 5px;
          cursor: pointer;
          font-size: 14px;
        ">⚡ Force Render</button>
      </div>
      
      <div style="font-size: 13px; color: ${isDarkMode ? '#8b949e' : '#656d76'};">
        <strong>Debug Info:</strong><br>
        • Streaming: ${spec.isStreaming ? 'Yes' : 'No'}<br>
        • Block Closed: ${spec.isMarkdownBlockClosed ? 'Yes' : 'No'}<br>
        • Definition Length: ${sourceDefinition.length} characters<br>
        • Complete Object: ${isCompleteVegaLiteObject ? 'Yes' : 'No'}<br>
        • Error Type: ${error.constructor.name}
      </div>
    </div>
  `;

      // Add event listeners
      const retryButton = container.querySelector('.vega-lite-retry-error-btn') as HTMLButtonElement;
      const sourceButton = container.querySelector('.vega-lite-show-source-btn') as HTMLButtonElement;
      const forceButton = container.querySelector('.vega-lite-force-render-btn') as HTMLButtonElement;

      if (retryButton) {
        retryButton.onclick = () => vegaLitePlugin.render(container, null, spec, isDarkMode);
      }

      if (sourceButton) {
        sourceButton.onclick = () => showVegaLiteDebugView(container, spec, isDarkMode, error);
      }

      if (forceButton) {
        forceButton.onclick = () => {
          const forceSpec = { ...spec, forceRender: true };
          vegaLitePlugin.render(container, null, forceSpec, isDarkMode);
        };
      }
    }

    /**
     * Show debug view with source code and detailed information
     */
    function showVegaLiteDebugView(container: HTMLElement, spec: VegaLiteSpec, isDarkMode: boolean, error?: Error): void {
      const sourceDefinition = spec.definition || JSON.stringify(spec, null, 2);
      const isCompleteVegaLiteObject = spec.$schema && hasVegaLiteDataAnywhere(spec) &&
        (spec.mark || spec.layer || spec.vconcat || spec.hconcat || spec.facet || spec.repeat);

      container.innerHTML = `
    <div class="vega-lite-debug" style="
      background-color: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'};
      border: 1px solid ${isDarkMode ? '#444' : '#e1e4e8'};
      border-radius: 6px;
      padding: 16px;
      margin: 10px 0;
    ">
      <div style="margin-bottom: 15px; display: flex; justify-content: space-between; align-items: center;">
        <strong style="color: ${isDarkMode ? '#f8f9fa' : '#24292e'};">Vega-Lite Debug View</strong>
        <div>
          <button class="vega-lite-debug-retry-btn" style="
            background-color: #28a745;
            color: white;
            border: none;
            border-radius: 4px;
            padding: 6px 12px;
            margin-right: 8px;
            cursor: pointer;
            font-size: 13px;
          ">🔄 Retry</button>
          <button id="vega-lite-debug-force-${Date.now()}" style="
            background-color: #dc3545;
            color: white;
            border: none;
            border-radius: 4px;
            padding: 6px 12px;
            cursor: pointer;
            font-size: 13px;
          ">⚡ Force Render</button>
        </div>
      </div>
      
      ${error ? `
        <div style="
          background-color: ${isDarkMode ? '#2d1b1b' : '#ffeaea'};
          border: 1px solid ${isDarkMode ? '#a61d24' : '#ffa39e'};
          border-radius: 4px;
          padding: 12px;
          margin-bottom: 15px;
        ">
          <strong style="color: ${isDarkMode ? '#ff7875' : '#cf1322'};">Error Details:</strong><br>
          <code style="color: ${isDarkMode ? '#ffa7cc' : '#d1242f'};">${escapeHtml(error.message)}</code>
        </div>
      ` : ''}
      
      <div style="margin-bottom: 15px;">
        <strong style="color: ${isDarkMode ? '#f8f9fa' : '#24292e'};">Debug Information:</strong><br>
        <div style="font-size: 13px; color: ${isDarkMode ? '#8b949e' : '#656d76'}; margin-top: 8px;">
          • Streaming State: ${spec.isStreaming ? 'Active' : 'Inactive'}<br>
          • Markdown Block: ${spec.isMarkdownBlockClosed ? 'Closed' : 'Open'}<br>
          • Force Render: ${spec.forceRender ? 'Yes' : 'No'}<br>
          • Definition Length: ${sourceDefinition.length} characters<br>
          • Complete Object: ${isCompleteVegaLiteObject ? 'Yes' : 'No'}<br>
          • Has Schema: ${spec.$schema ? 'Yes' : 'No'}<br>
          • Has Data: ${spec.data || spec.datasets ? 'Yes' : 'No'}<br>
          • Has Mark/Layer: ${spec.mark || spec.layer ? 'Yes' : 'No'}
        </div>
      </div>
      
      <details open>
        <summary style="cursor: pointer; margin-bottom: 10px; color: ${isDarkMode ? '#f8f9fa' : '#24292e'};">
          <strong>Source Specification</strong>
        </summary>
        <pre style="
          background-color: ${isDarkMode ? '#0d1117' : '#f6f8fa'};
          padding: 12px;
          border-radius: 4px;
          overflow: auto;
          max-height: 400px;
          margin: 0;
          border: 1px solid ${isDarkMode ? '#30363d' : '#e1e4e8'};
          font-family: 'SFMono-Regular', 'Monaco', 'Inconsolata', 'Liberation Mono', 'Courier New', monospace;
          font-size: 13px;
          line-height: 1.45;
          color: ${isDarkMode ? '#e6edf3' : '#24292f'};
        "><code>${escapeHtml(sourceDefinition)}</code></pre>
      </details>
    </div>
  `;

      // Add event listeners for debug view buttons using querySelector scoped to the container
      const retryButton = container.querySelector('.vega-lite-debug-retry-btn') as HTMLButtonElement;
      const forceButton = container.querySelector('.vega-lite-debug-force-btn') as HTMLButtonElement;

      if (retryButton) {
        retryButton.onclick = () => vegaLitePlugin.render(container, null, spec, isDarkMode);
      }

      if (forceButton) {
        forceButton.onclick = () => {
          const forceSpec = { ...spec, forceRender: true };
          vegaLitePlugin.render(container, null, forceSpec, isDarkMode);
        };
      }

      // Force parent containers to accommodate the debug content
      setTimeout(() => {
        const debugDiv = container.querySelector('.vega-lite-debug') as HTMLElement;
        if (debugDiv) {
          const debugRect = debugDiv.getBoundingClientRect();
          console.log('Debug container size:', debugRect);

          // Force parent containers to accommodate the debug content
          let parent = container.parentElement;
          while (parent && (parent.classList.contains('d3-container') || parent.classList.contains('vega-lite-renderer-container'))) {
            const parentElement = parent as HTMLElement;

            // Force auto height and visible overflow for debug display
            parentElement.style.height = 'auto';
            parentElement.style.minHeight = `${Math.max(debugRect.height + 40, 400)}px`;
            parentElement.style.overflow = 'visible';

            // Also ensure the container can grow
            if (parentElement.style.maxHeight) {
              parentElement.style.maxHeight = 'none';
            }
            console.log(`Updated parent ${parentElement.className} height to ${debugRect.height + 40}px for debug display`);
            parent = parent.parentElement;
          }
        }
      }, 100);
    }
  }

  // Close showVegaLiteDebugView function
};
