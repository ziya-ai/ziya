/**
 * Sending the question again without the user (utils/turnAutoResume.ts).
 *
 * After a suspend/resume every working conversation ended with a
 * connection error or a cut-off turn and sat on a warning or error mark
 * until the user pressed Retry in each one.  For causes expected to pass
 * the question is sent again, a bounded number of times.
 *
 * Unit half: which causes, which transcripts, how many times.  Seam half:
 * chatApi raises the event at both places; the watcher listens.  The
 * watcher's behaviour is in components/__tests__/turnAutoResumeWatcher.test.tsx.
 */
import * as fs from 'fs';
import * as path from 'path';
import {
  MAX_AUTO_RESUMES, causeIsResumable, isTransientTurnError, planAutoResume,
} from '../turnAutoResume';

const read = (...p: string[]) => fs.readFileSync(path.join(__dirname, '..', '..', ...p), 'utf8');

const human = (over: Record<string, unknown> = {}) =>
  ({ id: 'h1', role: 'human', content: 'the question', _timestamp: 1, ...over }) as any;
const asst = (turnStatus: string | undefined, over: Record<string, unknown> = {}) =>
  ({ role: 'assistant', content: 'x', turnStatus, ...over }) as any;
const fresh = { isShell: false, attempts: 0 };
const status = (over: Record<string, unknown> = {}) => ({
  conversation_id: 'c', turn_id: 't', active: false, held: false, cancelled: true, error: null,
  started_at: 1, finished_at: 2, subscribers: 0, buffered_frames: 0, dropped_frames: 0, ...over,
}) as any;

describe('isTransientTurnError', () => {
  it('matches the connection failures', () => {
    expect(isTransientTurnError('anything', 'connection_error')).toBe(true);
    expect(isTransientTurnError('anything', 'connectivity')).toBe(true);
    expect(isTransientTurnError('Could not connect to the endpoint URL: "https://x"')).toBe(true);
    expect(isTransientTurnError('Connection broken: IncompleteRead')).toBe(true);
  });

  it('does not match errors that need the user', () => {
    expect(isTransientTurnError('AWS credentials have expired. Run mwinit', 'authentication_error')).toBe(false);
    expect(isTransientTurnError('prompt is too long: 1200 tokens > 1000', 'context_size_error')).toBe(false);
    expect(isTransientTurnError('ThrottlingException: Too many requests')).toBe(false);
    expect(isTransientTurnError('')).toBe(false);
  });
});

describe('causeIsResumable', () => {
  const ended = (cause: any = 'stream_end') => ({ conversationId: 'c', cause });

  it('resumes a turn the relay ended on its own', () => {
    for (const end_reason of ['unwatched', 'server_restart', 'server_shutdown']) {
      expect(causeIsResumable(ended(), { reachable: true, status: status({ end_reason }) }).ok).toBe(true);
    }
  });

  it('does not resume a turn somebody ended, or one that ran to its end', () => {
    for (const end_reason of ['stopped', 'superseded', 'completed', 'error', undefined]) {
      expect(causeIsResumable(ended(), { reachable: true, status: status({ end_reason }) }).ok).toBe(false);
    }
    expect(causeIsResumable(ended(), { reachable: true, status: null }).ok).toBe(false);
  });

  it('a connection error or a missing turn needs no end reason', () => {
    expect(causeIsResumable(ended('connection_error'), { reachable: true, status: status({ end_reason: 'completed' }) }).ok).toBe(true);
    expect(causeIsResumable(ended('no_turn'), { reachable: true, status: null }).ok).toBe(true);
  });

  it('never while a turn is running, for a server-started turn, or with no server', () => {
    const d = ended('connection_error');
    expect(causeIsResumable(d, { reachable: true, status: status({ active: true }) }).ok).toBe(false);
    expect(causeIsResumable(d, { reachable: true, status: status({ server_authored: true }) }).ok).toBe(false);
    expect(causeIsResumable(d, { reachable: false, status: null }).ok).toBe(false);
  });
});

describe('planAutoResume', () => {
  it('drops the failed attempt and sends the last question', () => {
    const msgs = [human({ id: 'h0', content: 'earlier' }), asst('complete'), human(), asst('error'), asst('interrupted')];
    const plan = planAutoResume(msgs, fresh);
    expect(plan).toMatchObject({ resume: true, question: 'the question', dropIndexes: [3, 4], key: 'h1' });
    expect((plan as any).keep).toEqual(msgs.slice(0, 3));
  });

  it('resumes when nothing was saved after the question', () => {
    expect(planAutoResume([human()], fresh)).toMatchObject({ resume: true, dropIndexes: [] });
  });

  it('keeps muted and system notices, and ignores them when judging the tail', () => {
    const notice = { role: 'system', muted: true, content: 'Forked here' } as any;
    const plan = planAutoResume([human(), notice, asst('error')], fresh) as any;
    expect(plan.resume).toBe(true);
    expect(plan.keep).toEqual([human(), notice]);
  });

  it('does not resume when part of the turn stands', () => {
    // A finished segment before a diff-apply hold, an unstamped answer, a post.
    expect(planAutoResume([human(), asst('complete', { heldForApply: true }), asst('error')], fresh).resume).toBe(false);
    expect(planAutoResume([human(), asst(undefined)], fresh).resume).toBe(false);
    expect(planAutoResume([human(), { role: 'peer', content: 'p' } as any, asst('error')], fresh).resume).toBe(false);
  });

  it('does not resume a shell, an empty transcript, or past the attempt limit', () => {
    expect(planAutoResume([human(), asst('error')], { isShell: true, attempts: 0 }).resume).toBe(false);
    expect(planAutoResume([], fresh).resume).toBe(false);
    expect(planAutoResume([asst('error')], fresh).resume).toBe(false);
    expect(planAutoResume([human(), asst('error')], { isShell: false, attempts: MAX_AUTO_RESUMES }).resume).toBe(false);
    // Control: one below the limit still resumes.
    expect(planAutoResume([human(), asst('error')], { isShell: false, attempts: MAX_AUTO_RESUMES - 1 }).resume).toBe(true);
  });

  it('keys the attempt count by the question, not the conversation', () => {
    const a = planAutoResume([human({ id: 'q1' })], fresh) as any;
    const b = planAutoResume([human({ id: 'q2' })], fresh) as any;
    const c = planAutoResume([human({ id: undefined, _timestamp: 77 })], fresh) as any;
    expect([a.key, b.key, c.key]).toEqual(['q1', 'q2', '77']);
  });
});

describe('seams', () => {
  const chatApi = read('apis', 'chatApi.ts');
  const watcher = read('components', 'ChatTurnReattachWatcher.tsx');

  it('showError raises the event for a transient error, under the conversation it was given', () => {
    const at = chatApi.indexOf('function showError(');
    const body = chatApi.slice(at, chatApi.indexOf('if (errorDetail.length > 100)', at));
    expect(body).toMatch(/if \(isTransientTurnError\(errorDetail, errorType\)\)/);
    expect(body).toMatch(/announceTurnFailed\(\{ conversationId, cause: 'connection_error' \}\)/);
  });

  it('a stream the relay ended raises it, and a user stop does not', () => {
    const at = chatApi.indexOf("cause: 'stream_end'");
    expect(at).toBeGreaterThan(-1);
    const gate = chatApi.slice(chatApi.lastIndexOf('if (', at), at);
    expect(gate).toMatch(/streamEndReason && !isAborted && !errorOccurred/);
  });

  it('the watcher listens, asks the server, and sends as a new turn', () => {
    expect(watcher).toMatch(/window\.addEventListener\(CHAT_TURN_FAILED_EVENT, onFailed\)/);
    const at = watcher.indexOf('const resume = async (detail: TurnFailedDetail)');
    const body = watcher.slice(at, watcher.indexOf('const onFailed', at));
    expect(body).toMatch(/causeIsResumable\(detail, await probeTurn\(id\)\)/);
    expect(body).toMatch(/planAutoResume\(/);
    expect(body).toMatch(/deleteMessage\(pid, id,/);
    expect(body).not.toMatch(/reattach: true/);
  });
});
