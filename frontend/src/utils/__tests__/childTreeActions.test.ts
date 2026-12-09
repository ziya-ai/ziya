/**
 * The request behind Pause / Resume / Stop children in the sidebar row menu
 * (utils/childTreeActions.ts).
 */
import { postTreeAction, stopChildrenQuestion, treeActionUrl } from '../childTreeActions';

afterEach(() => { delete (global as any).fetch; });

test('the url names the conversation, the scope and the action', () => {
  expect(treeActionUrl('abc', 'children', 'pause')).toBe('/api/v1/chats/abc/supervisor/children/pause');
  expect(treeActionUrl('a/b', 'branch', 'delete')).toBe('/api/v1/chats/a%2Fb/supervisor/branch/delete');
});

test('a success carries the server message', async () => {
  (global as any).fetch = jest.fn().mockResolvedValue(
    { ok: true, json: async () => ({ message: '3 child conversation(s) paused' }) });
  expect(await postTreeAction('abc', 'children', 'pause'))
    .toEqual({ ok: true, message: '3 child conversation(s) paused' });
  expect(fetch).toHaveBeenCalledWith('/api/v1/chats/abc/supervisor/children/pause', { method: 'POST' });
});

test('a refusal carries the reason, and a failed request does not throw', async () => {
  (global as any).fetch = jest.fn().mockResolvedValue(
    { ok: false, json: async () => ({ detail: 'there is nothing to stop.' }) });
  expect(await postTreeAction('abc', 'children', 'stop'))
    .toEqual({ ok: false, message: 'there is nothing to stop.' });
  (global as any).fetch = jest.fn().mockRejectedValue(new Error('offline'));
  expect(await postTreeAction('abc', 'children', 'resume'))
    .toEqual({ ok: false, message: 'Could not resume the child conversations.' });
});

test('the stop question gives the count', () => {
  expect(stopChildrenQuestion(1)).toContain('Stop the 1 conversation under this one?');
  expect(stopChildrenQuestion(4)).toContain('Stop the 4 conversations under this one?');
});
