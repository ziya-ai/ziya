/**
 * Corner-turning layout for long mermaid flowcharts (mermaidWrapLayout.ts).
 *
 * Regression for a 20-node decision flowchart that rendered 660 x 3400 px
 * top-down and 3800 x 545 px left-to-right: a layered layout has one rank per
 * step, so a long flow is a strip either way.  The module re-renders an
 * extreme flowchart with ELK's row wrapping switched on.
 *
 * The seams asserted here: the registered layout hands the wrapping options
 * to the ELK renderer (not just "a layout was registered"), the wrapped
 * definition actually selects that layout, and the plugin calls the module.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    WRAP_LAYOUT,
    svgViewBoxSize,
    isExtremeAspect,
    wrapDefinition,
    wrapIfExtreme,
    resetWrapLayoutForTests,
} from '../mermaidWrapLayout';

const svgOf = (w: number, h: number) =>
    `<svg xmlns="http://www.w3.org/2000/svg" class="flowchart" viewBox="4 4 ${w} ${h}"><g></g></svg>`;

const TALL = svgOf(660, 3400);
const WIDE = svgOf(3800, 545);
const WRAPPED = svgOf(1988, 1303);

const DEEP = 'flowchart TD\n    A["a"] --> B{"b?"}\n    B -- yes --> C\n    B -- no --> D';

describe('svgViewBoxSize', () => {
    it('reads width and height from the root viewBox', () => {
        expect(svgViewBoxSize(TALL)).toEqual({ width: 660, height: 3400 });
    });
    it('returns null without a usable viewBox', () => {
        expect(svgViewBoxSize('<svg></svg>')).toBeNull();
        expect(svgViewBoxSize('<svg viewBox="0 0 0 10"></svg>')).toBeNull();
    });
});

describe('isExtremeAspect', () => {
    it.each([
        [660, 3400, true],    // the reported tall strip
        [3800, 545, true],    // the same graph left-to-right
        [456, 561, false],    // small diagram
        [2000, 1000, false],  // large but well proportioned
        [300, 1200, false],   // thin, but short enough to read
    ])('%i x %i -> %s', (w, h, expected) => {
        expect(isExtremeAspect(w, h)).toBe(expected);
    });
});

describe('wrapDefinition', () => {
    it('redraws a top-down flowchart left-to-right under the wrap layout', () => {
        const out = wrapDefinition(DEEP, 'flowchart')!;
        expect(out).toContain(`"layout": "${WRAP_LAYOUT}"`);
        expect(out).toContain('flowchart LR\n');
        expect(out).not.toContain('flowchart TD');
        // The body is untouched.
        expect(out).toContain('    B -- no --> D');
    });

    it.each([
        ['flowchart LR\n  A --> B', 'flowchart'],
        ['graph TB\n  A --> B', 'graph'],
        ['flowchart\n  A --> B', 'flowchart'],
    ])('accepts %j', (def, type) => {
        const out = wrapDefinition(def, type)!;
        expect(out).toMatch(/^(flowchart|graph) LR$/m);
    });

    it.each([
        ['right-to-left', 'flowchart RL\n  A --> B', 'flowchart'],
        ['bottom-up', 'flowchart BT\n  A --> B', 'flowchart'],
        ['subgraphs', 'flowchart TD\n  subgraph S\n    A --> B\n  end', 'flowchart'],
        ['an author-pinned layout', '%%{init: {"layout": "dagre"}}%%\nflowchart TD\n  A --> B', 'flowchart'],
        ['frontmatter config', '---\nconfig:\n  layout: dagre\n---\nflowchart TD\n  A --> B', 'flowchart'],
        ['another diagram type', 'sequenceDiagram\n  A->>B: hi', 'sequencediagram'],
    ])('leaves %s alone', (_label, def, type) => {
        expect(wrapDefinition(def, type)).toBeNull();
    });
});

describe('wrapIfExtreme', () => {
    let registerLayoutLoaders: jest.Mock;
    let render: jest.Mock;
    let elkRender: jest.Mock;
    let mermaid: any;
    const loadElk = () => Promise.resolve(elkRender as any);

    beforeEach(() => {
        resetWrapLayoutForTests();
        jest.spyOn(console, 'log').mockImplementation(() => {});
        jest.spyOn(console, 'warn').mockImplementation(() => {});
        registerLayoutLoaders = jest.fn();
        render = jest.fn(async () => ({ svg: WRAPPED }));
        elkRender = jest.fn(async () => undefined);
        mermaid = { registerLayoutLoaders, render };
    });

    it('re-renders an extreme flowchart with the wrap layout and returns that render', async () => {
        const out = await wrapIfExtreme(mermaid, 'm1', DEEP, 'flowchart', TALL, loadElk);
        expect(out).toBe(WRAPPED);
        expect(render).toHaveBeenCalledTimes(1);
        const [id, def] = render.mock.calls[0];
        expect(id).toBe('m1-wrap');
        expect(def).toContain(WRAP_LAYOUT);
        expect(def).toContain('flowchart LR');
    });

    it('also wraps a strip that is too wide', async () => {
        expect(await wrapIfExtreme(mermaid, 'm2', DEEP.replace('TD', 'LR'), 'flowchart', WIDE, loadElk)).toBe(WRAPPED);
    });

    it('the registered layout passes the wrapping options to the ELK renderer', async () => {
        await wrapIfExtreme(mermaid, 'm3', DEEP, 'flowchart', TALL, loadElk);
        expect(registerLayoutLoaders).toHaveBeenCalledTimes(1);
        const [loader] = registerLayoutLoaders.mock.calls[0][0];
        expect(loader.name).toBe(WRAP_LAYOUT);
        const renderer = await loader.loader();
        await renderer.render('data', 'svg', 'helpers', { algorithm: 'elk.layered' });
        expect(elkRender).toHaveBeenCalledTimes(1);
        const options = elkRender.mock.calls[0][3];
        expect(options.algorithm).toBe('elk.layered');
        expect(options.rootLayoutOptions['elk.layered.wrapping.strategy']).toBe('MULTI_EDGE');
        expect(Number(options.rootLayoutOptions['elk.aspectRatio'])).toBeGreaterThan(1);
    });

    it('registers the layout once across renders', async () => {
        await wrapIfExtreme(mermaid, 'a', DEEP, 'flowchart', TALL, loadElk);
        await wrapIfExtreme(mermaid, 'b', DEEP, 'flowchart', TALL, loadElk);
        expect(registerLayoutLoaders).toHaveBeenCalledTimes(1);
        expect(render).toHaveBeenCalledTimes(2);
    });

    it('does nothing for a diagram that is not extreme', async () => {
        const first = svgOf(900, 700);
        expect(await wrapIfExtreme(mermaid, 'm4', DEEP, 'flowchart', first, loadElk)).toBe(first);
        expect(render).not.toHaveBeenCalled();
        expect(registerLayoutLoaders).not.toHaveBeenCalled();
    });

    it('keeps the first render when the wrapped one is no closer to the target shape', async () => {
        render.mockImplementation(async () => ({ svg: svgOf(500, 4000) }));
        expect(await wrapIfExtreme(mermaid, 'm5', DEEP, 'flowchart', TALL, loadElk)).toBe(TALL);
        // Positive control: the wrapped render was attempted.
        expect(render).toHaveBeenCalledTimes(1);
    });

    it('keeps the first render when the wrapped render throws', async () => {
        render.mockImplementation(async () => { throw new Error('boom'); });
        expect(await wrapIfExtreme(mermaid, 'm6', DEEP, 'flowchart', TALL, loadElk)).toBe(TALL);
        expect(render).toHaveBeenCalledTimes(1);
    });

    it('keeps the first render when the ELK renderer cannot be loaded', async () => {
        const out = await wrapIfExtreme(mermaid, 'm7', DEEP, 'flowchart', TALL, () => Promise.resolve(null));
        expect(out).toBe(TALL);
        expect(registerLayoutLoaders).not.toHaveBeenCalled();
        expect(render).not.toHaveBeenCalled();
    });

    it('keeps the first render on a mermaid without registerLayoutLoaders', async () => {
        expect(await wrapIfExtreme({ render }, 'm8', DEEP, 'flowchart', TALL, loadElk)).toBe(TALL);
        expect(render).not.toHaveBeenCalled();
    });

    it('does not wrap a flowchart with subgraphs', async () => {
        const def = 'flowchart TD\n  subgraph S\n    A --> B\n  end';
        expect(await wrapIfExtreme(mermaid, 'm9', def, 'flowchart', TALL, loadElk)).toBe(TALL);
        expect(render).not.toHaveBeenCalled();
    });
});

describe('plugin wiring', () => {
    it('renderSingleDiagram passes its render through wrapIfExtreme', () => {
        const src = fs.readFileSync(path.join(__dirname, '..', 'mermaidPlugin.ts'), 'utf8');
        expect(src).toMatch(/import \{[^}]*\bwrapIfExtreme\b[^}]*\} from '\.\/mermaidWrapLayout'/);
        expect(src).toMatch(/svg = await wrapIfExtreme\(mermaid, mermaidId, rawDefinition, diagramType, svg\)/);
    });
});

describe('the ELK renderer the module loads', () => {
    // wrapIfExtreme's default loader imports Mermaid's ELK chunk by its
    // hashed file name.  A Mermaid upgrade renames it, and the import would
    // then fail (in the bundle: at build time).
    const src = fs.readFileSync(path.join(__dirname, '..', 'mermaidWrapLayout.ts'), 'utf8');
    const chunkDir = path.join(__dirname, '..', '..', '..', '..', 'node_modules', 'mermaid', 'dist', 'chunks', 'mermaid.core');

    it('is the one elk chunk the installed mermaid ships', () => {
        const imported = /import\([^)]*'mermaid\/dist\/chunks\/mermaid\.core\/(elk-[\w-]+\.mjs)'\)/.exec(src);
        expect(imported).not.toBeNull();
        const shipped = fs.readdirSync(chunkDir).filter(f => /^elk-[\w-]+\.mjs$/.test(f));
        // On failure: set the import in mermaidWrapLayout.ts to the shipped name.
        expect(shipped).toEqual([imported![1]]);
    });

    it('exports render and forwards rootLayoutOptions to the root graph', () => {
        const chunk = fs.readFileSync(path.join(chunkDir, /(elk-[\w-]+\.mjs)/.exec(src)![1]), 'utf8');
        expect(chunk).toMatch(/export \{\s*render\s*\}/);
        expect(chunk).toMatch(/rootLayoutOptions:\s*context\.options\?\.rootLayoutOptions/);
        expect(chunk).toMatch(/Object\.assign\(graph\.layoutOptions,\s*rootLayoutOptions\)/);
    });
});
