/**
 * Token weight of this conversation's capabilities, in lane order.  Left of
 * the boundary is what goes out on the next turn: environment (the hatched
 * fixed base -- honest about its cost, but not presented as something to
 * trim), then one segment per on-hand item.  Right of it, hollow, is within
 * reach: nothing of it is sent until the model loads it.  Reads ``effective``
 * (not the lens view): weight is what is sent, whichever layer you are editing.
 *
 * The sent part is always to scale and keeps at least MIN_SENT_SHARE of the
 * bar.  Within reach shares that scale while it fits in the remainder;
 * otherwise it is drawn torn and its number carries the size.
 */
import React from 'react';
import type { BenchItemView } from '../../hooks/useBench';
import { DeltaChip } from './DeltaChip';

export const formatTokens = (n: number): string =>
    n >= 1000 ? `${(n / 1000).toFixed(1)}K` : String(n);

export const MIN_SENT_SHARE = 0.65;

const SKILL = '#b32ca8';
const MCP = '#0d9488';
const HOLLOW = 'rgba(13,148,136,0.14)';
const DASH = `1px dashed ${MCP}`;
const share = (n: number) => `${(100 * n).toFixed(2)}%`;

const Swatch: React.FC<{ color: string }> = ({ color }) => (
    <span style={{ display: 'inline-block', width: 8, height: 8, borderRadius: 2, background: color, marginRight: 3 }} />
);

export interface WeightGaugeProps {
    items: BenchItemView[];
    weight: { always: number; ondemand: number; environment: number };
    /** Transient: change in the on-hand total since the last view. */
    delta?: number;
}

export const WeightGauge: React.FC<WeightGaugeProps> = ({ items, weight, delta }) => {
    // A gated (held) item has a placement but is not sent; the server's weight omits it too.
    const placeable = items.filter(i => i.tier !== 'environment' && !i.health?.gate);
    const onHand = placeable.filter(i => i.effective === 'always' && i.tokens > 0);
    const reachCount = placeable.filter(i => i.effective === 'ondemand').length;
    const kindTokens = (k: string) => onHand.filter(i => i.kind === k).reduce((s, i) => s + i.tokens, 0);
    const skills = kindTokens('skill');
    const mcp = kindTokens('mcp');
    // A drop leaves a hollow stub where the tokens were, for as long as the
    // chip shows, so the shrink reads as movement rather than a quiet renumber.
    const gone = delta && delta < 0 ? -delta : 0;
    const sent = weight.environment + weight.always + gone;
    const reach = weight.ondemand;
    const natural = sent + reach > 0 ? sent / (sent + reach) : 1;
    const torn = sent > 0 && reach > 0 && natural < MIN_SENT_SHARE;
    const sentShare = torn ? MIN_SENT_SHARE : natural;
    const reachShare = 1 - sentShare;
    const ofSent = (n: number) => (sent > 0 ? share(n / sent) : '0%');
    const reachTitle = `within reach ${formatTokens(reach)} · not sent until loaded`;
    return (
        <div data-testid="weight-gauge" style={{ fontSize: 11 }}>
            <div style={{ display: 'flex', marginBottom: 4, whiteSpace: 'nowrap' }}>
                <div style={{ flex: '1 1 0', minWidth: 0, paddingBottom: 2, borderBottom: '2px solid currentColor' }}>
                    <b>Sent every turn · {formatTokens(weight.environment + weight.always)}</b>
                </div>
                {reach > 0 && (
                    <div style={{ flex: '0 0 auto', minWidth: share(reachShare), boxSizing: 'border-box', paddingBottom: 2,
                                  paddingLeft: 8, opacity: 0.6, borderBottom: '2px dashed currentColor' }}>
                        Not sent · only if loaded
                    </div>
                )}
            </div>
            <div style={{ display: 'flex', height: 14 }}>
                <div data-testid="weight-sent"
                     style={{ width: share(sentShare), display: 'flex', overflow: 'hidden',
                              borderRadius: reach > 0 ? '5px 0 0 5px' : 5, background: 'rgba(127,127,127,0.15)' }}>
                    {weight.environment > 0 && (
                        <span data-testid="weight-env" title={`environment ${formatTokens(weight.environment)}`}
                              style={{ width: ofSent(weight.environment),
                                       background: 'repeating-linear-gradient(135deg, rgba(127,127,127,0.55) 0 3px, rgba(127,127,127,0.25) 3px 6px)' }} />
                    )}
                    {onHand.map(i => (
                        <span key={i.key} data-testid={`weight-seg-${i.key}`}
                              title={`${i.name} · ${formatTokens(i.tokens)}`}
                              style={{ width: ofSent(i.tokens), background: i.kind === 'mcp' ? MCP : SKILL,
                                       borderLeft: '1px solid rgba(0,0,0,0.25)' }} />
                    ))}
                    {gone > 0 && (
                        <span data-testid="weight-withheld-stub" title={`${gone.toLocaleString()}t withheld just now`}
                              style={{ width: ofSent(gone), boxSizing: 'border-box', border: DASH, opacity: 0.7 }} />
                    )}
                </div>
                {reach > 0 && (
                    <div data-testid="weight-reach" title={reachTitle}
                         style={{ width: share(reachShare), display: 'flex', boxSizing: 'border-box',
                                  borderLeft: '3px solid currentColor' }}>
                        {torn ? (
                            <>
                                <span style={{ width: '45%', boxSizing: 'border-box', background: HOLLOW,
                                               borderTop: DASH, borderBottom: DASH,
                                               clipPath: 'polygon(0 0, calc(100% - 6px) 0, 100% 25%, calc(100% - 6px) 50%, 100% 75%, calc(100% - 6px) 100%, 0 100%)' }} />
                                <span data-testid="weight-reach-tear" style={{ width: 5 }} />
                                <span style={{ flex: 1, boxSizing: 'border-box', background: HOLLOW,
                                               border: DASH, borderLeft: 'none', borderRadius: '0 5px 5px 0',
                                               clipPath: 'polygon(0 0, 100% 0, 100% 100%, 0 100%, 6px 75%, 0 50%, 6px 25%)' }} />
                            </>
                        ) : (
                            <span style={{ flex: 1, boxSizing: 'border-box', background: HOLLOW,
                                           border: DASH, borderLeft: 'none', borderRadius: '0 5px 5px 0' }} />
                        )}
                    </div>
                )}
            </div>
            <div style={{ display: 'flex', marginTop: 5, lineHeight: 1.4 }}>
                {weight.environment > 0 && (
                    <div style={{ flex: '0 0 auto', minWidth: share(sentShare * weight.environment / sent),
                                  boxSizing: 'border-box', paddingRight: 10, whiteSpace: 'nowrap' }}>
                        Environment<br />
                        <span style={{ opacity: 0.6 }}>{formatTokens(weight.environment)} · fixed</span>
                    </div>
                )}
                <div style={{ flex: '1 1 0', minWidth: 0 }}>
                    <b>On hand</b> {formatTokens(weight.always)}
                    {' '}<DeltaChip delta={delta} testId="weight-delta" />
                    <br />
                    <span data-testid="weight-key">
                        {skills > 0 && <span style={{ marginRight: 8 }}><Swatch color={SKILL} />skills {formatTokens(skills)}</span>}
                        {mcp > 0 && <span><Swatch color={MCP} />MCP {formatTokens(mcp)}</span>}
                    </span>
                </div>
                {reach > 0 && (
                    <div data-testid="weight-reach-label"
                         style={{ flex: '0 0 auto', minWidth: share(reachShare), boxSizing: 'border-box',
                                  paddingLeft: 8, opacity: 0.75, whiteSpace: 'nowrap' }}>
                        <b>Within reach</b> {formatTokens(reach)}
                        {torn && <span data-testid="weight-not-to-scale" title="drawn shorter than its size"> ⌇ not to scale</span>}
                        <br />
                        <span style={{ opacity: 0.8 }}>{reachCount} {reachCount === 1 ? 'item' : 'items'} · not sent until loaded</span>
                    </div>
                )}
            </div>
        </div>
    );
};
