/**
 * Which inline rows a spec's own filters keep, for the log-scale pass
 * (fixLogScales in vegaLitePlugin).
 *
 * That pass converts `log` to `symlog` when a value on the scale is <= 0,
 * and it reads the inline rows.  A row the spec's filter removes never
 * reaches the scale: `filter: "datum.loss_bp > 0"` with `scale.type: "log"`
 * is an author guarding a log scale, and the guarded zeros must not turn it
 * into symlog.  Observed 2026-12-06: a filtered hourly loss chart titled
 * "log scale" drew a symlog axis from 0 with its lower half empty.
 *
 * Only what is certain is honoured: a lower bound that excludes zero
 * (`> b` with b >= 0, `>= b` with b > 0), on a bare `datum.<field>` the
 * inline rows carry, required of every row (a conjunct, never under `||`,
 * `?:` or a negation), in a filter on the path from the data to the mark.
 * A field written by another transform, a row set replaced by an aggregate
 * or fold, or a predicate this file does not recognise leaves the decision
 * as it was: the row counts.
 */

/** A filter conjunct `datum.<field> > bound` (strict) or `>= bound`. */
export interface LogScaleGuard {
  field: string;
  strict: boolean;
  bound: number;
}

/**
 * What the transforms between the data and a view do to the rows: the lower
 * bounds its filters impose, the fields its other transforms write (a bound
 * on a written field says nothing about the inline value), and whether one
 * of them replaces the rows altogether.
 */
export interface LogScaleFilters {
  guards: LogScaleGuard[];
  produced: string[];
  opaque: boolean;
}

export const NO_LOG_SCALE_FILTERS: LogScaleFilters = { guards: [], produced: [], opaque: false };

// Transforms whose output rows are not the input rows.
const RESHAPING = ['aggregate', 'density', 'regression', 'loess', 'quantile', 'pivot', 'fold', 'flatten', 'impute'];

const NUMBER_SRC = /(\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|\.\d+)/.source;
const FIELD_SRC = /datum\s*(?:\.\s*([A-Za-z_$][\w$]*)|\[\s*(?:'([^']*)'|"([^"]*)")\s*\])/.source;
const FIELD_FIRST_RE = new RegExp(`^${FIELD_SRC}\\s*(>=|>)\\s*${NUMBER_SRC}$`);
const NUMBER_FIRST_RE = new RegExp(`^${NUMBER_SRC}\\s*(<=|<)\\s*${FIELD_SRC}$`);

/** True when the "(" that opens `text` is closed by its last character. */
function parenthesizedWhole(text: string): boolean {
  if (!text.startsWith('(') || !text.endsWith(')')) return false;
  let depth = 0;
  let quote: string | null = null;
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quote) {
      if (c === '\\') i++;
      else if (c === quote) quote = null;
      continue;
    }
    if (c === '"' || c === "'") quote = c;
    else if (c === '(') depth++;
    else if (c === ')' && --depth === 0) return i === text.length - 1;
  }
  return false;
}

/**
 * The terms an expression requires all of: split on top-level `&&`, looking
 * through enclosing parentheses.  An expression with a top-level `||` or
 * `?:` requires none of its terms, and yields none.
 */
export function requiredTerms(expr: string): string[] {
  const src = expr.trim();
  const parts: string[] = [];
  let depth = 0;
  let quote: string | null = null;
  let start = 0;
  for (let i = 0; i < src.length; i++) {
    const c = src[i];
    if (quote) {
      if (c === '\\') i++;
      else if (c === quote) quote = null;
      continue;
    }
    if (c === '"' || c === "'") quote = c;
    else if (c === '(' || c === '[') depth++;
    else if (c === ')' || c === ']') depth--;
    else if (depth === 0) {
      if (c === '?' || (c === '|' && src[i + 1] === '|')) return [];
      if (c === '&' && src[i + 1] === '&') {
        parts.push(src.slice(start, i));
        start = i + 2;
        i++;
      }
    }
  }
  parts.push(src.slice(start));
  const terms: string[] = [];
  for (const part of parts) {
    const term = part.trim();
    if (parenthesizedWhole(term)) terms.push(...requiredTerms(term.slice(1, -1)));
    else terms.push(term);
  }
  return terms;
}

/** Collect the lower bounds a filter predicate imposes that exclude zero. */
function collectGuards(predicate: any, out: LogScaleGuard[]): void {
  const add = (field: string, strict: boolean, bound: number) => {
    if (Number.isFinite(bound) && (strict ? bound >= 0 : bound > 0)) out.push({ field, strict, bound });
  };
  if (typeof predicate === 'string') {
    for (const term of requiredTerms(predicate)) {
      const fieldFirst = FIELD_FIRST_RE.exec(term);
      if (fieldFirst) {
        add(fieldFirst[1] ?? fieldFirst[2] ?? fieldFirst[3], fieldFirst[4] === '>', Number(fieldFirst[5]));
        continue;
      }
      const numberFirst = NUMBER_FIRST_RE.exec(term);
      if (numberFirst) {
        add(numberFirst[3] ?? numberFirst[4] ?? numberFirst[5], numberFirst[2] === '<', Number(numberFirst[1]));
      }
    }
    return;
  }
  if (!predicate || typeof predicate !== 'object') return;
  if (Array.isArray(predicate.and)) {
    predicate.and.forEach((p: any) => collectGuards(p, out));
    return;
  }
  if (typeof predicate.field !== 'string' || predicate.timeUnit !== undefined) return;
  if (typeof predicate.gt === 'number') add(predicate.field, true, predicate.gt);
  if (typeof predicate.gte === 'number') add(predicate.field, false, predicate.gte);
  if (Array.isArray(predicate.range) && typeof predicate.range[0] === 'number') {
    add(predicate.field, false, predicate.range[0]);
  }
}

/**
 * The filters in force for a view: its own transforms after those it
 * inherits.  A view with its own data does not run its parent's transforms.
 */
export function logScaleFiltersAt(node: any, inherited: LogScaleFilters): LogScaleFilters {
  const base = node?.data && typeof node.data === 'object' ? NO_LOG_SCALE_FILTERS : inherited;
  if (!Array.isArray(node?.transform)) return base;
  const guards = [...base.guards];
  const produced = [...base.produced];
  let opaque = base.opaque;
  const note = (name: any) => {
    if (typeof name === 'string') produced.push(name);
    else if (Array.isArray(name)) name.forEach(note);
  };
  for (const t of node.transform) {
    if (!t || typeof t !== 'object') continue;
    if ('filter' in t) {
      collectGuards(t.filter, guards);
      continue;
    }
    if (RESHAPING.some(key => key in t)) opaque = true;
    note(t.as);
    // joinaggregate and window list their outputs one level down.
    for (const value of Object.values(t)) {
      if (Array.isArray(value)) value.forEach((entry: any) => note(entry?.as));
    }
  }
  return { guards, produced, opaque };
}

/**
 * Whether a row survives the filters, as far as the inline row can say.  The
 * comparison is the one the compiled filter makes (Vega expressions are
 * JavaScript).  A field the row does not carry is one a transform supplies
 * (a lookup, a default output name), so its bound is not applied.
 */
export function logScaleRowKept(row: any, filters: LogScaleFilters): boolean {
  if (filters.opaque) return true;
  for (const g of filters.guards) {
    if (filters.produced.includes(g.field)) continue;
    const v = row?.[g.field];
    if (v === undefined) continue;
    if (!(g.strict ? v > g.bound : v >= g.bound)) return false;
  }
  return true;
}
