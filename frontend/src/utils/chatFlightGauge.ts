/**
 * Values of the flight recorder's `chat` gauge (utils/flightRecorder.ts),
 * sampled once a minute while the page is alive.
 *
 * Two kinds of text are counted separately, because they live in different
 * places.  A turn that has ended is a message in a conversation (textKB,
 * maxMsgKB).  A turn in flight is in no message: its text is the entry for
 * its conversation in streamedContentMap (streamKB, streamMaxKB).  The death
 * reports of 2026-12-05 showed the heap going from 1 GB to 3 GB with eight
 * turns in flight while the stored-message figures did not move.
 *
 * `loaded` counts every conversation with a non-empty message list, which
 * includes shells (a blank first and last message, conversationShell.ts);
 * `full` leaves the shells out.
 */
import type { GaugeValues } from './flightRecorder';

/** How renderToolPart writes a rendered image into a tool block. */
const INLINE_IMAGE = 'src="data:image';
/** The largest message is searched for inline images only from this size. */
export const IMAGE_SCAN_MIN_CHARS = 256 * 1024;

const kb = (chars: number): number => Math.round(chars / 1024);

function occurrences(text: string, needle: string): number {
    let n = 0;
    for (let i = text.indexOf(needle); i !== -1; i = text.indexOf(needle, i + needle.length)) n++;
    return n;
}

export function chatGaugeValues(
    conversations: readonly any[],
    streamingCount: number,
    streamedContent: ReadonlyMap<string, string>,
): GaugeValues {
    let loaded = 0, full = 0, msgs = 0, chars = 0;
    let largest = '';
    for (const c of conversations) {
        const m = c?.messages;
        if (!Array.isArray(m) || m.length === 0) continue;
        loaded++;
        if (!c._isShell) full++;
        msgs += m.length;
        for (const x of m) {
            if (typeof x?.content !== 'string') continue;
            chars += x.content.length;
            if (x.content.length > largest.length) largest = x.content;
        }
    }
    let streamChars = 0, streamMax = 0;
    streamedContent.forEach(text => {
        const n = typeof text === 'string' ? text.length : 0;
        streamChars += n;
        if (n > streamMax) streamMax = n;
    });
    return {
        convs: conversations.length, loaded, msgs,
        textKB: kb(chars),
        streaming: streamingCount,
        full,
        maxMsgKB: kb(largest.length),
        maxMsgImgs: largest.length >= IMAGE_SCAN_MIN_CHARS ? occurrences(largest, INLINE_IMAGE) : 0,
        streamKB: kb(streamChars),
        streamMaxKB: kb(streamMax),
        streamEntries: streamedContent.size,
    };
}
