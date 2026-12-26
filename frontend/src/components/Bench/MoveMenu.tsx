/**
 * The ⋯ button and the menu it opens, for a row of the Bench board that is
 * not a card (a package row).  It looks and behaves as the menu on a card
 * does (CapabilityCard): rendered into document.body with fixed positioning,
 * so a lane's overflow cannot clip it, and closed by an outside press,
 * Escape, scroll and resize.  The owner opens it on right-click and closes
 * it on drag start through the handle.
 */
import React, { forwardRef, useEffect, useImperativeHandle, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { theme } from 'antd';
import { layoutViewportHeight, layoutViewportWidth, toLayoutPx } from '../../utils/uiScale';

export interface MoveMenuOption {
    label: string;
    onChoose: () => void;
    disabled?: boolean;
    /** Why a disabled option is disabled; the menu item's tooltip. */
    hint?: string;
}

export interface MoveMenuHandle { open: () => void; close: () => void; }

export interface MoveMenuProps {
    /** The button's accessible name, e.g. "Move everything in Big". */
    label: string;
    options: MoveMenuOption[];
    testId?: string;
}

export const MoveMenu = forwardRef<MoveMenuHandle, MoveMenuProps>(({ label, options, testId }, ref) => {
    const [open, setOpen] = useState(false);
    const [pos, setPos] = useState<React.CSSProperties>({});
    const btnRef = useRef<HTMLButtonElement>(null);
    const menuRef = useRef<HTMLDivElement>(null);
    const { token } = theme.useToken();

    const show = () => {
        const r = btnRef.current?.getBoundingClientRect();
        if (r) {
            // The rect is in viewport px; a fixed box under the zoomed body
            // is positioned in layout px (utils/uiScale.ts).
            const right = Math.max(4, layoutViewportWidth() - toLayoutPx(r.right));
            const below = toLayoutPx(r.bottom) + 2;
            const estimate = options.length * 26 + 12;
            setPos(below + estimate > layoutViewportHeight()
                ? { right, bottom: layoutViewportHeight() - toLayoutPx(r.top) + 2 }
                : { right, top: below });
        }
        setOpen(true);
    };
    useImperativeHandle(ref, () => ({ open: show, close: () => setOpen(false) }));

    useEffect(() => {
        if (!open) return;
        const close = () => setOpen(false);
        const onDown = (e: MouseEvent) => {
            const t = e.target as Node;
            // The ⋯ button toggles on click; closing here too would reopen it.
            if (menuRef.current?.contains(t) || btnRef.current?.contains(t)) return;
            close();
        };
        // Capture, and stop it there: Escape closes the menu, not the Bench modal.
        const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') { e.stopPropagation(); close(); } };
        document.addEventListener('mousedown', onDown, true);
        document.addEventListener('keydown', onKey, true);
        window.addEventListener('scroll', close, true);
        window.addEventListener('resize', close);
        return () => {
            document.removeEventListener('mousedown', onDown, true);
            document.removeEventListener('keydown', onKey, true);
            window.removeEventListener('scroll', close, true);
            window.removeEventListener('resize', close);
        };
    }, [open]);

    return (
        <>
            <button type="button" ref={btnRef} data-testid={testId} aria-label={label}
                    aria-haspopup="menu" aria-expanded={open}
                    onClick={() => (open ? setOpen(false) : show())}
                    style={{ border: 'none', background: 'none', cursor: 'pointer', color: 'inherit', padding: '0 2px' }}
            >⋯</button>
            {open && createPortal(
                <div role="menu" ref={menuRef}
                     style={{
                         position: 'fixed', ...pos, zIndex: token.zIndexPopupBase + 50, fontSize: 12,
                         display: 'flex', flexDirection: 'column', minWidth: 170,
                         border: '1px solid ' + token.colorBorderSecondary,
                         borderRadius: 6, padding: 4, background: token.colorBgElevated,
                         color: token.colorText, boxShadow: token.boxShadowSecondary,
                     }}>
                    {options.map(o => (
                        <button key={o.label} type="button" role="menuitem" disabled={o.disabled} title={o.hint}
                                onClick={() => { setOpen(false); o.onChoose(); }}
                                style={{ textAlign: 'left', border: 'none', background: 'none', padding: '4px 6px',
                                         cursor: o.disabled ? 'default' : 'pointer', color: 'inherit',
                                         opacity: o.disabled ? 0.5 : 1 }}
                        >{o.label}</button>
                    ))}
                </div>,
                document.body,
            )}
        </>
    );
});
MoveMenu.displayName = 'MoveMenu';
