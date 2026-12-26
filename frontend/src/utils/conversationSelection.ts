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
 *  - the scope the file tree's checkboxes apply to (design/context-scopes.md,
 *    step 5): Tab (an overlay), Conversation, or the list of the
 *    conversation's Folder or of the Project, which is then what the tree
 *    shows.
 */

/** What the conversation's folder and the project give it. */
export interface ScopeInfo {
    project: string[];
    /** The folder's files and those of every folder above it. */
    folder: string[];
    /** The nearest folder's alone: the list the Folder scope edits. */
    folderOwn: string[];
    folderId: string | null;
    folderName: string | null;
}
export type EditScope = 'conversation' | 'folder' | 'project';
export type FileScope = EditScope | 'tab';
export type ScopeOrigin = 'tab' | 'folder' | 'project';
export const NO_SCOPES: ScopeInfo = { project: [], folder: [], folderOwn: [], folderId: null, folderName: null };

export interface SelectionView {
    /** The stored selection; null when none was ever stored. */
    selection: string[] | null;
    /** Files on the conversation's record, with owner. */
    record: { path: string; owner: string }[];
    /** What a file tree checks: selection, then the record's files. */
    shown: string[];
    /** Folder and project files. */
    scopes: ScopeInfo;
    /** Folder or project files this conversation leaves out. */
    excluded: string[];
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

const strs = (v: unknown): string[] => (Array.isArray(v) ? v.filter(isStr) : []);

function parseView(body: any): SelectionView | null {
    if (!body || !Array.isArray(body.shown)) return null;
    const s = body.scopes || {};
    return {
        selection: Array.isArray(body.selection) ? body.selection.filter(isStr) : null,
        record: Array.isArray(body.record)
            ? body.record.filter((r: any) => r && isStr(r.path)).map((r: any) => ({ path: r.path, owner: String(r.owner || 'user') }))
            : [],
        shown: body.shown.filter(isStr),
        scopes: {
            project: strs(s.project), folder: strs(s.folder), folderOwn: strs(s.folderOwn),
            folderId: isStr(s.folderId) ? s.folderId : null,
            folderName: isStr(s.folderName) ? s.folderName : null,
        },
        excluded: strs(body.excluded),
    };
}

/** The conversation's selection view; null when it has no record or the read fails. */
export async function fetchSelection(projectId: string, conversationId: string): Promise<SelectionView | null> {
    try {
        const res = await fetch(url(projectId, conversationId));
        if (!res.ok) return null;
        return parseView(await res.json());
    } catch {
        return null;
    }
}

/** Replace the files of the conversation's folder or of the project.
 *  The conversation's view afterwards; null when the server did not take it. */
export async function saveScopeFiles(
    projectId: string, conversationId: string, scope: 'folder' | 'project', files: string[],
): Promise<SelectionView | null> {
    try {
        const res = await fetch(url(projectId, conversationId).replace(/selection$/, 'scope-files'), {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ scope, files }),
        });
        return res.ok ? parseView(await res.json()) : null;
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
    const scopes = view.scopes ?? NO_SCOPES;
    const left = new Set(view.excluded ?? []);
    // In a folder that has files of its own, a conversation starts from the
    // folder's and the project's, not from what this tab had checked.
    const out = scopes.folder.length > 0 ? [] : carried.slice();
    for (const r of view.record) if (!out.includes(r.path)) out.push(r.path);
    for (const p of [...scopes.project, ...scopes.folder]) {
        if (!left.has(p) && !out.includes(p)) out.push(p);
    }
    return out;
}

// ── tab state ─────────────────────────────────────────────────────────────

let bound: string | null = null;
let synced: string[] = [];
let paused = false;
let version = 0;
const listeners = new Set<() => void>();
// What the checkboxes apply to, when not the conversation (or the tab).
let editScope: EditScope = 'conversation';
let scopeInfo: ScopeInfo = NO_SCOPES;
// While a folder or project list is in the tree: the conversation's own
// files (what a send carries) and the list as the server last knew it.
let ownFiles: string[] = [];
let scopeSynced: string[] = [];
let tabRequested = false;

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

export const editScopeNow = (): EditScope => editScope;
export function setEditScope(scope: EditScope): void {
    if (editScope === scope) return;
    editScope = scope;
    emit();
}
/** Tab when this tab has its own changes for the conversation. */
export const currentScope = (conversationId: string | null): FileScope =>
    (getOverlay(conversationId) ? 'tab' : editScope);

export const scopeInfoNow = (): ScopeInfo => scopeInfo;
export function setScopeInfo(info: ScopeInfo): void {
    scopeInfo = info;
    emit();
}

/** A folder or project list is now in the tree. */
export function beginScopeEdit(own: string[], list: string[]): void {
    ownFiles = own.slice();
    scopeSynced = list.slice();
}
export const ownFilesNow = (): string[] => ownFiles;
export const scopeSyncedNow = (): string[] => scopeSynced;
export function setScopeSynced(files: string[]): void { scopeSynced = files.slice(); }

/** Tab was chosen while a folder or project list was in the tree: it
 *  starts once the conversation's own files are back. */
export function requestTabAfterLoad(): void { tabRequested = true; }
export function takeTabRequest(): boolean {
    const was = tabRequested;
    tabRequested = false;
    return was;
}

/** The files a turn carries.  While a folder or project list is in the
 *  tree that is the conversation's own files, not the list. */
export function turnFiles(conversationId: string | null | undefined, checkedItems: string[]): string[] {
    if (conversationId && conversationId === bound && editScope !== 'conversation') return ownFiles.slice();
    return checkedItems;
}

/** Where a checked file comes from when it is not the conversation's own. */
export function scopeOrigins(conversationId: string | null, checked: string[]): Record<string, ScopeOrigin> {
    const out: Record<string, ScopeOrigin> = {};
    if (!conversationId || conversationId !== bound || editScope !== 'conversation') return out;
    for (const p of scopeInfo.project) out[p] = 'project';
    for (const p of scopeInfo.folder) out[p] = 'folder';
    const overlay = overlays[conversationId];
    if (overlay) for (const p of checked) if (!overlay.base.includes(p)) out[p] = 'tab';
    return out;
}

/** What a turn for `conversationId` tells the server about the selection;
 *  null when this tab's checked files are not that conversation's. */
export function requestSelection(conversationId: string | null | undefined, checkedItems: string[]): RequestSelection | null {
    if (!conversationId || paused || conversationId !== bound) return null;
    if (editScope !== 'conversation') {
        return { conversation_id: conversationId, files: ownFiles.slice(), removed: [] };
    }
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
    editScope = 'conversation';
    scopeInfo = NO_SCOPES;
    ownFiles = [];
    scopeSynced = [];
    tabRequested = false;
    listeners.clear();
    try { sessionStorage.removeItem(OVERLAY_KEY); } catch { /* none */ }
}
