/**
 * Client half of refusal diagnostics (design/refusal-diagnostics.md).
 *
 * When a provider's safety classifier declines a request or stops a
 * response, the server's error frame carries a refusal record
 * (app/utils/refusal_details.refusal_record): where in the response it
 * landed, what was sent, what it costs and what can be done.  chatApi
 * stashes the record; showError takes it and adds a message whose `refusal`
 * field the transcript renders as RefusalCard.  This module holds the type,
 * the stash, and what the card derives from the record.
 */
import type { Message } from './types';
import { THINKING_MARKER_RE } from './thinkingBlocks';

export interface RefusalAction { id: string; text: string; }

export interface RefusalRecord {
    version?: number;
    category: string | null;
    explanation: string | null;
    /** What the category covers, and what commonly sets it off. */
    meaning: string | null;
    note: string | null;
    headline: string;
    when: string;
    /** Plain-text form of the whole record; the message's `content`. */
    summary: string;
    phase: 'before_output' | 'reasoning' | 'answer' | 'tool_call' | string;
    /** 0 = the turn's first request; n = after n tool rounds. */
    iteration: number;
    elapsedSeconds: number | null;
    streamedSeconds: number | null;
    streamed: { thinking: boolean; textChars: number; toolCalls: number };
    recoverable: boolean;
    retries: number;
    retry: string;
    retryText: string;
    tokens: { input: number; cacheRead: number; cacheWrite: number; output: number };
    billing: string;
    billingText: string;
    model: string | null;
    provider: string | null;
    requestId: string | null;
    sent: {
        systemChars: number; fileContextChars: number; conversationChars: number;
        messages: number; tools: number;
    };
    newInRequest: {
        basis: 'first_request' | 'previous_request' | 'previous_response' | string;
        count: number;
        items: { kind: string; tool?: string; chars?: number }[];
    };
    actions: RefusalAction[];
    /** Added here: the reasoning this turn streamed, when the card shows it.
     *  The text itself stays in the session's thinking map and is never saved. */
    reasoning?: { turnId: string; blocks: number };
    /** Added here: what streamed before the stop was kept as the message above. */
    partial?: { muted: boolean };
}

export function isRefusalRecord(v: any): v is RefusalRecord {
    return !!v && typeof v === 'object' && typeof v.summary === 'string'
        && typeof v.phase === 'string' && Array.isArray(v.actions)
        && !!v.tokens && !!v.sent && !!v.newInRequest && !!v.streamed;
}

// ── from the error frame to the transcript ──────────────────────────────

const pending = new Map<string, RefusalRecord>();

export function stashRefusal(
    conversationId: string, record: unknown, reasoning?: { turnId: string; blocks: number },
): void {
    if (!conversationId) return;
    if (!isRefusalRecord(record)) { pending.delete(conversationId); return; }
    pending.set(conversationId, {
        ...record,
        ...(reasoning && reasoning.blocks > 0 ? { reasoning } : {}),
    });
}

export function hasRefusal(conversationId: string): boolean {
    return pending.has(conversationId);
}

export function takeRefusal(conversationId: string): RefusalRecord | null {
    const record = pending.get(conversationId) ?? null;
    pending.delete(conversationId);
    return record;
}

/** Text of the message that carries the record: what the model reads on
 *  later turns, and what any reader without the card sees. */
export function refusalMessageContent(record: RefusalRecord): string {
    return record.summary;
}

/** `content` without thinking markers.  Markers alone are not a response:
 *  "(Partial response preserved - 24 characters)" was one marker. */
export function visibleText(content: string | null | undefined): string {
    return (content || '').replace(new RegExp(THINKING_MARKER_RE.source, 'g'), '').trim();
}

/**
 * The message that keeps what streamed before the stop, or null when
 * nothing visible did.  For the stashed record of `conversationId`; marks
 * that record so the card can point at the message.
 *
 * Muted when it is the refused response's own partial answer (the turn's
 * first request): the provider's guidance is to treat that as incomplete,
 * so it stays for the reader and is not sent with later turns.  After tool
 * rounds the text is mostly accepted work, and stays unmuted.
 */
export function refusalPartial(conversationId: string, content: string): Message | null {
    const record = pending.get(conversationId);
    if (!record || !visibleText(content)) return null;
    const muted = record.iteration === 0;
    pending.set(conversationId, { ...record, partial: { muted } });
    const note = muted
        ? "[Incomplete: the provider's safety classifier stopped this response. "
          + 'Muted, so it is not sent with later turns.]'
        : "[The provider's safety classifier stopped this turn here.]";
    return {
        role: 'assistant',
        content: `${content.replace(/\s+$/, '')}\n\n${note}`,
        ...(muted ? { muted: true } : {}),
        turnStatus: 'error',
        _timestamp: Date.now(),
    };
}

// ── what the card shows ─────────────────────────────────────────────────

const n = (v: number): string => Math.round(v).toLocaleString('en-US');

export function durText(seconds: number | null | undefined): string {
    if (seconds == null) return '';
    if (seconds < 1) return 'under 1 s';
    const whole = Math.round(seconds);
    return whole < 60 ? `${whole} s` : `${Math.floor(whole / 60)} min ${whole % 60} s`;
}

export const inputTokens = (r: RefusalRecord): number =>
    r.tokens.input + r.tokens.cacheRead + r.tokens.cacheWrite;

export interface StripNode { kind: string; title: string; detail: string; stopped?: boolean; }

/** The request's path to the stop, left to right. */
export function stripNodes(r: RefusalRecord): StripNode[] {
    const nodes: StripNode[] = [];
    if (r.retries > 0) {
        nodes.push({ kind: 'retried', title: 'Retried',
                     detail: `${r.retries}× with less context` });
    }
    const total = inputTokens(r);
    nodes.push({
        kind: 'sent', title: r.iteration > 0 ? `Sent after ${r.iteration} tool round${r.iteration === 1 ? '' : 's'}` : 'Sent',
        detail: total > 0 ? `${n(total)} input tokens` : `${n(r.sent.systemChars + r.sent.conversationChars)} characters`,
    });
    if (r.streamed.thinking || r.phase === 'reasoning') {
        nodes.push({ kind: 'reasoning', title: 'Reasoning',
                     detail: r.phase === 'reasoning' ? (durText(r.streamedSeconds) || 'started') : 'done' });
    }
    if (r.streamed.textChars > 0) {
        nodes.push({ kind: 'answer', title: 'Answer', detail: `${n(r.streamed.textChars)} characters` });
    }
    if (r.streamed.toolCalls > 0) {
        nodes.push({ kind: 'tool_call', title: 'Tool call', detail: 'not run' });
    }
    nodes.push({
        kind: 'stopped', stopped: true,
        title: r.phase === 'before_output' ? 'Declined' : 'Stopped',
        detail: r.category || 'no category given',
    });
    return nodes;
}

export function sentText(r: RefusalRecord): string {
    const s = r.sent;
    const files = s.fileContextChars > 0 ? ` (${n(s.fileContextChars)} of it file context)` : '';
    return `System prompt ${n(s.systemChars)} characters${files}, conversation `
        + `${n(s.conversationChars)} characters in ${s.messages} message${s.messages === 1 ? '' : 's'}`
        + (s.tools > 0 ? `, ${s.tools} tool definitions` : '') + '.';
}

export function newInRequestText(r: RefusalRecord): string {
    const { basis, count, items } = r.newInRequest;
    if (basis === 'previous_request') {
        const named = items.filter(i => i.kind === 'tool_result')
            .map(i => `${i.tool} (${n(i.chars || 0)} characters)`);
        const more = count > named.length ? `, and ${count - named.length} more` : '';
        return 'The request before this one, in the same turn, was accepted. Added since: the '
            + `result${count === 1 ? '' : 's'} of ${named.join(', ')}${more}.`;
    }
    if (basis === 'previous_response') {
        return 'New since the last response in this conversation: your message.';
    }
    return 'This was the first request of the conversation, so all of it was new.';
}

/** Plain text for a report to the provider. */
export function reportText(r: RefusalRecord): string {
    const t = r.tokens;
    return [
        'Refusal report',
        `Category: ${r.category || 'not given'}`,
        r.explanation ? `Provider explanation: ${r.explanation}` : '',
        `Model: ${r.model || 'unknown'}${r.provider ? ` (${r.provider})` : ''}`,
        r.requestId ? `Request ID: ${r.requestId}` : '',
        `Where: ${r.when}`,
        r.elapsedSeconds != null ? `Time since the request was sent: ${durText(r.elapsedSeconds)}` : '',
        `Tokens: input ${n(t.input)}, cache write ${n(t.cacheWrite)}, cache read ${n(t.cacheRead)}, output ${n(t.output)}`,
        `Request: ${sentText(r)}`,
    ].filter(Boolean).join('\n');
}

/** Indices of the turn a card at `index` closes: from the human message
 *  that started it through the card.  Local notices (role system) are not
 *  part of it. */
export function turnIndices(messages: ReadonlyArray<Message>, index: number): number[] {
    let start = index;
    while (start > 0 && messages[start]?.role !== 'human') start -= 1;
    const out: number[] = [];
    for (let i = start; i <= index && i < messages.length; i += 1) {
        if (messages[i] && messages[i].role !== 'system') out.push(i);
    }
    return out;
}
