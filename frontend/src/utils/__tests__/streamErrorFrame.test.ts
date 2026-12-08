/**
 * A server error frame is handled even after the stream carried a diff.
 *
 * Conversation 665627e5 (2026-12-07): credentials expired at iteration 11
 * of a turn that had streamed two sets of diffs.  The error frame was
 * skipped and the turn was saved as complete.
 */
import * as fs from 'fs';
import * as path from 'path';

import { isServerErrorFrame } from '../streamErrorFrame';

// The frame the server sent, as recorded in that turn's frames file.
const AUTH_FRAME = {
  error: "AWS credentials have expired.\n\nRun 'mwinit' to refresh your Midway credentials and try again.\n",
  error_type: 'authentication_error',
  can_retry: true,
  retry_message: 'AWS credentials have expired.',
};

describe('isServerErrorFrame', () => {
  it('accepts the errors the server sends', () => {
    expect(isServerErrorFrame(AUTH_FRAME)).toBe(true);
    expect(isServerErrorFrame({ error: 'boom', error_type: 'stream_error' })).toBe(true);
    expect(isServerErrorFrame({ error: 'Could not connect to the endpoint' })).toBe(true);
    expect(isServerErrorFrame({ error_type: 'context_size_error' })).toBe(true);
  });

  it('rejects model text, tool output and everything else', () => {
    // Model text that quotes the error, in a diff or not.
    expect(isServerErrorFrame({ content: '```diff\n+ {"error": "x", "error_type": "authentication_error"}' })).toBe(false);
    expect(isServerErrorFrame({ type: 'error', content: 'quoted', error: 'x' })).toBe(false);
    expect(isServerErrorFrame({ tool_result: { type: 'tool_display', result: 'error_type' }, error: 'x' })).toBe(false);
    expect(isServerErrorFrame({ error: 'cmd failed', error_type: 'tool_error' })).toBe(false);
    expect(isServerErrorFrame({ done: true })).toBe(false);
    expect(isServerErrorFrame({ heartbeat: true, type: 'heartbeat' })).toBe(false);
    expect(isServerErrorFrame({ error: null, error_type: '' })).toBe(false);
    expect(isServerErrorFrame(null)).toBe(false);
    expect(isServerErrorFrame('error')).toBe(false);
    expect(isServerErrorFrame([AUTH_FRAME])).toBe(false);
  });
});

describe('chatApi uses it ahead of the diff guard', () => {
  const api = fs.readFileSync(path.resolve(__dirname, '..', '..', 'apis', 'chatApi.ts'), 'utf8');

  it('a server error frame bypasses the sticky containsDiff flag', () => {
    expect(api).toContain("import { isServerErrorFrame } from '../utils/streamErrorFrame';");
    const at = api.indexOf('let errorResponse: ErrorResponse | null = null;');
    expect(at).toBeGreaterThan(-1);
    const gate = api.slice(at, api.indexOf('if (jsonData && (jsonData.error', at));
    expect(gate).toContain('containsDiff');                                  // control: the guard is still there
    expect(gate).toMatch(/isServerErrorFrame\(jsonData\)\s*\|\|\s*!\(containsCodeBlock \|\| containsDiff \|\| containsToolExecution\)/);
    // The old gate, which dropped the frame, is gone.
    expect(gate).not.toMatch(/if \(!\(containsCodeBlock \|\| containsDiff \|\| containsToolExecution\) && !errorAlreadyDisplayed\)/);
  });
});
