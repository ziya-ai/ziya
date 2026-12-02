/**
 * A stream whose connection breaks is rejoined, not saved-and-re-sent
 * (utils/streamBreakRecovery.ts).
 *
 * Before: chatApi's read-error path saved the text received so far as an
 * assistant message and fired 'retryStreamInterruption'.  The retry handler
 * (StreamedContent) acts only for the conversation on screen, so a
 * background conversation kept the partial while its turn finished on the
 * server; with an assistant message already last in the transcript, nothing
 * replayed the finished answer.  On screen, the retry re-sent the question,
 * which superseded the running turn and started it again.
 *
 * Unit half: the decision, the probe, the fallback message.  Seam half:
 * chatApi announces and no longer saves or retries itself; the watcher
 * listens.  The watcher's behaviour is in
 * components/__tests__/streamBreakRecoveryWatcher.test.tsx.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  CHAT_STREAM_BROKEN_EVENT, INTERRUPTION_SENTINEL, MAX_RECOVERIES_PER_TURN,
  announceStreamBroken, decideBreakRecovery, interruptedPartialMessage, probeTurn,
} from '../streamBreakRecovery';

const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf8');

const now = Date.now();
const human = (over: Record<string, unknown> = {}) =>
  ({ role: 'human', content: 'the question', _timestamp: now, ...over }) as any;
const assistant = (over: Record<string, unknown> = {}) =>
  ({ role: 'assistant', content: 'an answer', _timestamp: now, ...over }) as any;
const status = (over: Record<string, unknown> = {}) => ({
  conversation_id: 'c', turn_id: 't1', active: true, held: false, cancelled: false,
  error: null, started_at: now / 1000, finished_at: null, subscribers: 0,
  buffered_frames: 3, dropped_frames: 0, ...over,
}) as any;
const first = { lastAttempt: false, priorRecoveries: 0 };

describe('decideBreakRecovery', () => {
  it('rejoins a turn the server is still running', () => {
    expect(decideBreakRecovery({ reachable: true, status: status() }, [human()], first))
      .toEqual({ action: 'reattach', question: 'the question', turnId: 't1' });
  });

  it('rejoins a turn that finished meanwhile: the replay is the only copy of the answer', () => {
    const d = decideBreakRecovery(
      { reachable: true, status: status({ active: false, finished_at: now / 1000 }) }, [human()], first);
    expect(d.action).toBe('reattach');
  });

  it('rejoins a turn this tab had already reattached to once', () => {
    // The stream that broke may itself have been a reattach.
    const d = decideBreakRecovery({ reachable: true, status: status() }, [human()],
      { lastAttempt: false, priorRecoveries: 1 });
    expect(d.action).toBe('reattach');
  });

  it('waits while the server does not answer, and falls back on the last attempt', () => {
    const probe = { reachable: false, status: null };
    expect(decideBreakRecovery(probe, [human()], first)).toEqual({ action: 'wait' });
    expect(decideBreakRecovery(probe, [human()], { lastAttempt: true, priorRecoveries: 0 }).action)
      .toBe('fallback');
  });

  it('falls back when the server has no turn for the conversation', () => {
    expect(decideBreakRecovery({ reachable: true, status: null }, [human()], first).action)
      .toBe('fallback');
  });

  it('stops rejoining a turn whose stream keeps breaking', () => {
    const d = decideBreakRecovery({ reachable: true, status: status() }, [human()],
      { lastAttempt: false, priorRecoveries: MAX_RECOVERIES_PER_TURN });
    expect(d.action).toBe('fallback');
  });

  it('leaves a finished server-started turn alone: the server saved its answer', () => {
    const d = decideBreakRecovery(
      { reachable: true, status: status({ active: false, server_authored: true }) }, [human()], first);
    expect(d.action).toBe('leave');
  });

  it('leaves a finished turn whose answer is already in the transcript', () => {
    const d = decideBreakRecovery(
      { reachable: true, status: status({ active: false }) }, [human(), assistant()], first);
    expect(d.action).toBe('leave');
  });
});

describe('probeTurn', () => {
  const res = (ok: boolean, body: unknown) => ({ ok, json: async () => body }) as any;

  it('tells "no turn" from "no answer"', async () => {
    expect(await probeTurn('c', (async () => res(true, { turn_id: null })) as any))
      .toEqual({ reachable: true, status: null });
    expect(await probeTurn('c', (async () => { throw new TypeError('Failed to fetch'); }) as any))
      .toEqual({ reachable: false, status: null });
    expect(await probeTurn('c', (async () => res(false, {})) as any))
      .toEqual({ reachable: false, status: null });
  });

  it('returns the status of a turn the relay has', async () => {
    const seen: string[] = [];
    const out = await probeTurn('a/b', (async (url: string) => { seen.push(url); return res(true, status()); }) as any);
    expect(out.reachable).toBe(true);
    expect(out.status!.turn_id).toBe('t1');
    expect(seen).toEqual(['/api/chat/turn/a%2Fb']);
  });
});

describe('interruptedPartialMessage', () => {
  it('is an interrupted assistant message the retry handler can find', () => {
    const m = interruptedPartialMessage(
      { conversationId: 'c', partialContent: 'half', serverMessageId: null }, 5)!;
    expect(m.role).toBe('assistant');
    expect(m.turnStatus).toBe('interrupted');
    expect(m.content).toBe(`half\n\n${INTERRUPTION_SENTINEL}`);
    expect(m.content).toContain('stream-interruption-sentinel');
    expect(m.id).toBeUndefined();
  });

  it('takes the server message id of a server-started turn', () => {
    const m = interruptedPartialMessage(
      { conversationId: 'c', partialContent: 'half', serverMessageId: 'srv-1' })!;
    expect(m.id).toBe('srv-1');
  });

  it('is null when nothing was received', () => {
    expect(interruptedPartialMessage({ conversationId: 'c', partialContent: '  \n', serverMessageId: null }))
      .toBeNull();
  });
});

describe('announceStreamBroken', () => {
  it('raises the event with the detail', () => {
    const got: any[] = [];
    const on = (e: Event) => got.push((e as CustomEvent).detail);
    window.addEventListener(CHAT_STREAM_BROKEN_EVENT, on);
    announceStreamBroken({ conversationId: 'c', partialContent: 'x', serverMessageId: null });
    window.removeEventListener(CHAT_STREAM_BROKEN_EVENT, on);
    expect(got).toEqual([{ conversationId: 'c', partialContent: 'x', serverMessageId: null }]);
  });
});

describe('seams', () => {
  const chatApi = read('apis', 'chatApi.ts');
  const watcher = read('components', 'ChatTurnReattachWatcher.tsx');
  const streamed = read('components', 'StreamedContent.tsx');

  it('chatApi announces a read failure and neither saves a partial nor retries itself', () => {
    const at = chatApi.indexOf("console.error('❌ Error reading stream:'");
    expect(at).toBeGreaterThan(-1);
    const end = chatApi.indexOf('break;', at);
    const body = chatApi.slice(at, end);
    expect(body).toMatch(/announceStreamBroken\(\{/);
    expect(body).toMatch(/partialContent: currentContent/);
    expect(body).toMatch(/serverMessageId/);
    expect(body).not.toMatch(/addMessageToConversation\(/);
    expect(chatApi).not.toContain('retryStreamInterruption');
    expect(chatApi).not.toContain('stream-interruption-sentinel');
  });

  it('the announcement is not made for a deliberate stop', () => {
    const stop = chatApi.indexOf("if (isAborted || (error as any)?.name === 'AbortError') {");
    const announce = chatApi.indexOf('announceStreamBroken({');
    expect(stop).toBeGreaterThan(-1);
    expect(announce).toBeGreaterThan(stop);
    expect(chatApi.slice(stop, announce)).toMatch(/return isAborted \?/);
  });

  it('the watcher listens for it and rejoins through the ordinary pipeline', () => {
    expect(watcher).toMatch(/window\.addEventListener\(CHAT_STREAM_BROKEN_EVENT, onBroken\)/);
    expect(watcher).toMatch(/decideBreakRecovery\(probe, messages,/);
    const at = watcher.indexOf('const recover = async (detail: StreamBrokenDetail)');
    expect(watcher.slice(at)).toMatch(/reattach: true/);
  });

  it('with no turn on the server, the watcher hands over to the automatic re-send', () => {
    const at = watcher.indexOf('const recover = async (detail: StreamBrokenDetail)');
    const body = watcher.slice(at, watcher.indexOf('window.addEventListener(CHAT_STREAM_BROKEN_EVENT', at));
    expect(body).toMatch(/if \(probe\.reachable && !probe\.status\)/);
    expect(body).toMatch(/announceTurnFailed\(\{ conversationId: id, cause: 'no_turn' \}\)/);
  });
});
