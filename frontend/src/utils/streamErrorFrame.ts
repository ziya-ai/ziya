/**
 * Whether a parsed SSE frame is an error the SERVER reports about the turn.
 *
 * chatApi skips its error check for frames that hold code, tool output or,
 * once the stream has carried a diff, for every later frame: model text
 * that quotes an error must not end the turn.  That guard also dropped real
 * errors.  A turn that had streamed diffs and then lost its credentials was
 * saved as complete, with no banner (conversation 665627e5, 2026-12-07).
 *
 * Model text arrives only as `{"content": ...}` and tool output only under
 * `tool_result`, so a frame with a top-level `error` or `error_type` and
 * neither of those was written by the server and is never quoted text.
 *
 * Pure.
 */
export function isServerErrorFrame(frame: unknown): boolean {
    if (!frame || typeof frame !== 'object' || Array.isArray(frame)) return false;
    const f = frame as Record<string, unknown>;
    if (typeof f.content === 'string') return false;
    if (f.tool_result !== undefined) return false;
    // A failed tool call is reported to the model, not shown as a turn error.
    if (f.error_type === 'tool_error') return false;
    return (typeof f.error_type === 'string' && f.error_type !== '')
        || (typeof f.error === 'string' && f.error !== '');
}
