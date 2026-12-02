import { useEffect, useState } from 'react';
import { useProjectOptional } from '../context/ProjectContext';

const CITATION = /\{\{\s*claim:\s*([^|}\s]+)\s*((?:\|[^|}]*)*)\s*\}\}/;
const TTL_MS = 60_000;
const MAX_ENTRIES = 100;
const cache = new Map<string, { text: string; expires: number }>();
const pending = new Map<string, Promise<string>>();
const currentRoot = (): string =>
    typeof window === 'undefined' ? '' : (window as any).__ZIYA_CURRENT_PROJECT_PATH__ || '';
const keyFor = (root: string, text: string): string => JSON.stringify([root, text]);

export const hasClaimCitation = (text: string): boolean => CITATION.test(text);

export function cachedClaimCitations(text: string, root = currentRoot()): string | undefined {
    const key = keyFor(root, text);
    const entry = cache.get(key);
    if (entry && entry.expires > Date.now()) return entry.text;
    cache.delete(key);
    return undefined;
}

export function renderClaimCitations(
    text: string, fetchFn: typeof fetch = fetch, root = currentRoot(),
): Promise<string> {
    if (!root || !hasClaimCitation(text)) return Promise.resolve(text);
    const key = keyFor(root, text);
    const cached = cachedClaimCitations(text, root);
    if (cached !== undefined) return Promise.resolve(cached);
    const inFlight = pending.get(key);
    if (inFlight) return inFlight;
    // Defer dispatch until after the promise is registered, including when a
    // mocked or unavailable fetch throws synchronously.
    const request = Promise.resolve().then(async () => {
        let rendered = text;
        try {
            const response = await fetchFn('/api/ledger/render', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-Project-Root': root },
                body: JSON.stringify({ text }),
            });
            if (response.ok) {
                const body = await response.json();
                if (typeof body.text === 'string') rendered = body.text;
            }
        } catch {
            // A rendering failure must not hide the original reply.
        }
        cache.delete(key);
        cache.set(key, { text: rendered, expires: Date.now() + TTL_MS });
        while (cache.size > MAX_ENTRIES) {
            const oldest = cache.keys().next().value;
            if (oldest === undefined) break;
            cache.delete(oldest);
        }
        return rendered;
    }).finally(() => { pending.delete(key); });
    pending.set(key, request);
    return request;
}

export function useClaimCitations(text: string, enabled: boolean): string {
    const project = useProjectOptional();
    // A mounted provider with no project is NOT permission to use an old
    // window-global root. Standalone renderers may use the existing mirror.
    const root = project ? project.currentProject?.path || '' : currentRoot();
    const key = keyFor(root, text);
    const [resolved, setResolved] = useState<{ key: string; text: string }>();
    useEffect(() => {
        if (!enabled || !root || !hasClaimCitation(text)) return;
        let active = true;
        const refresh = () => {
            void renderClaimCitations(text, fetch, root).then(rendered => {
                if (active) setResolved({ key, text: rendered });
            });
        };
        refresh();
        window.addEventListener('focus', refresh);
        return () => {
            active = false;
            window.removeEventListener('focus', refresh);
        };
    }, [text, enabled, root, key]);
    if (!enabled || !root) return text;
    // Never show a previous project's or previous message's resolved values,
    // even during the render before effect cleanup.
    return resolved?.key === key ? resolved.text : cachedClaimCitations(text, root) ?? text;
}

export function __resetForTests(): void {
    cache.clear();
    pending.clear();
}
