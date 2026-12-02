/**
 * Messages for a conversation that lives in another project.
 *
 * addMessageToConversation creates a record when the target id is not in
 * React state -- right for a brand-new chat, wrong for a conversation that
 * is merely absent because the user switched project (PROJECT_CLEAR empties
 * the list).  That path cloned conversations into the viewed project under
 * the same id: a turn finishing after the switch left a 1-message "New
 * Conversation" there, and a send from a pane still pointing at the old id
 * grew a separate conversation sharing it (2026-10-03..07).  Such a message
 * belongs to the conversation's home project, and is written there.
 */
import { isDuplicateMessage, DedupMessage } from './messageDedup';
import { outcomeOfTurnStatus } from './unreadOutcome';

/** The home project to route to, or null to handle the message normally. */
export function foreignHomeProject(
    conversationId: string,
    homes: ReadonlyMap<string, string>,
    viewingProjectId: string | null | undefined,
    inState: boolean,
): string | null {
    if (inState || !viewingProjectId) return null;
    const home = homes.get(conversationId);
    return home && home !== viewingProjectId ? home : null;
}

/** Whether ``message`` is already in ``existing``.  Beyond isDuplicateMessage:
 *  a non-human message with identical text, since a server-run turn saves
 *  the reply under its own id and this copy carries a newly minted one. */
export function alreadyInRecord(
    message: DedupMessage, existing: readonly DedupMessage[], mintedId?: string,
): boolean {
    if (isDuplicateMessage(message, existing, mintedId)) return true;
    return message.role !== 'human'
        && existing.some(m => m.role === message.role && m.content === message.content);
}

export interface HomeAppendDeps {
    readLocal(id: string): Promise<any>;
    readServer(projectId: string, id: string): Promise<any>;
    saveLocal(conv: any): Promise<void>;
    push(projectId: string, conv: any): Promise<void>;
    hold(id: string, message: any): void;
}

export type HomeAppendOutcome = 'appended' | 'duplicate' | 'held';

const complete = (c: any): boolean => !!c && Array.isArray(c.messages) && !c._isShell;

/** Append ``message`` to the conversation in its home project. */
export async function appendToHomeProject(
    id: string,
    homeProjectId: string,
    message: any,
    deps: HomeAppendDeps,
    mintedId?: string,
    now: number = Date.now(),
): Promise<HomeAppendOutcome> {
    let base: any = await deps.readLocal(id).catch(() => null);
    let fromLocal = complete(base);
    if (!fromLocal) {
        base = await deps.readServer(homeProjectId, id).catch(() => null);
    }
    if (!complete(base)) {
        deps.hold(id, message);
        return 'held';
    }
    if (alreadyInRecord(message, base.messages, mintedId)) return 'duplicate';
    const updated = {
        ...base,
        messages: [...base.messages, message],
        projectId: base.projectId || homeProjectId,
        hasUnreadResponse: message.role === 'assistant' || !!base.hasUnreadResponse,
        ...(message.role === 'assistant'
            ? { unreadOutcome: outcomeOfTurnStatus((message as { turnStatus?: string }).turnStatus) } : {}),
        lastActiveAt: now,
        _version: now,
        _isShell: false,
        _fullMessageCount: undefined,
    };
    // A server record is not written to IndexedDB: its shape is the server's,
    // and the next sync of the home project pulls it in properly.
    if (fromLocal) await deps.saveLocal(updated);
    await deps.push(homeProjectId, updated);
    return 'appended';
}
