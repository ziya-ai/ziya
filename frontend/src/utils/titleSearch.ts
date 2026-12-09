/**
 * Title matches for the sidebar search, from the conversations already in
 * memory.
 *
 * The message-body search runs on the server and reads chat files; on a
 * large history it takes seconds.  The sidebar already holds every
 * conversation's title, and a title match is the highest-ranked kind of
 * result (TITLE_WEIGHT below), so those are shown at once and the server's
 * results replace them when they arrive.
 */
import { Conversation, SearchResult } from './types';
import { buildSearchPattern } from './searchPattern';
import { conversationActivityAt } from './chatTreeRecency';

/** Score of a title-only match.  Same value as TITLE_WEIGHT in
 *  app/storage/chat_search.py and in db.ts's local scan. */
export const TITLE_WEIGHT = 8.0;

/** Queries shorter than this search titles only.  One character matches
 *  nearly every message of every conversation, and each such query made
 *  the server read the whole history. */
export const MIN_CONTENT_QUERY_LENGTH = 2;

/** Most conversations one server search returns (the `limit` parameter). */
export const SEARCH_RESULT_LIMIT = 200;

export interface TitleSearchOptions {
    /** When set, only conversations of this project. */
    projectId?: string;
    sort?: 'relevance' | 'newest' | 'oldest';
}

export function titleSearchResults(
    conversations: ReadonlyArray<Conversation>,
    query: string,
    options: TitleSearchOptions = {},
): SearchResult[] {
    const pattern = buildSearchPattern(query, { global: false });
    if (!pattern) return [];
    const results: SearchResult[] = [];
    const seen = new Set<string>();
    for (const conv of conversations) {
        if (!conv || conv.isActive === false || seen.has(conv.id)) continue;
        if (options.projectId && conv.projectId !== options.projectId) continue;
        if (typeof conv.title !== 'string' || !pattern.test(conv.title)) continue;
        seen.add(conv.id);
        const activity = conversationActivityAt(conv);
        results.push({
            conversationId: conv.id,
            conversationTitle: conv.title,
            folderId: conv.folderId,
            projectId: conv.projectId,
            matches: [],
            totalMatches: 1,
            relevanceScore: TITLE_WEIGHT,
            lastActivityAt: activity,
            lastAccessedAt: conv.lastAccessedAt || activity,
        });
    }
    const age = (r: SearchResult) => r.lastActivityAt ?? 0;
    if (options.sort === 'oldest') {
        // 0 means unknown; those go last, as in the server's ordering.
        results.sort((a, b) => (age(a) || Infinity) - (age(b) || Infinity));
    } else {
        // Every score is equal, so relevance order is newest first.
        results.sort((a, b) => age(b) - age(a));
    }
    return results;
}

/**
 * The server's results, followed by any title match they do not include.
 * The server cuts its list at SEARCH_RESULT_LIMIT, and a conversation not
 * yet synced is not on the server at all; neither may drop out of a list
 * that was already showing it.
 */
export function mergeTitleHits(server: SearchResult[], titleHits: SearchResult[]): SearchResult[] {
    const have = new Set(server.map(r => r.conversationId));
    const missing = titleHits.filter(r => !have.has(r.conversationId));
    return missing.length > 0 ? [...server, ...missing] : server;
}
