/**
 * The start of a diff-apply hold is a message boundary
 * (design/await-diff-apply.md, "The hold is a message boundary").
 *
 * When the hold starts, the finished response is saved as an ordinary
 * assistant message and the live buffer is emptied; what the model says
 * after the hold is a second message, drawn with a soft line above it.
 *
 * DIRECTION: against the unpatched code utils/holdBoundary does not exist,
 * chatApi keeps the response in the live buffer until the stream ends, and
 * the executor's diff_wait events carry no segment_id.
 */
import * as fs from 'fs';
import * as path from 'path';

import {
  continuesHeldTurn, heldTurnSeam, holdBoundaryMessage, serverMessageIdAfterHold,
  streamContinuesHeldTurn,
} from '../holdBoundary';
import { thinkingMarker } from '../thinkingBlocks';

const WAIT = { type: 'diff_wait', state: 'waiting', segment_id: 'seg-1', total: 1, remaining: 1 };

describe('holdBoundaryMessage', () => {
  it('returns the response as a stored message under the segment id, once', () => {
    const done = new Set<string>();
    const msg = holdBoundaryMessage(WAIT, 'the answer', done, null);
    expect(msg).toMatchObject({ id: 'seg-1', role: 'assistant', content: 'the answer', heldForApply: true });
    expect(typeof msg?._timestamp).toBe('number');
    // The chip re-sends 'waiting' on every apply; only the first commits.
    expect(holdBoundaryMessage({ ...WAIT, remaining: 0 }, 'later text', done, null)).toBeNull();
  });

  it('a second hold in the same turn is a second boundary', () => {
    const done = new Set<string>();
    expect(holdBoundaryMessage(WAIT, 'a1', done, null)?.id).toBe('seg-1');
    expect(holdBoundaryMessage({ ...WAIT, segment_id: 'seg-2' }, 'a2', done, null)?.id).toBe('seg-2');
  });

  it('does nothing for a done event, an event with no segment id, or blank text', () => {
    const done = new Set<string>();
    expect(holdBoundaryMessage({ ...WAIT, state: 'done' }, 'x', done, null)).toBeNull();
    expect(holdBoundaryMessage({ type: 'diff_wait', state: 'waiting' }, 'x', done, null)).toBeNull();
    expect(holdBoundaryMessage(WAIT, '  \n', done, null)).toBeNull();
    expect(holdBoundaryMessage(WAIT, 'x', done, null)).not.toBeNull();   // control: nothing was consumed
  });

  it('text that is only thinking markers is not a response to save', () => {
    const done = new Set<string>();
    expect(holdBoundaryMessage(WAIT, `\n\n${thinkingMarker('sabc', 0)}\n\n`, done, null)).toBeNull();
    expect(done.size).toBe(0);
  });
});

// A spawned child is a server-started turn.  Until 2026-11-22 it was left
// out of the boundary: its held response existed only in the attached tab's
// live buffer, and opening the conversation showed the chip and nothing else.
describe('a server-started turn gets the same boundary', () => {
  it('the held response is saved under the id the server saves it under', () => {
    const done = new Set<string>();
    const msg = holdBoundaryMessage(WAIT, 'the answer', done, 'server-msg-id');
    expect(msg).toMatchObject({
      id: 'server-msg-id', role: 'assistant', content: 'the answer', heldForApply: true });
    // Control: a browser-started turn uses the segment id.
    expect(holdBoundaryMessage(WAIT, 'the answer', new Set(), null)?.id).toBe('seg-1');
  });

  it('the rest of the turn is saved under the segment id, as the writer does', () => {
    const msg = holdBoundaryMessage(WAIT, 'the answer', new Set(), 'server-msg-id');
    expect(serverMessageIdAfterHold(WAIT, msg, 'server-msg-id')).toBe('seg-1');
    // No boundary taken (blank text, repeated event): the id does not move.
    expect(serverMessageIdAfterHold(WAIT, null, 'server-msg-id')).toBe('server-msg-id');
    // A browser-started turn has no server id before or after.
    expect(serverMessageIdAfterHold(WAIT, holdBoundaryMessage(WAIT, 'x', new Set(), null), null)).toBeNull();
  });

  it('a second hold moves it again', () => {
    const done = new Set<string>();
    let id: string | null = 'm0';
    const first = holdBoundaryMessage(WAIT, 'a1', done, id);
    id = serverMessageIdAfterHold(WAIT, first, id);
    const second = holdBoundaryMessage({ ...WAIT, segment_id: 'seg-2' }, 'a2', done, id);
    expect([first?.id, second?.id]).toEqual(['m0', 'seg-1']);
    expect(serverMessageIdAfterHold({ ...WAIT, segment_id: 'seg-2' }, second, id)).toBe('seg-2');
  });

  it('the ids match what app/utils/server_turn.py writes', () => {
    const py = fs.readFileSync(
      path.resolve(__dirname, '..', '..', '..', '..', 'app', 'utils', 'server_turn.py'), 'utf8');
    const at = py.indexOf('async def _hold_boundary(');
    expect(at).toBeGreaterThan(-1);
    const body = py.slice(at, py.indexOf('async def _finish(', at));
    expect(body).toContain('self._snapshot("complete"), True)');   // saved finished and held, under the current id
    expect(body).toContain('self.message_id = segment');           // then the segment id
    expect(body.indexOf('self._snapshot("complete")')).toBeLessThan(body.indexOf('self.message_id = segment'));
    expect(body).toContain('_without_markers(self.asm.content).strip()');   // same "nothing said" rule
  });
});

describe('seams: the server-started boundary', () => {
  const SRC = path.resolve(__dirname, '..', '..');
  const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

  it('chatApi moves the server message id at the boundary, and stamps with the moved id', () => {
    const api = read('apis/chatApi.ts');
    expect(api).toMatch(/let serverMessageId = response\.headers\.get\(SERVER_MESSAGE_ID_HEADER\);/);
    const at = api.indexOf("if (unwrappedData.type === 'diff_wait') {");
    const block = api.slice(at, api.indexOf('// Feedback delivery acknowledgment', at));
    expect(block).toContain(
      'serverMessageId = serverMessageIdAfterHold(unwrappedData, boundary, serverMessageId);');
    // The wrapper reads the variable when it is called, not when it was made.
    expect(api).toMatch(/addMessage\(stampServerMessageId\(m, serverMessageId\), c, nonCurrent\)/);
  });

  it('replacing the server checkpoint keeps the held flag', () => {
    const ctx = read('context/ChatContext.tsx');
    const at = ctx.indexOf('serverCheckpointIndex(existingConversation.messages, message, mintedId)');
    expect(at).toBeGreaterThan(-1);
    const block = ctx.slice(at, ctx.indexOf('DUPLICATE GUARD', at));
    expect(block).toContain('content: message.content');           // control: the replacement itself
    expect(block).toContain('message.heldForApply ? { heldForApply: true } : {}');
  });
});

describe('where the soft line is drawn', () => {
  const held = { role: 'assistant', content: 'a1', heldForApply: true } as any;
  const plain = { role: 'assistant', content: 'a' } as any;
  const human = { role: 'human', content: 'q' } as any;
  const notice = { role: 'system', content: 'Forked here', muted: true } as any;

  it('above an assistant message that follows a held one', () => {
    expect(continuesHeldTurn([human, held, plain], 2)).toBe(true);
    expect(continuesHeldTurn([human, held, notice, plain], 3)).toBe(true);   // notices are skipped
  });

  it('not after a reply, not after an ordinary answer, not on the held message itself', () => {
    expect(continuesHeldTurn([human, held, human, plain], 3)).toBe(false);
    expect(continuesHeldTurn([human, plain, plain], 2)).toBe(false);
    expect(continuesHeldTurn([human, held], 1)).toBe(false);
    expect(continuesHeldTurn([human, held, human], 2)).toBe(false);
  });

  it('above the live stream while the continuation is still being written', () => {
    expect(streamContinuesHeldTurn([human, held])).toBe(true);
    expect(streamContinuesHeldTurn([human, held, notice])).toBe(true);
    expect(streamContinuesHeldTurn([human, held, human])).toBe(false);
    expect(streamContinuesHeldTurn([human, plain])).toBe(false);
    expect(streamContinuesHeldTurn([])).toBe(false);
  });

  it('the line is on the side facing the held message in either layout', () => {
    expect(Object.keys(heldTurnSeam(true))).toContain('borderTop');
    expect(Object.keys(heldTurnSeam(false))).toContain('borderBottom');
  });
});

describe('seams', () => {
  const SRC = path.resolve(__dirname, '..', '..');
  const read = (f: string) => fs.readFileSync(path.join(SRC, f), 'utf8');

  it('chatApi saves the response and empties the live buffer when the hold starts', () => {
    const api = read('apis/chatApi.ts');
    const at = api.indexOf("if (unwrappedData.type === 'diff_wait') {");
    expect(at).toBeGreaterThan(-1);
    const block = api.slice(at, api.indexOf('// Feedback delivery acknowledgment', at));
    expect(block).toContain('applyDiffWaitEvent(conversationId, unwrappedData);');   // control: the chip
    expect(block).toMatch(
      /holdBoundaryMessage\(\s*unwrappedData, currentContent, committedHoldSegments, serverMessageId\)/);
    const add = block.indexOf("addMessageToConversation({ ...boundary, turnStatus: 'complete' }, conversationId");
    const clear = block.indexOf("currentContent = '';");
    expect(add).toBeGreaterThan(-1);
    expect(clear).toBeGreaterThan(add);
    // The visible buffer is emptied in the same tick, not on the 150 ms flush.
    expect(block.slice(clear)).toMatch(/setStreamedContentMap\([\s\S]*?next\.set\(conversationId, ''\)/);
  });

  it('the stored continuation and the live one both get the line', () => {
    expect(read('components/Conversation.tsx')).toContain('continuesHeldTurn(currentMessages, actualIndex)');
    expect(read('components/StreamedContent.tsx')).toContain('streamContinuesHeldTurn(currentMessages)');
  });

  it('the flag is a declared message field', () => {
    expect(read('utils/types.ts')).toMatch(/heldForApply\?: boolean;/);
  });

  it('the executor names the segment on waiting and done events', () => {
    // The turn loop's outcome phase (design/stream-loop-decomposition.md).
    const py = fs.readFileSync(path.resolve(SRC, '..', '..', 'app', 'agents', 'turn_loop', 'outcome.py'), 'utf8');
    expect(py.match(/'segment_id': _dw_segment/g)?.length).toBe(2);
  });
});
