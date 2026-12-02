/**
 * Automatically added context files.
 *
 * Two lists hold them.  The tab's own (FolderContext autoAddedFiles) records
 * files this tab checked on the system's behalf.  The chat record's
 * (_autoAddedFiles, app/utils/auto_context.py) records files the
 * conversation wrote; every prompt is built from it, whatever the tab has
 * checked.  The "Remove N auto-added" button counts and clears both.
 */

export interface AutoContextFile { path: string; tokens: number; }
export interface AutoContextView { files: AutoContextFile[]; tokens: number; }

/**
 * Fired on window after the conversation record's list is cleared, so every
 * button reading it (each keeps its own copy) reads it again.
 */
export const AUTO_CONTEXT_CHANGED = 'autoContextChanged';

const EMPTY: AutoContextView = { files: [], tokens: 0 };

const base = (projectId: string, conversationId: string) =>
    `/api/v1/projects/${encodeURIComponent(projectId)}/chats/${encodeURIComponent(conversationId)}/auto-context`;

/** The conversation's automatically added files; empty on any failure. */
export async function fetchAutoContext(projectId: string, conversationId: string): Promise<AutoContextView> {
    try {
        const res = await fetch(base(projectId, conversationId));
        if (!res.ok) return EMPTY;
        const body = await res.json();
        if (!body || !Array.isArray(body.files)) return EMPTY;
        const files = body.files.filter((f: any) => f && typeof f.path === 'string')
            .map((f: any) => ({ path: f.path, tokens: typeof f.tokens === 'number' ? f.tokens : 0 }));
        return { files, tokens: typeof body.tokens === 'number' ? body.tokens : 0 };
    } catch {
        return EMPTY;
    }
}

/** Remove them from the conversation record.  Rejects when the server refuses. */
export async function clearAutoContext(
    projectId: string, conversationId: string,
): Promise<{ removed: string[]; tokens: number }> {
    const res = await fetch(base(projectId, conversationId), { method: 'DELETE' });
    if (!res.ok) throw new Error(`auto-context DELETE failed: ${res.status}`);
    return res.json();
}

/**
 * Of the files a backend sync added, those to remember as auto-added: not
 * already checked (the user's own selection keeps its standing), and not
 * added by the model on purpose with context_add_file.
 */
export function backendAutoAdded(
    added: ReadonlyArray<string>,
    checkedBefore: ReadonlyArray<unknown>,
    reason: string | undefined,
): string[] {
    if (reason === 'model_context_management') return [];
    const had = new Set(checkedBefore.map(String));
    const out: string[] = [];
    for (const p of added) {
        if (typeof p !== 'string' || !p || had.has(p) || out.includes(p)) continue;
        out.push(p);
    }
    return out;
}

/**
 * The checked keys (files and folders) that are in context by the user's or
 * the model's choice: everything checked that is not automatically added.
 * "Remove all files" is offered only when this is non-empty.
 */
export function userSelectedKeys(
    checked: ReadonlyArray<unknown>,
    autoAddedPaths: ReadonlyArray<string>,
): string[] {
    const auto = new Set(autoAddedPaths);
    return checked.map(String).filter(k => k && !auto.has(k));
}

/**
 * Every file "Remove all files" takes out of context, each once: the
 * checked selection expanded to files, and the auto-added files, which
 * include ones only the conversation record holds.
 */
export function allContextFiles(
    checkedFiles: ReadonlyArray<string>,
    autoAddedPaths: ReadonlyArray<string>,
): string[] {
    const out = new Set(checkedFiles);
    for (const p of autoAddedPaths) out.add(p);
    return Array.from(out);
}

/**
 * What the button offers to remove: the tab's list and the conversation
 * record's, each file once.  A file's size is the tab's figure when it has
 * one, else the server's.
 */
export function autoAddedSummary(
    tab: ReadonlySet<string>,
    server: ReadonlyArray<AutoContextFile>,
    tabTokens: (path: string) => number,
): { paths: string[]; tokens: number } {
    const serverTokens = new Map(server.map(f => [f.path, f.tokens] as [string, number]));
    const paths = Array.from(tab);
    for (const f of server) {
        if (!tab.has(f.path) && !paths.includes(f.path)) paths.push(f.path);
    }
    let tokens = 0;
    for (const p of paths) {
        const local = tabTokens(p);
        tokens += local > 0 ? local : Math.max(0, serverTokens.get(p) ?? 0);
    }
    return { paths, tokens };
}
