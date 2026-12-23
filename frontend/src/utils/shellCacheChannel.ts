/**
 * Cross-tab notice of shell-cache marks (utils/db.ts).
 *
 * Every tab of one browser shares one IndexedDB but keeps its own shell
 * cache.  A tab could not see another tab's write except by re-scanning the
 * whole store, and that scan deserializes every record's full message
 * bodies.  On the 30 s sync with a 60 s TTL that was one full scan every
 * ~90 s: 776 scans in a 20-hour session that ended in a V8 heap OOM, its
 * heap swinging 2.4 -> 4.3 GB in the last minute.
 *
 * With this channel a tab tells the others which ids it changed (or that
 * it invalidated everything), and they re-read only those ids.
 */
export interface ShellChange {
    ids?: string[];
    all?: boolean;
}

export interface ShellChannel {
    post(change: ShellChange): void;
    close(): void;
}

interface ChannelLike {
    postMessage(message: unknown): void;
    close(): void;
    onmessage: ((event: MessageEvent) => void) | null;
}

export type ChannelCtor = new (name: string) => ChannelLike;

/** Open the channel, or null where BroadcastChannel does not exist (the
 *  caller then keeps its short TTL).  \`\`onChange\`\` sees only well-formed
 *  messages from OTHER tabs: a BroadcastChannel does not deliver a message
 *  to the object that posted it. */
export function openShellChannel(
    name: string,
    onChange: (change: ShellChange) => void,
    ctor?: ChannelCtor,
): ShellChannel | null {
    const C: ChannelCtor | undefined = ctor
        ?? (typeof BroadcastChannel !== 'undefined' ? (BroadcastChannel as unknown as ChannelCtor) : undefined);
    if (!C) return null;
    let ch: ChannelLike;
    try { ch = new C(name); } catch { return null; }
    ch.onmessage = (event: MessageEvent) => {
        const d = event?.data;
        if (!d || typeof d !== 'object') return;
        if (d.all === true) { onChange({ all: true }); return; }
        if (!Array.isArray(d.ids)) return;
        const ids = d.ids.filter((x: unknown): x is string => typeof x === 'string' && x.length > 0);
        if (ids.length) onChange({ ids });
    };
    return {
        post(change) {
            try { ch.postMessage(change.all ? { all: true } : { ids: change.ids ?? [] }); } catch { /* closed */ }
        },
        close() { try { ch.close(); } catch { /* already closed */ } },
    };
}
