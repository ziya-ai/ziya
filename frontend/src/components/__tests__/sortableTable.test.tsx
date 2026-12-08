/**
 * @jest-environment jsdom
 *
 * SortableTable: a rendered markdown table whose headers sort on click and
 * move on drag, while a press in the body still drags the table out.
 * Asserted on the rendered rows, columns and the drag payload.
 */
import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import { SortableTable } from '../SortableTable';
import { MessageIdContext } from '../../context/MessageIdContext';
import { _resetTableViewStoreForTests } from '../../utils/tableView';

const HEADER = ['Block', 'Model', 'Tokens', 'Wall'];
const ROWS = [
    ['plan', 'large', '12,400', '48 s'],
    ['migrate', 'medium', '318,000', '14 m'],
    ['verify', 'small', '9,150', '2 m'],
];
const ALIGN = ['left', 'left', 'right', 'right'] as const;
const MD = '| Block | Model | Tokens | Wall |\n|---|---|---:|---:|\n| plan | large | 12,400 | 48 s |';

function table(over: Partial<React.ComponentProps<typeof SortableTable>> = {}) {
    const header = over.headerText ?? HEADER;
    const rows = over.rowText ?? ROWS;
    return (
        <SortableTable
            markdown={MD} isDarkMode={false}
            headerText={header} rowText={rows} align={[...ALIGN]}
            renderHeader={c => header[c]}
            renderCell={(r, c) => rows[r][c]}
            {...over}
        />
    );
}

const th = (name: string) =>
    Array.from(document.querySelectorAll('th')).find(h => h.querySelector('.ztbl-label')!.textContent === name) as HTMLElement;
const headers = () => Array.from(document.querySelectorAll('th .ztbl-label')).map(h => h.textContent);
const firstCells = () => Array.from(document.querySelectorAll('tbody tr')).map(r => r.querySelector('td')!.textContent);
const rowCells = (i: number) =>
    Array.from(document.querySelectorAll('tbody tr')[i].querySelectorAll('td')).map(c => c.textContent);

function click(el: Element) {
    fireEvent.mouseDown(el, { button: 0, clientX: 10 });
    fireEvent.mouseUp(document);
}

/** jsdom has no layout: give each header a 100px box at its current position. */
function layoutHeaders() {
    Array.from(document.querySelectorAll('th')).forEach((h, i) => {
        (h as any).getBoundingClientRect = () => ({ left: i * 100, right: i * 100 + 100, width: 100, top: 0, bottom: 30, height: 30 });
    });
}

function dragHeader(name: string, fromX: number, toX: number, release = true) {
    layoutHeaders();
    fireEvent.mouseDown(th(name), { button: 0, clientX: fromX });
    fireEvent.mouseMove(document, { buttons: 1, clientX: toX });
    if (release) fireEvent.mouseUp(document);
}

beforeEach(() => _resetTableViewStoreForTests());

describe('sorting', () => {
    it('renders the table as written, with no reset line', () => {
        render(table());
        expect(headers()).toEqual(HEADER);
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
        expect(th('Tokens').getAttribute('aria-sort')).toBe('none');
    });

    it('a header click sorts descending, then ascending, then restores the order', () => {
        render(table());
        click(th('Tokens'));
        expect(firstCells()).toEqual(['migrate', 'plan', 'verify']);
        expect(th('Tokens').getAttribute('aria-sort')).toBe('descending');
        expect(screen.getByTestId('table-view-reset').textContent).toContain('sorted by Tokens');
        // The whole row moves, not one column.
        expect(rowCells(0)).toEqual(['migrate', 'medium', '318,000', '14 m']);

        click(th('Tokens'));
        expect(firstCells()).toEqual(['verify', 'plan', 'migrate']);
        expect(th('Tokens').getAttribute('aria-sort')).toBe('ascending');

        click(th('Tokens'));
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
    });

    it('durations in mixed units sort by length', () => {
        render(table());
        click(th('Wall'));
        expect(firstCells()).toEqual(['migrate', 'verify', 'plan']);
    });

    it('the sorted header alone is marked for the stronger tint, and loses it when the sort clears', () => {
        render(table());
        expect(document.querySelectorAll('.ztbl-th--sorted')).toHaveLength(0);
        click(th('Tokens'));
        expect(th('Tokens').classList.contains('ztbl-th--sorted')).toBe(true);
        expect(document.querySelectorAll('.ztbl-th--sorted')).toHaveLength(1);
        click(th('Wall'));
        expect(th('Wall').classList.contains('ztbl-th--sorted')).toBe(true);
        expect(th('Tokens').classList.contains('ztbl-th--sorted')).toBe(false);
        click(th('Wall'));
        click(th('Wall'));
        expect(document.querySelectorAll('.ztbl-th--sorted')).toHaveLength(0);
    });

    it('cells carry no inline border or padding, so the stylesheet decides the look', () => {
        render(table());
        click(th('Tokens'));
        for (const cell of Array.from(document.querySelectorAll('th, td')) as HTMLElement[]) {
            expect(cell.style.border).toBe('');
            expect(cell.style.borderBottom).toBe('');
            expect(cell.style.padding).toBe('');
            expect(cell.style.boxShadow).toBe('');
        }
        expect((document.querySelector('table') as HTMLElement).style.borderCollapse).toBe('');
        // Alignment is per column and stays inline.
        expect(th('Tokens').style.textAlign).toBe('right');
    });

    it('Enter on a focused header sorts', () => {
        render(table());
        fireEvent.keyDown(th('Tokens'), { key: 'Enter' });
        expect(firstCells()).toEqual(['migrate', 'plan', 'verify']);
    });

    it('a link inside a header keeps its own click', () => {
        render(table({ renderHeader: c => (c === 0 ? <a href="#x">Block</a> : HEADER[c]) }));
        fireEvent.mouseDown(document.querySelector('th a')!, { button: 0, clientX: 10 });
        fireEvent.mouseUp(document);
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
    });

    it('rows that arrive while sorted take their sorted place', () => {
        const { rerender } = render(table());
        click(th('Tokens'));
        rerender(table({ rowText: [...ROWS, ['extra', 'small', '50,000', '1 m']] }));
        expect(firstCells()).toEqual(['migrate', 'extra', 'plan', 'verify']);
    });
});

describe('moving columns', () => {
    it('dragging a header past another moves the column in every row', () => {
        render(table());
        dragHeader('Wall', 350, 120);
        expect(headers()).toEqual(['Block', 'Wall', 'Model', 'Tokens']);
        expect(rowCells(0)).toEqual(['plan', '48 s', 'large', '12,400']);
        expect(screen.getByTestId('table-view-reset').textContent).toContain('columns moved');
        // A move is not a sort.
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
    });

    it('while dragging, the column dims and the landing gap is marked; nothing has moved yet', () => {
        render(table());
        dragHeader('Wall', 350, 120, false);
        expect(headers()).toEqual(HEADER);
        expect(th('Wall').style.opacity).toBe('0.35');
        expect(th('Model').style.boxShadow).toContain('inset 2px 0 0');
        expect(th('Block').style.boxShadow).toBe('');
        const wallCells = Array.from(document.querySelectorAll('tbody tr')).map(r => r.querySelectorAll('td')[3] as HTMLElement);
        expect(wallCells.every(c => c.style.opacity === '0.35')).toBe(true);
        expect(document.querySelector('table')!.className).toContain('ztbl--dragging');
        fireEvent.mouseUp(document);
        expect(th('Wall').style.opacity).toBe('');
        expect(document.querySelector('table')!.className).not.toContain('ztbl--dragging');
    });

    it('a press that barely moves is a click, not a move', () => {
        render(table());
        dragHeader('Tokens', 250, 252);
        expect(headers()).toEqual(HEADER);
        expect(th('Tokens').getAttribute('aria-sort')).toBe('descending');
    });

    it('a drop back on the column itself changes nothing and marks no gap', () => {
        render(table());
        dragHeader('Model', 150, 190, false);
        expect(Array.from(document.querySelectorAll('th')).every(h => !(h as HTMLElement).style.boxShadow)).toBe(true);
        fireEvent.mouseUp(document);
        expect(headers()).toEqual(HEADER);
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
    });

    it('a moved column stays sortable and sorts by its own values', () => {
        render(table());
        dragHeader('Wall', 350, 20);
        expect(headers()).toEqual(['Wall', 'Block', 'Model', 'Tokens']);
        click(th('Tokens'));
        expect(rowCells(0)).toEqual(['14 m', 'migrate', 'medium', '318,000']);
    });

    it('Alt+Arrow moves the focused column', () => {
        render(table());
        fireEvent.keyDown(th('Block'), { key: 'ArrowRight', altKey: true });
        expect(headers()).toEqual(['Model', 'Block', 'Tokens', 'Wall']);
        fireEvent.keyDown(th('Block'), { key: 'ArrowLeft', altKey: true });
        expect(headers()).toEqual(HEADER);
    });

    it('reset restores both the row and the column order', () => {
        render(table());
        dragHeader('Wall', 350, 120);
        click(th('Tokens'));
        fireEvent.click(screen.getByText('reset'));
        expect(headers()).toEqual(HEADER);
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
    });

    it('a table that gains a column falls back to the written order', () => {
        const { rerender } = render(table());
        dragHeader('Wall', 350, 120);
        const header = [...HEADER, 'Cost'];
        const rows = ROWS.map(r => [...r, '$1']);
        rerender(table({ headerText: header, rowText: rows, align: [...ALIGN, 'right'] as any }));
        expect(headers()).toEqual(header);
    });
});

describe('resizing columns', () => {
    const grip = (name: string) => th(name).querySelector('.ztbl-resize') as HTMLElement;
    const colCells = (pos: number) =>
        Array.from(document.querySelectorAll('tbody tr')).map(r => r.querySelectorAll('td')[pos] as HTMLElement);

    function dragGrip(el: Element, dx: number, release = true) {
        layoutHeaders();
        fireEvent.mouseDown(el, { button: 0, clientX: 200 });
        fireEvent.mouseMove(document, { buttons: 1, clientX: 200 + dx });
        if (release) fireEvent.mouseUp(document);
    }

    it('dragging a header edge sets that column width in every row, and nothing else', () => {
        render(table());
        dragGrip(grip('Model'), 40);
        expect(th('Model').style.width).toBe('140px');
        expect(th('Model').style.minWidth).toBe('140px');
        expect(th('Model').style.maxWidth).toBe('140px');
        expect(colCells(1).map(c => c.style.width)).toEqual(['140px', '140px', '140px']);
        expect(th('Block').style.width).toBe('');
        expect(colCells(0).every(c => c.style.width === '')).toBe(true);
        // Not a sort and not a move.
        expect(th('Model').getAttribute('aria-sort')).toBe('none');
        expect(headers()).toEqual(HEADER);
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
        expect(screen.getByTestId('table-view-reset').textContent).toContain('columns resized');
    });

    it('the edge of a body cell resizes its column too', () => {
        render(table());
        dragGrip(colCells(2)[1].querySelector('.ztbl-resize')!, -30);
        expect(th('Tokens').style.width).toBe('70px');
        expect(colCells(2).map(c => c.style.width)).toEqual(['70px', '70px', '70px']);
    });

    it('the width follows the pointer while dragging and stops at the minimum', () => {
        render(table());
        dragGrip(grip('Model'), 25, false);
        expect(th('Model').style.width).toBe('125px');
        expect(document.querySelector('table')!.className).toContain('ztbl--resizing');
        fireEvent.mouseMove(document, { buttons: 1, clientX: -900 });
        expect(th('Model').style.width).toBe('40px');
        fireEvent.mouseUp(document);
        expect(document.querySelector('table')!.className).not.toContain('ztbl--resizing');
        // Released: later pointer travel changes nothing.
        fireEvent.mouseMove(document, { buttons: 1, clientX: 900 });
        expect(th('Model').style.width).toBe('40px');
    });

    it('a press on the edge that does not travel leaves the column alone', () => {
        render(table());
        dragGrip(grip('Model'), 0);
        expect(th('Model').style.width).toBe('');
        expect(th('Model').getAttribute('aria-sort')).toBe('none');
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
    });

    it('double-click on the edge, or reset, restores the natural width', () => {
        render(table());
        dragGrip(grip('Model'), 40);
        dragGrip(grip('Wall'), 40);
        fireEvent.doubleClick(grip('Model'));
        expect(th('Model').style.width).toBe('');
        expect(th('Wall').style.width).toBe('140px');
        fireEvent.click(screen.getByText('reset'));
        expect(th('Wall').style.width).toBe('');
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
    });

    it('a resized column keeps its width when it is moved', () => {
        render(table());
        dragGrip(grip('Wall'), 40);
        dragHeader('Wall', 350, 20);
        expect(headers()).toEqual(['Wall', 'Block', 'Model', 'Tokens']);
        expect(th('Wall').style.width).toBe('140px');
        expect(colCells(0).every(c => c.style.width === '140px')).toBe(true);
        expect(th('Block').style.width).toBe('');
    });

    it('a press on a body edge does not arm the table drag-out', () => {
        render(table());
        const el = document.querySelector('table') as HTMLTableElement;
        const press = (t: Element) => t.dispatchEvent(
            Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 5, clientY: 5 }));
        press(colCells(0)[0]);
        expect(el.draggable).toBe(true);                 // control: the path runs
        el.dispatchEvent(new Event('pointerup', { bubbles: true }));
        press(colCells(0)[0].querySelector('.ztbl-resize')!);
        expect(el.draggable).toBe(false);
    });
});

describe('what is dragged out', () => {
    function payload(): Record<string, string> {
        const el = document.querySelector('table') as HTMLTableElement;
        (el as any).getBoundingClientRect = () => ({ width: 400, height: 90, top: 0, left: 0, right: 400, bottom: 90, x: 0, y: 0, toJSON() {} });
        el.querySelector('td')!.dispatchEvent(
            Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 5, clientY: 5 }));
        const data: Record<string, string> = {};
        const ev = new Event('dragstart', { bubbles: true, cancelable: true }) as any;
        ev.dataTransfer = { effectAllowed: '', setData: (k: string, v: string) => { data[k] = v; } };
        el.dispatchEvent(ev);
        el.dispatchEvent(new Event('pointerup', { bubbles: true }));
        return data;
    }

    it('an untouched table carries the markdown the model wrote', () => {
        render(table());
        expect(payload()['text/plain']).toBe(MD);
    });

    it('a table that was only resized still carries the markdown the model wrote', () => {
        render(table());
        layoutHeaders();
        fireEvent.mouseDown(th('Model').querySelector('.ztbl-resize')!, { button: 0, clientX: 200 });
        fireEvent.mouseMove(document, { buttons: 1, clientX: 240 });
        fireEvent.mouseUp(document);
        expect(th('Model').style.width).toBe('140px');   // control: the resize took
        expect(payload()['text/plain']).toBe(MD);
    });

    it('a sorted, rearranged table carries the markdown of what is shown', () => {
        render(table());
        dragHeader('Wall', 350, 120);
        click(th('Tokens'));
        expect(payload()['text/plain']).toBe([
            '| Block | Wall | Model | Tokens |',
            '| :--- | ---: | :--- | ---: |',
            '| migrate | 14 m | medium | 318,000 |',
            '| plan | 48 s | large | 12,400 |',
            '| verify | 2 m | small | 9,150 |',
        ].join('\n'));
    });
});

describe('the view is kept for the session', () => {
    const inMessage = (id: string, viewId = 't1') => (
        <MessageIdContext.Provider value={id}>{table({ viewId })}</MessageIdContext.Provider>
    );

    it('survives the table being unmounted and mounted again', () => {
        const first = render(inMessage('m1'));
        dragHeader('Wall', 350, 120);
        click(th('Tokens'));
        first.unmount();
        render(inMessage('m1'));
        expect(headers()).toEqual(['Block', 'Wall', 'Model', 'Tokens']);
        expect(firstCells()).toEqual(['migrate', 'plan', 'verify']);
    });

    it('belongs to one table of one message', () => {
        const first = render(inMessage('m1'));
        click(th('Tokens'));
        first.unmount();
        const other = render(inMessage('m2'));
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
        other.unmount();
        render(inMessage('m1', 't2'));
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
    });

    it('is not kept for a table outside a message', () => {
        const first = render(table({ viewId: 't1' }));
        click(th('Tokens'));
        first.unmount();
        render(table({ viewId: 't1' }));
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
    });
});

describe('header hints', () => {
    const proto = HTMLElement.prototype as any;
    const realClientWidth = Object.getOwnPropertyDescriptor(proto, 'clientWidth');
    const realRect = Element.prototype.getBoundingClientRect;
    let labelWidth = 40;

    beforeEach(() => {
        labelWidth = 40;
        Object.defineProperty(proto, 'clientWidth', { configurable: true, get() { return this.tagName === 'TH' ? 120 : 0; } });
        Element.prototype.getBoundingClientRect = function (this: Element) {
            const width = this.classList.contains('ztbl-label') ? labelWidth : 0;
            return { width, height: 0, left: 0, right: width, top: 0, bottom: 0, x: 0, y: 0, toJSON() {} } as DOMRect;
        };
    });
    afterEach(() => {
        if (realClientWidth) Object.defineProperty(proto, 'clientWidth', realClientWidth);
        else delete proto.clientWidth;
        Element.prototype.getBoundingClientRect = realRect;
    });

    const hint = (name: string) => th(name).querySelector('.ztbl-hint') as HTMLElement | null;

    it('sits right of a left-aligned header and left of a right-aligned one', () => {
        render(table());
        expect(hint('Block')!.className).toContain('ztbl-hint--right');
        expect(hint('Tokens')!.className).toContain('ztbl-hint--left');
        expect(hint('Block')!.textContent).toBe('⇅');
        // Out of flow and out of the exported image.
        expect(hint('Block')!.hasAttribute('data-table-export-skip')).toBe(true);
        expect(hint('Block')!.className).not.toContain('ztbl-hint--on');
    });

    it('becomes the direction arrow on the sorted column, and is exported', () => {
        render(table());
        click(th('Tokens'));
        expect(hint('Tokens')!.textContent).toBe('↓');
        expect(hint('Tokens')!.className).toContain('ztbl-hint--on');
        expect(hint('Tokens')!.hasAttribute('data-table-export-skip')).toBe(false);
        click(th('Tokens'));
        expect(hint('Tokens')!.textContent).toBe('↑');
        expect(hint('Wall')!.textContent).toBe('⇅');
    });

    it('is not rendered at all on a header as wide as its column', () => {
        labelWidth = 104;
        render(table());
        expect(document.querySelectorAll('.ztbl-hint')).toHaveLength(0);
        // Sorting still works and is still announced; only the tint shows it.
        click(th('Tokens'));
        expect(document.querySelectorAll('.ztbl-hint')).toHaveLength(0);
        expect(th('Tokens').getAttribute('aria-sort')).toBe('descending');
        expect(th('Tokens').classList.contains('ztbl-th--sorted')).toBe(true);
    });
});

describe('lost-release cancellation', () => {
    it.each(['blur', 'buttons', 'press', 'escape'])('never sorts or reorders on %s and a later mouseup', cause => {
        render(table());
        dragHeader('Block', 50, 350, false);
        if (cause === 'blur') fireEvent.blur(window);
        if (cause === 'buttons') fireEvent.mouseMove(document, { buttons: 0, clientX: 350 });
        if (cause === 'press') fireEvent.mouseDown(document);
        if (cause === 'escape') fireEvent.keyDown(document, { key: 'Escape' });
        fireEvent.mouseUp(document);
        expect(headers()).toEqual(HEADER);
        expect(screen.queryByTestId('table-view-reset')).toBeNull();
        // Cancellation retires only the old press; an intentional click works.
        click(th('Tokens'));
        expect(firstCells()).toEqual(['migrate', 'plan', 'verify']);
    });
    it('cancels an unmoved header press without sorting', () => {
        render(table());
        fireEvent.mouseDown(th('Tokens'), { button: 0 });
        fireEvent.blur(window); fireEvent.mouseUp(document);
        expect(firstCells()).toEqual(['plan', 'migrate', 'verify']);
    });
});
