/**
 * Full-screen view: the conversation alone.
 *
 * The view is a class on <body>; styles/theme-tokens.css hides the chrome
 * and un-pins the composer under it.  Native browser fullscreen is asked
 * for on entry but is not required: if the browser refuses, the view still
 * fills the window.  Not persisted, so a reload returns to the regular view.
 */
import { useCallback, useEffect, useRef, useState } from 'react';

export const FULLSCREEN_VIEW_CLASS = 'ziya-fullscreen-view';

const EDITABLE = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]';
const OPEN_OVERLAY =
    '.ant-modal-wrap:not([style*="display: none"]), .MuiModal-root:not(.MuiModal-hidden)';

/** True when Escape belongs to something else: a handler that took it, a
 *  text field, or an open modal. */
export function escapeIsClaimed(e: KeyboardEvent, doc: Document = document): boolean {
    if (e.defaultPrevented) return true;
    const el = e.target as HTMLElement | null;
    if (el && typeof el.closest === 'function' && el.closest(EDITABLE)) return true;
    return !!doc.querySelector(OPEN_OVERLAY);
}

export interface FullscreenView {
    active: boolean;
    enter: () => void;
    exit: () => void;
    toggle: () => void;
}

export function useFullscreenView(): FullscreenView {
    const [active, setActive] = useState(false);
    const activeRef = useRef(false);
    // Set once the browser reports native fullscreen was entered, so a
    // refused request (no entry event) is never read as "the user left".
    const wentNativeRef = useRef(false);
    activeRef.current = active;

    // Called from a click or keydown: requestFullscreen needs the gesture.
    const enter = useCallback(() => {
        setActive(true);
        try {
            const p = (document.documentElement as any).requestFullscreen?.();
            p?.catch?.(() => { /* refused: stay in the windowed view */ });
        } catch { /* unsupported */ }
    }, []);

    const exit = useCallback(() => {
        setActive(false);
        if (document.fullscreenElement) {
            try {
                const p = (document as any).exitFullscreen?.();
                p?.catch?.(() => {});
            } catch { /* unsupported */ }
        }
    }, []);

    const toggle = useCallback(() => {
        if (activeRef.current) exit(); else enter();
    }, [enter, exit]);

    useEffect(() => {
        document.body.classList.toggle(FULLSCREEN_VIEW_CLASS, active);
        return () => document.body.classList.remove(FULLSCREEN_VIEW_CLASS);
    }, [active]);

    useEffect(() => {
        if (!active) { wentNativeRef.current = false; return; }
        if (document.fullscreenElement) wentNativeRef.current = true;
        const onFullscreenChange = () => {
            if (document.fullscreenElement) {
                wentNativeRef.current = true;
            } else if (wentNativeRef.current) {
                // The browser's own Esc ended native fullscreen.
                wentNativeRef.current = false;
                setActive(false);
            }
        };
        // In native fullscreen the browser takes Escape itself; this covers
        // the windowed fallback.
        const onKeyDown = (e: KeyboardEvent) => {
            if (e.key === 'Escape' && !document.fullscreenElement && !escapeIsClaimed(e)) setActive(false);
        };
        document.addEventListener('fullscreenchange', onFullscreenChange);
        window.addEventListener('keydown', onKeyDown);
        return () => {
            document.removeEventListener('fullscreenchange', onFullscreenChange);
            window.removeEventListener('keydown', onKeyDown);
        };
    }, [active]);

    return { active, enter, exit, toggle };
}

export const FULLSCREEN_DRAWER_CLASS = 'ziya-fullscreen-drawer';

export interface FullscreenDrawer {
    open: boolean;
    show: () => void;
    hide: () => void;
    toggle: () => void;
}

/** The side panel as a drawer over the conversation.  Full-screen view
 *  only, and closed each time the view is entered. */
export function useFullscreenDrawer(active: boolean): FullscreenDrawer {
    const [wanted, setWanted] = useState(false);
    const activeRef = useRef(active);
    activeRef.current = active;
    const open = active && wanted;

    useEffect(() => {
        if (!active) setWanted(false);
    }, [active]);

    useEffect(() => {
        document.body.classList.toggle(FULLSCREEN_DRAWER_CLASS, open);
        return () => document.body.classList.remove(FULLSCREEN_DRAWER_CLASS);
    }, [open]);

    useEffect(() => {
        if (!open) return;
        // Capture phase: runs before the view's own Escape handler, which
        // leaves alone a key that was already handled.  In native
        // fullscreen the browser takes Escape and this never fires.
        const onKeyDown = (e: KeyboardEvent) => {
            if (e.key !== 'Escape' || escapeIsClaimed(e)) return;
            e.preventDefault();
            setWanted(false);
        };
        window.addEventListener('keydown', onKeyDown, true);
        return () => window.removeEventListener('keydown', onKeyDown, true);
    }, [open]);

    const show = useCallback(() => { if (activeRef.current) setWanted(true); }, []);
    const hide = useCallback(() => setWanted(false), []);
    const toggle = useCallback(() => { if (activeRef.current) setWanted(w => !w); }, []);

    return { open, show, hide, toggle };
}
