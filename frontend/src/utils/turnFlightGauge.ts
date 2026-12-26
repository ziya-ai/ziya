/**
 * Flight-recorder gauge `turns`: what the sendPayload calls in flight hold.
 *
 * A sendPayload call (apis/chatApi.ts) stays suspended for its whole turn
 * and keeps the messages it was sent, the turn's text so far and its tool
 * inputs.  The `chat` gauge counts none of that where the call holds it.
 * The death of 2026-12-25 (a tab following 94 turns, 557 attaches since
 * load) had about 2.5 GB of heap the `chat` gauge did not account for.
 *
 * `live` against `chat.streaming` separates calls stuck past their turn
 * from turns in flight.  `sentKB` counts the strings of the messages each
 * call was given, once per call.  Calls share message objects with each
 * other and with state, so it bounds what the calls keep alive from above
 * and is not to be added to `chat.textKB`.
 */
import { registerFlightGauge, GaugeValues } from './flightRecorder';
import { stringChars } from './chatFlightGauge';

export interface LiveTurnProbe {
    /** Length of the turn's text so far. */
    contentChars(): number;
    /** The turn's tool inputs, by tool id. */
    toolInputs(): ReadonlyMap<string, unknown>;
}

interface Entry {
    probe: LiveTurnProbe;
    reattach: boolean;
    started: number;
    sentMsgs: number;
    sentChars: number;
}

const live = new Set<Entry>();

const kb = (chars: number): number => Math.round(chars / 1024);

/** Track one sendPayload call; the returned function ends the tracking. */
export function trackLiveTurn(
    messages: readonly unknown[], reattach: boolean, probe: LiveTurnProbe, now: number = Date.now(),
): () => void {
    const entry: Entry = {
        probe, reattach, started: now,
        sentMsgs: Array.isArray(messages) ? messages.length : 0,
        sentChars: stringChars(messages),
    };
    live.add(entry);
    return () => { live.delete(entry); };
}

export function liveTurnValues(now: number = Date.now()): GaugeValues {
    let attached = 0, chars = 0, maxChars = 0, sentMsgs = 0, sentChars = 0;
    let toolInputs = 0, toolChars = 0, oldest = now;
    live.forEach(e => {
        if (e.reattach) attached++;
        let n = 0;
        try { n = e.probe.contentChars(); } catch { /* a probe must not stop the gauge */ }
        chars += n;
        if (n > maxChars) maxChars = n;
        try {
            const inputs = e.probe.toolInputs();
            toolInputs += inputs.size;
            inputs.forEach(v => { toolChars += stringChars(v); });
        } catch { /* as above */ }
        sentMsgs += e.sentMsgs;
        sentChars += e.sentChars;
        if (e.started < oldest) oldest = e.started;
    });
    return {
        live: live.size, attached,
        liveKB: kb(chars), liveMaxKB: kb(maxChars),
        sentMsgs, sentKB: kb(sentChars),
        toolInputs, toolInputKB: kb(toolChars),
        oldestMin: live.size ? Math.round((now - oldest) / 60000) : 0,
    };
}

registerFlightGauge('turns', () => liveTurnValues());
