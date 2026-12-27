/**
 * @jest-environment jsdom
 *
 * A tab attaches to a running server-started turn only when its
 * conversation is on screen.  The others it watches: it tells the server
 * so, draws the row's spinner from the running-turn poll, and fetches the
 * saved answer when the turn ends.
 *
 * Death report of 2026-12-26: a tab with 8 sends and 135 attaches since
 * load followed 93 turns (81 MB of stream text) and died at 3.6 GB of heap.
 *
 * Hops: poll statuses -> unattachedServerTurnIds -> POST /api/chat/turns/watch;
 * poll event -> serverWaitStore running set -> MUIChatHistory rows;
 * poll event -> unattachedServerTurnOwners -> ChatContext's settle list.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  ACTIVE_CHAT_TURNS_EVENT, TURN_WATCH_MAX_IDS, backgroundReattachCandidates,
  postTurnWatch, serverTurnCandidates, unattachedServerTurnIds,
} from '../chatTurnReattach';
import * as store from '../serverWaitStore';
import { unattachedServerTurnOwners } from '../backendCreatedConversations';

const turn = (id: string, over: Record<string, unknown> = {}): any => ({
  conversation_id: id, turn_id: `t-${id}`, active: true, server_authored: true,
  held: false, cancelled: false, error: null, started_at: 1, finished_at: null,
  subscribers: 0, buffered_frames: 0, dropped_frames: 0, ...over,
});
const convs = ['a', 'b', 'c', 'viewed'].map(id => ({ id, messages: [] as any[], projectId: id === 'c' ? 'p2' : undefined }));

describe('unattachedServerTurnIds', () => {
  it('names known running server turns that are off screen and not streaming here', () => {
    const known = serverTurnCandidates(
      [turn('a'), turn('b'), turn('viewed'), turn('a'), turn('gone'), turn('c', { server_authored: false })],
      convs);
    expect(unattachedServerTurnIds(known, 'viewed', id => id === 'b')).toEqual(['a']);
    expect(unattachedServerTurnIds(known, null, () => false)).toEqual(['a', 'b', 'viewed']);
  });
});

describe('the reload sweep', () => {
  it('leaves a running server turn to the poll and still takes a browser-started one', () => {
    const out = backgroundReattachCandidates(
      [turn('a'), turn('b', { server_authored: false }), turn('c', { active: false })], 'viewed', convs);
    expect(out.map(c => c.status.conversation_id)).toEqual(['b', 'c']);
  });
});

describe('postTurnWatch', () => {
  it('posts the ids, capped, and nothing for an empty list', async () => {
    const fetchMock = jest.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({}) });
    (global as any).fetch = fetchMock;
    postTurnWatch([]);
    expect(fetchMock).not.toHaveBeenCalled();
    const ids = Array.from({ length: TURN_WATCH_MAX_IDS + 5 }, (_, i) => `c${i}`);
    postTurnWatch(ids);
    await Promise.resolve();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/chat/turns/watch');
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body).conversation_ids).toEqual(ids.slice(0, TURN_WATCH_MAX_IDS));
  });

  it('does not throw when the request fails', async () => {
    (global as any).fetch = jest.fn().mockRejectedValue(new Error('down'));
    expect(() => postTurnWatch(['a'])).not.toThrow();
    await new Promise(resolve => setTimeout(resolve, 0));
  });
});

describe('the running set the list reads', () => {
  const poll = (statuses: any) =>
    window.dispatchEvent(new CustomEvent(ACTIVE_CHAT_TURNS_EVENT, { detail: { statuses } }));
  beforeEach(() => store._resetServerWaitForTests());

  it('follows the poll: running server turns only, same set while nothing changes', () => {
    expect(store.getServerRunningIds().size).toBe(0);
    poll([turn('a'), turn('b', { server_authored: false }), turn('c', { active: false })]);
    const first = store.getServerRunningIds();
    expect(Array.from(first)).toEqual(['a']);
    poll([turn('a')]);
    expect(store.getServerRunningIds()).toBe(first);
    poll([]);
    expect(store.getServerRunningIds().size).toBe(0);     // the turn ended
  });

  it('unionIds adds them to the tab\'s own set and keeps it when there is nothing to add', () => {
    const own = new Set(['x']);
    expect(store.unionIds(own, new Set())).toBe(own);
    expect(store.unionIds(own, new Set(['x']))).toBe(own);
    expect(Array.from(store.unionIds(own, new Set(['a']))).sort()).toEqual(['a', 'x']);
    expect(Array.from(own)).toEqual(['x']);
  });
});

describe('unattachedServerTurnOwners', () => {
  it('maps each new running server turn of a held conversation to its project', () => {
    const out = unattachedServerTurnOwners(
      [turn('a'), turn('c'), turn('b'), turn('gone'), turn('viewed', { active: false }),
        turn('viewed', { server_authored: false })],
      convs, id => id === 'b', 'p1');
    expect(Array.from(out.entries()).sort()).toEqual([['a', 'p1'], ['c', 'p2']]);
  });

  it('does not walk the list when the poll names nothing new', () => {
    const walked = new Proxy([] as any[], { get() { throw new Error('walked'); } });
    expect(unattachedServerTurnOwners([turn('a')], walked, () => true, 'p1').size).toBe(0);
    expect(unattachedServerTurnOwners(null as any, walked, () => false, 'p1').size).toBe(0);
  });
});

describe('seams', () => {
  const read = (rel: string) => fs.readFileSync(path.join(__dirname, '..', '..', rel), 'utf8');

  it('the chat list draws rows from the union of both sets', () => {
    const src = read('components/MUIChatHistory.tsx');
    expect(src).toMatch(/streamingConversations: tabStreamingConversations/);
    expect(src).toMatch(/unionIds\(tabStreamingConversations, serverRunningIds\)/);
  });

  it('ChatContext puts unattached running turns on its settle list', () => {
    const src = read('context/ChatContext.tsx');
    const at = src.indexOf('const onActiveTurns = ');
    expect(at).toBeGreaterThan(0);
    const body = src.slice(at, src.indexOf('window.addEventListener(ACTIVE_CHAT_TURNS_EVENT', at));
    expect(body).toMatch(/unattachedServerTurnOwners\(/);
    expect(body).toMatch(/unsettled\.set\(/);
    expect(body.indexOf('unattachedServerTurnOwners(')).toBeLessThan(body.indexOf('settleCreated('));
  });
});
