/**
 * @jest-environment jsdom
 *
 * The context-budget bar is stacked by spender (files · chat · tools · ast)
 * and shared by the sidebar footer and the collapsed strip.  Before this the
 * strip painted tools in the text colour (a tool-heavy session read as one
 * black bar) and the footer used a single-colour AntD Progress.
 */
import React from 'react';
import { render, screen } from '@testing-library/react';
import { FoldedMapIcon, TokenBreakdownBar, TokenBreakdownLegend, segmentPercents, fmtK } from '../TokenBreakdownBar';

const b = { files: 31_200, chat: 9_400, tools: 18_600, ast: 1_100, limit: 200_000 };

describe('segmentPercents', () => {
    it('scales each spender against the limit', () => {
        const p = segmentPercents(b);
        expect(p.files).toBeCloseTo(15.6, 1);
        expect(p.tools).toBeCloseTo(9.3, 1);
    });
    it('never exceeds 100 in total; the last segment in bar order is the one cut', () => {
        const p = segmentPercents({ files: 150_000, chat: 80_000, tools: 10_000, ast: 0, limit: 200_000 });
        expect(p.files + p.chat + p.tools + p.ast).toBeLessThanOrEqual(100);
        expect(p.tools).toBeCloseTo(5, 5);
        expect(p.chat).toBeCloseTo(20, 5);
    });
    it('is all zero without a limit', () => {
        expect(Object.values(segmentPercents({ ...b, limit: 0 })).every(v => v === 0)).toBe(true);
    });
});

describe('TokenBreakdownBar', () => {
    it('renders the four segments in the footer legend order with token classes, not inline colours', () => {
        // Same left-to-right order as the footer text under the bar
        // (TokenCountDisplay breakdownItems: files, tools, chat, ast).
        render(<TokenBreakdownBar breakdown={b} />);
        const segs = Array.from(screen.getByTestId('token-breakdown-bar').children) as HTMLElement[];
        expect(segs.map(s => s.className)).toEqual(['files', 'tools', 'chat', 'ast']);
        for (const s of segs) expect(s.style.background).toBe('');
        expect(segs[1].style.width).toMatch(/^9\.3/);
    });
    it('marks the track danger past the threshold', () => {
        const { rerender } = render(<TokenBreakdownBar breakdown={b} />);
        expect(screen.getByTestId('token-breakdown-bar').className).not.toMatch(/danger/);
        rerender(<TokenBreakdownBar breakdown={b} danger />);
        expect(screen.getByTestId('token-breakdown-bar').className).toMatch(/danger/);
    });
    it('marks the bar warning in the orange zone; danger wins when both are set', () => {
        const { rerender } = render(<TokenBreakdownBar breakdown={b} warning />);
        expect(screen.getByTestId('token-breakdown-bar').className).toMatch(/\bwarning\b/);
        rerender(<TokenBreakdownBar breakdown={b} warning danger />);
        const cls = screen.getByTestId('token-breakdown-bar').className;
        expect(cls).toMatch(/\bdanger\b/);
        expect(cls).not.toMatch(/\bwarning\b/);
    });
});

describe('TokenBreakdownBar sent mark', () => {
    // When older tool output is folded, the prompt sent is smaller than the
    // conversation the segments measure; the mark shows where it ended.
    it('draws no mark by default', () => {
        render(<TokenBreakdownBar breakdown={b} />);
        expect(screen.queryByTestId('tok-sent-mark')).toBeNull();
        expect(screen.getByTestId('token-breakdown-bar').children).toHaveLength(4);
    });
    it('hatches from the sent size to the end of the filled bar, after the segments', () => {
        // b fills 30.15% of the limit; a send of 10% leaves 20.15% folded.
        render(<TokenBreakdownBar breakdown={b} sentRatio={0.1} />);
        const mark = screen.getByTestId('tok-sent-mark');
        expect(mark.className).toBe('folded');
        expect(mark.style.left).toBe('10%');
        expect(parseFloat(mark.style.width)).toBeCloseTo(20.15, 2);
        const kids = Array.from(screen.getByTestId('token-breakdown-bar').children);
        expect(kids[kids.length - 1]).toBe(mark);
    });
    it('stops at the end of the track when the conversation is over the limit', () => {
        // The reported case: 111% conversation, 49% sent.
        const over = { files: 80_000, chat: 900_000, tools: 130_000, ast: 0, limit: 1_000_000 };
        render(<TokenBreakdownBar breakdown={over} sentRatio={0.49} />);
        const mark = screen.getByTestId('tok-sent-mark');
        expect(mark.style.left).toBe('49%');
        expect(parseFloat(mark.style.width)).toBeCloseTo(51, 5);
    });
    it('draws nothing when the send is not smaller than what the bar shows', () => {
        render(<TokenBreakdownBar breakdown={b} sentRatio={0.49} />);
        expect(screen.queryByTestId('tok-sent-mark')).toBeNull();
    });
    it('ignores a null ratio', () => {
        render(<TokenBreakdownBar breakdown={b} sentRatio={null} />);
        expect(screen.queryByTestId('tok-sent-mark')).toBeNull();
    });
});

describe('FoldedMapIcon', () => {
    it('is an inline svg in the surrounding text colour', () => {
        const { container } = render(<FoldedMapIcon />);
        const svg = container.querySelector('svg')!;
        expect(svg.getAttribute('stroke')).toBe('currentColor');
        expect(svg.querySelectorAll('path')).toHaveLength(2);
    });
});

describe('TokenBreakdownLegend', () => {
    it('carries a swatch per spender and hides zero tools/ast', () => {
        render(<TokenBreakdownLegend breakdown={{ ...b, ast: 0 }} />);
        const sw = screen.getByTestId('token-breakdown-legend').querySelectorAll('.sw');
        expect(Array.from(sw).map(e => e.className)).toEqual(['sw files', 'sw tools', 'sw chat']);
        expect(screen.getByText(/tools 18\.6k/)).toBeTruthy();
    });
    it('fmtK', () => {
        expect(fmtK(999)).toBe('999');
        expect(fmtK(31_200)).toBe('31.2k');
        expect(fmtK(200_000)).toBe('200k');
    });
});
