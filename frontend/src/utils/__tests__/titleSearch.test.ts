/**
 * Title matches computed in the browser, shown before the server's message
 * search returns (utils/titleSearch.ts).
 *
 * A server search over a 486 MB project took 6-17 s, during which the
 * sidebar showed nothing.  Every conversation's title is already in memory,
 * and a title match is the top-ranked kind of result, so those are listed
 * at once.
 */
import {
    titleSearchResults, mergeTitleHits,
    TITLE_WEIGHT, MIN_CONTENT_QUERY_LENGTH, SEARCH_RESULT_LIMIT,
} from '../titleSearch';
import { Conversation, SearchResult } from '../types';
import * as fs from 'fs';
import * as path from 'path';

const conv = (id: string, title: string, extra: Partial<Conversation> & { lastActiveAt?: number } = {}): Conversation => ({
    id, title, messages: [], lastAccessedAt: null, isActive: true, projectId: 'p1', ...extra,
} as Conversation);

const ids = (rs: SearchResult[]) => rs.map(r => r.conversationId);

describe('titleSearchResults', () => {
    const convs = [
        conv('a', 'Renderer death on search', { lastActiveAt: 300 }),
        conv('b', 'renderer\tDEATH follow-up', { lastActiveAt: 100, folderId: 'f1' }),
        conv('c', 'Unrelated', { lastActiveAt: 200 }),
        conv('d', 'Renderer death elsewhere', { lastActiveAt: 400, projectId: 'p2' }),
        conv('e', 'Renderer death deleted', { lastActiveAt: 500, isActive: false }),
        conv('f', 'Renderer death undated'),
    ];

    it('matches titles with the search pattern: case-insensitive, any whitespace run', () => {
        expect(ids(titleSearchResults(convs, 'renderer death'))).toEqual(['d', 'a', 'b', 'f']);
        expect(titleSearchResults(convs, 'no such title')).toEqual([]);
    });

    it('returns nothing for a blank query', () => {
        expect(titleSearchResults(convs, '   ')).toEqual([]);
    });

    it('skips deleted conversations and, when scoped, other projects', () => {
        const scoped = titleSearchResults(convs, 'renderer death', { projectId: 'p1' });
        expect(ids(scoped)).toEqual(['a', 'b', 'f']);
        expect(ids(titleSearchResults(convs, 'deleted'))).toEqual([]);
    });

    it('orders by activity; oldest puts undated last', () => {
        expect(ids(titleSearchResults(convs, 'renderer death', { sort: 'newest' })))
            .toEqual(['d', 'a', 'b', 'f']);
        expect(ids(titleSearchResults(convs, 'renderer death', { sort: 'oldest' })))
            .toEqual(['b', 'a', 'd', 'f']);
    });

    it('produces the shape the result list renders', () => {
        const [r] = titleSearchResults(convs, 'follow-up');
        expect(r).toEqual({
            conversationId: 'b', conversationTitle: 'renderer\tDEATH follow-up',
            folderId: 'f1', projectId: 'p1', matches: [], totalMatches: 1,
            relevanceScore: TITLE_WEIGHT, lastActivityAt: 100, lastAccessedAt: 100,
        });
    });

    it('lists a conversation once and tolerates a record without a title', () => {
        const odd = [conv('a', 'dup'), conv('a', 'dup'), { ...conv('x', 'dup'), title: undefined as any }];
        expect(ids(titleSearchResults(odd, 'dup'))).toEqual(['a']);
    });
});

describe('mergeTitleHits', () => {
    const hit = (id: string): SearchResult => ({
        conversationId: id, conversationTitle: id, matches: [], totalMatches: 1, lastAccessedAt: 0,
    });

    it('appends title matches the server left out, without duplicating the rest', () => {
        const server = [hit('s1'), hit('t1')];
        expect(ids(mergeTitleHits(server, [hit('t1'), hit('t2')]))).toEqual(['s1', 't1', 't2']);
    });

    it('returns the server list itself when nothing is missing', () => {
        const server = [hit('s1'), hit('t1')];
        expect(mergeTitleHits(server, [hit('t1')])).toBe(server);
    });
});

describe('constants shared with the server', () => {
    const repo = path.join(__dirname, '..', '..', '..', '..');
    const py = fs.readFileSync(path.join(repo, 'app', 'storage', 'chat_search.py'), 'utf8');
    const api = fs.readFileSync(path.join(repo, 'app', 'api', 'chats.py'), 'utf8');

    it('TITLE_WEIGHT is the server scorer\'s', () => {
        const m = py.match(/^TITLE_WEIGHT = ([0-9.]+)$/m);
        expect(m).not.toBeNull();
        expect(Number(m![1])).toBe(TITLE_WEIGHT);
    });

    it('SEARCH_RESULT_LIMIT is the endpoint\'s default limit', () => {
        const m = api.match(/limit: int = Query\((\d+), ge=1, le=1000\)/);
        expect(m).not.toBeNull();
        expect(Number(m![1])).toBe(SEARCH_RESULT_LIMIT);
    });

    it('one-character queries do not reach the message search', () => {
        expect(MIN_CONTENT_QUERY_LENGTH).toBe(2);
    });
});
