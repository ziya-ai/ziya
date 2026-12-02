/**
 * @jest-environment jsdom
 *
 * Seams around SortableTable.  The component is tested on its own in
 * sortableTable.test.tsx; each hop here is a place where it could be
 * correct and still not work in the chat:
 *
 *   - MarkdownRenderer must render markdown tables through it;
 *   - the table drag-out (utils/tableDrag.ts) must leave a header press
 *     alone, or the press that should move a column drags the whole table;
 *   - the exported image must not carry the hover-only hint glyphs.
 */
import * as fs from 'fs';
import * as path from 'path';
import { attachTableDrag, serializeTableForImage } from '../../utils/tableDrag';

const SRC = path.resolve(__dirname, '..', '..');
const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

describe('MarkdownRenderer renders markdown tables through SortableTable', () => {
    const src = read('components/MarkdownRenderer.tsx');
    const start = src.indexOf("case 'table':");
    const block = src.slice(start, src.indexOf("case 'html':", start));

    it('imports it', () => {
        expect(src).toMatch(/import \{ SortableTable \} from '\.\/SortableTable'/);
    });

    it('the table case hands it the cell text, alignment and both renderers', () => {
        expect(start).toBeGreaterThan(-1);
        expect(block).toContain('<SortableTable');
        for (const prop of ['markdown={tableToken.raw}', 'headerText=', 'rowText=', 'align={tableToken.align}',
            'renderHeader=', 'renderCell=', 'viewId=']) {
            expect(block).toContain(prop);
        }
        // Not a second, unsortable table beside it.
        expect(block).not.toContain('<table');
        expect(block).not.toContain('<DraggableTable');
    });
});

describe('the header attribute is the one tableDrag looks for', () => {
    it('SortableTable marks headers and hints with the attributes tableDrag reads', () => {
        const component = read('components/SortableTable.tsx');
        const drag = read('utils/tableDrag.ts');
        expect(component).toContain('data-table-col-handle');
        expect(drag).toContain('[data-table-col-handle]');
        expect(component).toContain('data-table-export-skip');
        expect(drag).toContain('[data-table-export-skip]');
    });
});

function makeTable() {
    const wrap = document.createElement('div');
    const table = document.createElement('table');
    table.innerHTML =
        '<thead><tr><th data-table-col-handle=""><span class="ztbl-label">Name</span>'
        + '<span class="ztbl-hint" data-table-export-skip="">⇅</span></th>'
        + '<th data-table-col-handle=""><span class="ztbl-label">Qty</span>'
        + '<span class="ztbl-hint ztbl-hint--on">↓</span></th></tr></thead>'
        + '<tbody><tr><td>apple</td><td>3</td></tr></tbody>';
    wrap.appendChild(table);
    document.body.appendChild(wrap);
    (table as any).getBoundingClientRect = () => ({ width: 400, height: 90, top: 0, left: 0, right: 400, bottom: 90, x: 0, y: 0, toJSON() {} });
    return { wrap, table };
}

const press = (el: Element) => el.dispatchEvent(
    Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 5, clientY: 5 }));

describe('tableDrag leaves column headers to SortableTable', () => {
    it('a press in the body arms the table; a press on a header, or inside one, does not', () => {
        const { wrap, table } = makeTable();
        const detach = attachTableDrag(wrap, { rasterize: async () => 'x', isOverText: () => false });
        try {
            press(table.querySelector('td')!);
            expect(table.draggable).toBe(true);          // control: the path runs
            table.dispatchEvent(new Event('pointerup', { bubbles: true }));

            press(table.querySelector('th')!);
            expect(table.draggable).toBe(false);
            press(table.querySelector('th .ztbl-label')!);
            expect(table.draggable).toBe(false);
        } finally {
            detach();
            wrap.remove();
        }
    });
});

describe('the exported table', () => {
    it('drops hover-only hints and keeps the sorted arrow', () => {
        const { wrap, table } = makeTable();
        try {
            const out = serializeTableForImage(table, '#fff')!;
            expect(out.html).not.toContain('⇅');
            expect(out.html).toContain('↓');
            expect(out.html).toContain('Name');
            // The live table is untouched.
            expect(table.querySelector('[data-table-export-skip]')).not.toBeNull();
        } finally {
            wrap.remove();
        }
    });
});
