/**
 * Hide bead records the model typed into its own reply.
 *
 * The server appends a store-sourced record line to user messages in the
 * PROMPT only (app/utils/bead_history_record.py); it is never sent to the
 * browser.  The model sometimes imitates that line at the end of a reply,
 * where it rendered as plain text.  A typed record carries no information
 * (the store is the record), so it is dropped from display.  The stored
 * message is not changed; the server removes the same span when the
 * message is replayed.
 *
 * Fenced blocks and inline code are left alone so text that quotes the tag
 * (docs, a diff, a bug report) still renders.  Callers skip human messages.
 */

// One line, either bracket alphabet, with the blank lines before it.
// Keep in step with _SPAN_RE in app/utils/bead_history_record.py.
const SPAN_RE =
    /\n{0,2}[<\u2039]\s*bead_record\s*[>\u203a][^\n]*?[<\u2039]\s*\/\s*bead_record\s*[>\u203a]/gi;

// An opener on the last line with no closer yet: the record is still
// streaming.  Limited to the final line so later prose is never swallowed.
const OPEN_TAIL_RE = /\n{0,2}[<\u2039]\s*bead_record\s*[>\u203a][^\n]*$/i;

const CODE_RE = /(`{3,})[^\n]*\n[\s\S]*?\1|`[^`\n]+`/g;

export function stripBeadRecords(text: string): string {
    if (!text || !/bead_record/i.test(text)) return text;

    const held: string[] = [];
    const masked = text.replace(CODE_RE, (m) => {
        held.push(m);
        return `\x00BRCODE${held.length - 1}\x00`;
    });

    const stripped = masked.replace(SPAN_RE, '').replace(OPEN_TAIL_RE, '');
    if (stripped === masked) return text;

    return stripped.replace(
        /\x00BRCODE(\d+)\x00/g,
        (_, i) => held[Number(i)],
    );
}
