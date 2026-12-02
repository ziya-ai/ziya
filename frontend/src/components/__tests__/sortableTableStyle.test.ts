/**
 * @jest-environment jsdom
 *
 * The look of rendered markdown tables: rounded frame, tinted header band,
 * alternating row tint, no rules between cells, and a stronger tint on the
 * sorted column's header.
 *
 * jsdom applies no stylesheet, so the rules are read from the CSS file.
 * The seams checked here are the ones where a correct rule would still not
 * show: the per-theme gridline stylesheet outranking it, the component
 * overriding it inline, and the dragged-out image not carrying it.
 */
import * as fs from 'fs';
import * as path from 'path';
import { serializeTableForImage } from '../../utils/tableDrag';

const SRC = path.resolve(__dirname, '..', '..');
const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');
const CSS = read('styles/sortableTable.css');

interface Rule { selectors: string[]; body: string }

function rules(css: string): Rule[] {
    return css.replace(/\/\*[\s\S]*?\*\//g, '').split('}').map(chunk => {
        const open = chunk.indexOf('{');
        if (open === -1) return null;
        return {
            selectors: chunk.slice(0, open).split(',').map(s => s.trim().replace(/\s+/g, ' ')).filter(Boolean),
            body: chunk.slice(open + 1).replace(/\s+/g, ' ').trim(),
        };
    }).filter((r): r is Rule => r !== null);
}

/** Class-level specificity: classes, attribute selectors and pseudo-classes. */
function classWeight(selector: string): number {
    const inner = selector.replace(/:not\(([^)]*)\)/g, ' $1 ');
    return (inner.match(/\.[\w-]+/g) || []).length
        + (inner.match(/\[[^\]]+\]/g) || []).length
        + (inner.match(/:(?!:)[\w-]+/g) || []).length;
}

const LOOK = rules(CSS).filter(r => r.selectors.some(s => s.startsWith('.draggable-table .ztbl')));
/** The body of the look rule whose selector, less the shared prefix, is `tail`. */
function look(tail: string): string {
    const hit = LOOK.find(r => r.selectors.length === 1
        && r.selectors[0].replace(/^\.draggable-table (\.ztbl)+ ?/, '') === tail);
    expect(hit).toBeDefined();
    return hit!.body;
}
const alpha = (body: string): number => {
    const m = /background-color:\s*rgba\([^)]*,\s*([\d.]+)\)/.exec(body);
    expect(m).not.toBeNull();
    return Number(m![1]);
};

describe('table look', () => {
    it('the table is a rounded frame with separate, unspaced cell borders', () => {
        const frame = look('');
        expect(frame).toMatch(/border-radius:\s*8px/);
        expect(frame).toMatch(/border:\s*1px solid/);
        expect(frame).toMatch(/border-collapse:\s*separate/);
        expect(frame).toMatch(/border-spacing:\s*0/);
    });

    it('cells have no rules between them', () => {
        const cells = LOOK.find(r => r.selectors.length === 2
            && r.selectors[0].endsWith(' th') && r.selectors[1].endsWith(' td'));
        expect(cells).toBeDefined();
        expect(cells!.body).toMatch(/border:\s*0/);
    });

    it('header band, a stronger tint on the sorted header, a fainter one on even rows', () => {
        const header = alpha(look('th'));
        const sorted = alpha(look('th.ztbl-th--sorted'));
        const stripe = alpha(look('tbody tr:nth-child(even) td'));
        expect(sorted).toBeGreaterThan(header);
        expect(header).toBeGreaterThan(stripe);
        expect(stripe).toBeGreaterThan(0);
    });

    it('all four corner cells are rounded', () => {
        for (const side of ['top-left', 'top-right', 'bottom-left', 'bottom-right']) {
            expect(LOOK.some(r => r.body.includes(`border-${side}-radius`))).toBe(true);
        }
    });

    it('uses no accent colour: tints are neutral grey', () => {
        const stripped = CSS.replace(/\/\*[\s\S]*?\*\//g, '');
        expect(stripped).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
        for (const m of stripped.matchAll(/rgba?\(([^)]*)\)/g)) {
            const [r, g, b] = m[1].split(',').map(s => Number(s.trim()));
            expect(r === g && g === b).toBe(true);
        }
    });
});

describe('the look reaches the screen', () => {
    it('every look rule outranks the per-theme gridline rules for chat tables', () => {
        const gridline = rules(read('styles/messageTableGridlineContrast.css'));
        const strongest = Math.max(...gridline.flatMap(r => r.selectors.map(classWeight)));
        expect(strongest).toBeGreaterThan(0);            // control: the rules were parsed
        expect(LOOK.length).toBeGreaterThan(5);
        for (const r of LOOK) {
            for (const s of r.selectors) expect(classWeight(s)).toBeGreaterThan(strongest);
        }
    });

    it('SortableTable renders inside the wrapper and with the classes the rules name', () => {
        expect(read('components/DraggableTable.tsx')).toContain('className="draggable-table"');
        const component = read('components/SortableTable.tsx');
        expect(component).toMatch(/className=\{`ztbl\$\{/);
        expect(component).toContain('ztbl-th--sorted');
        expect(component).toContain("import '../styles/sortableTable.css'");
    });

    it('SortableTable sets no border, padding or collapse inline, which would win over the stylesheet', () => {
        const component = read('components/SortableTable.tsx');
        expect(component).not.toMatch(/border(Bottom|Top|Left|Right)?:\s*[`'"]/);
        expect(component).not.toMatch(/borderCollapse/);
        expect(component).not.toMatch(/padding:\s*['"]/);
    });
});

describe('the dragged-out image carries the look', () => {
    it('corner radii and cell tints from the stylesheet are inlined on the exported table', () => {
        // From a stylesheet, not inline: the export clones the table, so an
        // inline style would travel whether or not the property is inlined.
        const sheet = document.createElement('style');
        sheet.textContent =
            '.x-look { border-top-left-radius: 8px; }'
            + '.x-look th { border-top-left-radius: 7px; background-color: rgba(128, 128, 128, 0.2); }'
            + '.x-look td { border-bottom-right-radius: 7px; }';
        document.head.appendChild(sheet);
        const wrap = document.createElement('div');
        const table = document.createElement('table');
        table.className = 'x-look';
        table.innerHTML = '<thead><tr><th>Name</th></tr></thead><tbody><tr><td>apple</td></tr></tbody>';
        wrap.appendChild(table);
        document.body.appendChild(wrap);
        (table as any).getBoundingClientRect = () => ({ width: 200, height: 60, top: 0, left: 0, right: 200, bottom: 60, x: 0, y: 0, toJSON() {} });
        try {
            // Control: jsdom resolves the stylesheet at all.
            expect(window.getComputedStyle(table.querySelector('th')!).getPropertyValue('border-top-left-radius')).toBe('7px');
            const out = serializeTableForImage(table, '#fff')!;
            expect(out.html).toMatch(/<table[^>]*border-top-left-radius: 8px/);
            expect(out.html).toMatch(/<th[^>]*border-top-left-radius: 7px/);
            expect(out.html).toMatch(/<th[^>]*background-color: rgba\(128, 128, 128, 0\.2\)/);
            expect(out.html).toMatch(/<td[^>]*border-bottom-right-radius: 7px/);
        } finally {
            wrap.remove();
            sheet.remove();
        }
    });
});
