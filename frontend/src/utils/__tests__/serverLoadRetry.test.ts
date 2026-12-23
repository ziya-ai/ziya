/**
 * An old conversation whose server load failed is retried at once, while it
 * is still selected (utils/serverLoadRetry.ts).
 *
 * 2026-12-22: on a loaded server one GET /chats/{id} that timed out (20 s,
 * during a garbage-collection pause) left the view on "messages have not
 * loaded yet" until the next 30 s sync, which could miss too.
 *
 * DIRECTION: serverLoadRetry.ts does not exist before this change.
 */
import * as fs from 'fs';
import * as path from 'path';
import { getChatWithRetry, SERVER_LOAD_RETRY_DELAYS_MS } from '../serverLoadRetry';
import { getChatResult } from '../../api/conversationSyncApi';
import { SyncTimeoutError } from '../../api/timedFetch';

jest.mock('../../api/conversationSyncApi', () => ({ getChatResult: jest.fn() }));
const mocked = getChatResult as jest.MockedFunction<typeof getChatResult>;

const CHAT = { id: 'c1', messages: [{ role: 'human', content: 'hi' }] } as any;
const NO_WAIT = [0, 0, 0];
let warn: jest.SpyInstance;

beforeEach(() => {
  mocked.mockReset();
  warn = jest.spyOn(console, 'warn').mockImplementation(() => { });
});
afterEach(() => warn.mockRestore());

it('a timed-out load is retried and the chat comes back', async () => {
  mocked.mockRejectedValueOnce(new SyncTimeoutError('getChat', 20000))
    .mockResolvedValueOnce({ ok: true, chat: CHAT });
  expect(await getChatWithRetry('p', 'c1', () => true, NO_WAIT)).toBe(CHAT);
  expect(mocked).toHaveBeenCalledTimes(2);
});

it('a 5xx is retried too', async () => {
  mocked.mockResolvedValueOnce({ ok: false, kind: 'error', status: 503 })
    .mockResolvedValueOnce({ ok: true, chat: CHAT });
  expect(await getChatWithRetry('p', 'c1', () => true, NO_WAIT)).toBe(CHAT);
  expect(mocked).toHaveBeenCalledTimes(2);
});

it('a 404 is an answer: not retried', async () => {
  mocked.mockResolvedValue({ ok: false, kind: 'absent' });
  expect(await getChatWithRetry('p', 'c1', () => true, NO_WAIT)).toBeNull();
  expect(mocked).toHaveBeenCalledTimes(1);
});

it('stops once another conversation is selected', async () => {
  mocked.mockRejectedValue(new SyncTimeoutError('getChat', 20000));
  let wanted = true;
  const p = getChatWithRetry('p', 'c1', () => wanted, [30, 30, 30]);
  await new Promise(r => setTimeout(r, 5));
  wanted = false;
  expect(await p).toBeNull();
  expect(mocked).toHaveBeenCalledTimes(1);
});

it('gives up after the last delay, without throwing', async () => {
  mocked.mockRejectedValue(new TypeError('network error'));
  expect(await getChatWithRetry('p', 'c1', () => true, NO_WAIT)).toBeNull();
  expect(mocked).toHaveBeenCalledTimes(NO_WAIT.length + 1);
  expect(SERVER_LOAD_RETRY_DELAYS_MS.length).toBeGreaterThan(0);
});

it('the seam: loadConversation uses it for its server fallback', () => {
  const src = fs.readFileSync(path.join(__dirname, '../../context/ChatContext.tsx'), 'utf8');
  const start = src.indexOf('// Fall back to server fetch for summary-only conversations');
  expect(start).toBeGreaterThan(0);
  const region = src.slice(start, src.indexOf('// Mark current conversation as read', start));
  expect(region).toContain('getChatWithRetry(pid, conversationId');
  expect(region).toContain('userSelectedConversationRef.current === conversationId');
  expect(region).not.toContain('syncApi.getChat(pid, conversationId)');
});
