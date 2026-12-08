/** One mouse press owns a drag. Losing its release cancels, never drops.
 * The returned function only detaches: React effects may rebind during a
 * gesture. Owners clean their visual state on unmount separately.
 */
export function listenMouseDrag(
    move: (e: MouseEvent) => void,
    release: (e: MouseEvent) => void,
    cancel: () => void,
    doc: Document = document,
): () => void {
    const win = doc.defaultView!;
    let active = true;
    const detach = () => {
        if (!active) return;
        active = false;
        doc.removeEventListener('mousemove', onMove, true);
        doc.removeEventListener('mouseup', onUp, true);
        doc.removeEventListener('mousedown', onCancel, true);
        doc.removeEventListener('keydown', onKey, true);
        doc.removeEventListener('visibilitychange', onVisibility);
        win.removeEventListener('blur', onCancel);
    };
    const onCancel = () => { if (active) { detach(); cancel(); } };
    const onMove = (e: MouseEvent) => {
        if ((e.buttons & 1) === 0) { onCancel(); return; }
        move(e);
    };
    const onUp = (e: MouseEvent) => {
        if (e.button !== 0) return;
        detach();
        release(e);
    };
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onCancel(); };
    const onVisibility = () => { if (doc.hidden) onCancel(); };
    doc.addEventListener('mousemove', onMove, true);
    doc.addEventListener('mouseup', onUp, true);
    // A new press proves the old release was lost, even with no mousemove.
    doc.addEventListener('mousedown', onCancel, true);
    doc.addEventListener('keydown', onKey, true);
    doc.addEventListener('visibilitychange', onVisibility);
    win.addEventListener('blur', onCancel);
    return detach;
}
