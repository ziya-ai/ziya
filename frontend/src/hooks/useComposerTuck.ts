/**
 * Composer tuck: hide the message box so the conversation has the pane.
 *
 * The dock is hidden with a class (styles/theme-tokens.css), not unmounted,
 * so the draft and attachments survive.  The state is remembered across
 * reloads and applies to the regular and the full-screen view alike.
 */
import { useCallback, useEffect, useRef, useState } from 'react';

export const COMPOSER_TUCKED_KEY = 'ZIYA_COMPOSER_TUCKED';
export const COMPOSER_TUCKED_CLASS = 'ziya-composer-tucked';
export const COMPOSER_SHOW_EVENT = 'ziya:composer-show';

const EDITOR = '.ziya-composer-dock [contenteditable="true"]';

/** Ask for a tucked composer back.  The composer (SendChatContainer) calls
 *  this when it has something the user must see; it has no handle on the
 *  hook, which App owns. */
export function requestComposerShow(): void {
    window.dispatchEvent(new Event(COMPOSER_SHOW_EVENT));
}

function readTucked(): boolean {
    try {
        return localStorage.getItem(COMPOSER_TUCKED_KEY) === 'true';
    } catch {
        return false;
    }
}

export interface ComposerTuck {
    tucked: boolean;
    tuck: () => void;
    show: () => void;
    toggle: () => void;
}

export function useComposerTuck(): ComposerTuck {
    const [tucked, setTucked] = useState<boolean>(readTucked);
    const tuckedRef = useRef(tucked);
    // Set only when the user brings the composer back, so a composer that
    // returns by itself does not take focus from what they are reading.
    const focusOnShowRef = useRef(false);
    tuckedRef.current = tucked;

    useEffect(() => {
        try {
            localStorage.setItem(COMPOSER_TUCKED_KEY, String(tucked));
        } catch { /* storage unavailable: the state lasts for this page */ }
        if (!tucked && focusOnShowRef.current) {
            (document.querySelector(EDITOR) as HTMLElement | null)?.focus();
        }
        focusOnShowRef.current = false;
    }, [tucked]);

    useEffect(() => {
        const onShow = () => setTucked(false);
        window.addEventListener(COMPOSER_SHOW_EVENT, onShow);
        return () => window.removeEventListener(COMPOSER_SHOW_EVENT, onShow);
    }, []);

    const tuck = useCallback(() => setTucked(true), []);

    const show = useCallback(() => {
        if (!tuckedRef.current) return;
        focusOnShowRef.current = true;
        setTucked(false);
    }, []);

    const toggle = useCallback(() => {
        if (tuckedRef.current) show(); else setTucked(true);
    }, [show]);

    return { tucked, tuck, show, toggle };
}
