import React, { useEffect, useRef, useState } from 'react';
import './ChildWaitIndicator.css';

interface Props {
    conversationId: string | null;
}

export interface PriorityStatus {
    active: boolean;
    label: string;
    mine: boolean;
    held: boolean;
    /** How many conversations have priority (1 unless it is shared). */
    holders: number;
    waiting: number;
    /** Other turns and runs still finishing a response or tool call before they wait. */
    running: number;
    others: number;
}

type Action = 'claim' | 'share' | 'leave' | 'release';

const FAILED: Record<Action, string> = {
    claim: 'Could not hold other work.',
    share: 'Could not share priority.',
    leave: 'Could not stop sharing.',
    release: 'Could not release the hold.',
};

/** The server's answer for this conversation; null when it is for another one or malformed. */
export function parsePriority(body: any, conversationId: string): PriorityStatus | null {
    if (!body || body.conversation !== conversationId || typeof body.active !== 'boolean') return null;
    return {
        active: body.active,
        label: typeof body.label === 'string' ? body.label : '',
        mine: body.mine === true,
        held: body.held === true,
        holders: Array.isArray(body.owners) ? body.owners.length : (body.active ? 1 : 0),
        waiting: Array.isArray(body.waiting) ? body.waiting.length : 0,
        running: Number.isInteger(body.running) && body.running > 0 ? body.running : 0,
        others: Number.isInteger(body.others) && body.others > 0 ? body.others : 0,
    };
}

/** Hold other work / Release (app/utils/priority_hold.py).  Rendered only
 *  while a hold is in force or there is other work a hold would stop. */
export default function PriorityHoldControl({ conversationId }: Props) {
    const [status, setStatus] = useState<PriorityStatus | null>(null);
    const [acting, setActing] = useState(false);
    const [error, setError] = useState('');
    const pollRef = useRef<() => void>(() => {});
    const shownRef = useRef(conversationId);
    shownRef.current = conversationId;

    useEffect(() => {
        setStatus(null);
        setError('');
        if (!conversationId) return;
        let disposed = false;
        let busy = false;
        const poll = async () => {
            if (disposed || busy || document.hidden) return;
            busy = true;
            try {
                const response = await fetch(
                    `/api/v1/priority?conversation=${encodeURIComponent(conversationId)}`);
                if (!response.ok) throw new Error('Priority status unavailable');
                const parsed = parsePriority(await response.json(), conversationId);
                if (!disposed) setStatus(parsed);
            } catch {
                // Do not present a stale hold as current during a disconnect.
                if (!disposed) setStatus(null);
            } finally {
                busy = false;
            }
        };
        const refresh = () => { void poll(); };
        pollRef.current = refresh;
        refresh();
        const timer = window.setInterval(refresh, 5000);
        window.addEventListener('focus', refresh);
        document.addEventListener('visibilitychange', refresh);
        return () => {
            disposed = true;
            window.clearInterval(timer);
            window.removeEventListener('focus', refresh);
            document.removeEventListener('visibilitychange', refresh);
        };
    }, [conversationId]);

    const run = async (action: Action) => {
        if (!conversationId || acting) return;
        setActing(true);
        setError('');
        try {
            const response = await fetch(
                `/api/v1/chats/${encodeURIComponent(conversationId)}/priority/${action}`,
                { method: 'POST' });
            if (!response.ok) throw new Error('failed');
            const parsed = parsePriority(await response.json(), conversationId);
            // A reply that lands after the user moved to another conversation is not shown there.
            if (shownRef.current === conversationId) setStatus(parsed);
        } catch {
            if (shownRef.current === conversationId) setError(FAILED[action]);
            pollRef.current();
        } finally {
            setActing(false);
        }
    };

    if (!conversationId || !status) return null;
    if (!status.active && status.others === 0 && !error) return null;
    const button = (label: string, title: string, action: Action) => (
        <button type="button" className="child-wait-indicator__toggle" disabled={acting}
            title={title} onClick={() => { void run(action); }}>
            {label}
        </button>
    );
    const claimTitle = 'Give this conversation priority: every other turn, Task Card task and delegate '
        + 'waits at its next model call until you release. Nothing that is running is cut off.';
    const shareTitle = 'Let this conversation work alongside the ones that have priority. '
        + 'Everything else stays held.';
    const leaveTitle = 'Give up this conversation\'s share: it waits at its next model call, '
        + 'and the hold stays for the others';
    const releaseTitle = 'End the hold for every conversation: waiting turns carry on from where they stopped';
    const name = status.label ? `“${status.label}”` : 'Another conversation';
    const extra = status.holders - 1;
    const who = extra > 0
        ? `${name} and ${extra} other${extra === 1 ? '' : 's'} have priority`
        : `${name} has priority`;
    return (
        <div className="child-wait-indicator" data-testid="priority-hold">
            {status.active && (
                <span className="child-wait-indicator__line" role="status" aria-live="polite">
                    {status.mine
                        ? <>⏸ Other work is held while you work here
                            {extra > 0 && <> · shared with {extra} other {extra === 1 ? 'conversation' : 'conversations'}</>}
                            {status.waiting > 0 && <> · {status.waiting} waiting</>}
                            {status.running > 0
                                ? <span title="Turns and runs that are finishing the response or tool call they had in flight; each waits at its next model call"> · {status.running} still finishing</span>
                                : <> · nothing else is running</>}</>
                        : status.held
                            ? <>⏸ {who} · this conversation waits at its next model call</>
                            : <>⏸ {who} · this conversation is part of its work</>}
                </span>
            )}
            {!status.active && status.others > 0 && (
                <span className="child-wait-indicator__hint">
                    {status.others} other {status.others === 1 ? 'turn or run is' : 'turns or runs are'} working
                </span>
            )}
            {!status.mine && button(status.active ? 'Take priority' : 'Hold other work', claimTitle, 'claim')}
            {status.active && status.held && button('Share priority', shareTitle, 'share')}
            {status.mine && extra > 0 && button('Stop sharing', leaveTitle, 'leave')}
            {status.active && button('Release', releaseTitle, 'release')}
            {error && <span role="alert" className="child-wait-indicator__hint">{error}</span>}
        </div>
    );
}
