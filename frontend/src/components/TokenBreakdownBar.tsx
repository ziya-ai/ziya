/**
 * TokenBreakdownBar — the context-budget bar, stacked by what is spending
 * it (files · tools · chat · ast), used by both the sidebar footer
 * (TokenCountDisplay) and the collapsed strip (CollapsedPanelStrip) so the
 * two can never disagree on colour or proportion.  Colours are the
 * --z-tok-* tokens in styles/theme-tokens.css; the track turns red past the
 * danger threshold.
 */
import React from 'react';

export interface TokenBreakdown {
    files: number;
    chat: number;
    tools: number;
    ast: number;
    limit: number;
}

// Left-to-right order of the bar and legend.  Matches the footer text under
// the bar (TokenCountDisplay's breakdownItems: files, tools, chat, ast).
export const TOKEN_SEGMENTS = ['files', 'tools', 'chat', 'ast'] as const;
export type TokenSegment = typeof TOKEN_SEGMENTS[number];

export const fmtK = (n: number): string =>
    n >= 1000 ? `${(n / 1000).toFixed(1).replace(/\.0$/, '')}k` : String(n);

/** Segment widths as percentages of the limit, capped so they sum to <= 100. */
export function segmentPercents(b: TokenBreakdown): Record<TokenSegment, number> {
    const out = { files: 0, chat: 0, tools: 0, ast: 0 } as Record<TokenSegment, number>;
    if (b.limit <= 0) return out;
    let used = 0;
    for (const s of TOKEN_SEGMENTS) {
        const pct = Math.max(0, (b[s] / b.limit) * 100);
        const w = Math.min(pct, 100 - used);
        out[s] = w;
        used += w;
    }
    return out;
}

/** `warning` / `danger` draw the budget zone as an outline on the whole bar
 *  (theme-tokens.css); danger wins when both are set.  `sentRatio` (0..1 of
 *  the limit) is the size of the last prompt as sent, for a conversation
 *  whose older tool output is folded: the filled bar past it is hatched. */
export const TokenBreakdownBar: React.FC<{ breakdown: TokenBreakdown; warning?: boolean; danger?: boolean; className?: string; sentRatio?: number | null }> =
    ({ breakdown, warning = false, danger = false, className, sentRatio = null }) => {
        const pct = segmentPercents(breakdown);
        const zone = danger ? 'danger' : warning ? 'warning' : '';
        const used = TOKEN_SEGMENTS.reduce((sum, s) => sum + pct[s], 0);
        const sent = typeof sentRatio === 'number' && isFinite(sentRatio) && sentRatio > 0
            ? sentRatio * 100 : null;
        const folded = sent !== null && sent < used ? used - sent : 0;
        return (
            <span className={`ziya-tok-bar ${zone} ${className || ''}`} data-testid="token-breakdown-bar" aria-hidden>
                {TOKEN_SEGMENTS.map(s => (
                    <span key={s} className={s} data-testid={`tok-seg-${s}`} style={{ width: `${pct[s]}%` }} />
                ))}
                {folded > 0 && (
                    <span className="folded" data-testid="tok-sent-mark"
                        style={{ left: `${sent}%`, width: `${folded}%` }} />
                )}
            </span>
        );
    };

/** Folded map: marks a figure as the size after the tributary fold. */
export const FoldedMapIcon: React.FC<{ size?: number }> = ({ size = 12 }) => (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor"
        strokeWidth={2} strokeLinejoin="round" strokeLinecap="round"
        style={{ verticalAlign: '-2px' }} aria-hidden>
        <path d="M1 6v16l7-4 8 4 7-4V2l-7 4-8-4-7 4z" />
        <path d="M8 2v16M16 6v16" />
    </svg>
);

export const TokenBreakdownLegend: React.FC<{ breakdown: TokenBreakdown }> = ({ breakdown }) => (
    <div className="ziya-tok-legend" data-testid="token-breakdown-legend">
        {TOKEN_SEGMENTS.filter(s => s !== 'tools' && s !== 'ast' ? true : breakdown[s] > 0).map(s => (
            <span key={s}><i className={`sw ${s}`} />{s} {fmtK(breakdown[s])}</span>
        ))}
    </div>
);

export default TokenBreakdownBar;
