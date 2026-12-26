/**
 * Corner-turning layout for long mermaid flowcharts.
 *
 * A layered layout has one rank per step, so a long flow is a strip in either
 * direction: a 20-node decision flowchart rendered 660 x 3400 px top-down and
 * 3800 x 545 px left-to-right.  ELK can cut the rank sequence into rows
 * (`elk.layered.wrapping.strategy`), but Mermaid does not expose the option.
 *
 * `wrapIfExtreme` looks at a flowchart's first render.  When it is a long
 * strip, the flowchart is rendered again left-to-right under a layout
 * registered here, which is Mermaid's own ELK renderer called with the
 * wrapping options.  The second render is used only when its shape is closer
 * to the target; any failure keeps the first render.
 */

/** Name of the layout registered with mermaid; selected by an init directive. */
export const WRAP_LAYOUT = 'ziya-elk-wrap';

/** A render is a strip when its long side reaches this many px ... */
const MIN_LONG_SIDE = 1400;
/** ... and its width / height is outside this range. */
const MIN_ASPECT = 0.5;
const MAX_ASPECT = 3;
/** Width / height the wrapped layout aims for. */
const TARGET_ASPECT = 2;

const WRAP_ROOT_LAYOUT_OPTIONS: Record<string, unknown> = {
    'elk.layered.wrapping.strategy': 'MULTI_EDGE',
    'elk.aspectRatio': String(TARGET_ASPECT),
};

type ElkRender = (data: any, svg: any, helpers: any, options?: any) => Promise<void>;
export type ElkLoader = () => Promise<ElkRender | null>;

interface MermaidLike {
    render: (id: string, definition: string) => Promise<{ svg: string }>;
    registerLayoutLoaders?: (loaders: any[]) => void;
}

/**
 * Mermaid's ELK renderer.  Mermaid registers it under `elk` but exports no
 * handle to it, so it is imported from the file Mermaid itself loads it from
 * (the same module instance, not a second copy).  The file name carries a
 * build hash and a bundler cannot resolve it by pattern (the package's
 * `exports` map does not resolve directories), so the name is spelled out:
 * after a Mermaid upgrade, mermaidWrapLayout.test.ts says what to change it
 * to.  Null when it cannot be loaded; the caller then keeps the first render.
 */
const loadMermaidElk: ElkLoader = async () => {
    try {
        // @ts-ignore -- an internal chunk; it ships no type declarations
        const mod: any = await import('mermaid/dist/chunks/mermaid.core/elk-QONTBCTQ.mjs');
        return typeof mod?.render === 'function' ? mod.render : null;
    } catch {
        return null;
    }
};

let registered = false;

export function resetWrapLayoutForTests(): void {
    registered = false;
}

/** Width and height of the root element's viewBox; null when it has none usable. */
export function svgViewBoxSize(svg: string): { width: number; height: number } | null {
    const root = /<svg\b[^>]*>/i.exec(svg || '');
    const vb = root && /\bviewBox\s*=\s*["']([^"']+)["']/i.exec(root[0]);
    if (!vb) return null;
    const parts = vb[1].trim().split(/[\s,]+/).map(Number);
    if (parts.length !== 4 || parts.some(n => !Number.isFinite(n))) return null;
    const [, , width, height] = parts;
    return width > 0 && height > 0 ? { width, height } : null;
}

export function isExtremeAspect(width: number, height: number): boolean {
    if (!(width > 0) || !(height > 0)) return false;
    if (Math.max(width, height) < MIN_LONG_SIDE) return false;
    const aspect = width / height;
    return aspect < MIN_ASPECT || aspect > MAX_ASPECT;
}

const HEADER_RE = /^(\s*)(flowchart|graph)(?:[ \t]+(TD|TB|LR|RL|BT))?[ \t]*;?[ \t]*$/;

/**
 * The definition redrawn left-to-right under the wrap layout, or null when
 * it is left as drawn: not a flowchart, a direction the author chose against
 * the reading order (RL, BT), subgraphs (rows would cut through them), or a
 * layout or frontmatter config the author set.
 */
export function wrapDefinition(definition: string, diagramType: string): string | null {
    if (diagramType !== 'flowchart' && diagramType !== 'graph') return null;
    if (/^\s*---\s*$/m.test(definition.split('\n').find(l => l.trim() !== '') ?? '')) return null;
    if (/%%\{\s*init\s*:[\s\S]*?["']?layout["']?\s*:/i.test(definition)) return null;
    if (/^\s*subgraph\b/m.test(definition)) return null;

    const lines = definition.split('\n');
    const at = lines.findIndex(l => l.trim() !== '' && !l.trim().startsWith('%%'));
    if (at === -1) return null;
    const header = HEADER_RE.exec(lines[at]);
    if (!header) return null;
    const direction = header[3];
    if (direction === 'RL' || direction === 'BT') return null;

    lines[at] = `${header[1]}${header[2]} LR`;
    return `%%{init: {"layout": "${WRAP_LAYOUT}"}}%%\n${lines.join('\n')}`;
}

async function ensureRegistered(mermaid: MermaidLike, loadElk: ElkLoader): Promise<boolean> {
    if (registered) return true;
    if (typeof mermaid.registerLayoutLoaders !== 'function') return false;
    const elkRender = await loadElk();
    if (!elkRender) return false;
    mermaid.registerLayoutLoaders([{
        name: WRAP_LAYOUT,
        algorithm: 'elk.layered',
        loader: async () => ({
            render: (data: any, svg: any, helpers: any, options?: any) => elkRender(data, svg, helpers, {
                ...options,
                rootLayoutOptions: { ...options?.rootLayoutOptions, ...WRAP_ROOT_LAYOUT_OPTIONS },
            }),
        }),
    }]);
    registered = true;
    return true;
}

/** Distance of a shape from the target, in doublings of width / height. */
function offTarget(size: { width: number; height: number }): number {
    return Math.abs(Math.log(size.width / size.height / TARGET_ASPECT));
}

/**
 * `svg` (the first render of `definition`), or a wrapped render of it when
 * `svg` is a long strip and the wrapped one is closer to the target shape.
 * Never throws.
 */
export async function wrapIfExtreme(
    mermaid: MermaidLike,
    id: string,
    definition: string,
    diagramType: string,
    svg: string,
    loadElk: ElkLoader = loadMermaidElk,
): Promise<string> {
    const wrapId = `${id}-wrap`;
    try {
        const first = svgViewBoxSize(svg);
        if (!first || !isExtremeAspect(first.width, first.height)) return svg;
        const wrapped = wrapDefinition(definition, diagramType);
        if (!wrapped) return svg;
        if (!(await ensureRegistered(mermaid, loadElk))) return svg;

        const result = await mermaid.render(wrapId, wrapped);
        const out = result?.svg;
        const second = typeof out === 'string' ? svgViewBoxSize(out) : null;
        if (!second || offTarget(second) >= offTarget(first)) return svg;
        console.log(
            `🔁 MERMAID-WRAP: ${Math.round(first.width)}x${Math.round(first.height)} strip redrawn in rows ` +
            `as ${Math.round(second.width)}x${Math.round(second.height)}`);
        return out;
    } catch (e) {
        console.warn('🔁 MERMAID-WRAP: wrapped render failed; keeping the first render', e);
        // A failed mermaid.render can leave its scratch element behind.
        if (typeof document !== 'undefined') {
            document.getElementById(`d${wrapId}`)?.remove();
            document.getElementById(wrapId)?.remove();
        }
        return svg;
    }
}
