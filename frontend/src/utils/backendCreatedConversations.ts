/**
 * Conversations a tool created on the server during a turn (chat_spawn,
 * chat_fork).
 *
 * The full server sync is skipped while a conversation in this tab is
 * streaming, and the conversation that called the tool is.  These helpers
 * let ChatContext fetch just the conversations the tool result names and
 * add them to the list.  Adding never replaces a conversation already in
 * the list, which is what makes it safe mid-stream.
 */
import type { Conversation } from './types';
import { applyHydratedChat } from './syncMerge';

/**
 * Ids named by a tool result that this tab does not have: the `children`
 * of chat_spawn and the `conversation` of chat_fork.  chat_rename and
 * chat_move also return `conversation`, for one the tab already has.
 */
export function createdConversationIds(result: any, known: ReadonlySet<string>): string[] {
    if (!result || typeof result !== 'object') return [];
    const named: unknown[] = [];
    if (Array.isArray(result.children)) {
        for (const child of result.children) named.push(child?.conversationId);
    }
    named.push(result.conversation?.conversationId);
    const out: string[] = [];
    for (const id of named) {
        if (typeof id !== 'string' || id === '') continue;
        if (known.has(id) || out.includes(id)) continue;
        out.push(id);
    }
    return out;
}

/** The project the tool wrote the conversations to. */
export function createdConversationsProject(result: any, fallback: string): string {
    const pid = result?.projectId || result?.conversation?.projectId;
    return typeof pid === 'string' && pid ? pid : fallback;
}

/**
 * The in-memory record for a full server chat this tab has no copy of.
 * Built by the function bulk hydration uses, so the two cannot drift.
 */
export function conversationFromServerChat(full: any, projectId: string): Conversation {
    return applyHydratedChat({ id: full.id, messages: [], _version: 0 }, full, projectId) as Conversation;
}

/**
 * `prev` plus the incoming conversations it does not hold.  Returns `prev`
 * itself when nothing is added.
 */
export function addMissingConversations(prev: Conversation[], incoming: Conversation[]): Conversation[] {
    const have = new Set(prev.map(c => c.id));
    const added: Conversation[] = [];
    for (const conv of incoming) {
        if (!conv?.id || have.has(conv.id)) continue;
        have.add(conv.id);
        added.push(conv);
    }
    return added.length === 0 ? prev : [...prev, ...added];
}

/**
 * A chat_rename or chat_move result applied to the conversation it names:
 * the title for a rename, the folder for a move, nothing else.  Messages
 * and _version are left alone, so this is safe for a conversation that is
 * streaming.  Returns `prev` itself when nothing changes.
 */
export function applyOrganizedMetadata(prev: Conversation[], tool: unknown, result: any): Conversation[] {
    const conv = result?.conversation;
    const id = conv?.conversationId;
    if (typeof id !== 'string' || id === '') return prev;
    const name = String(tool || '').replace(/^mcp_/, '');
    let changed = false;
    const next = prev.map(c => {
        if (c.id !== id) return c;
        if (name === 'chat_rename') {
            if (typeof conv.title !== 'string' || !conv.title.trim() || c.title === conv.title) return c;
            changed = true;
            return { ...c, title: conv.title };
        }
        if (name === 'chat_move') {
            const folder = conv.folderId;
            if (folder !== null && typeof folder !== 'string') return c;
            if (((c as any).folderId ?? null) === folder) return c;
            changed = true;
            return { ...c, folderId: folder } as Conversation;
        }
        return c;
    });
    return changed ? next : prev;
}

/** Children of a chat_spawn result whose first turn started. */
export function startedChildIds(result: any): string[] {
    if (!Array.isArray(result?.children)) return [];
    return result.children
        .filter((c: any) => c && typeof c.conversationId === 'string' && c.conversationId && c.turnId)
        .map((c: any) => c.conversationId as string);
}

/**
 * Of the created conversations still being watched, those whose turn the
 * server is no longer running and that are not streaming in this tab.
 */
export function settledCreatedIds(
    pending: ReadonlyArray<string>,
    activeOnServer: ReadonlySet<string>,
    streamingHere: ReadonlySet<string>,
): string[] {
    return pending.filter(id => !activeOnServer.has(id) && !streamingHere.has(id));
}

/** The record ends with an assistant message that is not a checkpoint. */
export function answerLanded(full: any): boolean {
    const msgs = Array.isArray(full?.messages) ? full.messages : [];
    const last = msgs[msgs.length - 1];
    return !!last && last.role === 'assistant' && last.turnStatus !== 'streaming';
}

/**
 * The list with one conversation replaced by its finished server record.
 * Returns `prev` itself unless all of these hold: the conversation is in
 * the list and not streaming in this tab, the server record ends with a
 * finished answer, and the local copy is not newer.  Local messages the
 * server record lacks are kept (applyHydratedChat).
 */
export function refreshSettledConversation(
    prev: Conversation[],
    full: any,
    projectId: string,
    ctx: { streamingHere: boolean; viewed: boolean },
): Conversation[] {
    if (ctx.streamingHere || !full?.id || !answerLanded(full)) return prev;
    const at = prev.findIndex(c => c.id === full.id);
    if (at < 0) return prev;
    const local = prev[at];
    const next = applyHydratedChat(local, full, projectId);
    if (next === local) return prev;
    const out = prev.slice();
    out[at] = (ctx.viewed ? { ...next, hasUnreadResponse: false } : next) as Conversation;
    return out;
}

/**
 * Conversations with a running server-started turn that this tab does not
 * hold and has not given up on.  The tool-result pull is one attempt in one
 * tab; the running-turn poll names these in every tab, every few seconds.
 */
export function unknownServerTurnIds(
    statuses: ReadonlyArray<any>,
    known: ReadonlySet<string>,
    givenUp: ReadonlySet<string>,
    max: number = 32,
): string[] {
    if (!Array.isArray(statuses)) return [];
    const out: string[] = [];
    for (const s of statuses) {
        if (!s || !s.active || !s.server_authored) continue;
        const id = s.conversation_id;
        if (typeof id !== 'string' || id === '') continue;
        if (known.has(id) || givenUp.has(id) || out.includes(id)) continue;
        out.push(id);
        if (out.length >= max) break;
    }
    return out;
}

/**
 * Running server-started turns of conversations this tab holds and is not
 * already following (`skip`), each with the project that owns it.  A tab
 * attaches only to the turn on screen, so the others' answers reach it
 * through the settle loop.  The list is walked only when the poll names a
 * turn `skip` does not cover.
 */
export function unattachedServerTurnOwners(
    statuses: ReadonlyArray<any>,
    conversations: ReadonlyArray<{ id: string; projectId?: string }>,
    skip: (conversationId: string) => boolean,
    fallbackProjectId: string,
): Map<string, string> {
    const out = new Map<string, string>();
    if (!Array.isArray(statuses)) return out;
    const wanted: string[] = [];
    for (const s of statuses) {
        if (!s || !s.active || !s.server_authored) continue;
        const id = s.conversation_id;
        if (typeof id !== 'string' || id === '' || wanted.includes(id) || skip(id)) continue;
        wanted.push(id);
    }
    if (wanted.length === 0) return out;
    const byId = new Map(conversations.map(c => [c.id, c]));
    for (const id of wanted) {
        const conv = byId.get(id);
        if (conv) out.set(id, conv.projectId || fallbackProjectId);
    }
    return out;
}

/**
 * Whether a server record belongs in the list of the project being viewed:
 * its own conversations and global ones.  bulk-get resolves ids across
 * projects, so a fetched record can be another project's.
 */
export function listedInProject(full: any, projectId: string): boolean {
    if (!full || typeof full !== 'object') return false;
    return !full.projectId || full.projectId === projectId || full.isGlobal === true;
}
