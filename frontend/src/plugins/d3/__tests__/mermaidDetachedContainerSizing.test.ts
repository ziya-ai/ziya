/**
 * @jest-environment jsdom
 *
 * Seam: D3Renderer hands every plugin a DETACHED tempContainer and attaches it
 * to the live container only after plugin.render() resolves
 * (components/D3Renderer.tsx, `container.appendChild(tempContainer)`).
 *
 * The mermaid plugin used to await waitUntilConnected(svg) inside render().
 * That could never succeed -- attachment waits on render() returning -- so it
 * ran out its 30 frames on every render ("MERMAID-ATTACH: container was
 * detached; attached=false") and then measured a detached SVG. In a browser a
 * detached node has no layout and no computed styles, so the "synchronous"
 * effective-font sizing (D-287) found no text and did nothing; only its 500ms
 * timer sized the diagram. The headless capture page flips to 'complete' at
 * the same 500ms, so warm renders were captured unsized and the capture fit
 * collapsed them to a ~264px thumbnail.
 *
 * jsdom computes inline styles even for detached nodes, so "was the SVG
 * sized" alone would pass on the broken tree. The assertions are therefore on
 * the connection: every font measurement made during render() must be on a
 * connected node inside a host at the live container width, and the host must
 * be gone once D3Renderer moves the container to the page.
 *
 * The existing mermaid tests (G-4c0db1, mermaidLayoutByType) all attach their
 * container to <body> before calling the plugin, which is why this seam was
 * never exercised.
 */
import { mermaidPlugin, parkInMeasureHost } from '../mermaidPlugin';
import { UI_ZOOM_MEASURE_HOST_CLASS } from '../../../utils/uiScale';

const SVG =
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="-50 -30 850 547" width="100%" style="max-width: 850px;">'
    + '<text class="actor" style="font-size:16px">Browser</text>'
    + '<text class="messageText" style="font-size:16px">POST /chat (SSE)</text>'
    + '<!--' + ' '.repeat(120) + '--></svg>';

const initialize = jest.fn();
const render = jest.fn();

beforeAll(() => {
    (window as any).mermaid = { initialize, render };
    (window as any).__mermaidLoaded = true;
    jest.spyOn(console, 'log').mockImplementation(() => {});
    jest.spyOn(console, 'info').mockImplementation(() => {});
    jest.spyOn(console, 'warn').mockImplementation(() => {});
    jest.spyOn(console, 'error').mockImplementation(() => {});
});

beforeEach(() => {
    // CRA resetMocks clears implementations between tests.
    render.mockImplementation(async () => ({ svg: SVG }));
    document.body.innerHTML = '';
});

type Measure = { connected: boolean; hostWidth: string | null };

function spyTextMeasurements(): { measures: Measure[]; restore: () => void } {
    const measures: Measure[] = [];
    const orig = window.getComputedStyle.bind(window);
    const spy = jest.spyOn(window, 'getComputedStyle').mockImplementation((el: Element, pseudo?: string | null) => {
        if (el.tagName === 'text' && el.closest('svg')) {
            const host = el.closest(`.${UI_ZOOM_MEASURE_HOST_CLASS}`) as HTMLElement | null;
            measures.push({ connected: el.isConnected, hostWidth: host ? host.style.width : null });
        }
        return orig(el, pseudo as any);
    });
    return { measures, restore: () => spy.mockRestore() };
}

describe('mermaid render into a detached container (the D3Renderer contract)', () => {
    it('measures text on a connected node at the live width, before render() resolves', async () => {
        const temp = document.createElement('div'); // D3Renderer's tempContainer: detached
        const { measures, restore } = spyTextMeasurements();
        try {
            await mermaidPlugin.render(temp, {}, {
                type: 'mermaid',
                definition: 'sequenceDiagram\n    U->>S: POST /chat (SSE)',
                isMarkdownBlockClosed: true,
                containerWidth: 900,
            } as any, false);
        } finally {
            restore();
        }

        // Positive control: the plugin drew the diagram and measured its text.
        const svg = temp.querySelector('svg') as SVGElement | null;
        expect(svg).not.toBeNull();
        expect(measures.length).toBeGreaterThan(0);

        // The seam: no measurement was taken on a detached node, and every one
        // was taken inside the host sized to the live container.
        expect(measures.filter(m => !m.connected)).toEqual([]);
        expect(new Set(measures.map(m => m.hostWidth))).toEqual(new Set(['900px']));

        // Sized synchronously, not by the 500ms safety-net timer.
        expect(svg!.style.getPropertyValue('width')).toMatch(/^\d+(\.\d+)?px$/);
    });

    it('removes the measuring host once D3Renderer moves the container to the page', async () => {
        const temp = document.createElement('div');
        await mermaidPlugin.render(temp, {}, {
            type: 'mermaid',
            definition: 'sequenceDiagram\n    U->>S: hello',
            isMarkdownBlockClosed: true,
            containerWidth: 640,
        } as any, false);
        // While render() has returned but D3Renderer has not yet attached it,
        // the container is parked in the host.
        expect(document.querySelectorAll(`.${UI_ZOOM_MEASURE_HOST_CLASS}`).length).toBe(1);

        const live = document.createElement('div');
        document.body.appendChild(live);
        live.appendChild(temp); // what D3Renderer does after render() resolves
        await new Promise(r => setTimeout(r, 0)); // MutationObserver delivery

        expect(temp.parentElement).toBe(live);
        expect(document.querySelectorAll(`.${UI_ZOOM_MEASURE_HOST_CLASS}`).length).toBe(0);
    });

    it('does not reparent a container that is already in the document', async () => {
        const live = document.createElement('div');
        document.body.appendChild(live);
        await mermaidPlugin.render(live, {}, {
            type: 'mermaid',
            definition: 'sequenceDiagram\n    U->>S: hello',
            isMarkdownBlockClosed: true,
            containerWidth: 640,
        } as any, false);
        expect(live.parentElement).toBe(document.body);
        expect(document.querySelectorAll(`.${UI_ZOOM_MEASURE_HOST_CLASS}`).length).toBe(0);
    });
});

describe('parkInMeasureHost', () => {
    afterEach(() => jest.useRealTimers());

    it('sizes the host to the given width and attaches the element', () => {
        const el = document.createElement('div');
        const host = parkInMeasureHost(el, 777);
        expect(el.isConnected).toBe(true);
        expect(el.parentElement).toBe(host);
        expect(host.style.width).toBe('777px');
        host.remove();
    });

    it('keeps the body width when no usable width is known', () => {
        const el = document.createElement('div');
        const host = parkInMeasureHost(el, 0);
        expect(host.style.width).toBe('');
        host.remove();
    });

    it('releases the host and the element if nobody ever moves it out', () => {
        jest.useFakeTimers();
        const el = document.createElement('div');
        parkInMeasureHost(el, 500);
        expect(el.isConnected).toBe(true);
        jest.advanceTimersByTime(10_000);
        expect(el.isConnected).toBe(false);
        expect(document.querySelectorAll(`.${UI_ZOOM_MEASURE_HOST_CLASS}`).length).toBe(0);
    });
});
