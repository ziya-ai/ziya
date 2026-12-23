/**
 * Loading an old conversation's body from the server, retried while the
 * user still has it selected.
 *
 * A conversation whose body is not in the local store is fetched from
 * GET /chats/{id} when it is opened (ChatContext.loadConversation).  One
 * attempt that timed out (20 s, during a server pause) or got a 5xx left
 * the view on its placeholder until the next periodic sync, 30 s later,
 * and that fetch could miss too: minutes on a loaded server (2026-12-22).
 * A 404 is an answer and is not retried.
 */
import { getChatResult } from '../api/conversationSyncApi';

type LoadedChat = Extract<Awaited<ReturnType<typeof getChatResult>>, { ok: true }>['chat'];

/** Waits between attempts: four attempts in all. */
export const SERVER_LOAD_RETRY_DELAYS_MS: readonly number[] = [1500, 4000, 10000];

const wait = (ms: number) => new Promise<void>(resolve => setTimeout(resolve, ms));

/**
 * The chat, or null when the server has none, when every attempt failed,
 * or when `stillWanted()` turned false (another conversation was opened).
 * Never throws.
 */
export async function getChatWithRetry(
    projectId: string, chatId: string, stillWanted: () => boolean,
    delaysMs: readonly number[] = SERVER_LOAD_RETRY_DELAYS_MS,
): Promise<LoadedChat | null> {
    for (let attempt = 0; ; attempt++) {
        let why = '';
        try {
            const r = await getChatResult(projectId, chatId);
            if (r.ok) return r.chat;
            if (r.kind === 'absent') return null;
            why = `HTTP ${r.status}`;
        } catch (e) {
            why = e instanceof Error ? e.message : String(e);
        }
        const id = chatId.slice(0, 8);
        if (attempt >= delaysMs.length || !stillWanted()) {
            console.warn(`⚠️ Server lazy-load of ${id} gave up after ${attempt + 1} attempt(s): ${why}`);
            return null;
        }
        console.warn(`⚠️ Server lazy-load of ${id} failed (${why}); retrying in ${delaysMs[attempt]}ms`);
        await wait(delaysMs[attempt]);
        if (!stillWanted()) return null;
    }
}
