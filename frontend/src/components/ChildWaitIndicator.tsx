import React, { useEffect, useState } from 'react';
import { formatAbsolute } from '../utils/relativeTime';
import {
    STATE_LABEL, WORKING_STATES, ago, nodeDetails, parseTree, recentText,
} from '../utils/childTree';
import type { ChildTree } from '../utils/childTree';
import './ChildWaitIndicator.css';

interface Props {
    conversationId: string | null;
}

interface WaitStatus {
    conversationId: string;
    remaining: number;
    tree: ChildTree | null;
}

/** Informational only: never marks the parent as streaming or disables Send.
 *  The tree is ephemeral: polled, never written to the transcript. */
export default function ChildWaitIndicator({ conversationId }: Props) {
    const [status, setStatus] = useState<WaitStatus | null>(null);
    const [open, setOpen] = useState(false);

    useEffect(() => {
        setStatus(null);
        setOpen(false);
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
                if (!disposed) {
                    setStatus({ conversationId, remaining: body.remaining, tree: parseTree(body.tree) });
                }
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

    const current = status?.conversationId === conversationId ? status : null;
    const remaining = current?.remaining ?? 0;
    const tree = current?.tree ?? null;
    const working = tree ? tree.nodes.filter(n => WORKING_STATES.has(n.state)).length : 0;
    if (!remaining && !working) return null;
    const latest = tree?.latest ?? null;
    return (
        <div className="child-wait-indicator">
            <div className="child-wait-indicator__line" role="status" aria-live="polite" aria-atomic="true"
                title="Waiting for child reports before continuing automatically. You can send messages here meanwhile.">
                <span className="child-wait-indicator__spinner" aria-hidden="true" />
                <span>
                    {remaining
                        ? <>Waiting for {remaining} {remaining === 1 ? 'child' : 'children'}</>
                        : <>{working} child {working === 1 ? 'conversation is' : 'conversations are'} still working</>}
                    {' · '}<span className="child-wait-indicator__hint">You can keep chatting</span>
                    {latest && (
                        <>{' · '}<span title={`Newest activity anywhere under this conversation: ${formatAbsolute(latest.at)}`}>
                            latest activity {ago(latest.at)} in “{latest.title || 'untitled'}”
                        </span></>
                    )}
                </span>
            </div>
            {tree && tree.nodes.length > 0 && (
                <button type="button" className="child-wait-indicator__toggle" aria-expanded={open}
                    onClick={() => setOpen(v => !v)}>
                    {open ? 'Hide tree' : 'Show tree'}
                </button>
            )}
            {open && tree && (
                <div className="child-wait-indicator__tree" data-testid="child-tree">
                    <ul>
                        {tree.nodes.map(n => (
                            <li key={n.id} data-testid="child-tree-node" data-node={n.id} data-depth={n.depth}
                                style={{ paddingLeft: (n.depth - 1) * 14 }}>
                                <span className="child-wait-indicator__title">{n.title || 'untitled'}</span>
                                {' · '}{STATE_LABEL[n.state] ?? n.state}
                                {' · '}<span title={n.activityAt ? `Last activity ${formatAbsolute(n.activityAt)}` : undefined}>
                                    {ago(n.activityAt)}
                                </span>
                                {nodeDetails(n).map(d => <React.Fragment key={d}>{' · '}{d}</React.Fragment>)}
                            </li>
                        ))}
                    </ul>
                    {tree.recent.length > 0 && (
                        <div className="child-wait-indicator__recent" data-testid="child-tree-recent">
                            <span className="child-wait-indicator__hint">Recent:</span>
                            {[...tree.recent].reverse().map((r, i) => (
                                <div key={`${r.at}-${i}`}>{recentText(r, conversationId || '')}</div>
                            ))}
                        </div>
                    )}
                </div>
            )}
        </div>
    );
}
