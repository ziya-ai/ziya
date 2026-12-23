import React, { useEffect, useRef, useState } from 'react';
import { formatAbsolute } from '../utils/relativeTime';
import {
    ROW_ACTION_LABEL, STATE_LABEL, WORKING_STATES, ago, nodeDetails, parseTree, recentText,
    rowActions, underText,
} from '../utils/childTree';
import type { ChildTree, ChildTreeNode, RowAction } from '../utils/childTree';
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
    const [acting, setActing] = useState(false);
    const [actionError, setActionError] = useState('');
    const pollRef = useRef<() => void>(() => {});

    useEffect(() => {
        setStatus(null);
        setOpen(false);
        setActionError('');
        if (!conversationId) return;
        let disposed = false;
        let busy = false;
        let controller: AbortController | null = null;
        const poll = async () => {
            if (disposed || busy || document.hidden) return;
            busy = true;
            controller = new AbortController();
            let timedOut = false;
            const timeout = window.setTimeout(() => { timedOut = true; controller?.abort(); }, 30000);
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
                // Do not present a stale count as current during a disconnect.  A
                // server that is only slow (the request timed out) keeps the line and
                // its Pause / Stop controls: that is when they are needed.
                if (!disposed && !timedOut) setStatus(null);
            } finally {
                window.clearTimeout(timeout);
                busy = false;
            }
        };
        const refresh = () => { void poll(); };
        pollRef.current = refresh;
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
    const total = tree ? tree.nodes.length : 0;
    const runningCount = tree ? tree.nodes.filter(n => n.state === 'running').length : 0;
    const pausedCount = tree ? tree.nodes.filter(n => n.state === 'paused').length : 0;
    const canPause = !!tree && tree.nodes.some(n => WORKING_STATES.has(n.state) && n.state !== 'paused');

    // Pause / Resume / Stop / Delete.  With a row: that conversation and
    // everything under it.  Without: everything under this conversation
    // (app/utils/spawn_supervisor.py).  Stop and Delete ask first.
    const runAction = async (action: RowAction, node?: ChildTreeNode) => {
        if (!conversationId || acting) return;
        const name = node ? `“${node.title || 'untitled'}”` : '';
        const below = node ? node.under : total;
        const many = (n: number) => `${n} conversation${n === 1 ? '' : 's'}`;
        const ends = 'Their turns are cancelled and they are not restarted.';
        let question = '';
        if (action === 'delete') {
            question = `Delete ${name}${below ? ` and the ${many(below)} under it` : ''}? This cannot be undone.`;
        } else if (action === 'stop' && !node) {
            question = `Stop the ${many(below)} under this one? ${ends}`;
        } else if (action === 'stop' && below > 0) {
            question = `Stop ${name} and the ${many(below)} under it? ${ends}`;
        }
        if (question && !window.confirm(question)) return;
        const url = node
            ? `/api/v1/chats/${encodeURIComponent(node.id)}/supervisor/branch/${action}`
            : `/api/v1/chats/${encodeURIComponent(conversationId)}/supervisor/children/${action}`;
        const failed = `Could not ${action} ${node ? name : 'the child conversations'}.`;
        setActing(true);
        setActionError('');
        try {
            const response = await fetch(url, { method: 'POST' });
            if (!response.ok) {
                const body = await response.json().catch(() => null);
                setActionError(typeof body?.detail === 'string' ? body.detail : failed);
            }
        } catch {
            setActionError(failed);
        } finally {
            setActing(false);
            pollRef.current();
        }
    };
    const link = (label: string, title: string, onClick: () => void) => (
        <button type="button" className="child-wait-indicator__toggle" disabled={acting}
            title={title} onClick={onClick}>
            {label}
        </button>
    );
    return (
        <div className="child-wait-indicator">
            <div className="child-wait-indicator__line" role="status" aria-live="polite" aria-atomic="true"
                title="Waiting for child reports before continuing automatically. You can send messages here meanwhile.">
                <span className="child-wait-indicator__spinner" aria-hidden="true" />
                <span>
                    {remaining
                        ? <>Waiting for {remaining} {remaining === 1 ? 'child' : 'children'}</>
                        : <>{working} child {working === 1 ? 'conversation is' : 'conversations are'} still working</>}
                    {total > 0 && (
                        <>{' · '}{total} {total === 1 ? 'conversation' : 'conversations'} under this one
                            {runningCount > 0 && <>, {runningCount} running</>}
                            {pausedCount > 0 && <>, {pausedCount} paused</>}</>
                    )}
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
            {tree && total > 0 && (
                <>
                    {canPause && link('Pause all',
                        'Hold every conversation under this one: running turns are cut off and nothing is restarted until you resume',
                        () => { void runAction('pause'); })}
                    {pausedCount > 0 && link('Resume all',
                        'Carry on every paused conversation under this one from where it stopped',
                        () => { void runAction('resume'); })}
                    {link('Stop all',
                        'Stop every conversation under this one for good; none is restarted',
                        () => { void runAction('stop'); })}
                </>
            )}
            {actionError && <span role="alert" className="child-wait-indicator__hint">{actionError}</span>}
            {open && tree && (
                <div className="child-wait-indicator__tree" data-testid="child-tree">
                    <ul>
                        {tree.nodes.map(n => (
                            <li key={n.id} data-testid="child-tree-node" data-node={n.id} data-depth={n.depth}
                                style={{ paddingLeft: (n.depth - 1) * 14 }}>
                                <span className="child-wait-indicator__title">{n.title || 'untitled'}</span>
                                {' · '}{STATE_LABEL[n.state] ?? n.state}
                                {underText(n) && (
                                    <>{' · '}<span className="child-wait-indicator__hint">{underText(n)}</span></>
                                )}
                                {' · '}<span title={n.activityAt ? `Last activity ${formatAbsolute(n.activityAt)}` : undefined}>
                                    {ago(n.activityAt)}
                                </span>
                                {nodeDetails(n).map(d => <React.Fragment key={d}>{' · '}{d}</React.Fragment>)}
                                {rowActions(n).map(a => (
                                    <React.Fragment key={a}>
                                        {' · '}
                                        {link(ROW_ACTION_LABEL[a],
                                            `${ROW_ACTION_LABEL[a]} this conversation and everything under it`,
                                            () => { void runAction(a, n); })}
                                    </React.Fragment>
                                ))}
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
