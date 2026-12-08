/**
 * @jest-environment jsdom
 *
 * Bottom inset for a window whose lower edge is covered by the OS
 * (utils/viewportInset.ts).
 *
 * Reported Dec 2026: on Windows, a maximized Chrome window with a taskbar
 * that does not auto-hide can extend to the full screen height, and the
 * taskbar covers the bottom of the app.  The layout fills the viewport it is
 * given, so the only signal is window geometry, and the only fix is to make
 * the layout shorter than the viewport.  The seam tests below follow the
 * value from geometry to the two CSS sites that consume it.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
    BOTTOM_INSET_CLASS,
    BOTTOM_INSET_STORAGE_KEY,
    BOTTOM_INSET_VAR,
    WindowGeometry,
    applyBottomInset,
    computeBottomOcclusion,
    getBottomInset,
    initBottomInset,
    occlusionToCssPx,
    readBottomInsetOverride,
    resolveBottomInset,
} from '../viewportInset';

const read = (rel: string) => fs.readFileSync(path.resolve(__dirname, rel), 'utf8');

/** 1920x1080 at 100%, 48-px bottom taskbar, window maximized to the work area. */
const maximized: WindowGeometry = {
    screenX: -8, screenY: -8, outerWidth: 1936, outerHeight: 1048, innerWidth: 1920,
    screenHeight: 1080, availLeft: 0, availTop: 0, availWidth: 1920, availHeight: 1032,
    fullscreen: false,
};
/** The reported state: same screen, window given the full screen height. */
const covered: WindowGeometry = { ...maximized, outerHeight: 1096 };

afterEach(() => {
    applyBottomInset(0);
    window.localStorage.clear();
});

describe('computeBottomOcclusion', () => {
    it('is 0 for a window maximized to the work area', () => {
        expect(computeBottomOcclusion(maximized)).toBe(0);
    });
    it('reports the taskbar height when the window runs to the screen bottom', () => {
        expect(computeBottomOcclusion(covered)).toBe(48);
        // Same state without the invisible resize border.
        expect(computeBottomOcclusion({
            ...maximized, screenX: 0, screenY: 0, outerWidth: 1920, outerHeight: 1080,
        })).toBe(48);
    });
    it('scales with OS display scaling (150%: a 48-px taskbar is 32 px)', () => {
        expect(computeBottomOcclusion({
            screenX: -5, screenY: -5, outerWidth: 1290, outerHeight: 730, innerWidth: 1280,
            screenHeight: 720, availLeft: 0, availTop: 0, availWidth: 1280, availHeight: 688,
            fullscreen: false,
        })).toBe(32);
    });
    it('never reserves more than the taskbar', () => {
        expect(computeBottomOcclusion({ ...covered, outerHeight: 1300 })).toBe(48);
    });
    it('is 0 when the taskbar auto-hides (nothing is reserved)', () => {
        expect(computeBottomOcclusion({ ...covered, availHeight: 1080 })).toBe(0);
        expect(computeBottomOcclusion({ ...covered, availHeight: 1078 })).toBe(0);
    });
    it('is 0 in fullscreen, where covering the taskbar is intended', () => {
        expect(computeBottomOcclusion({ ...covered, fullscreen: true })).toBe(0);
    });
    it('is 0 for a restored window hanging off the bottom of the screen', () => {
        expect(computeBottomOcclusion({
            ...maximized, screenX: 200, screenY: 300, outerWidth: 1200, outerHeight: 900,
        })).toBe(0);
        // Full width but not starting at the top of the work area.
        expect(computeBottomOcclusion({
            ...maximized, screenX: 0, screenY: 300, outerWidth: 1920, outerHeight: 900,
        })).toBe(0);
    });
    it('is 0 for a window snapped to half the screen', () => {
        expect(computeBottomOcclusion({
            ...maximized, screenX: 0, screenY: 0, outerWidth: 960, outerHeight: 1080,
        })).toBe(0);
    });
    it('is 0 with the taskbar on top and the window maximized below it', () => {
        expect(computeBottomOcclusion({ ...maximized, availTop: 48, screenY: 40 })).toBe(0);
    });
    it('ignores an overshoot smaller than half the taskbar', () => {
        expect(computeBottomOcclusion({ ...maximized, outerHeight: 1058 })).toBe(0);
    });
    it('is 0 when the browser does not report the geometry', () => {
        expect(computeBottomOcclusion({ ...covered, availTop: NaN })).toBe(0);
        expect(computeBottomOcclusion({ ...covered, screenY: NaN })).toBe(0);
    });
});

describe('occlusionToCssPx', () => {
    it('is the identity at 100% browser zoom (outer exceeds inner by the border)', () => {
        expect(occlusionToCssPx(48, 1936, 1920)).toBe(48);
    });
    it('grows the inset when the page is zoomed out (80%: 48 -> ~60 CSS px)', () => {
        const px = occlusionToCssPx(48, 1936, 2400);
        expect(px).toBeGreaterThanOrEqual(59);
        expect(px).toBeLessThanOrEqual(60);
    });
    it('does not shrink the inset on the ambiguous ratio (zoom-in or a side panel)', () => {
        expect(occlusionToCssPx(48, 1936, 1536)).toBe(48);
    });
    it('returns 0 for no occlusion and survives a zero-width viewport', () => {
        expect(occlusionToCssPx(0, 1936, 1920)).toBe(0);
        expect(occlusionToCssPx(48, 1936, 0)).toBe(48);
    });
});

describe('readBottomInsetOverride', () => {
    const store = (v: string | null) => ({ getItem: () => v });
    it('parses off, a pixel count, and rejects the rest', () => {
        expect(readBottomInsetOverride(store(null))).toBeNull();
        expect(readBottomInsetOverride(store(''))).toBeNull();
        expect(readBottomInsetOverride(store('OFF'))).toBe('off');
        expect(readBottomInsetOverride(store('48'))).toBe(48);
        expect(readBottomInsetOverride(store('0'))).toBe(0);
        expect(readBottomInsetOverride(store('4000'))).toBeNull();
        expect(readBottomInsetOverride(store('-5'))).toBeNull();
        expect(readBottomInsetOverride(store('tall'))).toBeNull();
    });
    it('treats a throwing storage as no override', () => {
        expect(readBottomInsetOverride({ getItem: () => { throw new Error('denied'); } })).toBeNull();
        expect(readBottomInsetOverride(null)).toBeNull();
    });
});

describe('resolveBottomInset', () => {
    it('detects on Windows only', () => {
        expect(resolveBottomInset(covered, true, '/', null)).toBe(48);
        expect(resolveBottomInset(covered, false, '/', null)).toBe(0);
    });
    it('is 0 on Windows when the window is not covered', () => {
        expect(resolveBottomInset(maximized, true, '/', null)).toBe(0);
    });
    it('honors the override on any platform, and off beats detection', () => {
        expect(resolveBottomInset(maximized, false, '/', 60)).toBe(60);
        expect(resolveBottomInset(covered, true, '/', 'off')).toBe(0);
    });
    it('exempts the headless export routes even from a forced value', () => {
        expect(resolveBottomInset(covered, true, '/print', 60)).toBe(0);
        expect(resolveBottomInset(covered, true, '/render/x', null)).toBe(0);
    });
});

describe('applyBottomInset', () => {
    it('publishes the variable on <html> and marks <body>', () => {
        applyBottomInset(48);
        expect(document.documentElement.style.getPropertyValue(BOTTOM_INSET_VAR)).toBe('48px');
        expect(document.body.classList.contains(BOTTOM_INSET_CLASS)).toBe(true);
        expect(getBottomInset()).toBe(48);
    });
    it('removes both at 0, so an unaffected window carries no trace', () => {
        applyBottomInset(48);
        applyBottomInset(0);
        expect(document.documentElement.style.getPropertyValue(BOTTOM_INSET_VAR)).toBe('');
        expect(document.body.classList.contains(BOTTOM_INSET_CLASS)).toBe(false);
        expect(getBottomInset()).toBe(0);
    });
    it('treats bad input as 0', () => {
        applyBottomInset(NaN);
        expect(getBottomInset()).toBe(0);
        applyBottomInset(-10);
        expect(document.body.classList.contains(BOTTOM_INSET_CLASS)).toBe(false);
    });
});

describe('initBottomInset (window geometry -> DOM, re-read on resize)', () => {
    const setWindow = (g: WindowGeometry) => {
        const def = (obj: any, k: string, v: number) =>
            Object.defineProperty(obj, k, { value: v, configurable: true, writable: true });
        def(window, 'screenX', g.screenX); def(window, 'screenY', g.screenY);
        def(window, 'outerWidth', g.outerWidth); def(window, 'outerHeight', g.outerHeight);
        def(window, 'innerWidth', g.innerWidth);
        def(window.screen, 'height', g.screenHeight);
        def(window.screen, 'availLeft', g.availLeft); def(window.screen, 'availTop', g.availTop);
        def(window.screen, 'availWidth', g.availWidth); def(window.screen, 'availHeight', g.availHeight);
    };
    const asUserAgent = (ua: string) =>
        jest.spyOn(window.navigator, 'userAgent', 'get').mockReturnValue(ua);
    const WIN = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/140.0.0.0 Safari/537.36';
    const MAC = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Chrome/140.0.0.0 Safari/537.36';

    beforeEach(() => { jest.spyOn(console, 'info').mockImplementation(() => undefined); });
    afterEach(() => jest.restoreAllMocks());

    it('marks a covered Windows window at boot and clears it once the window fits', () => {
        asUserAgent(WIN);
        setWindow(covered);
        expect(initBottomInset()).toBe(48);
        expect(document.documentElement.style.getPropertyValue(BOTTOM_INSET_VAR)).toBe('48px');
        expect(document.body.classList.contains(BOTTOM_INSET_CLASS)).toBe(true);

        setWindow(maximized);
        window.dispatchEvent(new Event('resize'));
        expect(document.body.classList.contains(BOTTOM_INSET_CLASS)).toBe(false);
        expect(getBottomInset()).toBe(0);

        // And back: the state can appear after boot (taskbar unhidden, re-maximize).
        setWindow(covered);
        window.dispatchEvent(new Event('resize'));
        expect(getBottomInset()).toBe(48);
    });
    it('leaves the same geometry alone on macOS', () => {
        asUserAgent(MAC);
        setWindow(covered);
        expect(initBottomInset()).toBe(0);
        expect(document.body.classList.contains(BOTTOM_INSET_CLASS)).toBe(false);
    });
    it('applies a forced value from localStorage on any platform', () => {
        asUserAgent(MAC);
        setWindow(maximized);
        window.localStorage.setItem(BOTTOM_INSET_STORAGE_KEY, '60');
        expect(initBottomInset()).toBe(60);
        expect(document.documentElement.style.getPropertyValue(BOTTOM_INSET_VAR)).toBe('60px');
    });
    it('"off" suppresses detection on a covered Windows window', () => {
        asUserAgent(WIN);
        setWindow(covered);
        window.localStorage.setItem(BOTTOM_INSET_STORAGE_KEY, 'off');
        expect(initBottomInset()).toBe(0);
    });
});

describe('CSS seam (the inset shortens the layout, not just a variable)', () => {
    const css = read('../../index.css');
    const block = (selector: string) => {
        const i = css.indexOf(`\n${selector} {`);
        expect(i).toBeGreaterThan(-1);
        return css.slice(i, css.indexOf('}', i));
    };

    it('uses the names the module publishes', () => {
        expect(BOTTOM_INSET_VAR).toBe('--viewport-bottom-inset');
        expect(BOTTOM_INSET_CLASS).toBe('ziya-bottom-occluded');
    });
    it(':root defaults the inset to 0 and subtracts it from --viewport-height', () => {
        const root = block(':root');
        expect(root).toMatch(/--viewport-bottom-inset:\s*0px;/);
        expect(root).toMatch(
            /--viewport-height:\s*calc\(\(100vh - var\(--viewport-bottom-inset\)\) \/ var\(--ui-zoom\)\)/,
        );
    });
    it('the marked body is shorter by the inset and contains its fixed descendants', () => {
        const b = block('body.ziya-bottom-occluded');
        // Percentages are exempt from body zoom and px are not, hence the division.
        expect(b).toMatch(/height:\s*calc\(100% - var\(--viewport-bottom-inset\) \/ var\(--ui-zoom\)\)/);
        // Without containment `position: fixed; bottom: 0` still resolves
        // against the viewport and stays under the taskbar.
        expect(b).toMatch(/contain:\s*layout/);
    });
    it('the structural blocks still size from --viewport-height', () => {
        for (const sel of ['.container', '.chat-container', '.folder-tree-panel']) {
            expect(block(sel)).toMatch(/var\(--viewport-height\)/);
        }
    });
});

describe('boot seam (index.tsx)', () => {
    it('starts detection before the React root renders', () => {
        const src = read('../../index.tsx');
        const init = src.indexOf('initBottomInset(');
        const render = src.indexOf('root.render(');
        expect(src).toMatch(/import \{ initBottomInset \} from '\.\/utils\/viewportInset'/);
        expect(init).toBeGreaterThan(-1);
        expect(render).toBeGreaterThan(init);
    });
});
