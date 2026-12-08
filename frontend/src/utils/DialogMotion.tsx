import React, { forwardRef, useEffect, useRef, useState } from 'react';
import CSSMotion, { CSSMotionProps } from 'rc-motion';

// antd's normal close takes 300 ms. Allow ample time before abandoning a
// lost animationend or a frame that never arrives. Timers must still run.
export const DIALOG_CLOSE_DEADLINE_MS = 1000;

/** Only rc-dialog's mask/content use this adapter (see craco.config.js).
 * Complete a stalled leave through rc-motion itself, so rc-dialog restores
 * focus, unlocks scrolling and calls afterClose exactly as on a normal end.
 * Unlike motionDeadline, this timer starts BEFORE the frame-driven steps.
 */
const DialogMotion = forwardRef<any, CSSMotionProps>((props, ref) => {
    const visible = props.visible !== false;
    const hasOpened = useRef(visible);
    const timer = useRef<ReturnType<typeof setTimeout>>();
    const [expired, setExpired] = useState(false);
    const clear = () => { clearTimeout(timer.current); timer.current = undefined; };

    useEffect(() => {
        clear();
        setExpired(false);
        if (!visible && hasOpened.current) {
            timer.current = setTimeout(() => setExpired(true), DIALOG_CLOSE_DEADLINE_MS);
        }
        if (visible) hasOpened.current = true;
        return clear;
    }, [visible]);

    return <CSSMotion {...props} ref={ref}
        motionLeave={!visible && expired ? false : props.motionLeave}
        onVisibleChanged={next => {
            if (!next) clear();
            props.onVisibleChanged?.(next);
        }} />;
});
DialogMotion.displayName = 'DialogMotion';
export default DialogMotion;
