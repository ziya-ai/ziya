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
 * `full` leaves the shells out.  `blankFull` counts the ones in `full` that
 * hold one or two messages with no text: a shell that lost its marker,
 * which every write filter then treats as a complete conversation.
 *
 * The rest is what the text figures do not read (death report of
 * 2026-12-25: 3.6 GB of heap, 0.2 GB of message and stream text).
 * `metaKB` is every field but the messages, of every conversation, shells
 * included (`handoffKB` is the handoff documents within it); `msgExtraKB`
 * is what messages hold besides `content` (`partsKB`, `attachKB` within
 * it); `thinkTurns` / `thinkKB` are the thinking blocks kept per turn.
 */
import type { GaugeValues } from './flightRecorder';

/** How renderToolPart writes a rendered image into a tool block. */
const INLINE_IMAGE = 'src="data:image';
/** The largest message is searched for inline images only from this size. */
export const IMAGE_SCAN_MIN_CHARS = 256 * 1024;
/** How a tool block opens in a turn's text (renderToolPart, chatApi tool_start). */
const TOOL_FENCE = '````tool:';

const kb = (chars: number): number => Math.round(chars / 1024);

function occurrences(text: string, needle: string): number {
    let n = 0;
    for (let i = text.indexOf(needle); i !== -1; i = text.indexOf(needle, i + needle.length)) n++;
    return n;
}

/** Length of the longest line.  A base64 image is one line of hundreds of
 *  KB; tool text is many short ones. */
function longestLine(text: string): number {
    let best = 0, start = 0;
    for (;;) {
        const end = text.indexOf('\n', start);
        const n = (end === -1 ? text.length : end) - start;
        if (n > best) best = n;
        if (end === -1) return best;
        start = end + 1;
    }
}

/**
 * Characters in the strings of a value, down to `depth` levels.  Lengths
 * only: nothing is copied or serialised.
 */
export function stringChars(v: unknown, depth: number = 8): number {
    if (typeof v === 'string') return v.length;
    if (v === null || typeof v !== 'object' || depth <= 0) return 0;
    let n = 0;
    if (Array.isArray(v)) {
        for (const x of v) n += stringChars(x, depth - 1);
        return n;
    }
    const o = v as Record<string, unknown>;
    for (const k in o) n += stringChars(o[k], depth - 1);
    return n;
}

export function chatGaugeValues(
    conversations: readonly any[],
    streamingCount: number,
    streamedContent: ReadonlyMap<string, string>,
    // Thinking blocks by turn (ChatContext's reasoningContentMap).
    reasoning?: ReadonlyMap<string, unknown>,
): GaugeValues {
    let loaded = 0, full = 0, blankFull = 0, msgs = 0, chars = 0;
    let largest = '';
    let metaChars = 0, metaMax = 0, handoffChars = 0;
    let extraChars = 0, partsChars = 0, attachChars = 0;
    for (const c of conversations) {
        if (c && typeof c === 'object') {
            // A shell keeps the whole record except its message bodies.
            let meta = 0;
            for (const k in c) if (k !== 'messages') meta += stringChars(c[k]);
            metaChars += meta;
            if (meta > metaMax) metaMax = meta;
            handoffChars += stringChars(c.handoff) + stringChars(c.handoffDraft);
        }
        const m = c?.messages;
        if (!Array.isArray(m) || m.length === 0) continue;
        loaded++;
        if (!c._isShell) {
            full++;
            if (m.length <= 2 && m.every((x: any) => x && x.content === '')) blankFull++;
        }
        msgs += m.length;
        for (const x of m) {
            if (x && typeof x === 'object') {
                extraChars += stringChars(x) - (typeof x.content === 'string' ? x.content.length : 0);
                partsChars += stringChars(x.parts);
                attachChars += stringChars(x.images) + stringChars(x.documents);
            }
            if (typeof x?.content !== 'string') continue;
            chars += x.content.length;
            if (x.content.length > largest.length) largest = x.content;
        }
    }
    let streamChars = 0, streamMax = 0;
    let largestStream = '';
    streamedContent.forEach(text => {
        const n = typeof text === 'string' ? text.length : 0;
        streamChars += n;
        if (n > streamMax) { streamMax = n; largestStream = text; }
    });
    // What the largest turn in flight is made of: images, or tool text
    // (death report of 2026-12-08 could not tell which).
    const scan = streamMax >= IMAGE_SCAN_MIN_CHARS;
    let thinkChars = 0;
    reasoning?.forEach(v => { thinkChars += stringChars(v); });
    return {
        convs: conversations.length, loaded, msgs,
        textKB: kb(chars),
        streaming: streamingCount,
        full,
        blankFull,
        maxMsgKB: kb(largest.length),
        maxMsgImgs: largest.length >= IMAGE_SCAN_MIN_CHARS ? occurrences(largest, INLINE_IMAGE) : 0,
        streamKB: kb(streamChars),
        streamMaxKB: kb(streamMax),
        streamEntries: streamedContent.size,
        streamMaxImgs: scan ? occurrences(largestStream, INLINE_IMAGE) : 0,
        streamMaxTools: scan ? occurrences(largestStream, TOOL_FENCE) : 0,
        streamMaxLineKB: scan ? kb(longestLine(largestStream)) : 0,
        metaKB: kb(metaChars),
        metaMaxKB: kb(metaMax),
        handoffKB: kb(handoffChars),
        msgExtraKB: kb(extraChars),
        partsKB: kb(partsChars),
        attachKB: kb(attachChars),
        thinkTurns: reasoning?.size ?? 0,
        thinkKB: kb(thinkChars),
    };
}
