/**
 * @jest-environment jsdom
 *
 * Edge paths must not be taken for a label's enclosing container.
 *
 * DrawIOEnhancer.fixAllForeignObjects has a fallback for labels whose backing
 * shape is not a sibling of the foreignObject (in maxGraph output that is every
 * vertex label). It looks for an "enclosing container" among every `rect, path`
 * with fill="none" or a dash pattern whose screen box is at least 100x100 and
 * overlaps the label, then pulls the label's margin-left back so it ends inside
 * that box. An edge is also a fill="none" path, so an elbow edge that ends at a
 * box was chosen as that box's container and the label was pulled out of it.
 *
 * Observed on a three-lane flow (lanes filled, so not candidates themselves):
 * the "Fix" label left its box (margin-left 416 -> 358.39) and two lane titles
 * went to margin-left 0. The numbers below are the ones from that render.
 *
 * maxGraph marks edge line paths pointer-events="stroke" (PolylineShape) and
 * vertex shapes pointer-events="all", which is what tells them apart.
 */
import { DrawIOEnhancer } from '../drawioEnhancer';

const SVG_NS = 'http://www.w3.org/2000/svg';

type Box = { x: number; y: number; width: number; height: number };

const withRect = <T extends Element>(el: T, b: Box): T => {
    (el as any).getBoundingClientRect = () => ({
        ...b, left: b.x, top: b.y, right: b.x + b.width, bottom: b.y + b.height,
        toJSON: () => b,
    });
    return el;
};

const svgEl = (name: string, attrs: Record<string, string>): SVGElement => {
    const el = document.createElementNS(SVG_NS, name) as SVGElement;
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
    return el;
};

/** A vertex label as maxGraph emits it: <g><g scale><foreignObject><div/></foreignObject></g></g>. */
const addLabel = (svg: SVGSVGElement, scale: number, marginLeft: number, box: Box): HTMLDivElement => {
    const outer = svgEl('g', {});
    const scaled = svgEl('g', { transform: `scale(${scale})` });
    const fo = svgEl('foreignObject', { width: '100', height: '30' });
    const div = document.createElement('div');
    div.setAttribute('style',
        `display: flex; width: 98px; height: 1px; padding-top: 236px; margin-left: ${marginLeft}px;`);
    div.appendChild(document.createElement('div'));
    fo.appendChild(div);
    scaled.appendChild(fo);
    outer.appendChild(scaled);
    svg.appendChild(outer);
    return withRect(div, box);
};

const marginLeftOf = (div: HTMLDivElement): number => {
    const m = (div.getAttribute('style') || '').match(/margin-left:\s*(-?[\d.]+)px/);
    return m ? parseFloat(m[1]) : NaN;
};

const makeSvg = (): SVGSVGElement => {
    document.body.innerHTML = '';
    const svg = document.createElementNS(SVG_NS, 'svg') as SVGSVGElement;
    document.body.appendChild(svg);
    return svg;
};

// The Triage -> Fix elbow edge from the render: a fill="none" path, 162x117 px.
const EDGE_BOX: Box = { x: 675.5, y: 263.3, width: 162, height: 116.9 };
const edgePath = (extra: Record<string, string> = {}) => withRect(
    svgEl('path', {
        d: 'M 675 262.8 L 819 262.8 Q 837 262.8 837 280.8 L 837 379.71',
        fill: 'none', stroke: '#6482b9', 'pointer-events': 'stroke', ...extra,
    }),
    EDGE_BOX,
);

// The "Fix" label: scale 1.8, margin-left 416 -> screen x 748.8, 98px wide.
const FIX_LABEL_BOX: Box = { x: 748.8, y: 0, width: 176.4, height: 426.6 };

describe('fixAllForeignObjects — container fallback ignores edge paths', () => {
    it('still clamps a label that overshoots a real unfilled container (the path runs)', () => {
        const svg = makeSvg();
        svg.appendChild(withRect(
            svgEl('rect', { fill: 'none', stroke: '#b85450', 'stroke-dasharray': '3 3', 'pointer-events': 'all' }),
            { x: 100, y: 0, width: 400, height: 300 },
        ));
        const label = addLabel(svg, 1, 200, { x: 300, y: 0, width: 300, height: 40 });

        DrawIOEnhancer.fixAllForeignObjects(svg, undefined, { explicitLayout: true });

        // overshoot = 600 - 500 = 100 -> reduction (100 + 16) / 1
        expect(marginLeftOf(label)).toBeCloseTo(84, 5);
    });

    it('leaves a box label alone when the only overlapping unfilled path is an edge', () => {
        const svg = makeSvg();
        svg.appendChild(edgePath());
        const label = addLabel(svg, 1.8, 416, FIX_LABEL_BOX);

        DrawIOEnhancer.fixAllForeignObjects(svg, undefined, { explicitLayout: true });

        expect(marginLeftOf(label)).toBe(416);
    });

    it('prefers the real container over a dashed edge crossing the label', () => {
        const svg = makeSvg();
        // Lane outline that fully contains the label.
        svg.appendChild(withRect(
            svgEl('rect', { fill: 'none', stroke: '#6482b9', 'pointer-events': 'all' }),
            { x: 153, y: 343.8, width: 936, height: 162 },
        ));
        svg.appendChild(edgePath({ 'stroke-dasharray': '6 6' }));
        const label = addLabel(svg, 1.8, 416, FIX_LABEL_BOX);

        DrawIOEnhancer.fixAllForeignObjects(svg, undefined, { explicitLayout: true });

        expect(marginLeftOf(label)).toBe(416);
    });
});
