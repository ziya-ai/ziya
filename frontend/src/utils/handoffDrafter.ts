/**
 * Whether a failed background drafting turn failed because the conversation
 * is larger than the model's context window.  That case falls back to a
 * drafter conversation (app/utils/handoff_drafter.py); other failures are
 * reported as they are.
 *
 * The executor tags a background turn's refusal ``context_size_error``
 * (app/utils/provider_error_chunks.build_context_limit_chunk) and
 * runBackgroundTurn carries the relayed error_type as the thrown Error's
 * ``code``; that is checked first.  The regex is the fallback for an older
 * server, and mirrors app/utils/context_debug._OVERFLOW_MARKERS plus the
 * two texts Ziya raises in place of the provider's (custom_bedrock.py after
 * the extended-context retry; the Anthropic direct pre-flight).  Pinned by
 * __tests__/handoffDrafterOverflowShapes.test.ts.
 */
const OVERFLOW_RE =
  /prompt is too long|input is too long|too large for this model|too large even for extended context|tokens\s*>\s*\d|maximum context length|context_length_exceeded|context window|exceeds? context limit|context (window|limit) exceeded|exceeds the maximum number of tokens|input token count exceeds|reduce the length of the messages|exceeds the model's effective limit|context_size_error|failed: 413\b/i;

const CONTEXT_SIZE_ERROR = 'context_size_error';

export function isContextOverflowError(err: unknown): boolean {
  if (err == null) return false;
  const code = (err as any)?.code;
  if (typeof code === 'string' && code) {
    // A tag that names another failure is not an overflow, whatever the text.
    return code === CONTEXT_SIZE_ERROR;
  }
  const text = typeof err === 'string'
    ? err
    : (err as any)?.message ?? String(err);
  return OVERFLOW_RE.test(String(text));
}

/** What a background turn's stream carried, kept so that a turn which ends
 *  without its durable effect can be explained. */
export interface BackgroundTurnOutcome {
  /** Text the model wrote. */
  text: string;
  /** `reason` of the stream_end frame (no_activity, max_iterations), if any. */
  endReason: string | null;
  toolResults: { name: string; result: string }[];
}

const TOOL_FAILURE_RE =
  /^\s*(ERROR|BLOCKED|POLICY BLOCK|PARAMETER ERROR|COMMAND FAILED|Tool call refused|Tool execution skipped)/;

const clip = (s: string, n: number) => (s.length > n ? `…${s.slice(-n)}` : s);

/**
 * Why a drafting turn ended with no draft on the record, for the drawer's
 * notice.  '' when the outcome says nothing.
 */
export function describeNoDraft(o?: BackgroundTurnOutcome | null): string {
  if (!o) return '';
  const writes = o.toolResults.filter(t => /(^|_)handoff_write$/.test(t.name));
  const failed = writes.filter(t => TOOL_FAILURE_RE.test(t.result));
  if (failed.length) {
    return `handoff_write failed: ${failed[failed.length - 1].result.trim().slice(0, 300)}`;
  }
  if (writes.length) {
    return 'handoff_write reported success but no draft is on the record; '
      + 'another writer may have replaced it. Try again.';
  }
  if (o.endReason) return `the turn ended early (${o.endReason}) before handoff_write was called`;
  const said = o.text.trim();
  return 'the model did not call handoff_write'
    + (said ? `. It said: ${clip(said, 300)}` : ' and wrote nothing');
}
