/**
 * SortableTable — a rendered markdown table whose columns can be sorted
 * (click a header: descending, ascending, unsorted) and moved (drag a
 * header sideways) or resized (drag a column's right edge; double-click it
 * to restore the natural width).  A press in the body still drags the whole
 * table out (DraggableTable).
 *
 * The view is a permutation over the table's original row and column
 * indices; cells are keyed by those indices, so sorting or moving reorders
 * DOM nodes without re-rendering their contents.
 */
import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { DraggableTable } from './DraggableTable';
import { useMessageId } from '../context/MessageIdContext';
import {
    defaultView, dropSlot, hintPlacement, identityOrder, isDefaultView, loadTableView,
    moveColumn, nextSort, normalizeView, plainCellText, saveTableView, setColumnWidth,
    sortedRowOrder, tableViewKey, viewToMarkdown,
    type CellAlign, type HintSide, type TableView,
} from '../utils/tableView';
import '../styles/sortableTable.css';

export interface SortableTableProps {
    /** Markdown source of the table as the model wrote it. */
    markdown?: string;
    isDarkMode: boolean;
    /** Markdown text of each header cell, for labels and export. */
    headerText: string[];
    /** Markdown text of each body cell, for sort keys and export. */
    rowText: string[][];
    align: CellAlign[];
    renderHeader: (col: number) => React.ReactNode;
    renderCell: (row: number, col: number) => React.ReactNode;
    /** Stable id of this table within its message; with the message id it
     *  keys the view kept for the session. */
    viewId?: string;
}

/** Pointer travel before a header press becomes a column move. */
export const COLUMN_DRAG_THRESHOLD_PX = 5;
/** Free width a header needs before its hint is drawn (glyph plus gap). */
export const HINT_NEED_PX = 18;

const INTERACTIVE = 'a[href], button, input, textarea, select';

interface DragState { from: number; slot: number }

export const SortableTable: React.FC<SortableTableProps> = ({
    markdown, isDarkMode, headerText, rowText, align, renderHeader, renderCell, viewId,
}) => {
    const colCount = headerText.length;
    const storeKey = tableViewKey(useMessageId(), viewId);
    const [rawView, setRawView] = useState<TableView>(() => loadTableView(storeKey) ?? defaultView(colCount));
    const view = normalizeView(rawView, colCount);
    const viewRef = useRef(view);
    viewRef.current = view;

    const [drag, setDrag] = useState<DragState | null>(null);
    const dragRef = useRef<DragState | null>(null);
    const [resizing, setResizing] = useState(false);
    const [hints, setHints] = useState<Array<HintSide | null>>([]);
    const headRowRef = useRef<HTMLTableRowElement>(null);
    const tableRef = useRef<HTMLTableElement>(null);
    const detachRef = useRef<(() => void) | null>(null);

    const update = useCallback((fn: (v: TableView) => TableView) => {
        const next = fn(viewRef.current);
        viewRef.current = next;
        setRawView(next);
        saveTableView(storeKey, next);
    }, [storeKey]);

    const toggleSort = (col: number) => update(v => ({ ...v, sort: nextSort(v.sort, col) }));
    const move = (from: number, slot: number) =>
        update(v => ({ ...v, colOrder: moveColumn(v.colOrder, from, slot) }));

    useEffect(() => () => { detachRef.current?.(); }, []);

    // Where each header has room for its hint.  Measured after layout and on
    // resize, never on hover, so the hint cannot flicker under the pointer.
    const measure = useCallback(() => {
        const row = headRowRef.current;
        if (!row) return;
        const next: Array<HintSide | null> = new Array(colCount).fill(null);
        Array.from(row.children).forEach((th) => {
            const el = th as HTMLElement;
            const col = Number(el.dataset.col);
            const label = el.querySelector('.ztbl-label');
            if (!label || !(col >= 0)) return;
            const cs = window.getComputedStyle(el);
            const inner = el.clientWidth - (parseFloat(cs.paddingLeft) || 0) - (parseFloat(cs.paddingRight) || 0);
            next[col] = hintPlacement(align[col], inner, label.getBoundingClientRect().width, HINT_NEED_PX);
        });
        setHints(prev => (prev.length === next.length && prev.every((p, i) => p === next[i]) ? prev : next));
    }, [colCount, align]);
    // No dependency list: a streaming table changes width between renders.
    useLayoutEffect(() => { measure(); });
    useEffect(() => {
        const table = tableRef.current;
        if (!table || typeof ResizeObserver === 'undefined') return;
        const ro = new ResizeObserver(() => measure());
        ro.observe(table);
        return () => ro.disconnect();
    }, [measure]);

    const onHeaderMouseDown = (e: React.MouseEvent<HTMLTableCellElement>, pos: number, col: number) => {
        if (e.button !== 0 || (e.target as Element).closest(INTERACTIVE)) return;
        // No text selection and no native drag from a header press.
        e.preventDefault();
        detachRef.current?.();
        const startX = e.clientX;
        let moved = false;
        const onMove = (ev: MouseEvent) => {
            if (!moved && Math.abs(ev.clientX - startX) < COLUMN_DRAG_THRESHOLD_PX) return;
            moved = true;
            const row = headRowRef.current;
            if (!row) return;
            const rects = Array.from(row.children).map(th => th.getBoundingClientRect());
            const next = { from: pos, slot: dropSlot(rects, ev.clientX) };
            dragRef.current = next;
            setDrag(next);
        };
        const detach = () => {
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
            detachRef.current = null;
        };
        const onUp = () => {
            detach();
            const d = dragRef.current;
            dragRef.current = null;
            setDrag(null);
            if (!moved) toggleSort(col);
            else if (d) move(d.from, d.slot);
        };
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
        detachRef.current = detach;
    };

    // A press on a column's right edge, in the header or any row, resizes it.
    const onResizeMouseDown = (e: React.MouseEvent<HTMLElement>, col: number) => {
        if (e.button !== 0) return;
        // Neither a sort, a column move, a text selection nor a table drag.
        e.preventDefault();
        e.stopPropagation();
        detachRef.current?.();
        const th = headRowRef.current?.querySelector(`th[data-col="${col}"]`);
        if (!th) return;
        const startX = e.clientX;
        const startWidth = th.getBoundingClientRect().width;
        const onMove = (ev: MouseEvent) => {
            const dx = ev.clientX - startX;
            // A press that does not travel must not pin the column.
            if (dx === 0 && viewRef.current.widths?.[col] === undefined) return;
            setResizing(true);
            update(v => setColumnWidth(v, col, startWidth + dx));
        };
        const detach = () => {
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
            detachRef.current = null;
        };
        const onUp = () => { detach(); setResizing(false); };
        document.addEventListener('mousemove', onMove);
        document.addEventListener('mouseup', onUp);
        detachRef.current = detach;
    };
    const resizeHandle = (col: number) => (
        <span
            className="ztbl-resize"
            data-table-col-handle=""
            data-table-export-skip=""
            aria-hidden="true"
            title="Drag to resize, double-click to restore"
            onMouseDown={e => onResizeMouseDown(e, col)}
            onDoubleClick={e => { e.stopPropagation(); update(v => setColumnWidth(v, col, null)); }}
        />
    );

    const onHeaderKeyDown = (e: React.KeyboardEvent<HTMLTableCellElement>, pos: number, col: number) => {
        if (e.target !== e.currentTarget) return;
        if (e.key === 'Enter' || e.key === ' ') {
            e.preventDefault();
            toggleSort(col);
        } else if (e.altKey && e.key === 'ArrowLeft' && pos > 0) {
            e.preventDefault();
            move(pos, pos - 1);
        } else if (e.altKey && e.key === 'ArrowRight' && pos < colCount - 1) {
            e.preventDefault();
            move(pos, pos + 2);
        }
    };

    const { colOrder, sort, widths } = view;
    const rowOrder = sort
        ? sortedRowOrder(rowText.map(r => r?.[sort.col]), sort.dir)
        : identityOrder(rowText.length);
    const changed = !isDefaultView(view);
    const moved = colOrder.some((c, i) => c !== i);
    const resized = Object.keys(widths ?? {}).length > 0;
    // Widths are not part of the markdown: a table that was only resized
    // still carries what the model wrote.
    const exported = sort || moved ? viewToMarkdown(headerText, rowText, align, colOrder, rowOrder) : markdown;

    // The gap a drop would land in; none when the column would not move.
    const marker = drag && drag.slot !== drag.from && drag.slot !== drag.from + 1 ? drag.slot : null;
    const cellStyle = (pos: number, col: number): React.CSSProperties => {
        const shadows: string[] = [];
        if (marker !== null) {
            if (marker === pos) shadows.push('inset 2px 0 0 currentColor');
            else if (marker === colCount && pos === colCount - 1) shadows.push('inset -2px 0 0 currentColor');
        }
        const width = widths?.[col];
        return {
            textAlign: align[col] || 'left',
            // All three: `width` alone is only a preference to the table's
            // auto layout.  Long words break so a column can go narrower
            // than its longest one.
            ...(width !== undefined
                ? { width, minWidth: width, maxWidth: width, boxSizing: 'border-box' as const, overflowWrap: 'anywhere' as const }
                : null),
            ...(drag && drag.from === pos ? { opacity: 0.35 } : null),
            ...(shadows.length ? { boxShadow: shadows.join(', ') } : null),
        };
    };

    const sortedLabel = sort ? plainCellText(headerText[sort.col]) || `column ${sort.col + 1}` : '';

    return (
        <DraggableTable markdown={exported} isDarkMode={isDarkMode}>
            <table
                ref={tableRef}
                className={`ztbl${drag ? ' ztbl--dragging' : ''}${resizing ? ' ztbl--resizing' : ''}`}
                style={{ width: '100%', marginBottom: 0 }}
            >
                <thead>
                    <tr ref={headRowRef}>
                        {colOrder.map((col, pos) => {
                            const dir = sort && sort.col === col ? sort.dir : null;
                            const side = hints[col] ?? null;
                            return (
                                <th
                                    key={col}
                                    className={`ztbl-th${dir ? ' ztbl-th--sorted' : ''}`}
                                    data-table-col-handle=""
                                    data-col={col}
                                    tabIndex={0}
                                    aria-sort={dir === 'desc' ? 'descending' : dir === 'asc' ? 'ascending' : 'none'}
                                    title={
                                        (dir ? `Sorted ${dir === 'desc' ? 'descending' : 'ascending'}. ` : '')
                                        + 'Click to sort, drag to move, drag the right edge to resize'
                                    }
                                    onMouseDown={e => onHeaderMouseDown(e, pos, col)}
                                    onKeyDown={e => onHeaderKeyDown(e, pos, col)}
                                    style={cellStyle(pos, col)}
                                >
                                    <span className="ztbl-label">{renderHeader(col)}</span>
                                    {side && (
                                        <span
                                            className={`ztbl-hint ztbl-hint--${side}${dir ? ' ztbl-hint--on' : ''}`}
                                            aria-hidden="true"
                                            {...(dir ? {} : { 'data-table-export-skip': '' })}
                                        >
                                            {dir === 'desc' ? '↓' : dir === 'asc' ? '↑' : '⇅'}
                                        </span>
                                    )}
                                    {resizeHandle(col)}
                                </th>
                            );
                        })}
                    </tr>
                </thead>
                <tbody>
                    {rowOrder.map(row => (
                        <tr key={row}>
                            {colOrder.map((col, pos) => (
                                <td
                                    key={col}
                                    style={cellStyle(pos, col)}
                                >
                                    {renderCell(row, col)}
                                    {resizeHandle(col)}
                                </td>
                            ))}
                        </tr>
                    ))}
                </tbody>
            </table>
            {changed && (
                <div className="ztbl-reset" data-testid="table-view-reset">
                    {[sort ? `sorted by ${sortedLabel}` : null, moved ? 'columns moved' : null,
                        resized ? 'columns resized' : null]
                        .filter(Boolean).join(' · ')}
                    {' · '}
                    <button type="button" onClick={() => update(() => defaultView(colCount))}>reset</button>
                </div>
            )}
        </DraggableTable>
    );
};

export default SortableTable;
