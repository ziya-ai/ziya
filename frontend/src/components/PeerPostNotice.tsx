/**
 * Transcript row for a `peer` message: text another conversation posted
 * here (app/utils/chat_post.py).  Shows where it came from, as text, with
 * a link back, then the posted text.  The message's `content` (which adds a
 * provenance header for the model) is not shown.
 *
 * A notice may carry an action.  `resume_outage` is on the spawn
 * supervisor's outage notice (app/utils/spawn_supervisor.py): the button
 * asks the server to check the credentials and, if they are valid, restart
 * every conversation of the tree that is waiting on the outage.
 */
import React, { useState } from 'react';
import { Button } from 'antd';
import type { Message } from '../utils/types';

type PeerPost = NonNullable<Message['peerPost']>;

export function peerPostLabel(post: PeerPost): string {
    return post.mode === 'submit'
        ? `From “${post.fromTitle}” (submitted)`
        : `From “${post.fromTitle}” (context)`;
}

export interface OutageResumeResult {
    verified: boolean | null;
    resumed: string[];
    waiting: number;
    message: string;
}

export async function requestOutageResume(chatId: string): Promise<OutageResumeResult> {
    const res = await fetch(
        `/api/v1/chats/${encodeURIComponent(chatId)}/supervisor/resume-outage`, { method: 'POST' });
    if (!res.ok) {
        let detail = '';
        try { detail = (await res.json())?.detail || ''; } catch { /* ignore */ }
        throw new Error(detail || `The request failed (${res.status}).`);
    }
    return res.json();
}

const ResumeOutage: React.FC<{ rootId: string }> = ({ rootId }) => {
    const [busy, setBusy] = useState(false);
    const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
    const run = async () => {
        setBusy(true);
        try {
            const r = await requestOutageResume(rootId);
            setResult({ ok: r.verified !== false, text: r.message });
        } catch (e: any) {
            setResult({ ok: false, text: e?.message || String(e) });
        } finally {
            setBusy(false);
        }
    };
    return (
        <div data-testid="peer-post-resume-outage" style={{ marginTop: 8 }}>
            <Button size="small" loading={busy} onClick={run}>Check and resume</Button>
            {result && (
                <span data-testid="peer-post-resume-result" role="status"
                      data-ok={result.ok ? 'true' : 'false'}
                      style={{ marginLeft: 8, fontWeight: result.ok ? 'normal' : 'bold' }}>
                    {result.text}
                </span>
            )}
        </div>
    );
};

const PeerPostNotice: React.FC<{
    post: PeerPost;
    muted?: boolean;
    onNavigate: (conversationId: string) => void;
    actions?: React.ReactNode;
}> = ({ post, muted, onNavigate, actions }) => (
    <div data-testid="peer-post" data-mode={post.mode}
         style={{ borderLeft: '3px solid #13a8a8', paddingLeft: 10 }}>
        <div className="message-header"
             style={{ display: 'flex', justifyContent: 'space-between', paddingRight: 8 }}>
            <div className="message-sender">
                <a href={post.link}
                   onClick={(e) => { e.preventDefault(); onNavigate(post.fromChatId); }}>
                    {peerPostLabel(post)}
                </a>
                {muted && (
                    <span style={{ fontSize: 12, marginLeft: 4, fontStyle: 'italic', fontWeight: 'normal' }}>
                        (muted)
                    </span>
                )}
            </div>
            {actions}
        </div>
        <div className="message-content" style={{ whiteSpace: 'pre-wrap' }}>
            {post.text}
        </div>
        {post.action?.kind === 'resume_outage' && <ResumeOutage rootId={post.action.rootId} />}
    </div>
);

export default PeerPostNotice;
