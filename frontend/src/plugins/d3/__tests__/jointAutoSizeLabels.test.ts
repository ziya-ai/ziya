/**
 * Joint labels on elements with no explicit size must not be truncated.
 *
 * The element loop in jointPlugin.render used to set `size: spec.size ||
 * {120, 80}` before the shape creator ran, so every unsized element was
 * 120x80 (overriding even the creator's own default, e.g. process 140x60) and
 * fitJointLabel ellipsis-truncated any label wider than ~12 bold characters:
 * "Applies cleanl…", "Fuzzy hunk…", "Report fail…" in the rendering sweep.
 *
 * A full render cannot run under jsdom (dia.Paper), so this suite runs the
 * same two steps the loop runs — prepareJointElementForCreation, then the
 * REAL registry creator — against fake JointJS shape classes that record the
 * attrs they are constructed with, and reads the label the creator emitted.
 * A source check pins that the loop actually calls the helper.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    createShapeRegistry,
    prepareJointElementForCreation,
    autoSizeJointElement,
    fitJointLabelForNode,
    JOINT_AUTO_SIZE_SHAPES,
    JOINT_LABEL_ELLIPSIS,
    JOINT_GLYPH_ADVANCE_EM,
    JOINT_LABEL_LINE_HEIGHT_EM,
} from '../jointPlugin';

class FakeCell {
    opts: any;
    constructor(opts: any) { this.opts = opts; }
    attr() { return undefined; }
    set() { return this; }
}

let savedDeps: any;
beforeAll(() => {
    savedDeps = (globalThis as any).__jointRuntimeDeps;
    (globalThis as any).__jointRuntimeDeps = {
        shapes: { standard: { Rectangle: FakeCell, Circle: FakeCell, Ellipse: FakeCell, Polygon: FakeCell } },
        dia: { Element: FakeCell },
    };
});
afterAll(() => { (globalThis as any).__jointRuntimeDeps = savedDeps; });

/** Mirror of the element loop: shape type, registry fallback, prepare, create. */
const renderElement = (el: any, theme: 'light' | 'dark' = 'light') => {
    const registry: any = createShapeRegistry();
    const shapeType = el.type || el.shape || 'rect';
    const key = registry[shapeType] ? shapeType : 'rect';
    const prepared = prepareJointElementForCreation({ ...el, position: [0, 0] }, key);
    const cell = registry[key](prepared, theme) as FakeCell;
    return { prepared, label: String(cell.opts.attrs.label.text), size: cell.opts.size };
};

const squash = (s: string) => s.replace(/\s+/g, '');

const SWEEP_SPEC = {
    type: 'joint',
    elements: [
        { id: 'start', type: 'start', label: 'Diff emitted' },
        { id: 'check', type: 'decision', label: 'Applies cleanly?' },
        { id: 'apply', type: 'process', label: 'git apply' },
        { id: 'fuzzy', type: 'process', label: 'Fuzzy hunk match' },
        { id: 'rej', type: 'rect', label: 'Report failure',
          attrs: { body: { fill: '#f8d7da', stroke: '#b02a37' } } },
        { id: 'done', type: 'end', label: 'Applied' },
    ],
};

describe('joint: unsized elements are sized to their labels', () => {
    it('the old forced 120x80 truncates these labels (the bug being fixed)', () => {
        expect(fitJointLabelForNode('Fuzzy hunk match', 120, 14, 80)).toBe('Fuzzy hunk' + JOINT_LABEL_ELLIPSIS);
        expect(fitJointLabelForNode('Applies cleanly?', 120, 12, 80)).toBe('Applies cleanl' + JOINT_LABEL_ELLIPSIS);
    });

    it.each(['light', 'dark'] as const)('the sweep spec renders every label whole (%s)', (theme) => {
        for (const el of SWEEP_SPEC.elements) {
            const { label } = renderElement(el, theme);
            expect(label.length).toBeGreaterThan(0);
            expect(label.endsWith(JOINT_LABEL_ELLIPSIS)).toBe(false);
            expect(label.includes(JOINT_LABEL_ELLIPSIS)).toBe(false);
            expect(label.replace(/\n/g, ' ')).toBe(el.label);
        }
    });

    const LABELS = [
        'A', 'git apply', 'Applies cleanly?',
        'Validate the incoming request against the published schema',
        'ingest-service-00-region-us-west-2-shard-0',          // one long token
        'supercalifragilisticexpialidocious_identifier_name',  // longer than any line
    ];
    const TYPES = Object.keys(JOINT_AUTO_SIZE_SHAPES).concat(['not-a-registered-type']);

    it('no label rendered from a spec without explicit sizes ends in an ellipsis', () => {
        for (const type of TYPES) {
            for (const text of LABELS) {
                const { label } = renderElement({ id: 'x', type, label: text });
                expect({ type, text, label, ell: label.includes(JOINT_LABEL_ELLIPSIS) })
                    .toEqual({ type, text, label, ell: false });
                expect(squash(label)).toBe(squash(text));
            }
        }
    });

    it('bounds the width: a long label wraps instead of widening without limit', () => {
        const long = 'Validate the incoming request against the published schema';
        const { size, label } = renderElement({ id: 'x', type: 'process', label: long });
        expect(label.split('\n').length).toBeGreaterThan(1);
        expect(size.width).toBeLessThanOrEqual(200 + 20);
        expect(size.height).toBeGreaterThan(60);
    });

    it('gives a diamond room for its text inside the rhombus', () => {
        const auto = autoSizeJointElement('decision', 'Applies cleanly?')!;
        const lines = auto.text.split('\n');
        expect(lines).toEqual(['Applies', 'cleanly?']);
        const fs12 = JOINT_AUTO_SIZE_SHAPES.decision.fontSize;
        const tw = Math.max(...lines.map(l => l.length)) * fs12 * JOINT_GLYPH_ADVANCE_EM + 12;
        const th = lines.length * fs12 * JOINT_LABEL_LINE_HEIGHT_EM;
        // A centred tw x th box fits in a W x H rhombus when tw/W + th/H <= 1.
        expect(tw / auto.size.width + th / auto.size.height).toBeLessThanOrEqual(1);
    });

    it('keeps the creator default size when the label already fits (process 140x60)', () => {
        expect(renderElement({ id: 'a', type: 'process', label: 'git apply' }).size)
            .toEqual({ width: 140, height: 60 });
    });

    it('leaves an explicit size alone, including its D-146 truncation', () => {
        const el = { id: 'x', type: 'rect', label: 'Fuzzy hunk match', size: { width: 120, height: 80 } };
        const { size, label } = renderElement(el);
        expect(size).toEqual({ width: 120, height: 80 });
        expect(label.endsWith(JOINT_LABEL_ELLIPSIS)).toBe(true);
    });

    it('leaves shapes outside the auto-sized families at the historical 120x80', () => {
        expect(prepareJointElementForCreation({ id: 'db', label: 'Orders DB' }, 'cylinder').size)
            .toEqual({ width: 120, height: 80 });
    });

    it('the render loop creates elements through prepareJointElementForCreation', () => {
        const src = fs.readFileSync(path.join(__dirname, '..', 'jointPlugin.ts'), 'utf8');
        const at = src.indexOf('const elementWithDefaults');
        expect(at).toBeGreaterThan(0);
        const block = src.slice(at, src.indexOf(';', at) + 1);
        expect(block).toContain('prepareJointElementForCreation(');
        expect(block).not.toMatch(/size:\s*elementSpec\.size\s*\|\|/);
    });
});
