/**
 * @jest-environment jsdom
 *
 * A mermaid edge label paints its own background: in htmlLabels mode the
 * label is div.labelBkg > span.edgeLabel > p, and mermaid's flowchart CSS gives
 * the span and the <p> `background-color: edgeLabelBackground` (#4c566a in
 * Ziya's dark palette).  That is the surface the text sits on.
 *
 * findElementBackground's foreignObject strategy ignored it and searched SVG
 * shapes instead.  With layout it only accepts a shape under the label's
 * centre, so it fell through to the label's own CSS background and the text
 * stayed light.  Without layout (every rect zero: the diagram was not laid out
 * when the visibility pass ran) it took the first filled shape under g.root,
 * which is the first NODE.  When that node has a light classDef fill the edge
 * label was judged to sit on a light surface and its text was forced black,
 * on the real #4c566a background (~2.8:1).  Reported 2026-11-25: edge labels
 * white-on-grey on one machine rendered black-on-grey on another.
 */
import { enhanceSVGVisibility, findElementBackground } from '../colorUtils';

beforeEach(() => {
  jest.spyOn(console, 'log').mockImplementation(() => {});
});
afterEach(() => jest.restoreAllMocks());

// Mirrors mermaid 12 createLayoutElementGroups order: clusters, edgePaths,
// edgeLabels, nodes.  jsdom has no layout, so every bounding rect is zero.
const mount = () => {
  document.body.innerHTML =
    '<svg xmlns="http://www.w3.org/2000/svg"><g class="root">' +
    '<g class="clusters"></g>' +
    '<g class="edgePaths"><path class="flowchart-link" style="fill: none; stroke: #88c0d0" d="M0,0L100,0"></path></g>' +
    '<g class="edgeLabels"><g class="edgeLabel"><g class="label">' +
    '<foreignObject width="180" height="24"><div xmlns="http://www.w3.org/1999/xhtml" class="labelBkg" style="background-color: rgba(76, 86, 106, 0.5)">' +
    '<span class="edgeLabel" style="background-color: #4c566a">' +
    '<p id="edge" style="background-color: #4c566a; color: #eceff4">captured after the fact</p>' +
    '</span></div></foreignObject></g></g></g>' +
    '<g class="nodes">' +
    // classDef main fill:#dbe7f5 ... color:#14202e (light fill, dark text)
    '<g class="node"><rect id="nodeA" style="fill: #dbe7f5" width="180" height="54"></rect>' +
    '<g class="label"><foreignObject width="160" height="40"><div xmlns="http://www.w3.org/1999/xhtml">' +
    '<span class="nodeLabel"><p id="nodeText" style="color: #ffffff">Rack and product changes</p></span>' +
    '</div></foreignObject></g></g>' +
    '</g>' +
    '</g></svg>';
  return {
    svg: document.querySelector('svg') as unknown as SVGElement,
    edge: document.getElementById('edge')!,
    nodeText: document.getElementById('nodeText')!,
  };
};

const norm = (c: string) => c.replace(/\s/g, '').toLowerCase();

describe('edge label measured against its own background', () => {
  it('findElementBackground returns the label background, not the first node fill', () => {
    const { edge } = mount();
    const bg = norm(findElementBackground(edge, '#2e3440'));
    expect(bg).not.toBe('#dbe7f5');
    expect(['#4c566a', 'rgb(76,86,106)']).toContain(bg);
  });

  it('dark visibility pass keeps edge label text light on #4c566a without layout', () => {
    const { svg, edge, nodeText } = mount();
    enhanceSVGVisibility(svg, true, { textMinContrast: 4.5 });

    // The pass ran: the white node label on the light node fill was fixed.
    const nodeColor = norm(nodeText.style.getPropertyValue('color'));
    expect(['#ffffff', 'rgb(255,255,255)']).not.toContain(nodeColor);

    // The edge label kept (or was given) light text, not black.
    const edgeColor = norm(edge.style.getPropertyValue('color'));
    expect(['#000000', 'rgb(0,0,0)', 'black', '#1a1a1a', '#333333']).not.toContain(edgeColor);
  });

  it('a label with no background of its own still uses the shape behind it', () => {
    const { nodeText } = mount();
    expect(norm(findElementBackground(nodeText, '#2e3440'))).toMatch(/^(#dbe7f5|rgb\(219,231,245\))$/);
  });
});
