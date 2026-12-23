/**
 * @jest-environment jsdom
 *
 * Drag-out of rendered markdown tables: attachTableDrag must make the handle
 * a drag source and, at dragstart, publish the table three ways — a PNG (or
 * SVG before rasterization finishes) via DownloadURL, the styled <table> as
 * text/html, and the markdown source as text/plain.
 */

import { attachTableDrag, serializeTableForImage, tableToTsv, isPointOverText, TABLE_IMAGE_PADDING } from '../tableDrag';
import { resetNativeDragArm } from '../nativeDragArm';
import { applyUiZoom, UI_ZOOM_MEASURE_HOST_CLASS } from '../uiScale';

function makeTable(): { wrap: HTMLElement; table: HTMLTableElement; handle: HTMLElement } {
    const wrap = document.createElement('div');
    wrap.style.backgroundColor = 'rgb(31, 31, 31)';
    const table = document.createElement('table');
    table.innerHTML =
        '<thead><tr><th style="padding: 8px">Name</th><th style="padding: 8px">Qty</th></tr></thead>' +
        '<tbody><tr><td style="color: rgb(255, 0, 0)">apple</td><td>3</td></tr></tbody>';
    const handle = document.createElement('div');
    wrap.appendChild(table);
    wrap.appendChild(handle);
    document.body.appendChild(wrap);
    // jsdom has no layout; give the table a rendered box.
    (table as any).getBoundingClientRect = () => ({ width: 400, height: 90, top: 0, left: 0, right: 400, bottom: 90, x: 0, y: 0, toJSON() {} });
    return { wrap, table, handle };
}

function fakeDataTransfer() {
    const data: Record<string, string> = {};
    return {
        data,
        dt: { effectAllowed: 'uninitialized', setData: (k: string, v: string) => { data[k] = v; } } as unknown as DataTransfer,
    };
}

function dragStart(target: Element, dt: DataTransfer): void {
    const ev = new Event('dragstart', { bubbles: true, cancelable: true }) as any;
    ev.dataTransfer = dt;
    target.dispatchEvent(ev);
}

beforeEach(() => { jest.useFakeTimers(); document.body.innerHTML = ''; document.body.className = ''; });
afterEach(() => { jest.useRealTimers(); });

describe('serializeTableForImage', () => {
    it('wraps the styled table in a foreignObject SVG sized to the table plus padding', () => {
        const { table } = makeTable();
        const out = serializeTableForImage(table, 'rgb(31, 31, 31)')!;
        expect(out.width).toBe(400 + 2 * TABLE_IMAGE_PADDING);
        expect(out.height).toBe(90 + 2 * TABLE_IMAGE_PADDING);
        expect(out.svgString).toMatch(/^<svg xmlns="http:\/\/www\.w3\.org\/2000\/svg" width="416" height="106"><foreignObject/);
        expect(out.svgString).toContain('xmlns="http://www.w3.org/1999/xhtml"');
        // The CSSOM re-serializes the wrapper's style once the off-screen
        // measuring properties are removed, so allow either spacing.
        expect(out.svgString).toMatch(/background:\s?rgb\(31, 31, 31\)/);
        // Computed styles are inlined so the table looks the same off-page.
        // (The CSSOM may serialize the four padding longhands back into the
        // shorthand, so match either form.)
        expect(out.svgString).toMatch(/<th[^>]*padding(-top)?: 8px/);
        expect(out.svgString).toMatch(/<td[^>]*color: rgb\(255, 0, 0\)/);
        // text/html gets the table alone, also styled.
        expect(out.html).toMatch(/^<table/);
        expect(out.html).toContain('apple');
        expect(out.html).toMatch(/color: rgb\(255, 0, 0\)/);
        expect(out.html).not.toContain('<foreignObject');
    });

    it('sizes the frame to the off-screen clone when it lays out taller than the live table', () => {
        // The live table is display:block with half its collapsed border
        // outside the box; the clone has no page stylesheet and renders
        // taller. Sizing from the live box alone clipped the bottom row/line.
        const { table } = makeTable();
        const origRect = Element.prototype.getBoundingClientRect;
        Element.prototype.getBoundingClientRect = function (this: Element) {
            if (this instanceof HTMLDivElement && this.style.visibility === 'hidden') {
                return { width: 410, height: 123.4, top: 0, left: 0, right: 410, bottom: 123.4, x: 0, y: 0, toJSON() {} } as DOMRect;
            }
            return origRect.call(this);
        };
        try {
            const out = serializeTableForImage(table, '#fff')!;
            expect(out.height).toBe(124);
            // The clone is what the image draws, so its box is the frame in
            // both directions; the live box (416 wide) is not a floor.
            expect(out.width).toBe(410);
            expect(out.svgString).toMatch(/^<svg [^>]*width="410" height="124"><foreignObject width="410" height="124">/);
            // The measuring styles do not travel into the image, and the probe is gone.
            expect(out.svgString).not.toMatch(/visibility|position:\s*absolute|-100000px/);
            expect(document.body.querySelector('div[style*="-100000px"]')).toBeNull();
        } finally {
            Element.prototype.getBoundingClientRect = origRect;
        }
    });

    it('a clone that lays out shorter than the live table leaves no blank strip under it', () => {
        // The page can draw the table taller than the image does (line boxes
        // round up under body zoom; resized columns wrap more). With the live
        // box as a floor the image carried the difference as empty space:
        // 252 px for a table with resized columns in Chromium.
        const { table } = makeTable(); // live 400x90, so 416x106 with padding
        const origRect = Element.prototype.getBoundingClientRect;
        let probed = 0;
        Element.prototype.getBoundingClientRect = function (this: Element) {
            if (this instanceof HTMLDivElement && this.style.left === '-100000px') {
                probed++;
                return { width: 416, height: 96, top: 0, left: 0, right: 416, bottom: 96, x: 0, y: 0, toJSON() {} } as DOMRect;
            }
            return origRect.call(this);
        };
        try {
            const out = serializeTableForImage(table, '#fff')!;
            expect(probed).toBe(1);
            expect(out.height).toBe(96);
            expect(out.svgString).toMatch(/^<svg [^>]*width="416" height="96"><foreignObject width="416" height="96">/);
        } finally {
            Element.prototype.getBoundingClientRect = origRect;
        }
    });

    it('the image keeps the sort arrow out of flow and long code breakable; the rich-text table is not positioned', () => {
        // Both come from the page stylesheet, which the image does not have.
        const sheet = document.createElement('style');
        sheet.textContent =
            '.ztbl-th{position:relative}' +
            '.ztbl-hint{position:absolute;top:50%;right:12px;transform:translateY(-50%)}' +
            'code{word-break:break-all}';
        document.head.appendChild(sheet);
        try {
            const { table } = makeTable();
            const th = table.querySelector('th')!;
            th.classList.add('ztbl-th');
            th.insertAdjacentHTML('beforeend', '<span class="ztbl-hint ztbl-hint--on">↓</span>');
            table.querySelector('td')!.insertAdjacentHTML('beforeend', '<code>a/long/path</code>');
            const out = serializeTableForImage(table, '#fff')!;
            const arrow = out.svgString.match(/<span[^>]*ztbl-hint--on[^>]*>/)![0];
            expect(arrow).toMatch(/position: absolute/);
            expect(arrow).toMatch(/top: 50%/);
            expect(arrow).toMatch(/right: 12px/);
            expect(arrow).toMatch(/transform: translateY\(-50%\)/);
            // The arrow's containing block travels with it.
            expect(out.svgString.match(/<th[^>]*ztbl-th[^>]*>/)![0]).toMatch(/position: relative/);
            expect(out.svgString).toMatch(/<code[^>]*word-break: break-all/);
            // text/html: the arrow is still there, as inline text.
            expect(out.html).toContain('ztbl-hint--on');
            expect(out.html).not.toMatch(/position/);
            expect(out.html).toMatch(/<code[^>]*word-break: break-all/);
        } finally {
            sheet.remove();
        }
    });

    it('under the narrow-viewport body zoom the frame is sized in CSS px, not zoomed viewport px', () => {
        // getBoundingClientRect() reports viewport px. At body zoom 0.8 a
        // 500x113 CSS-px table measures 400x90, and the off-screen clone,
        // appended to the same zoomed body, measured short by the same
        // factor. The SVG frame came out 0.8x the table it holds, so the
        // image dropped into another application lost its bottom rows.
        const { table } = makeTable(); // live rect 400x90 (viewport px)
        const origRect = Element.prototype.getBoundingClientRect;
        const probes: Array<{ inHost: boolean }> = [];
        Element.prototype.getBoundingClientRect = function (this: Element) {
            if (this instanceof HTMLDivElement && this.style.left === '-100000px') {
                // The probe sits in a shadow root; closest() stops at its boundary.
                const root = this.getRootNode();
                const inHost = !!(root instanceof ShadowRoot ? root.host : this).closest(`.${UI_ZOOM_MEASURE_HOST_CLASS}`);
                probes.push({ inHost });
                // Inside the zoom-neutral host the clone measures its CSS
                // size; in the zoomed body it measures 0.8x of that.
                const k = inHost ? 1 : 0.8;
                return { width: 530 * k, height: 140 * k, top: 0, left: 0, right: 530 * k, bottom: 140 * k, x: 0, y: 0, toJSON() {} } as DOMRect;
            }
            return origRect.call(this);
        };
        applyUiZoom(0.8);
        try {
            const out = serializeTableForImage(table, '#fff')!;
            // The probe ran, and ran inside the zoom-neutral host.
            expect(probes).toEqual([{ inHost: true }]);
            expect(out.width).toBe(530);
            expect(out.height).toBe(140);
            // The clone keeps the table's CSS width (400 / 0.8), so cells
            // wrap as they do on the page.
            expect(out.html).toMatch(/width: 500px/);
            expect(out.svgString).toMatch(/^<svg [^>]*width="530" height="140"><foreignObject width="530" height="140">/);
            // The host is transient and its styles do not travel.
            expect(document.querySelector(`.${UI_ZOOM_MEASURE_HOST_CLASS}`)).toBeNull();
            expect(out.svgString).not.toContain(UI_ZOOM_MEASURE_HOST_CLASS);
        } finally {
            applyUiZoom(1);
            Element.prototype.getBoundingClientRect = origRect;
        }
    });

    it('measures the clone where page stylesheets cannot reach it, so a sorted table keeps its bottom rows', () => {
        // The image has no stylesheet. Measured in the page, the clone was
        // still styled by unscoped rules (.ztbl-hint is position:absolute
        // there, inline text in the image where it can wrap the header), so
        // the frame was shorter than the image contents: 460 against 478 px
        // for a sorted 12-row table in Chromium.
        const { table } = makeTable();
        table.querySelector('th')!.insertAdjacentHTML('beforeend', '<span class="ztbl-hint ztbl-hint--on">↓</span>');
        const origRect = Element.prototype.getBoundingClientRect;
        const probes: Array<{ isolated: boolean; underHost: boolean; hasArrow: boolean }> = [];
        Element.prototype.getBoundingClientRect = function (this: Element) {
            if (this instanceof HTMLDivElement && this.style.left === '-100000px') {
                const root = this.getRootNode();
                const isolated = root instanceof ShadowRoot;
                probes.push({
                    isolated,
                    underHost: isolated && !!(root as ShadowRoot).host.closest(`.${UI_ZOOM_MEASURE_HOST_CLASS}`),
                    hasArrow: !!this.querySelector('.ztbl-hint--on'),
                });
                return { width: 416, height: isolated ? 124 : 106, top: 0, left: 0, right: 416, bottom: 124, x: 0, y: 0, toJSON() {} } as DOMRect;
            }
            return origRect.call(this);
        };
        try {
            const out = serializeTableForImage(table, '#fff')!;
            expect(probes).toEqual([{ isolated: true, underHost: true, hasArrow: true }]);
            expect(out.height).toBe(124);
            expect(document.querySelector(`.${UI_ZOOM_MEASURE_HOST_CLASS}`)).toBeNull();
        } finally {
            Element.prototype.getBoundingClientRect = origRect;
        }
    });

    it('a block table whose columns stop short of its box travels at the width of the columns', () => {
        // In the chat the table is display:block and 100% wide; resized
        // columns keep their widths inside it. Given the box's width, the
        // clone (a plain table) stretched them back out: five columns of
        // 40-120 px came out 80-239 px wide in Chromium, and the image was
        // 252 px shorter than the table on the page.
        const { table } = makeTable(); // box 400 wide
        const row = table.rows[0];
        let rowWidth = 240;
        (row as any).getBoundingClientRect = () => ({ width: rowWidth, height: 30, top: 0, left: 0, right: rowWidth, bottom: 30, x: 0, y: 0, toJSON() {} });
        Object.defineProperty(table, 'offsetWidth', { configurable: true, value: 402 });
        Object.defineProperty(table, 'clientWidth', { configurable: true, value: 400 });
        table.style.borderSpacing = '0';

        // Not display:block: the box is the table, and its width is kept.
        expect(serializeTableForImage(table, '#fff')!.html).toMatch(/[^-]width: 400px/);

        table.style.display = 'block';
        const out = serializeTableForImage(table, '#fff')!;
        // Row 240 + the table's own 2 px of border.
        expect(out.html).toMatch(/[^-]width: 242px/);
        expect(out.html).not.toMatch(/[^-]width: 400px/);
        expect(out.width).toBe(242 + 2 * TABLE_IMAGE_PADDING);
        expect(out.svgString).toMatch(/<table[^>]*[^-]width: 242px/);

        // Under body zoom the row is measured in viewport px: 192 at 0.8.
        rowWidth = 192;
        applyUiZoom(0.8);
        try {
            expect(serializeTableForImage(table, '#fff')!.html).toMatch(/[^-]width: 242px/);
        } finally {
            applyUiZoom(1);
        }
        // The live table is untouched.
        expect(table.style.width).toBe('');
    });

    it('under body zoom the live-table floor is also converted to CSS px', () => {
        // jsdom lays nothing out, so the probe reports 0 and the live box is
        // the only measurement: 400x90 viewport px at zoom 0.8 is 500x113.
        const { table } = makeTable();
        applyUiZoom(0.8);
        try {
            const out = serializeTableForImage(table, '#fff')!;
            expect(out.width).toBe(500 + 2 * TABLE_IMAGE_PADDING);
            expect(out.height).toBe(113 + 2 * TABLE_IMAGE_PADDING);
        } finally {
            applyUiZoom(1);
        }
    });

    it('returns null for a table with no rendered box and drops taint-prone children', () => {
        const bare = document.createElement('table');
        document.body.appendChild(bare);
        expect(serializeTableForImage(bare, '#fff')).toBeNull();

        const { table } = makeTable();
        const img = document.createElement('img');
        img.src = 'https://example.com/x.png';
        table.querySelector('td')!.appendChild(img);
        const out = serializeTableForImage(table, '#fff')!;
        expect(out.svgString).not.toContain('<img');
        expect(table.querySelector('img')).not.toBeNull(); // the live table is untouched
    });
});

describe('tableToTsv', () => {
    it('emits one tab-separated line per row', () => {
        const { table } = makeTable();
        expect(tableToTsv(table)).toBe('Name\tQty\napple\t3');
    });
});

describe('isPointOverText', () => {
    function withCaret(node: Node | null, rects: Array<{ left: number; right: number; top: number; bottom: number }>) {
        (document as any).caretRangeFromPoint = () => (node ? { startContainer: node } : null);
        const orig = Range.prototype.getClientRects;
        (Range.prototype as any).getClientRects = () => rects;
        return () => { delete (document as any).caretRangeFromPoint; (Range.prototype as any).getClientRects = orig; };
    }

    it('is true only inside a glyph box of a text node within root', () => {
        const { table } = makeTable();
        const text = table.querySelector('td')!.firstChild!;
        const restore = withCaret(text, [{ left: 10, right: 60, top: 50, bottom: 66 }]);
        try {
            expect(isPointOverText(30, 58, table)).toBe(true);   // on the word
            expect(isPointOverText(80, 58, table)).toBe(false);  // padding beside it
            expect(isPointOverText(30, 58, document.createElement('div'))).toBe(false); // text outside root
        } finally { restore(); }
    });

    it('treats a caret on an element node, whitespace, or no caret API as off-text', () => {
        const { table } = makeTable();
        let restore = withCaret(table.querySelector('td')!, [{ left: 0, right: 100, top: 0, bottom: 100 }]);
        try { expect(isPointOverText(5, 5, table)).toBe(false); } finally { restore(); }
        restore = withCaret(document.createTextNode('   '), [{ left: 0, right: 100, top: 0, bottom: 100 }]);
        try { expect(isPointOverText(5, 5, table)).toBe(false); } finally { restore(); }
        expect(isPointOverText(5, 5, table)).toBe(false); // jsdom: neither API
    });
});

describe('attachTableDrag', () => {
    it('in light mode the image background is white, not the colour behind the table', () => {
        const { wrap, handle } = makeTable();          // ancestor is rgb(31, 31, 31)
        const rasterize = jest.fn().mockResolvedValue('data:image/png;base64,TBL');
        attachTableDrag(wrap, { dragSource: handle, rasterize });
        wrap.dispatchEvent(new Event('pointerenter'));
        jest.advanceTimersByTime(200);
        expect(rasterize).toHaveBeenCalledTimes(1);
        const svgString: string = rasterize.mock.calls[0][0];
        expect(svgString).toMatch(/background:\s?(#ffffff|rgb\(255, 255, 255\))/);
        expect(svgString).not.toMatch(/background:\s?rgb\(31, 31, 31\)/);
    });

    it('prepares on hover and publishes PNG + html table + markdown at dragstart from the handle', async () => {
        // Dark mode: the page colour is kept behind the table.
        document.body.classList.add('dark');
        const { wrap, handle } = makeTable();
        const rasterize = jest.fn().mockResolvedValue('data:image/png;base64,TBL');
        attachTableDrag(wrap, { dragSource: handle, rasterize, getMarkdown: () => '| Name | Qty |\n|---|---|\n| apple | 3 |' });

        expect(handle.draggable).toBe(true);
        expect(handle.getAttribute('data-table-drag')).toBe('true');
        expect(wrap.draggable).toBe(false);

        wrap.dispatchEvent(new Event('pointerenter'));
        expect(rasterize).not.toHaveBeenCalled();
        jest.advanceTimersByTime(200);
        expect(rasterize).toHaveBeenCalledTimes(1);
        const [svgString, w, h] = rasterize.mock.calls[0];
        expect(svgString).toContain('<foreignObject');
        expect(w).toBe(416);
        expect(h).toBe(106);
        // The background behind the PNG comes from the nearest opaque ancestor.
        expect(svgString).toMatch(/background:\s?rgb\(31, 31, 31\)/);
        await Promise.resolve();

        const { dt, data } = fakeDataTransfer();
        dragStart(handle, dt);
        expect(data['DownloadURL']).toMatch(/^image\/png:table-[a-z0-9]+\.png:data:image\/png;base64,TBL$/);
        // The native-helper PNG carrier leads; the real <table> follows it.
        expect(data['text/html']).toMatch(/^<!--ziya-drag-png:data:image\/png;base64,TBL--><table/);
        expect(data['text/html']).toContain('apple');
        expect(data['text/plain']).toBe('| Name | Qty |\n|---|---|\n| apple | 3 |');
        expect((dt as any).effectAllowed).toBe('copy');
    });

    it('offers the SVG before the PNG is ready and TSV when there is no markdown', () => {
        const { wrap, handle } = makeTable();
        const rasterize = jest.fn(() => new Promise<string>(() => { /* never */ }));
        attachTableDrag(wrap, { dragSource: handle, rasterize });
        const { dt, data } = fakeDataTransfer();
        dragStart(handle, dt);
        expect(data['DownloadURL']).toMatch(/^image\/svg\+xml:table-[a-z0-9]+\.svg:data:image\/svg\+xml;base64,/);
        expect(data['text/plain']).toBe('Name\tQty\napple\t3');
        expect(rasterize).toHaveBeenCalledTimes(1);
    });

    it('reuses the prepared PNG while the table is unchanged and re-prepares when it changes', () => {
        const { wrap, handle, table } = makeTable();
        const rasterize = jest.fn().mockResolvedValue('x');
        attachTableDrag(wrap, { dragSource: handle, rasterize });
        wrap.dispatchEvent(new Event('pointerenter'));
        jest.advanceTimersByTime(200);
        wrap.dispatchEvent(new Event('pointerenter'));
        jest.advanceTimersByTime(200);
        expect(rasterize).toHaveBeenCalledTimes(1);
        table.querySelector('td')!.textContent = 'pear';
        wrap.dispatchEvent(new Event('pointerenter'));
        jest.advanceTimersByTime(200);
        expect(rasterize).toHaveBeenCalledTimes(2);
    });

    it('a press on the table beside its text makes the TABLE the drag source for that gesture', async () => {
        const { wrap, handle, table } = makeTable();
        const rasterize = jest.fn().mockResolvedValue('data:image/png;base64,TBL');
        const isOverText = jest.fn().mockReturnValue(false);
        attachTableDrag(wrap, { dragSource: handle, rasterize, isOverText });
        expect(table.draggable).toBe(false);

        const td = table.querySelector('td')!;
        td.dispatchEvent(Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 40, clientY: 70 }));
        expect(isOverText).toHaveBeenCalledWith(40, 70);
        expect(table.draggable).toBe(true);

        // The drag that follows starts on the table, not the handle, and
        // still publishes the full payload.
        const { dt, data } = fakeDataTransfer();
        dragStart(td, dt);
        expect(data['DownloadURL']).toMatch(/^image\/svg\+xml:table-/); // PNG not ready yet
        expect(data['text/html']).toMatch(/^<table/);
        expect(data['text/plain']).toBe('Name\tQty\napple\t3');

        table.dispatchEvent(new Event('dragend', { bubbles: true }));
        expect(table.draggable).toBe(false);
    });

    it('arming the table for a whitespace drag does not discard the prepared PNG', async () => {
        const { wrap, handle, table } = makeTable();
        const rasterize = jest.fn().mockResolvedValue('data:image/png;base64,READY');
        attachTableDrag(wrap, { dragSource: handle, rasterize, isOverText: () => false });

        wrap.dispatchEvent(new Event('pointerenter'));
        jest.advanceTimersByTime(200);
        await Promise.resolve();
        expect(rasterize).toHaveBeenCalledTimes(1);

        // The press adds draggable="true" to the table's own markup; that is
        // not a content change and must not invalidate the fingerprint.
        table.querySelector('td')!.dispatchEvent(
            Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 40, clientY: 70 }));
        expect(table.draggable).toBe(true);

        const { dt, data } = fakeDataTransfer();
        dragStart(table, dt);
        expect(rasterize).toHaveBeenCalledTimes(1);
        expect(data['DownloadURL']).toMatch(/^image\/png:table-[a-z0-9]+\.png:data:image\/png;base64,READY$/);
        // The exported markup does not carry the per-gesture arming attribute.
        expect(data['text/html']).not.toContain('draggable');
    });

    it('a press prepares the PNG at once and the drag carries it for the native helper ahead of the table', async () => {
        const { wrap, handle, table } = makeTable();
        const rasterize = jest.fn().mockResolvedValue('data:image/png;base64,PRESSED');
        const fetchMock = jest.fn().mockResolvedValue({ status: 200, json: () => Promise.resolve({ armed: true, supported: true }) });
        (globalThis as any).fetch = fetchMock;
        // Earlier presses in this file armed through jsdom's real fetch and the
        // arm client throttles per second of (frozen, fake) time.
        resetNativeDragArm();
        try {
            attachTableDrag(wrap, { dragSource: handle, rasterize, isOverText: () => false });
            table.querySelector('td')!.dispatchEvent(
                Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 40, clientY: 70 }));
            // Prepared on the press itself, not after the hover delay — this
            // is what used to ship the SVG fallback from a cold table.
            expect(rasterize).toHaveBeenCalledTimes(1);
            expect(fetchMock).toHaveBeenCalledTimes(1);
            expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/drag/arm');
            await Promise.resolve();
            const { dt, data } = fakeDataTransfer();
            dragStart(table, dt);
            expect(data['DownloadURL']).toMatch(/PRESSED$/);
            // Carrier first, then the real table so rich-text targets still get a table.
            expect(data['text/html']).toMatch(/^<!--ziya-drag-png:data:image\/png;base64,PRESSED--><table/);
        } finally {
            delete (globalThis as any).fetch;
        }
    });

    it('a press on cell text leaves the table non-draggable so selection works', () => {
        const { wrap, handle, table } = makeTable();
        attachTableDrag(wrap, { dragSource: handle, rasterize: async () => 'x', isOverText: () => true });
        table.querySelector('td')!.dispatchEvent(
            Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 10, clientY: 10 }));
        expect(table.draggable).toBe(false);
        // Right button never arms a drag either.
        attachTableDrag(wrap, { dragSource: handle, rasterize: async () => 'x', isOverText: () => false });
        table.querySelector('td')!.dispatchEvent(
            Object.assign(new Event('pointerdown', { bubbles: true }), { button: 2, clientX: 10, clientY: 10 }));
        expect(table.draggable).toBe(false);
    });

    it('without a handle the container is never draggable, so a press on text selects', () => {
        // The default (DraggableTable) shape: no dragSource.  Marking the
        // container draggable made Chromium start a drag for EVERY press
        // inside it, regardless of the per-gesture table.draggable decision.
        const { wrap, table } = makeTable();
        const detach = attachTableDrag(wrap, { rasterize: async () => 'x', isOverText: () => true });
        expect(wrap.draggable).toBe(false);
        expect(wrap.hasAttribute('data-table-drag')).toBe(false);
        table.querySelector('td')!.dispatchEvent(
            Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 10, clientY: 10 }));
        expect(wrap.draggable).toBe(false);
        expect(table.draggable).toBe(false);
        // A dragstart bubbling from the armed table still lands on the container.
        const { wrap: w2, table: t2 } = makeTable();
        attachTableDrag(w2, { rasterize: async () => 'x', isOverText: () => false });
        t2.querySelector('td')!.dispatchEvent(
            Object.assign(new Event('pointerdown', { bubbles: true }), { button: 0, clientX: 10, clientY: 10 }));
        expect(t2.draggable).toBe(true);
        const { dt, data } = fakeDataTransfer();
        dragStart(t2, dt);
        expect(data['text/plain']).toBeTruthy();
        detach();
    });

    it('clicking the copySource copies the table PNG to the clipboard', async () => {
        const write = jest.fn().mockResolvedValue(undefined);
        const items: any[] = [];
        (navigator as any).clipboard = { write };
        (globalThis as any).ClipboardItem = class { constructor(public parts: any) { items.push(parts); } };
        try {
            const { wrap, handle } = makeTable();
            const onCopied = jest.fn();
            attachTableDrag(wrap, { dragSource: handle, copySource: handle, onCopied, rasterize: async () => 'data:image/png;base64,VEJM' });
            expect(handle.getAttribute('data-table-copy')).toBe('true');
            handle.dispatchEvent(new MouseEvent('click', { bubbles: true }));
            await Promise.resolve(); await Promise.resolve();
            expect(write).toHaveBeenCalledTimes(1);
            expect((await items[0]['image/png']).type).toBe('image/png');
            await Promise.resolve();
            expect(onCopied).toHaveBeenCalledWith(true);
        } finally {
            delete (navigator as any).clipboard;
            delete (globalThis as any).ClipboardItem;
        }
    });

    it('cleanup removes the drag source and its listeners', () => {
        const { wrap, handle } = makeTable();
        const cleanup = attachTableDrag(wrap, { dragSource: handle, rasterize: async () => 'x' });
        cleanup();
        expect(handle.draggable).toBe(false);
        expect(handle.hasAttribute('data-table-drag')).toBe(false);
        const { dt, data } = fakeDataTransfer();
        dragStart(handle, dt);
        expect(Object.keys(data)).toEqual([]);
    });
});
