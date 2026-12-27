/**
 * A server-authored turn (app/utils/server_turn.py: started by the server,
 * saved to the record by the server) is attached to like any running turn.
 *
 * It used to be refused outright, because a reattach runs the send pipeline
 * and that saves an assistant message the server has already written.  Now
 * the browser's message carries the server's message id (the
 * X-Ziya-Server-Message-Id response header), so the record ends with one
 * message.  A FINISHED server-authored turn is still not replayed: its
 * answer is on the record and arrives through sync.
 */
import {
  decideReattach, backgroundReattachCandidates, serverTurnCandidates,
  stampServerMessageId, isLiveServerCheckpoint, fetchActiveChatTurns,
  ChatTurnStatus,
} from '../chatTurnReattach';
import { serverCheckpointIndex } from '../messageDedup';
import type { Message } from '../types';

const status = (over: Partial<ChatTurnStatus> = {}): ChatTurnStatus => ({
  conversation_id: 'c1', turn_id: 't1', active: true, held: false,
  cancelled: false, error: null, started_at: Date.now() / 1000,
  finished_at: null, subscribers: 0, buffered_frames: 3, dropped_frames: 0,
  ...over,
});

const human: Message = { role: 'human', content: 'q', _timestamp: Date.now() };
const peer: Message = { role: 'peer', content: '[Ziya: posted from conversation …]\n\nx' };
const checkpoint: Message = {
  id: 'srv-1', role: 'assistant', content: 'partial', turnStatus: 'streaming',
};

describe('decideReattach and server-authored turns', () => {
  it('control: the same turn without the flag is reattached', () => {
    expect(decideReattach(status(), [human], false, new Set()))
      .toEqual({ reattach: true, question: 'q', turnId: 't1' });
  });

  it('a running server-authored turn is reattached', () => {
    expect(decideReattach(status({ server_authored: true }), [human], false, new Set()))
      .toEqual({ reattach: true, question: 'q', turnId: 't1' });
  });

  it('also when the last local message is a peer post or the server\'s checkpoint', () => {
    for (const msgs of [[human, peer], [human, checkpoint]]) {
      const d = decideReattach(status({ server_authored: true }), msgs, false, new Set());
      expect(d).toEqual({ reattach: true, question: '', turnId: 't1' });
    }
  });

  it('but not twice, and not while this browser already streams it', () => {
    const s = status({ server_authored: true });
    expect(decideReattach(s, [human], true, new Set()).reattach).toBe(false);
    expect(decideReattach(s, [human], false, new Set(['t1'])).reattach).toBe(false);
  });

  it('a finished one is not replayed, even when the last local message is the human\'s', () => {
    const d = decideReattach(
      status({ server_authored: true, active: false, finished_at: Date.now() / 1000 }),
      [human], false, new Set());
    expect(d.reattach).toBe(false);
    expect((d as { reason: string }).reason).toMatch(/server/);
  });

  // Until 2026-12-26 the sweep attached to these too; a tab following a
  // large spawn tree ran out of heap (unattachedServerTurns.test.ts).
  it('the reload sweep leaves a running one off screen to the poll, which watches it', () => {
    const s = status({ conversation_id: 'bg', server_authored: true });
    const convs = [{ id: 'bg', messages: [human, peer] }];
    expect(backgroundReattachCandidates([s], 'viewed', convs)).toHaveLength(0);
    // Opened, it is attached to by the per-conversation path.
    expect(decideReattach(s, convs[0].messages, false, new Set()).reattach).toBe(true);
    // The same turn started by a browser is still swept.
    expect(backgroundReattachCandidates([{ ...s, server_authored: false }], 'viewed', convs)).toHaveLength(1);
  });
});

describe('serverTurnCandidates: what the poll attaches to', () => {
  const convs = [{ id: 'a', messages: [human] }, { id: 'b', messages: [human] }];

  it('running server-authored turns of known conversations, the viewed one included', () => {
    const out = serverTurnCandidates([
      status({ conversation_id: 'a', turn_id: 'ta', server_authored: true }),
      status({ conversation_id: 'b', turn_id: 'tb' }),                               // browser-started
      status({ conversation_id: 'a2', turn_id: 'tx', server_authored: true }),       // not synced yet
      status({ conversation_id: 'b', turn_id: 'tc', server_authored: true, active: false }),
    ], convs);
    expect(out.map(c => c.status.turn_id)).toEqual(['ta']);
    expect(out[0].messages).toBe(convs[0].messages);
  });

  it('fetchActiveChatTurns reads /api/chat/turns/active and is [] on failure', async () => {
    const turns = [status({ server_authored: true })];
    const fetchMock = jest.fn().mockResolvedValue({ ok: true, json: async () => ({ turns }) });
    (global as any).fetch = fetchMock;
    expect(await fetchActiveChatTurns()).toEqual(turns);
    expect(fetchMock.mock.calls[0][0]).toBe('/api/chat/turns/active');
    (global as any).fetch = jest.fn().mockRejectedValue(new Error('down'));
    expect(await fetchActiveChatTurns()).toEqual([]);
  });
});

describe('one message on the record', () => {
  it('stamps the server id on the assistant message the pipeline saves', () => {
    const ai: Message = { role: 'assistant', content: 'full answer' };
    expect(stampServerMessageId(ai, 'srv-1')).toEqual({ ...ai, id: 'srv-1' });
    // Not on a human message, not over an id already there, not without an id.
    expect(stampServerMessageId(human, 'srv-1')).toBe(human);
    const own = { ...ai, id: 'mine' };
    expect(stampServerMessageId(own, 'srv-1')).toBe(own);
    expect(stampServerMessageId(ai, null)).toBe(ai);
  });

  it('finds the server checkpoint the stamped message replaces', () => {
    const msgs = [human, checkpoint];
    const final: Message = { id: 'srv-1', role: 'assistant', content: 'full answer' };
    expect(serverCheckpointIndex(msgs, final)).toBe(1);
    // A minted id is not an id the message arrived with.
    expect(serverCheckpointIndex(msgs, final, 'srv-1')).toBe(-1);
    // A finished server message is not a checkpoint: the duplicate guard owns it.
    expect(serverCheckpointIndex(
      [human, { ...checkpoint, turnStatus: 'complete' }], final)).toBe(-1);
    expect(serverCheckpointIndex(msgs, { ...final, id: 'other' })).toBe(-1);
  });

  it('hides the checkpoint only while its turn is streaming here', () => {
    expect(isLiveServerCheckpoint(checkpoint, true)).toBe(true);
    expect(isLiveServerCheckpoint(checkpoint, false)).toBe(false);
    expect(isLiveServerCheckpoint({ ...checkpoint, turnStatus: 'complete' }, true)).toBe(false);
    expect(isLiveServerCheckpoint(human, true)).toBe(false);
  });
});
