/**
 * Conversation keys: Cmd/Ctrl+←/→ steps through conversations in the side
 * panel's order, Cmd/Ctrl+T starts one (full-screen view only).
 *
 * App owns the key handler; MUIChatHistory owns the order.  They meet over
 * a window event, the same decoupling conversationJump uses.
 */
export const CONVERSATION_STEP_EVENT = 'ziya:conversation-step';

export type StepDirection = -1 | 1;

export interface ConversationStepDetail {
    direction: StepDirection;
}

export function dispatchConversationStep(direction: StepDirection): void {
    window.dispatchEvent(
        new CustomEvent<ConversationStepDetail>(CONVERSATION_STEP_EVENT, { detail: { direction } }));
}

export function isMacPlatform(): boolean {
    return typeof navigator !== 'undefined' && /Mac|iPhone|iPad/.test(navigator.platform || '');
}

interface KeyLike {
    key: string;
    metaKey: boolean;
    ctrlKey: boolean;
    shiftKey: boolean;
    altKey: boolean;
}

/** Cmd on macOS, Ctrl elsewhere, and no other modifier. */
function platformChord(e: KeyLike, isMac: boolean): boolean {
    const mod = isMac ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey;
    return mod && !e.shiftKey && !e.altKey;
}

/** 1 for next (→), -1 for previous (←), 0 when the key is not a step. */
export function conversationStepKey(e: KeyLike, isMac: boolean): -1 | 0 | 1 {
    if (!platformChord(e, isMac)) return 0;
    if (e.key === 'ArrowRight') return 1;
    if (e.key === 'ArrowLeft') return -1;
    return 0;
}

/** The platform's new-tab chord. */
export function isNewConversationKey(e: KeyLike, isMac: boolean): boolean {
    return platformChord(e, isMac) && (e.key || '').toLowerCase() === 't';
}

const EDITABLE = 'input, textarea, select, [contenteditable=""], [contenteditable="true"]';

/** True when the key belongs to a field that holds text: there the arrow
 *  chords move the caret.  An empty field has no caret travel to protect. */
export function typingInProgress(target: EventTarget | null): boolean {
    const el = target as HTMLElement | null;
    if (!el || typeof el.closest !== 'function') return false;
    const field = el.closest(EDITABLE) as any;
    if (!field) return false;
    if (field.tagName === 'SELECT') return true;
    return String(field.value ?? field.textContent ?? '').trim() !== '';
}

interface ListRow {
    isFolder?: boolean;
    isDivider?: boolean;
    node?: any;
}

/** Conversation ids of the rows the side panel lists, in its order. */
export function listedConversationIds(rows: ReadonlyArray<ListRow>): string[] {
    const out: string[] = [];
    for (const row of rows) {
        const id = row.node?.conversation?.id;
        if (!row.isFolder && !row.isDivider && typeof id === 'string') out.push(id);
    }
    return out;
}

/** Every conversation id in the tree, in order, as if all folders were open. */
export function allConversationIds(nodes: ReadonlyArray<any>): string[] {
    const out: string[] = [];
    const seen = new Set<any>();
    const walk = (list: ReadonlyArray<any>, depth: number) => {
        if (depth > 20) return;
        for (const node of list || []) {
            if (!node || seen.has(node)) continue;
            seen.add(node);
            const id = node.conversation?.id;
            if (typeof id === 'string') out.push(id);
            if (node.children?.length) walk(node.children, depth + 1);
        }
    };
    walk(nodes, 0);
    return out;
}

/**
 * The conversation one step from `currentId`, or null at either end.  Uses
 * the listed rows; a current conversation hidden in a collapsed folder
 * steps by the full order instead.  With no current conversation in
 * either, a step starts at the near end of the list.
 */
export function stepConversationId(
    visible: ReadonlyArray<string>, all: ReadonlyArray<string>,
    currentId: string | null | undefined, direction: number | undefined,
): string | null {
    if (direction !== 1 && direction !== -1) return null;
    const hidden = !!currentId && !visible.includes(currentId) && all.includes(currentId);
    const list = hidden ? all : visible;
    if (list.length === 0) return null;
    const at = currentId ? list.indexOf(currentId) : -1;
    if (at < 0) return direction > 0 ? list[0] : list[list.length - 1];
    return list[at + direction] ?? null;
}
