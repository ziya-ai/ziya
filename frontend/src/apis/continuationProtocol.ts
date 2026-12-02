export interface ContinuationRewindEvent {
    /** Lines kept, counted in the text of the current model iteration only. */
    rewind_line: number;
    /** The text the server removed.  Absent from an older server. */
    drop_tail?: string | null;
}

export interface ContinuationRewindResult {
    content: string;
    applied: boolean;
}

/**
 * Drop the cut-off text a continuation rewind names.  The twin of
 * apply_rewind in app/utils/continuation_rewind.py.
 *
 * `content` is the whole turn: earlier iterations, tool blocks and
 * thinking markers come before the text `rewind_line` counts.  So when
 * the event carries `drop_tail`, exactly that is removed from the end; if
 * `content` does not end with it, nothing is removed.  Without it the
 * line number is used, which is only right for a turn with no tool call
 * and no reasoning block.
 */
export function applyContinuationRewind(
    content: string,
    event: ContinuationRewindEvent,
): ContinuationRewindResult {
    const tail = event.drop_tail;
    if (typeof tail === 'string') {
        if (tail === '') return { content, applied: true };
        if (content.endsWith(tail)) {
            return { content: content.slice(0, content.length - tail.length), applied: true };
        }
        return { content, applied: false };
    }
    const lineCount = content.split('\n').length;
    const target = event.rewind_line;
    if (!Number.isInteger(target) || target < 0 || target > lineCount) {
        return { content, applied: false };
    }
    return {
        content: content.split('\n').slice(0, target).join('\n'),
        applied: true,
    };
}
