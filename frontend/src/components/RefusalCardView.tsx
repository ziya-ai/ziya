/**
 * RefusalCardView — what a person sees when the provider's safety
 * classifier declined a request or stopped a response
 * (design/refusal-diagnostics.md).
 *
 * Top to bottom: what happened and where in the response, the request's
 * path to the stop, what the provider said, what the category covers, what
 * was sent and what was new in it, the reasoning that streamed before the
 * stop, what can be done, and what it cost.  Pure: the record and callbacks
 * in.  RefusalCard.tsx wires it to the app.
 */
import React from 'react';
import {
    RefusalRecord, durText, newInRequestText, sentText, stripNodes,
} from '../utils/refusalRecord';

interface Props {
    record: RefusalRecord;
    /** The card's message is muted: one line and an unmute control. */
    muted?: boolean;
    /** The reasoning trace, rendered by the caller (session state). */
    reasoning?: React.ReactNode;
    onEdit?: () => void;
    onMuteTurn?: () => void;
    onUnmute?: () => void;
    onCopy?: () => void;
}

const DANGER = 'var(--z-tok-danger, #dc2626)';
const ACCENT = 'var(--z-accent, #0d9488)';
const BORDER = '1px solid var(--z-border, rgba(128,128,128,.35))';
const MUTED: React.CSSProperties = { color: 'var(--z-text-muted, #72736f)' };
const HEAD: React.CSSProperties = {
    ...MUTED, fontSize: 11, fontWeight: 600, letterSpacing: '.06em', textTransform: 'uppercase', marginTop: 14,
};
const CHIP: React.CSSProperties = {
    display: 'inline-block', fontSize: 11, fontWeight: 600, padding: '1px 8px', borderRadius: 9,
    color: '#fff', background: '#b3443c', marginLeft: 8, verticalAlign: 'middle',
};
const BUTTON: React.CSSProperties = {
    marginLeft: 8, padding: '2px 10px', borderRadius: 5, fontSize: 12, fontWeight: 600, cursor: 'pointer',
    border: `1px solid ${ACCENT}`, background: 'transparent', color: ACCENT, whiteSpace: 'nowrap',
};

/** Which action ids get a control, and its label. */
const ACTION_BUTTON: Record<string, { label: string; handler: keyof Props }> = {
    rephrase: { label: 'Edit my message', handler: 'onEdit' },
    mute_exchange: { label: 'Mute this turn', handler: 'onMuteTurn' },
    report: { label: 'Copy details', handler: 'onCopy' },
};

/** The provider's explanation is free text that often ends in a link. */
function linkify(text: string): React.ReactNode[] {
    return text.split(/(https?:\/\/[^\s<>"]+)/g).map((part, i) => {
        if (i % 2 === 0) return part;
        const trail = (part.match(/[.,;:)]+$/) || [''])[0];
        const url = trail ? part.slice(0, -trail.length) : part;
        return (
            <React.Fragment key={i}>
                <a href={url} target="_blank" rel="noopener noreferrer">{url}</a>{trail}
            </React.Fragment>
        );
    });
}

const fmt = (v: number): string => v.toLocaleString('en-US');

export const RefusalCardView: React.FC<Props> = (props) => {
    const { record: r, muted = false, reasoning } = props;

    if (muted) {
        // .message.muted-collapsed hides every child but .message-header.
        return (
            <div className="message-header" data-testid="refusal-card-muted"
                style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 13 }}>
                <span>⛔ {r.headline}{r.category ? ` (${r.category})` : ''}</span>
                <span style={{ ...MUTED, fontStyle: 'italic' }}>muted, not sent with later turns</span>
                {props.onUnmute && (
                    <button type="button" style={BUTTON} onClick={props.onUnmute}>Unmute</button>
                )}
            </div>
        );
    }

    const nodes = stripNodes(r);
    const t = r.tokens;
    return (
        <div data-testid="refusal-card" style={{
            margin: '12px 0', border: BORDER, borderLeft: `4px solid ${DANGER}`, borderRadius: 10,
            fontSize: 13, lineHeight: 1.45, fontFamily: 'var(--z-ui-font, sans-serif)', overflow: 'hidden',
        }}>
            <div style={{ padding: '14px 16px', borderBottom: BORDER }}>
                <div style={{ fontSize: 15, fontWeight: 600 }}>
                    ⛔ <span data-testid="refusal-headline">{r.headline}</span>
                    {r.category && <span data-testid="refusal-category" style={CHIP}>{r.category}</span>}
                </div>
                <div data-testid="refusal-when" style={{ marginTop: 4 }}>{r.when}</div>
                {r.partial && (
                    <div data-testid="refusal-partial" style={{ ...MUTED, marginTop: 2 }}>
                        What streamed before the stop is kept in the message above
                        {r.partial.muted ? ', muted so it is not sent with later turns.' : '.'}
                    </div>
                )}

                <div data-testid="refusal-strip" style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'stretch', marginTop: 10 }}>
                    {nodes.map((node, i) => (
                        <React.Fragment key={`${node.kind}-${i}`}>
                            {i > 0 && <span style={{ ...MUTED, alignSelf: 'center', flex: 'none' }}>→</span>}
                            <div data-testid="refusal-node" data-kind={node.kind} style={{
                                flex: '0 1 auto', minWidth: 110, borderRadius: 6, padding: '6px 9px', fontSize: 12,
                                border: node.stopped ? `1px solid ${DANGER}` : BORDER,
                            }}>
                                <div style={{ fontWeight: 600, color: node.stopped ? DANGER : undefined }}>{node.title}</div>
                                <div style={{ fontVariantNumeric: 'tabular-nums' }}>{node.detail}</div>
                            </div>
                        </React.Fragment>
                    ))}
                </div>
            </div>

            <div style={{ padding: '2px 16px 14px' }}>
                {r.explanation && (
                    <>
                        <div style={HEAD}>What the provider said</div>
                        <div data-testid="refusal-explanation" style={{ marginTop: 4 }}>{linkify(r.explanation)}</div>
                    </>
                )}
                {r.meaning && (
                    <>
                        <div style={HEAD}>What “{r.category}” covers</div>
                        <div data-testid="refusal-meaning" style={{ marginTop: 4 }}>
                            {r.meaning} {r.note && <span style={MUTED}>{r.note}</span>}
                        </div>
                    </>
                )}

                <div style={HEAD}>What was sent</div>
                <div data-testid="refusal-sent" style={{ marginTop: 4 }}>{sentText(r)}</div>
                <div data-testid="refusal-new" style={{ marginTop: 2 }}>{newInRequestText(r)}</div>
                <div style={{ ...MUTED, fontSize: 12, marginTop: 2 }}>
                    The classifier judges the whole request, and for a response in progress the
                    output so far. It does not say which part it acted on.
                </div>

                {r.reasoning && (
                    <details data-testid="refusal-reasoning" style={{ marginTop: 12 }}>
                        <summary style={{ cursor: 'pointer', fontWeight: 600 }}>
                            Reasoning before the stop
                        </summary>
                        <div style={{ marginTop: 6 }}>{reasoning}</div>
                    </details>
                )}

                <div style={HEAD}>What you can do</div>
                <ul data-testid="refusal-actions" style={{ margin: '6px 0 0', paddingLeft: 20 }}>
                    {r.actions.map(a => {
                        const control = ACTION_BUTTON[a.id];
                        const handler = control ? (props[control.handler] as (() => void) | undefined) : undefined;
                        return (
                            <li key={a.id} data-action={a.id} style={{ marginTop: 4 }}>
                                {a.text}
                                {control && handler && (
                                    <button type="button" style={BUTTON} onClick={handler}>{control.label}</button>
                                )}
                            </li>
                        );
                    })}
                </ul>

                <div data-testid="refusal-footer" style={{ ...MUTED, fontSize: 12, marginTop: 14, paddingTop: 10, borderTop: BORDER }}>
                    <div>{r.retryText}</div>
                    <div>
                        {r.billingText} This request: {fmt(t.input)} input
                        {t.cacheWrite > 0 && `, ${fmt(t.cacheWrite)} written to cache`}
                        {t.cacheRead > 0 && `, ${fmt(t.cacheRead)} read from cache`}
                        , {fmt(t.output)} output tokens.
                    </div>
                    <div>
                        {r.model || 'unknown model'}{r.provider ? ` via ${r.provider}` : ''}
                        {r.elapsedSeconds != null && ` · ${durText(r.elapsedSeconds)} after the request was sent`}
                        {r.requestId && <> · request <code data-testid="refusal-request-id">{r.requestId}</code></>}
                    </div>
                </div>
            </div>
        </div>
    );
};

export default RefusalCardView;
