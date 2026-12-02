/**
 * View state for a rendered markdown table: column order and one sort.
 *
 * The table the model wrote is never changed.  A view is a permutation of
 * ORIGINAL column indices plus an optional sort on one original column;
 * rows are ordered at render time, so a table that is still streaming keeps
 * its view as rows arrive.
 *
 * Pure: no DOM, no React.
 */

export type SortDir = 'desc' | 'asc';
export type CellAlign = 'left' | 'right' | 'center' | null | undefined;

export interface TableSort {
    /** ORIGINAL column index. */
    col: number;
    dir: SortDir;
}

export interface TableView {
    /** Display order, as original column indices. */
    colOrder: number[];
    sort: TableSort | null;
    /** Widths the user dragged, in px, by ORIGINAL column index.  A column
     *  without an entry keeps its natural width. */
    widths?: Record<number, number>;
}

/** Narrowest a column can be dragged. */
export const MIN_COLUMN_WIDTH_PX = 40;

export function identityOrder(n: number): number[] {
    return Array.from({ length: Math.max(0, n) }, (_, i) => i);
}

export function defaultView(colCount: number): TableView {
    return { colOrder: identityOrder(colCount), sort: null };
}

/** A view valid for `colCount` columns: a stale order (the table gained or
 *  lost a column while streaming) falls back to the original. */
export function normalizeView(view: TableView | null | undefined, colCount: number): TableView {
    const order = view?.colOrder;
    const ok = Array.isArray(order) && order.length === colCount
        && new Set(order).size === colCount
        && order.every(i => Number.isInteger(i) && i >= 0 && i < colCount);
    const sort = view?.sort && view.sort.col >= 0 && view.sort.col < colCount
        && (view.sort.dir === 'asc' || view.sort.dir === 'desc') ? view.sort : null;
    const widths: Record<number, number> = {};
    for (const [k, w] of Object.entries(view?.widths ?? {})) {
        const col = Number(k);
        if (Number.isInteger(col) && col >= 0 && col < colCount && Number.isFinite(w) && w > 0) widths[col] = w;
    }
    return {
        colOrder: ok ? (order as number[]) : identityOrder(colCount),
        sort,
        ...(Object.keys(widths).length ? { widths } : null),
    };
}

/** The view with `col` set to `px` wide (clamped), or back to its natural
 *  width when `px` is null. */
export function setColumnWidth(view: TableView, col: number, px: number | null): TableView {
    const widths = { ...(view.widths ?? {}) };
    if (px === null) delete widths[col];
    else widths[col] = Math.max(MIN_COLUMN_WIDTH_PX, Math.round(px));
    const { widths: _dropped, ...rest } = view;
    return Object.keys(widths).length ? { ...rest, widths } : rest;
}

export function isDefaultView(view: TableView): boolean {
    return view.sort === null && view.colOrder.every((c, i) => c === i)
        && Object.keys(view.widths ?? {}).length === 0;
}

/** Click cycle on one header: descending, ascending, then unsorted. */
export function nextSort(sort: TableSort | null, col: number): TableSort | null {
    if (!sort || sort.col !== col) return { col, dir: 'desc' };
    return sort.dir === 'desc' ? { col, dir: 'asc' } : null;
}

/**
 * Move the column at display position `from` to the gap `slot` (0 = before
 * the first column, n = after the last).  Returns the same array when the
 * column would not move.
 */
export function moveColumn(order: number[], from: number, slot: number): number[] {
    const n = order.length;
    if (from < 0 || from >= n) return order;
    const s = Math.max(0, Math.min(n, slot));
    if (s === from || s === from + 1) return order;
    const next = order.slice();
    const [col] = next.splice(from, 1);
    next.splice(s > from ? s - 1 : s, 0, col);
    return next;
}

/** The gap a pointer at `x` is nearest to: the number of columns whose
 *  midpoint lies left of it. */
export function dropSlot(rects: ReadonlyArray<{ left: number; right: number }>, x: number): number {
    let slot = 0;
    for (const r of rects) {
        if (x > (r.left + r.right) / 2) slot++;
    }
    return slot;
}

// ── sort keys ─────────────────────────────────────────────────────────────

export type SortValue =
    | { kind: 'empty' }
    | { kind: 'num'; n: number }
    | { kind: 'text'; s: string };

/** A cell's markdown source reduced to the text a reader sees. */
export function plainCellText(md: string | null | undefined): string {
    return String(md ?? '')
        .replace(/<br\s*\/?>/gi, ' ')
        .replace(/<[^>]+>/g, '')
        .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
        .replace(/\*\*|__|~~|`/g, '')
        .replace(/^[*_\s]+|[*_\s]+$/g, '')
        .replace(/\s+/g, ' ');
}

// Checked with the unit's own case first: "M" is a million, "m" is minutes.
const EXACT_UNITS: Record<string, number> = { K: 1e3, M: 1e6, G: 1e9, T: 1e12 };
const DURATION_UNITS: Record<string, number> = {
    ns: 1e-9, us: 1e-6, 'µs': 1e-6, 'μs': 1e-6, ms: 1e-3,
    s: 1, sec: 1, secs: 1, m: 60, min: 60, mins: 60,
    h: 3600, hr: 3600, hrs: 3600, d: 86400, day: 86400, days: 86400,
};
const UNITS: Record<string, number> = {
    ...DURATION_UNITS,
    b: 1, kb: 1e3, mb: 1e6, gb: 1e9, tb: 1e12, pb: 1e15,
    kib: 1024, mib: 1024 ** 2, gib: 1024 ** 3, tib: 1024 ** 4,
    k: 1e3, bn: 1e9, '%': 1,
};

const EMPTY_RE = /^(?:|[-–—]+|n\/a)$/i;
const NUMBER_RE = /^([+\-−–]?)\s*[$€£¥]?\s*(\d{1,3}(?:,\d{3})+|\d+)?(\.\d+)?\s*([a-zA-Zµμ%°/]+)?$/;
const DURATION_PART = '\\d+(?:\\.\\d+)?\\s*(?:days|day|d|hrs|hr|h|mins|min|ms|m|secs|sec|s)';
const COMPOUND_DURATION_RE = new RegExp(`^(?:${DURATION_PART}\\s*){2,}$`, 'i');
const DURATION_PART_RE = /(\d+(?:\.\d+)?)\s*(days|day|d|hrs|hr|h|mins|min|ms|m|secs|sec|s)/gi;
const CLOCK_RE = /^(\d+):(\d{2})(?::(\d{2}(?:\.\d+)?))?$/;
const ISO_DATE_RE = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/;

/**
 * The value a cell sorts by.  Numbers with thousands separators, currency
 * signs, percentages and units are compared as numbers; durations and byte
 * sizes are scaled to one unit so "48 s" sorts below "14 m".  ISO dates
 * sort by time.  Anything else sorts as text.
 */
export function parseSortValue(md: string | null | undefined): SortValue {
    const text = plainCellText(md).trim();
    if (EMPTY_RE.test(text)) return { kind: 'empty' };
    const body = text.replace(/^[~≈<>≤≥]\s*/, '');

    if (ISO_DATE_RE.test(body)) {
        const t = Date.parse(body.replace(' ', 'T'));
        if (!Number.isNaN(t)) return { kind: 'num', n: t };
    }
    const clock = CLOCK_RE.exec(body);
    if (clock) {
        const [a, b, c] = [Number(clock[1]), Number(clock[2]), clock[3] != null ? Number(clock[3]) : null];
        return { kind: 'num', n: c == null ? a * 60 + b : a * 3600 + b * 60 + c };
    }
    if (COMPOUND_DURATION_RE.test(body)) {
        let total = 0;
        for (const m of body.matchAll(DURATION_PART_RE)) {
            total += Number(m[1]) * (DURATION_UNITS[m[2].toLowerCase()] ?? 1);
        }
        return { kind: 'num', n: total };
    }
    const m = NUMBER_RE.exec(body);
    if (m && (m[2] != null || m[3] != null)) {
        const magnitude = Number(`${(m[2] ?? '0').replace(/,/g, '')}${m[3] ?? ''}`);
        const unit = m[4] ?? '';
        const scale = EXACT_UNITS[unit] ?? UNITS[unit.toLowerCase()] ?? 1;
        const sign = m[1] && m[1] !== '+' ? -1 : 1;
        return { kind: 'num', n: sign * magnitude * scale };
    }
    return { kind: 'text', s: text };
}

/** Ascending order of two non-empty values: numbers before text. */
export function compareSortValues(a: SortValue, b: SortValue): number {
    if (a.kind === 'num' && b.kind === 'num') return a.n - b.n;
    if (a.kind === 'num') return -1;
    if (b.kind === 'num') return 1;
    if (a.kind === 'text' && b.kind === 'text') {
        return a.s.localeCompare(b.s, undefined, { numeric: true, sensitivity: 'base' });
    }
    return 0;
}

/**
 * Row indices in display order for one column's cells.  Stable; empty cells
 * go last in both directions.
 */
export function sortedRowOrder(columnCells: ReadonlyArray<string | null | undefined>, dir: SortDir): number[] {
    const values = columnCells.map(parseSortValue);
    const sign = dir === 'asc' ? 1 : -1;
    return identityOrder(values.length).sort((i, j) => {
        const a = values[i], b = values[j];
        const ae = a.kind === 'empty', be = b.kind === 'empty';
        if (ae || be) return ae && be ? i - j : (ae ? 1 : -1);
        return sign * compareSortValues(a, b) || i - j;
    });
}

// ── markdown of the view ──────────────────────────────────────────────────

const mdCell = (s: string | null | undefined): string =>
    String(s ?? '').replace(/\r?\n/g, ' ').replace(/\|/g, '\\|').trim();

/** The table as markdown in the order the view shows it. */
export function viewToMarkdown(
    header: ReadonlyArray<string>,
    rows: ReadonlyArray<ReadonlyArray<string>>,
    align: ReadonlyArray<CellAlign>,
    colOrder: ReadonlyArray<number>,
    rowOrder: ReadonlyArray<number>,
): string {
    const line = (cells: string[]) => `| ${cells.join(' | ')} |`;
    const rule = (a: CellAlign) => (a === 'right' ? '---:' : a === 'center' ? ':---:' : a === 'left' ? ':---' : '---');
    return [
        line(colOrder.map(c => mdCell(header[c]))),
        line(colOrder.map(c => rule(align[c]))),
        ...rowOrder.map(r => line(colOrder.map(c => mdCell(rows[r]?.[c])))),
    ].join('\n');
}

// ── hint placement ────────────────────────────────────────────────────────

export type HintSide = 'left' | 'right';

/**
 * Where a header's sort hint goes, or null when the column has no room.
 * The hint sits in the space the alignment already leaves free: right of a
 * left-aligned header, left of a right-aligned one.  It never takes space of
 * its own, so a header exactly as wide as its column gets none.
 */
export function hintPlacement(align: CellAlign, innerWidth: number, textWidth: number, need: number): HintSide | null {
    const slack = innerWidth - textWidth;
    if (!(slack > 0) || !(need > 0)) return null;
    if (align === 'right') return slack >= need ? 'left' : null;
    if (align === 'center') return slack / 2 >= need ? 'right' : null;
    return slack >= need ? 'right' : null;
}

// ── session store ─────────────────────────────────────────────────────────
// In memory only: a view survives the table being unmounted (conversation
// switch, stream end) but not a page reload.

const STORE_MAX = 500;
const store = new Map<string, TableView>();

export function tableViewKey(messageId: string | null | undefined, tableId: string | null | undefined): string | null {
    return messageId && tableId ? `${messageId}|${tableId}` : null;
}

export function loadTableView(key: string | null): TableView | null {
    return key ? store.get(key) ?? null : null;
}

export function saveTableView(key: string | null, view: TableView): void {
    if (!key) return;
    store.delete(key);
    if (isDefaultView(view)) return;
    store.set(key, view);
    while (store.size > STORE_MAX) {
        const oldest = store.keys().next().value;
        if (oldest === undefined) break;
        store.delete(oldest);
    }
}

export function _resetTableViewStoreForTests(): void {
    store.clear();
}
