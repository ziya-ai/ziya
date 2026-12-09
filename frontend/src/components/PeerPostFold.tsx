/**
 * Folded display of posts from other conversations (utils/peerPostRuns.ts).
 *
 * PeerPostGroupHeader is the one line a run of two or more posts shows
 * while closed.  PeerPostRow is one post: a single line (kind, source,
 * first line, size) that opens to the post's text.  A post is closed until
 * the reader opens it; the record and what the model is sent are unchanged.
 */
import React, { useState } from 'react';
import type { Message } from '../utils/types';
import {
    PeerPostKind, PeerPostRun, formatChars, peerPostPreview, peerRunDetail, peerRunLabel,
} from '../utils/peerPostRuns';

type PeerPost = NonNullable<Message['peerPost']>;

const TEAL = '#13a8a8';
const dim: React.CSSProperties = { opacity: 0.65, fontWeight: 'normal' };
const small: React.CSSProperties = { ...dim, fontSize: 12, whiteSpace: 'nowrap' };

const clock = (ms?: number) => ms === undefined ? ''
    : new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

export function peerRunSpan(run: PeerPostRun): string {
    const a = clock(run.firstAt), b = clock(run.lastAt);
    return a && b && a !== b ? `${a} – ${b}` : a || b;
}

const onKey = (toggle: () => void) => (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggle(); }
};

export const PeerPostGroupHeader: React.FC<{
    run: PeerPostRun;
    open: boolean;
    onToggle: () => void;
}> = ({ run, open, onToggle }) => (
    <div data-testid="peer-post-group" data-run={run.key} role="button" tabIndex={0}
         aria-expanded={open} onClick={onToggle} onKeyDown={onKey(onToggle)}
         title={open ? 'Hide these posts' : 'Show these posts'}
         style={{
             borderLeft: `3px solid ${TEAL}`, padding: '4px 10px', margin: '5px 0',
             display: 'flex', gap: 8, alignItems: 'center', cursor: 'pointer',
         }}>
        <span style={{ color: TEAL }}>{open ? '▾' : '▸'}</span>
        <b>{peerRunLabel(run)}</b>
        <span style={dim}>{peerRunDetail(run)}</span>
        <span style={{ ...small, marginLeft: 'auto' }}>{peerRunSpan(run)}</span>
    </div>
);

const badge = (kind: PeerPostKind): React.CSSProperties => ({
    fontSize: 11, padding: '1px 6px', borderRadius: 9, whiteSpace: 'nowrap',
    border: `1px solid ${TEAL}`,
    ...(kind === 'report' ? { background: TEAL, color: '#fff' } : { color: TEAL }),
});

export const PeerPostRow: React.FC<{
    post: PeerPost;
    kind: PeerPostKind;
    muted?: boolean;
    at?: number;
    /** Inside an open group: indented under the group line. */
    grouped?: boolean;
    onNavigate: (conversationId: string) => void;
    actions?: React.ReactNode;
    renderBody?: (text: string) => React.ReactNode;
}> = ({ post, kind, muted, at, grouped, onNavigate, actions, renderBody }) => {
    const [open, setOpen] = useState(false);
    const toggle = () => setOpen(o => !o);
    return (
        <div data-testid="peer-post-row" data-kind={kind} data-mode={post.mode}
             data-open={open ? 'true' : 'false'}
             style={{ borderLeft: `3px solid ${TEAL}`, paddingLeft: 10, marginLeft: grouped ? 16 : 0 }}>
            <div className="message-header" role="button" tabIndex={0} aria-expanded={open}
                 onClick={toggle} onKeyDown={onKey(toggle)}
                 style={{ display: 'flex', gap: 8, alignItems: 'center', cursor: 'pointer', paddingRight: 8 }}>
                <span style={{ color: TEAL }}>{open ? '▾' : '▸'}</span>
                <span data-testid="peer-post-kind" style={badge(kind)}>
                    {kind}{post.mode === 'submit' ? ' · submitted' : ''}
                </span>
                <a href={post.link} style={{ whiteSpace: 'nowrap', flexShrink: 0, maxWidth: '45%',
                                             overflow: 'hidden', textOverflow: 'ellipsis' }}
                   onClick={(e) => { e.preventDefault(); e.stopPropagation(); onNavigate(post.fromChatId); }}>
                    {post.fromTitle}
                </a>
                {muted && <span style={{ ...small, fontStyle: 'italic' }}>(muted)</span>}
                {!open && (
                    <span data-testid="peer-post-preview"
                          style={{ ...dim, flex: 1, minWidth: 0, whiteSpace: 'nowrap',
                                   overflow: 'hidden', textOverflow: 'ellipsis' }}>
                        {peerPostPreview(post.text)}
                    </span>
                )}
                <span style={{ ...small, marginLeft: 'auto' }}>
                    {formatChars((post.text || '').length)}{at !== undefined ? ` · ${clock(at)}` : ''}
                </span>
                {open && actions && (
                    <span onClick={(e) => e.stopPropagation()}>{actions}</span>
                )}
            </div>
            {open && (
                <div data-testid="peer-post-body" className="message-content"
                     style={renderBody ? undefined : { whiteSpace: 'pre-wrap' }}>
                    {renderBody ? renderBody(post.text) : post.text}
                </div>
            )}
        </div>
    );
};

export default PeerPostRow;
