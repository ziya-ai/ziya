/**
 * The file selection belongs to the conversation (design/context-scopes.md,
 * step 4; server side in app/utils/conversation_selection.py).
 *
 * The file tree's checked files used to be one list per tab, sent with every
 * conversation the tab submitted.  They are now loaded from the conversation
 * the tab is showing and stored back on it.  This module holds what the tab
 * needs for that between renders:
 *
 *  - which conversation the checked files currently belong to (`bound`);
 *    null while a conversation is loading, so a send in that gap is not
 *    taken as its selection;
 *  - the set the server last knew for it (`synced`), from which a send or a
 *    save derives what the user unchecked;
 *  - window overlays: per conversation, changes kept to this tab.
 */

export interface SelectionView {
    /** The stored selection; null when none was ever stored. */
    selection: string[] | null;
    /** Files on the conversation's record, with owner. */
    record: { path: string; owner: string }[];
    /** What a file tree checks: selection, then the record's files. */
    shown: string[];
}

export interface RequestSelection {
    conversation_id: string;
    files: string[];
    removed?: string[];
    overlay?: { add: string[]; remove: string[] };
}

export interface Overlay { base: string[]; checked: string[]; }

const OVERLAY_KEY = 'ZIYA_CONTEXT_OVERLAYS';
const isStr = (v: unknown): v is string => typeof v === 'string' && v.length > 0;
const url = (projectId: string, conversationId: string) =>
    `/api/v1/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(conversationId)}/selection`;

/** The conversation's selection view; null when it has no record or the read fails. */
export async function fetchSelection(projectId: string, conversationId: string): Promise<SelectionView | null> {
    try {
        const res = await fetch(url(projectId, conversationId));
        if (!res.ok) return null;
        const body = await res.json();
        if (!body || !Array.isArray(body.shown)) return null;
        return {
            selection: Array.isArray(body.selection) ? body.selection.filter(isStr) : null,
            record: Array.isArray(body.record)
                ? body.record.filter((r: any) => r && isStr(r.path)).map((r: any) => ({ path: r.path, owner: String(r.owner || 'user') }))
                : [],
            shown: body.shown.filter(isStr),
        };
    } catch {
        return null;
    }
}

/** Store what the tree has checked.  False when the server did not take it. */
export async function saveSelection(
    projectId: string, conversationId: string, files: string[], removed: string[],
): Promise<boolean> {
    try {
        const res = await fetch(url(projectId, conversationId), {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ files, removed }),
        });
        return res.ok;
    } catch {
        return false;
    }
}

// ── pure ──────────────────────────────────────────────────────────────────

export function sameSet(a: string[], b: string[]): boolean {
    const sa = new Set(a);
    const sb = new Set(b);
    if (sa.size !== sb.size) return false;
    for (const v of sa) if (!sb.has(v)) return false;
    return true;
}

export function diffOverlay(base: string[], checked: string[]): { add: string[]; remove: string[] } {
    return {
        add: checked.filter(p => !base.includes(p)),
        remove: base.filter(p => !checked.includes(p)),
    };
}

/** The tab's files a conversation with no stored selection starts from:
 *  what is checked, without the previous conversation's system-owned files. */
export function carriedSelection(checked: string[], systemPaths: string[]): string[] {
    const system = new Set(systemPaths);
    return checked.filter(p => !system.has(p));
}

/** What the tree checks for a conversation just opened. */
export function shownFor(view: SelectionView | null, carried: string[]): string[] {
    if (view === null) return carried.slice();
    if (view.selection !== null) return view.shown.slice();
    const out = carried.slice();
    for (const r of view.record) if (!out.includes(r.path)) out.push(r.path);
    return out;
}

// ── tab state ─────────────────────────────────────────────────────────────

let bound: string | null = null;
let synced: string[] = [];
let paused = false;
let version = 0;
const listeners = new Set<() => void>();

function readOverlays(): Record<string, Overlay> {
    try {
        const parsed = JSON.parse(sessionStorage.getItem(OVERLAY_KEY) || '{}');
        return parsed && typeof parsed === 'object' ? parsed : {};
    } catch {
        return {};
    }
}
let overlays: Record<string, Overlay> = readOverlays();

function writeOverlays(): void {
    try { sessionStorage.setItem(OVERLAY_KEY, JSON.stringify(overlays)); } catch { /* quota */ }
}

function emit(): void {
    version += 1;
    listeners.forEach(l => l());
}

export function subscribeSelection(listener: () => void): () => void {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
}
export const selectionVersion = (): number => version;

/** The checked files now belong to `conversationId`; `syncedFiles` is what
 *  the server knows for it.  null: they belong to no conversation. */
export function bindSelection(conversationId: string | null, syncedFiles: string[] = []): void {
    bound = conversationId;
    synced = syncedFiles.slice();
    emit();
}
export const boundSelection = (): string | null => bound;
export const syncedSelection = (): string[] => synced;
export function setSynced(files: string[]): void { synced = files.slice(); }

/** While true (a project switch clears the tree) nothing is sent or saved. */
export function setSelectionPaused(value: boolean): void {
    if (paused === value) return;
    paused = value;
    emit();
}
export const selectionPaused = (): boolean => paused;

export const getOverlay = (conversationId: string | null): Overlay | null =>
    (conversationId && overlays[conversationId]) || null;

export function startOverlay(conversationId: string, checked: string[]): void {
    overlays = { ...overlays, [conversationId]: { base: checked.slice(), checked: checked.slice() } };
    writeOverlays();
    emit();
}

export function rememberOverlayChecked(conversationId: string, checked: string[]): void {
    const current = overlays[conversationId];
    if (!current) return;
    overlays = { ...overlays, [conversationId]: { base: current.base, checked: checked.slice() } };
    writeOverlays();
}

export function endOverlay(conversationId: string): void {
    const { [conversationId]: _gone, ...rest } = overlays;
    overlays = rest;
    writeOverlays();
    emit();
}

/** What a turn for `conversationId` tells the server about the selection;
 *  null when this tab's checked files are not that conversation's. */
export function requestSelection(conversationId: string | null | undefined, checkedItems: string[]): RequestSelection | null {
    if (!conversationId || paused || conversationId !== bound) return null;
    const overlay = overlays[conversationId];
    if (overlay) {
        return { conversation_id: conversationId, files: overlay.base.slice(), overlay: diffOverlay(overlay.base, checkedItems) };
    }
    return {
        conversation_id: conversationId,
        files: checkedItems.slice(),
        removed: synced.filter(p => !checkedItems.includes(p)),
    };
}

export function resetSelectionStateForTests(): void {
    bound = null;
    synced = [];
    paused = false;
    overlays = {};
    listeners.clear();
    try { sessionStorage.removeItem(OVERLAY_KEY); } catch { /* none */ }
}
