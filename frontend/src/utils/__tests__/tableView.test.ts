/**
 * Pure view logic behind sortable, movable markdown table columns
 * (utils/tableView.ts): the sort cycle, column moves, sort keys, the
 * markdown of a view, and where a header's hint may be drawn.
 */
import {
    _resetTableViewStoreForTests, compareSortValues, defaultView, dropSlot, hintPlacement,
    isDefaultView, loadTableView, moveColumn, nextSort, normalizeView, parseSortValue,
    plainCellText, saveTableView, setColumnWidth, sortedRowOrder, tableViewKey, viewToMarkdown,
    MIN_COLUMN_WIDTH_PX,
} from '../tableView';

const num = (s: string) => {
    const v = parseSortValue(s);
    return v.kind === 'num' ? v.n : NaN;
};

describe('sort cycle and column moves', () => {
    it('a header cycles descending, ascending, unsorted', () => {
        const a = nextSort(null, 2);
        expect(a).toEqual({ col: 2, dir: 'desc' });
        const b = nextSort(a, 2);
        expect(b).toEqual({ col: 2, dir: 'asc' });
        expect(nextSort(b, 2)).toBeNull();
    });

    it('another header starts its own cycle', () => {
        expect(nextSort({ col: 2, dir: 'asc' }, 0)).toEqual({ col: 0, dir: 'desc' });
    });

    it('moves a column to a gap, in either direction', () => {
        expect(moveColumn([0, 1, 2, 3], 3, 1)).toEqual([0, 3, 1, 2]);
        expect(moveColumn([0, 1, 2, 3], 0, 4)).toEqual([1, 2, 3, 0]);
        expect(moveColumn([0, 1, 2, 3], 1, 3)).toEqual([0, 2, 1, 3]);
        expect(moveColumn([0, 1, 2, 3], 2, 0)).toEqual([2, 0, 1, 3]);
    });

    it('a drop on either side of the column itself changes nothing', () => {
        const order = [0, 1, 2];
        expect(moveColumn(order, 1, 1)).toBe(order);
        expect(moveColumn(order, 1, 2)).toBe(order);
        expect(moveColumn(order, 9, 0)).toBe(order);
    });

    it('the drop gap is the number of column midpoints left of the pointer', () => {
        const rects = [0, 100, 200, 300].map(left => ({ left, right: left + 100 }));
        expect(dropSlot(rects, -5)).toBe(0);
        expect(dropSlot(rects, 120)).toBe(1);
        expect(dropSlot(rects, 260)).toBe(3);
        expect(dropSlot(rects, 999)).toBe(4);
    });

    it('a view that no longer fits the table falls back to the original order', () => {
        expect(normalizeView({ colOrder: [1, 0], sort: { col: 1, dir: 'asc' } }, 3))
            .toEqual({ colOrder: [0, 1, 2], sort: { col: 1, dir: 'asc' } });
        expect(normalizeView({ colOrder: [0, 0, 1], sort: { col: 5, dir: 'asc' } }, 3))
            .toEqual(defaultView(3));
        const ok = { colOrder: [2, 0, 1], sort: null };
        expect(normalizeView(ok, 3).colOrder).toBe(ok.colOrder);
        expect(isDefaultView(defaultView(3))).toBe(true);
        expect(isDefaultView(ok)).toBe(false);
    });
});

describe('sort keys', () => {
    it('reads numbers through separators, signs, currency and percent', () => {
        expect(num('318,000')).toBe(318000);
        expect(num('-12.5')).toBe(-12.5);
        expect(num('−3')).toBe(-3);
        expect(num('$1,234.50')).toBe(1234.5);
        expect(num('12%')).toBe(12);
        expect(num('.5')).toBe(0.5);
        expect(num('~40')).toBe(40);
        expect(num('**42**')).toBe(42);
        expect(num('`7`')).toBe(7);
    });

    it('scales durations and sizes to one unit', () => {
        expect(num('48 s')).toBe(48);
        expect(num('14 m')).toBe(840);
        expect(num('3.2 ms')).toBeCloseTo(0.0032);
        expect(num('2h')).toBe(7200);
        expect(num('1h 30m')).toBe(5400);
        expect(num('2m5s')).toBe(125);
        expect(num('1:30')).toBe(90);
        expect(num('1:00:05')).toBe(3605);
        expect(num('1.5 GB')).toBe(1.5e9);
        expect(num('512 MB')).toBe(512e6);
        expect(num('200K')).toBe(200000);
        expect(num('1.2M')).toBe(1.2e6);
    });

    it('an unknown unit keeps the number unscaled', () => {
        expect(num('3x')).toBe(3);
        expect(num('40 req/s')).toBe(40);
    });

    it('ISO dates sort by time', () => {
        expect(num('2026-11-19')).toBeLessThan(num('2026-11-20'));
        expect(num('2026-11-19 08:00')).toBeLessThan(num('2026-11-19 09:30'));
    });

    it('everything else is text, and blanks are empty', () => {
        expect(parseSortValue('medium')).toEqual({ kind: 'text', s: 'medium' });
        expect(parseSortValue('v1.2.3')).toEqual({ kind: 'text', s: 'v1.2.3' });
        expect(parseSortValue('12 ms p99').kind).toBe('text');
        expect(parseSortValue('[docs](http://x)')).toEqual({ kind: 'text', s: 'docs' });
        for (const blank of ['', '  ', '-', '—', 'N/A', undefined]) {
            expect(parseSortValue(blank as any)).toEqual({ kind: 'empty' });
        }
        expect(plainCellText('a<br>b ~~c~~')).toBe('a b c');
    });

    it('numbers sort before text', () => {
        expect(compareSortValues({ kind: 'num', n: 9 }, { kind: 'text', s: 'a' })).toBeLessThan(0);
        expect(compareSortValues({ kind: 'text', s: 'b' }, { kind: 'text', s: 'A' })).toBeGreaterThan(0);
    });
});

describe('row order', () => {
    it('orders mixed-unit durations by length, not by digits', () => {
        const wall = ['48 s', '14 m', '2 m'];
        expect(sortedRowOrder(wall, 'desc')).toEqual([1, 2, 0]);
        expect(sortedRowOrder(wall, 'asc')).toEqual([0, 2, 1]);
    });

    it('orders counts with thousands separators numerically', () => {
        expect(sortedRowOrder(['12,400', '318,000', '9,150'], 'desc')).toEqual([1, 0, 2]);
    });

    it('text uses natural order', () => {
        expect(sortedRowOrder(['item 10', 'item 2', 'Item 1'], 'asc')).toEqual([2, 1, 0]);
    });

    it('empty cells are last in both directions and ties keep their order', () => {
        const col = ['5', '', '9', '—', '5'];
        expect(sortedRowOrder(col, 'asc')).toEqual([0, 4, 2, 1, 3]);
        expect(sortedRowOrder(col, 'desc')).toEqual([2, 0, 4, 1, 3]);
    });
});

describe('markdown of a view', () => {
    it('writes columns and rows in view order, with alignment and escaped pipes', () => {
        const md = viewToMarkdown(
            ['Name', 'Qty', 'Note'],
            [['apple', '3', 'a|b'], ['pear', '10', '']],
            ['left', 'right', null],
            [1, 0, 2], [1, 0],
        );
        expect(md).toBe([
            '| Qty | Name | Note |',
            '| ---: | :--- | --- |',
            '| 10 | pear |  |',
            '| 3 | apple | a\\|b |',
        ].join('\n'));
    });
});

describe('hint placement', () => {
    it('goes in the space the alignment leaves free', () => {
        expect(hintPlacement('left', 100, 40, 18)).toBe('right');
        expect(hintPlacement(null, 100, 40, 18)).toBe('right');
        expect(hintPlacement('right', 100, 40, 18)).toBe('left');
        expect(hintPlacement('center', 100, 40, 18)).toBe('right');
    });

    it('is absent when the column has no room', () => {
        expect(hintPlacement('left', 50, 40, 18)).toBeNull();
        expect(hintPlacement('right', 40, 40, 18)).toBeNull();
        // Centred: only half the slack is on the hint's side.
        expect(hintPlacement('center', 70, 40, 18)).toBeNull();
        // No layout (jsdom, or a hidden table).
        expect(hintPlacement('left', 0, 0, 18)).toBeNull();
    });
});

describe('session store', () => {
    beforeEach(() => _resetTableViewStoreForTests());

    it('keeps a changed view per message and table, and drops it on reset', () => {
        const key = tableViewKey('m1', 't1');
        const view = { colOrder: [1, 0], sort: null };
        saveTableView(key, view);
        expect(loadTableView(key)).toEqual(view);
        expect(loadTableView(tableViewKey('m1', 't2'))).toBeNull();
        saveTableView(key, defaultView(2));
        expect(loadTableView(key)).toBeNull();
    });

    it('has no key, and stores nothing, without a message id', () => {
        expect(tableViewKey(null, 't1')).toBeNull();
        saveTableView(null, { colOrder: [1, 0], sort: null });
        expect(loadTableView(null)).toBeNull();
    });
});

describe('column widths', () => {
    it('a dragged width is kept per original column, rounded and clamped', () => {
        const v = setColumnWidth(defaultView(3), 1, 140.4);
        expect(v.widths).toEqual({ 1: 140 });
        expect(isDefaultView(v)).toBe(false);
        expect(setColumnWidth(v, 2, 3).widths).toEqual({ 1: 140, 2: MIN_COLUMN_WIDTH_PX });
    });

    it('clearing the last width leaves the default view', () => {
        const v = setColumnWidth(setColumnWidth(defaultView(3), 1, 140), 1, null);
        expect(v.widths).toBeUndefined();
        expect(isDefaultView(v)).toBe(true);
    });

    it('widths survive normalising, except for columns the table no longer has', () => {
        const v = { colOrder: [1, 0], sort: null, widths: { 0: 90, 5: 70 } };
        expect(normalizeView(v, 2).widths).toEqual({ 0: 90 });
        expect(normalizeView({ colOrder: [0], sort: null, widths: { 3: 70 } }, 1).widths).toBeUndefined();
    });

    it('a resized view is kept in the session store', () => {
        _resetTableViewStoreForTests();
        const key = tableViewKey('m1', 't1');
        saveTableView(key, setColumnWidth(defaultView(2), 0, 120));
        expect(loadTableView(key)!.widths).toEqual({ 0: 120 });
    });
});
