/**
 * Bottom inset for a browser window whose lower edge is covered by the OS.
 *
 * Reported Dec 2026: on Windows, with a taskbar that is not set to auto-hide,
 * a maximized Chrome window can be given the full screen height instead of
 * the work area.  The taskbar is always on top, so it covers the bottom strip
 * of the page: the composer's last row, the model and token bar, the version
 * stamp.  The page cannot see this from CSS.  100vh, 100% and
 * window.innerHeight all describe the viewport the browser allocated, covered
 * or not, and the layout fills that viewport exactly.
 *
 * Window geometry is the only signal.  The taskbar's size is
 * screen.height - screen.availHeight, and the window's bottom edge is
 * screenY + outerHeight.  When the window spans the work area and its bottom
 * edge lies below it by about the taskbar's height, the strip is covered.
 * The inset is published as --viewport-bottom-inset (viewport CSS px) and
 * body gets .ziya-bottom-occluded; index.css shortens --viewport-height and
 * the body box by it, and `contain: layout` on body makes body the containing
 * block for every position:fixed descendant, so `bottom: N` sites follow.
 *
 * Detection runs on Windows only.  Elsewhere the reserved height is usually
 * at the top (the macOS menu bar), and a window dragged partly off-screen
 * would read as covered.  The geometry is re-read on every resize, which is
 * what maximize, restore and a taskbar change all fire.
 *
 * Debugging: localStorage ZIYA_BOTTOM_INSET = "off" disables detection; a
 * number (0-400) forces that many CSS px on any platform.  Headless export
 * routes are exempt.
 */

import { isUiZoomExempt } from './uiScale';

export const BOTTOM_INSET_STORAGE_KEY = 'ZIYA_BOTTOM_INSET';
export const BOTTOM_INSET_CLASS = 'ziya-bottom-occluded';
export const BOTTOM_INSET_VAR = '--viewport-bottom-inset';
export const BOTTOM_INSET_MAX = 400;

/** A reserved strip thinner than this is an auto-hidden taskbar's sliver. */
const MIN_RESERVED = 16;
/** Slack for rounding when comparing window edges with work-area edges. */
const EDGE_TOLERANCE = 2;

/** Window and screen geometry.  All but innerWidth are device-independent px. */
export interface WindowGeometry {
    screenX: number;
    screenY: number;
    outerWidth: number;
    outerHeight: number;
    /** Viewport width in CSS px; with outerWidth it reveals browser zoom-out. */
    innerWidth: number;
    screenHeight: number;
    availLeft: number;
    availTop: number;
    availWidth: number;
    availHeight: number;
    fullscreen: boolean;
}

let currentInset = 0;

/**
 * Height (device-independent px) of the window's bottom strip that lies
 * below the screen's work area, or 0 when the window is not in that state.
 */
export function computeBottomOcclusion(g: WindowGeometry): number {
    const nums = [
        g.screenX, g.screenY, g.outerWidth, g.outerHeight, g.screenHeight,
        g.availLeft, g.availTop, g.availWidth, g.availHeight,
    ];
    if (!nums.every(Number.isFinite)) return 0;
    // Fullscreen covers the taskbar on purpose; the taskbar is not shown.
    if (g.fullscreen) return 0;

    const reserved = g.screenHeight - g.availHeight;
    if (reserved < MIN_RESERVED) return 0;

    // The window must span the work area: start at or above its top edge and
    // reach both side edges.  A maximized Windows window overshoots each edge
    // by its invisible resize border (screenX = screenY = -8).  A restored or
    // half-snapped window fails here.
    const top = g.availTop - g.screenY;
    const left = g.availLeft - g.screenX;
    const right = (g.screenX + g.outerWidth) - (g.availLeft + g.availWidth);
    if (top < -EDGE_TOLERANCE || left < -EDGE_TOLERANCE || right < -EDGE_TOLERANCE) return 0;

    // Overshoot below the work area, less the border overshoot seen at the top.
    const bottom = (g.screenY + g.outerHeight) - (g.availTop + g.availHeight);
    const occluded = bottom - Math.max(0, top);
    if (occluded < reserved / 2) return 0;
    return Math.round(Math.min(occluded, reserved));
}

/**
 * Convert an occlusion in device-independent px into viewport CSS px.
 *
 * Browser zoom changes the CSS px size but not outerWidth, so innerWidth
 * greater than outerWidth can only mean the page is zoomed out, and the strip
 * is that much taller in CSS px.  The opposite ratio is ambiguous (zoomed in,
 * or a side panel or docked DevTools narrowing the viewport), so it is left
 * alone: the inset may then be a few px generous, never short.
 */
export function occlusionToCssPx(dip: number, outerWidth: number, innerWidth: number): number {
    if (!Number.isFinite(dip) || dip <= 0) return 0;
    const ratio = outerWidth / innerWidth;
    const px = Number.isFinite(ratio) && ratio > 0 && ratio < 1 ? dip / ratio : dip;
    return Math.min(BOTTOM_INSET_MAX, Math.ceil(px));
}

/** Parse the ZIYA_BOTTOM_INSET debugging override: 'off', CSS px, or null. */
export function readBottomInsetOverride(
    storage: Pick<Storage, 'getItem'> | null | undefined,
): number | 'off' | null {
    let raw: string | null = null;
    try { raw = storage?.getItem(BOTTOM_INSET_STORAGE_KEY) ?? null; } catch { return null; }
    if (raw == null || raw.trim() === '') return null;
    if (raw.trim().toLowerCase() === 'off') return 'off';
    const n = Number(raw);
    return Number.isFinite(n) && n >= 0 && n <= BOTTOM_INSET_MAX ? n : null;
}

export function resolveBottomInset(
    g: WindowGeometry,
    isWindows: boolean,
    pathname: string,
    override: number | 'off' | null,
): number {
    if (isUiZoomExempt(pathname)) return 0;
    if (override === 'off') return 0;
    if (typeof override === 'number') return override;
    if (!isWindows) return 0;
    return occlusionToCssPx(computeBottomOcclusion(g), g.outerWidth, g.innerWidth);
}

/**
 * Publish the inset: --viewport-bottom-inset on <html> for the CSS side and
 * the marker class on <body> that shortens the body box.
 */
export function applyBottomInset(px: number, doc: Document = document): void {
    const next = Number.isFinite(px) && px > 0 ? Math.round(px) : 0;
    const marked = !!doc.body && doc.body.classList.contains(BOTTOM_INSET_CLASS);
    if (next === currentInset && marked === (next > 0)) return;
    currentInset = next;
    if (next > 0) doc.documentElement.style.setProperty(BOTTOM_INSET_VAR, `${next}px`);
    else doc.documentElement.style.removeProperty(BOTTOM_INSET_VAR);
    if (doc.body) doc.body.classList.toggle(BOTTOM_INSET_CLASS, next > 0);
}

export function readWindowGeometry(win: Window = window): WindowGeometry {
    const s = (win.screen || {}) as any;
    let fullscreen = false;
    try {
        fullscreen = !!win.document.fullscreenElement
            || (typeof win.matchMedia === 'function'
                && win.matchMedia('(display-mode: fullscreen)').matches);
    } catch { fullscreen = false; }
    return {
        screenX: Number(win.screenX),
        screenY: Number(win.screenY),
        outerWidth: Number(win.outerWidth),
        outerHeight: Number(win.outerHeight),
        innerWidth: Number(win.innerWidth),
        screenHeight: Number(s.height),
        availLeft: Number(s.availLeft),
        availTop: Number(s.availTop),
        availWidth: Number(s.availWidth),
        availHeight: Number(s.availHeight),
        fullscreen,
    };
}

/** Evaluate now and on every resize.  Returns the inset applied at boot. */
export function initBottomInset(): number {
    if (typeof window === 'undefined' || typeof document === 'undefined') return 0;
    const evaluate = (): number => {
        let storage: Storage | null = null;
        try { storage = window.localStorage; } catch { storage = null; }
        const px = resolveBottomInset(
            readWindowGeometry(window),
            /Windows/i.test(window.navigator?.userAgent ?? ''),
            window.location?.pathname ?? '/',
            readBottomInsetOverride(storage),
        );
        const before = currentInset;
        applyBottomInset(px);
        if (currentInset !== before && currentInset > 0) {
            console.info(`[viewportInset] window bottom is covered: reserving ${currentInset}px`);
        }
        return currentInset;
    };
    const px = evaluate();
    window.addEventListener('resize', evaluate);
    return px;
}

/** The inset currently applied, in viewport CSS px (0 when none). */
export function getBottomInset(): number {
    return currentInset;
}
