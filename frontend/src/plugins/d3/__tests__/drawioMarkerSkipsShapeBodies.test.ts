/**
 * cylinder3 / note drew only their foreground stroke (top arc / fold), body missing.
 *
 * ROOT CAUSE: `scaleDownArrowMarkers` treats any filled <path> whose parent <g> also holds
 * an unfilled path as an edge arrowhead. maxGraph's CylinderShape (registered as
 * `cylinder3`) and the custom NoteShape paint exactly that inside the VERTEX group: a
 * filled body path plus an unfilled foreground path (cylinder front arc, note fold).
 * The body's ~140px bbox is far above the 12px cap, so it was scaled by ~0.04 about its
 * own centre — shrunk to a dot hidden under the label. Observed in the live renderer:
 * `<path fill="#f8cecc" ... transform="... scale(0.004) ...">` on the cylinder body.
 *
 * FIX: a filled path whose bbox encloses every unfilled sibling is a shape body, not a
 * marker (an arrowhead sits at the end of its line and never encloses it). Such paths
 * are skipped. A sibling whose bbox cannot be measured counts as not enclosed, so the
 * pre-existing marker behaviour is unchanged.
 *
 * DIRECTION: the cylinder/note assertions fail on the unpatched enhancer (the body gets
 * a scale() transform); the edge assertion proves the scaler still ran in the same SVG.
 *
 * @jest-environment jsdom
 */

import { DrawIOEnhancer } from '../drawioEnhancer';

const SVG_NS = 'http://www.w3.org/2000/svg';
type Box = { x: number; y: number; width: number; height: number };

function path(fill: string, box: Box | null): SVGPathElement {
    const p = document.createElementNS(SVG_NS, 'path') as SVGPathElement;
    p.setAttribute('fill', fill);
    p.setAttribute('d', 'M0,0');
    if (box) (p as any).getBBox = () => box;
    return p;
}

function group(svg: SVGSVGElement, ...children: Element[]): SVGGElement {
    const g = document.createElementNS(SVG_NS, 'g') as SVGGElement;
    children.forEach((c) => g.appendChild(c));
    svg.appendChild(g);
    return g;
}

/** Geometry taken from the live cylinder3 render (140x80 vertex, size 12). */
function buildDiagram() {
    const svg = document.createElementNS(SVG_NS, 'svg') as SVGSVGElement;
    // Vertex: cylinder3 — filled body + unfilled front arc inside it.
    const cylBody = path('#f8cecc', { x: 0, y: -4, width: 140, height: 88 });
    const cylArc = path('none', { x: 0, y: 12, width: 140, height: 12 });
    group(svg, cylBody, cylArc);
    // Vertex: note — filled body + unfilled fold in the top-right corner.
    const noteBody = path('#f8cecc', { x: 200, y: 0, width: 140, height: 80 });
    const noteFold = path('none', { x: 320, y: 0, width: 20, height: 20 });
    group(svg, noteBody, noteFold);
    // Edge: hidden hit-path + visible line + oversized (20px) arrowhead at its end.
    const hit = path('none', { x: 400, y: 50, width: 200, height: 1 });
    const line = path('none', { x: 400, y: 50, width: 200, height: 1 });
    const marker = path('#6482b9', { x: 590, y: 40, width: 20, height: 20 });
    group(svg, hit, line, marker);
    return { svg, cylBody, cylArc, noteBody, noteFold, marker };
}

describe('scaleDownArrowMarkers leaves vertex shape bodies alone', () => {
    it('does not shrink the cylinder3 body (its front arc lies inside it)', () => {
        const d = buildDiagram();
        DrawIOEnhancer.scaleDownArrowMarkers(d.svg, 12, 4, 1);
        expect(d.cylBody.getAttribute('transform')).toBeNull();
        expect(d.cylArc.getAttribute('transform')).toBeNull();
    });

    it('does not shrink the note body (its fold lies inside it)', () => {
        const d = buildDiagram();
        DrawIOEnhancer.scaleDownArrowMarkers(d.svg, 12, 4, 1);
        expect(d.noteBody.getAttribute('transform')).toBeNull();
    });

    it('still normalises the real edge arrowhead in the same SVG', () => {
        const d = buildDiagram();
        DrawIOEnhancer.scaleDownArrowMarkers(d.svg, 12, 4, 1);
        const m = (d.marker.getAttribute('transform') || '').match(/scale\(([\d.]+)\)/);
        expect(m).not.toBeNull();
        expect(20 * parseFloat(m![1])).toBeCloseTo(12, 2);
    });

    it('a sibling that cannot be measured does not exempt the marker', () => {
        const svg = document.createElementNS(SVG_NS, 'svg') as SVGSVGElement;
        const line = path('none', null); // jsdom: no getBBox
        const marker = path('#333', { x: 0, y: 0, width: 20, height: 20 });
        group(svg, line, marker);
        DrawIOEnhancer.scaleDownArrowMarkers(svg, 12, 4, 1);
        expect(marker.getAttribute('transform')).toMatch(/scale\(/);
    });
});
