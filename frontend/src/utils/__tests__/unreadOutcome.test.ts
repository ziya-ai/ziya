/**
 * The sidebar mark follows how the turn ended (utils/unreadOutcome.ts).
 *
 * hasUnreadResponse alone drew a green check for every assistant message
 * added to a conversation that was not on screen: an error banner, a partial
 * saved on a dropped connection, and the replay of a turn a server restart
 * interrupted (laptop lost power mid-turn; on the next load the reattach
 * sweep replays the relay's disk record, which ends with
 * stream_end/interrupted and no done frame).  All three showed "Finished
 * while you were away".
 *
 * Rules pinned here:
 *  - a check only for a turn whose stream carried the server's done frame
 *    and no stream_end reason;
 *  - an unstamped assistant message is NOT a completed turn;
 *  - a record marked before the field existed keeps its check.
 *
 * The seam tests read the sources, as chatTreeFolderStatusRollup.test.ts
 * does: each hop from the stream to the row is asserted by identifier.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  finalTurnStatus, outcomeOfTurnStatus, streamEndReasonOf, unreadMark,
} from '../unreadOutcome';
import { rollUpFolderStatus } from '../chatTreeFolderBadge';
import { computeStructuralHash } from '../chatTreeHash';

const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf8');

describe('outcomeOfTurnStatus', () => {
  it('is complete only for a complete turn', () => {
    expect(outcomeOfTurnStatus('complete')).toBe('complete');
    expect(outcomeOfTurnStatus('error')).toBe('error');
    for (const s of ['stopped', 'superseded', 'interrupted', 'streaming', '', undefined, null]) {
      expect(outcomeOfTurnStatus(s as any)).toBe('interrupted');
    }
  });
});

describe('finalTurnStatus', () => {
  it('needs the done frame', () => {
    expect(finalTurnStatus(true, null)).toBe('complete');
    expect(finalTurnStatus(false, null)).toBe('interrupted');
  });

  it('a stream_end reason overrides a done frame', () => {
    expect(finalTurnStatus(true, 'cancelled')).toBe('interrupted');
    expect(finalTurnStatus(false, 'interrupted')).toBe('interrupted');
  });
});

describe('streamEndReasonOf', () => {
  it('reads the reason of a stream_end frame only', () => {
    expect(streamEndReasonOf({ type: 'stream_end', reason: 'interrupted' })).toBe('interrupted');
    expect(streamEndReasonOf({ type: 'stream_end' })).toBeNull();
    expect(streamEndReasonOf({ type: 'text', reason: 'interrupted' })).toBeNull();
    expect(streamEndReasonOf({ done: true })).toBeNull();
    expect(streamEndReasonOf(null)).toBeNull();
    expect(streamEndReasonOf('stream_end')).toBeNull();
  });
});

describe('unreadMark', () => {
  it('is null for a conversation with nothing unread, whatever its outcome', () => {
    expect(unreadMark({ hasUnreadResponse: false, unreadOutcome: 'error' })).toBeNull();
    expect(unreadMark({})).toBeNull();
    expect(unreadMark(null)).toBeNull();
  });

  it('follows the outcome when unread', () => {
    expect(unreadMark({ hasUnreadResponse: true, unreadOutcome: 'complete' })).toBe('complete');
    expect(unreadMark({ hasUnreadResponse: true, unreadOutcome: 'interrupted' })).toBe('interrupted');
    expect(unreadMark({ hasUnreadResponse: true, unreadOutcome: 'error' })).toBe('error');
    expect(unreadMark({ hasUnreadResponse: true, unreadOutcome: 'posted' })).toBe('posted');
  });

  it('keeps the check on a record marked before the field existed', () => {
    expect(unreadMark({ hasUnreadResponse: true })).toBe('complete');
  });
});

describe('folder rollup and tree hash carry the outcome', () => {
  const conv = (id: string, extra: Record<string, unknown> = {}) => ({
    id: `conv-${id}`, conversation: { id, ...extra }, children: undefined as any,
  });
  const ctx = { currentConversationId: null, streamingIds: new Set<string>(), runStatusCounts: {} };

  it('counts a check only for completed turns', () => {
    const f = { id: 'f', folder: { id: 'f' }, children: [
      conv('a', { hasUnreadResponse: true, unreadOutcome: 'complete' }),
      conv('b', { hasUnreadResponse: true, unreadOutcome: 'interrupted' }),
      conv('c', { hasUnreadResponse: true, unreadOutcome: 'error' }),
      conv('d', { hasUnreadResponse: true }),
      conv('e', { unreadOutcome: 'error' }),
      conv('p', { hasUnreadResponse: true, unreadOutcome: 'posted' }),
    ] };
    const r = rollUpFolderStatus(f, ctx)!;
    expect(r.unread).toBe(2);
    expect(r.interrupted).toBe(1);
    expect(r.failed).toBe(1);
    expect(r.posted).toBe(1);
  });

  it('a folder holding only an interrupted conversation still reports', () => {
    const f = { id: 'f', folder: { id: 'f' }, children: [
      conv('b', { hasUnreadResponse: true, unreadOutcome: 'interrupted' }),
    ] };
    expect(rollUpFolderStatus(f, ctx)).toEqual({
      unread: 0, interrupted: 1, failed: 0, posted: 0, processing: 0, waiting: 0, waitingBy: { consent: 0, context: 0, apply: 0, question: 0 }, counts: {},
    });
  });

  it('the tree hash changes when only the outcome changes', () => {
    const c = (o?: string) => [{ id: 'c1', title: 'T', hasUnreadResponse: true, unreadOutcome: o }];
    expect(computeStructuralHash([], c('complete'))).not.toBe(computeStructuralHash([], c('interrupted')));
    expect(computeStructuralHash([], c('interrupted'))).not.toBe(computeStructuralHash([], c('error')));
  });
});

describe('seams: stream -> message -> conversation -> row', () => {
  const chatApi = read('apis', 'chatApi.ts');
  const chatContext = read('context', 'ChatContext.tsx');
  const history = read('components', 'MUIChatHistory.tsx');

  it('chatApi records the done frame and the stream_end reason', () => {
    expect(chatApi).toMatch(/let sawDone = false;/);
    expect(chatApi).toMatch(/jsonData\.done === true && !jsonData\.type\) sawDone = true/);
    expect(chatApi).toMatch(/data\.trim\(\) === '\[DONE\]'\) sawDone = true/);
    expect(chatApi).toMatch(/streamEndReason = streamEndReasonOf\(jsonData\) \?\? streamEndReason/);
  });

  it('the end-of-stream message takes its status from them', () => {
    const at = chatApi.indexOf('const aiMessage: Message = {');
    expect(at).toBeGreaterThan(-1);
    const decl = chatApi.slice(at, chatApi.indexOf('};', at));
    expect(decl).toMatch(/turnStatus: finalTurnStatus\(sawDone, streamEndReason\)/);
  });

  it('no assistant message chatApi builds is left unstamped', () => {
    // Every `role: 'assistant'` object literal with a `_timestamp` is a
    // message handed to addMessageToConversation.  showError's are stamped
    // by its wrapper; the rest carry turnStatus in the literal.
    const wrapper = chatApi.indexOf('addRawMessage({ ...m, turnStatus: \'error\' }, id)');
    expect(wrapper).toBeGreaterThan(-1);
    const showErrorEnd = chatApi.indexOf('function repairUnbalancedFences');
    const re = /role: 'assistant',[\s\S]{0,400}?_timestamp: Date\.now\(\)\s*\n?\s*\}/g;
    const unstamped: number[] = [];
    let m: RegExpExecArray | null;
    let seen = 0;
    while ((m = re.exec(chatApi)) !== null) {
      seen++;
      const inShowError = m.index > wrapper && (showErrorEnd < 0 || m.index < showErrorEnd);
      if (!inShowError && !/turnStatus:/.test(m[0])) {
        unstamped.push(chatApi.slice(0, m.index).split('\n').length);
      }
    }
    expect(seen).toBeGreaterThan(5);
    expect(unstamped).toEqual([]);
  });

  it('addMessageToConversation writes the outcome with the unread flag, in both branches', () => {
    const start = chatContext.indexOf('const checkpointAt = existingConversation');
    const end = chatContext.indexOf('useDelegatePolling(currentProject?.id', start);
    expect(start).toBeGreaterThan(-1);
    expect(end).toBeGreaterThan(start);
    const body = chatContext.slice(start, end);
    expect(body.match(/unreadOutcome: outcomeOfTurnStatus\(message\.turnStatus\)/g)?.length).toBe(2);
    // The attached-tab replacement of a server checkpoint keeps the status.
    expect(body).toMatch(/turnStatus: message\.turnStatus/);
  });

  it('the row draws the check only for a complete mark', () => {
    expect(history).toMatch(/const rowUnreadMark = [^;]*conversationUnreadMark\(node\.conversation\)/);
    expect(history).toMatch(/unreadMark=\{rowUnreadMark\}/);
    const check = history.indexOf('data-testid="chat-row-unread"');
    expect(check).toBeGreaterThan(-1);
    const gate = history.lastIndexOf('{unreadMark ===', check);
    expect(history.slice(gate, check)).toMatch(/unreadMark === 'complete'/);
    expect(history).toMatch(/data-testid="chat-row-unread-warning"/);
    expect(history).toMatch(/data-testid="chat-row-unread-error"/);
    // A post from another conversation is not a finished turn.
    const posted = history.indexOf('data-testid="chat-row-unread-posted"');
    expect(posted).toBeGreaterThan(-1);
    expect(history.slice(history.lastIndexOf('{unreadMark ===', posted), posted)).toMatch(/unreadMark === 'posted'/);
  });

  it('the folder rollup renders the two new counts', () => {
    expect(history).toMatch(/folderRollup\.interrupted > 0/);
    expect(history).toMatch(/folderRollup\.failed > 0/);
    expect(history).toMatch(/folderRollup\.posted > 0/);
  });

  it('the sync merge does not reuse a row whose outcome changed', () => {
    expect(read('utils', 'syncMerge.ts')).toMatch(/mc\.unreadOutcome === existing\.unreadOutcome/);
  });
});
