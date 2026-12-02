import React, { useEffect, useState } from 'react';
import './ChildWaitIndicator.css';

interface Props {
    conversationId: string | null;
}

/** Informational only: never marks the parent as streaming or disables Send. */
export default function ChildWaitIndicator({ conversationId }: Props) {
    const [status, setStatus] = useState<{ conversationId: string; remaining: number } | null>(null);

    useEffect(() => {
        setStatus(null);
        if (!conversationId) return;
        let disposed = false;
        let busy = false;
        let controller: AbortController | null = null;
        const poll = async () => {
            if (disposed || busy || document.hidden) return;
            busy = true;
            controller = new AbortController();
            const timeout = window.setTimeout(() => controller?.abort(), 10000);
            try {
                const response = await fetch(
                    `/api/v1/chats/${encodeURIComponent(conversationId)}/supervisor/wait`,
                    { signal: controller.signal },
                );
                if (!response.ok) throw new Error('Wait status unavailable');
                const body = await response.json();
                if (body?.conversationId !== conversationId
                    || !Number.isInteger(body.remaining) || body.remaining < 0) {
                    throw new Error('Invalid wait status');
                }
                if (!disposed) setStatus(body);
            } catch {
                // Do not present a stale count as current during a disconnect.
                if (!disposed) setStatus(null);
            } finally {
                window.clearTimeout(timeout);
                busy = false;
            }
        };
        const refresh = () => { void poll(); };
        refresh();
        const timer = window.setInterval(refresh, 4000);
        window.addEventListener('focus', refresh);
        document.addEventListener('visibilitychange', refresh);
        return () => {
            disposed = true;
            controller?.abort();
            window.clearInterval(timer);
            window.removeEventListener('focus', refresh);
            document.removeEventListener('visibilitychange', refresh);
        };
    }, [conversationId]);

    const remaining = status?.conversationId === conversationId ? status?.remaining : 0;
    if (!remaining) return null;
    return (
        <div className="child-wait-indicator" role="status" aria-live="polite" aria-atomic="true"
            title="Waiting for child reports before continuing automatically. You can send messages here meanwhile.">
            <span className="child-wait-indicator__spinner" aria-hidden="true" />
            <span>
                Waiting for {remaining} {remaining === 1 ? 'child' : 'children'}
                {' · '}<span className="child-wait-indicator__hint">You can keep chatting</span>
            </span>
        </div>
    );
}
